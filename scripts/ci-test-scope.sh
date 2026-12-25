#!/usr/bin/env bash
# Decide which test suites one pull request needs, from its changed files.
#
# Reads repository paths on stdin and prints backend=, frontend=, upgrade= and
# browser= as true or false, the form a GitHub step appends to $GITHUB_OUTPUT.
#
# Only pull requests are scoped. The merge queue runs the first three on the exact
# commit it merges, so a change here that breaks the other side's tests is
# caught there. A suite is left out only when every changed file belongs to the
# other side; any path this script does not know counts for both. A few tests do
# read the other side's sources. Counting those files for both sides would run
# everything for about half of the frontend changes, so the queue covers them.

set -euo pipefail

paths="$(cat)"
[ -n "$paths" ] || { echo "ci-test-scope: no changed paths on stdin" >&2; exit 1; }

# Whether any changed path matches the pattern (with -v: does not match it).
# Only grep's own "no match" is a no; an error stops the script.
touches() {
  local status=0
  grep -qE "$@" <<<"$paths" || status=$?
  case "$status" in
    0) echo true ;;
    1) echo false ;;
    *) return "$status" ;;
  esac
}

# frontend/public and the frontend lockfile stay on the backend side too: the
# server serves the app frame and runtime and compiles apps with those tools.
backend=$(touches -v '^(frontend/(src|scripts)|tests)/')
frontend=$(touches -v '^backend/')
# What an existing instance's updater runs or replaces.
upgrade=$(touches '^(Dockerfile|\.dockerignore|backend/requirements\.(txt|lock)|backend/runtime/|backend/scripts/(entrypoint\.sh|install_platform_release\.py|prepare-container-cutover\.py)|backend/app/(platform_update|platform_boot|platform_activation|deployment_control|restart_util|restart_ledger|main|startup|auth)\.py|backend/app/routes/(platform|admin|auth)\.py|backend/app/(transcript_rows|chat_writer|schema_migrations|models|chat_search)\.py|scripts/(mobius-rebuild-host\.py|test-upgrade-path\.sh|test-boot-transaction\.sh|test-transcript-rollback\.sh|transcript_rollback_probe\.py|ci-test-scope\.sh)|deployment/|\.github/workflows/test\.yml)')

# main's merge queue leaves the browser suite to a daily run, so a change to the
# suite itself or to how it runs must prove itself on its own pull request.
browser=$(touches '^(tests/|playwright\.config\.mjs|package(-lock)?\.json|docker-compose\.test\.yml|scripts/ci-test-scope\.sh|\.github/workflows/test\.yml)')

printf 'backend=%s\nfrontend=%s\nupgrade=%s\nbrowser=%s\n' "$backend" "$frontend" "$upgrade" "$browser"
