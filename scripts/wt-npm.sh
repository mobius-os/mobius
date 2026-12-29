#!/usr/bin/env bash
# Run an npm command against this checkout only when its dependency tree is
# complete and built from this exact package-lock.json.

set -uo pipefail

ROOT="$(git rev-parse --show-toplevel)" || {
  echo "wt-npm: not inside a git checkout" >&2
  exit 1
}
FRONTEND="$ROOT/frontend"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=frontend-deps.sh
source "$SCRIPT_DIR/frontend-deps.sh"

if ! command -v flock >/dev/null 2>&1 \
    || ! command -v setsid >/dev/null 2>&1; then
  echo "wt-npm: flock and setsid are required to coordinate dependency borrowing" >&2
  exit 1
fi

# Heavy-run admission, always on. A script that fans out over
# MOBIUS_TEST_CONCURRENCY (the full and coverage suites) takes the
# container-wide heavy-run lock shared with wt-pytest.sh and gets its
# concurrency from the memory actually free minus the owner's reserve; an
# inherited MOBIUS_TEST_CONCURRENCY is replaced when admitted, and
# MOBIUS_TEST_WORKERS is the explicit override. Other test scripts, including
# the :file scripts, and `exec -- node --test` take no lock but start only when
# one worker fits under the background memory line; non-test commands pass
# through. Exit 75 means "not now". See backend/scripts/heavy_test_admission.py.
# The tool is found in a checkout, not beside this script: pre-push runs a copy
# of this file from the Git hooks directory. The checkout under test comes
# first, then the main checkout (for an older branch that predates the tool).
# Admission runs before the worktree dependency lock below, so a heavy run
# waiting here never blocks focused runs.
admission_tool="$ROOT/backend/scripts/heavy_test_admission.py"
if [ ! -f "$admission_tool" ]; then
  main_checkout="$(dirname "$(git rev-parse --path-format=absolute --git-common-dir)")"
  admission_tool="$main_checkout/backend/scripts/heavy_test_admission.py"
fi
if [ -f "$admission_tool" ]; then
  HEAVY_TEST_LOCK="${MOBIUS_HEAVY_TEST_LOCK:-/tmp/mobius-heavy-tests.lock}"
  exec 8>>"$HEAVY_TEST_LOCK" || {
    echo "wt-npm: cannot open the heavy-run lock $HEAVY_TEST_LOCK" >&2
    exit 1
  }
  test_concurrency="$(python3 "$admission_tool" npm \
    --lock-fd 8 --frontend-dir "$FRONTEND" -- "$@")" || exit $?
  if [ -n "$test_concurrency" ]; then
    # Held on descriptor 8 by this wrapper and npm until they exit.
    export MOBIUS_TEST_CONCURRENCY="$test_concurrency"
  else
    exec 8>&-
  fi
else
  echo "wt-npm: heavy-run admission skipped (no heavy_test_admission.py in this or the main checkout)" >&2
fi

# A command owns the checkout's dependency path until it has finished and any
# temporary loan has been released. This prevents two agents in the same
# worktree from unlinking node_modules out from under each other.
lock_path="$(git rev-parse --path-format=absolute --git-path mobius-wt-npm.lock)" || exit 1
# Append mode never truncates a file if an abandoned or hostile symlink exists
# at this predictable Git-admin path. flock owns coordination; it writes no
# lock payload.
exec 9>>"$lock_path" || {
  echo "wt-npm: cannot open worktree dependency lock" >&2
  exit 1
}
flock 9 || {
  echo "wt-npm: cannot acquire worktree dependency lock" >&2
  exit 1
}

borrowed_modules=""
borrowed_temp=""
borrowed_owner=""
borrowed_link_identity=""
root_borrowed_modules=""
root_borrowed_temp=""
root_borrowed_owner=""
root_borrowed_link_identity=""
borrowed_proof=""
root_borrowed_proof=""
npm_pid=""
pending_signal_name=""
pending_signal_status=""

symlink_identity() {
  stat -c '%d:%i' "$1" 2>/dev/null || true
}

# A loan is one temporary node_modules symlink, tracked in four variables
# named by its prefix: <prefix>_modules (the lent tree), <prefix>_temp,
# <prefix>_owner and <prefix>_link_identity. "borrowed" lends frontend/;
# "root_borrowed" lends the repository root's, which holds the browser-test
# package.
release_loan() {
  local prefix="$1" link="$2" current_identity current_target
  local modules_var="${prefix}_modules" temp_var="${prefix}_temp"
  local owner_var="${prefix}_owner" identity_var="${prefix}_link_identity"
  local modules="${!modules_var}" temp="${!temp_var}"
  local owner="${!owner_var}" identity="${!identity_var}"

  # The temporary name is unique to this process. It can remain only when a
  # signal arrived before the atomic rename.
  if [ -n "$temp" ] && [ -L "$temp" ]; then
    current_target="$(readlink -f "$temp" 2>/dev/null || true)"
    if [ "$current_target" = "$modules" ]; then
      unlink "$temp"
    fi
  fi

  # Delete only the exact symlink inode installed by this process. Checking
  # both identity and target avoids removing a later agent's replacement.
  if [ -n "$identity" ] && [ -L "$link" ]; then
    current_identity="$(symlink_identity "$link")"
    current_target="$(readlink -f "$link" 2>/dev/null || true)"
    if [ "$current_identity" = "$identity" ] \
        && [ "$current_target" = "$modules" ]; then
      unlink "$link"
    fi
  fi

  # This private hard link pins the borrowed symlink's inode, preventing an
  # unlink-and-recreate replacement from receiving the same inode number (ABA).
  if [ -n "$owner" ] && [ -L "$owner" ] \
      && [ "$(symlink_identity "$owner")" = "$identity" ]; then
    unlink "$owner"
  fi
}

release_borrowed_modules() {
  release_loan borrowed "$FRONTEND/node_modules"
  release_loan root_borrowed "$ROOT/node_modules"
}

# lend_modules PREFIX LINK MODULES: install LINK -> MODULES for this command
# only, atomically and without replacing anything already at LINK. On failure
# nothing is left behind and the loan's variables are cleared.
lend_modules() {
  local prefix="$1" link="$2" modules="$3" attempt temp identity
  printf -v "${prefix}_modules" '%s' "$modules"
  for attempt in 1 2 3 4 5; do
    temp="$(dirname "$link")/.node_modules.borrow.${BASHPID:-$$}.$RANDOM.$attempt"
    printf -v "${prefix}_temp" '%s' "$temp"
    if ln -s "$modules" "$temp" 2>/dev/null; then
      identity="$(symlink_identity "$temp")"
      printf -v "${prefix}_link_identity" '%s' "$identity"
      printf -v "${prefix}_owner" '%s' "$temp.owner"
      if [ -n "$identity" ] && ln -P "$temp" "$temp.owner" 2>/dev/null; then
        if mv -Tn "$temp" "$link" \
            && [ "$(symlink_identity "$link")" = "$identity" ]; then
          printf -v "${prefix}_temp" '%s' ""
          return 0
        fi
        break
      fi
      unlink "$temp"
      printf -v "${prefix}_link_identity" '%s' ""
      printf -v "${prefix}_owner" '%s' ""
    fi
    printf -v "${prefix}_temp" '%s' ""
  done
  release_loan "$prefix" "$link"
  printf -v "${prefix}_modules" '%s' ""
  printf -v "${prefix}_temp" '%s' ""
  printf -v "${prefix}_owner" '%s' ""
  printf -v "${prefix}_link_identity" '%s' ""
  return 1
}

forward_signal() {
  local signal_name="$1"
  local signal_status="$2"
  if [ -z "$npm_pid" ]; then
    exit "$signal_status"
  fi
  pending_signal_name="$signal_name"
  pending_signal_status="$signal_status"
  # Bash may run a pending trap in the instruction-sized window between
  # starting the group and assigning $!. Defer forwarding until its PID is
  # known instead of releasing the loan beneath the just-started command.
  if [ "$npm_pid" = "starting" ]; then
    return
  fi
  # npm and its descendants run in a separate process group. Keep our lock and
  # dependency loan until that whole command group has received the signal and
  # stopped using the checkout.
  kill -s "$signal_name" -- "-$npm_pid" 2>/dev/null \
    || kill -s "$signal_name" "$npm_pid" 2>/dev/null \
    || true
}

# Per-command scratch for npm and Node. An agent chat's $TMPDIR is durable
# scratch on the small data volume; coverage data and the Node compile cache
# (~220 MB per run) once filled it and broke the agent's own tool output.
command_scratch=""

remove_command_scratch() {
  case "$command_scratch" in
    /tmp/mobius-wt-npm.*) rm -rf -- "$command_scratch" ;;
  esac
}

# Install cleanup before creating any path. SIGKILL cannot be trapped, but it
# leaves only a tiny symlink which a later invocation can validate and use.
trap 'release_borrowed_modules; remove_command_scratch' EXIT
trap 'forward_signal HUP 129' HUP
trap 'forward_signal INT 130' INT
trap 'forward_signal TERM 143' TERM

# find_exact_lock_install DIR [PACKAGE]: borrow candidates for DIR (this
# checkout's frontend/ or its root) are the same path in Git's registered
# worktrees, primary first. Sets exact_lock_install to the canonical
# node_modules of the first whose package-lock.json is byte-identical to DIR's
# and whose install is proven built from it (mobius_frontend_deps_status), and
# install_seen_in to the first that has PACKAGE (default: any node_modules).
# Reviews on a different lock can reuse a sibling's proven install instead of
# each allocating another ~500 MiB. Never discover candidates by walking the
# data volume or borrow a semver-only match. Every loan gets the same
# before/after proof (record_dependency_proof).
find_exact_lock_install() {
  local dir="$1" package="${2:-}" sub field other
  sub="${dir#"$ROOT"}"
  exact_lock_install=""
  install_seen_in=""
  while IFS= read -r -d '' field; do
    case "$field" in
      "worktree "*) other="${field#worktree }$sub" ;;
      *) continue ;;
    esac
    [ "$other" != "$dir" ] || continue
    [ -e "$other/node_modules${package:+/$package}" ] \
      && install_seen_in="${install_seen_in:-${field#worktree }}"
    [ -f "$dir/package-lock.json" ] || break
    [ -f "$other/package-lock.json" ] || continue
    cmp -s "$dir/package-lock.json" "$other/package-lock.json" || continue
    [ "$(mobius_frontend_deps_status "$other")" = "ready" ] || continue
    exact_lock_install="$(readlink -f "$other/node_modules" 2>/dev/null || true)"
    [ -n "$exact_lock_install" ] && return 0
  done < <(git worktree list --porcelain -z)
  return 1
}

# dependency_proof DIR: what a linked install's validation rests on: the
# canonical tree and its inode, both locks, and the install check. If any of
# it changes while npm runs, a successful command is not a trustworthy
# validation of this checkout.
dependency_proof() {
  local dir="$1" modules
  modules="$(readlink -f "$dir/node_modules" 2>/dev/null || true)"
  printf '%s|%s|%s|%s|%s\n' "$modules" \
    "$(stat -Lc '%d:%i' "$modules" 2>/dev/null || true)" \
    "$(sha256sum "$dir/package-lock.json" 2>/dev/null | awk '{print $1}')" \
    "$(sha256sum "$(dirname "$modules")/package-lock.json" 2>/dev/null | awk '{print $1}')" \
    "$(mobius_frontend_deps_status "$dir")"
}

# record_dependency_proof PREFIX DIR: keep DIR's proof in <PREFIX>_proof when
# its node_modules is a link (lent, or linked by hand), for
# dependency_proof_held after the command.
record_dependency_proof() {
  local proof=""
  [ -L "$2/node_modules" ] && proof="$(dependency_proof "$2")"
  printf -v "${1}_proof" '%s' "$proof"
}

dependency_proof_held() {
  local proof_var="${1}_proof"
  [ -z "${!proof_var}" ] || [ "$(dependency_proof "$2")" = "${!proof_var}" ]
}

status="$(mobius_frontend_deps_status "$FRONTEND")"
if [ "$status" = "missing" ] && find_exact_lock_install "$FRONTEND"; then
  if lend_modules borrowed "$FRONTEND/node_modules" "$exact_lock_install"; then
    echo "wt-npm: borrowing exact-lock dependencies for this command" >&2
  fi
  status="$(mobius_frontend_deps_status "$FRONTEND")"
fi

case "$status" in
  ready) ;;
  missing)
    echo "wt-npm: this checkout has no frontend dependency tree" >&2
    echo "  no registered worktree has a verified matching install; install only for the" >&2
    echo "  required check, then remove $FRONTEND/node_modules" >&2
    exit 2
    ;;
  lock-mismatch)
    echo "wt-npm: frontend dependencies do not match this package-lock.json" >&2
    echo "  replace a borrowed symlink or run: (cd \"$FRONTEND\" && npm ci)" >&2
    exit 3
    ;;
  incomplete)
    echo "wt-npm: this checkout's frontend dependency tree is incomplete" >&2
    echo "  repair it with: (cd \"$FRONTEND\" && npm ci)" >&2
    exit 4
    ;;
  *)
    echo "wt-npm: could not determine frontend dependency state" >&2
    exit 1
    ;;
esac

record_dependency_proof borrowed "$FRONTEND"

command_scratch="$(mktemp -d /tmp/mobius-wt-npm.XXXXXX)" || {
  echo "wt-npm: could not create command scratch under /tmp" >&2
  exit 1
}
# The compact test log is small and must outlive the command, so it stays in
# the caller's own TMPDIR while bulky scratch goes to the deleted directory.
export MOBIUS_TEST_LOG_DIR="${MOBIUS_TEST_LOG_DIR:-${TMPDIR:-/tmp}/mobius-test-logs}"
export TMPDIR="$command_scratch" NODE_COMPILE_CACHE="$command_scratch/node-compile-cache"
# Vite otherwise caches under node_modules/.vite. A borrowed tree belongs to
# another checkout or to the read-only image, so this command's cache stays in
# its own scratch (frontend/vite.config.js reads this variable).
export MOBIUS_VITE_CACHE="$command_scratch/vite-cache"
# Mounted browser tests skip without CHROME_BIN or a Playwright download. The
# image names its managed Chromium in the agent-browser config, so use that
# unless the caller chose one.
if [ -z "${CHROME_BIN:-}" ] && [ -r /app/agent-browser-config.json ]; then
  managed_chrome="$(sed -n 's/.*"executablePath"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\1/p' \
    /app/agent-browser-config.json | head -n 1)"
  if [ -n "$managed_chrome" ] && [ -x "$managed_chrome" ]; then
    export CHROME_BIN="$managed_chrome"
  fi
fi

# Whether this command runs tests: a test script, or exec/x running
# `node --test` directly (the platform update's local change tests). The same
# rule as heavy_test_admission.npm_runs_tests; a test runs both on one list.
npm_runs_tests() {
  local arg
  case "${1:-}" in
    test|t|tst) return 0 ;;
    run|run-script|rum|urn)
      shift
      for arg in "$@"; do
        case "$arg" in
          -*) ;;
          test|test:*) return 0 ;;
          *) return 1 ;;
        esac
      done
      return 1
      ;;
    exec|x)
      shift
      local -a command=("$@")
      for arg in "${!command[@]}"; do
        if [ "${command[$arg]}" = "--" ]; then
          command=("${command[@]:$((arg + 1))}")
          break
        fi
      done
      [ "${command[0]:-}" = node ] || return 1
      for arg in "${command[@]}"; do
        [ "$arg" != "--test" ] || return 0
      done
      return 1
      ;;
  esac
  return 1
}

# Whether a test run would load a mounted browser test, read from what it
# runs: frontend/package.json's scripts (with their pre/post scripts and the
# scripts they `npm run`), and the test files given. A `node --test` with a
# `$(...)` listing, a glob or extended glob (Node expands both) or no file
# that exists (Node then runs its default set; an option's value such as
# --test-name-pattern's is no file) may load any test; with files, only those
# that reach @playwright/test through their relative imports. A plain `node
# script` counts when its source runs `--test` (the lib shard runner); a
# check script such as test:structure does not. Prints yes or no; a script
# or command it cannot read counts as yes, and beside a file that exists, one
# that does not counts as no (node --test fails on it anyway).
read -r -d '' RUN_MOUNTS_PAGES_JS <<'JS'
const { existsSync, readFileSync } = await import('node:fs')
const { dirname, resolve } = await import('node:path')
const read = file => { try { return readFileSync(file, 'utf8') } catch { return null } }
const scripts = JSON.parse(read('package.json') || '{}').scripts || {}
const reachesBrowser = (file, seen = new Set()) => {
  for (const path of [file, `${file}.js`, `${file}.mjs`, `${file}/index.js`]) {
    const source = read(path)
    if (source === null) continue
    if (seen.has(resolve(path))) return false
    seen.add(resolve(path))
    for (const [, spec] of source.matchAll(/(?:\bfrom|\bimport)\s*\(?\s*['"]([^'"]+)['"]/g)) {
      if (spec === '@playwright/test') return true
      if (spec.startsWith('.') && reachesBrowser(resolve(dirname(path), spec), seen)) return true
    }
    return false
  }
  return false
}
const nodeRun = (words, extra) => {
  const operands = [...words.slice(1), ...extra].filter(word => word && !word.startsWith('-'))
  if (!words.includes('--test')) return /--test\b/.test(read(operands[0] || '') || '')
  if (words.some(word => word.startsWith('$(')) || !operands.length) return true
  // Node expands a glob operand itself, so it may name any test file.
  if (operands.some(file => /[*?[{(]/.test(file))) return true
  if (!operands.some(file => existsSync(resolve(file)))) return true
  return operands.some(file => reachesBrowser(resolve(file)))
}
const scriptRuns = (name, extra, depth = 0) => {
  const command = scripts[name]
  if (typeof command !== 'string' || depth > 20) return true
  if ([`pre${name}`, `post${name}`].some(hook => hook in scripts && scriptRuns(hook, [], depth + 1))) return true
  return command.split(/&&|\|\||[;|]/).some(segment => {
    const words = segment.trim().split(/\s+/).filter(word => word && !/^\w+=/.test(word))
    if (!words.length) return false
    if (words[0] === 'node') return nodeRun(words, extra)
    if (words[0] === 'npm' && ['run', 'run-script'].includes(words[1])) {
      const target = words.slice(2).find(word => !word.startsWith('-'))
      return !target || scriptRuns(target, [], depth + 1)
    }
    return true
  })
}
const [verb, ...rest] = process.argv.slice(1)
const named = rest.findIndex(word => !word.startsWith('-'))
const command = rest.includes('--') ? rest.slice(rest.indexOf('--') + 1) : rest
const mounts = ['test', 't', 'tst'].includes(verb) ? scriptRuns('test', [])
  : ['exec', 'x'].includes(verb) ? command[0] !== 'node' || nodeRun(command, [])
  : named < 0 || scriptRuns(rest[named], rest.slice(named + 1))
console.log(mounts ? 'yes' : 'no')
JS
run_mounts_pages() {
  local answer
  answer="$(cd "$FRONTEND" && node --input-type=module -e "$RUN_MOUNTS_PAGES_JS" "$@" 2>/dev/null)" || answer=yes
  [ "$answer" != no ]
}

# Mounted browser tests import @playwright/test from frontend/, which Node
# resolves up to the repository root's node_modules; when the package or its
# Chromium is missing they skip and the suite still reports ok. Prints ready,
# no-package, or no-browser <path>.
browser_test_status() {
  (cd "$FRONTEND" && node --input-type=module -e '
    let chromium
    try { ({ chromium } = await import("@playwright/test")) } catch { console.log("no-package"); process.exit(0) }
    const path = process.env.CHROME_BIN || chromium.executablePath()
    const { accessSync, constants } = await import("node:fs")
    try { accessSync(path, constants.X_OK); console.log("ready") } catch { console.log(`no-browser ${path}`) }
  ' 2>/dev/null) || echo "no-package"
}

if npm_runs_tests "$@" && run_mounts_pages "$@"; then
  browser_status="$(browser_test_status)"
  # A caller that reports skipped tests itself (the updater's local change
  # comparison sets MOBIUS_TEST_SKIPS_REPORTED=1) runs as it is: it is never
  # refused, and borrows no install, so it never starts Chromium.
  skips_reported=""
  [ "${MOBIUS_TEST_SKIPS_REPORTED:-}" = 1 ] && skips_reported=1
  # A checkout outside the main one (a worktree, the update's merge copy)
  # borrows the root install the way frontend/node_modules is borrowed above:
  # same lock, proven install, same before/after proof.
  browser_installed_in=""
  if [ "$browser_status" = no-package ] && [ -z "$skips_reported" ]; then
    find_exact_lock_install "$ROOT" @playwright/test
    browser_installed_in="$install_seen_in"
    if [ -n "$exact_lock_install" ] && [ ! -e "$ROOT/node_modules" ] && [ ! -L "$ROOT/node_modules" ] \
        && lend_modules root_borrowed "$ROOT/node_modules" "$exact_lock_install"; then
      echo "wt-npm: borrowing the browser-test package from $(dirname "$exact_lock_install")" >&2
      record_dependency_proof root_borrowed "$ROOT"
      browser_status="$(browser_test_status)"
    fi
  fi
  if [ "$browser_status" != ready ] && [ -n "$skips_reported" ]; then
    echo "wt-npm: mounted browser tests will be skipped; this caller reports skipped tests itself" >&2
  else
    case "$browser_status" in
      ready) ;;
      no-browser*)
        echo "wt-npm: mounted browser tests would be skipped: no Chromium at ${browser_status#no-browser }" >&2
        echo "  set CHROME_BIN to an executable Chromium, or run: (cd \"$ROOT\" && npx playwright install chromium)" >&2
        exit 6
        ;;
      *)
        if [ -n "$browser_installed_in" ]; then
          echo "wt-npm: mounted browser tests would be skipped: this checkout cannot use @playwright/test" >&2
          echo "  it is installed in $browser_installed_in, but $ROOT/node_modules is in the way, or no" >&2
          echo "  checkout has an install built from this package-lock.json; install it here with:" >&2
          echo "  (cd \"$ROOT\" && npm ci)" >&2
          echo "  install check in $browser_installed_in: $(mobius_frontend_deps_status "$browser_installed_in")" >&2
          exit 6
        fi
        # Not installed in any checkout (the image does not ship it): nothing
        # here can run these tests, and refusing would block every test run.
        echo "wt-npm: WARNING: @playwright/test is not installed in any checkout, so mounted" >&2
        echo "  browser tests will be SKIPPED, not run; install it with: (cd \"$ROOT\" && npm ci)" >&2
        ;;
    esac
  fi
fi

cd "$FRONTEND" || exit 1
# Descendants must not inherit the lock. A package script may intentionally
# daemonize; only this waiting wrapper owns the dependency-path lifecycle.
# A separate process group lets a PID-only signal to this wrapper be forwarded
# through npm to its descendants before cleanup occurs.
npm_pid="starting"
setsid npm "$@" 9>&- &
npm_pid=$!
if [ -n "$pending_signal_name" ]; then
  kill -s "$pending_signal_name" -- "-$npm_pid" 2>/dev/null \
    || kill -s "$pending_signal_name" "$npm_pid" 2>/dev/null \
    || true
fi
while true; do
  wait "$npm_pid"
  npm_status=$?
  if kill -0 "$npm_pid" 2>/dev/null; then
    continue
  fi
  break
done
if [ -n "$pending_signal_status" ]; then
  while kill -0 -- "-$npm_pid" 2>/dev/null; do
    sleep 0.05
  done
  npm_status="$pending_signal_status"
fi
npm_pid=""

if [ "$npm_status" -eq 0 ] \
    && ! { dependency_proof_held borrowed "$FRONTEND" && dependency_proof_held root_borrowed "$ROOT"; }; then
  echo "wt-npm: dependency proof changed while the command was running" >&2
  exit 5
fi

exit "$npm_status"
