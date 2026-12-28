# Per-message transcript storage

Chat transcripts move from one whole-transcript JSON value per chat
(`chats.messages`) to one `chat_messages` row per item, keyed by
`(chat_id, seq)`. The change ships over two releases (expand/contract), so
that at every committed state the previous release can be rolled back to and
sees every chat completely. No updater, deployment controller or database
"floor" takes part.

Both releases have shipped: release 1 (migration 0087) below is kept as the
record of how a database reaches release 2 (migration 0123), whose section
ends this document and describes the current code. Both migrations are below
the upgrade floor (v0.0.4) and their code is deleted; a new database gets the
same search table and triggers from `backend/app/schema_baseline.py`.

## Release 1 (migration 0087)

### Rows are the authority; `chats.messages` is their mirror

- `chat_messages` holds each item's exact JSON text (`body`, the last column)
  and small lookup projections computed by `transcript_rows.attributes`:
  `message_key` (`str(id)`), the exact `message_id`, `client_id`
  (`chat_writer.cid_of`), `role`, the exact `ts` and `flags` (`EDIT_PREVIEW`,
  `HIDDEN`, `GOAL_COMPLETION`, `PROSE`, `DERIVED_CID`, `ATTACHMENTS`). Rows are dense from 0.
- Every row mutation goes through a `chat_writer` domain command calling
  `transcript_rows`; `chat_writer.create_chat` is the only way to create a chat.
  Mutations mark the chat dirty in its Session. One `before_commit` listener
  (`transcript_rows._mirror_changed_transcripts`) then, per changed chat,
  reads the bodies in primary-key order and rewrites `chats.messages` as
  `'[' + ', '.join(bodies) + ']'`, with `has_messages` and `updated_at`.
  Bodies are default (ASCII) `json.dumps` text, so this is byte-for-byte
  `json.dumps(list)`: exactly what the previous release writes and decodes
  itself. No caller can skip it. (SQLite's ordered `group_concat` builds a
  temporary B-tree per commit, about 3x slower on a 20 MB chat; the primary
  key already yields position order.)
- Cost: each committing transaction rewrites a changed chat's whole legacy
  value, the previous release's own write cost. `SQLITE_MAX_LENGTH` bounds
  one chat's value, as it always did.

### Detecting the previous release's writes without scanning

`chat_transcript_state` (one primary-key row per chat) marks a chat whose rows
are authoritative. Trigger `chats_messages_written` deletes the marker whenever
any writer updates `chats.messages`; the commit hook re-inserts it right after
this release's own update. So:

| Previous release does | Effect |
|---|---|
| updates `messages` (its ORM) | marker deleted; the chat reads from `messages` until converted again |
| inserts a chat | no marker; the chat reads from `messages` until converted |
| deletes or purges a chat | `chats_deleted` removes rows, search entries, damage copies, marker and its own search documents |
| renames a chat | title trigger updates the search entry |

`chats` itself is unchanged: no column, rename or rebuild. Every trigger names
only columns the previous release maps, and its startup checks (`create_all`,
the migration ledger, `mapped_schema_gaps`, the readiness table probe) ignore
the additions. Its own search tables are left to it; it reconciles them from
`updated_at` after a rollback.

### Reads never convert

- While `chats.messages` exists, an unconverted chat's authority is its
  legacy value, so every `transcript_rows` reader (`history`/`History`, `at`,
  `count`, `iterate`, `reverse_iter`, `read_all`, `metadata`,
  `assistant_index`, `client_message_seq`, `attachment_bodies`,
  `max_timestamp`) reads it for such a chat, decoding it once per call or
  `History` handle, exactly as the previous release reads it. A value that
  is not a JSON list reads as the damage placeholder (a JSON `null` as an
  empty transcript), writing nothing. A converted chat reads its rows.
- So no reader converts, waits for the writer or depends on its thread,
  route or startup order: an event-loop reader that "forgot to convert" is
  not a possible bug. The marker and the value it selects come from one
  statement, or from one snapshot under `pin_read_snapshot`.
- Only a mutation converts (`transcript_rows.convert`), inline in its own
  transaction, which is the writer's: the change and the conversion commit
  or roll back together. Conversion rewrites rows by position against the
  legacy value (as `replace_all` does), so re-converting a chat the previous
  release touched writes only the positions it changed. Valid legacy values
  are not rewritten (they decode equal). A legacy value that is not a JSON
  list keeps its exact bytes in `chat_transcript_damage`, written in the
  same transaction that replaces the chat's rows (and so its mirror) with a
  visible recovery placeholder.
- After every command the writer rolls back writes the command left
  uncommitted, so a no-op command never holds SQLite's write lock.

### Background conversion

- A background task (`chat_writer.convert_remaining_transcripts`) submits one
  `ConvertNextTranscript` writer command per chat in id order. It gives
  search its coverage and later writes their speed; nothing waits for it. A
  chat whose conversion fails is recorded (`/api/debug/status` →
  `transcript_conversion`, per chat) and skipped in that run. Its legacy
  value stays authoritative and readable, later chats still convert, and no
  route is blocked: only a write to that chat fails, with the error.
  Projections are total over arbitrary JSON, and bytes that are not a
  message list take the damage path, so such a failure (for example a
  `RecursionError` on deeply nested JSON) means a bug, which stays visible.
  Release 2's contraction requires the failed set to be empty (below).
- The disk rule. The background loop is deferrable bulk work. It must never
  itself push the volume into the critical tier, where agent admission
  defers every turn, so it stops one tier earlier, at the existing
  "constrained" verdict, checked before each chat. A per-chat byte bound
  against the critical floor would be the tighter rule, but it is not
  provable: an FTS5 insert can trigger an incremental merge whose output is
  proportional to the whole search index, not to the chat, and those pages
  sit in the WAL until a checkpoint. The stop is recorded; the existing
  capacity-monitor tick re-arms the loop when it observes disk pressure back
  to normal (no timer of its own), keeping each chat's failure record until
  it converts, and the next boot resumes it in any case (the marker table is
  its durable progress). Conversion inline in a write needs that one chat
  and is bounded by it, so it never consults the tiers; SQLite's own
  `SQLITE_FULL` is its bound. No reader is affected by disk tiers.
- Disk cost: conversion adds about 1x the converted chats' legacy transcript
  bytes (measured 1.09x: rows, search entries and indexes; the legacy column
  is kept). A rollback does not return it, and neither does release 2's
  column drop by itself (see Space). `/api/debug/status` states this beside the
  pending count.
- Once the loop leaves no chat unconverted, a per-process fact
  (`transcript_rows.conversion_settled`) ends the per-read marker check:
  nothing in this process can unconvert a chat, because its own mirror
  re-marks.
- The commit mirror's changed-chat set belongs to the root transaction: it
  survives a rolled-back savepoint and a failed, retried commit, and is
  cleared only when the root transaction ends (commit, rollback or close).

### Reads and search

- `transcript_rows.history(chat)` is a position-addressed view sized when
  opened; for rows, iteration streams one statement (one snapshot) and an
  index that has since vanished raises `IndexError`. For a converted chat,
  targeted reads (`at`, `client_message_seq`, `assistant_index`,
  `max_timestamp`, `metadata`, `attachment_bodies`) never decode ordinary
  bodies. Detail and log read owners pin one SQLite snapshot with
  `pin_read_snapshot`.
- Search reads only converted chats' message text: while `chats.messages`
  exists, a prose entry counts only for a chat with a marker, because the
  previous release may have replaced that transcript since the entry was
  derived. Titles are indexed and found for every chat. The search response
  carries `X-Search-Unindexed-Chats`, the number of live drawer chats still
  awaiting conversion (a chat whose conversion failed is reported in
  diagnostics instead), and the shell shows a quiet note when it is above
  zero; there is no fallback read of the previous release's index.
- `chat_search_entries` (stripped title at seq -1, one row per prose item,
  FTS5) is maintained by triggers on `chat_messages` and `chats.title` for
  every writer. Search reads entry text as bytes and decodes with
  replacement, so an escaped lone surrogate cannot fail a query.
- Boot checks the transcript triggers (`schema_migrations.TRANSCRIPT_TRIGGERS`,
  one `sqlite_master` read) while `chats.messages` exists and reinstalls any
  that are missing from 0087's frozen DDL, logging it. When the detection
  trigger itself was missing, the same transaction clears every conversion
  marker, so each chat reads from and re-converts from `chats.messages`,
  which is exact in every case (this release's mirror or the previous
  release's newer write): a later table rebuild would otherwise silently
  stop detecting the previous release's writes. The repair also removes the
  rows, entries, damage copies and markers of chats deleted while
  `chats_deleted` was missing, and rebuilds every title entry. A test
  applies every migration and asserts the triggers remain.
  Search only reads, applying drawer visibility at query time.

### The next release's database

The previous release's NOT NULL column has no default, so `create_chat`
supplies a placeholder that the commit hook replaces; the ORM mapping has no
default of its own and is skipped by `mapped_schema_gaps` (column info
`legacy_transcript`). When the column is absent (`transcript_rows.legacy_present`
is false, after release 2 dropped it) this release reads and writes rows only,
so rolling back from release 2 to release 1 is safe. SQLite is the only
supported database; migration `0087_transcript_rows` refuses others.

## Release 2 (migration 0123, current)

The mirror cost every committing transaction a rewrite of each changed
chat's whole legacy value, and because `messages` was the fourth of the
table's columns, any update of any other `chats` column that changed the
row's size rewrote that value too (SQLite moves a row's whole overflow chain
when its record size changes), and reading a later column walked the chain.
Release 2 removes it.

### The migration

`_retire_transcript_mirror` (in `schema_migrations.py` up to v0.0.4),
self-contained like every migration, is resumable at each step:

1. Every chat without a conversion marker is converted, one chat per
   transaction, exactly as release 1's `convert` did (frozen projection, the
   same damage path and recovery placeholder); its rows are read back and
   compared with the decoded legacy list before its marker is written.
   The original plan refused to boot instead and let release 1 finish
   converting, but an instance that skipped release 1 would then roll back to
   a release that never converts and could not upgrade at all. The migration
   refuses before converting anything only when the data disk cannot hold
   the new rows (about 1.25x the remaining legacy bytes plus 64 MiB); release
   1's failed-conversion set is therefore no precondition, since a chat that
   would fail fails the boot visibly, before anything is dropped.
2. In one write transaction it checks every chat: its rows must reproduce
   the legacy value byte for byte, or decode to the same JSON (release 1 left
   valid legacy bytes in the previous release's spelling). A value the rows
   do not reproduce is copied into `chat_transcript_damage` (unless its exact
   bytes are already there), so no stored transcript byte is lost.
3. In the same transaction: drop `chats_messages_written`, recreate
   `chats_deleted` without the marker and old-search lines, drop
   `chat_transcript_state` and the pre-rows search tables
   (`chat_search_docs`, `chat_search_state`, `chat_search_fts`), drop the
   column, and set `has_messages` from the rows. The column disappears only
   with its markers, so no committed state lets release 1 read an emptied
   value. This SQLite build zeroes freed pages by default (`SECURE_DELETE`),
   which would write the whole retired column through the WAL again in this
   one transaction; the migration uses `secure_delete=FAST` for it, so it
   writes a few pages per thousand freed. Every freed transcript byte also
   lives on in the chat's rows.

### The code

`legacy_present` and every legacy branch of the readers, `convert`, the
background conversion command, task, status and capacity-monitor re-arm, the
create-time placeholder, the `legacy_messages` mapping and its gap-check
skip, the `ChatTranscriptState` model, the search marker filter and the
`X-Search-Unindexed-Chats` header (always zero now) with the shell's note
that read it are gone. The commit hook
updates only `has_messages` and `updated_at`. `TRANSCRIPT_TRIGGERS` no longer
names `chats_messages_written`; boot checks the permanent triggers always and
reinstalls a missing one from `schema_baseline`, then rebuilds the derived rows.
`chat_transcript_damage` rows stay. `reflection-evidence.py` counts rows.

### Rollback

Release 1 serves a database without the column from its rows alone
(`legacy_present` is false), so rolling back one release stays safe; its
`create_all` recreates an empty marker table, which it then never consults.
The image proof `scripts/test-transcript-rollback.sh` checks rollback across
real images. Release 1 is older than the upgrade floor, so it is no longer a
rollback target for this version. A release before 0087 maps the column; its own
schema check names it as missing and every chat query fails, so it cannot
write a chat: it is no longer a rollback target.

### Space

Dropping the column frees its pages for reuse inside the file; the migration
does not shrink the file. A database in incremental mode, which new ones start
in, returns them in small steps while serving
(`backend/app/database_compaction.py`). An older one needs the owner's `scripts/compact-database.py --vacuum` once, which needs about
twice the compacted database free.
