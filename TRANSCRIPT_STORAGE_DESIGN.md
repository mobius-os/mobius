# Per-message transcript storage

Chat transcripts are stored as one `chat_messages` row per item, keyed by
`(chat_id, seq)`. They used to be one whole-transcript JSON value per chat
(`chats.messages`). The change shipped over two releases (expand/contract) so
that at every committed state the previous release could be rolled back to and
saw every chat completely: release 1 stored rows and kept the old value as their
mirror, release 2 (this one) removed it. No deployment controller or database
"floor" takes part; the updater's only part is its startup check, which refuses
release 2 until release 1 has converted every chat (below). This document
describes the storage as it is, then how it got here.

## Rows are the only copy

- `chat_messages` holds each item's exact JSON text (`body`, the last column)
  and small lookup projections computed by `transcript_rows.attributes`:
  `message_key` (`str(id)`), the exact `message_id`, `client_id`
  (`chat_writer.cid_of`), `role`, the exact `ts` and `flags` (`EDIT_PREVIEW`,
  `HIDDEN`, `GOAL_COMPLETION`, `PROSE`, `DERIVED_CID`, `ATTACHMENTS`,
  `SIDE_QUESTION_OWED`). Rows are dense from 0. Bodies are default (ASCII)
  `json.dumps` text, which is what `update_at` and `replace_all` compare to skip
  an unchanged row.
- Every row mutation goes through a `chat_writer` domain command calling
  `transcript_rows`; `chat_writer.create_chat` is the only way to create a chat.
  Mutations mark the chat dirty in its Session. One `before_commit` listener
  (`transcript_rows._refresh_changed_chat_scalars`) then refreshes each changed
  chat's `has_messages` and `updated_at` from its rows, so no caller can skip
  it. A commit rewrites no transcript text: its cost does not grow with the
  chat, which is the point of the change.
- A chat created in a Session has its initial rows written when that Session
  flushes; a mutation made before that flush flushes first, so positions follow
  the initial rows.

## Reads and search

- `transcript_rows.history(chat)` is a position-addressed view sized when
  opened; iteration streams one statement (one snapshot) and an index that has
  since vanished raises `IndexError`. Targeted reads (`at`, `client_message_seq`,
  `assistant_index`, `max_timestamp`, `metadata`, `attachment_bodies`,
  `owed_side_questions`) never decode ordinary bodies. Detail and log read
  owners pin one SQLite snapshot with `pin_read_snapshot`. No reader waits for
  the writer or depends on its thread, route or startup order.
- `chat_search_entries` (stripped title at seq -1, one row per prose item,
  FTS5) is maintained by triggers on `chat_messages` and `chats.title` for every
  writer. Search reads entry text as bytes and decodes with replacement, so an
  escaped lone surrogate cannot fail a query; it applies drawer visibility at
  query time and only reads.
- Triggers (`schema_migrations.TRANSCRIPT_TRIGGERS`) also remove a purged chat's
  rows, search entries and damage copies (`chats_deleted`; the connection never
  enforces foreign keys). Boot checks them with one `sqlite_master` read and
  reinstalls any that are missing from its own copy of their DDL (the ledger
  hashes 0087's and 0119's code and everything they reference, so repair cannot
  share their definitions; a test compares the copy with a migrated database),
  then removes the rows, entries and damage copies of chats deleted meanwhile
  and rebuilds every title entry.
- `chat_transcript_damage` keeps the exact bytes of a legacy value that was not
  a JSON message list, written by release 1's conversion in the transaction that
  replaced the chat's rows with a visible recovery placeholder. Nothing writes
  it any more; its rows stay for recovery and go only with their chat.

## Release 1 (shipped)

Rows were the authority and `chats.messages` their mirror. The commit hook
rewrote a changed chat's whole legacy value, `chat_transcript_state` marked each
chat whose rows were authoritative, trigger `chats_messages_written` deleted the
marker whenever the release before it wrote the column, and a background task
converted every unmarked chat (keeping a failure per chat in
`/api/debug/status`), so the release before could be rolled back to at any
committed state. Release 1 also left the release before's own search tables
(`chat_search_docs`, `chat_search_state`, `chat_search_fts`) in place.

## Release 2 (this release)

- **Refusal.** While `chats.messages` exists and any chat lacks a marker, the
  release refuses before writing anything. Boot checks first, before
  `create_all` or any migration (`main._init_db`,
  `schema_migrations.require_converted_transcripts`), logs the reason, and
  reports `transcript_conversion_incomplete` through `/api/ready`; the
  database is left exactly as it was. The text names the checkpoint release to
  traverse, `f51eaad01b431ef59627c3b53d7621a77e22c65e`, the last release that
  converts chats: update to it, let it convert in the background at its next
  boot, then update again. A chat whose conversion failed has no marker
  either, so it holds the drop back until its failure (named in release 1's
  `/api/debug/status`) is fixed. Deleted chats count too. It also refuses
  while trigger `chats_messages_written` is missing, because then a write by
  the release before could have gone unnoticed and no marker can be trusted;
  release 1's boot reinstalls the trigger and converts every chat again.
  The updater's startup check asks the same read-only question
  (`startup_selftest`), so an in-container update that boot would refuse fails
  its check with the reason, and the running release keeps converting,
  instead of booting into a degraded service. The updater frames every failed
  check as a source to repair, and it is the running release's code
  (`restart_util` is image-owned, so editing it would make this release
  require an image rebuild), so the refusal text itself begins "the source
  needs no repair, but the database cannot take this release yet". Migration 0119 repeats the check inside
  its own transaction, since the migrations can run without boot, and adds one
  more: each chat's rows must number what its `chats.messages` value holds
  (`json_array_length`; empty chats are no rows and `'[]'`; anything that is
  not a JSON array differs). The two copies are written in one commit, so they
  only differ after something outside the platform changed one of them, and
  the release will not choose between them: it refuses, naming how many chats
  differ.
- **Migration `0119_drop_transcript_mirror`.** One atomic transaction, taken
  with the write lock: drop trigger `chats_messages_written` and table
  `chat_transcript_state`; recreate `chats_deleted` without the marker and old
  search lines; drop `chat_search_fts`, `chat_search_docs` (with its triggers
  and index) and `chat_search_state`; then `ALTER TABLE chats DROP COLUMN
  messages`. Any failure rolls all of it back. Rerunning changes nothing. The
  design's "clear, then drop" is one step: `DROP COLUMN` rewrites each `chats`
  row without the column, which discards the value (a separate `UPDATE` first
  measured no faster and wrote the same WAL). If the drop fails for lack of
  disk or an I/O error, it is rolled back and a critical log says to free at
  least the column's size.
- **Removed code.** `legacy_present` and every legacy branch of the readers
  (`legacy_messages`), the mirror clause of the commit hook (the scalar refresh
  stays), `convert`, `ConvertNextTranscript` and the background task with its
  disk-tier stop and re-arm, the placeholder supply and the `legacy_messages`
  mapping with its schema-gap skip, `ChatTranscriptState`, the search
  response's `X-Search-Unindexed-Chats` header and the shell's note about it,
  `/api/debug/status`'s `transcript_conversion`, and the suite's
  all-unconverted mode and CI job. `chats_messages_written` left
  `TRANSCRIPT_TRIGGERS`, so boot's guard checks the permanent triggers always.
  `reflection-evidence.py` counts rows.
- **Cost.** The migration reads the column's overflow pages once and writes
  about as many bytes to the WAL as the column held, so it needs about that much
  free disk; measured on a synthetic 1.05 GB database holding 300 MB of
  transcript: 2.0 s on fast local disk, WAL peak 304 MB. It frees no file space.
- **Space.** Dropping the column leaves its pages free inside the file until a
  `VACUUM`, which blocks every writer for its whole run and, in WAL mode,
  needs about twice the compacted database free (measured 2.00x: the rewritten
  copy in the WAL, plus SQLite's temporary copy of the same size). Boot never
  runs it. The explicit step is `python3 backend/scripts/compact-database.py`:
  report-only by default (safe for an agent), and `--vacuum` for the owner with
  the service stopped. It refuses unless both a health probe finds nothing
  listening and its own connection can take SQLite's exclusive lock (which
  fails while any other connection is open, the service's idle one included,
  and is then held to the end, so a service starting meanwhile waits); the
  volume must hold the rewrite, with the temporary copy placed beside the
  database by pragma (the `SQLITE_TMPDIR` variable is read when SQLite loads,
  too early for a script); and nothing is done when less than 64 MiB and 5% of
  the file would be returned. On the synthetic database it took 6.4 s and
  returned 302 MB (29%).
- **Rollback.** To release 1: safe. It maps the dropped column as optional
  (column info `legacy_transcript`, skipped by `mapped_schema_gaps`), sees
  `legacy_present` false, and reads and writes rows only; its `create_all`
  recreates its empty `chat_transcript_state` table, which nothing reads, and
  it never converts. Nothing is lost either way. To the release before message
  rows: refused before it writes anything, by its own schema check
  (`schema_mismatch`, the missing mapped `chats.messages`). Running it anyway
  means restoring a backup taken before this release, without the chats written
  since.
  `scripts/test-transcript-previous-code.py` runs both earlier releases' own
  code against a release 2 database; `scripts/test-transcript-rollback.sh` does
  so with images in CI.
- SQLite is the only supported database; migration `0087_transcript_rows`
  refuses others.
