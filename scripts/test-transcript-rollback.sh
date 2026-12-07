#!/usr/bin/env bash
# Real-image rollback round trip for per-message transcript storage.
#
#   scripts/test-transcript-rollback.sh <previous-image> <candidate-image>
#
# The candidate (release 2) drops chats.messages, the whole-transcript copy the
# previous release kept as a mirror of its message rows. The previous release,
# the newest published one, stores rows itself and must keep working on the
# candidate's database, so an owner can roll back to it at any time. (The
# release before message rows refuses that database by its own schema check;
# scripts/test-transcript-previous-code.py proves that, and the candidate's
# refusal of a database that still holds an unconverted chat, without Docker.)
#
# Each container gets a fresh /data and shares only /data/db, so every step
# reads and writes with that release's own code
# (scripts/transcript_rollback_probe.py runs inside it).
#
# 1. the previous release seeds typed, bulk, damaged and tombstoned chats, then
#    converts the damaged one: every chat is converted, as the candidate requires.
# 2. candidate: ready; the column, its markers and its old search index are
#    gone; every transcript is exact; then it writes through writer commands.
# 3. the previous release reads every chat exactly as the candidate left it,
#    then writes (an append, a new chat, a rename, a purge) leaving nothing behind.
# 4. the candidate returns and nothing is lost.
#
# Transcripts are compared as canonical JSON text. Waits poll observable
# state; the CI job's timeout is the only bound.

set -euo pipefail

LATEST="${1:?previous image}"
CANDIDATE="${2:?candidate image}"
ROOT=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd -P)
name="mobius-transcript-rollback-$$"
db_volume="${name}-db"
work=$(mktemp -d)

cleanup() {
  docker rm -f "$name" >/dev/null 2>&1 || true
  docker volume rm "$db_volume" >/dev/null 2>&1 || true
  rm -rf "$work"
}
trap cleanup EXIT

fail() {
  # Diagnostics first, the reason last: it then ends the step's log, where
  # readers and scripts/ci-failures.sh look, instead of scrolling out of view.
  docker logs "$name" --tail 80 >&2 2>&1 || true
  echo "transcript rollback: $*" >&2
  exit 1
}

start() {  # <image>
  docker rm -f "$name" >/dev/null 2>&1 || true
  docker run -d --name "$name" --init --restart no \
    -v "$db_volume:/data/db" \
    -e "SECRET_KEY=transcript-rollback-regression-key-0123456789" \
    -e "DATABASE_URL=sqlite:////data/db/rollback.db" \
    -e "DATA_DIR=/data" -e "DOMAIN=localhost" -e "FRONTEND_ORIGIN=http://localhost" \
    -e "MOEBIUS_SKIP_BOOTSTRAP=1" \
    "$1" >/dev/null
  until docker exec "$name" curl -fsS -o /dev/null http://127.0.0.1:8000/api/ready 2>/dev/null; do
    [ "$(docker inspect -f '{{.State.Running}}' "$name" 2>/dev/null)" = "true" ] \
      || fail "the $1 container stopped before it was ready"
    sleep 1
  done
  # A fresh /data seeds its checkout from the image, so the served code must
  # be exactly the image's own release. /api/version's "sha" names only the
  # image; the entrypoint's record names the tree uvicorn serves.
  local expected served_sha
  expected=$(docker exec "$name" git -c safe.directory='*' -C /app/platform-baked rev-parse HEAD)
  served_sha=$(docker exec "$name" cat /tmp/serving-sha)
  [ "$served_sha" = "$expected" ] || fail "the $1 container serves $served_sha, not its own $expected"
  docker cp "$ROOT/scripts/transcript_rollback_probe.py" "$name:/tmp/probe.py"
}

probe() {  # <command>: runs in the tree the server runs; any error fails at once
  local backend output
  # As the server's own user: the container has no CAP_SYS_PTRACE, so root
  # cannot read another user's /proc/<pid>/cwd. -o, not -n: the server is the
  # oldest match; a child it is starting (say, a build in the frontend folder)
  # carries the server's command line in its own cwd until it execs.
  backend=$(docker exec -u mobius "$name" sh -c 'readlink "/proc/$(pgrep -o -u mobius -f "/bin/uvicorn app\.main:app")/cwd"') \
    && [ -n "$backend" ] || fail "cannot locate the serving uvicorn process"
  if ! output=$(docker exec -u mobius -e "PROBE_ROUND=${round:-1}" -w "$backend" -e PYTHONPATH="$backend" \
      "$name" python3 /tmp/probe.py "$1" 2>"$work/probe.err"); then
    cat "$work/probe.err" >&2
    fail "probe '$1' failed in $backend"
  fi
  printf '%s\n' "$output"
}

offline_probe() {  # <image> <command>: no server running; the image's own code reads raw SQLite
  docker run --rm --entrypoint python3 -u mobius -e "PROBE_ROUND=${round:-1}" -w /app/platform-baked/backend \
    -e PYTHONPATH=/app/platform-baked/backend -e SECRET_KEY=offline-probe-key-0123456789abcdef \
    -e DATABASE_URL=sqlite:////data/db/rollback.db -e DATA_DIR=/tmp \
    -v "$db_volume:/data/db" -v "$ROOT/scripts/transcript_rollback_probe.py:/tmp/probe.py:ro" \
    "$1" /tmp/probe.py "$2"
}

converge() {  # waits only on a valid "still pending" answer
  local answer
  while :; do
    answer=$(probe pending)
    case $answer in
      '{"pending": 0}') return 0 ;;
      '{"pending": '[1-9]*'}') sleep 1 ;;
      *) fail "unexpected conversion answer: $answer" ;;
    esac
  done
}

same() {  # <label> <a.json> <b.json>: canonical text, so value types count
  python3 - "$2" "$3" "$1" <<'PY' || exit 1
import json, sys
a, b = ({k: json.dumps(v, sort_keys=True) for k, v in json.load(open(path)).items()}
        for path in sys.argv[1:3])
if a != b:
  missing = sorted(set(a) ^ set(b)); differ = sorted(k for k in set(a) & set(b) if a[k] != b[k])
  sys.exit(f"{sys.argv[3]}: mismatch; only on one side: {missing[:5]}; differing: {differ[:5]}")
PY
}

docker volume create "$db_volume" >/dev/null

echo "1. the previous release ($LATEST) seeds history and converts every chat"
start "$LATEST"
probe seed >/dev/null
probe convert >/dev/null
converge
probe dump > "$work/seeded.json"
docker stop "$name" >/dev/null

echo "2. candidate migrates, keeps every transcript and writes"
start "$CANDIDATE"
probe schema > "$work/schema.json"
python3 - "$work/schema.json" <<'PY' || fail "the candidate did not drop the whole-transcript copy: $(cat "$work/schema.json")"
import json, sys
schema = json.load(open(sys.argv[1]))
assert schema["legacy_column"] is False, schema
assert not {"chat_transcript_state", "chat_search_docs", "chat_search_state", "chat_search_fts"} & set(schema["tables"]), schema
assert "chats_messages_written" not in schema["triggers"], schema
PY
probe dump > "$work/migrated.json"
same "the candidate keeps every transcript" "$work/seeded.json" "$work/migrated.json"
probe write-new >/dev/null
probe dump > "$work/candidate.json"
docker stop "$name" >/dev/null

echo "3. $LATEST reads everything and writes"
start "$LATEST"
probe dump > "$work/previous-view.json"
same "the previous release sees the candidate's transcripts" "$work/candidate.json" "$work/previous-view.json"
wrote=$(probe write-old)
probe dump > "$work/previous-wrote.json"
docker stop "$name" >/dev/null
leftovers=$(offline_probe "$CANDIDATE" unconverted)
python3 - "$leftovers" "$wrote" <<'PY' || fail "the previous release's purge left rows behind: $leftovers"
import json, sys
state, wrote = json.loads(sys.argv[1]), json.loads(sys.argv[2])
assert set(state["purged_leftovers"].values()) == {0}, state["purged_leftovers"]
assert wrote["expect_unconverted"] == [], wrote
PY

echo "4. the candidate returns and nothing is lost"
start "$CANDIDATE"
probe dump > "$work/final.json"
same "the candidate reads what the previous release left" "$work/previous-wrote.json" "$work/final.json"
echo "transcript rollback: ok"
