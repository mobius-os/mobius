#!/usr/bin/env bash
# deploy-prod.sh — One-command prod deploy for the mobius container.
#
# Collapses the deploy recipe (build image -> recreate container -> rebuild the
# served platform frontend -> verify) into a single script so future deploys
# don't have to be reconstructed from memory.
#
# Usage:
#   sudo /absolute/path/to/trusted-checkout/scripts/deploy-prod.sh
#                                           # full helper-managed prod deploy (build, recreate, verify)
#   scripts/deploy-prod.sh --skip-build     # skip docker compose build (useful when image is already current)
#   scripts/deploy-prod.sh --yes            # don't prompt before `docker compose build`
#   scripts/deploy-prod.sh --target=test    # redirect to mobius-test (port 8001) instead of prod
#   scripts/deploy-prod.sh --check          # verify-only: bundle hash, internal health, public health
#   scripts/deploy-prod.sh --allow-unpushed # emergency hotfix: deploy a commit not yet on the configured release ref
#                                           # (downgrades the default refusal + dirty-tree abort to a warning;
#                                           #  push it there ASAP or the next normal deploy reverts it)
#   scripts/deploy-prod.sh --allow-stale    # deliberate rollback: deploy behind the configured release ref
#                                           # (bypasses the behind-release hard block only for an
#                                           #  intentional rollback; you are reverting newer work)
#   scripts/deploy-prod.sh --allow-low-disk # proceed below the build free-space floor
#   scripts/deploy-prod.sh --force-now      # skip the owner-presence gate (deploy even mid-conversation)
#
# Env knobs:
#   PREFLIGHT_WAIT_SECONDS  how long the scratch-container preflight waits for boot
#   CUTOVER_WAIT_SECONDS    how long the LIVE cutover health/ready checks wait
#                           before rolling back. Raise it on a memory-thrashing
#                           host so a slow-but-healthy boot doesn't false-fail
#                           (e.g. CUTOVER_WAIT_SECONDS=240 scripts/deploy-prod.sh).
#   DEPLOY_MIN_FREE_GB       minimum Docker-filesystem space before a prod build (15)
#   DEPLOY_BUILD_CACHE_MAX_AGE_HOURS
#                           prune unused build cache older than this after success (24)
#   DEPLOY_BUILD_CACHE_MAX_GB
#                           target maximum retained build cache after success (8)
#   MOBIUS_IMAGE            stable Compose app image tag used for build,
#                           preflight, cutover, and rollback (default: mobius)
#   MOBIUS_USE_LOCAL_PLATFORM_SOURCE
#                           set to 1 to bake the clean local checkout rather
#                           than fetching BUILD_SHA from the public origin;
#                           intended for committed local instance overlays
#
# Safety: only the `docker compose build` step prompts (it's slow and
# has OOM'd this 7.6GB host before). Everything else auto-proceeds.

set -euo pipefail

# ── target selection ────────────────────────────────────────────────────
TARGET="prod"
SKIP_BUILD=0
ASSUME_YES=0
# Owner-presence gate: before a prod recreate/restart (which 502s any live turn
# and can drop the owner's in-flight message), wait for an active turn to finish.
# --force-now / FORCE_NOW=1 skips it; PRESENCE_WAIT_SECONDS caps the wait.
FORCE_NOW="${FORCE_NOW:-0}"
PRESENCE_WAIT_SECONDS="${PRESENCE_WAIT_SECONDS:-90}"
CHECK_ONLY=0
# Default-refuse to deploy a commit that is not on the configured release: a
# local-only commit is silently REVERTED by the next normal deploy (the
# "deployed-but-unpushed → reverted" class — see push-deploy-to-main lesson).
# The escape hatch (--allow-unpushed / ALLOW_UNPUSHED=1) downgrades the abort to
# a loud warning for a deliberate emergency hotfix: empower with an explicit
# override, safe-by-default — not a hard wall.
ALLOW_UNPUSHED="${ALLOW_UNPUSHED:-0}"
# The mirror-image refusal: deploy-prod builds from the WORKING TREE, so a
# checkout that is BEHIND the configured release bakes a STALE image and
# silently REVERTS pushed work (the served frontend regresses to an old bundle). This
# is the recurring "sibling deployed from a stale checkout" prod incident. We
# HARD-BLOCK a strictly-behind checkout (exit 2). --allow-stale / ALLOW_STALE=1
# is the escape hatch for a DELIBERATE rollback to an older release — same
# empower-with-an-explicit-override shape as --allow-unpushed.
ALLOW_STALE="${ALLOW_STALE:-0}"
ALLOW_LOW_DISK="${ALLOW_LOW_DISK:-0}"
INSTALLED_SOURCE_SHA=""
BUILT_THIS_RUN=0  # set to 1 once we actually build, so the verify step only
                  # compares the served SHA when THIS run produced the image
CUTOVER_ID=""
CUTOVER_PREPARED=0
PREFLIGHT_WAIT_SECONDS="${PREFLIGHT_WAIT_SECONDS:-120}"
DEPLOY_MIN_FREE_GB="${DEPLOY_MIN_FREE_GB:-15}"
DEPLOY_BUILD_CACHE_MAX_AGE_HOURS="${DEPLOY_BUILD_CACHE_MAX_AGE_HOURS:-24}"
DEPLOY_BUILD_CACHE_MAX_GB="${DEPLOY_BUILD_CACHE_MAX_GB:-8}"
# How long the LIVE cutover health/ready checks wait before giving up and
# rolling back. Same knob shape as PREFLIGHT_WAIT_SECONDS. On the memory-tight
# 7.6GB host, a freshly-recreated container with a populated /data volume can
# take well over a minute to bind uvicorn when the build's memory hasn't fully
# released and sibling containers are thrashing — a slow-but-healthy boot, not
# a crash. The window must outlast that stall, or the deploy false-fails and
# rolls back an image that was about to come up fine. Override upward on a
# heavily-loaded host (e.g. CUTOVER_WAIT_SECONDS=240).
CUTOVER_WAIT_SECONDS="${CUTOVER_WAIT_SECONDS:-120}"
# How many restarts above the baseline mean a genuine crash-loop. This
# memory-thrashing 7.6GB host can OOM-kill a freshly-recreated container ONCE
# and self-heal on Docker's automatic restart — a single restart is not proof
# of a crash-loop, just of the host being tight. Require at least this many
# extra restarts before rolling back, so a one-off OOM bounce doesn't abort a
# deploy that was about to come up fine (card 116). 2 = the container must die
# and be restarted twice within the cutover window.
CRASH_RESTART_THRESHOLD="${CRASH_RESTART_THRESHOLD:-2}"
# Both wait knobs feed `seq 1 "$N"` loops; an empty, zero, negative, or
# unit-suffixed value (e.g. "240s", which arithmetic reads as 240… or, in a
# `[ -eq ]`, errors) yields an EMPTY sequence — the loop body never runs, the
# health probe is skipped entirely, and the deploy false-fails into an instant
# rollback that looks like a boot failure. Reject anything that isn't a bare
# positive integer up front, where the operator can see and fix it (card 116).
for _knob in \
  PREFLIGHT_WAIT_SECONDS CUTOVER_WAIT_SECONDS PRESENCE_WAIT_SECONDS \
  DEPLOY_MIN_FREE_GB DEPLOY_BUILD_CACHE_MAX_AGE_HOURS \
  DEPLOY_BUILD_CACHE_MAX_GB
do
  case "${!_knob}" in
    ''|*[!0-9]*|0)
      printf 'deploy-prod: %s=%q must be a positive integer\n' \
        "$_knob" "${!_knob}" >&2
      exit 2
      ;;
  esac
done
unset _knob
for arg in "$@"; do
  case "$arg" in
    --target=prod) TARGET="prod" ;;
    --target=test) TARGET="test" ;;
    --skip-build)  SKIP_BUILD=1 ;;
    -y|--yes)      ASSUME_YES=1 ;;
    --check)       CHECK_ONLY=1 ;;
    --allow-unpushed) ALLOW_UNPUSHED=1 ;;
    --allow-stale) ALLOW_STALE=1 ;;
    --allow-low-disk) ALLOW_LOW_DISK=1 ;;
    --force-now)   FORCE_NOW=1 ;;
    -h|--help)
      sed -n '1,/^set -euo pipefail/p' "$0" | sed 's/^# \{0,1\}//'
      exit 0
      ;;
    *)
      echo "unknown flag: $arg" >&2
      exit 2
      ;;
  esac
done

if [ "$TARGET" = "prod" ]; then
  CONTAINER="mobius"
  # Pin the compose project to `mobius`. Without this, the project name
  # defaults to the cwd directory — so running this from a git worktree
  # gives project `<slug>` instead of `mobius`, which then collides on the
  # fixed `container_name: mobius` and creates junk `<slug>_*` volumes.
  # (A real incident: a worktree deploy spawned substrate-freshness_* vols
  # + a name conflict.) Pinning makes it correct from any cwd.
  COMPOSE_ARGS=(-p mobius)
  INTERNAL_BASE="http://localhost:8000"  # checked via `docker exec curl`
  PUBLIC_URL="https://mobius.hamzamerzic.info/api/health"
else
  CONTAINER="mobius-test"
  COMPOSE_ARGS=(-p mobius-test -f docker-compose.test.yml)
  INTERNAL_BASE="http://localhost:8000"
  PUBLIC_URL=""                          # no public URL for the test container
fi

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
DEPLOY_SUPPORT="$REPO_ROOT/scripts/deploy_support.py"
MANUAL_CONTROLLER=/usr/local/libexec/mobius-manual-cutover.py
HELPER_MANAGED=0
MANUAL_TOPOLOGY=""
if [ "$TARGET" = prod ] && { [ -e /var/lib/mobius-rebuild ] ||
    [ -L /var/lib/mobius-rebuild ] || [ -e /etc/mobius-rebuild ] ||
    [ -L /etc/mobius-rebuild ]; }; then
  HELPER_MANAGED=1
fi
cd "$REPO_ROOT"

# ── ANSI colors (kept simple, matches sync-test-shell.sh's restraint) ──
if [ -t 1 ]; then
  C_BOLD=$'\033[1m'; C_DIM=$'\033[2m'
  C_RED=$'\033[31m'; C_GREEN=$'\033[32m'; C_YELLOW=$'\033[33m'; C_BLUE=$'\033[34m'
  C_RESET=$'\033[0m'
else
  C_BOLD=""; C_DIM=""; C_RED=""; C_GREEN=""; C_YELLOW=""; C_BLUE=""; C_RESET=""
fi

CURRENT_STEP=""
LOCAL_SOURCE_CONTEXT=""
PREFLIGHT_CONTAINER=""
cleanup_local_source_context() {
  if [ -n "$LOCAL_SOURCE_CONTEXT" ]; then
    rm -rf "$LOCAL_SOURCE_CONTEXT"
    LOCAL_SOURCE_CONTEXT=""
  fi
}
# Idempotent: rm -f on a missing container no-ops, and the name is unique to
# this run ($$), so it can never touch prod.
cleanup_preflight_container() {
  if [ -n "$PREFLIGHT_CONTAINER" ]; then
    docker rm -f "$PREFLIGHT_CONTAINER" >/dev/null 2>&1 || true
  fi
}
# The script's ONE EXIT trap: a second `trap ... EXIT` anywhere below would
# silently replace it, so every exit-time cleanup is added here.
on_exit() {
  cleanup_local_source_context
  cleanup_preflight_container
  if [ -n "$MANUAL_TOPOLOGY" ]; then rm -f -- "$MANUAL_TOPOLOGY"; fi
}
on_err() {
  local rc=$?
  if [ -n "$CURRENT_STEP" ]; then
    echo "${C_RED}FAILED at step: ${CURRENT_STEP} (exit ${rc})${C_RESET}" >&2
  else
    echo "${C_RED}FAILED (exit ${rc})${C_RESET}" >&2
  fi
  exit "$rc"
}
trap on_err ERR
trap on_exit EXIT

step()  { CURRENT_STEP="$1"; printf '\n%s[%s] %s%s\n' "$C_BOLD$C_BLUE" "$(date +%H:%M:%S)" "$1" "$C_RESET"; }
info()  { printf '  %s\n' "$1"; }
warn()  { printf '  %s%s%s\n' "$C_YELLOW" "$1" "$C_RESET"; }
ok()    { printf '  %s%s%s\n' "$C_GREEN" "$1" "$C_RESET"; }
fail()  { printf '  %s%s%s\n' "$C_RED" "$1" "$C_RESET" >&2; }

# Print the destructive command we're about to run so the operator
# always knows what's happening before it happens.
intent() { printf '  %s→ %s%s\n' "$C_DIM" "$1" "$C_RESET"; }

# Default-yes confirm (Enter = yes). Used only for `docker compose build`.
confirm_yes() {
  local prompt="$1"
  if [ "$ASSUME_YES" = "1" ]; then
    info "auto-confirmed (--yes): $prompt"
    return 0
  fi
  if [ ! -t 0 ]; then
    info "non-interactive stdin; auto-confirming: $prompt"
    return 0
  fi
  local reply
  printf '  %s [Y/n] ' "$prompt"
  read -r reply || reply=""
  case "${reply,,}" in
    ''|y|yes) return 0 ;;
    *)        return 1 ;;
  esac
}

# Is the owner mid-conversation? True iff /api/debug/status shows any SDK client,
# SDK session, starting chat, or running broadcast. Probed from INSIDE the
# container (:8000 isn't host-published) with the owner service token, bounded by
# `timeout` + curl --max-time so a hung backend can NEVER wedge the deploy. Any
# probe failure — unreachable, slow, OR auth (a stale service-token after a
# token-epoch revocation returns 401 with no fields) — returns "not in flight":
# the gate is politeness (durable replay is the real guarantee), so it fails open
# rather than block on an unverifiable probe.
owner_turn_in_flight() {
  timeout 6 docker exec "$CONTAINER" sh -c '
    tok=$(cat /data/service-token.txt 2>/dev/null) || exit 1
    curl -s --connect-timeout 1 --max-time 3 -H "Authorization: Bearer $tok" http://localhost:8000/api/debug/status 2>/dev/null
  ' 2>/dev/null | python3 -c '
import sys, json
try:
  d = json.load(sys.stdin)
except Exception:
  sys.exit(1)
n = (len(d.get("active_sdk_clients") or [])
     + len(d.get("active_sdk_sessions") or [])
     + len(d.get("starting") or [])
     + sum(1 for b in (d.get("broadcasts") or []) if isinstance(b, dict) and b.get("running")))
sys.exit(0 if n > 0 else 1)
' 2>/dev/null
}

# Defer a disruptive prod action until the owner's live turn finishes. Advisory:
# waits up to PRESENCE_WAIT_SECONDS, then aborts with a clear --force-now hint —
# never an irreversible block ("code empowers, does not police").
presence_gate() {
  [ "$TARGET" = "prod" ] || return 0
  if [ "$FORCE_NOW" = "1" ]; then warn "--force-now: skipping owner-presence gate before $1"; return 0; fi
  local waited=0
  while owner_turn_in_flight; do
    if [ "$waited" -ge "$PRESENCE_WAIT_SECONDS" ]; then
      warn "owner still has a live turn after ${PRESENCE_WAIT_SECONDS}s — $1 would 502 it (and may drop the in-flight message)."
      warn "Wait for the turn to finish, or re-run with --force-now to proceed anyway."
      fail "deferred: $1 (owner turn in flight)"; exit 1
    fi
    [ "$waited" = 0 ] && info "owner has a live turn — deferring $1 up to ${PRESENCE_WAIT_SECONDS}s for it to finish…"
    sleep 5; waited=$((waited + 5))
  done
  [ "$waited" -gt 0 ] && ok "owner turn finished — proceeding with $1"
  return 0
}

# Run one command through the frozen root-owned restart ledger. Prefer the live
# container; during a failed cutover it may be crash-looping, so fall back to a
# one-shot process using the previously serving image and the same /data mount.
cutover_ledger() {
  if docker exec "$CONTAINER" python3 -P \
    /app/runtime/restart_ledger.py "$@" >/dev/null 2>&1; then
    return 0
  fi
  [ -n "${PREV_IMAGE:-}" ] || return 1
  docker run --rm --volumes-from "$CONTAINER" --entrypoint python3 \
    "$PREV_IMAGE" -P /app/runtime/restart_ledger.py "$@" \
    >/dev/null 2>&1
}

cutover_supported() {
  docker exec "$CONTAINER" python3 -P \
    /app/runtime/restart_ledger.py capabilities 2>/dev/null \
    | grep -qx 'external-cutover-v1'
}

valid_compose_config_hash() {
  [[ "${1:-}" =~ ^[0-9a-fA-F]{64}$ ]]
}

desired_compose_config_hash() {
  local output hash
  output=$(docker compose "${COMPOSE_ARGS[@]}" config --hash app 2>/dev/null) \
    || return 1
  hash=$(printf '%s\n' "$output" | awk '$1 == "app" && NF == 2 { print $2 }')
  valid_compose_config_hash "$hash" || return 1
  printf '%s\n' "$hash"
}

# Compose can replace a container even when its image ID is unchanged: an env,
# mount, network, label, or other rendered service change is enough. Draining
# only on image changes therefore loses active turns on a same-image recreate.
# Compare both inputs Compose owns. If this Compose version cannot expose its
# service hash, fail safe by deliberately forcing the app recreation *after*
# the exact handoff rather than gambling that `up` will be a no-op.
compose_recreation_needed() {
  local target_image="$1"
  TARGET_CONFIG_HASH=""
  FORCE_APP_RECREATE=0

  if [ "$target_image" != "$PREV_IMAGE" ]; then
    info "replacement required: app image changed"
    return 0
  fi

  if ! valid_compose_config_hash "${RUNNING_CONFIG_HASH:-}"; then
    warn "the live container has no usable Compose config hash."
    warn "Preparing an exact handoff and forcing only the app recreation."
    FORCE_APP_RECREATE=1
    return 0
  fi
  if ! TARGET_CONFIG_HASH=$(desired_compose_config_hash); then
    warn "Docker Compose could not report the rendered app config hash."
    warn "Preparing an exact handoff and forcing only the app recreation."
    FORCE_APP_RECREATE=1
    return 0
  fi
  if [ "$TARGET_CONFIG_HASH" != "$RUNNING_CONFIG_HASH" ]; then
    info "replacement required: rendered app configuration changed"
    return 0
  fi
  return 1
}

# True when the running app was created with the MOBIUS_AGENT_SUDO=0 kill switch.
# Docker's record is the one source the container's agent cannot write; an
# unreadable record counts as set, because the unprivileged drain works either way.
agent_root_disabled() {
  local env
  env=$(docker inspect -f '{{range .Config.Env}}{{println .}}{{end}}' "$CONTAINER" 2>/dev/null) \
    || return 0
  printf '%s\n' "$env" | grep -qx 'MOBIUS_AGENT_SUDO=0'
}

# /data/platform belongs to the agent user, so with agent root off the drain must
# not run code from it as root: use the root-owned baked copy, isolated, as mobius.
drain_chats_for_cutover() {
  if agent_root_disabled; then
    docker exec -u mobius "$CONTAINER" python3 -I \
      /app/platform-baked/backend/scripts/prepare-container-cutover.py "$CUTOVER_ID"
    return
  fi
  docker exec "$CONTAINER" python3 \
    /data/platform/backend/scripts/prepare-container-cutover.py "$CUTOVER_ID"
}

prepare_chat_cutover() {
  CUTOVER_ID="cutover-$(python3 -c 'import secrets; print(secrets.token_hex(16))')"
  if ! cutover_ledger open-cutover "$CUTOVER_ID"; then
    CUTOVER_ID=""
    return 1
  fi
  if ! drain_chats_for_cutover; then
    CUTOVER_ID=""
    return 1
  fi
  if ! cutover_ledger accept-cutover "$CUTOVER_ID"; then
    CUTOVER_ID=""
    return 1
  fi
  CUTOVER_PREPARED=1
  return 0
}

rearm_chat_cutover() {
  [ "$CUTOVER_PREPARED" = "1" ] || return 0
  if cutover_ledger rearm-cutover "$CUTOVER_ID"; then
    return 0
  fi
  warn "the replacement failed before the exact chat handoff could be re-armed; chats may need manual Resume after rollback."
  return 1
}

finalize_chat_cutover() {
  [ "$CUTOVER_PREPARED" = "1" ] || return 0
  if cutover_ledger finalize-cutover "$CUTOVER_ID"; then
    CUTOVER_PREPARED=0
    return 0
  fi
  warn "the new container is healthy, but its cutover receipt could not be retired; the receipt is inert unless a root Host command explicitly re-arms it."
  return 1
}

source_env_file() {
  local file="$1"
  if [ ! -f "$file" ]; then return 1; fi
  set -a
  # shellcheck disable=SC1090
  . "$file"
  set +a
  return 0
}

# ── prod environment resolution ─────────────────────────────────────
canonical_env_path() {
  local git_common canonical_root
  git_common=$(git -C "$REPO_ROOT" rev-parse --path-format=absolute --git-common-dir 2>/dev/null || true)
  [ -n "$git_common" ] || return 1
  canonical_root="$(dirname "$git_common")"
  [ "$canonical_root" != "$REPO_ROOT" ] || return 1
  [ -f "$canonical_root/.env" ] || return 1
  printf '%s\n' "$canonical_root/.env"
}

env_value_from_file() {
  local file="$1" key="$2"
  [ -f "$file" ] || return 1
  (
    # .env is shell syntax in this repo. Read it in a subshell so resolving one
    # missing setting cannot overwrite an explicitly exported deploy setting.
    set +u
    set -a
    # shellcheck disable=SC1090
    . "$file" >/dev/null
    printf '%s' "${!key:-}"
  )
}

ensure_prod_env() {
  if [ "$TARGET" != "prod" ]; then return 0; fi
  if [ -n "${DOMAIN:-}" ]; then return 0; fi

  if source_env_file "$REPO_ROOT/.env"; then
    info "loaded prod env from $REPO_ROOT/.env"
  fi
  if [ -n "${DOMAIN:-}" ]; then return 0; fi

  # Worktrees normally do not carry the canonical checkout's .env, but docker
  # compose still interpolates DOMAIN before it touches the live container.
  # Resolve the shared git dir back to the canonical checkout and source its
  # .env when available so a worktree deploy cannot recreate prod with
  # FRONTEND_ORIGIN=https://.
  local git_common canonical_root
  git_common=$(git -C "$REPO_ROOT" rev-parse --path-format=absolute --git-common-dir 2>/dev/null || true)
  if [ -n "$git_common" ]; then
    canonical_root="$(dirname "$git_common")"
    if [ "$canonical_root" != "$REPO_ROOT" ] &&
       source_env_file "$canonical_root/.env"; then
      info "loaded prod env from canonical checkout $canonical_root/.env"
    fi
  fi
  if [ -z "${DOMAIN:-}" ]; then
    fail "DOMAIN is empty; refusing to deploy prod because FRONTEND_ORIGIN would be invalid."
    fail "Set DOMAIN in the environment, $REPO_ROOT/.env, or the canonical checkout .env."
    exit 1
  fi
}

resolve_prod_service_gateway_origin() {
  [ "$TARGET" = "prod" ] || return 0
  local value="${MOBIUS_SERVICE_GATEWAY_ORIGIN:-}" source="environment"
  local file candidate canonical_env=""

  # DOMAIN is commonly exported explicitly for a worktree deploy. In that
  # case ensure_prod_env intentionally does not source .env, but the gateway
  # still has to come from the canonical checkout rather than disappearing
  # from the rendered edge fragment and its final verification.
  if [ -z "$value" ]; then
    canonical_env=$(canonical_env_path || true)
    for file in "$REPO_ROOT/.env" "$canonical_env"; do
      [ -n "$file" ] || continue
      candidate=$(env_value_from_file "$file" MOBIUS_SERVICE_GATEWAY_ORIGIN || true)
      if [ -n "$candidate" ]; then
        value="$candidate"
        source="$file"
        break
      fi
    done
  fi

  if [ -n "$value" ]; then
    if ! value=$(python3 "$DEPLOY_SUPPORT" \
      normalize-gateway-origin "$value" --shell-host "$DOMAIN"); then
      fail "MOBIUS_SERVICE_GATEWAY_ORIGIN must be a separate HTTPS origin without credentials, a path, query, or fragment."
      exit 1
    fi
    [ "$source" = "environment" ] || info "loaded service gateway origin from $source"
  fi
  MOBIUS_SERVICE_GATEWAY_ORIGIN="$value"
  export MOBIUS_SERVICE_GATEWAY_ORIGIN
}

resolve_prod_image_override() {
  [ "$TARGET" = "prod" ] || return 0
  [ -n "${MOBIUS_IMAGE:-}" ] && return 0

  local canonical_env="" file candidate
  canonical_env=$(canonical_env_path || true)
  for file in "$REPO_ROOT/.env" "$canonical_env"; do
    [ -n "$file" ] || continue
    candidate=$(env_value_from_file "$file" MOBIUS_IMAGE || true)
    if [ -n "$candidate" ]; then
      MOBIUS_IMAGE="$candidate"
      export MOBIUS_IMAGE
      info "loaded deploy image from $file"
      return 0
    fi
  done
}

# ── end prod environment resolution ──────────────────────────────

ensure_prod_env
resolve_prod_image_override
resolve_prod_service_gateway_origin
PLATFORM_RELEASE_BRANCH=main
PLATFORM_RELEASE_TRACKING_REF=refs/remotes/origin/main
PLATFORM_RELEASE_LABEL=origin/main

# ── proxy topology — sampled ONCE, then frozen ──────────────────────────
# The shared edge proxy (its own compose stack; see the edge repo's README)
# owns ports 80/443 on this host. When it is running, this repo's bundled
# caddy service must NOT start, app joins the external edge-mobius
# network via the docker-compose.prod.yml overlay (declared on the service, so
# every recreate carries the membership — no post-recreate repair hooks), and
# this deploy installs the rendered edge fragment below.
#
# Frozen up front because every later decision — overlay files in
# COMPOSE_ARGS, cutover service selection, rollback service selection,
# fragment install — must see ONE consistent topology. Re-sampling live
# docker state at each call site would let an edge restart mid-deploy flip
# the answers and, e.g., start the bundled caddy against edge-owned ports.
EDGE_TOPOLOGY="self-hosted"
if [ "$TARGET" = "prod" ]; then
  EDGE_CONTAINER_STATE=$(
    docker inspect -f '{{.State.Status}}' edge-caddy 2>/dev/null || true
  )
  case "$EDGE_CONTAINER_STATE" in
    running)
      EDGE_TOPOLOGY="edge"
      COMPOSE_ARGS+=(-f docker-compose.yml -f docker-compose.prod.yml)
      ;;
    "")
      if docker inspect -f '{{.State.Running}}' deploy-caddy-1 2>/dev/null | grep -q true; then
        fail "the retired legacy proxy (deploy-caddy-1) still owns ports 80/443."
        fail "This script now deploys behind the shared edge proxy (edge-caddy);"
        fail "run the edge cutover first, or stop deploy-caddy-1 to self-host."
        exit 1
      fi
      ;;
    *)
      # An existing edge stack defines this host's topology even while it is
      # unhealthy. Starting the bundled Caddy in that window would silently
      # seize the edge-owned ports and replace every other routed service.
      fail "edge-caddy exists but is ${EDGE_CONTAINER_STATE}; refusing to fall back to bundled Caddy."
      fail "Restore the shared edge proxy, then re-run the deploy."
      exit 1
      ;;
  esac
fi

external_prod_caddy_running() {
  [ "$TARGET" = "prod" ] && [ "$EDGE_TOPOLOGY" = "edge" ]
}

# External networks referenced by the overlay must exist before compose up.
# Creation is idempotent and safe: the edge stack declares the same name as
# external, so whichever side runs first wins and both attach to one network.
ensure_edge_network() {
  docker network inspect edge-mobius >/dev/null 2>&1 && return 0
  intent "docker network create edge-mobius"
  docker network create edge-mobius >/dev/null
}

# A helper-managed deploy replaces only the admission-managed app, through the
# installed controller, so no full-project `up` applies a changed bundled-Caddy
# image or environment (DOMAIN, gateway routing). Reconcile that one service
# explicitly. --no-deps keeps Compose from creating, recreating, starting or
# waiting on app, whose identity the controller owns. A Caddy service that the
# rendered model has disabled (an override profile beside another proxy) is
# left alone: naming it would activate it. The shared edge uses step 2b instead.
reconcile_bundled_proxy() {
  local services
  [ "$TARGET" = "prod" ] && [ "$HELPER_MANAGED" = 1 ] || return 0
  external_prod_caddy_running && return 0
  if ! services=$(docker compose "${COMPOSE_ARGS[@]}" config --services); then
    fail "could not render the services to reconcile the bundled proxy"
    return 1
  fi
  if ! grep -qx caddy <<<"$services"; then
    info "no active bundled proxy service; leaving the proxy unchanged"
    return 0
  fi
  intent "docker compose ${COMPOSE_ARGS[*]} up -d --no-deps caddy"
  if ! docker compose "${COMPOSE_ARGS[@]}" up -d --no-deps caddy; then
    fail "could not reconcile the bundled proxy"
    return 1
  fi
  ok "bundled proxy reconciled without touching the app"
}

valid_gateway_origin() {
  python3 "$DEPLOY_SUPPORT" \
    validate-gateway-origin "$1"
}

# The bundled Caddyfile is the single routing source of truth for BOTH
# topologies: the self-host compose runs it directly with runtime env, and the
# shared-edge topology installs the same file with the {$VAR} placeholders
# rendered here (the edge proxy carries no Möbius env on purpose). Rendering
# rather than mounting keeps prod at permanent parity with the file CI
# validates — the pre-edge setup drifted for months because the external proxy
# had its own hand-written copy of these vhosts.
install_edge_fragment() {
  external_prod_caddy_running || return 0
  local edge_dir="${MOBIUS_EDGE_DIR:-$HOME/projects/edge}"
  if [ ! -x "$edge_dir/edgectl" ]; then
    # A missing installer must not silently pass the later public checks
    # against a STALE fragment and misreport new routing/CSP as shipped.
    fail "edge topology detected but $edge_dir/edgectl is missing — cannot install the rendered fragment."
    fail "Set MOBIUS_EDGE_DIR to the edge checkout, or restore it, then re-run."
    exit 1
  fi
  # Resolved once before topology selection so rendering and final verification
  # use the same normalized value, including from a linked worktree.
  local gw="$MOBIUS_SERVICE_GATEWAY_ORIGIN"
  case "$DOMAIN" in
    *[!A-Za-z0-9.-]*|"") fail "DOMAIN '$DOMAIN' is not a bare hostname; refusing to render the edge fragment"; exit 1 ;;
  esac
  if [ -n "$gw" ] && ! valid_gateway_origin "$gw"; then
    fail "MOBIUS_SERVICE_GATEWAY_ORIGIN '$gw' is not a bare https origin; refusing to render the edge fragment"
    exit 1
  fi
  local rendered
  rendered=$(mktemp)
  if [ -n "$gw" ]; then
    sed -e "s|{\$DOMAIN}|${DOMAIN}|g" \
        -e "s|{\$MOBIUS_SERVICE_GATEWAY_ORIGIN}|${gw}|g" \
        -e "s|{\$FRONTEND_ORIGIN}|https://${DOMAIN}|g" \
        "$REPO_ROOT/Caddyfile" > "$rendered"
  else
    # No gateway configured: the bundled compose parks the vhost on an inert
    # .invalid label, but the edge installer rightly rejects hostnames the
    # manifest does not assign — so drop the gateway site block entirely
    # (brace-depth walk, since the block nests handlers).
    info "MOBIUS_SERVICE_GATEWAY_ORIGIN not configured — rendering fragment without the gateway vhost"
    sed -e "s|{\$DOMAIN}|${DOMAIN}|g" \
        -e "s|{\$FRONTEND_ORIGIN}|https://${DOMAIN}|g" \
        "$REPO_ROOT/Caddyfile" \
      | awk '
          /^\{\$MOBIUS_SERVICE_GATEWAY_ORIGIN\} \{/ { skip = 1; depth = 0 }
          skip {
            n = gsub(/\{/, "{"); m = gsub(/\}/, "}")
            depth += n - m
            if (depth <= 0) skip = 0
            next
          }
          { print }
        ' > "$rendered"
  fi
  if grep -qF '{$' "$rendered"; then
    fail "rendered edge fragment still contains {\$...} placeholders the render step does not know:"
    grep -nF '{$' "$rendered" | sed 's/^/    /' >&2
    rm -f "$rendered"
    exit 1
  fi
  # edgectl is transactional: a bad render never replaces the installed
  # fragment, a failed reload restores it, and the previously SERVED fragment
  # stays available as `edgectl rollback mobius`.
  if "$edge_dir/edgectl" install mobius "$rendered"; then
    ok "edge fragment installed (mobius.Caddyfile rendered for ${DOMAIN})"
  else
    rm -f "$rendered"
    fail "edgectl rejected the rendered fragment — public routing unchanged; fix and re-run"
    exit 1
  fi
  rm -f "$rendered"
}

# ── deploy disk policy helpers ────────────────────────────────────────
docker_storage_path() {
  local path
  path=$(docker info --format '{{.DockerRootDir}}' 2>/dev/null || true)
  printf '%s\n' "${path:-/}"
}

disk_available_bytes() {
  df -PB1 "$1" 2>/dev/null | awk 'NR == 2 {print $4}' || true
}

format_gib() {
  awk -v bytes="$1" 'BEGIN {printf "%.1f GiB", bytes / 1073741824}'
}

report_docker_disk_usage() {
  local usage
  if usage=$(docker system df 2>/dev/null); then
    printf '%s\n' "$usage" | sed 's/^/    /'
  else
    warn "Docker disk usage is unavailable."
  fi
}

check_build_disk() {
  local storage free_bytes minimum_bytes
  storage=$(docker_storage_path)
  free_bytes=$(disk_available_bytes "$storage")
  minimum_bytes=$((DEPLOY_MIN_FREE_GB * 1024 * 1024 * 1024))

  if [[ ! "$free_bytes" =~ ^[0-9]+$ ]]; then
    if [ "$ALLOW_LOW_DISK" = "1" ]; then
      warn "could not read free space for Docker storage at $storage; proceeding by explicit override."
      return 0
    fi
    fail "could not read free space for Docker storage at $storage."
    fail "Fix the storage probe, or pass --allow-low-disk to proceed deliberately."
    return 2
  fi

  info "Docker storage: $storage"
  info "host free: $(format_gib "$free_bytes") (${free_bytes} bytes); required before build: ${DEPLOY_MIN_FREE_GB} GiB"
  report_docker_disk_usage
  if [ "$free_bytes" -ge "$minimum_bytes" ]; then
    return 0
  fi
  if [ "$ALLOW_LOW_DISK" = "1" ]; then
    warn "host free space is below the ${DEPLOY_MIN_FREE_GB} GiB build floor; proceeding by explicit override."
    return 0
  fi
  fail "host free space is below the ${DEPLOY_MIN_FREE_GB} GiB build floor."
  fail "Reclaim space first, or pass --allow-low-disk after verifying the build can complete safely."
  return 1
}

rollback_tag_for_image() {
  python3 "$DEPLOY_SUPPORT" rollback-tag "$1"
}

remove_superseded_rollback_image() {
  local old_image="${PREVIOUS_ROLLBACK_IMAGE:-}" current_image ids state
  [ -n "$old_image" ] || return 0
  if ids="$(docker image ls -q --no-trunc 2>/dev/null)"; then
    if grep -Fxq "$old_image" <<<"$ids"; then state=0; else state=1; fi
  else
    state=2
  fi
  if [ "$state" -eq 1 ]; then
    PREVIOUS_ROLLBACK_IMAGE=""
    return 0
  fi
  if [ "$state" -eq 2 ]; then
    warn "could not verify superseded rollback image $old_image; refusing to build."
    return 1
  fi
  current_image=$(docker inspect -f '{{.Image}}' "$CONTAINER" 2>/dev/null || true)
  if [ "$old_image" = "$PREV_IMAGE" ] || [ "$old_image" = "$current_image" ]; then
    return 0
  fi
  docker image rm "$old_image" >/dev/null 2>&1 || true
  if ids="$(docker image ls -q --no-trunc 2>/dev/null)"; then
    if grep -Fxq "$old_image" <<<"$ids"; then state=0; else state=1; fi
  else
    state=2
  fi
  if [ "$state" -eq 1 ]; then
    ok "removed the superseded rollback image (${old_image:0:19}…)"
    PREVIOUS_ROLLBACK_IMAGE=""
    return 0
  fi
  if [ "$state" -eq 0 ]; then
    warn "superseded rollback image $old_image is still present; refusing to build."
    return 1
  fi
  warn "could not verify cleanup of superseded rollback image $old_image"
  return 1
}

prune_old_build_cache() {
  local -a limit_args=()
  if docker builder prune --help 2>&1 | grep -q -- '--max-used-space'; then
    limit_args=(--max-used-space "${DEPLOY_BUILD_CACHE_MAX_GB}GB")
  elif docker builder prune --help 2>&1 | grep -q -- '--keep-storage'; then
    limit_args=(--keep-storage "${DEPLOY_BUILD_CACHE_MAX_GB}GB")
  fi
  info "pruning unused build cache older than ${DEPLOY_BUILD_CACHE_MAX_AGE_HOURS}h; retained-cache target: ${DEPLOY_BUILD_CACHE_MAX_GB} GiB"
  if docker builder prune -f "${limit_args[@]}" \
      --filter "until=${DEPLOY_BUILD_CACHE_MAX_AGE_HOURS}h" >/dev/null 2>&1; then
    ok "old unused build cache pruned"
  else
    warn "build-cache cleanup failed; the successful deploy remains live."
  fi
}

refresh_reflection_resource_snapshot() {
  local monitor="/data/apps/reflection/resource_monitor.py"
  if ! docker exec "$CONTAINER" test -r "$monitor" >/dev/null 2>&1; then
    return 0
  fi
  if docker exec -u mobius -e REFLECTION_RESOURCE_DEEP_SCAN=skip \
      "$CONTAINER" python3 "$monitor" snapshot \
      --data-dir /data \
      --runtime-root / \
      --output /data/apps/reflection/inputs/resource-snapshot.json \
      --history /data/apps/reflection/resource-history.jsonl \
      --state /data/apps/reflection/resource-monitor-state.json \
      >/dev/null 2>&1; then
    ok "Reflection resource snapshot refreshed after deploy cleanup"
  else
    warn "could not refresh Reflection's resource snapshot; its next run will retry."
  fi
}
# ── end deploy disk policy helpers ────────────────────────────────────

# Pull the served frontend bundle filename out of the index.html the container
# is currently serving. Empty if the container is down or has no bundle.
#
# Probes /shell/ explicitly because the SPA lives under /shell/ since the
# manifest-scope migration (commit e451f01) — `/` 308-redirects there and
# `curl` without `-L` returns a redirect response with no <script> tag.
# We use `-L` so the same code works pre- and post-/shell/ scope.
served_bundle() {
  docker exec "$CONTAINER" sh -c "curl -fsSL '${INTERNAL_BASE}/shell/' 2>/dev/null" \
    | grep -oE 'index-[A-Za-z0-9_-]+\.js' \
    | head -n1 || true
}

# The git commit the SERVED backend reports at /api/version (baked at build
# time via the BUILD_SHA build-arg). Empty if the route is missing; "unknown"
# if the image predates the stamp or the arg wasn't passed. The backend
# analogue of served_bundle (which only sees the frontend).
served_sha() {
  docker exec "$CONTAINER" sh -c "curl -fsS '${INTERNAL_BASE}/api/version' 2>/dev/null" \
    | sed -n 's/.*"sha":"\([^"]*\)".*/\1/p' \
    | head -n1 || true
}

# A scalar field from /api/version. Parse JSON rather than grepping it: nested
# provenance objects can contain the same words and field ordering is not an
# API contract. Empty if the route/key is unavailable or not scalar.
container_version_field() {  # $1 = container, $2 = json key
  local target="$1" key="$2"
  docker exec "$target" sh -c "curl -fsS '${INTERNAL_BASE}/api/version' 2>/dev/null" \
    | python3 -c '
import json, sys
try:
  value = json.load(sys.stdin).get(sys.argv[1])
except Exception:
  raise SystemExit(1)
if value is None or isinstance(value, (dict, list)):
  raise SystemExit(1)
if isinstance(value, bool):
  print("true" if value else "false")
else:
  print(value)
' "$key" 2>/dev/null || true
}

served_version_field() {  # $1 = json key
  container_version_field "$CONTAINER" "$1"
}

# The HTTP status of the complete serviceability probe. /api/health is
# reachability only; /api/ready also requires successful database initialization,
# every mapped table/column, and a usable single-writer persistence actor.
# "000" means the container is down or curl could not reach it.
readiness_code() {
  local target="$1"
  docker exec "$target" sh -c "curl -s -o /dev/null -w '%{http_code}' '${INTERNAL_BASE}/api/ready'" 2>/dev/null || echo "000"
}

health_code() {
  docker exec "$CONTAINER" sh -c \
    "curl -s -o /dev/null -w '%{http_code}' '${INTERNAL_BASE}/api/health'" \
    2>/dev/null || echo "000"
}

ready_code() {
  readiness_code "$CONTAINER"
}

report_readiness_failure() {
  local target="${1:-$CONTAINER}" body
  body=$(docker exec "$target" sh -c "curl -sS '${INTERNAL_BASE}/api/ready'" 2>/dev/null || true)
  case "$body" in
    *'"reason":"schema_mismatch"'*)
      fail "the database schema does not match this release; run Recovery, then restart cleanly."
      ;;
    *'"reason":"database_initialization_failed"'*)
      fail "database initialization failed; run Recovery, then restart cleanly."
      ;;
    *'"reason":'*)
      fail "the persistence service is not ready."
      ;;
    '')
      fail "the readiness endpoint could not be reached."
      ;;
    *)
      fail "the readiness endpoint returned an unrecognized failure."
      ;;
  esac
  if [ -n "$body" ]; then
    printf '    /api/ready: %s\n' "$body" >&2
  fi
}

# Tell already-open PWAs to reload after a successful frontend rebuild.
#
# A PWA that was already open never learns a fresh bundle exists — it keeps
# running the old shell until the user closes and reopens it. The Shell's
# system-event stream already handles a
# `shell_rebuilt` event (frontend/src/components/Shell/Shell.jsx — it
# fades out and reloads), and POST /api/notify already broadcasts that
# event type to every open Shell's /api/events/system subscription. The
# only missing link is firing it; deploy never did. We fire it here,
# AFTER the deploy verification gate, so open PWAs auto-reload onto the new
# bundle.
#
# Auth: /api/notify requires an owner JWT. The entrypoint mints a full
# owner-scoped service token at /data/service-token.txt (90-day, carries
# the owner's token_epoch) for exactly this kind of in-container call —
# `get_current_owner` accepts it. A docker-exec curl sends no
# Sec-Fetch-Site / Origin, so reject_cross_site passes it through.
#
# Best-effort: a failure here must not fail an otherwise-healthy deploy —
# the worst case is the pre-fix behaviour (open PWAs reload on next
# manual open). We log a warning and continue.
broadcast_shell_rebuilt() {
  docker exec "$CONTAINER" sh -c '
    tok=$(cat /data/service-token.txt 2>/dev/null) || exit 1
    [ -n "$tok" ] || exit 1
    curl -fsS -o /dev/null \
      -X POST "'"${INTERNAL_BASE}"'/api/notify" \
      -H "Authorization: Bearer $tok" \
      -H "Content-Type: application/json" \
      -d "{\"type\":\"shell_rebuilt\"}"
  ' 2>/dev/null
}

run_deploy_canary() {
  [ "${DEPLOY_CANARY:-0}" = "1" ] || return 0
  info "DEPLOY_CANARY=1: sending throwaway chat turn and waiting for a reply"
  if docker exec "$CONTAINER" sh -c '
    set -eu
    base="'"${INTERNAL_BASE}"'"
    tok=$(cat /data/service-token.txt 2>/dev/null) || exit 2
    [ -n "$tok" ] || exit 2
    chat_id=""
    cleanup() {
      [ -n "${chat_id:-}" ] || return 0
      curl -fsS -o /dev/null \
        -X DELETE "$base/api/chats/$chat_id" \
        -H "Authorization: Bearer $tok" || true
    }
    trap cleanup EXIT
    chat_json=$(curl -fsS \
      -X POST "$base/api/chats" \
      -H "Authorization: Bearer $tok" \
      -H "Content-Type: application/json" \
      -d "{\"title\":\"Deploy canary\",\"messages\":[]}")
    chat_id=$(printf "%s" "$chat_json" | python3 -c "
import json, sys
print(json.load(sys.stdin)[\"id\"])
")
    curl -fsS -o /dev/null \
      -X POST "$base/api/chats/$chat_id/messages" \
      -H "Authorization: Bearer $tok" \
      -H "Content-Type: application/json" \
      -d "{\"content\":\"reply ok\"}"
    for _i in $(seq 1 90); do
      status_json=$(curl -fsS \
        -H "Authorization: Bearer $tok" \
        "$base/api/chats/$chat_id?limit=10")
      if printf "%s" "$status_json" | python3 -c "
import json, sys
d = json.load(sys.stdin)
if d.get(\"running\"):
  sys.exit(1)
for m in d.get(\"messages\") or []:
  if m.get(\"role\") != \"assistant\":
    continue
  if (m.get(\"content\") or \"\").strip() or m.get(\"blocks\"):
    sys.exit(0)
sys.exit(1)
"; then
        exit 0
      fi
      sleep 1
    done
    exit 1
  '; then
    ok "deploy canary passed — throwaway SDK turn completed"
  else
    docker exec "$CONTAINER" sh -c '
      set -eu
      base="'"${INTERNAL_BASE}"'"
      tok=$(cat /data/service-token.txt 2>/dev/null) || exit 0
      [ -n "$tok" ] || exit 0
      curl -fsS -o /dev/null \
        -X POST "$base/api/notifications/send" \
        -H "Authorization: Bearer $tok" \
        -H "Content-Type: application/json" \
        -d "{\"title\":\"Deploy canary failed\",\"body\":\"Check provider auth, rate/usage limits, /api/debug/status, and container logs.\"}" \
        || true
    ' 2>/dev/null || true
    warn "deploy canary FAILED — deploy remains live, but chat turns may be unhealthy."
    warn "Check provider auth, rate/usage limits, /api/debug/status, and container logs."
  fi
}

# Docker's restart counter for the live container, as an integer. This is the
# real "is the new image actually crash-looping?" signal: the preflight already
# proved the image BOOTS in a scratch box, so during cutover a climbing
# RestartCount means the container died and Docker is restarting it (a genuine
# boot failure → roll back now), whereas a steady count that simply hasn't
# served /api/health yet is a slow-but-healthy boot under memory pressure (keep
# waiting). Returns -1 if inspect fails so a transient inspect error can't be
# mistaken for "no restarts."
container_restart_count() {
  docker inspect -f '{{.RestartCount}}' "$CONTAINER" 2>/dev/null || echo "-1"
}

# The installed controller owns the physical app identity after admission:
# per-attempt names intentionally are not `mobius`. Discovery is read-only and
# verified against the root-owned worker index; never import a checkout worker.
manual_controller_id() {
  python3 -c '
import json,re,sys
try:
    value=json.load(sys.stdin)
    cid=value["container_id"]
    assert re.fullmatch(r"[0-9a-f]{64}",cid)
    assert value["state"] == sys.argv[1]
    print(cid)
except Exception:
    raise SystemExit("installed controller returned no verified container identity")
' "$1"
}
if [ "$HELPER_MANAGED" = 1 ]; then
  if [ "$EUID" -ne 0 ] || [ ! -f "$MANUAL_CONTROLLER" ] ||
     [ -L "$MANUAL_CONTROLLER" ]; then
    fail "the installed controller requires a privileged deploy and a root-pinned manual-cutover adapter"
    exit 1
  fi
  if ! _discovery=$(python3 -I -S "$MANUAL_CONTROLLER" discover); then
    fail "the installed controller cannot verify the active app; refusing direct Compose"
    exit 1
  fi
  if ! CONTAINER=$(printf '%s' "$_discovery" | manual_controller_id active); then exit 1; fi
  unset _discovery
fi

# ── --check shortcut: verification-only, no deploy ─────────────────────
if [ "$CHECK_ONLY" = "1" ]; then
  step "[check] verifying ${CONTAINER}"
  hash=$(served_bundle)
  info "bundle: ${hash:-<none>}"
  sha=$(served_sha)
  info "backend sha: ${sha:-<none>}"
  runtime_state=$(served_version_field protected_runtime_state)
  info "protected runtime: ${runtime_state:-<unavailable>}"
  code=$(docker exec "$CONTAINER" sh -c "curl -s -o /dev/null -w '%{http_code}' '${INTERNAL_BASE}/api/health'" 2>/dev/null || echo "000")
  info "internal /api/health: ${code}"
  rcode=$(ready_code)
  info "internal /api/ready:  ${rcode}"
  if [ -n "$PUBLIC_URL" ]; then
    pcode=$(curl -sk -o /dev/null -w '%{http_code}\n' "$PUBLIC_URL" || echo "000")
    info "public  /api/health: ${pcode}  (${PUBLIC_URL})"
  fi
  exit 0
fi

# ── deploy lock: serialize concurrent deploys ───────────────────────────
# Multiple Claude sessions run against this repo. Two deploys to the same
# container at once race (recreate clobbers, half-built frontend dist). Take
# a non-blocking per-target flock; the fd stays open for the script's life
# and releases on exit. (--check above skips this — it doesn't deploy.)
# A privileged invocation must never resolve HOME/XDG_CACHE_HOME: sudo can
# retain either, and `install -d` does not repair an existing user-owned dir.
# Keep its lock below a fixed root-owned parent instead. The parent is not
# writable by unprivileged users, so validation and open cannot be raced by
# one. Open read/write without truncating an existing inode.
initialize_deploy_lock() {
  if [ "$EUID" -eq 0 ]; then
    DEPLOY_LOCK_PARENT=/run
    local parent_mode
    parent_mode=$(stat -c '%a' -- "$DEPLOY_LOCK_PARENT")
    if [ -L "$DEPLOY_LOCK_PARENT" ] || [ ! -d "$DEPLOY_LOCK_PARENT" ] ||
       [ "$(stat -c '%u' -- "$DEPLOY_LOCK_PARENT")" != 0 ] ||
       (( (8#$parent_mode & 0022) != 0 )); then
      fail "deploy lock parent must be root-owned and not writable by users: $DEPLOY_LOCK_PARENT"
      return 1
    fi
    DEPLOY_LOCK_DIR="$DEPLOY_LOCK_PARENT/mobius-deploy"
    if [ -L "$DEPLOY_LOCK_DIR" ]; then
      fail "deploy lock directory is a symlink: $DEPLOY_LOCK_DIR"
      return 1
    fi
    if [ ! -e "$DEPLOY_LOCK_DIR" ]; then
      mkdir -m 0700 -- "$DEPLOY_LOCK_DIR"
    fi
    if [ -L "$DEPLOY_LOCK_DIR" ] || [ ! -d "$DEPLOY_LOCK_DIR" ] ||
       [ "$(stat -c '%u:%a' -- "$DEPLOY_LOCK_DIR")" != '0:700' ]; then
      fail "deploy lock directory must be root-owned mode 0700: $DEPLOY_LOCK_DIR"
      return 1
    fi
    DEPLOY_LOCK="$DEPLOY_LOCK_DIR/deploy-${TARGET}.lock"
    if [ -L "$DEPLOY_LOCK" ] || { [ -e "$DEPLOY_LOCK" ] && [ ! -f "$DEPLOY_LOCK" ]; }; then
      fail "deploy lock must be a regular file, not a symlink: $DEPLOY_LOCK"
      return 1
    fi
    if [ -e "$DEPLOY_LOCK" ] &&
       [ "$(stat -c '%u:%a' -- "$DEPLOY_LOCK")" != '0:600' ]; then
      fail "deploy lock must be root-owned mode 0600: $DEPLOY_LOCK"
      return 1
    fi
    local previous_umask
    previous_umask=$(umask)
    umask 077
    exec 9<>"$DEPLOY_LOCK"
    umask "$previous_umask"
    if [ ! -f "$DEPLOY_LOCK" ] ||
       [ "$(stat -c '%u:%a' -- "$DEPLOY_LOCK")" != '0:600' ]; then
      fail "deploy lock changed during open: $DEPLOY_LOCK"
      return 1
    fi
  else
    # Preserve the ordinary per-user lock contract for non-root/test deploys.
    DEPLOY_LOCK_DIR="${XDG_CACHE_HOME:-$HOME/.cache}/mobius"
    install -d -m 0700 "$DEPLOY_LOCK_DIR"
    DEPLOY_LOCK="$DEPLOY_LOCK_DIR/deploy-${TARGET}.lock"
    exec 9<>"$DEPLOY_LOCK"
  fi
}
initialize_deploy_lock
if command -v flock >/dev/null 2>&1; then
  if ! flock -n 9; then
    fail "another ${TARGET} deploy is already running (lock: ${DEPLOY_LOCK})."
    fail "wait for it to finish (check 'docker ps' / the other session) and retry."
    exit 1
  fi
fi

# ── prod guardrail ──────────────────────────────────────────────────────
# Refuse to run if the configured CONTAINER name isn't actually running.
# (`mobius` is the default; an operator targeting a renamed container
# would otherwise silently no-op or pick up the wrong thing.)
step "[0/4] checking ${CONTAINER} is reachable"
intent "docker inspect ${CONTAINER}"
if ! docker inspect -f '{{.State.Running}}' "$CONTAINER" 2>/dev/null | grep -q true; then
  fail "container '${CONTAINER}' is not running"
  fail "this script only refreshes an existing container; bring it up first with:"
  if [ "$TARGET" = "prod" ]; then
    fail "  docker compose up -d"
  else
    fail "  docker compose -p mobius-test -f docker-compose.test.yml up -d"
  fi
  exit 1
fi
before_hash=$(served_bundle)
info "current bundle: ${before_hash:-<none>}"
info "target: ${C_BOLD}${TARGET}${C_RESET} (${CONTAINER})"

# Capture the CURRENTLY-RUNNING image so we can roll back to it if the new
# build fails its post-cutover health check. A build can succeed yet
# crash-loop at runtime (a SyntaxError fails Python at import, not
# `docker build` — exactly the 2026-05-30 conflict-marker outage), and the
# recreate has already replaced the live container by the time we notice.
# ── deploy image identity
# PREV_IMAGE is the immutable ID of what is serving now. IMAGE_TAG is the
# stable tag Compose resolves for THIS deploy, which can intentionally differ
# from the old container's Config.Image during a one-time tag migration. Using
# the Compose tag everywhere is load-bearing: otherwise preflight can boot the
# old image and rollback can re-tag a reference Compose never recreates.
PREV_IMAGE=$(docker inspect -f '{{.Image}}' "$CONTAINER" 2>/dev/null || echo "")
RUNNING_CID=$(docker inspect -f '{{.Id}}' "$CONTAINER" 2>/dev/null || echo "")
RUNNING_IMAGE_REF=$(
  docker inspect -f '{{.Config.Image}}' "$CONTAINER" 2>/dev/null || echo ""
)
RUNNING_CONFIG_HASH=$(
  docker inspect -f \
    '{{ index .Config.Labels "com.docker.compose.config-hash" }}' \
    "$CONTAINER" 2>/dev/null || echo ""
)
if [ -z "$RUNNING_CID" ] || [ -z "$PREV_IMAGE" ]; then
  fail "could not snapshot the running container identity; refusing to deploy"
  exit 1
fi

# The per-user deploy lock does not serialize the root replacement helper.
# Refuse an unprivileged helper-managed production deploy before an expensive
# build. Do not elevate automatically or alter the helper's private lock.
preflight_helper_deploy_privilege() {
  local state=/var/lib/mobius-rebuild config=/etc/mobius-rebuild
  [ "$TARGET" = "prod" ] || return 0
  if [ -e "$state" ] || [ -L "$state" ] || \
     [ -e "$config" ] || [ -L "$config" ]; then
    if [ "$EUID" -ne 0 ]; then
      fail "the root replacement helper is installed; run this production deployment with sudo from a trusted checkout, or use the Settings helper"
      return 1
    fi
  fi
}

# Take its *existing* private lock only after build/preflight, immediately
# before touching the live app or cutover ledger. FD 8 stays open through
# health verification, receipt finalization, and any rollback. Never create
# or chmod the helper's lock from this unprivileged deployment script.
acquire_helper_replacement_fence() {
  local state=/var/lib/mobius-rebuild config=/etc/mobius-rebuild
  local lock="$state/replace.lock" journal="$state/transaction.json"
  local owner mode
  [ "$TARGET" = "prod" ] || return 0
  if [ ! -e "$state" ] && [ ! -L "$state" ] && \
     [ ! -e "$config" ] && [ ! -L "$config" ]; then
    return 0  # no root helper installed on this host
  fi
  if [ ! -d "$state" ] || [ -L "$state" ] || \
     [ ! -f "$lock" ] || [ -L "$lock" ]; then
    fail "the root replacement helper is present but its private lock is unavailable; ask the host administrator to inspect $lock"
    return 1
  fi
  if ! read -r owner mode < <(stat -c '%u %a' "$state" 2>/dev/null) || \
     [ "$owner" != 0 ] || (( (8#$mode & 077) != 0 )); then
    fail "the root replacement helper state is not root-private; refusing to cut over"
    return 1
  fi
  if ! read -r owner mode < <(stat -c '%u %a' "$lock" 2>/dev/null) || \
     [ "$owner" != 0 ] || (( (8#$mode & 077) != 0 )); then
    fail "the root replacement lock is not root-private; refusing to cut over"
    return 1
  fi
  if ! exec 8<>"$lock"; then
    fail "cannot open $lock; run this deployment with the host privileges needed for the root helper, or ask the host administrator"
    return 1
  fi
  if ! flock -n 8; then
    fail "the root replacement helper owns $lock; wait for it to settle, then retry the deployment"
    return 1
  fi
  if [ -e "$journal" ] || [ -L "$journal" ]; then
    fail "the root replacement helper has a pending transaction at $journal; reconcile it before deploying"
    return 1
  fi
}

revalidate_live_snapshot() {
  local cid image ref config_hash
  cid=$(docker inspect -f '{{.Id}}' "$CONTAINER" 2>/dev/null) || cid=""
  image=$(docker inspect -f '{{.Image}}' "$CONTAINER" 2>/dev/null) || image=""
  ref=$(docker inspect -f '{{.Config.Image}}' "$CONTAINER" 2>/dev/null) || ref=""
  config_hash=$(docker inspect -f \
    '{{ index .Config.Labels "com.docker.compose.config-hash" }}' \
    "$CONTAINER" 2>/dev/null) || config_hash=""
  if [ -z "$cid" ] || [ "$cid" != "$RUNNING_CID" ] || \
     [ "$image" != "$PREV_IMAGE" ] || \
     [ "$ref" != "$RUNNING_IMAGE_REF" ] || \
     [ "$config_hash" != "$RUNNING_CONFIG_HASH" ]; then
    fail "the live ${CONTAINER} changed during build/preflight; no cutover was attempted. Re-run deploy from a fresh snapshot"
    return 1
  fi
}
# Ask Compose once instead of duplicating the prod and test defaults here. This
# also honors an image configured in .env before we freeze the result for the
# preflight, cutover, and rollback paths.
if ! IMAGE_TAG=$(docker compose "${COMPOSE_ARGS[@]}" config --images app); then
  fail "could not resolve the app image from the rendered Compose configuration"
  exit 1
fi
if [ -z "$IMAGE_TAG" ] || [[ "$IMAGE_TAG" == *$'\n'* ]]; then
  fail "Compose resolved an invalid app image: ${IMAGE_TAG:-<empty>}"
  exit 1
fi
export MOBIUS_IMAGE="$IMAGE_TAG"
info "deploy image: ${IMAGE_TAG}; rollback source: ${PREV_IMAGE:0:19}… (running ref: ${RUNNING_IMAGE_REF:-<unknown>})"

# --skip-build means reuse what is serving now. Refuse to repoint Compose at a
# stale same-named tag when the live container was created under an older tag.
if [ "$SKIP_BUILD" = "1" ]; then
  TARGET_IMAGE=$(docker image inspect -f '{{.Id}}' "$IMAGE_TAG" 2>/dev/null || true)
  if [ -z "$PREV_IMAGE" ] || [ "$TARGET_IMAGE" != "$PREV_IMAGE" ]; then
    fail "--skip-build target ${IMAGE_TAG} is not the image serving in ${CONTAINER}; run the normal build"
    exit 1
  fi
fi
# ── end deploy image identity
ROLLBACK_TAG=""
PREVIOUS_ROLLBACK_IMAGE=""
if [ -n "$IMAGE_TAG" ]; then
  ROLLBACK_TAG=$(rollback_tag_for_image "$IMAGE_TAG")
  PREVIOUS_ROLLBACK_IMAGE=$(
    docker image inspect -f '{{.Id}}' "$ROLLBACK_TAG" 2>/dev/null || true
  )
fi

# Best-effort restore of the previous image after a failed cutover. Called
# as `attempt_rollback || true`, which disables errexit inside the function,
# so a failing docker step here can't itself abort the script. It is
# BEST-EFFORT, not guaranteed: each docker step is explicitly guarded so a
# failure is reported (not silently swallowed by the surrounding `|| true`),
# and we `--force-recreate` so compose can't no-op when the resolved image
# digest looks unchanged. A tag-succeeds-then-recreate-fails path can leave
# the tag pointing at the old image while the broken container still runs —
# hence the loud failure message for manual follow-up.
#
# Deliberately NOT presence-gated: rollback only fires when the cutover already
# FAILED its health probe, i.e. prod is broken and serving nothing. Waiting for
# an owner turn to drain there would prolong an outage; restoring the last-good
# image immediately is the correct emergency action. presence_gate() guards the
# routine cutover/restart paths, never this recovery path.
attempt_rollback() {
  if [ -z "$PREV_IMAGE" ] || [ -z "$IMAGE_TAG" ]; then
    fail "no previous image captured — cannot auto-roll back; recover ${CONTAINER} manually."
    return 1
  fi
  # The accepted handoff is one-boot by design. If the replacement boot never
  # became serviceable, root explicitly re-arms the same receipt for the
  # rollback boot; an unrelated later restart can never inherit it.
  rearm_chat_cutover || true
  warn "auto-rolling back ${CONTAINER} to the previous image (${IMAGE_TAG} = ${PREV_IMAGE:0:19}…)"
  # With an external edge proxy on 80/443, an unselected recreate would also
  # start the bundled caddy service, whose port bindings collide with the
  # edge and fail the rollback exactly when it must not. Select the services
  # this script manages in that topology; a self-hosted (bundled-caddy)
  # rollback keeps the full-project recreate.
  local rollback_services=()
  if external_prod_caddy_running; then rollback_services=(app); fi
  intent "docker tag ${PREV_IMAGE} ${IMAGE_TAG} && docker compose ${COMPOSE_ARGS[*]} up -d --force-recreate ${rollback_services[*]}"
  if ! docker tag "$PREV_IMAGE" "$IMAGE_TAG"; then
    fail "rollback: could not re-tag ${IMAGE_TAG} → ${PREV_IMAGE:0:19}… — recover ${CONTAINER} manually."
    return 1
  fi
  if ! docker compose "${COMPOSE_ARGS[@]}" up -d --force-recreate "${rollback_services[@]}"; then
    fail "rollback: 'compose up -d --force-recreate' failed — recover ${CONTAINER} manually."
    return 1
  fi
  for i in $(seq 1 "$CUTOVER_WAIT_SECONDS"); do
    code=$(docker exec "$CONTAINER" sh -c "curl -s -o /dev/null -w '%{http_code}' '${INTERNAL_BASE}/api/health'" 2>/dev/null || echo "000")
    if [ "$code" = "200" ]; then
      finalize_chat_cutover || true
      ok "rolled back — ${CONTAINER} healthy on the previous image again"
      return 0
    fi
    sleep 1
  done
  fail "rollback did not restore health within ${CUTOVER_WAIT_SECONDS}s — manual intervention required."
  return 1
}

# Wait for a live-container probe to return 200, then roll back + exit if it
# never does. Consolidates the four formerly-near-identical cutover waits so
# the window is honest and configurable in ONE place. Args:
#   $1 probe function (must echo an HTTP status)
#   $2 success label   (e.g. "healthy", "serviceable")
#   $3 failure summary (printed before rollback, names what didn't come up)
#   $4 optional diagnostic function to run before rollback
#
# Two behaviors replace the old `for i in $(seq 1 120); … if [ "$i" = "30" ]`
# loops, whose 120 bound was dead code: the i==30 trap rolled back at 30s, so
# despite the "waiting up to 120s" message a slow-but-healthy boot false-failed
# at 30s (card 116). Now:
#   1. Configurable window — poll up to CUTOVER_WAIT_SECONDS (default 120), so a
#      slow real-data boot under memory pressure has room to bind before we
#      give up; override upward on a thrashing host.
#   2. Adaptive early rollback — if Docker's RestartCount climbs above where it
#      sat when the wait began, the container is genuinely crash-looping (not
#      just slow), so roll back immediately instead of burning the full window.
#      The preflight already proved the image boots, so a restart here is a real
#      runtime failure (bad migration on the populated volume, OOM-kill), worth
#      catching fast — while a steady count keeps waiting through a slow boot.
wait_for_cutover() {
  local probe="$1" ok_label="$2" fail_summary="$3" diagnostic="${4:-}"
  local code="000" baseline_restarts now_restarts i
  baseline_restarts=$(container_restart_count)
  for i in $(seq 1 "$CUTOVER_WAIT_SECONDS"); do
    code=$("$probe")
    if [ "$code" = "200" ]; then
      ok "${ok_label} after ${i}s"
      return 0
    fi
    # Crash-loop detection: a RestartCount that climbs CRASH_RESTART_THRESHOLD
    # above the baseline means the container died and Docker restarted it
    # repeatedly — a genuine boot failure, not a slow bind. A SINGLE extra
    # restart is tolerated: this host OOM-bounces a recreated container once and
    # self-heals, so a delta of 1 isn't proof of a loop. Roll back only once the
    # delta reaches the threshold, rather than wait out the whole window. Guard
    # against the -1 inspect-error sentinel so a transient inspect hiccup
    # doesn't trip a false crash-loop verdict.
    now_restarts=$(container_restart_count)
    if [ "$now_restarts" -ge 0 ] 2>/dev/null &&
       [ "$baseline_restarts" -ge 0 ] 2>/dev/null &&
       [ $((now_restarts - baseline_restarts)) -ge "$CRASH_RESTART_THRESHOLD" ]; then
      fail "${fail_summary} (last: ${code}); ${CONTAINER} restarted $((now_restarts - baseline_restarts))× — it is crash-looping, not just slow."
      [ -z "$diagnostic" ] || "$diagnostic"
      attempt_rollback || true
      exit 1
    fi
    sleep 1
  done
  fail "${fail_summary} after ${CUTOVER_WAIT_SECONDS}s (last: ${code}) — the new image is not serving."
  [ -z "$diagnostic" ] || "$diagnostic"
  attempt_rollback || true
  exit 1
}

# ── prod source-safety guard ────────────────────────────────────────────
# The project pin above stops worktree junk, but a worktree (or a stale
# checkout) builds ITS branch. Warn + confirm so prod always ships the
# deliberate release on origin/main.
if [ "$TARGET" = "prod" ]; then
  if [ -f "$REPO_ROOT/.git" ]; then
    warn "running from a git worktree (${REPO_ROOT})."
    warn "prod normally deploys ${PLATFORM_RELEASE_LABEL}; a worktree builds its own branch."
    confirm_yes "deploy prod from this worktree anyway?" || { fail "aborted — use the main checkout"; exit 1; }
  fi
  if git -C "$REPO_ROOT" rev-parse --git-dir >/dev/null 2>&1; then
    # Pull origin/main forward so the ancestor + tip
    # comparisons below see the real remote state, not a stale local ref.
    # Best-effort: an offline fetch leaves the prior tracking ref. Record
    # whether it succeeded so the behind-release guard never treats a cached
    # ref as fresh.
    fetch_ok=0
    if git -C "$REPO_ROOT" fetch --no-tags origin -q \
      "+refs/heads/main:$PLATFORM_RELEASE_TRACKING_REF" 2>/dev/null; then
      fetch_ok=1
    fi

    # ── unpushed-commit guard (the headline structural fix) ───────────────
    # You can only deploy code that is ALREADY on the selected release. A deploy
    # from a commit that is not there ships code the NEXT normal deploy
    # silently REVERTS — the "deployed-but-unpushed → reverted" class. Assert
    # HEAD is contained in (an ancestor of) that ref and refuse otherwise.
    # `--allow-unpushed` / ALLOW_UNPUSHED=1 is the documented escape hatch for a
    # deliberate emergency hotfix: it downgrades the abort to a loud warning
    # (safe-by-default, with an explicit override — not a hard wall).
    head_sha=$(git -C "$REPO_ROOT" rev-parse HEAD 2>/dev/null || echo "")
    release_sha=$(git -C "$REPO_ROOT" rev-parse "${PLATFORM_RELEASE_TRACKING_REF}^{commit}" 2>/dev/null || echo "")
    if [ -z "$release_sha" ]; then
      warn "couldn't resolve ${PLATFORM_RELEASE_LABEL} (no network/remote?) — skipping the"
      warn "unpushed-commit guard; confirm you're on the current pushed release."
    elif ! git -C "$REPO_ROOT" merge-base --is-ancestor HEAD "$PLATFORM_RELEASE_TRACKING_REF" 2>/dev/null; then
      if [ "$ALLOW_UNPUSHED" = "1" ]; then
        warn "HEAD $(git -C "$REPO_ROOT" rev-parse --short HEAD) is NOT on ${PLATFORM_RELEASE_LABEL} — deploying anyway (--allow-unpushed)."
        warn "PUSH IT to ${PLATFORM_RELEASE_BRANCH} ASAP: the next normal deploy will REVERT this prod build until you do."
      else
        fail "HEAD $(git -C "$REPO_ROOT" rev-parse --short HEAD) is not on ${PLATFORM_RELEASE_LABEL} (not an ancestor of $(git -C "$REPO_ROOT" rev-parse --short "$PLATFORM_RELEASE_TRACKING_REF"))."
        fail "Deploying an unpushed commit means the NEXT normal deploy silently REVERTS it"
        fail "(the deployed-but-unpushed → reverted class). Push it first:"
        fail "    git push origin HEAD:${PLATFORM_RELEASE_BRANCH}"
        fail "then re-run. For a deliberate emergency hotfix, pass --allow-unpushed (or ALLOW_UNPUSHED=1)"
        fail "and push to ${PLATFORM_RELEASE_BRANCH} immediately after."
        exit 1
      fi
    fi

    # ── behind-origin/main guard (selected release; marker kept for tests) ─
    # The unpushed guard above refuses a checkout that is AHEAD of / DIVERGED
    # from the selected release. This refuses the OPPOSITE failure: a checkout
    # that is strictly BEHIND it. deploy-prod builds from the WORKING TREE, so
    # a behind checkout bakes a STALE image — it lacks pushed release commits,
    # so the deploy silently REVERTS everyone's pushed work (served frontend
    # regresses to an old bundle). This is the recurring "sibling deployed from
    # a stale checkout" prod incident, and the single most common cause of it.
    #
    # Condition is STRICTLY BEHIND, not merely "not an ancestor": HEAD IS an
    # ancestor of the release AND the release is NOT an ancestor of HEAD. We
    # require BOTH so the guard never fires on a DIVERGED checkout — diverged is
    # owned by the unpushed guard above (exit 1, with its own --allow-unpushed
    # messaging). A bare `! is-ancestor release HEAD` would also catch
    # diverged, which collides with the unpushed guard when the operator passed
    # --allow-unpushed (it warns-and-continues on diverged, then we'd wrongly
    # relabel it "behind"). The two-sided test keeps the guards disjoint:
    #   HEAD==release       → both ancestor checks true  → PASS (no-op)
    #   HEAD ahead/unpushed → release IS ancestor        → PASS (unpushed concern)
    #   strictly behind     → only HEAD-is-ancestor true → BLOCK
    #   diverged            → HEAD-is-ancestor false     → PASS here (unpushed owns)
    # We hard-block (exit 2, distinct from the unpushed guard's exit 1 so callers
    # can tell the two apart). --allow-stale / ALLOW_STALE=1 is the escape hatch
    # for a DELIBERATE rollback to an older release. prod-only: scoped to
    # TARGET==prod by the enclosing `if`; the test target deploys throwaway
    # checkouts. release_sha empty means the block above already warned +
    # skipped, so this only runs when the selected release is known.
    # This trusts the local tracking ref only after the exact fetch succeeds.
    # The legacy main channel retains its offline-warning behavior; managed
    # non-main releases already hard-failed above instead of trusting cache.
    if [ -n "$release_sha" ] && [ "$fetch_ok" = "1" ] &&
       git -C "$REPO_ROOT" merge-base --is-ancestor HEAD "$PLATFORM_RELEASE_TRACKING_REF" 2>/dev/null &&
       ! git -C "$REPO_ROOT" merge-base --is-ancestor "$PLATFORM_RELEASE_TRACKING_REF" HEAD 2>/dev/null; then
      behind_count=$(git -C "$REPO_ROOT" rev-list --count "HEAD..$PLATFORM_RELEASE_TRACKING_REF" 2>/dev/null || echo "?")
      if [ "$ALLOW_STALE" = "1" ]; then
        warn "checkout is BEHIND ${PLATFORM_RELEASE_LABEL} by ${behind_count} commit(s) — deploying anyway (--allow-stale)."
        warn "this is a ROLLBACK: you are reverting newer pushed work. Confirm that's intended."
      else
        fail "checkout is BEHIND ${PLATFORM_RELEASE_LABEL}: HEAD $(git -C "$REPO_ROOT" rev-parse --short HEAD) is missing ${behind_count} commit(s) that are on ${PLATFORM_RELEASE_LABEL} $(git -C "$REPO_ROOT" rev-parse --short "$PLATFORM_RELEASE_TRACKING_REF")."
        fail "deploy-prod builds from the working tree, so deploying this STALE checkout"
        fail "would bake an old image and silently REVERT everyone's pushed work."
        fail "Bring the checkout current first, then re-run:"
        fail "    git fetch && git rebase ${PLATFORM_RELEASE_LABEL}"
        fail "For a DELIBERATE rollback to an older release, pass --allow-stale (or ALLOW_STALE=1)."
        exit 2
      fi
    elif [ -n "$release_sha" ] && [ "$fetch_ok" != "1" ]; then
      # The release resolved from a CACHED ref but the pre-guard fetch failed, so
      # the ref may be stale: a checkout that matches it could still be behind the
      # TRUE remote. Don't hard-block an offline deploy (offline-is-a-warning
      # contract) — make the unverified staleness explicit instead.
      warn "could not fetch origin (offline?) — the behind-release staleness check"
      warn "is UNVERIFIED (ran against a possibly-stale cached ${PLATFORM_RELEASE_LABEL} ref)."
      warn "Confirm you're current with the true remote before trusting this deploy."
    fi

    # ── clean-tree guard ──────────────────────────────────────────────────
    # deploy-prod builds from the CHECKOUT (docker's build context = the working
    # tree, not HEAD), so uncommitted changes ship code that is on NO commit at
    # all — strictly worse than an unpushed commit (it can't even be pushed as
    # is). Refuse a dirty tree unless the same override is set.
    # `git status --porcelain` (not `diff --quiet`) so UNTRACKED files also count:
    # docker's build context includes them, so a stray/sibling untracked file
    # under a COPYed path (e.g. backend/app) ships to prod exactly like a
    # modified one. Gitignored files (.env, .pm/, dist) don't show, so this
    # only trips on genuine would-ship content.
    if [ -n "$(git -C "$REPO_ROOT" status --porcelain 2>/dev/null)" ]; then
      if [ "$ALLOW_UNPUSHED" = "1" ]; then
        warn "working tree is DIRTY — deploying uncommitted changes anyway (--allow-unpushed)."
        warn "These changes are on no commit; commit + push to ${PLATFORM_RELEASE_BRANCH} ASAP."
      else
        fail "working tree is dirty — deploy-prod builds from the checkout, so this would"
        fail "ship uncommitted code that is on no commit (the next deploy reverts it)."
        fail "Commit + push to ${PLATFORM_RELEASE_BRANCH} first, or pass --allow-unpushed for an emergency hotfix."
        exit 1
      fi
    fi

    # Existing pushed-but-not-at-tip advisory (kept).
    if [ -n "$head_sha" ] && [ -n "$release_sha" ] && [ "$head_sha" != "$release_sha" ]; then
      warn "HEAD $(git -C "$REPO_ROOT" rev-parse --short HEAD) != ${PLATFORM_RELEASE_LABEL} $(git -C "$REPO_ROOT" rev-parse --short "$PLATFORM_RELEASE_TRACKING_REF" 2>/dev/null) — you may deploy an older release commit."
      confirm_yes "deploy this non-tip checkout to prod?" || { fail "aborted"; exit 1; }
    fi
  fi
fi

preflight_helper_deploy_privilege

# ── step 1: build (with cache-prune guard) ─────────────────────────────
if [ "$SKIP_BUILD" = "1" ]; then
  step "[1/4] SKIPPED docker compose build (--skip-build)"
else
  step "[1/4] docker compose build"
  # Refuse to build source that still carries unresolved merge-conflict
  # markers. A sibling once committed `<<<<<<< HEAD` into apps.py and
  # deployed it — the image crash-looped on a SyntaxError and prod went
  # 502. A sub-second grep is the cheapest possible backstop against
  # shipping a half-resolved merge to prod.
  intent "scanning build source for merge-conflict markers"
  if markers=$(grep -rlIE '^(<<<<<<<|>>>>>>>) ' backend/app backend/scripts frontend/src skill 2>/dev/null) && [ -n "$markers" ]; then
    fail "unresolved merge-conflict markers in:"
    printf '%s\n' "$markers" | sed 's/^/    /' >&2
    fail "resolve them before building (this exact class 502'd prod once)."
    exit 1
  fi
  ok "build source is conflict-free"
  if [ "$TARGET" = "prod" ]; then
    if check_build_disk; then
      ok "host has enough free space for the build"
    else
      disk_rc=$?
      exit "$disk_rc"
    fi
  fi
  # Bake the commit being deployed into the image (→ GET /api/version), so
  # the verify step + future --check can confirm the served backend matches.
  # compose reads BUILD_SHA from the env via `args: BUILD_SHA: ${BUILD_SHA:-…}`.
  # docker build includes the WORKING TREE, not just HEAD — so if the tree is
  # dirty, mark the SHA `-dirty` rather than claim an exact commit it isn't.
  _sha="$(git -C "$REPO_ROOT" rev-parse HEAD 2>/dev/null || echo unknown)"
  # `git status --porcelain` (not `diff --quiet HEAD`) so UNTRACKED files count
  # too — docker's build context includes them, so an untracked source file
  # would otherwise let the stamp claim a clean commit the image isn't.
  if [ "$_sha" != "unknown" ] && [ -n "$(git -C "$REPO_ROOT" status --porcelain 2>/dev/null)" ]; then
    _sha="${_sha}-dirty"
  fi
  export BUILD_SHA="$_sha"
  # The commit's date (YYYY-MM-DD) → a human "version · date" line in Settings.
  # For a DIRTY (--allow-unpushed) build the working tree is NOT HEAD, so HEAD's
  # commit date would mislabel uncommitted code with an older date — stamp the
  # build date (today, UTC) instead so the date matches what actually shipped.
  case "$_sha" in
    *-dirty) export BUILD_DATE="$(date -u +%Y-%m-%d)" ;;
    *) export BUILD_DATE="$(git -C "$REPO_ROOT" show -s --format=%cs HEAD 2>/dev/null || echo unknown)" ;;
  esac
  if [ "${MOBIUS_USE_LOCAL_PLATFORM_SOURCE:-0}" = "1" ]; then
    case "$_sha" in
      *-dirty)
        fail "MOBIUS_USE_LOCAL_PLATFORM_SOURCE=1 requires a clean committed checkout"
        exit 1
        ;;
    esac
    export MOBIUS_LOCAL_PLATFORM_SHA="$_sha"
    _local_base="$(git -C "$REPO_ROOT" merge-base HEAD "$PLATFORM_RELEASE_TRACKING_REF" 2>/dev/null || true)"
    if ! printf '%s' "$_local_base" | grep -Eq '^[0-9a-fA-F]{40}$'; then
      fail "could not identify the public base for the local platform commit"
      exit 1
    fi
    if [ "$_local_base" = "$_sha" ]; then
      fail "local platform source has no commits beyond ${PLATFORM_RELEASE_LABEL}; disable MOBIUS_USE_LOCAL_PLATFORM_SOURCE"
      exit 1
    fi
    export MOBIUS_LOCAL_PLATFORM_BASE_SHA="$_local_base"
    export MOBIUS_LOCAL_PLATFORM_DATE="$BUILD_DATE"
  fi
  BUILT_THIS_RUN=1
  info "baking BUILD_SHA=${BUILD_SHA:0:18}… (${BUILD_DATE}) into the image"
  intent "docker compose ${COMPOSE_ARGS[*]} build"
  if ! confirm_yes "${C_YELLOW}slow step (5-15 min, has OOM'd before).${C_RESET} proceed?"; then
    fail "aborted by user at build step"
    exit 1
  fi
  # Keep exactly one last-known-good image before compose reuses IMAGE_TAG for
  # the new build. Once the currently-running image is pinned, the superseded
  # rollback is no longer in the retained rollback set and can be removed. This
  # must happen before `docker compose build`: a failed build must not strand an
  # untagged old rollback image whose ID is forgotten on the next run.
  if [ -n "$PREV_IMAGE" ] && [ -n "$ROLLBACK_TAG" ]; then
    intent "docker tag ${PREV_IMAGE} ${ROLLBACK_TAG}"
    if ! docker tag "$PREV_IMAGE" "$ROLLBACK_TAG"; then
      fail "could not pin the running image as ${ROLLBACK_TAG}; refusing to build without a rollback target."
      exit 1
    fi
    ok "running image pinned as the one rollback target"
    if ! remove_superseded_rollback_image; then
      fail "could not verify bounded rollback retention; refusing to build while an image identity could be lost."
      exit 1
    fi
  fi
  if [ "${MOBIUS_USE_LOCAL_PLATFORM_SOURCE:-0}" = "1" ]; then
    LOCAL_SOURCE_CONTEXT="$(mktemp -d "${TMPDIR:-/tmp}/mobius-platform-source.XXXXXX")"
    git -C "$REPO_ROOT" bundle create "$LOCAL_SOURCE_CONTEXT/platform.bundle" \
      HEAD "^${MOBIUS_LOCAL_PLATFORM_BASE_SHA}"
    git -C "$REPO_ROOT" bundle verify \
      "$LOCAL_SOURCE_CONTEXT/platform.bundle" >/dev/null
    export MOBIUS_LOCAL_PLATFORM_CONTEXT="$LOCAL_SOURCE_CONTEXT"
  fi
  docker compose "${COMPOSE_ARGS[@]}" build
  cleanup_local_source_context
  ok "image rebuilt"
fi

# ── preflight: boot the new image in a scratch container before cutover ──
# A green `docker build` does NOT mean the image RUNS: a SyntaxError fails at
# Python import, a missing dep at uvicorn start, a bad migration at lifespan —
# none of which `build` catches (this is exactly the 2026-05-30 conflict-marker
# outage: the build succeeded, the container crash-looped). Step [2/4] below
# replaces the LIVE container before we learn that, leaving the rollback as the
# only net and prod blinking 502 for its duration. So first boot the freshly-
# built image in an ISOLATED scratch container: if it can't serve /api/health
# AND /api/ready, abort with the live container UNTOUCHED — no blink, no
# rollback needed. Only runs when we built an image this run; --skip-build
# reuses the already-live (already-proven) image, which needs no pre-check.
if [ "$BUILT_THIS_RUN" = "1" ] && [ -n "$IMAGE_TAG" ]; then
  step "[preflight] boot the new image in a scratch container"
  # Naming the scratch box arms its removal in the EXIT trap from here on.
  PREFLIGHT_CONTAINER="${CONTAINER}-preflight-$$"
  # Sweep any scratch box a previously-killed run left behind (best-effort).
  docker ps -aq --filter "name=^${CONTAINER}-preflight-" \
    | xargs -r docker rm -f >/dev/null 2>&1 || true
  # Any 32+ char key satisfies the settings validator; the scratch box has a
  # fresh tmpfs DB and serves no authenticated request, so a throwaway key is
  # correct here — we are testing "does the image boot", not prod auth.
  _pf_sk=$(python3 -c 'import secrets; print(secrets.token_hex(32))' 2>/dev/null \
    || echo "preflight-throwaway-key-at-least-32-chars-not-for-real-use")
  # tmpfs /data → never reads or writes the prod volume; no published port →
  # no host collision; source is the image’s baked seed, with no remote update. IMAGE_TAG is the tag compose just rebuilt
  # in place, so this runs the about-to-be-deployed image.
  intent "docker run -d --name ${PREFLIGHT_CONTAINER} (tmpfs /data, no port) ${IMAGE_TAG}"
  docker run -d \
    --name "$PREFLIGHT_CONTAINER" \
    --init \
    --restart no \
    --tmpfs /data:mode=0755 \
    -e "SECRET_KEY=${_pf_sk}" \
    -e "DATABASE_URL=sqlite:////data/db/preflight.db" \
    -e "DATA_DIR=/data" \
    -e "DOMAIN=localhost" \
    -e "FRONTEND_ORIGIN=http://localhost" \
    -e "MOEBIUS_SKIP_BOOTSTRAP=1" \
    "$IMAGE_TAG" >/dev/null
  # Poll liveness then writer-readiness via `docker exec` (same probe as the
  # live waits below). The scratch box cold-starts (tmpfs, no warm page cache)
  # and can spend close to a minute on first-run setup on the memory-tight
  # host, so keep this longer than the live cutover waits.
  _pf_live=0
  info "waiting up to ${PREFLIGHT_WAIT_SECONDS}s for preflight ${INTERNAL_BASE}/api/health"
  for i in $(seq 1 "$PREFLIGHT_WAIT_SECONDS"); do
    code=$(docker exec "$PREFLIGHT_CONTAINER" sh -c "curl -s -o /dev/null -w '%{http_code}' '${INTERNAL_BASE}/api/health'" 2>/dev/null || echo "000")
    if [ "$code" = "200" ]; then ok "preflight /api/health: 200 after ${i}s"; _pf_live=1; break; fi
    sleep 1
  done
  if [ "$_pf_live" != "1" ]; then
    fail "preflight: the new image never served /api/health 200 in ${PREFLIGHT_WAIT_SECONDS}s (last: ${code})."
    fail "it crash-loops at boot — the LIVE ${CONTAINER} was NOT touched. Last 40 log lines:"
    docker logs "$PREFLIGHT_CONTAINER" --tail 40 2>&1 | sed 's/^/    /' >&2 || true
    exit 1
  fi
  _pf_ready=0
  info "waiting up to ${PREFLIGHT_WAIT_SECONDS}s for preflight ${INTERNAL_BASE}/api/ready"
  for i in $(seq 1 "$PREFLIGHT_WAIT_SECONDS"); do
    rcode=$(readiness_code "$PREFLIGHT_CONTAINER")
    if [ "$rcode" = "200" ]; then ok "preflight /api/ready: 200 after ${i}s"; _pf_ready=1; break; fi
    sleep 1
  done
  if [ "$_pf_ready" != "1" ]; then
    fail "preflight: the new image's /api/ready never returned 200 in ${PREFLIGHT_WAIT_SECONDS}s (last: ${rcode})."
    report_readiness_failure "$PREFLIGHT_CONTAINER"
    fail "the LIVE ${CONTAINER} was NOT touched. Last 40 log lines:"
    docker logs "$PREFLIGHT_CONTAINER" --tail 40 2>&1 | sed 's/^/    /' >&2 || true
    exit 1
  fi
  _pf_runtime=$(container_version_field "$PREFLIGHT_CONTAINER" protected_runtime_state)
  if [ "$_pf_runtime" != "current" ]; then
    fail "preflight: protected runtime parity is '${_pf_runtime:-unavailable}', not current."
    fail "the image does not contain the same protected bytes as its served platform source."
    fail "the LIVE ${CONTAINER} was NOT touched. Last 40 log lines:"
    docker logs "$PREFLIGHT_CONTAINER" --tail 40 2>&1 | sed 's/^/    /' >&2 || true
    exit 1
  fi
  ok "preflight protected runtime: current"
  # Freeze source from the exact image that passed preflight, not a remote ref
  # that can move during cutover. Fresh volumes seed this same baked clone.
  INSTALLED_SOURCE_SHA=$(docker exec "$PREFLIGHT_CONTAINER" git -C /app/platform-baked rev-parse HEAD)
  if ! [[ "$INSTALLED_SOURCE_SHA" =~ ^[0-9a-f]{40}$ ]]; then
    fail "the preflighted image has no verifiable source revision"
    exit 1
  fi
  presence_gate "cutover (recreate ${CONTAINER})"
  acquire_helper_replacement_fence
  revalidate_live_snapshot
  if docker inspect "$CONTAINER" >/dev/null 2>&1; then
    step "install the image's reviewed source before container replacement"
    source_bundle=$(mktemp)
    container_bundle="/tmp/mobius-deploy-source-$$.bundle"
    # Image seeds are shallow. Export complete history from the build checkout,
    # but only after proving it still names the exact preflighted image source.
    if [ "$(git -C "$REPO_ROOT" rev-parse HEAD)" != "$INSTALLED_SOURCE_SHA" ] ||
       [ "$(git -C "$REPO_ROOT" rev-parse --is-shallow-repository)" != "false" ]; then
      rm -f "$source_bundle"
      fail "source transfer requires a complete checkout still at the image's reviewed commit"
      fail "restore that checkout (unshallow if necessary), then retry; no container was replaced"
      exit 1
    fi
    if ! git -C "$REPO_ROOT" bundle create "$source_bundle" HEAD ||
       ! docker exec -i -u mobius "$CONTAINER" sh -c 'cat > "$1"' sh "$container_bundle" < "$source_bundle"; then
      rm -f "$source_bundle"
      fail "could not transfer the reviewed source; live container was not replaced"
      exit 1
    fi
    rm -f "$source_bundle"
    if ! docker exec -i -u mobius -w /data/platform/backend "$CONTAINER" python3 - \
      --bundle "$container_bundle" --target "$INSTALLED_SOURCE_SHA" \
      < "$REPO_ROOT/backend/scripts/install_platform_release.py"; then
      docker exec -u mobius "$CONTAINER" rm -f "$container_bundle" || true
      fail "source installation did not complete; resolve it before retrying this deployment"
      fail "the live container has not been replaced"
      exit 1
    fi
    docker exec -u mobius "$CONTAINER" rm -f "$container_bundle"
  fi
  cleanup_preflight_container
  ok "preflight passed — the new image is serviceable; cutting over"
elif [ "$SKIP_BUILD" = "1" ]; then
  info "preflight skipped (--skip-build): reusing the already-live image; nothing new to pre-check"
fi

# ── step 2: recreate container with the new image ──────────────────────
step "[2/4] docker compose up -d (recreates ${CONTAINER})"
if [ "$BUILT_THIS_RUN" != "1" ]; then
  presence_gate "cutover (recreate ${CONTAINER})"
  acquire_helper_replacement_fence
  revalidate_live_snapshot
fi
TARGET_IMAGE=$(docker image inspect -f '{{.Id}}' "$IMAGE_TAG" 2>/dev/null || true)
FORCE_APP_RECREATE=0
if [ "$HELPER_MANAGED" = 1 ]; then
  # Freeze the exact rendered topology, including the selected edge overlay,
  # before the installed worker journals and drains. It will validate /data,
  # networks, project and both immutable image identities under replace.lock.
  if ! [[ "$TARGET_IMAGE" =~ ^sha256:[0-9a-f]{64}$ ]]; then
    fail "the manual controller requires an immutable target image ID"
    exit 1
  fi
  MANUAL_EXPECTED_SHA="${BUILD_SHA:-}"
  if [ "$BUILT_THIS_RUN" != 1 ]; then MANUAL_EXPECTED_SHA=$(served_sha); fi
  if ! [[ "$MANUAL_EXPECTED_SHA" =~ ^[0-9a-f]{40}$ ]]; then
    fail "the manual controller requires an exact 40-hex source revision"
    exit 1
  fi
  MANUAL_TOPOLOGY=$(umask 077; mktemp /var/lib/mobius-rebuild/manual-topology.XXXXXXXX.json)
  if ! docker compose "${COMPOSE_ARGS[@]}" config --format json >"$MANUAL_TOPOLOGY"; then
    fail "could not freeze the rendered manual deployment topology"
    exit 1
  fi
  # The adapter takes replace.lock itself and revalidates the source. Close
  # our descriptor first: taking a second flock while holding it can deadlock.
  exec 8>&-
  if ! _manual_result=$(python3 -I -S "$MANUAL_CONTROLLER" cutover \
      --source-cid "$RUNNING_CID" --source-image "$PREV_IMAGE" \
      --target-image "$TARGET_IMAGE" --expected-sha "$MANUAL_EXPECTED_SHA" \
      --resolved-compose "$MANUAL_TOPOLOGY"); then
    fail "installed controller could not settle the manual replacement; inspect its root journal/status, never retry direct Compose"
    exit 1
  fi
  if ! CONTAINER=$(printf '%s' "$_manual_result" | manual_controller_id succeeded); then exit 1; fi
  unset _manual_result
  rm -f -- "$MANUAL_TOPOLOGY"; MANUAL_TOPOLOGY=""
  ok "controller verified the exact admitted container ${CONTAINER:0:12}"
  # The app outcome is durable and served now. A proxy failure must not roll
  # it back, re-arm its consumed handoff or reach the app through Compose.
  if ! reconcile_bundled_proxy; then
    fail "the verified app replacement ${CONTAINER:0:12} stays live; public routing may still use the previous proxy"
    fail "repair only the proxy: docker compose ${COMPOSE_ARGS[*]} up -d --no-deps caddy (from ${REPO_ROOT})"
    fail "then complete the skipped frontend rebuild: docker exec -u mobius ${CONTAINER} bash /app/scripts/rebuild_shell.sh"
    fail "finally rerun with --check; that mode verifies only and does not rebuild the frontend"
    exit 1
  fi
else
if [ "$TARGET" = "prod" ] && [ -n "$TARGET_IMAGE" ] && \
   compose_recreation_needed "$TARGET_IMAGE"; then
  if cutover_supported; then
    info "preparing exact active-chat continuation for the replacement boot"
    if ! prepare_chat_cutover; then
      fail "the Host cutover handoff was not accepted; the live container was not replaced."
      fail "The drained worker self-recovers through an ordinary restart if the Host abandons this cutover."
      exit 1
    fi
    ok "active chats parked and bound to the exact replacement boot"
  else
    warn "the running image predates the external-cutover helper; this one replacement uses the legacy presence gate."
    warn "After this image is live, later Host replacements preserve active chats automatically."
  fi
fi
if external_prod_caddy_running; then
  info "external edge-caddy owns ports 80/443; updating app service"
  ensure_edge_network
  docker rm -f "${CONTAINER}-caddy-1" >/dev/null 2>&1 || true
  recreate_args=()
  [ "$FORCE_APP_RECREATE" = "1" ] && recreate_args=(--force-recreate)
  intent "docker compose ${COMPOSE_ARGS[*]} up -d ${recreate_args[*]} app"
  if ! docker compose "${COMPOSE_ARGS[@]}" up -d "${recreate_args[@]}" app; then
    fail "container replacement command failed before health verification"
    attempt_rollback || true
    exit 1
  fi
else
  recreate_args=()
  [ "$FORCE_APP_RECREATE" = "1" ] && recreate_args=(--force-recreate app)
  intent "docker compose ${COMPOSE_ARGS[*]} up -d ${recreate_args[*]}"
  if ! docker compose "${COMPOSE_ARGS[@]}" up -d "${recreate_args[@]}"; then
    fail "container replacement command failed before health verification"
    attempt_rollback || true
    exit 1
  fi
fi
info "waiting up to ${CUTOVER_WAIT_SECONDS}s for ${INTERNAL_BASE}/api/health"
wait_for_cutover \
  "health_code" \
  "healthy" \
  "health check never returned 200"

# Liveness alone is not enough: the database schema and persistence writer must
# both be serviceable. Give the complete readiness contract the same budget.
info "waiting up to ${CUTOVER_WAIT_SECONDS}s for ${INTERNAL_BASE}/api/ready"
wait_for_cutover "ready_code" "serviceable" \
  "readiness check never returned 200" \
  "report_readiness_failure"

# Readiness means startup reconciliation has consumed the exact authorization.
# Retire the root receipt now; it remains available only through this point so
# an unhealthy first boot can explicitly authorize one rollback boot.
finalize_chat_cutover || true
fi  # helper-managed production is owned by the installed controller above

run_deploy_canary

# ── step 2b: install the rendered edge fragment ────────────────────────
# After the app is verified healthy so a failed cutover never ships new
# routing, but before step 4's public checks so they exercise the fragment
# this deploy just rendered.
if external_prod_caddy_running; then
  step "[2b/4] install edge fragment"
  install_edge_fragment
fi

# ── step 3: rebuild the served platform frontend ───────────────────────
# The authoritative frontend source and dist now live in /data/platform. After
# explicit installation prepares the clone, rebuild that tree in place; do not copy
# from /app/shell-src, and do not touch any leftover legacy shell directory.
# StaticFiles keeps serving the same dist path, so no extra restart is needed
# after the swap.
step "[3/4] rebuild /data/platform/frontend"
intent "docker exec -u mobius ${CONTAINER} bash /app/scripts/rebuild_shell.sh"
docker exec -u mobius "$CONTAINER" bash /app/scripts/rebuild_shell.sh

# ── step 4: verify bundle rotated + endpoints respond ──────────────────
step "[4/4] verify"
after_hash=$(served_bundle)
info "before: ${before_hash:-<none>}"
info "after:  ${after_hash:-<none>}"
if [ -z "$after_hash" ]; then
  fail "could not parse bundle hash from ${INTERNAL_BASE}/ — check manually"
  exit 1
fi
# An unchanged hash is EXPECTED for a backend-only deploy (no frontend
# source changed -> rebuild_shell.sh legitimately produces an identical
# bundle), so it's a warning, not a failure — the real success signals are
# the health checks below + rebuild_shell's own exit status (a hard rebuild
# failure already aborts step 3 under `set -e`). On a deploy you EXPECTED to
# change the frontend, an unchanged hash means rebuild_shell no-op'd or
# produced an identical bundle — the warning + the before/after hashes are
# the cue to investigate. (Previously this was a hard exit 1, which
# false-failed every backend-only deploy.)
if [ -n "$before_hash" ] && [ "$before_hash" = "$after_hash" ]; then
  warn "bundle hash unchanged (${after_hash})."
  warn "expected for a backend-only deploy; if you changed the frontend, check"
  warn "the build output. Container is recreated + healthy regardless."
else
  ok "bundle rotated: ${before_hash:-<none>} → ${after_hash}"
fi

# Backend version stamp: confirm the SERVED backend is the commit we built —
# the backend analogue of the bundle-hash check above (which only sees the
# frontend).
served=$(served_sha)
if [ "$BUILT_THIS_RUN" = "1" ]; then
  if [ -n "$served" ] && [ "$served" = "$BUILD_SHA" ]; then
    ok "backend sha: ${served:0:18}… (matches the commit just built)"
  elif [ -z "$served" ] || [ "$served" = "unknown" ]; then
    # The new image is healthy (checked above) but reports no/unknown SHA — the
    # BUILD_SHA build-arg didn't populate the stamp. The CODE is deployed; only
    # the provenance stamp is missing, so warn rather than fail.
    warn "backend sha is '${served:-<none>}' after a build — the BUILD_SHA arg"
    warn "didn't reach the image. Deploy is healthy; fix the arg pipeline so"
    warn "/api/version reports provenance next time."
  else
    # A DIFFERENT real commit is serving than the one we built: the recreate is
    # serving a stale/wrong image, so the deploy did NOT actually take. Fail so
    # it isn't misreported as complete.
    fail "backend sha MISMATCH: serving ${served:0:18}… but built ${BUILD_SHA:0:18}…"
    fail "the recreate is serving a different image than the one just built —"
    fail "the deploy did not take (stale tag / concurrent deploy). Investigate."
    exit 1
  fi
else
  # --skip-build: we didn't build, so don't compare against BUILD_SHA — just
  # report what's serving.
  info "backend sha: ${served:-<none>} (no build this run; not compared)"
fi

# BUILD_SHA proves image identity; this proves the protected root-started
# modules in that image match the source generation the backend reports.
protected_runtime_state=$(served_version_field protected_runtime_state)
if [ "$protected_runtime_state" = "current" ]; then
  ok "protected runtime: current"
else
  fail "protected runtime is '${protected_runtime_state:-unavailable}' after cutover."
  fail "The container is serviceable, but protected broker bytes do not match the served platform source."
  fail "Do not report this deployment complete; investigate image/source provenance."
  exit 1
fi

# Verify the frozen source release without a network lookup or a freshness
# exemption. Local overlay commits are allowed; selecting another release is not.
if [ "$TARGET" = "prod" ] && [ -n "$INSTALLED_SOURCE_SHA" ]; then
  serving_source=$(served_version_field serving_source)
  if [ "$serving_source" != "platform" ] || ! docker exec -u mobius "$CONTAINER" \
    git -C /data/platform merge-base --is-ancestor "$INSTALLED_SOURCE_SHA" HEAD; then
    fail "the running platform does not contain the source selected from the reviewed image"
    fail "do not report this deployment complete; inspect source recovery and fallback"
    exit 1
  fi
  ok "served platform contains reviewed source ${INSTALLED_SOURCE_SHA:0:18}… plus local changes"
fi

# Internal /api/health (we already checked this twice during waits, but
# repeat it in the verification block so the final summary stands alone).
code=$(docker exec "$CONTAINER" sh -c "curl -s -o /dev/null -w '%{http_code}' '${INTERNAL_BASE}/api/health'" 2>/dev/null || echo "000")
if [ "$code" = "200" ]; then
  ok "internal /api/health: ${code}"
else
  fail "internal /api/health: ${code}"
  exit 1
fi

# Complete readiness: fail if either database initialization/mapped shape or
# persistence ownership is unavailable, even though the process still answers
# the reachability probe.
rcode=$(ready_code)
if [ "$rcode" = "200" ]; then
  ok "internal /api/ready:  ${rcode}"
else
  fail "internal /api/ready:  ${rcode}"
  report_readiness_failure
  exit 1
fi

# Public endpoint check (prod only). -k so a momentarily-expired cert
# doesn't mask a healthy backend; we're checking app reachability, not
# TLS chain validity. If the operator cares about cert health, that's a
# separate concern.
if [ -n "$PUBLIC_URL" ]; then
  pcode=$(curl -sk -o /dev/null -w '%{http_code}\n' "$PUBLIC_URL" || echo "000")
  if [ "$pcode" = "200" ]; then
    ok "public  /api/health: ${pcode}  (${PUBLIC_URL})"
  else
    fail "public  /api/health: ${pcode}  (${PUBLIC_URL})"
    fail "internal is healthy but public reverse-proxy returned non-200; check Caddy."
    exit 1
  fi

  # Service gateway origin (when configured): a non-/services path must fail
  # closed with 404 — anything else means the gateway host is either not
  # routed (000/5xx) or serving shell content (200), both wrong.
  gw_origin="${MOBIUS_SERVICE_GATEWAY_ORIGIN:-}"
  if [ -n "$gw_origin" ] && [ "$gw_origin" != "http://services.invalid" ]; then
    gcode=$(curl -sk -o /dev/null -w '%{http_code}' "${gw_origin}/" || echo "000")
    if [ "$gcode" = "404" ]; then
      ok "gateway  ${gw_origin}/ fails closed: ${gcode}"
    else
      fail "gateway  ${gw_origin}/ returned ${gcode} (expected 404) — check the edge fragment + gateway routing."
      fail "If this deploy's fragment caused it: <edge>/edgectl rollback mobius restores the previously served routing."
      exit 1
    fi
  fi
fi

# Tell open PWAs to reload onto the freshly-rebuilt shell. Only now —
# the deploy is verified healthy (bundle rotated + /api/health + /api/ready
# + public reachability all green), so a reload lands on a known-good build.
# Best-effort: never fails the deploy.
step "[4b/4] notify open shells to reload"
if broadcast_shell_rebuilt; then
  ok "broadcast shell_rebuilt — open PWAs will reload onto the new bundle"
else
  warn "could not broadcast shell_rebuilt (no service token, or /api/notify"
  warn "unreachable). Deploy is healthy; open PWAs reload on next manual open."
fi

# The rollback set was bounded before the build. After a fully successful
# deploy, bound only unused build cache. Never run a host-wide image prune: a
# dangling sibling image may belong to another checkout or workload.
if [ "$BUILT_THIS_RUN" = "1" ]; then
  prune_old_build_cache
  storage=$(docker_storage_path)
  free_bytes=$(disk_available_bytes "$storage")
  if [[ "$free_bytes" =~ ^[0-9]+$ ]]; then
    info "post-cleanup host free: $(format_gib "$free_bytes") (${free_bytes} bytes)"
  fi
  report_docker_disk_usage
  if [ "$TARGET" = "prod" ]; then
    refresh_reflection_resource_snapshot
  fi
fi

printf '\n%sdeploy complete%s\n' "$C_GREEN$C_BOLD" "$C_RESET"
