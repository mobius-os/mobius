#!/usr/bin/env bash
# Read-only decision snapshot of one pull request, from this Möbius's snapshot
# route. 0 printed, 1 no snapshot could be read, 2 usage.
exec python3 "$(dirname "${BASH_SOURCE[0]}")/pr-snapshot.py" "$@"
