# Undo and restore

Use this for path-scoped Git undo in `/data` or `/data/platform`, accidental
chat deletion, app restoration, local Möbius changes saved by the former Return button in Settings, and
deciding when a full owner-data backup restore is actually required.

---

## Commit agent-owned changes before they need undo

`/data/platform` and `/data` are separate Git repositories. Record the starting
revision before editing and commit only paths owned by the current task:

```bash
git -C /data/platform rev-parse HEAD
PM_COMMIT_ROOT=/data/platform pm-commit --from <starting-sha> \
  'one-line what and why' -- <exact platform paths>

git -C /data rev-parse HEAD
pm-commit --from <starting-sha> 'one-line what and why' -- <exact data paths>
```

`pm-commit` preserves unrelated staged and unstaged work and stops when another
commit touched one of the declared paths after the recorded starting revision.
Never use `git add -A` or a broad reset in either shared worktree.

To restore one path, inspect its history and take only the intended version:

```bash
git -C /data log --oneline -- shared/<path>
git -C /data restore --source=<good-sha> -- shared/<path>
```

Review the diff, then commit that exact restored path. Do not roll the whole
repository backward to repair one file.

## Bring back changes the former Return button saved

For a short time in December 2026, Settings › Updates could return to a clean
release and save the local changes. The button is gone, but each saved set is
still a commit in the platform clone, named by its time, channel and release:

```bash
git -C /data/platform for-each-ref --format='%(refname)' \
  'refs/mobius/platform-set-aside/saved-*'
git -C /data/platform diff --stat main...<saved-ref>
```

Show the partner what a set holds and let them choose it. Merge it in a
separate worktree, so a conflict never reaches the running code:

```bash
git -C /data/platform worktree add --detach "$TMPDIR/saved" main
git -C "$TMPDIR/saved" merge --no-edit <saved-ref>
# Resolve and commit any conflict here, then run the matching tests.
git -C /data/platform merge --ff-only "$(git -C "$TMPDIR/saved" rev-parse HEAD)"
git -C /data/platform worktree remove "$TMPDIR/saved"
```

If the last merge refuses, `main` moved or an uncommitted edit is in the way:
keep that work and merge the new `main` into the worktree first. Changes that
were uncommitted when they were saved come back as a commit. Backend changes
need a restart. Delete a saved ref only when the partner asks for it.

## Restore a deleted chat

Deleted chats remain recoverable for **7 days**:

```bash
mapi -X POST /api/chats/{chat_id}/recover
```

Tell the partner about the retention window when an accidental deletion is the
reason for the restore.

## Restore a deleted app

Deleted apps are tombstoned for **7 days** with source and saved data intact:

```bash
mapi -X POST /api/apps/{app_id}/recover
```

Reinstalling a store app with the same `manifest_url` is equivalent: it
reattaches to the tombstoned row with the same id and data. Use the exact app id
from the deletion receipt, never list position. After seven days the tombstone
is purged. The owner can also erase one sooner with **Delete permanently** under Recently
uninstalled on the Apps screen; that is the owner's action, so do not call
`DELETE /api/apps/{id}/permanent` yourself. Confirm before deleting even though the short retention window makes
uninstall reversible.

## Full owner-data restore is separate

External Recovery is an emergency access path into the live container, not a
backup format or cold-restore service. For an owner-data disaster, inspect the
backup first and use `/app/scripts/restore-data.py` according to its built-in
help. Preserve any `.restore-rollback.*` directory until the restore reports
complete; it can contain originals that still require manual reconciliation.
