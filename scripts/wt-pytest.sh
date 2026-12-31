#!/usr/bin/env bash
# Run the backend pytest suite from ANY worktree with the right deps.
#
# Worktrees don't get their own node_modules / backend venv, so this
# resolves both from the MAIN checkout (the same trick the pre-push hook
# uses): the locked frontend Rolldown tree + the
# shared venv for deps, while the WORKTREE's backend/ is the code under test.
# This removes the single most-repeated bit of friction — the long
# PATH=... SECRET_KEY=... venv-python incantation — and sidesteps the
# bundler-path-from-worktree trap that has caused a ~70-test false alarm
# (a missing compiler makes explicit app apply fail, which
# cascades and looks exactly like a mass regression).
#
# Usage (from anywhere inside a worktree or the main checkout):
#   scripts/wt-pytest.sh                       # full suite
#   scripts/wt-pytest.sh tests/test_foo.py -q  # a subset — args pass through
#   scripts/wt-pytest.sh backend/tests/test_foo.py -q  # repo-relative also works
#   scripts/wt-pytest.sh -k name -x            # any pytest args
#
# A full or multi-worker run is admitted by measured memory headroom and runs
# one at a time across the container; see the admission block below.
#
# An exported SECRET_KEY is kept; this script only fills it in when unset. It
# does not skip the Node dependency check: a checkout that locks different
# rolldown, acorn or eslint-scope versions is refused. For tests that never
# compile an app, set MOBIUS_WT_PYTEST_NODE_DRIFT=1 to reuse the primary
# checkout's Node tree with a warning instead.
set -uo pipefail

# Isolate the database before Python imports anything. A test module outside
# backend/tests is collected before that directory's conftest.py, so relying on
# conftest to replace an inherited production DATABASE_URL is too late: a
# module-level `from app.database import ...` has already bound the engine.
# The runtime lives on /tmp, not $TMPDIR: an agent chat's $TMPDIR is durable
# scratch on the small data volume, and a suite's databases, tmp_path trees
# and browser temp have filled that volume and broken the agent's own tool
# output. TMPDIR is pointed inside the runtime below, so everything a test
# creates through tempfile is removed with it.
TEST_SCRATCH_PARENT=/tmp
TEST_RUNTIME_ROOT="$(mktemp -d "$TEST_SCRATCH_PARENT/mobius-wt-pytest.XXXXXX")" \
  || { echo "wt-pytest: could not create isolated runtime" >&2; exit 1; }
cleanup_test_runtime() {
  case "$TEST_RUNTIME_ROOT" in
    "$TEST_SCRATCH_PARENT"/mobius-wt-pytest.*) rm -rf -- "$TEST_RUNTIME_ROOT" ;;
    *) echo "wt-pytest: refusing unsafe cleanup target: $TEST_RUNTIME_ROOT" >&2 ;;
  esac
}
trap cleanup_test_runtime EXIT
trap 'exit 129' HUP
trap 'exit 130' INT
trap 'exit 143' TERM

ROOT="$(git rev-parse --show-toplevel)" || {
  echo "wt-pytest: not inside a git checkout" >&2; exit 1; }
# Main checkout = parent of the SHARED git dir; equals $ROOT in the main
# checkout, and the real main checkout from any linked worktree.
MAIN="$(cd "$(dirname "$(git rev-parse --git-common-dir)")" && pwd 2>/dev/null)" \
  || MAIN="$ROOT"

# Make it obvious WHICH tree is under test — running from the main checkout
# silently tests `main`, not your worktree (a real this-session footgun).
if [ "$ROOT" = "$MAIN" ]; then
  echo "wt-pytest: testing the MAIN checkout (not a worktree)" >&2
else
  echo "wt-pytest: testing worktree '$(basename "$ROOT")'" >&2
fi

VENV="$MAIN/backend/.venv/bin/python"
WORKTREE_NODE_MODULES="$ROOT/frontend/node_modules"
SHARED_NODE_MODULES="$MAIN/frontend/node_modules"
CONTRIB_ROOT="$(dirname "$MAIN")/contrib"

backend_test_node_deps() {
  local frontend="$1"
  local modules="$frontend/node_modules"
  [ -x "$modules/.bin/rolldown" ] || return 1
  NODE_PATH="$modules" node -e \
    "require.resolve('acorn'); require.resolve('eslint-scope')" \
    >/dev/null 2>&1
}

# An integration worktree may carry a lockfile newer than main while another
# reviewed worktree already has that exact dependency tree installed. Reuse
# only an exact lockfile match and verify the small Node surface the backend
# tests actually execute; a full `npm ls` is a frontend-suite concern and made
# otherwise-hermetic backend tests depend on unrelated package completeness.
matching_contrib_node_modules() {
  local frontend
  [ "$ROOT" != "$MAIN" ] || return 1
  for frontend in "$CONTRIB_ROOT"/*/worktree/frontend; do
    [ "$frontend" != "$ROOT/frontend" ] || continue
    [ -f "$frontend/package-lock.json" ] || continue
    cmp -s "$ROOT/frontend/package-lock.json" "$frontend/package-lock.json" \
      || continue
    if backend_test_node_deps "$frontend"; then
      printf '%s\n' "$frontend/node_modules"
      return 0
    fi
  done
  return 1
}

# The lockfile entries of the Node packages backend tests execute (the same
# rolldown/acorn/eslint-scope surface as above) and their whole dependency
# closure, one "path version integrity" line each, using npm's nested-then-
# hoisted resolution. A dependency the lockfile cannot resolve makes the
# whole signature invalid (no output, nonzero exit): such a lockfile does not
# pin what would run, so it can never justify borrowing a tree.
backend_node_lock() {
  node -e '
    const pk = JSON.parse(require("fs").readFileSync(process.argv[1], "utf8")).packages || {};
    const find = (from, name) => {
      for (let base = from; ; base = base.slice(0, Math.max(base.lastIndexOf("/node_modules/"), 0))) {
        const key = (base ? base + "/" : "") + "node_modules/" + name;
        if (pk[key]) return key;
        if (!base) return null;
      }
    };
    const lines = new Set();
    const visit = (from, name) => {
      const key = find(from, name);
      if (!key) process.exit(1);
      const line = `${key} ${pk[key].version} ${pk[key].integrity}`;
      if (lines.has(line)) return;
      lines.add(line);
      const entry = pk[key];
      for (const dep of Object.keys({...entry.dependencies, ...entry.optionalDependencies})) visit(key, dep);
    };
    ["rolldown", "acorn", "eslint-scope"].forEach((name) => visit("", name));
    console.log([...lines].sort().join("\n"));
  ' "$1" 2>/dev/null
}

# Last resort when no installed tree has this checkout's exact lockfile (a
# bump of an unrelated frontend package, or an upstream merge into the
# branch): the primary checkout, then reviewed contrib siblings, whose lockfile
# pins the backend-executed packages exactly as this checkout does and which
# passes the same verified-surface check. A lockfile that changes those
# packages never borrows another tree, so compiler tests always run the
# versions this checkout locks.
backend_lock_matching_node_modules() {
  local frontend want have
  want="$(backend_node_lock "$ROOT/frontend/package-lock.json")" && [ -n "$want" ] \
    || return 1
  for frontend in "$MAIN/frontend" "$CONTRIB_ROOT"/*/worktree/frontend; do
    [ "$frontend" != "$ROOT/frontend" ] || continue
    have="$(backend_node_lock "$frontend/package-lock.json")" || continue
    [ "$have" = "$want" ] || continue
    if backend_test_node_deps "$frontend"; then
      printf '%s\n' "$frontend/node_modules"
      return 0
    fi
  done
  return 1
}

if backend_test_node_deps "$ROOT/frontend"; then
  NODE_MODULES="$WORKTREE_NODE_MODULES"
elif [ "$ROOT" != "$MAIN" ] \
    && cmp -s "$ROOT/frontend/package-lock.json" "$MAIN/frontend/package-lock.json" \
    && backend_test_node_deps "$MAIN/frontend"; then
  NODE_MODULES="$SHARED_NODE_MODULES"
elif NODE_MODULES="$(matching_contrib_node_modules)"; then
  echo "wt-pytest: reusing exact-lock backend-test dependencies from $(dirname "$NODE_MODULES")" >&2
elif NODE_MODULES="$(backend_lock_matching_node_modules)"; then
  echo "wt-pytest: frontend package-lock.json differs from $(dirname "$NODE_MODULES"), but it locks the backend's Node tools (rolldown, acorn, eslint-scope) identically; reusing them" >&2
elif [ "${MOBIUS_WT_PYTEST_NODE_DRIFT:-0}" = "1" ]; then
  # Opt-in only: refusing by default is what stops compiler tests from running
  # against the wrong bundler (a mass false alarm), but Python-only tests do
  # not need the locked tools.
  if ! backend_test_node_deps "$MAIN/frontend"; then
    echo "wt-pytest: MOBIUS_WT_PYTEST_NODE_DRIFT=1 needs the primary checkout's Node tools, and $MAIN/frontend/node_modules lacks them" >&2
    echo "  install them with: (cd \"$MAIN/frontend\" && npm ci)" >&2
    exit 1
  fi
  NODE_MODULES="$SHARED_NODE_MODULES"
  echo "wt-pytest: WARNING — this checkout locks different backend Node tools; tests that compile apps are not dependency-authoritative" >&2
else
  echo "wt-pytest: no verified backend Node dependencies match this worktree's locked rolldown, acorn, and eslint-scope" >&2
  echo "  install them with: (cd \"$ROOT/frontend\" && npm ci)" >&2
  echo "  or, for tests that never compile an app, rerun with MOBIUS_WT_PYTEST_NODE_DRIFT=1" >&2
  exit 1
fi
NODE_BIN_DIR="$NODE_MODULES/.bin"

# The runner changes cwd to backend/ before invoking pytest. Accept both the
# backend-relative paths documented by pytest and the natural repo-relative
# paths callers get from search output, so a harmless path prefix does not
# require a failed run and retry.
PYTEST_ARGS=()
for arg in "$@"; do
  case "$arg" in
    backend/tests | backend/tests/*) PYTEST_ARGS+=("${arg#backend/}") ;;
    *) PYTEST_ARGS+=("$arg") ;;
  esac
done

if [ -x "$VENV" ]; then
  PYTHON="$VENV"
  # The shared venv is built once and is never refreshed by a lockfile bump,
  # so an SDK upgrade would otherwise be tested against the old SDK. Name
  # every pinned package that differs (openai-codex is pinned in the
  # Dockerfile, outside the lock) and how to sync it.
  venv_drift="$("$PYTHON" -I - "$ROOT/backend/requirements.lock" "$ROOT/Dockerfile" <<'PY' 2>/dev/null || true
import re, sys
from importlib import metadata
want = {}
for line in open(sys.argv[1]):
  pin = re.match(r"([A-Za-z0-9_.-]+)==([^\s\\;]+)", line)
  if pin:
    want[pin.group(1)] = pin.group(2)
codex = re.search(r"^ARG CODEX_SDK_VERSION=(\S+)", open(sys.argv[2]).read(), re.M)
if codex:
  want["openai-codex"] = codex.group(1)
norm = lambda name: re.sub(r"[-_.]+", "-", name).lower()
have = {norm(dist.metadata["Name"]): dist.version for dist in metadata.distributions()}
for name, version in sorted(want.items()):
  if have.get(norm(name)) != version:
    print(f"  {name} {have.get(norm(name)) or 'missing'} (checkout locks {version})")
PY
)"
  if [ -n "$venv_drift" ]; then
    echo "wt-pytest: WARNING — the shared venv differs from this checkout's pins:" >&2
    printf '%s\n' "$venv_drift" >&2
    echo "wt-pytest: results are not dependency-authoritative; sync with" >&2
    echo "    \"$MAIN/backend/.venv/bin/pip\" install --require-hashes -r \"$ROOT/backend/requirements.lock\"" >&2
    echo "  and install the Dockerfile's openai-codex pin with --no-deps" >&2
  fi
elif [ "${GITHUB_ACTIONS:-}" = "true" ] \
    && python3 -c 'import pytest' >/dev/null 2>&1; then
  # Hosted CI installs this checkout's locked dependencies before running
  # pytest. Its primary checkout has no shared worktree venv or image mount,
  # but it is still the authoritative runtime for entrypoint contract tests.
  PYTHON="$(command -v python3)"
  echo "wt-pytest: shared venv absent; using the hosted CI test runtime" >&2
elif [ -r /app/requirements.lock ] \
    && python3 -c 'import pytest' >/dev/null 2>&1; then
  # The running image already carries the backend dependencies. The disposable
  # database and data paths below are established before this interpreter
  # starts, so using it through the wrapper remains isolated.
  PYTHON="$(command -v python3)"
  echo "wt-pytest: shared venv absent; using the image's Python test runtime" >&2
  if ! cmp -s "$ROOT/backend/requirements.lock" /app/requirements.lock; then
    echo "wt-pytest: WARNING — checkout requirements.lock differs from the image runtime" >&2
    echo "wt-pytest: results are useful but not dependency-authoritative; use a lock-matched venv or hosted checks" >&2
  fi
else
  echo "wt-pytest: neither shared venv nor image pytest is available" >&2
  echo "  create the shared venv once with:" >&2
  echo "    python3 -m venv \"$MAIN/backend/.venv\" \\" >&2
  echo "      && \"$MAIN/backend/.venv/bin/pip\" install --require-hashes -r \"$MAIN/backend/requirements.lock\"" >&2
  # Reserved for callers that may legitimately defer the full suite to CI.
  # Pytest itself uses only 0–5, so this cannot hide an internal pytest error.
  exit 78
fi

# Test-run admission, always on. A focused run (named test files, no -n) keeps
# its arguments and takes no lock, but starts only when one worker fits under
# the background memory line (else it waits, then exits 75). A full or
# multi-worker run takes the container-wide heavy-run lock and gets its xdist
# worker count from the memory actually free minus the owner's reserve: `-n
# auto` and `-n N` are translated into that cap, never passed through. The
# admission tool belongs to this runner's checkout, like the runner itself; it
# reads the tested checkout only to classify args.
# Descriptor 8 holds the lock until this wrapper and pytest exit (xdist
# workers do not inherit it). Exit 75 means "not now": retry, run focused
# files, or use hosted CI. See backend/scripts/heavy_test_admission.py.
HEAVY_TEST_LOCK="${MOBIUS_HEAVY_TEST_LOCK:-/tmp/mobius-heavy-tests.lock}"
RUNNER_CHECKOUT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
exec 8>>"$HEAVY_TEST_LOCK" || {
  echo "wt-pytest: cannot open the heavy-run lock $HEAVY_TEST_LOCK" >&2; exit 1; }
ADMITTED_ARGS="$TEST_RUNTIME_ROOT/admitted-args"
# The run belongs to this wrapper: room held for its start is freed when it
# exits, and all it starts inherits the per-process ceiling set on it.
MOBIUS_TEST_RUN_PID=$$ "$PYTHON" "$RUNNER_CHECKOUT/backend/scripts/heavy_test_admission.py" pytest \
  --lock-fd 8 --backend-dir "$ROOT/backend" -- ${PYTEST_ARGS[@]+"${PYTEST_ARGS[@]}"} \
  >"$ADMITTED_ARGS" || exit $?
PYTEST_ARGS=()
while IFS= read -r -d '' arg; do PYTEST_ARGS+=("$arg"); done <"$ADMITTED_ARGS"

mkdir -p "$TEST_RUNTIME_ROOT/tmp" || exit 1
cd "$ROOT/backend" || exit 1
# The worktree's backend/ is on sys.path (cwd); the venv supplies deps; the
# generated SECRET_KEY satisfies pydantic Settings for tests that build it.
# NODE_PATH exposes the same shared dependency tree to Node subprocesses whose
# scripts live in the worktree; PATH alone finds binaries but cannot satisfy a
# script-level require('acorn') or similar package import.
# GIT_CEILING_DIRECTORIES="$ROOT" stops git's upward repo discovery at this
# checkout's root, so an app-git test (.pm/096) can't walk out of its tmpdir
# and mutate this checkout's .git (flip core.bare / append "Initialize app
# repo" commits). Verified safe: no backend test relies on implicit discovery
# of the enclosing repo, and the app-git tests use explicit -C <tmp_path>.
# PYTHONDONTWRITEBYTECODE=1: the shared venv and checkout may live on /data,
# and a bytecode write there during a run trips the data-volume write guard
# (tests/data_write_guard.py) as a teardown ERROR on the first test.
TEST_ENV=(env \
  GIT_CEILING_DIRECTORIES="$ROOT" \
  PYTHONDONTWRITEBYTECODE=1 \
  DOMAIN=localhost \
  FRONTEND_ORIGIN=http://localhost:5173 \
  DATABASE_URL="sqlite:///$TEST_RUNTIME_ROOT/test.db" \
  DATA_DIR="$TEST_RUNTIME_ROOT/data" \
  MOBIUS_APP_BASE="$TEST_RUNTIME_ROOT/data/apps" \
  MOBIUS_SSO_ISSUER= \
  MOBIUS_IDENTITY_ISSUER= \
  MOBIUS_SSO_INSTANCE_ID= \
  MOBIUS_IDENTITY_BROKER_SOCKET="$TEST_RUNTIME_ROOT/no-identity-broker.sock" \
  RAILWAY_PUBLIC_DOMAIN= \
  TMPDIR="$TEST_RUNTIME_ROOT/tmp" \
  MOBIUS_TEST_RUNTIME=1 \
  MOBIUS_TEST_DATABASE_ISOLATED=1 \
  MOBIUS_TEST_ADMITTED=1 \
  MOEBIUS_SKIP_BOOTSTRAP=1 \
  API_BASE_URL=http://127.0.0.1:9 \
  PATH="$NODE_BIN_DIR:${PATH:-}" \
  MOBIUS_APP_NODE_PATH="$NODE_MODULES" \
  NODE_PATH="$NODE_MODULES${NODE_PATH:+:$NODE_PATH}" \
  SECRET_KEY="${SECRET_KEY:-$(python3 -c 'import secrets;print(secrets.token_hex(32))')}")

if [ "${#PYTEST_ARGS[@]}" -eq 0 ]; then
  "${TEST_ENV[@]}" "$PYTHON" -m pytest -p no:cacheprovider
  exit $?
fi

"${TEST_ENV[@]}" "$PYTHON" -m pytest -p no:cacheprovider \
  "${PYTEST_ARGS[@]}"
