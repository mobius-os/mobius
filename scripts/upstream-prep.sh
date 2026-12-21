#!/usr/bin/env bash
# Prepare one local platform change on a fresh upstream-based checkout, privately.
#
#   scripts/upstream-prep.sh [options] <commit>...
#   scripts/upstream-prep.sh [options] --paths <path>...
#
# Creates a detached worktree at the upstream base branch's tip, carries only
# the named commits (cherry-picked in order) or the named repository-relative
# paths (their current working-tree contents, or --from REF's) onto it as local
# commits, then prints: the files changed, open upstream pull requests touching
# any of the same files, the privacy checks' result, and how to remove the
# checkout.
#
# Strictly private: it never pushes, opens or edits a pull request, or touches
# this checkout's index or files. The only network use is `git fetch` of the
# base branch (skip with --no-fetch) and a read-only `gh pr list`.
#
# Options:
#   --remote NAME   upstream remote (default: upstream, else origin)
#   --base BRANCH   upstream branch to start from (default: main)
#   --dest DIR      checkout to create (default: ../<checkout>-worktrees/upstream-prep-<time>)
#   --from REF      with --paths, take contents from REF instead of the working tree
#   --no-fetch      use the existing <remote>/<base> ref
#
# The checkout needs about the base tree's size plus a reserve of free space
# (UPSTREAM_PREP_RESERVE_MB, default 512); with less it refuses before creating
# anything. Exit codes: 0 prepared, 1 conflict or privacy failure, 2 usage,
# 3 nothing to prepare (already upstream), 75 not enough free space.

set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(git -C "$SCRIPT_DIR/.." rev-parse --show-toplevel)" || exit 2

err() { printf 'upstream-prep: %s\n' "$*" >&2; }
info() { printf 'upstream-prep: %s\n' "$*"; }
usage() {
  sed -n '3,4p' "${BASH_SOURCE[0]}" | sed 's/^# *//' >&2
  exit 2
}

# Root names that never belong in a public change, as in check-private-paths.sh
# and the guarded repair checkout's private roots and names.
PRIVATE_ROOTS=(docs demo-logs .claude .pm AGENTS.md CLAUDE.md contributions)
PRIVATE_NAMES=(.env .secret-key .recovery-secret service-token.txt .credentials.json)
SECRET_PATTERN='(gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{40,}|sk-[A-Za-z0-9_-]{32,}|xox[abprs]-[A-Za-z0-9-]{10,}|AKIA[0-9A-Z]{16}|-----BEGIN [A-Z ]*PRIVATE KEY-----)'

remote="" base="main" dest="" from="" fetch=1 mode="commits"
items=()
while [ $# -gt 0 ]; do
  case "$1" in
    --remote) remote="${2:-}"; shift 2 || usage ;;
    --base) base="${2:-}"; shift 2 || usage ;;
    --dest) dest="${2:-}"; shift 2 || usage ;;
    --from) from="${2:-}"; shift 2 || usage ;;
    --no-fetch) fetch=0; shift ;;
    --paths) mode="paths"; shift ;;
    -h|--help) usage ;;
    --) shift; items+=("$@"); break ;;
    -*) err "unknown option $1"; usage ;;
    *) items+=("$1"); shift ;;
  esac
done
[ "${#items[@]}" -gt 0 ] && [ -n "$base" ] || usage
if [ -n "$from" ] && [ "$mode" != "paths" ]; then
  err "--from applies only with --paths"
  exit 2
fi
# Every later use (git -C, cp, the cleanup) must agree on one directory.
case "$dest" in /*|"") ;; *) dest="$PWD/$dest" ;; esac

if [ -z "$remote" ]; then
  if git -C "$ROOT" remote get-url upstream >/dev/null 2>&1; then remote=upstream; else remote=origin; fi
fi
# The configured URL, not its insteadOf expansion.
remote_url="$(git -C "$ROOT" config --get "remote.$remote.url")" || { err "no remote named $remote"; exit 2; }

# Resolve everything before any side effect, so a typo creates nothing.
commits=()
if [ "$mode" = "commits" ]; then
  for item in "${items[@]}"; do
    sha="$(git -C "$ROOT" rev-parse --verify --quiet "${item}^{commit}")" || { err "not a commit: $item"; exit 2; }
    if [ "$(git -C "$ROOT" rev-list --parents -n 1 "$sha" | wc -w)" -ne 2 ]; then
      err "$item is a merge or root commit; name the ordinary commits it brings instead"
      exit 2
    fi
    commits+=("$sha")
  done
elif [ -n "$from" ]; then
  # Resolved here: a name such as HEAD would mean the new checkout's HEAD there.
  from="$(git -C "$ROOT" rev-parse --verify --quiet "${from}^{commit}")" || { err "not a commit: $from"; exit 2; }
fi

if [ "$fetch" -eq 1 ]; then
  git -C "$ROOT" fetch --quiet "$remote" "$base" || { err "could not fetch $remote $base"; exit 1; }
fi
base_sha="$(git -C "$ROOT" rev-parse --verify --quiet "refs/remotes/$remote/$base^{commit}")" \
  || { err "no ref $remote/$base; fetch it first"; exit 2; }

if [ -z "$dest" ]; then
  dest="$(dirname "$ROOT")/$(basename "$ROOT")-worktrees/upstream-prep-$(date -u +%Y%m%dT%H%M%SZ)"
fi
if [ -e "$dest" ]; then
  err "$dest already exists; choose another --dest"
  exit 2
fi

# Refuse before creating anything when the checkout would leave the volume
# nearly full: a full data volume breaks every chat on this instance.
parent="$(dirname "$dest")"
probe="$parent"
while [ ! -d "$probe" ]; do probe="$(dirname "$probe")"; done
avail_kb="$(df -Pk "$probe" | awk 'NR==2 {print $4}')"
tree_kb="$(git -C "$ROOT" ls-tree -r -l "$base_sha" | awk '$4 ~ /^[0-9]+$/ {s += $4} END {printf "%d", s / 1024 + 1}')"
need_kb=$(( tree_kb + ${UPSTREAM_PREP_RESERVE_MB:-512} * 1024 ))
if [ -z "$avail_kb" ] || [ "$avail_kb" -lt "$need_kb" ]; then
  err "refusing: $(( ${avail_kb:-0} / 1024 )) MB free under $probe, need about $(( need_kb / 1024 )) MB" \
      "(checkout $(( tree_kb / 1024 )) MB + reserve ${UPSTREAM_PREP_RESERVE_MB:-512} MB). Free space first."
  exit 75
fi

mkdir -p "$parent"
git -C "$ROOT" worktree add --detach --quiet "$dest" "$base_sha" || { err "could not create $dest"; exit 1; }
keep=0
cleanup() {
  if [ "$keep" -eq 0 ]; then
    git -C "$ROOT" worktree remove --force "$dest" >/dev/null 2>&1 || rm -rf "$dest"
  fi
}
trap cleanup EXIT

if [ "$mode" = "commits" ]; then
  for sha in "${commits[@]}"; do
    # A commit whose change upstream already has becomes empty; keep it so the
    # empty result below reports "nothing to prepare" rather than a conflict.
    if ! output="$(git -C "$dest" cherry-pick --keep-redundant-commits "$sha" 2>&1)"; then
      conflicts="$(git -C "$dest" -c core.quotePath=false diff --name-only --diff-filter=U)"
      git -C "$dest" cherry-pick --abort >/dev/null 2>&1
      if [ -z "$conflicts" ]; then
        # Not a conflict (identity, hook, lock): git's own reason says what to fix.
        err "could not cherry-pick $(git -C "$ROOT" log -1 --format='%h %s' "$sha"); nothing was kept:"
        printf '%s\n' "$output" | sed 's/^/    /' >&2
        exit 1
      fi
      err "$(git -C "$ROOT" log -1 --format='%h %s' "$sha") does not apply to $remote/$base (${base_sha:0:12})."
      while IFS= read -r f; do
        [ -n "$f" ] && printf '    conflicts: %s\n' "$f" >&2
      done <<< "$conflicts"
      err "the change depends on local history or overlaps newer upstream work; nothing was kept"
      exit 1
    fi
  done
else
  # Every file the paths name on either side: the source's files and the
  # base's, so a file deleted locally is deleted here too. NUL-separated
  # listings keep names verbatim; git quotes non-ASCII names otherwise.
  if [ -n "$from" ]; then
    mapfile -d '' -t source_files < <(git -C "$ROOT" ls-tree -r -z --name-only "$from" -- "${items[@]}")
  else
    mapfile -d '' -t source_files < <(git -C "$ROOT" ls-files -z --cached --others --exclude-standard -- "${items[@]}" \
      | while IFS= read -r -d '' f; do { [ -e "$ROOT/$f" ] || [ -L "$ROOT/$f" ]; } && printf '%s\0' "$f"; done)
  fi
  mapfile -d '' -t base_files < <(git -C "$dest" ls-files -z -- "${items[@]}")
  for f in "${base_files[@]}"; do
    printf '%s\0' "${source_files[@]}" | grep -zFxq -- "$f" || git -C "$dest" rm -q -- "$f"
  done
  if [ -n "$from" ]; then
    # The checkout shares this repository's objects; git sets content and mode.
    [ "${#source_files[@]}" -eq 0 ] || git -C "$dest" checkout -q "$from" -- "${source_files[@]}" \
      || { err "could not take the paths from $from"; exit 1; }
  else
    for f in "${source_files[@]}"; do
      mkdir -p "$dest/$(dirname "$f")"
      # -P copies a symlink as the link itself, never the file it points to.
      cp -P -p "$ROOT/$f" "$dest/$f"
      git -C "$dest" add -- "$f"
    done
  fi
  if ! git -C "$dest" diff --cached --quiet; then
    git -C "$dest" commit -q -m "Prepare ${items[*]} for upstream" || { err "could not commit the prepared paths"; exit 1; }
  fi
fi

mapfile -t changed < <(git -C "$dest" -c core.quotePath=false diff --name-only "$base_sha" HEAD)
if [ "${#changed[@]}" -eq 0 ]; then
  info "nothing to prepare: $remote/$base (${base_sha:0:12}) already has this change"
  exit 3
fi
keep=1

# --- Privacy -----------------------------------------------------------------
privacy=()
if ! history="$(cd "$dest" && "$SCRIPT_DIR/check-private-paths.sh" HEAD 2>&1)"; then
  privacy+=("$history")
fi
for f in "${changed[@]}"; do
  top="${f%%/*}"
  name="${f##*/}"
  for root in "${PRIVATE_ROOTS[@]}"; do
    [ "$top" = "$root" ] && privacy+=("private workspace path: $f")
  done
  for private in "${PRIVATE_NAMES[@]}"; do
    [ "$name" = "$private" ] && privacy+=("private file name: $f")
  done
done
# Name only the file: never echo a credential, even partly.
secret_scan="$(git -C "$dest" -c core.quotePath=false diff -U0 "$base_sha" HEAD | python3 -I -c '
import re, sys
pattern, path, found = re.compile(sys.argv[1]), None, []
for line in sys.stdin:
  if line.startswith("+++ "):
    # Git still quotes a name with quotes or control characters.
    name = line[4:].rstrip("\n")
    path = name[2:] if name.startswith("b/") else name[3:-1] if name.startswith("\"b/") else None
  elif line.startswith("+") and path and pattern.search(line) and path not in found:
    found.append(path)
print("\n".join(found))
' "$SECRET_PATTERN")" || privacy+=("the credential scan could not run")
while IFS= read -r f; do
  [ -n "$f" ] && privacy+=("credential-like text added in $f")
done <<< "$secret_scan"

# --- Open upstream pull requests touching the same files ----------------------
# Only a GitHub remote is listed, by owner/name: a URL can carry credentials.
slug=""
if [[ "$remote_url" =~ ^(https?://|ssh://)?([^@/]+@)?github\.com[:/](.+)$ ]]; then
  slug="${BASH_REMATCH[3]%/}"
  slug="${slug%.git}"
fi
overlaps="" overlap_status=2
if [ -n "$slug" ]; then
  overlaps="$(gh pr list --repo "$slug" --state open --limit 200 --json number,title,url,files 2>/dev/null \
  | python3 -I -c '
import json, sys
changed = set(sys.argv[1:])
try:
  pulls = json.load(sys.stdin)
except ValueError:
  sys.exit(1)
for pull in pulls:
  shared = sorted(changed & {f.get("path") for f in pull.get("files") or []})
  if shared:
    print("  #%s %s  %s" % (pull.get("number"), pull.get("title"), pull.get("url")))
    print("      shares: " + ", ".join(shared))
' "${changed[@]}")" && overlap_status=0 || overlap_status=1
fi

# --- Summary --------------------------------------------------------------------
echo
info "prepared on $remote/$base (${base_sha:0:12}) at $dest"
echo "Commits:"
git -C "$dest" log --format='  %h %s' "$base_sha..HEAD"
echo "Files changed:"
git -C "$dest" diff --stat=100 "$base_sha" HEAD | sed 's/^/ /'
echo "Open upstream PRs touching these files${slug:+ ($slug)}:"
if [ "$overlap_status" -eq 2 ]; then
  echo "  not listed: $remote is not a GitHub remote; check its open changes before opening a PR"
elif [ "$overlap_status" -ne 0 ]; then
  echo "  could not list them (gh unavailable, signed out or offline); check before opening a PR"
elif [ -n "$overlaps" ]; then
  printf '%s\n' "$overlaps"
else
  echo "  none"
fi
echo "Privacy:"
if [ "${#privacy[@]}" -gt 0 ]; then
  printf '  FAIL %s\n' "${privacy[@]}"
else
  echo "  OK (history, private paths and names, credential-like text)"
fi
echo "Nothing was pushed and no pull request was opened."
printf 'Remove the checkout when done: git -C %q worktree remove --force %q\n' "$ROOT" "$dest"
[ "${#privacy[@]}" -eq 0 ] || exit 1
exit 0
