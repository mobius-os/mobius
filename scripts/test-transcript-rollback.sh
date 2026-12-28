#!/usr/bin/env bash
# Real-image rollback round trip for per-message transcript storage.
#
#   scripts/test-transcript-rollback.sh <previous-image> <candidate-image>
#
# Owners update from <previous-image>, the newest published release, and can
# return to it. Both store each message as a row and share one database, so
# neither may lose or change what the other wrote. Older data is out of scope:
# the candidate refuses anything below the upgrade floor
# (backend/app/data_floor.py).
#
# Each container gets a fresh /data (its own baked code) and shares only
# /data/db, so every step reads and writes with that release's own code
# (scripts/transcript_rollback_probe.py runs inside it).
#
# 1. <previous-image> seeds typed, bulk, damaged and tombstoned chats.
# 2. the candidate reads every transcript exactly as seeded, then writes
#    through writer commands.
# 3. <previous-image> reads every chat exactly as the candidate left it, then
#    writes through its own rows.
# 4. nothing it wrote is left without rows, and its purge left nothing.
# 5. the candidate returns and nothing is lost.
#
# Transcripts are compared as canonical JSON text.
# Waits poll observable state; the CI job's timeout is the only bound.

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
  local refusal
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
    # A server that refuses its database keeps running and never becomes ready.
    refusal=$(docker exec "$name" curl -fsS http://127.0.0.1:8000/api/version 2>/dev/null \
      | python3 -c 'import json, sys; print(json.load(sys.stdin).get("degraded_reason") or "")' 2>/dev/null) || refusal=""
    [ -z "$refusal" ] || fail "the $1 container refuses to serve: $refusal"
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

echo "1. $LATEST seeds history"
round=1
start "$LATEST"
probe seed >/dev/null
probe dump > "$work/seeded.json"
docker stop "$name" >/dev/null

echo "2. the candidate reads every chat as seeded and writes"
start "$CANDIDATE"
probe dump > "$work/upgraded.json"
same "the candidate sees the previous release's transcripts" "$work/seeded.json" "$work/upgraded.json"
probe write-new >/dev/null
probe dump > "$work/candidate.json"
docker stop "$name" >/dev/null

echo "3. $LATEST reads everything and writes"
start "$LATEST"
probe dump > "$work/previous-view.json"
same "previous release sees the candidate's transcripts" "$work/candidate.json" "$work/previous-view.json"
wrote=$(probe write-old)
probe dump > "$work/previous-wrote.json"
docker stop "$name" >/dev/null

echo "4. nothing the previous release wrote is left without rows"
marks=$(offline_probe "$CANDIDATE" unconverted)
python3 - "$marks" "$wrote" <<'PY' || fail "the previous release's writes were not kept as rows: $marks (expected per $wrote)"
import json, sys
state = json.loads(sys.argv[1])
expected = json.loads(sys.argv[2])["expect_unconverted"]
assert state["unconverted"] == expected == [], (state["unconverted"], expected)
assert set(state["purged_leftovers"].values()) == {0}, state["purged_leftovers"]
PY

echo "5. the candidate returns and nothing is lost"
start "$CANDIDATE"
probe dump > "$work/final.json"
same "the candidate reads the previous release's writes" "$work/previous-wrote.json" "$work/final.json"
echo "transcript rollback: ok"
