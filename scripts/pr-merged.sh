#!/usr/bin/env bash
# Wait-command entry point: 0 merged, 1 silent while open, 2 diagnostic when
# closed unmerged, merged at another head, dropped from the queue (--queued),
# or the observation is broken.
exec python3 "$(dirname "${BASH_SOURCE[0]}")/pr-merged.py" "$@"
