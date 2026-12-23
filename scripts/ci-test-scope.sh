#!/usr/bin/env bash
# Decide which required suites one pull request needs, from its changed files.
#
# Reads repository paths on stdin and prints backend=, frontend= and upgrade=
# as true or false, the form a GitHub step appends to $GITHUB_OUTPUT.
#
# Only pull requests are scoped. The merge queue runs every suite on the exact
# commit it merges, so a change here that breaks the other side's tests is
# caught there. A suite is left out only when every changed file belongs to the
# other side; any path this script does not know counts for both.

set -euo pipefail

paths="$(cat)"
[ -n "$paths" ] || { echo "ci-test-scope: no changed paths on stdin" >&2; exit 1; }

# Whether any changed path lies outside (-v) or inside the given pattern.
touches() {
  if grep -qE "$@" <<<"$paths"; then echo true; else echo false; fi
}

# frontend/public and the frontend lockfile stay on the backend side too: the
# server serves the app frame and runtime and compiles apps with those tools.
echo "backend=$(touches -v '^(frontend/(src|scripts)|tests)/')"
echo "frontend=$(touches -v '^backend/')"
# What an existing instance's updater runs or replaces.
echo "upgrade=$(touches '^(Dockerfile|\.dockerignore|backend/requirements\.(txt|lock)|backend/runtime/|backend/scripts/(entrypoint\.sh|install_platform_release\.py|prepare-container-cutover\.py)|backend/app/(platform_update|platform_boot|platform_activation|deployment_control|restart_util|restart_ledger|main|startup|auth)\.py|backend/app/routes/(platform|admin|auth)\.py|backend/app/(transcript_rows|chat_writer|schema_migrations|models|chat_search)\.py|scripts/(mobius-rebuild-host\.py|test-upgrade-path\.sh|test-boot-transaction\.sh|test-transcript-rollback\.sh|transcript_rollback_probe\.py|ci-test-scope\.sh)|deployment/|\.github/workflows/test\.yml)')"
