#!/usr/bin/env bash
# Read-only decision snapshot of one pull request: GitHub state plus this
# Möbius's review and approval records. 0 every read succeeded, 2 a read failed
# (the snapshot is still printed, with the unknown parts named).
exec python3 "$(dirname "${BASH_SOURCE[0]}")/pr-snapshot.py" "$@"
