"""Single-writer chat-persistence actor.

One dedicated thread owns a SQLAlchemy Session and consumes a tagged
FIFO queue of domain commands.  Async callers submit a command and await
its `concurrent.futures.Future` ack via `asyncio.wrap_future`.  The actor
NEVER touches asyncio primitives or `ChatBroadcast` (those stay
loop-owned), so the blocking `db.commit()` that SQLite's `busy_timeout`
can stall for up to five seconds no longer runs on the event loop.

Commands are DOMAIN-level (`PersistTranscript`, `Finalize`, `PersistError`,
`AnswerQuestion`, `StartActivityContinuation`, `Barrier`, `DrainAndStop`)
rather than row-level; normalized transcript rows stay behind those commands.
Activity commands own only
event/run state; they never manufacture conversation messages.

See the "Chat persistence — single-writer actor" section in ARCHITECTURE.md
for the contract; the v2 design + staged-rollout notes are internal/gitignored.
The activation milestone has landed: this actor IS the live chat-persistence
path — the runners and routes (`get_writer()` in the C2 write paths) submit
every transcript write through it.

Concurrency invariant: ack `Future`s are NEVER resolved while a producer
lock (`_fatal_lock`/`_pending_lock`) is held.  Every method that resolves an
ack from a producer path (`submit`'s fatal/stopping reject, `_enqueue_snapshot`'s
supersession, `_invalidate_pending`'s stale drop, `_go_fatal`'s queue drain)
collects the `(ack, value)` pairs while holding the lock and resolves them AFTER
releasing it; the consumer (`_dispatch`/`_take_pending`) likewise resolves
outside `_pending_lock`.  The intended consumer of an ack is
`asyncio.wrap_future`, whose done-callback only *schedules* resolution on the
loop thread.  But because no `set_*` runs under a lock, even a SYNCHRONOUS
`add_done_callback` that re-enters `submit()`/`stop()` cannot deadlock — the
re-entrant call reacquires a free lock.  Keep it that way: do not move an ack
resolution back inside a `with` block.
"""

from __future__ import annotations

import asyncio
import copy
import enum
import hashlib
import itertools
import json
import logging
import queue
import secrets
import sys
import threading
import time
import uuid
from concurrent.futures import Future, InvalidStateError
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
  from app.compaction import PreparedNoteRecovery

from sqlalchemy import and_, or_, select, text, update
from sqlalchemy.exc import SQLAlchemyError

from app import chat_archive, chat_authors, models, owner_typed_messages, schemas, transcript_rows
from app.chat_message_identity import assistant_message_run_id
from app.owner_input_requests import set_pending_question_id
from app.app_chat_scopes import ScopedStartRefused, admit_scoped_first_turn
from app.goals import admit_goal
from app.chat_titles import apply_generated_title, first_message_title
from app.continuations import (
  ADDED_CONTEXT_KINDS, DEPENDENCY_RESULT_MESSAGE_KIND, GUEST_AGENT_MESSAGE_KIND, GUEST_SIDE_KINDS,
  SIDE_QUESTION_MESSAGE_KIND, has_runnable_pending,
  is_owner_typed, release_holds, releases_holds,
)
from app.json_safety import json_safe
from app.upload_lifecycle import claim_uploads, release_uploads
from app.events import (
  TOOL_OUTPUT_INLINE_THRESHOLD,
  build_assistant_message,
  excerpt_tool_output,
  blocks_have_renderable_content,
  finalize_blocks,
  question_block_key,
)


def create_chat(**fields) -> models.Chat:
  """Construct one chat with its initial transcript attached.

  The only way to create a chat. The caller adds it to its Session; flushing
  inserts its rows (transcript_rows), so chat and rows commit together.
  """
  messages = fields.pop("messages", [])
  chat = models.Chat(**fields)
  transcript_rows.initialize_new(chat, messages)
  return chat


def _replace_pending(chat: models.Chat, pending: list) -> int:
  """Replace the chat's queue and advance its revision in the same commit.

  The only writer of ``pending_messages``. Every response that carries the
  queue also carries ``pending_revision``, so a browser holding a newer one
  can ignore a list read before a later cancel, confirm, steer or promotion.
  """
  chat.pending_messages = pending
  chat.pending_revision += 1
  _announce_shared_change_on_commit(chat)
  return chat.pending_revision


def _announce_shared_change_on_commit(chat: models.Chat) -> None:
  """In a chat shared with other people, each person's open view learns of a
  change to the queue, or of a message added without a turn, once it commits:
  someone else's waiting message shows, and an edited or removed one changes
  for everyone. A chat nobody else is in announces nothing; its one person's
  own view already shows its own writes."""
  from sqlalchemy import event
  from sqlalchemy.orm import object_session
  from app import chat_shares
  db = object_session(chat)
  if db is None:
    return
  with db.no_autoflush:  # a read here must not flush the write in progress
    if not chat_shares.live_members(db, chat.id):
      return
  changed = db.info.setdefault("shared_queue_changed", set())
  changed.add(chat.id)
  if db.info.get("shared_queue_listening"):
    return
  db.info["shared_queue_listening"] = True

  def announce(session):
    for chat_id in session.info.pop("shared_queue_changed", set()):
      try:
        from app.broadcast import get_system_broadcast
        # The event every view of a chat (shell, embedded, relayed) already
        # answers by re-reading the runtime, and the messages when they moved.
        get_system_broadcast().publish({
          "type": "chat_wait_changed", "chatId": chat_id, "chat_id": chat_id,
          "source": "queue",
        })
      except Exception:  # noqa: BLE001 - a notification never undoes a commit
        log.debug("queue change announcement failed", exc_info=True)

  def forget(session):
    session.info.pop("shared_queue_changed", None)

  event.listen(db, "after_commit", announce)
  event.listen(db, "after_rollback", forget)

# Child of `moebius.chat` (NOT a sibling `moebius.chat_writer`) so the actor's
# records PROPAGATE to the RotatingFileHandler that `chat_logging.get_logger`
# attaches
# to `moebius.chat` — the same `chat.log` file `/api/debug/logs` serves. A
# persistence failure during Finalize/PersistTranscript/AnswerQuestion is
# exactly the failure the redesign's failure-semantics route here, so it has to
# be operator-visible; under the old `moebius.chat_writer` name (a sibling) the
# records landed on no handler and the post-mortem was blind. No double-logging:
# `moebius.chat` holds the only handler, this child adds none, and the root
# logger has none — so a propagated record hits exactly one handler. The parent
# handler is built lazily by `chat_logging.get_logger`, which the lifespan's
# `reconcile_interrupted_chats` always calls BEFORE `start_writer()`, so the
# handler exists by the time the writer thread can log.
log = logging.getLogger("moebius.chat.writer")



def _publish_goal_runtime_changed(db, chat_id: str) -> None:
  """Invalidate committed lifecycle state at its direct and immutable owners."""
  from app.goal_plans import publish_goal_changed, publish_plan_for_delegation
  helper = db.query(models.Delegation).filter(
    models.Delegation.child_chat_id == chat_id,
  ).first()
  if helper is not None:
    publish_plan_for_delegation(db, helper)
  else:
    publish_goal_changed(chat_id)


def _name_chat_from_first_message(chat: models.Chat, content: object) -> None:
  """Apply the first-message fallback without overriding an owner rename."""
  if not chat.title_locked:
    chat.title = first_message_title(content) or "New chat"


def _unique_generated_file_name(
  requested: str, existing: set[str], *, max_length: int,
) -> str:
  """Return a bounded display name, reserving room for collision markers."""
  name = requested[:max_length]
  if name not in existing:
    return name

  stem = Path(name).stem or "file"
  suffix = Path(name).suffix
  index = 1
  while True:
    marker = f"_{index}"
    # Keep at least one stem character even when an agent supplies a suffix
    # that nearly fills the database column.
    kept_suffix = suffix[:max(0, max_length - len(marker) - 1)]
    stem_length = max_length - len(marker) - len(kept_suffix)
    candidate = f"{stem[:stem_length]}{marker}{kept_suffix}"
    if candidate not in existing:
      return candidate
    index += 1


# Bounded wait for a strict (commit-before-ack) writer-actor command.
# Every must-persist caller (QuestionCommit / Finalize / AnswerQuestion /
# StartTurn / PromotePending / ...) awaits the ack before taking the next
# step — broadcasting a card, promoting the queue, resolving a future. The
# timeout is defense-in-depth: the actor's own `db.commit()` is bounded by
# SQLite's 5s busy_timeout, so a healthy-but-contended write completes well
# inside this bound; exceeding it means the writer thread is wedged, which
# the failure-semantics paths treat as persistence-unavailable (transport
# error / 503) rather than hanging the turn forever.
ACK_TIMEOUT_SECS = 30.0

# Terminal outcomes accepted by the two actor commands that close a live
# ChatRun.  Keep this separate from active/parking states: these values all
# mean the turn is over and are safe for existing "active status" filters.
_TERMINAL_RUN_STATUSES = models.TERMINAL_RUN_STATUSES


async def await_ack(ack: Future, *, timeout: float | None = None):
  """Await a writer-actor ack on the loop, bounded by `timeout`.

  Wraps the actor's `concurrent.futures.Future` with `asyncio.wrap_future`
  so the event loop stays free while the writer thread commits, then awaits
  it under a timeout. Re-raises the actor's exception on a failed write (the
  caller maps it to its own failure-semantics response — deny / 503 /
  transport error) and raises `asyncio.TimeoutError` when the actor never
  acked in time. The single seam every strict path uses, so the timeout
  policy lives in one place; lives here (not chat.py) so chat_queue can use
  it without importing back into chat.py.

  When `timeout` is None (the default for every production caller) the bound
  is read from the MODULE-LEVEL `ACK_TIMEOUT_SECS` at call time — not bound
  into the signature default — so a test can `monkeypatch.setattr(
  chat_writer, "ACK_TIMEOUT_SECS", small)` and have the seam take effect for
  every strict path without touching call sites.
  """
  if timeout is None:
    timeout = ACK_TIMEOUT_SECS
  return await asyncio.wait_for(asyncio.wrap_future(ack), timeout=timeout)


def wait_ack(ack: Future, *, timeout: float | None = None):
  """Synchronously await a writer ack from a thread that is not the event loop.

  Used by boot work; bounded by ACK_TIMEOUT_SECS.
  """
  return ack.result(timeout=ACK_TIMEOUT_SECS if timeout is None else timeout)


def _end_command_transaction(db) -> None:
  """End whatever transaction a command left open, returning its connection.

  A command that returns without committing (a duplicate, a no-op) must not
  hold SQLite's write transaction until the next command. A command that
  commits and then reads (FinishRun's goal-runtime lookup, a read-only
  command) leaves a read-only transaction that pysqlite never reports as
  `in_transaction` (a SELECT runs in autocommit), yet SQLAlchemy keeps the
  pooled connection checked out for it until the actor's next command, which
  may be a minute away. So the open transaction is rolled back whatever the
  driver says.

  Nothing loaded survives the command anyway: the session expires on every
  commit, `_run` calls `expire_all` before each command, and commands return
  plain values (dicts, bools, dataclasses), never ORM instances.
  """
  get_transaction = getattr(db, "get_transaction", None)  # Test stubs have none.
  if get_transaction is not None and get_transaction() is not None:
    db.rollback()


# -- Commands (domain-level; a later milestone swaps their dispatch) -----
@dataclass
class _Command:
  """Base for every queued command.

  `ack` is the `Future` the submitter awaits.  `submit()` allocates one
  when absent so callers that don't care about the result still get a
  consistent contract.
  """

  ack: Future | None = field(default=None)


@dataclass
class PersistTranscript(_Command):
  """Coalescible full-snapshot write: latest per (chat_id, run_token) wins.

  The snapshot is the COMPLETE current assistant message (a dict with a
  `blocks` list), so dropping an intermediate snapshot loses nothing —
  the later one already contains every block the earlier one had.

  `_generation` is the key's fence epoch at the time this snapshot was
  recorded (stamped by `_enqueue_snapshot`); `_take_pending` only commits a
  snapshot whose generation matches the marker that popped it, so a fence
  (`Finalize`/`PersistError`/`AnswerQuestion`) cannot be reordered behind a
  stale marker.
  """

  chat_id: str = ""
  run_token: str = ""
  snapshot: dict = field(default_factory=dict)
  thinking_stashes: list = field(default_factory=list)
  _generation: int = 0


@dataclass
class PersistTranscriptBarrier(_Command):
  """Must-persist snapshot used to close a short in-process mutation barrier.

  Unlike the ordinary coalescible stream snapshot, this command fences older
  snapshots and acknowledges only after this complete state commits. It lets
  a sink temporarily defer concurrent saves while an atomic side-table +
  transcript operation resolves, without dropping the events themselves.
  """

  chat_id: str = ""
  run_token: str = ""
  snapshot: dict = field(default_factory=dict)
  thinking_stashes: list = field(default_factory=list)


@dataclass
class Finalize(_Command):
  """Terminal full-snapshot write for a turn.  Never coalesces.

  ``incorporate_activity_delivery`` carries successful provider intent to the
  persistence boundary. The actor consumes the admitted helper envelope only
  when this exact run is still the current running owner, in the same commit
  as the assistant snapshot, and records the distinct incorporation evidence
  used by passive activity projections.
  """

  chat_id: str = ""
  run_token: str = ""
  snapshot: dict = field(default_factory=dict)
  thinking_stashes: list = field(default_factory=list)
  incorporate_activity_delivery: bool = False


@dataclass
class PersistError(_Command):
  """Error-state write for a turn.  Never coalesces."""

  chat_id: str = ""
  run_token: str = ""
  snapshot: dict = field(default_factory=dict)
  thinking_stashes: list = field(default_factory=list)


@dataclass
class QuestionCommit(_Command):
  """Save-before-broadcast write for an AskUserQuestion card.

  A question is a protocol barrier: its `question_id` must be persisted
  before the SSE card is shown, or a fast Submit races the DB write and
  the answer is lost.  Distinct from `PersistTranscript` (not just a
  flag) so the runner can `await` the commit ack and only then broadcast.
  Never coalesces; commits the full assistant-message snapshot via
  `update_last_assistant_message` and RAISES (fails its ack) if the
  commit didn't land, so the caller does NOT broadcast the card.
  """

  chat_id: str = ""
  run_token: str = ""
  snapshot: dict = field(default_factory=dict)
  thinking_stashes: list = field(default_factory=list)
  secure_request: dict | None = None


@dataclass
class ShowOwnerRequests(_Command):
  """Show the owner the chat's open requests at the end of a turn.

  Stamps each open request with the revision shown, links a restart
  request's activation wait and a secret's receipt
  (`owner_input_requests.stage_turn_end_show`), and returns what the owner had not
  yet seen, or None when nothing may be shown (a barring card is pending).
  ``run_generation`` is the generation the ending turn owns: a Stop that took
  it first leaves the restart's wait cancelled.
  """

  chat_id: str = ""
  run_token: str = ""
  run_generation: int | None = None
  restart_requirement: dict | None = None


@dataclass
class PressRestartRequest(_Command):
  """Restart now on an open restart request, at the revision shown.

  Approves its activation wait and answers the request in one commit; only
  that first commit dispatches the restart.
  """

  chat_id: str = ""
  run_token: str = ""
  request_id: str = ""
  revision: int | None = None
  restore_archived: bool = False
  # The reply the owner keeps the block pinned at, as for answers.
  answer_site_run_id: str | None = None


@dataclass
class MuteOwnerRequests(_Command):
  """Mute or unmute open requests at the revisions the owner was shown.

  Changes only whether they need the owner (`owner_input_requests.set_muted`):
  nothing is answered, closed or reworded, and the agent is not told.
  ``requests`` holds ``(request_id, revision)`` pairs.
  """

  chat_id: str = ""
  run_token: str = ""
  requests: tuple = ()
  muted: bool = True


@dataclass
class ClaimSecureInput(_Command):
  """Irreversibly claim a sealed operation before any side effect begins.

  ``request_id`` is a legacy barring card's question id, or the id of a
  secret request; ``revision`` is the request revision the owner filled in.
  """

  chat_id: str = ""
  run_token: str = ""
  request_id: str = ""
  revision: int | None = None
  owner_input: bool = True


@dataclass
class SettleSecureInput(_Command):
  """Commit a fixed safe outcome and its single owner-answer continuation.

  The owner's Cancel of a secret request names the ``revision`` it was
  shown, exactly like a submission's claim.
  """

  chat_id: str = ""
  run_token: str = ""
  request_id: str = ""
  status: str = "failed"
  outcome: str = ""
  revision: int | None = None
  owner_input: bool = True


@dataclass
class AnswerQuestion(_Command):
  """Identity-keyed answer write.  Never coalesces.

  Re-reads the Chat row fresh, applies the answers to the question block
  matched by `question_id` (or the latest question when absent), and
  commits.  Raises (fails its ack) when no matching block was found or
  the commit didn't land, so the answer route returns 503 and keeps the
  pending question registered for retry rather than resolving the future
  with answers that never persisted.
  """

  chat_id: str = ""
  run_token: str = ""
  question_id: str = ""
  answers: dict = field(default_factory=dict)
  close_without_reply: bool = False
  answer_actor: str = "unknown"
  answer_actor_id: str | None = None
  legacy_save_only: bool = False
  require_exact_card: bool = False
  selected_options: dict | None = None
  restore_archived: bool = False


@dataclass
class PrepareChatStop(_Command):
  """Persist explicit Goal intent and cancel activation before interrupting.

  Generic lifecycle cleanup leaves actor unset: process disposition alone
  never proves that someone paused the Goal.
  """

  chat_id: str = ""
  run_token: str = ""
  actor: str | None = None
  actor_id: str | None = None
  source_id: str = field(default_factory=lambda: str(uuid.uuid4()))
  # A shared chat's guest interrupts the turn running now and nothing else:
  # a linked activation (the Goal's next step) is left as it is.
  keep_activations: bool = False


@dataclass(frozen=True)
class ChatStopPrepared:
  """What one Stop fenced, read in the same writer transaction.

  ``run_id`` is the chat's latest durable run at this boundary: the run Stop
  revokes while it is nonterminal, otherwise the idle lifecycle Stop found.
  Stop's caller holds the per-chat transition lock, so no send or resume can
  admit a successor between this read and the interrupt. A later run id is
  therefore a successor this Stop never addressed.
  """

  cancelled_activations: int
  run_id: str | None


class RestartCardStateChanged(Exception):
  """The submitted Restart choice no longer targets an open durable card.

  This is intentionally distinct from `_PersistFailed`: callers may repair a
  stale browser projection from authoritative chat state, while a failed write
  must remain retryable and must never be presented as a settled card.
  """


class RestartCardActionConflict(Exception):
  """The card is still visible, but its exact Restart authority is unusable.

  The route returns this as an actionable 409 rather than pretending a retry
  can repair it or that authoritative chat state has already settled it. The
  card's writing surface remains available to resume the owning agent.
  """


@dataclass
class PersistSessionId(_Command):
  """Persist the provider session/thread id as soon as it is known.

  A turn can be interrupted by a process restart before it reaches the normal
  terminal-result path in `chat.py` that saves `Chat.session_id`. Persisting
  the id during SDK initialization lets the next user send resume the provider
  session after startup reconciliation appends the "server restarted" error.
  """

  chat_id: str = ""
  session_id: str = ""


@dataclass
class AdmitProviderExecution(_Command):
  """Commit the exact current run's one-way provider-entry boundary.

  Await this ack immediately before invoking a provider runner. Failure or an
  abandoned ack must not launch a provider; even an ack lost after commit is
  conservatively treated as potentially executed during crash recovery. This
  scalar write neither coalesces nor fences transcript snapshots.
  """

  chat_id: str = ""
  run_token: str = ""
  has_peer_context_delivery: bool = False
  # (Delegation id, child run id) pairs: the exact results in the context.
  activity_results: tuple[tuple[str, str], ...] = ()
  wait_results: tuple[str, ...] = ()
  dependency_results: tuple[str, ...] = ()


@dataclass
class AcknowledgeProviderSuccess(_Command):
  """Commit the exact provider-success boundary for one admitted run.

  Provider admission is intentionally earlier: it prevents ambiguous replay
  of an execution attempt. It is not proof that the provider accepted the
  prompt. This later acknowledgement records what the provider received — the
  peer-note cursor, the Wait results and the added side questions the turn
  carried — and, only with ``provider_responded``, heals an older
  provider-limit signal, in the same writer-owned transaction. Input receipt
  and availability are separate facts: a Stop after submission but before any
  provider output still delivered the input, yet proves nothing about quota.
  """

  chat_id: str = ""
  run_token: str = ""
  # The runner's RunnerResult.provider_responded evidence for this attempt.
  provider_responded: bool = False
  peer_message_through_created_at: datetime | None = None
  peer_message_through_id: str | None = None
  wait_results: tuple[str, ...] = ()
  dependency_results: tuple[str, ...] = ()
  # cids of the added rows this turn's prompt carried (transcript_rows.owed_context).
  context_cids: tuple[str, ...] = ()


@dataclass
class RecordRunMetrics(_Command):
  """Persist provider-neutral usage/cost counters on one ChatRun.

  This is separate from transcript Finalize because a stale/stop handoff may
  intentionally skip transcript mutation while its own run row still deserves
  the provider usage reported for it. Identity is the run token; this command
  never reads or mutates Chat.messages.
  """

  chat_id: str = ""
  run_token: str = ""
  provider_session_id: str | None = None
  cost_usd: float | None = None
  usage: dict | None = None
  cost_scope: str = "turn"
  # How a session-scoped call started (runtime_types.SessionStart).
  session_start: dict | None = None


@dataclass
class RecordAgentLifecycle(_Command):
  """Append one normalized helper lifecycle milestone.

  This command is intentionally not coalesced and does not fence transcript
  snapshots: it writes a separate append-only table. FIFO ordering still puts
  every submitted milestone before the turn's later terminal Finalize.
  """

  values: dict = field(default_factory=dict)


@dataclass
class StashToolOutput(_Command):
  """Fire-and-forget stash of a large tool output's FULL text (contract rule 6).

  Writes the `tool_outputs` side table keyed by `(chat_id, tool_use_id)` as an
  insert/upsert on the composite PK — NOT a read-modify-write of the shared
  `Chat.messages` JSON blob — so it is IMMUNE to the lost-update race the actor
  guardrail exists to close (two readers of the same snapshot clobbering each
  other). It is routed through the actor anyway to keep a single DB writer, but
  it is deliberately NOT a `_FENCE_COMMANDS` member and NOT coalescible: it
  touches neither `messages` nor `pending_messages`, so it needs no snapshot
  fence and takes the plain-enqueue path in `submit`.

  Fire-and-forget like `PersistTranscript`: a dropped stash just 404s on expand
  and the UI keeps showing the inline excerpt — no correctness loss."""

  chat_id: str = ""
  tool_use_id: str = ""
  output: str = ""


@dataclass
class RecordGeneratedFile(_Command):
  """Atomically record one deliverable and its live transcript association.

  ``name`` is the row identity within the chat; the handler suffixes display
  collisions so the download route's by-name lookup stays unambiguous. The
  snapshot contains ``placeholder`` at the new file entry; the actor replaces
  it with that final name and commits both records together before the sink
  broadcasts or consumes the inbox source.
  """

  chat_id: str = ""
  name: str = ""
  path: str = ""
  size: int = 0
  mime_type: str = "application/octet-stream"
  snapshot: dict = field(default_factory=dict)
  placeholder: str = ""
  thinking_stashes: list = field(default_factory=list)


@dataclass
class CheckGeneratedFileCapacity(_Command):
  """Return the serialized number of file rows still available to one chat."""

  chat_id: str = ""


@dataclass
class ResolveGeneratedFilePublication(_Command):
  """Resolve an ambiguously acknowledged file command by its immutable path.

  Submitted after a timed-out ``RecordGeneratedFile``. FIFO ordering makes
  this read observe that earlier command's terminal database outcome before a
  sink is allowed to finalize a potentially file-less transcript.
  """

  chat_id: str = ""
  path: str = ""


@dataclass
class StashThinkingTrace(_Command):
  """Upsert one deferred reasoning run without rewriting transcript JSON."""

  chat_id: str = ""
  thinking_id: str = ""
  content: str = ""
  revision: int = 0
  complete: bool = False


@dataclass
class MigrateChat(_Command):
  """One-shot forward-migration of ONE chat's transcript (card-221, B1+B2).

  Owns the whole per-chat read-modify-write on the actor thread so it is
  serialized with any live turn's commands. Two mutations in a single
  transaction:

  - B2: backfill `cid` on legacy user rows (in `messages` and
    `pending_messages`) lacking one, to EXACTLY `legacy-<ts>` — byte-identical
    to `cid_of` / the frontend `cidOf`, so a warm client and the migrated row
    derive the same identity.
  - B1: extract each fat inline tool output (`output` > the inline threshold,
    not already reduced, no `tool_use_id`) into the `tool_outputs` side table
    under a minted `legacy-<ts>-<i>` id and rewrite the block to a bounded
    excerpt via `excerpt_tool_output` — the write-side twin of the live funnel's
    `_reduce_tool_output`, so the legacy dual-read shims could be deleted once
    every chat was migrated.

  CROSS-PROCESS SAFETY: this command is invoked from a standalone migration
  script that starts its OWN writer, so a second writer thread exists while the
  live server's writer runs. The plain `_active_chat` re-read + commit the other
  commands use is NOT cross-process safe (the lost-update race the guardrail
  closes only holds WITHIN a single-actor process). So the write is an
  optimistic compare-and-swap: `UPDATE ... WHERE no nonterminal ChatRun AND
  updated_at = <snapshot>`. Any concurrent live write inserts a run row and
  bumps updated_at, making the UPDATE match 0 rows, so this command defers the
  chat instead of clobbering the turn. Idle-gating keeps deferrals rare; the
  deferred chats are reported for a re-run.

  Idempotent + dry-run: an already-migrated row/block is a no-op (a cid is
  present, or a block already carries `output_truncated`); `dry_run` reports the
  plan without any DB write. NOT a `_FENCE_COMMANDS` member — like
  `StashToolOutput` it takes the plain-enqueue path (the migration process has
  no coalescible transcript snapshots to fence)."""

  chat_id: str = ""
  dry_run: bool = False


@dataclass
class BackfillAssistantIdentity(_Command):
  """Repair one legacy chat's scalar assistant owner during boot.

  The schema migration can add and backfill the scalar for rows that already
  carry an assistant message id, but it must not rewrite ``Chat.messages``.
  This actor-owned command handles the one legacy exception: a parked,
  unanswered question whose assistant row predates message identities. It
  gives that exact row a deterministic id and stores the same id in the scalar
  in one transaction. New writes already establish both values together, so
  this is idempotent upgrade work rather than a second live-write path.
  """

  chat_id: str = ""


@dataclass
class ReconcileStartupChat(_Command):
  """Persist one interrupted-turn recovery plan during boot.

  Transcript shaping stays in ``chat.reconcile_startup_chats``; this command
  owns the database transition so boot repair follows the same single-writer
  rule as live turns. Run rows close in the same transaction as the transcript.
  """

  chat_id: str = ""
  messages: list[dict] = field(default_factory=list)
  running_run_ids: tuple[str, ...] = ()
  restart_run_id: str | None = None
  recovered_at: object | None = None


# -- queue + turn commands (the JSON-blob RMW the actor owns) ------------
# These own the read-modify-write of the chat's `messages` /
# `pending_messages` blobs: initial-send (`StartTurn`, from
# routes/chats_stream.py), append (`AppendPending`), cancel
# (`CancelPending`), promote (`PromotePending`, from chat_queue.py), and
# hold / run markers (`HoldPending`, from chat.py).  The routes/queue
# submit these instead of mutating the row directly, so every mutation is
# serialized on the actor thread.  Each is must-persist (commit-before-ack,
# non-coalescing) and fences any pending coalescible snapshot for its
# (chat_id, run_token) key on submit.


@dataclass(frozen=True)
class StartTurnBlockedByPendingQuestion:
  """Expected non-start when the chat is waiting for its owner."""

  question_id: str


@dataclass(frozen=True)
class PromotePendingBlocked:
  """A durable admission hold keeps later queued work behind its owner."""

  reason: str
  question_id: str | None = None
  wait_id: str | None = None


@dataclass
class StartTurn(_Command):
  """Initial send: append the user message, set title/provider, mark run.

  Replicates the fresh-start branch of `send_message`: appends `user_msg`
  to `chat.messages`, sets the chat title from `title_source` on the
  first message, sets `provider` when the chat had no messages, stamps
  `updated_at`, and sets the durable run marker — all in one commit.
  Returns `{"history", "session_id", "provider"}` for the caller to spawn
  the runner, or ``StartTurnBlockedByPendingQuestion`` when an owner question
  is open. `history` is a list of `schemas.ChatMessage` (run_chat reads
  `messages[-1].content`), built exactly as the production initial-send path.
  """

  chat_id: str = ""
  run_token: str = ""
  user_msg: dict = field(default_factory=dict)
  title_source: str = ""
  default_provider: str = "claude"
  # Already-resolved settings, frozen when this admitted turn inherits a model.
  initial_agent_settings: dict | None = None
  remember_owner_model_use: bool = False
  initiated_by_app_id: int | None = None
  browser_grant_id: str | None = None
  # The rendered recovery control names its exact interrupted physical run.
  resume_run_id: str | None = None
  allow_low_storage: bool = False
  restore_archived: bool = False
  owner_input: bool = False
  # The owner's id when the owner typed this in their own session
  # (deps.is_owner_typed_principal): the writer stamps the stored message as
  # citable provenance (owner_typed_messages). None for every other sender.
  owner_typed_by: int | None = None
  # Who sent it, from the authenticated session (chat_authors.author_for):
  # the writer stamps it as ``_author`` and strips any a caller supplied.
  author: dict | None = None
  resume_goal_id: str | None = None
  resume_goal_revision: int | None = None
  # (app_id, scope) when POST /api/app-chats/start sent this turn: see
  # app_chat_scopes.admit_scoped_first_turn.
  scoped_start: tuple[int, str] | None = None


@dataclass(frozen=True)
class StartTurnRecoveryChanged:
  """The recovery target was superseded before this request committed."""


@dataclass(frozen=True)
class StartContinuationAttached:
  """The exact physical continuation run was already persisted."""


@dataclass(frozen=True)
class StartContinuationBlocked:
  """Expected non-start because the controller chat is not idle."""

  reason: str


@dataclass(frozen=True)
class GoalPromotionRejected:
  """Expected refusal when a run cannot accept the requested Goal."""

  reason: str
  detail: str | None = None


@dataclass
class StartContinuation(_Command):
  """Atomically append and open one owner-authority continuation.

  Durable coordinators reserve ``run_token`` and ``cid`` before asking the
  writer to resume an already-settled logical root.  The transcript append,
  pending-queue recovery, and ChatRun insert are one transaction so a crash
  can never leave only the synthetic pending row behind.
  """

  chat_id: str = ""
  run_token: str = ""
  root_run_id: str = ""
  content: str = ""
  cid: str = ""
  reason: str = ""
  initiated_by_app_id: int | None = None
  message_kind: str = "continuation"
  source_work_id: str | None = None
  hidden: bool = False
  # A restart continuation atomically replaces its exact parked physical run.
  # Other programmatic continuations require an already-idle logical root.
  supersedes_run_token: str | None = None
  # Narrow writer-authenticated bypass for this wait's own question/pending
  # barrier. No other programmatic caller can opt into foreign-pending starts.
  activation_wait_id: str | None = None
  # The loop-owned caller may attach only the exact live sink it observed
  # under the transition lock. A database row alone is not runner ownership.
  activation_attach_run_token: str | None = None


@dataclass
class StartActivityContinuation(_Command):
  """Open one same-root provider checkpoint without writing a user message.

  ``activity_id`` is a stable durable event identity. The writer validates
  that the event is still available and that the exact logical parent is
  explicitly waiting before it creates the physical ChatRun. The caller adds
  an ephemeral provider protocol input after this command returns;
  Chat.messages and Chat.pending_messages remain byte-for-byte unchanged.
  """

  chat_id: str = ""
  run_token: str = ""
  root_run_id: str = ""
  source_work_id: str = ""
  activity_id: str = ""


def recover_start_continuation(
  db,
  chat,
  physical,
  *,
  continuation_id: str,
  content: str,
  reason: str,
  supersedes_run_token: str,
) -> dict | None:
  """Rebuild one exact committed-but-unscheduled continuation handoff.

  ``StartContinuation`` stores a small causal envelope on its ChatRun when
  it atomically supersedes a parked run. Older committed handoffs
  could also consume pending input; the envelope preserves their exact rows
  rather than reinterpreting an already-accepted prompt after an upgrade.
  That envelope identifies the exact transcript rows that formed the provider
  prompt.  A fresh process can therefore reconstruct the original provider
  handoff without duplicating user content or relying on an in-memory rollback
  payload.  Any drift or partial output fails closed into ordinary recovery.
  """
  if (
    physical is None
    or chat is None
    or physical.status != "running"
    or physical.chat_id != chat.id
    or physical.provider_execution_admitted is not False
  ):
    return None
  live = chat.live_assistant or {}
  if live.get("id") != physical.id or (live.get("blocks") or []):
    return None
  control = physical.continuation_json
  if isinstance(control, dict):
    expected_control = bool(
      control.get("reason") == reason
      and control.get("control_id") == continuation_id
      and control.get("supersedes_run_token") == supersedes_run_token
    )
    if not expected_control:
      return None
    from app.continuations import continuation_protocol_source, undelivered_input
    carried = undelivered_input(db, chat, db.get(models.ChatRun, supersedes_run_token))
    source = continuation_protocol_source(
      reason=reason,
      control_id=continuation_id,
      run_token=physical.id,
      source_work_id=control.get("source_work_id"),
      goal_id=control.get("goal_id"),
      undelivered=carried,
    )
    messages = transcript_rows.read_all(db, chat)
    for key in ("viewport", "timezone"):
      for row in reversed(messages):
        if row.get("role") == "user" and row.get(key) is not None:
          source[key] = copy.deepcopy(row[key])
          break
    try:
      history = [
        schemas.ChatMessage(
          role=row.get("role", "user"),
          content=row.get("content", "") or "",
        )
        for row in messages
      ]
      history.append(schemas.ChatMessage(
        role="user", content=source["content"],
        cid=cid_of(carried[0]) if carried else None,
      ))
    except Exception:
      return None
    return {
      "history": history,
      "promoted": {**source, "_messages": [], "_consumed_cids": []},
      "session_id": chat.session_id,
      "provider": chat.provider or "claude",
    }
  messages = transcript_rows.read_all(db, chat)
  source = messages[-1] if messages else None
  if not isinstance(source, dict):
    return None
  consumed_cids = source.get("_continuation_consumed_cids")
  provider_cids = source.get("_continuation_provider_cids")
  if not isinstance(consumed_cids, list) or not isinstance(provider_cids, list):
    return None
  if any(not isinstance(cid, str) or not cid for cid in consumed_cids):
    return None
  if any(not isinstance(cid, str) or not cid for cid in provider_cids):
    return None
  if len(set(consumed_cids)) != len(consumed_cids):
    return None
  expected_source = bool(
    source.get("role") == "user"
    and cid_of(source) == continuation_id
    and source.get("content") == content
    and source.get("kind") == "continuation"
    and source.get("continuation_reason") == reason
    and source.get("_continuation_run_token") == physical.id
    and source.get("_continuation_supersedes_run_token")
      == supersedes_run_token
  )
  if not expected_source:
    return None
  tail_size = len(consumed_cids) + 1
  if len(messages) < tail_size:
    return None
  transcript_tail = messages[-tail_size:]
  expected_tail_cids = [*consumed_cids, continuation_id]
  if [cid_of(row) for row in transcript_tail] != expected_tail_cids:
    return None
  allowed_provider_cids = (
    consumed_cids
    if consumed_cids and bool(transcript_tail[0].get("hidden"))
    else expected_tail_cids
  )
  if provider_cids != allowed_provider_cids:
    return None
  provider_rows = [
    row for row in transcript_tail if cid_of(row) in set(provider_cids)
  ]
  if [cid_of(row) for row in provider_rows] != provider_cids:
    return None
  try:
    agent_message = _combine_pending_messages(provider_rows)
    history = [
      schemas.ChatMessage(
        role=row.get("role", "user"),
        content=row.get("content", "") or "",
      )
      for row in messages[:-tail_size]
    ]
    history.append(schemas.ChatMessage(
      role="user", content=agent_message.get("content", "") or "",
      cid=expected_tail_cids[0],
    ))
  except Exception:
    return None
  return {
    "history": history,
    "promoted": {
      **agent_message,
      "_messages": transcript_tail,
      "_consumed_cids": consumed_cids,
    },
    "session_id": chat.session_id,
    "provider": chat.provider or "claude",
  }


@dataclass
class PromoteRunToGoal(_Command):
  """Attach the exact currently-running physical turn to a visible Goal."""

  chat_id: str = ""
  run_token: str = ""
  objective: str = ""
  tasks: list[dict] | None = None
  resume_goal_id: str | None = None


@dataclass
class ClearPresentedGoal(_Command):
  """Dismiss one exact Goal identity without fabricating a chat message.

  A completed visible plan can be dismissed while its physical turn is still
  writing the final response.  In that case the live execution remains the
  owner of its ChatRun and closes itself normally; unfinished Goal clears still
  retire nonterminal rows after their runner has stopped.
  """

  chat_id: str = ""
  expected_goal_id: str = ""
  preserve_execution: bool = False


@dataclass
class AppendPending(_Command):
  """Queue a send behind an active turn (or stale pending).

  Replicates `_append_to_pending`: optionally applies `answers` to the
  last question block, bumps the new message's `ts` so it is unique
  within the queue + transcript, appends (or prepends) it to
  `pending_messages`, stamps `updated_at`, and commits. Returns
  `{"stored", "pending"}` — the stored message (with its final ts) and the
  resulting queue.
  """

  chat_id: str = ""
  run_token: str = ""
  user_msg: dict = field(default_factory=dict)
  answers: dict | None = None
  selected_options: dict | None = None
  question_id: str | None = None
  initiated_by_app_id: int | None = None
  browser_grant_id: str | None = None
  owner_input: bool = False
  # As on StartTurn: the owner's id for a message they typed themselves.
  owner_typed_by: int | None = None
  # As on StartTurn: who sent it (chat_authors).
  author: dict | None = None
  # Ahead of the queue, behind the owner's answers already leading it.
  front: bool = False
  require_answer_match: bool = False
  restore_archived: bool = False
  # As on StartTurn: the /start identity this acceptance requires.
  scoped_start: tuple[int, str] | None = None
  # Answers to open requests (`owner_input_requests.stage_owner_answers`),
  # recorded in the same commit that queues this continuation.
  owner_answers: list | None = None
  answer_site_run_id: str | None = None
  # The answers come from the owner's own signed-in shell
  # (deps.is_owner_typed_principal); never stamps the carrier as typed words.
  # Only that shell answers a set card.
  owner_session: bool = False


@dataclass
class AppendSteeredUserMessage(_Command):
  """Append a mid-turn steered user message at the END of the transcript.

  Used by the live sink's `split_for_steer`: when a send lands while a turn
  is streaming and the provider acknowledges it, the user message belongs
  in the TRANSCRIPT, not the pending queue — the live turn already saw the
  text, so it is part of this turn rather than a queued follow-up.

  Placement is at the END so a reload renders Q1, A1, Q2, A2 (the steered
  user row BETWEEN the pre-steer assistant text and the post-steer
  continuation). That ordering is exact for Claude; for Codex the A1/A2 cut
  is best-effort because turn.steer() has no turn boundary (see
  `ChatEventSink.split_for_steer`). The split path seals the
  streamed-so-far assistant text as its own message FIRST, so when this
  command runs the trailing message is that sealed assistant — appending the
  user row after it leaves
  `chat.messages[-1]` a user message, which makes the runner's next
  `update_last_assistant_message` / `Finalize` snapshot APPEND the
  continuation as a fresh assistant rather than merging it into the
  pre-steer text. The `ts` is made unique against both the transcript and
  the pending queue so it can't collide with a sibling message's React key.
  Returns `{"stored_messages", "pending", "pending_revision"}` — every stored
  message with final unique ts, and the remaining pending queue after any
  consumed queued messages are removed.
  """

  chat_id: str = ""
  run_token: str = ""
  # Placement only; the steer command intentionally keeps run_token empty.
  reply_segment_id: str | None = None
  user_msgs: list[dict] = field(default_factory=list)
  consume_pending_cids: list[str] = field(default_factory=list)
  active_model: str | None = None


@dataclass
class AppendSideQuestion(_Command):
  """Add an owner-kept ``/btw`` answer to the transcript without a turn.

  The row is context for the agent, not a request: it never enters the
  pending queue, so it cannot start a turn or join a queued batch, and it may
  land while a turn runs (above that turn's reply). It is refused while an
  owner question card is open, because that card must stay the transcript's
  tail to remain answerable. ``cid`` makes a retried add return the stored
  row. The agent receives the row once, on its next successful turn
  (``transcript_rows.owed_context`` and AcknowledgeProviderSuccess).
  Returns ``{"status": "stored", "stored": row}`` or a ``conflict``.
  """

  chat_id: str = ""
  cid: str = ""
  question: str = ""
  answer: str = ""
  provider: str = ""


@dataclass
class AppendGuestAgentMessage(_Command):
  """Add what a guest's own agent said to the shared chat, or what the guest
  asked it (``kind``, one of ``GUEST_SIDE_KINDS``), without a turn.

  The guest's Möbius posts it with their pass (routes/chat_shares), and
  ``author`` is that guest, resolved from the pass. Like a kept side question
  it is context: it never queues, starts or steers the chat's own agent, which
  receives it once, on its next successful turn. ``cid`` makes a retry return
  the stored row. Refused while the owner's open card must stay the
  transcript's tail, for an id another message has, and once the guest's
  access ended (``AccessEnded``).
  Returns ``{"status": "stored", "stored": row}`` or a ``conflict`` with its
  ``reason`` (``question_open`` or ``cid_taken``).
  """

  chat_id: str = ""
  cid: str = ""
  content: str = ""
  author: dict = field(default_factory=dict)
  kind: str = GUEST_AGENT_MESSAGE_KIND


@dataclass
class PromotePending(_Command):
  """Move pending follow-ups into the transcript and mark the run.

  Replicates `promote_pending_messages_locked`: refreshes the row, builds
  the next-turn message history (a list of `schemas.ChatMessage`) BEFORE
  committing (so a malformed entry can't silently consume a turn — building
  the validated schema surfaces it), moves pending rows into `messages`,
  sets the durable run marker, stamps `updated_at`, and commits. Returns
  `{"history", "promoted", "session_id"}`; `promoted` is None (queue
  unchanged) only when there was nothing to promote, or
  ``PromotePendingBlocked`` when an owner question is open.
  Newer code persists each promoted pending row as its own visible user
  message, while `promoted.content` remains the combined provider-facing text
  for the continuation turn. A malformed pending entry that can't build a
  valid history instead RAISES `_PersistFailed` — the turn-end drain maps that
  to FAILED_LEAVE_MARKER (leave the marker for reconciliation) rather than
  confusing it with an empty queue and clearing the marker on stranded work.
  """

  chat_id: str = ""
  run_token: str = ""
  # Outcome of the turn handing off to this continuation.  Most callers are
  # not turn-end handoffs and keep the clean default; drain_and_release passes
  # "failed" when the provider returned an error before queued work continues.
  # It closes `ending_run_token` only: every other run still open is recorded
  # as interrupted with end reason "superseded".
  ending_status: str = "completed"
  # Only the actual terminal drain may recover an unhanded Goal. Queue
  # sweeps and ordinary promotions carry no finishing-attempt authority.
  ending_run_token: str = ""
  # The owner's empty Send: release the rows a Stop held as owner input of
  # this moment (and restore an archived chat) in the SAME commit that starts
  # the turn, so a refused or empty promotion leaves the queue as it was.
  owner_send: bool = False
  restore_archived: bool = False
  # The idle sweep: like the terminal drain, an unattended start, so a
  # parent's Stop hold admits only the answer accepted after that Stop.
  unattended: bool = False


@dataclass
class CancelPending(_Command):
  """Remove a queued (not-yet-started) message by its stable `cid`.

  Replicates the `DELETE /pending/{cid}` route: drops the entry whose
  `cid_of` matches, stamps `updated_at` only when something changed, commits.
  Returns `{"pending"}` — the remaining queue.
  """

  chat_id: str = ""
  run_token: str = ""
  cid: str = ""
  # Who asks; a guest may cancel only their own row (`refused` otherwise).
  author: dict | None = None


@dataclass
class RejectBrowserPending(_Command):
  """Terminally mark one revoked grant's queued sends without losing content."""

  chat_id: str = ""
  run_token: str = ""
  browser_grant_id: str = ""


@dataclass
class UpdatePending(_Command):
  """Edit one queued message without changing its identity.

  The stable `cid`, ordering `ts`, and queue position stay untouched;
  attachments change only when the caller passes the full new list, and files
  that list drops become drafts again unless something else names them. The
  latest editor decides the row's provenance, as if it had queued the text
  itself. Returns `{"updated", "pending"}`; `updated` is False when a racing
  promotion or cancellation already pulled the row from the queue, so the
  caller can tell a real edit from a no-op instead of assuming success.
  `refused` is True when a non-owner may not edit the row.
  """

  chat_id: str = ""
  run_token: str = ""
  cid: str = ""
  content: str = ""
  attachments: list[dict] | None = None
  # Whether the editor is direct owner input; any other editor's text loses
  # the row's owner-input proof and becomes an agent's row.
  owner_input: bool = False
  # As on StartTurn: the owner's id when they typed the new words themselves.
  owner_typed_by: int | None = None
  # As on StartTurn: who wrote the new words; the latest editor is the author.
  author: dict | None = None
  # The guest grant a browser guest's own send would stamp; a non-owner may
  # only rewrite a row carrying exactly this grant (None: no guest's row).
  browser_grant_id: str | None = None


@dataclass
class ReleaseHeld(_Command):
  """The owner's empty Send: the held rows rejoin the ordinary queue as owner
  input of this moment and run at the ordinary turn boundary, now or after
  the work that owns the chat, exactly as a message the owner typed then
  would. Like a typed send it restores an archived chat. Returns
  `{"released"}`."""

  chat_id: str = ""
  run_token: str = ""
  restore_archived: bool = False


@dataclass
class HoldPending(_Command):
  """Hold owner-typed pending rows until the owner sends (Stop and the
  terminal-setup-error path).

  Hidden machine carriers keep their own delivery semantics; an app's
  request or a browser guest's message goes with the Stop. Returns
  `{"held"}`, the number of owner rows now held.
  """

  chat_id: str = ""
  run_token: str = ""


@dataclass
class PersistCompaction(_Command):
  """Append a briefing and retire the provider session atomically.

  Older frontends perform a bodyless ``POST /compact`` followed by a provider
  ``PATCH``.  Keep that two-step protocol available during rolling upgrades,
  but tag the marker so only the immediately following, same-source provider
  PATCH can use it to cross an existing assistant transcript. Current manual
  compaction uses the same command without the PATCH; clearing ``session_id``
  makes the next turn start from this briefing instead of resuming the full
  provider context.
  """

  chat_id: str = ""
  run_token: str = ""
  summary: str = ""
  expected_provider: str = ""
  source_messages_hash: str = ""
  # Explicit manual batches finish through this same atomic owner.
  recovery_id: str | None = None
  batch_id: str | None = None
  generation: int | None = None


@dataclass
class BeginManualCompaction(_Command):
  """Admit one explicit batch against an unchanged source snapshot."""

  chat_id: str = ""
  recovery_id: str = ""
  batch_id: str = ""
  source: dict = field(default_factory=dict)
  generation: int = 0
  continuing: bool = False


@dataclass
class AdvanceManualCompaction(_Command):
  """Commit completed synthesis progress before allowing the next call."""

  chat_id: str = ""
  recovery_id: str = ""
  batch_id: str = ""
  generation: int = 0
  expected_chunk: int = 0
  next_chunk: int = 0
  briefing: str = ""


@dataclass
class EndManualCompaction(_Command):
  """Release this batch only; never schedule another one."""

  chat_id: str = ""
  recovery_id: str = ""
  batch_id: str = ""
  error: str | None = None


@dataclass
class BeginNoteRecovery(_Command):
  """Claim one same-root recovery before building its handover; never retire its session."""

  chat_id: str = ""
  run_token: str = ""
  generation: int | None = None


@dataclass
class AuthorizeCheckpoint(_Command):
  """Admit a continuity save from the chat's live run; apply its name.

  Returns ``{"status": "ok", "title_applied": bool}`` or
  ``{"status": "stale_run", "reason": <code>}``, where the code names which
  live-run condition failed. The note file itself is written by the caller
  under the chat's transition lock.
  """

  chat_id: str = ""
  run_token: str = ""
  title: str | None = None


@dataclass
class SwitchProviderWithCompaction(_Command):
  """Atomically append the direct handover and change provider/session.

  ``summary`` is the handover text from ``direct_handover``; it keeps the
  compaction row's field name because both are replayed the same way.
  """

  chat_id: str = ""
  run_token: str = ""
  switch_id: str = ""
  expected_provider: str = ""
  provider: str = ""
  settings_patch: dict = field(default_factory=dict)
  summary: str = ""
  # The handover is built from these exact messages; the commit refuses if the
  # transcript changed since, so a stale handover never lands.
  source_messages_hash: str = ""
  data_dir: str = ""
  request_fingerprint: str = ""


@dataclass
class ReplaceTranscript(_Command):
  """Replace the whole `messages` blob (PUT /api/chats/{id}).

  Backs `update_chat`'s transcript branch: sets `messages` to `messages`
  (when not None), `title` (when supplied), stamps `updated_at`, and
  commits.  Routes through the actor so the replace serializes with
  streaming snapshots for the same chat.
  """

  chat_id: str = ""
  run_token: str = ""
  messages: list | None = None
  title: str | None = None


@dataclass
class FinishRun(_Command):
  """Close one durable run once its turn has ended.

  Closing it is a turn end: the owner is shown what is still open
  (`owner_input_requests.stage_turn_end_show`) in the same commit, and the
  ack is the requests shown for the first time (None when there are none).
  """

  chat_id: str = ""
  run_token: str = ""
  # Preserve the real provider/setup/user-stop outcome in the run record.
  terminal_status: str = "completed"
  # Why an "interrupted" finish happened (models.RUN_END_REASONS).
  end_reason: str | None = None
  # Close the exact run only while its row is still 'running', and touch the
  # shared chat (failure mark, question/assistant owner, project activity,
  # owner requests) only while that run is still current. The fallback behind
  # a RecoverWedgedRun park uses this: a park the writer committed late stays
  # parked, and a park that really failed closes its own row without
  # disturbing a successor. Stop and deletion keep the default.
  only_if_running: bool = False


@dataclass
class RecoverWedgedRun(_Command):
  """Atomically materialize a terminal error and close its durable run.

  Runtime recovery must never clear the only durable recovery handle while
  leaving a trailing user message unanswered.  This command folds the saved
  live assistant snapshot (when one exists) into history, appends the supplied
  interruption block, and closes the exact run row in one commit. It preserves
  ``pending_messages`` unchanged.
  """

  chat_id: str = ""
  run_token: str = ""
  interruption_block: dict = field(default_factory=dict)
  # Setup/provider failures are failed; ordinary recovery stays interrupted.
  # Only these error outcomes are valid here (successful turns use FinishRun).
  terminal_status: str = "interrupted"
  # Why an "interrupted" recovery happened (models.RUN_END_REASONS).
  end_reason: str = "recovered"
  # When set, the exact run is parked for the continuation sweep (a resource
  # wait that resolves itself) instead of closed as an interrupted failure.
  parked_until: datetime | None = None
  park_reason: str | None = None
  # Used instead of `interruption_block` when the run's reply is already in
  # the transcript and no unsaved live snapshot remains: the turn's ending
  # failed, not its response, so the generic "could not be saved" would
  # misreport what was lost.
  saved_reply_block: dict | None = None


@dataclass
class ParkRun(_Command):
  """Park a turn for a due continuation (design §2.4).

  The identity-keyed sibling of `FinishRun` for the limit exit: instead of
  closing the run's `chat_runs` row "completed", the row moves to
  ``status="parked"`` carrying `parked_until` (the due time,
  naive UTC) and `park_reason`. Provider limits use a bounded retry/check time;
  the same deadline bounds background-provider suppression.
  A successfully drained planned restart uses ``park_reason="restart"`` and
  a due time of now. That parked row IS the durable continuation signal; no
  separate state enum exists. Same ownership discipline as
  FinishRun: a dying run superseded by a fresh turn still closes its OWN row
  (as "completed", NOT parked — the owner already moved on, so a stale park
  must not resurrect a notify) but leaves the fresh owner untouched.
  """

  chat_id: str = ""
  run_token: str = ""
  parked_until: object = None
  park_reason: str = ""
  restart_nonce: str = ""
  compaction: "PreparedNoteRecovery | None" = None


@dataclass
class PrepareRestartIntents(_Command):
  """Stamp live runs and still-pending parks covered by this boot's restart.

  This happens BEFORE provider interruption. A slow provider stop or failed
  terminal transcript write must not erase the one fact startup needs to
  distinguish an authenticated planned restart from an unrelated crash.
  The root-owned boot acknowledgement still authorizes the nonce; this command
  only binds that nonce to the exact currently-running database rows.

  ``runs`` is a bounded process snapshot of ``chat_id``/``run_token`` pairs.
  The actor revalidates each pair against the latest running row and its
  in-process token owner, commits every accepted stamp in one transaction, and
  returns only the accepted pairs. Invalid/stale pairs are ordinary skips so
  one turn finishing during preparation cannot block the other live turns.

  ``starting_chat_ids`` are chats whose turn has no attached provider, so the
  process cannot name its run and has fenced it from sending its prompt. The
  actor stamps the chat's latest running row; a chat without one (not committed
  yet, or already stopped) is skipped. A row that had crossed the provider-entry
  boundary without any output is moved back before it, because its input never
  arrived: the continuation must carry that input. A row with output is an
  older attempt that did run, and keeps its record. A prompt already on its
  way to Codex at that moment may arrive twice, which beats losing it.
  """

  restart_nonce: str = ""
  runs: list[dict[str, str]] = field(default_factory=list)
  starting_chat_ids: list[str] = field(default_factory=list)
  previous_restart_nonce: str = ""


@dataclass
class ResolvePark(_Command):
  """Resolve a parked/pending run without starting a continuation.

  Submitted by the reset sweep AFTER `parked_until` elapses. Notify-only
  parks resolve before their at-most-once push attempt; auto-resume parks first
  pass through PrepareAutoResume so retries remain selectable without
  re-notifying. Provider parks become ``parked_notified``; restart parks become
  ordinary ``interrupted`` history.
  Not identity-keyed against `_run_token_owner`: the parked turn ended long
  ago and ParkRun already dropped its ownership entry. Idempotent — a row
  no longer parked is a no-op.
  """

  chat_id: str = ""
  run_token: str = ""


@dataclass
class PostponeResourcePark(_Command):
  """Move a still-short memory/storage park's next check to ``parked_until``.

  The reset sweep checks admission before resuming a resource park. While the
  resource is still short, the same parked run simply waits longer: starting a
  continuation would only re-park and append another identical waiting card.
  Idempotent; a run no longer parked for a resource is left alone.

  ``message`` and ``can_continue`` are this check's own answer, for the same
  resource. The saved card takes them when whether Continue anyway could start
  the turn has changed, not at every check for a few megabytes' difference.
  """

  chat_id: str = ""
  run_token: str = ""
  parked_until: object = None
  message: str | None = None
  can_continue: bool = True


@dataclass
class PrepareAutoResume(_Command):
  """Durably mark a due park as notified but still awaiting auto-resume.

  The reset sweep must not consume its retry signal before the continuation is
  actually scheduled. ``resume_pending`` is selected on later ticks,
  but this command reports ``notify=False`` after the first transition so a
  failed/raced resume retries without sending duplicate notifications.
  """

  chat_id: str = ""
  run_token: str = ""


@dataclass
class WithdrawWait(_Command):
  """Withdraw one ordinary Wait before its follow-up crosses provider entry."""
  chat_id: str = ""
  run_token: str = ""
  wait_id: str = ""


@dataclass
class WithdrawGoalDependency(_Command):
  """Owner withdrawal of one exact pending/owed edge, not its Goal or source."""
  chat_id: str = ""
  run_token: str = ""
  dependency_id: str = ""


@dataclass
class ReconcileClaimSources(_Command):
  """Decide source nonviability between, never during, queue/run transitions."""
  chat_id: str = ""
  run_token: str = ""


@dataclass
class Barrier(_Command):
  """Acked only after every preceding command is processed.

  Carries no DB work — it is a fence the submitter can await to know the
  queue has drained up to this point.
  """


@dataclass
class DrainAndStop(_Command):
  """Drain to this point, close the session, ack, exit the thread."""


@dataclass
class _SnapshotReady(_Command):
  """Internal marker: a coalesced snapshot is ready for (chat_id, run_token).

  Enqueued at most once per key while a snapshot is outstanding; the
  consumer pops the latest pending snapshot for the key and commits it.
  Carries no ack — coalesced writes are fire-and-forget (the originating
  `PersistTranscript`'s ack is acked once its snapshot, or a superseding
  one, lands; see `submit`).  `generation` stamps the key's fence epoch at
  enqueue time so a stale pre-fence marker is a no-op (see `_take_pending`).
  """

  chat_id: str = ""
  run_token: str = ""
  generation: int = 0


@dataclass
class _TestPersist(_Command):
  """Test-only NON-coalescing per-command persist carrying a raw payload.

  Routes through `submit()` (so it respects the fatal/stopping gate) and is
  enqueued directly via the generic `else` branch, then committed in
  `_dispatch`.  Used by the FIFO test to assert raw submit ordering without
  the coalescing collapse that `PersistTranscript` applies.
  """

  chat_id: str = ""
  run_token: str = ""
  payload: object = None


# Every must-persist command: non-coalescing, takes the fence path in
# `submit` (invalidate any pending coalescible snapshot for the key, then
# enqueue in FIFO order) and the GC path in the consumer's `finally`
# (reclaim the key's fence epoch once the unit of work for that
# (chat_id, run_token) is done).  PersistTranscript is the ONLY
# coalescible command and is deliberately absent.
#
# The two compaction commands are also deliberately absent: they are
# conditional. Fencing at submit time would discard a live turn's pending
# snapshot before the actor can discover that the operation must return a
# busy/content conflict. Their idle-state and source-hash checks make a
# successful commit safe without a pre-emptive fence.
_FENCE_COMMANDS = (
  Finalize,
  PersistTranscriptBarrier,
  PersistError,
  QuestionCommit,
  SettleSecureInput,
  AnswerQuestion,
  PrepareChatStop,
  StartTurn,
  StartContinuation,
  StartActivityContinuation,
  AppendPending,
  AppendSteeredUserMessage,
  PromotePending,
  RejectBrowserPending,
  CancelPending,
  UpdatePending,
  HoldPending,
  ReleaseHeld,
  ReplaceTranscript,
  FinishRun,
  RecoverWedgedRun,
  ParkRun,
  ResolvePark,
  PostponeResourcePark,
  PrepareAutoResume,
)


def _needs_broad_chat_fence(cmd: _Command) -> bool:
  """True when a must-persist command must fence ALL of the chat's snapshots.

  The exact-key fence (`_invalidate_pending`) only invalidates the command's
  own `(chat_id, run_token)` snapshot.  Two cases can be clobbered by a
  snapshot pending under a DIFFERENT run_token and so need a broad-by-chat
  fence (`_invalidate_chat`):

  - `ReplaceTranscript` replaces the WHOLE `messages` blob, so ANY in-flight
    snapshot for the chat (any run_token) could overwrite the replacement.
  - A legacy `/question-answers` `AnswerQuestion` has no live run_token (the
    tokenless path), so its exact-key fence reaches nothing — a snapshot under
    the live streaming token would survive and clobber the answer.

  - An `AppendSteeredUserMessage` appends the steered user turn mid-run with no
    run_token; a still-pending snapshot under the run's own token would
    otherwise commit afterward and overwrite the append. It must fence the
    chat broadly so a pre-steer snapshot can't clobber it; the run's
    post-steer snapshots get the new generation and still land.

  A token-bearing `AnswerQuestion` (the live path) keeps the precise key fence.
  """
  if isinstance(cmd, ReplaceTranscript):
    return True
  if isinstance(cmd, AppendSteeredUserMessage):
    return True
  if isinstance(cmd, SettleSecureInput):
    return True
  if isinstance(cmd, (AnswerQuestion, PrepareChatStop)):
    return not cmd.run_token
  return False


class ChatWriterActor:
  """A single thread that serializes chat-domain persistence.

  The thread opens ONE session from `session_factory` and loops:
  `get()` a command, dispatch it, ack it.  One failing command does not
  kill the actor (it logs, rolls back, fails that command's ack, and
  keeps going).  A thread-fatal error (e.g. the session factory raising)
  sets `_fatal`, fails every pending and future ack, and stops — callers
  see a raised ack rather than a hang.
  """

  def __init__(self, session_factory):
    self._session_factory = session_factory
    self._q: "queue.Queue[_Command]" = queue.Queue()
    self._thread: threading.Thread | None = None
    # The single session the actor owns, opened on its thread in `_run`.
    # Held as an attribute (not a `_run` local) so the DB-error branch can
    # swap in a fresh session via `_recreate_session` mid-loop.  None
    # before startup and after a recreate-failure escalates to fatal.
    self._db = None
    # Set by `_run` once the DB session is open, so readiness can tell "thread
    # alive" apart from "thread alive AND able to persist". `start()` publishes
    # the actor BEFORE `_run` opens the session, so a live thread whose
    # `_session_factory()` hasn't returned yet (or hangs) must not report ready.
    # Stays clear if session-open fails (the thread goes fatal instead).
    self._session_ready = threading.Event()
    # Per-chat in-process owner of the latest durable ChatRun. Durable ownership
    # is checked against ChatRun itself; this map is the faster same-process
    # fence that keeps a dying run from touching a successor. Touched only on
    # the consumer thread, so no lock.
    self._run_token_owner: dict[str, str] = {}
    # (chat_id, reply id) -> cid of the last owner row that started that reply
    # segment: the run-start rows for a run's first reply, the accepted rows
    # for a steer's next segment. Only a superseded run's late first save
    # reads it, and that save comes from a sink in this same process, so the
    # origin stays out of the transcript rows. Bounded; a forgotten origin
    # only means that late save appends.
    self._reply_origins: dict[tuple[str, str], str] = {}
    # Serializes the check-and-set in `start()` so two concurrent callers
    # can't both pass the `_thread is None` check and each spawn a consumer
    # thread (which would violate the single-consumer invariant and corrupt
    # FIFO ordering).  The second caller raises instead.
    self._start_lock = threading.Lock()
    self._fatal = False
    # `_stopping` is set under `_fatal_lock` by `stop()` before it enqueues
    # the `DrainAndStop` marker.  Once set, `submit()` rejects new commands
    # (failing their ack) so a command can't queue behind the stop marker
    # and then strand when the thread exits at the marker.
    self._stopping = False
    # Serializes the fatal/stopping check+enqueue in `submit` against the
    # set-fatal+drain in the thread's fatal handler and against `stop`'s
    # set-stopping+enqueue, so a command can't slip into the queue after
    # the final drain (or behind the stop marker) and then hang forever.
    self._fatal_lock = threading.Lock()
    # Coalescing state, guarded on the producer side by `_pending_lock`.
    # `_pending` holds the latest snapshot command per key; `_outstanding`
    # is the set of keys whose `_SnapshotReady` marker is already queued,
    # so a burst of snapshots enqueues at most one marker per key.
    # `_generation` is a per-key fence counter, bumped by
    # `_invalidate_pending`; every snapshot and its marker are stamped with
    # the key's generation at enqueue time so a stale pre-fence marker can't
    # commit a post-fence (new-generation) snapshot (see `_take_pending`).
    self._pending: dict[tuple[str, str], PersistTranscript] = {}
    self._outstanding: set[tuple[str, str]] = set()
    self._generation: dict[tuple[str, str], int] = {}
    self._pending_lock = threading.Lock()
    # The ack of the snapshot currently being committed in a `_SnapshotReady`
    # dispatch (the originating `PersistTranscript`'s ack, popped off
    # `_pending`).  The marker carries no ack, so without this the consumer's
    # per-command `except` (which fails `cmd.ack`, the marker's None ack) and
    # the fatal `except BaseException`/`_go_fatal` would never resolve the
    # popped snapshot's ack — a permanent hang.  Set before the commit,
    # cleared after it succeeds; failed on every error path.
    self._inflight_ack: Future | None = None
    # Optional consumer gate (tests only): cleared by `pause_for_test`,
    # set by `resume_for_test`.  Set by default so production never gates.
    self._gate = threading.Event()
    self._gate.set()
    # Optional test hook fired after a `_SnapshotReady` is dequeued but
    # BEFORE `_take_pending`, so a test can deterministically interleave a
    # fence between dequeue and take.  None in production.
    self._on_snapshot_ready_for_test = None

  # -- lifecycle ---------------------------------------------------------
  def start(self) -> None:
    """Spawn the single writer thread.

    Enforces the one-thread invariant: a second `start()` on the same actor
    raises rather than spawning an orphan daemon thread that would consume
    the same queue and corrupt FIFO ordering.  The check-and-set runs under
    `_start_lock` so two CONCURRENT callers can't both pass the
    `_thread is None` check (the window between check and assignment, widened
    by the `Thread(...)` construction, is otherwise a real race) — exactly
    one wins, the rest raise.
    """
    with self._start_lock:
      if self._thread is not None:
        raise RuntimeError("chat writer already started")
      self._thread = threading.Thread(
        target=self._run, name="chat-writer", daemon=True
      )
      self._thread.start()

  def submit(self, cmd: _Command) -> Future:
    """Enqueue a command and return its ack `Future`.

    Allocates an ack when the caller didn't supply one.  When the actor
    is already fatal the ack is failed immediately (never enqueued) so a
    caller after a thread death gets a raised result rather than a hang.

    `PersistTranscript` is coalesced: the latest snapshot per
    `(chat_id, run_token)` is recorded and a single `_SnapshotReady`
    marker enqueued; a snapshot superseded by a newer one before it
    commits is acked with `None` (accepted, then dropped).  Every
    must-persist command (`Finalize`/`PersistError`/`AnswerQuestion`)
    first invalidates that key's pending snapshot so a stale snapshot
    can't land after the terminal write.
    """
    if cmd.ack is None:
      cmd.ack = Future()
    # Collect every ack to resolve and DEFER its resolution until after the
    # lock is released (see the deadlock note below).  A broad-chat fence can
    # drop several snapshots at once, so this is a list rather than a scalar.
    reject_exc: BaseException | None = None
    dropped_acks: list[Future] = []
    # Hold `_fatal_lock` across the check + enqueue so the thread's fatal
    # handler (which takes the same lock to set `_fatal` then drain) and
    # `stop` (which takes it to set `_stopping` then enqueue the marker)
    # can't interleave and strand this command in the queue after the drain
    # or behind the stop marker.  No `_safe_set_*` runs INSIDE this block: a
    # synchronous `add_done_callback` could re-enter `submit()`/`stop()` and
    # deadlock reacquiring `_fatal_lock`, so all ack resolution is hoisted
    # below the `with`.
    with self._fatal_lock:
      if self._fatal:
        reject_exc = RuntimeError("chat writer is in a fatal state")
      elif self._stopping:
        reject_exc = RuntimeError("chat writer is stopping")
      elif isinstance(cmd, _FENCE_COMMANDS):
        # Must-persist, non-coalescing.  A `ReplaceTranscript` (whole-blob
        # replace) or a tokenless legacy `AnswerQuestion` (no live run_token)
        # can be clobbered by a snapshot pending under ANY other run_token for
        # the chat, which the exact-key fence cannot reach — so they fence
        # BROADLY by chat_id.  Every other must-persist command fences only
        # its own (chat_id, run_token) key.  Then enqueue in FIFO order.
        if _needs_broad_chat_fence(cmd):
          dropped_acks = self._invalidate_chat(cmd.chat_id)
        else:
          dropped = self._invalidate_pending(cmd.chat_id, cmd.run_token)
          if dropped is not None:
            dropped_acks = [dropped]
        self._q.put(cmd)
      elif isinstance(cmd, PersistTranscript):
        dropped = self._enqueue_snapshot(cmd)
        if dropped is not None:
          dropped_acks = [dropped]
      else:
        self._q.put(cmd)
    # Lock released — now safe to resolve acks even if a done-callback
    # re-enters the actor.
    if reject_exc is not None:
      _safe_set_exception(cmd.ack, reject_exc)
      return cmd.ack
    for dropped in dropped_acks:
      _safe_set_result(dropped, None)
    return cmd.ack

  def submit_test_persist(self, chat_id, run_token, payload) -> Future:
    """Test-only hook: enqueue a per-command persist carrying `payload`.

    Used by the FIFO test to assert raw ordering — a NON-coalescing
    `_TestPersist` so every payload is preserved in submit order
    (coalescing is exercised by the snapshot tests).  Routes through
    `submit()` so it respects the fatal/stopping gate rather than writing
    to the queue directly.
    """
    return self.submit(
      _TestPersist(chat_id=chat_id, run_token=run_token, payload=payload)
    )

  # -- test hooks --------------------------------------------------------
  def pause_for_test(self) -> None:
    """Hold the consumer at the top of its loop (tests only)."""
    self._gate.clear()

  def resume_for_test(self) -> None:
    """Release a consumer paused by `pause_for_test` (tests only)."""
    self._gate.set()

  # -- coalescing helpers (producer side) --------------------------------
  def _enqueue_snapshot(self, cmd: PersistTranscript) -> Future | None:
    """Record the latest snapshot for the key; enqueue one marker if none.

    A snapshot that supersedes an earlier uncommitted one acks the
    earlier one with `None` (accepted into the pipeline, then dropped) so
    no caller hangs waiting on a coalesced write.  The marker is
    lightweight — the consumer pops the latest snapshot at processing
    time, collapsing a flurry to one commit of the newest value.

    The snapshot and (if newly enqueued) its marker are stamped with the
    key's CURRENT generation.  Coalescing stays within a single generation
    (latest wins, one marker); a fence (`_invalidate_pending`) bumps the
    generation so a marker queued before the fence cannot commit a snapshot
    recorded after it.

    Returns the superseded snapshot's ack (to be resolved with `None` by the
    caller AFTER it has released `submit`'s `_fatal_lock`) or `None`.  The
    resolution is deferred to the caller because a synchronous
    `add_done_callback` could re-enter `submit()`/`stop()` and deadlock if the
    ack were resolved while a producer lock is still held (see `submit`).
    """
    key = (cmd.chat_id, cmd.run_token)
    with self._pending_lock:
      generation = self._generation.get(key, 0)
      cmd._generation = generation
      superseded = self._pending.get(key)
      self._pending[key] = cmd
      already_queued = key in self._outstanding
      self._outstanding.add(key)
    if not already_queued:
      self._q.put(
        _SnapshotReady(
          chat_id=cmd.chat_id, run_token=cmd.run_token, generation=generation
        )
      )
    return superseded.ack if superseded is not None else None

  def _invalidate_pending(self, chat_id: str, run_token: str) -> Future | None:
    """Drop any coalescible snapshot for the key before a must-persist write.

    Prevents a stale snapshot enqueued before a `Finalize`/`PersistError`/
    `AnswerQuestion` from committing AFTER it and clobbering the terminal
    state.  The dropped snapshot's ack resolves to `None`.  This is the
    FENCE: it bumps the key's generation so any `_SnapshotReady` marker
    already in the queue (stamped with the OLD generation) becomes a no-op
    in `_take_pending`, even if a NEW snapshot for the key is enqueued
    afterward (which gets the new generation and its own marker).

    Returns the stale snapshot's ack (to be resolved with `None` by the
    caller AFTER releasing `submit`'s `_fatal_lock`) or `None` — same
    deferred-resolution contract as `_enqueue_snapshot`, to keep ack
    resolution off the producer locks.
    """
    key = (chat_id, run_token)
    with self._pending_lock:
      self._generation[key] = self._generation.get(key, 0) + 1
      stale = self._pending.pop(key, None)
      self._outstanding.discard(key)
    return stale.ack if stale is not None else None

  def _invalidate_chat(self, chat_id: str) -> list[Future]:
    """Broad fence: drop EVERY coalescible snapshot for `chat_id`, all tokens.

    A `ReplaceTranscript` (replaces the whole `messages` blob) or a tokenless
    legacy `AnswerQuestion` (no live run_token) can be clobbered by a snapshot
    pending under ANY run_token for the chat — the exact-key `_invalidate_pending`
    only reaches one key, so a snapshot under a different (e.g. the streaming)
    token would survive and overwrite the write.  This fences every key whose
    chat_id matches: it bumps each key's generation (so an in-flight
    `_SnapshotReady` marker stamped with the OLD generation becomes a no-op in
    `_take_pending`, even if a new snapshot for the key arrives afterward) and
    pops every pending snapshot + outstanding marker for the chat.

    Returns the list of dropped snapshot acks (each to be resolved with `None`
    by the caller AFTER releasing `submit`'s `_fatal_lock` — the same deferred
    contract as `_invalidate_pending`, collecting under the lock and resolving
    outside it so a synchronous done-callback can't deadlock on a producer lock).
    """
    dropped: list[Future] = []
    with self._pending_lock:
      # Snapshot the matching keys first: bumping generation reads the union
      # of every key the chat currently touches across the three maps. The
      # `_generation` term is load-bearing, not redundant: between turns a
      # key lives ONLY in `_generation` (no pending snapshot, no outstanding
      # marker — `_gc_generation` drops it only once it is quiescent in both
      # other maps), so a broad fence must bump it too, or a late stale
      # marker for that key could slip past after this fence ran.
      matching = {
        key
        for key in (
          set(self._pending) | set(self._outstanding) | set(self._generation)
        )
        if key[0] == chat_id
      }
      for key in matching:
        self._generation[key] = self._generation.get(key, 0) + 1
        stale = self._pending.pop(key, None)
        self._outstanding.discard(key)
        if stale is not None:
          dropped.append(stale.ack)
    return dropped

  def _take_pending(
    self, chat_id: str, run_token: str, generation: int
  ) -> PersistTranscript | None:
    """Pop the snapshot to commit for a marker, honouring the fence.

    Returns the pending snapshot ONLY when the marker's generation matches
    BOTH the key's current generation AND the pending snapshot's own
    generation; otherwise the marker is stale (a fence advanced the
    generation after it was enqueued) and this is a no-op.  This guarantees
    a pre-fence marker can never commit a post-fence (new-generation)
    snapshot — the reordering bug.  On a match the snapshot is popped so a
    later same-key fence + snapshot can't double-commit it.
    """
    key = (chat_id, run_token)
    with self._pending_lock:
      if self._generation.get(key, 0) != generation:
        # A fence advanced the generation after this marker was enqueued;
        # leave any current (newer-generation) pending snapshot in place for
        # its own marker.
        return None
      pending = self._pending.get(key)
      if pending is None or pending._generation != generation:
        return None
      self._pending.pop(key, None)
      self._outstanding.discard(key)
      return pending

  def _gc_generation(self, chat_id: str, run_token: str) -> None:
    """Delete a dead key's fence epoch so `_generation` can't grow unbounded.

    `_pending`/`_outstanding` are cleaned per key, but `_generation[key]` was
    never deleted, so every finalized turn (run_token is per-turn) leaked one
    permanent entry.  Called by the consumer after a TERMINAL dispatch
    (`Finalize`/`PersistError`/`AnswerQuestion`) and after a coalesced
    snapshot commits.  Deletes the entry ONLY when the key is fully quiescent
    — neither `_pending` nor `_outstanding` holds it — so a still-outstanding
    marker (or a post-fence snapshot enqueued for the same key) keeps its
    epoch.  A later snapshot for a deleted key simply restarts its generation
    at 0; that is safe because the deletion happens between turns (the fence
    write already drained), so no stale marker can use the reset epoch to
    reorder a snapshot ahead of an earlier fence.
    """
    key = (chat_id, run_token)
    with self._pending_lock:
      if key not in self._pending and key not in self._outstanding:
        self._generation.pop(key, None)

  def stop(self, timeout: float = 10.0) -> None:
    """Drain to a `DrainAndStop`, wait its ack, then join the thread.

    Sets `_stopping` under `_fatal_lock` and enqueues the `DrainAndStop`
    marker DIRECTLY (bypassing the public-`submit` reject — the stop command
    itself must not be rejected).  Commands already enqueued before this
    point stay ahead of the marker and drain in FIFO order; any command
    submitted concurrently AFTER `_stopping` is set is rejected by `submit`
    (ack failed) rather than stranded behind the marker after the thread
    exits.

    Idempotent + concurrency-safe: only the FIRST caller to flip `_stopping`
    enqueues the single `DrainAndStop` (the consumer exits at the first
    marker, so a second marker's ack would never resolve).  A later or
    concurrent `stop()` skips the enqueue and just joins — no stranded ack,
    no wasted timeout wait.
    """
    drain = DrainAndStop(ack=Future())
    enqueued = False
    fatal_exc = None
    with self._fatal_lock:
      if self._fatal:
        # Already dead: every queued ack was failed by `_go_fatal`. Capture
        # the failure and resolve the ack OUTSIDE the lock below — the module
        # invariant forbids resolving an ack while holding a producer lock (a
        # synchronous done-callback could re-enter `submit`/`stop` and
        # deadlock on the lock), and `_go_fatal` follows the same discipline.
        fatal_exc = RuntimeError("chat writer is in a fatal state")
      elif self._stopping:
        # A prior stop() already enqueued the one DrainAndStop; don't add a
        # second the consumer will never reach.  Just join below.
        pass
      else:
        self._stopping = True
        self._q.put(drain)
        enqueued = True
    if fatal_exc is not None:
      _safe_set_exception(drain.ack, fatal_exc)
    if enqueued:
      try:
        drain.ack.result(timeout=timeout)
      except Exception:
        # A fatal actor fails this ack; still join the thread below so a
        # caller's stop() never raises out of teardown.
        pass
    # Always join — whether we enqueued the marker, skipped it (a sibling
    # stop already did), or the actor was fatal — so stop() never returns
    # with the writer thread still alive.
    if self._thread:
      self._thread.join(timeout=timeout)
      if self._thread.is_alive():
        # The bounded join expired but the thread is still running — a
        # command's DB work outlasted the timeout (a wedged commit, a
        # stuck session).  stop() still returns (callers must not block
        # teardown), but a surviving writer thread is an operator-visible
        # anomaly, so log it loudly via `moebius.chat.writer` (propagates
        # to chat.log).
        log.warning(
          "chat writer thread still alive after %.1fs join timeout "
          "(a command's DB work outlasted the join); stop() returning anyway",
          timeout,
        )

  def _open_session(self):
    db = self._session_factory()
    # Transcript conversion runs inline on this session (transcript_rows).
    info = getattr(db, "info", None)
    if info is not None:
      info[transcript_rows.WRITER_SESSION] = True
    return db

  # -- consumer (the writer thread) --------------------------------------
  def _run(self) -> None:
    try:
      self._db = self._open_session()
      # Prove the session can actually execute before advertising ready, so
      # "ready" means "provably usable" rather than "the factory returned an
      # object". A bare SELECT 1 forces the lazy connection to open and reads
      # nothing, so it raises on a broken session (missing/locked DB, corrupt
      # WAL) but has no side effect on a healthy one. If the factory raised, or
      # this probe raises, `.set()` is skipped and the except below marks the
      # writer fatal — it never reports ready on a writer that can't persist.
      self._db.execute(text("SELECT 1"))
      # SQLAlchemy autobegins even for SELECT 1. End that probe transaction
      # before readiness so an idle writer owns no connection or snapshot.
      self._db.rollback()
      self._session_ready.set()
    except BaseException:
      # The session factory raising at first use is thread-fatal: there
      # is no session to write through.  Mark fatal and fail every queued
      # ack rather than dying silently and hanging awaiters.
      log.exception("chat writer session factory failed")
      self._go_fatal()
      return
    cmd: _Command | None = None
    try:
      while True:
        self._gate.wait()
        cmd = self._q.get()
        if isinstance(cmd, DrainAndStop):
          _safe_set_result(cmd.ack, None)
          return
        if isinstance(cmd, Barrier):
          _safe_set_result(cmd.ack, None)
          continue
        # Cheap defense against an abandoned ack on a run-marker-SETTING
        # command: a `StartTurn` / `PromotePending` whose caller already gave
        # up (its `asyncio.wrap_future` ack was cancelled, or is otherwise
        # done) must NOT mutate state — the awaiter has moved on, so
        # committing now would promote/start a turn nobody will run AND set
        # the durable run marker for it, stranding a queued send (the FIX-1
        # hazard: a timed-out promote that still commits after the
        # continuation flow abandoned it).
        #
        # Scope is deliberately narrow: only these two. `AnswerQuestion` must
        # persist EVEN when its ack is abandoned (the Stop-races-answer
        # contract — the route re-claims by identity and returns 410, but the
        # answer is durable regardless; see chats_stream + the
        # stop-races-answer tests). `Finalize`/`QuestionCommit`/`PersistError`
        # are terminal transcript writes that are beneficial to land even if
        # the awaiter went away. `Clear*`/`Cancel*`/`Replace*` are idempotent
        # convergence writes. So the skip targets exactly the commands whose
        # post-abandon commit strands a turn. The `finally` still GCs the
        # key's fence epoch for the skipped command.
        if (
          isinstance(cmd, (
            StartTurn, StartContinuation, StartActivityContinuation,
            PromotePending,
          ))
          and cmd.ack is not None
          and cmd.ack.done()
        ):
          log.warning(
            "chat writer skipping %s with abandoned ack chat_id=%s",
            type(cmd).__name__, cmd.chat_id,
          )
          self._gc_generation(cmd.chat_id, cmd.run_token)
          continue
        try:
          # `expire_all` before each command so a row dirtied by an
          # ALLOWED direct writer (e.g. session_id persistence, still on
          # the loop at C2) is re-read fresh — the actor's long-lived
          # session would otherwise serve a stale identity-map copy and
          # clobber that write.
          self._db.expire_all()
          result = self._dispatch(self._db, cmd)
          _end_command_transaction(self._db)
          _safe_set_result(cmd.ack, result)
        except SQLAlchemyError as exc:
          # A DB-level failure (broken session / commit error the helpers
          # didn't swallow) can poison the session for every later command.
          # Roll back, fail this ack, and recreate the session so the actor
          # keeps serving.  If recreation itself fails there is no session
          # to write through — escalate to the thread-fatal path so callers
          # see a raised ack rather than a hang.
          # Drop readiness the instant the session is known-poisoned — before
          # the ack/recreate work below — so a concurrent `/api/ready` in this
          # window can't read the still-set event and report ready against a
          # dead session. `_recreate_session` re-sets it once a fresh session
          # opens (or leaves it clear and goes fatal if the factory fails).
          self._session_ready.clear()
          if hasattr(exc, "hide_parameters"):
            exc.hide_parameters = True
          # SQLAlchemy's exception string/traceback includes bound values,
          # potentially transcript content. Log only the DBAPI result code.
          log.warning(
            "chat writer DB error on %s; recreating session: %s",
            type(cmd).__name__, _dbapi_error_text(exc),
          )
          _safe_set_exception(cmd.ack, exc)
          _safe_set_exception(self._inflight_ack, exc)
          self._inflight_ack = None
          self._recreate_session()  # raises to the outer handler on failure
        except Exception as exc:
          # A non-DB command failure must not kill the actor: log, roll
          # back the poisoned transaction, fail this command's ack, keep
          # serving.  For a coalesced `_SnapshotReady`, `cmd.ack` is the
          # marker's None ack — the ack a caller awaits is the popped
          # snapshot's (`_inflight_ack`), so fail that too.
          from app.chat_shares import AccessEnded
          from app.owner_input_requests import RequestChanged
          if isinstance(exc, AccessEnded):
            log.info("chat writer refused %s: the guest's access ended", type(cmd).__name__)
          elif isinstance(exc, ScopedStartRefused):
            # An expected outcome the caller maps, not a writer failure.
            log.info("chat writer refused a scoped start: %s", exc)
          elif isinstance(exc, CommitDropped):
            log.warning("chat writer command dropped: %s", type(cmd).__name__)
          elif isinstance(exc, (RequestChanged, RestartCardStateChanged)):
            # An owner request that changed since it was read: refused, mapped.
            log.info("chat writer refused %s: %s", type(cmd).__name__, exc)
          else:
            log.exception(
              "chat writer command failed: %s", type(cmd).__name__
            )
          try:
            self._db.rollback()
          except Exception:
            log.exception("chat writer rollback failed")
          _safe_set_exception(cmd.ack, exc)
          _safe_set_exception(self._inflight_ack, exc)
          self._inflight_ack = None
        finally:
          # A must-persist command ends a unit of work for its key; reclaim
          # the key's fence epoch whether the commit succeeded or raised (the
          # run_token won't be reused).  GC is a no-op unless the key is fully
          # quiescent, so a post-fence snapshot enqueued for the same key
          # keeps its epoch.
          if isinstance(cmd, _FENCE_COMMANDS):
            self._gc_generation(cmd.chat_id, cmd.run_token)
    except BaseException:
      # Thread-fatal (a BaseException the per-command handler didn't
      # catch — e.g. the queue broke, or session recreation failed): fail
      # every outstanding and future ack so no awaiter hangs forever.
      # Also fail the in-flight command's ack, which the inner handler
      # never reached, AND the popped snapshot's ack (`_inflight_ack`) —
      # which `_go_fatal` can't reach because it was already removed from
      # `_pending`.
      log.exception("chat writer thread died")
      exc = sys.exc_info()[1]
      _safe_set_exception(cmd.ack if cmd is not None else None, exc)
      _safe_set_exception(self._inflight_ack, exc)
      self._inflight_ack = None
      self._go_fatal()
    finally:
      try:
        if self._db is not None:
          self._db.close()
      except Exception:
        log.exception("chat writer session close failed")

  def _recreate_session(self) -> None:
    """Roll back + close the poisoned session and open a fresh one.

    Called from the consumer's DB-error branch.  Any failure here (the
    factory raising, or the old session refusing to close) is re-raised so
    the outer `except BaseException` runs `_go_fatal` — a writer with no
    usable session must fail callers' acks, not silently spin.
    """
    old = self._db
    # The session is going away — readiness must report not-ready for the WHOLE
    # recreate window. Cleared before we drop `_db` and re-set only once the
    # replacement actually opens, so a hung/raising factory below keeps the
    # writer looking not-ready (a raise propagates to `_go_fatal`) instead of
    # advertising a session it doesn't have.
    self._session_ready.clear()
    self._db = None
    try:
      old.rollback()
    except Exception:
      log.exception("chat writer rollback failed during session recreate")
    try:
      old.close()
    except Exception:
      log.exception("chat writer close failed during session recreate")
    self._db = self._open_session()
    # Same readiness contract as `_run`: prove the replacement session executes
    # before re-advertising ready. A raising probe propagates to the consumer's
    # outer `except BaseException` → `_go_fatal`, leaving readiness clear rather
    # than advertising a session that can't persist.
    self._db.execute(text("SELECT 1"))
    self._db.rollback()
    self._session_ready.set()

  def _dispatch(self, db, cmd: _Command):
    """Apply one command's persistence effect against the actor's session.

    Each command maps to a real DB mutation (the dispatch table in
    this method).  Must-persist commands
    commit before their ack resolves and RAISE to fail the ack when the
    commit didn't land; `PersistTranscript`/`PersistError` are
    fire-and-forget (a later snapshot/Finalize repairs a dropped write).

    The mechanics tests in `test_chat_writer.py` drive the actor with a
    `_RecordingSession` stub (no `.query`) to assert ordering / coalescing
    / fencing without a DB; the snapshot commands detect that stub via its
    `record_commit`/`commit_test` hooks and route there instead of the
    real helpers.  The contention tests in `test_chat_writer_contention`
    drive a real `SessionLocal`, exercising the real dispatch below.
    """
    if (isinstance(cmd, (QuestionCommit, AnswerQuestion, Finalize, FinishRun))
        or isinstance(cmd, AppendPending) and (
          bool(cmd.answers) or cmd.user_msg.get("kind") == DEPENDENCY_RESULT_MESSAGE_KIND)
        or isinstance(cmd, ReplaceTranscript) and cmd.messages is not None):
      # These commands may publish/settle a saved card or its dependents.
      # Fence BEFORE reading the chat/card: a later stage_* lock alone would
      # not protect a source marker read before a concurrent subscription.
      # A dependency-result append also fences withdrawal's receivability
      # check. Plain queue appends, title-only updates and ParkRun touch no
      # graph edge or decision disposition, so need no owner-wide lock.
      from app.decision_cards import fence_decisions
      fence_decisions(db)
    if isinstance(cmd, WithdrawWait):
      return self._withdraw_wait(db, cmd)
    if isinstance(cmd, WithdrawGoalDependency):
      return self._withdraw_goal_dependency(db, cmd)
    if isinstance(cmd, ReconcileClaimSources):
      from app.goal_dependency_sources import stage_reconcile_claim_sources
      resolved = stage_reconcile_claim_sources(db)
      if not _commit_or_rollback(db):
        raise _PersistFailed("ReconcileClaimSources did not persist")
      return resolved
    if isinstance(cmd, _SnapshotReady):
      if self._on_snapshot_ready_for_test is not None:
        # Test hook: lets a test interleave a fence between dequeue and take.
        self._on_snapshot_ready_for_test()
      pending = self._take_pending(cmd.chat_id, cmd.run_token, cmd.generation)
      if pending is None:
        # Superseded/invalidated, or a stale pre-fence marker — no-op.
        return None
      # Record the originating snapshot's ack as in-flight so BOTH the
      # per-command `except` and the fatal `except BaseException` resolve it
      # (the marker's own ack is None).  Cleared only after the commit and
      # its ack succeed.
      self._inflight_ack = pending.ack
      result = self._persist_live_message(
        db, pending.chat_id, pending.snapshot, pending.thinking_stashes,
        pending.run_token,
      )
      _safe_set_result(pending.ack, result)
      self._inflight_ack = None
      # The committed snapshot was popped from `_pending`/`_outstanding`; if no
      # newer snapshot re-added the key it is now dead — reclaim its generation
      # epoch so the map can't grow unbounded.
      self._gc_generation(cmd.chat_id, cmd.run_token)
      return None
    if isinstance(cmd, _TestPersist):
      # Test-only non-coalescing per-command persist (raw FIFO ordering).
      return self._commit_snapshot(db, {"_test_payload": cmd.payload})
    if isinstance(cmd, PersistError):
      # Fire-and-forget like PersistTranscript: an unwritten error state is
      # repaired by a later Finalize/snapshot; never raises.
      return self._persist_live_message(
        db, cmd.chat_id, cmd.snapshot, cmd.thinking_stashes, cmd.run_token,
      )
    if isinstance(cmd, PersistTranscriptBarrier):
      result = self._persist_live_message(
        db, cmd.chat_id, cmd.snapshot, cmd.thinking_stashes, cmd.run_token,
      )
      if result is not True:
        raise _PersistFailed("PersistTranscriptBarrier did not persist")
      return True
    if isinstance(cmd, PersistTranscript):
      # Defensive: a directly-enqueued PersistTranscript (no current path
      # does this) still commits its own snapshot.
      return self._persist_live_message(
        db, cmd.chat_id, cmd.snapshot, cmd.thinking_stashes, cmd.run_token,
      )
    if isinstance(cmd, QuestionCommit):
      # Save-before-broadcast: the commit MUST land before the ack resolves
      # so the runner only broadcasts the card after the question_id
      # persisted.  Anything but APPLIED (a NOOP on a missing row / empty
      # transcript, or a DROPPED commit) raises so the caller does NOT
      # broadcast a card whose question was never written.
      # Record which question the chat is now parked on — the durable, position-
      # independent openness marker every read surface trusts (models.Chat).
      # Stage it before the transcript helper commits so the card and its
      # answerability identity become durable in one transaction.
      qid = next(
        (
          block.get("question_id")
          for block in reversed(cmd.snapshot.get("blocks") or [])
          if block.get("type") == "question" and not block.get("answers")
        ),
        None,
      )
      if not qid:
        raise _PersistFailed("QuestionCommit has no open question id")
      outcome = self._persist_question_required(
        db, cmd.chat_id, cmd.snapshot, qid, cmd.thinking_stashes,
        secure_request=cmd.secure_request,
      )
      if outcome is not _WriteOutcome.APPLIED:
        raise _PersistFailed(f"QuestionCommit did not persist ({outcome.value})")
      return True
    if isinstance(cmd, ShowOwnerRequests):
      return self._show_owner_requests(db, cmd)
    if isinstance(cmd, PressRestartRequest):
      return self._press_restart_request(db, cmd)
    if isinstance(cmd, MuteOwnerRequests):
      return self._mute_owner_requests(db, cmd)
    if isinstance(cmd, ClaimSecureInput):
      chat = _active_chat(db, cmd.chat_id)
      row = db.get(models.SavedSecureInput, cmd.request_id)
      request = db.get(models.OwnerInputRequest, cmd.request_id)
      if request is not None:
        return self._claim_sealed_request(db, cmd, chat, row, request)
      if (chat is None or row is None or row.chat_id != cmd.chat_id
          or chat.pending_question_id != cmd.request_id):
        return {"status": "closed"}
      if row.status != "pending":
        return {"status": row.status}
      row.status = "consuming"
      if not _commit_or_rollback(db):
        raise _PersistFailed("ClaimSecureInput did not persist")
      return {"status": "claimed", "command": list(row.command_json),
              "cwd": row.cwd, "action": row.action}
    if isinstance(cmd, SettleSecureInput):
      return self._settle_secure_input(db, cmd)
    if isinstance(cmd, Finalize):
      # Must-persist terminal write: a NOOP (missing row / empty transcript /
      # no blocks) is a silent loss, not a success — raise so the caller does
      # not promote the queue / schedule a continuation on a write that never
      # landed.
      return self._finalize_required(
        db,
        cmd.chat_id,
        cmd.snapshot,
        cmd.thinking_stashes,
        run_token=cmd.run_token,
        incorporate_activity_delivery=cmd.incorporate_activity_delivery,
      )
    if isinstance(cmd, AnswerQuestion):
      return self._answer_question(db, cmd)
    if isinstance(cmd, PrepareChatStop):
      return self._prepare_chat_stop(db, cmd)
    if isinstance(cmd, PersistSessionId):
      return self._persist_session_id(db, cmd)
    if isinstance(cmd, RecordRunMetrics):
      return self._record_run_metrics(db, cmd)
    if isinstance(cmd, AdmitProviderExecution):
      return self._admit_provider_execution(db, cmd)
    if isinstance(cmd, AcknowledgeProviderSuccess):
      return self._acknowledge_provider_success(db, cmd)
    if isinstance(cmd, RecordAgentLifecycle):
      from app.agent_lifecycle import record_event
      return record_event(db, cmd.values)
    if isinstance(cmd, StashToolOutput):
      return self._stash_tool_output(db, cmd)
    if isinstance(cmd, RecordGeneratedFile):
      return self._record_generated_file(db, cmd)
    if isinstance(cmd, CheckGeneratedFileCapacity):
      from app.generated_files import MAX_RECORDED_ROWS_PER_CHAT
      from app.models import GeneratedFile
      recorded = db.query(GeneratedFile.name).filter(
        GeneratedFile.chat_id == cmd.chat_id,
      ).limit(MAX_RECORDED_ROWS_PER_CHAT).count()
      return max(0, MAX_RECORDED_ROWS_PER_CHAT - recorded)
    if isinstance(cmd, ResolveGeneratedFilePublication):
      from app.models import GeneratedFile
      row = db.query(GeneratedFile).filter(
        GeneratedFile.chat_id == cmd.chat_id,
        GeneratedFile.path == cmd.path,
      ).first()
      return row.name if row is not None else None
    if isinstance(cmd, StashThinkingTrace):
      return self._stash_thinking_trace(db, cmd)
    if isinstance(cmd, MigrateChat):
      return self._migrate_chat(db, cmd)
    if isinstance(cmd, BackfillAssistantIdentity):
      return self._backfill_assistant_identity(db, cmd)
    if isinstance(cmd, ReconcileStartupChat):
      return self._reconcile_startup_chat(db, cmd)
    if isinstance(cmd, StartTurn):
      return self._start_turn(db, cmd)
    if isinstance(cmd, StartContinuation):
      return self._start_continuation(db, cmd)
    if isinstance(cmd, StartActivityContinuation):
      return self._start_activity_continuation(db, cmd)
    if isinstance(cmd, PromoteRunToGoal):
      return self._promote_run_to_goal(db, cmd)
    if isinstance(cmd, ClearPresentedGoal):
      return self._clear_presented_goal(db, cmd)
    if isinstance(cmd, AppendPending):
      return self._append_pending(db, cmd)
    if isinstance(cmd, AppendSteeredUserMessage):
      return self._append_steered_user_message(db, cmd)
    if isinstance(cmd, AppendSideQuestion):
      return self._append_side_question(db, cmd)
    if isinstance(cmd, AppendGuestAgentMessage):
      return self._append_guest_agent_message(db, cmd)
    if isinstance(cmd, BeginNoteRecovery):
      return self._begin_note_recovery(db, cmd)
    if isinstance(cmd, PersistCompaction):
      return self._persist_compaction(db, cmd)
    if isinstance(cmd, (BeginManualCompaction, AdvanceManualCompaction, EndManualCompaction)):
      from app.manual_compaction import persist_manual_progress
      result = persist_manual_progress(db, cmd)
      if not _commit_or_rollback(db):
        raise _PersistFailed("Manual compaction progress did not persist")
      return result
    if isinstance(cmd, AuthorizeCheckpoint):
      return self._authorize_checkpoint(db, cmd)
    if isinstance(cmd, SwitchProviderWithCompaction):
      return self._switch_provider_with_compaction(db, cmd)
    if isinstance(cmd, PromotePending):
      return self._promote_pending(db, cmd)
    if isinstance(cmd, RejectBrowserPending):
      return self._reject_browser_pending(db, cmd)
    if isinstance(cmd, CancelPending):
      return self._cancel_pending(db, cmd)
    if isinstance(cmd, UpdatePending):
      return self._update_pending(db, cmd)
    if isinstance(cmd, HoldPending):
      return self._hold_pending(db, cmd)
    if isinstance(cmd, ReleaseHeld):
      return self._release_held(db, cmd)
    if isinstance(cmd, ReplaceTranscript):
      return self._replace_transcript(db, cmd)
    if isinstance(cmd, FinishRun):
      return self._finish_run(db, cmd)
    if isinstance(cmd, RecoverWedgedRun):
      return self._recover_wedged_run(db, cmd)
    if isinstance(cmd, ParkRun):
      return self._park_run(db, cmd)
    if isinstance(cmd, PrepareRestartIntents):
      return self._prepare_restart_intents(db, cmd)
    if isinstance(cmd, ResolvePark):
      return self._resolve_park(db, cmd)
    if isinstance(cmd, PostponeResourcePark):
      return self._postpone_resource_park(db, cmd)
    if isinstance(cmd, PrepareAutoResume):
      return self._prepare_auto_resume(db, cmd)
    raise NotImplementedError(type(cmd).__name__)

  # -- real DB dispatch (one method per command) -------------------------
  # Each method runs on the actor thread against `db` (the actor's single
  # session), delegating to the module-level persistence helpers below so
  # the RMW logic lives in one place.  `_RecordingSession`-stub detection
  # (`record_commit`) keeps the mechanics tests DB-free.

  def _persist_message(self, db, chat_id: str, snapshot: dict) -> bool:
    """Write `snapshot` as the chat's last assistant message.

    Backs `PersistTranscript`/`PersistError`/`QuestionCommit`/the coalesced
    snapshot path — all of which replace the in-progress assistant message
    with the full current snapshot.
    """
    if hasattr(db, "record_commit"):
      return self._commit_snapshot(db, snapshot)
    return update_last_assistant_message(db, chat_id, snapshot)

  def _persist_live_message(
    self, db, chat_id: str, snapshot: dict, thinking_stashes: list | None = None,
    run_token: str = "",
  ) -> bool:
    """Replace only the bounded in-flight assistant snapshot.

    A superseded run's snapshot keeps only its thinking sidecars: the chat's
    live reply and assistant identity belong to the newer run, and the old
    run's own reply is kept by its Finalize.
    """
    if hasattr(db, "record_commit"):
      return self._commit_snapshot(db, snapshot)
    if self._run_superseded(db, chat_id, run_token):
      if thinking_stashes and _active_chat(db, chat_id) is not None:
        self._stage_thinking_stashes(db, thinking_stashes)
        return _commit_or_rollback(db)
      return True
    if thinking_stashes:
      if _active_chat(db, chat_id) is None:
        return True
      self._stage_thinking_stashes(db, thinking_stashes)
    # Preserve the long-standing three-argument seam for ordinary snapshots
    # (tests and diagnostic spies patch it directly). Only sidecar-bearing
    # snapshots need the guarded tri-state return.
    if thinking_stashes:
      result = update_live_assistant(db, chat_id, snapshot, require_row=True)
    else:
      result = update_live_assistant(db, chat_id, snapshot)
    if result is None:
      # A cross-process delete won after the active-row precheck. Do not leave
      # staged sidecars in this long-lived actor session for a later commit.
      db.rollback()
      return True
    return result

  def _persist_question_required(
    self,
    db,
    chat_id: str,
    snapshot: dict,
    question_id: str,
    thinking_stashes: list | None = None,
    *, secure_request: dict | None = None,
  ):
    """Atomically persist a question card and its open-question identity.

    The dispatch raises unless this is APPLIED, so a NOOP (missing row / empty
    transcript) fails the ack instead of falsely succeeding. On the DB-free
    recording stub a recorded commit IS the write, so it reports APPLIED.
    """
    if hasattr(db, "record_commit"):
      self._commit_snapshot(db, snapshot)
      return _WriteOutcome.APPLIED
    chat = _active_chat(db, chat_id)
    if chat is None:
      return _WriteOutcome.NOOP
    from app.decision_cards import stage_decision_outcome, stage_saved_decision
    if chat.pending_question_id and chat.pending_question_id != question_id:
      stage_decision_outcome(db, chat, chat.pending_question_id, "superseded")
    card = next((block for block in snapshot.get("blocks", [])
                 if block.get("type") == "question" and block.get("question_id") == question_id), None)
    if card is not None:
      from app.chat_message_identity import assistant_message_run_id
      owner = db.get(models.ChatRun, assistant_message_run_id(snapshot.get("id"))) if snapshot.get("id") else None
      stage_saved_decision(db, chat, card, source_goal_id=owner.goal_id if owner else None)
    set_pending_question_id(db, chat, question_id)
    if secure_request is not None:
      # Only pre-authored execution metadata crosses this persistence seam.
      # Deliberately enumerate keys: submitted values can never be staged.
      db.add(models.SavedSecureInput(
        request_id=question_id, chat_id=chat_id,
        command_json=list(secure_request["command"]),
        cwd=secure_request["cwd"], action=secure_request["action"],
        status="pending",
      ))
    if thinking_stashes:
      self._stage_thinking_stashes(db, thinking_stashes)
    outcome = _apply_last_assistant_message(db, chat_id, snapshot)
    if outcome is not _WriteOutcome.APPLIED:
      db.rollback()
    return outcome

  def _finalize_required(
    self,
    db,
    chat_id: str,
    snapshot: dict,
    thinking_stashes: list | None = None,
    *,
    run_token: str = "",
    incorporate_activity_delivery: bool = False,
  ) -> bool:
    """Force-complete tool blocks and write the terminal assistant message.

    Backs `Finalize` and returns True after its required commit. A NOOP
    (missing row / empty transcript / no blocks) fails the ack instead of
    falsely succeeding. `snapshot["blocks"]` is the accumulated block list;
    `finalize_response_outcome` closes any running tool blocks before
    persisting. On the recording stub the recorded commit IS the terminal
    write.
    """
    if hasattr(db, "record_commit"):
      self._commit_snapshot(db, snapshot)
      return True
    chat = _active_chat(db, chat_id)
    if chat is None:
      raise _PersistFailed("Finalize did not persist (noop)")
    # A superseded run's reply is still kept, under its own identity, but the
    # chat's live reply, assistant identity and question belong to the newer
    # run.
    superseded = self._run_superseded(db, chat_id, run_token)
    # Native questions end with their provider turn. A continuation card is
    # deliberately handed off BY ending the turn, so keep its exact committed
    # marker. Never reconstruct it from an old snapshot: an early answer or
    # Stop may already have cleared it while the turn was finishing.
    keeps_owner_handoff = superseded or any(
      block.get("type") == "question"
      and block.get("response_mode") == "continuation"
      and block.get("question_id") == chat.pending_question_id
      and not block.get("answers")
      for block in (snapshot.get("blocks") or [])
    )
    if not keeps_owner_handoff:
      from app.decision_cards import stage_decision_outcome
      # Native Finalize precedes both resumable ParkRun and terminal
      # FinishRun. A retained card has not ended merely because its transient
      # marker is cleared; the lifecycle owner decides its disposition.
      retained = any(block.get("type") == "question"
        and block.get("question_id") == chat.pending_question_id
        for block in snapshot.get("blocks") or [])
      if not retained:
        stage_decision_outcome(db, chat, chat.pending_question_id, "superseded")
      set_pending_question_id(db, chat, None)
    if thinking_stashes:
      self._stage_thinking_stashes(db, thinking_stashes)
    terminal_snapshot = copy.deepcopy(snapshot)
    if not isinstance(terminal_snapshot, dict):
      raise _PersistFailed("Finalize did not persist (invalid snapshot)")
    # Current sinks stamp the exact assistant-segment identity. Setup-time
    # failures can finalize before a sink exists, so fall back to the physical
    # run identity there. Never rebuild a terminal message from blocks: doing
    # so discards the identity that owns its durable row.
    if terminal_snapshot.get("id") is None and run_token:
      terminal_snapshot["id"] = run_token
    # Stage, but do not commit, the terminal transcript. Any admitted helper
    # result that the provider accepted is consumed below in this SAME
    # transaction; a failed commit rolls both facts back and keeps the result
    # redeliverable.
    # A superseded save writes only its own row: the chat's live reply and
    # assistant identity stay with the newer run. Its run's first reply, saved
    # for the first time, goes right after the owner rows that started its
    # exact assistant segment (the run-start rows for the initial segment).
    late = None
    if superseded:
      reply_id = terminal_snapshot.get("id")
      late = _SupersededSave(origin_cid=(
        self._reply_origins.get((chat_id, str(reply_id)))
        if assistant_message_run_id(reply_id) == run_token else None
      ))
    outcome = finalize_response_outcome(
      db, chat_id, terminal_snapshot, commit=False, superseded=late,
    )
    if outcome is _WriteOutcome.NOOP:
      # The sink only submits Finalize with non-empty blocks, so a NOOP here
      # means the row had nothing to finalize onto. Distinguish two causes: a
      # STILL-EXISTING chat whose transcript was wiped by a concurrent
      # ReplaceTranscript is benign (nothing to save, not a failure) — promote
      # to APPLIED so the dispatch doesn't raise a spurious "could not be
      # saved". A missing / soft-deleted row stays a hard NOOP (dispatch
      # raises → FAILED_LEAVE_MARKER → reconciliation), because delete owns the
      # row's removal and a stray finalize must not resurrect it.
      from app.models import Chat
      still_exists = db.query(Chat).filter(
        Chat.id == chat_id,
        Chat.deleted_at.is_(None),
      ).first()
      if still_exists is not None:
        db.rollback()
        return True
    if outcome is _WriteOutcome.APPLIED:
      try:
        if incorporate_activity_delivery:
          self._stage_activity_delivery_consumption(
            db, chat_id=chat_id, run_token=run_token,
          )
      except Exception:
        db.rollback()
        raise
      if not _commit_or_rollback(db):
        raise _PersistFailed("Finalize did not persist (dropped)")
      return True
    else:
      db.rollback()
      raise _PersistFailed(f"Finalize did not persist ({outcome.value})")

  def _answer_question(self, db, cmd: AnswerQuestion) -> bool:
    """Re-read the chat fresh, merge answers into the question block, commit.

    Raises `_PersistFailed` when no matching block was found or the commit
    dropped, so the answer route returns 503 and the pending question stays
    registered for retry instead of the future resolving on a lost write.
    """
    chat = _active_chat(db, cmd.chat_id)
    if chat is None:
      raise _PersistFailed("AnswerQuestion: chat not found or deleted")
    # A lost-acknowledgement retry can reapply the same answer. Only the first
    # accepted answer may restore an archive created since that first write.
    from app.questions import saved_question
    card = saved_question(chat, cmd.question_id)
    if card is None and not cmd.question_id:
      card = next((block for _seq, message in transcript_rows.reverse_iter(db, chat)
                   if message.get("role") == "assistant"
                   for block in reversed(message.get("blocks") or [])
                   if block.get("type") == "question"), None)
    if card is None and isinstance(chat.live_assistant, dict):
      card = next((block for block in reversed(
                     chat.live_assistant.get("blocks") or [])
                   if block.get("type") == "question"
                   and (not cmd.question_id
                        or block.get("question_id") == cmd.question_id)), None)
    first_answer = card is not None and not (
      "answers" in card or "selected_options" in card
    )
    if cmd.legacy_save_only:
      from app.questions import (
        AnswerConflict,
        accepts_saved_answer,
        has_quiet_options,
        validate_saved_answer,
      )
      # Check the actual write target inside the actor: an unkeyed legacy
      # request must not bypass a card published after the route's read.
      candidates = itertools.chain(
        [chat.live_assistant] if isinstance(chat.live_assistant, dict) else [],
        (message for _seq, message in transcript_rows.reverse_iter(db, chat)),
      )
      card = next((block for message in candidates
                   if message.get("role") == "assistant"
                   for block in reversed(message.get("blocks") or [])
                   if block.get("type") == "question"
                   and (not cmd.question_id or block.get("question_id") == cmd.question_id)), None)
      if card and (has_quiet_options(card) or card.get("secure_input")):
        raise AnswerConflict("Use the question card to submit this answer.")
      if cmd.require_exact_card:
        if card is None:
          raise AnswerConflict("This question is no longer open.")
        if "answers" in card:
          if card["answers"] == cmd.answers:
            return True
          raise AnswerConflict("This question already has a different answer.")
        if not accepts_saved_answer(chat, cmd.question_id):
          raise AnswerConflict("This question is no longer open.")
        validate_saved_answer(card, cmd.answers, None)
    metadata = (
      {"selected_options": cmd.selected_options}
      if cmd.selected_options is not None else None
    )
    if cmd.close_without_reply:
      from app.questions import (
        AnswerConflict, accepts_saved_answer, closes_without_reply,
        require_quiet_close_holds_no_claim, saved_question,
      )
      card = saved_question(chat, cmd.question_id)
      if card is None or not closes_without_reply(card, cmd.answers, cmd.selected_options):
        raise AnswerConflict("This answer cannot close the question without a reply.")
      if card.get("answers"):
        if (card.get("answer_turn") == "none" and card["answers"] == cmd.answers
            and card.get("selected_options") == cmd.selected_options):
          return True  # Lost acknowledgement: never clear a newer question.
        raise AnswerConflict("This question already has a different answer.")
      if not accepts_saved_answer(chat, cmd.question_id):
        raise AnswerConflict("This question is no longer open.")
      require_quiet_close_holds_no_claim(db, chat, cmd.question_id)
      metadata = {"answer_turn": "none", "selected_options": cmd.selected_options}
      # An explicit no-reply answer remains no-reply. Record its actual actor
      # on the card's exact Goal, not a normal unattended open ending.
      # Locate ownership from the card's physical reply, never the latest Goal.
      owner_run = _question_owner_run(db, chat, cmd.question_id)
      owner_goal = db.get(models.ChatGoal, owner_run.goal_id) if (
        owner_run is not None and owner_run.chat_id == chat.id and owner_run.goal_id
      ) else None
      from app.goals import stage_goal_hold
      if owner_goal is not None and stage_goal_hold(
        owner_goal, cause="quiet_answer", actor=cmd.answer_actor,
        source_id=cmd.question_id, run_id=owner_run.id,
        actor_id=cmd.answer_actor_id,
      ):
        _settle_ended_goal_claims(db, owner_goal)
    applied = apply_answers_to_last_question(
      chat, cmd.answers, cmd.question_id, metadata=metadata,
    )
    if not applied:
      raise _PersistFailed("AnswerQuestion: no matching question block")
    # The question is answered — clear the durable open-question marker in the
    # same commit so every read surface unblocks atomically with the answer.
    # A retained older card can be answered without orphaning a newer one.
    if cmd.question_id is None or chat.pending_question_id == cmd.question_id:
      set_pending_question_id(db, chat, None)
    # Keep drawer recency separate from generic transcript writes, but advance
    # it when a participant answers so a parked chat returns to the top as soon
    # as the answer commits (including the same-turn answer-delivery path).
    from datetime import UTC, datetime
    chat.activity_at = datetime.now(UTC)
    chat_archive.restore_on_accepted_input(
      chat, cmd.restore_archived and first_answer,
    )
    if not _commit_or_rollback(db):
      raise _PersistFailed("AnswerQuestion did not persist")
    _publish_goal_runtime_changed(db, cmd.chat_id)
    return True

  def _persist_session_id(self, db, cmd: PersistSessionId) -> bool:
    """Save the chat's provider session/thread id without touching transcript.

    This is intentionally not a broad fence: it updates only the scalar
    `session_id` column, and the actor expires its identity map before each
    command so later JSON-blob writes see the fresh scalar value.
    """
    if not cmd.chat_id or not cmd.session_id:
      return False
    from app.models import Chat

    chat = db.query(Chat).filter(
      Chat.id == cmd.chat_id,
      Chat.deleted_at.is_(None),
    ).first()
    if chat is None:
      raise _PersistFailed("PersistSessionId: chat not found or deleted")
    if chat.session_id == cmd.session_id:
      return True
    chat.session_id = cmd.session_id
    if not _commit_or_rollback(db):
      raise _PersistFailed("PersistSessionId did not persist")
    return True

  def _stage_remove_pending_result_notices(
    self, db, chat, *, message_kind: str, result_id: str, resolve_result,
  ) -> None:
    """Remove only notices bound to this exact result's saved ownership."""
    pending = list(chat.pending_messages or [])
    kept = [message for message in pending
      if not (message.get("kind") == message_kind
        and (target := resolve_result(db, chat.id, message)) is not None
        and target.id == result_id)]
    if len(kept) != len(pending):
      _replace_pending(chat, kept)

  def _stage_interrupt_unadmitted_carriers(
    self, db, chat, *, tokens: tuple[str, ...], goal_id: str | None, end_reason: str,
  ) -> set[str]:
    """Retire exact unentered carriers; release actor ownership only after commit."""
    from app.timeutil import now_naive_utc
    stopped_tokens = set()
    for token in tokens:
      carrier = db.get(models.ChatRun, token)
      if (carrier is not None and carrier.chat_id == chat.id
          and carrier.goal_id == goal_id and carrier.status == "running"
          and carrier.provider_execution_admitted is False):
        carrier.status = "interrupted"
        carrier.end_reason = end_reason
        carrier.ended_at = now_naive_utc()
        stopped_tokens.add(token)
        if (chat.live_assistant or {}).get("id") == token:
          chat.live_assistant = None
        if chat.active_assistant_message_id == token:
          chat.active_assistant_message_id = None
    return stopped_tokens

  def _withdraw_wait(self, db, cmd: WithdrawWait) -> dict:
    from app.continuations import WAIT_RESULT_MESSAGE_KIND
    from app.run_state import _wait_result_row
    from app.chat_waits import (
      _WITHDRAWN_DISPOSITIONS, _broadcast_changed, _cancel_active_check,
      serialize_wait, stage_withdraw_wait,
    )
    row = db.get(models.ChatWait, cmd.wait_id)
    if row is None or row.chat_id != cmd.chat_id:
      return {"id": cmd.wait_id, "disposition": "not_withdrawable",
        "detail": "This Wait is no longer available."}
    outcome = stage_withdraw_wait(db, row)
    stopped_tokens = set()
    if outcome["disposition"] in _WITHDRAWN_DISPOSITIONS:
      chat = db.get(models.Chat, cmd.chat_id)
      self._stage_remove_pending_result_notices(db, chat,
        message_kind=WAIT_RESULT_MESSAGE_KIND, result_id=row.id, resolve_result=_wait_result_row)
      stopped_tokens = self._stage_interrupt_unadmitted_carriers(
        db, chat,
        tokens=("wait-resume-" + row.id, "wait-resume-" + row.id + ".retry"),
        goal_id=row.goal_id, end_reason="wait_withdrawn",
      )
    # Capture the response in this transaction, not a route-side read that
    # could mix an earlier disposition with a later provider receipt.
    result = {**serialize_wait(row, db=db, withdrawal_outcome=outcome), **outcome}
    if not _commit_or_rollback(db):
      raise _PersistFailed("WithdrawWait did not persist")
    if outcome["disposition"] in _WITHDRAWN_DISPOSITIONS:
      if self._run_token_owner.get(cmd.chat_id) in stopped_tokens:
        self._run_token_owner.pop(cmd.chat_id, None)
      _cancel_active_check(cmd.wait_id)
      _broadcast_changed(cmd.chat_id)
    return result

  def _withdraw_goal_dependency(self, db, cmd: WithdrawGoalDependency) -> str:
    from app.decision_cards import fence_decisions
    from app.goal_dependencies import stage_withdraw_dependency, dependency_result_row
    from app.continuations import DEPENDENCY_RESULT_MESSAGE_KIND
    fence_decisions(db)
    result = stage_withdraw_dependency(db, cmd.chat_id, cmd.dependency_id)
    stopped_tokens = set()
    if result == "withdrawn":
      chat = db.get(models.Chat, cmd.chat_id)
      row = db.get(models.GoalDependency, cmd.dependency_id)
      # Queue/transcript ownership stays here, not in the dependency module.
      # Rechecking at enqueue, turn admission and provider admission closes
      # the read-before-withdraw windows without cancelling unrelated work.
      self._stage_remove_pending_result_notices(db, chat,
        message_kind=DEPENDENCY_RESULT_MESSAGE_KIND, result_id=row.id, resolve_result=dependency_result_row)
      stopped_tokens = self._stage_interrupt_unadmitted_carriers(
        db, chat,
        tokens=("dependency-resume-" + row.id, "dependency-resume-" + row.id + ".retry"),
        goal_id=row.waiting_goal_id, end_reason="dependency_withdrawn",
      )
    if not _commit_or_rollback(db):
      raise _PersistFailed("WithdrawGoalDependency did not persist")
    if result == "withdrawn":
      if self._run_token_owner.get(cmd.chat_id) in stopped_tokens:
        self._run_token_owner.pop(cmd.chat_id, None)
      _publish_goal_runtime_changed(db, cmd.chat_id)
    return result

  def _admit_provider_execution(self, db, cmd: AdmitProviderExecution) -> None:
    """Only the current, never-admitted physical run may enter its provider."""
    from app.run_state import latest_run

    chat = _active_chat(db, cmd.chat_id)
    run = latest_run(db, cmd.chat_id) if chat is not None else None
    if (
      run is None
      or run.id != cmd.run_token
      or run.status != "running"
      or run.provider_execution_admitted is not False
    ):
      raise _PersistFailed("AdmitProviderExecution: run is not eligible")
    _require_browser_grant(db, run.browser_grant_id)
    if (run.continuation_json or {}).get("reason") == "compaction" and (
      has_runnable_pending(chat.pending_messages) or chat.pending_question_id
    ):
      raise _PersistFailed("AdmitProviderExecution: owner input superseded compaction recovery")
    from app.chat_waits import _receivable_wait_results, wait_delivery_blocker
    if run.id.startswith("wait-resume-"):
      wait_id = run.id.removeprefix("wait-resume-").removesuffix(".retry")
      wait = db.get(models.ChatWait, wait_id)
      if (wait is None or wait.chat_id != cmd.chat_id
          or wait.goal_id != run.goal_id or wait_delivery_blocker(db, wait)):
        raise _PersistFailed("AdmitProviderExecution: Wait continuation is no longer receivable")
    eligible_waits = {row.id for row in _receivable_wait_results(db, cmd.chat_id, run.id).filter(
      models.ChatWait.id.in_(cmd.wait_results),
    ).all()} if cmd.wait_results else set()
    if eligible_waits != set(cmd.wait_results):
      raise _SelectedResultUnavailable("AdmitProviderExecution: Wait result is no longer receivable")
    from app.goal_dependencies import receivable_dependency_results, dependency_delivery_blocker
    if run.id.startswith("dependency-resume-"):
      dependency = db.get(models.GoalDependency,
        run.id.removeprefix("dependency-resume-").removesuffix(".retry"))
      if (dependency is None or dependency.waiting_chat_id != cmd.chat_id
          or dependency.waiting_goal_id != run.goal_id or dependency_delivery_blocker(db, dependency)):
        raise _PersistFailed("AdmitProviderExecution: dependency continuation is no longer receivable")
    eligible_dependencies = {row.id for row in receivable_dependency_results(db, cmd.chat_id, run.id).filter(
      models.GoalDependency.id.in_(cmd.dependency_results),
    ).all()} if cmd.dependency_results else set()
    if eligible_dependencies != set(cmd.dependency_results):
      raise _SelectedResultUnavailable("AdmitProviderExecution: dependency result is no longer receivable")
    activity_results = dict(cmd.activity_results)
    activity_ids = tuple(activity_results)
    if (
      len(activity_ids) > 100
      or len(activity_ids) != len(cmd.activity_results)
      or any(
        not isinstance(item, str) or not item
        or not isinstance(run_id, str) or not run_id
        for item, run_id in activity_results.items()
      )
    ):
      raise _PersistFailed(
        "AdmitProviderExecution: invalid activity delivery identity"
      )
    from app.delegations import (
      ACTIVITY_DELIVERY_FINALIZE_ATOMIC,
      WAKE_ELIGIBLE_RUN_STATUSES,
      activity_continuation_delivery_source_work_id,
      delegation_source_work_filter,
    )
    source_work_id = activity_continuation_delivery_source_work_id(
      db, cmd.chat_id, cmd.run_token,
    )
    if source_work_id == "":
      raise _PersistFailed(
        "AdmitProviderExecution: activity delivery scope is invalid"
      )
    if activity_ids:
      ownership_filters = [
        models.Delegation.id.in_(activity_ids),
        models.Delegation.parent_chat_id == cmd.chat_id,
        models.Delegation.notify_parent_on_complete.is_(True),
        models.Delegation.cancelled_at.is_(None),
      ]
      if source_work_id is not None:
        ownership_filters.append(
          delegation_source_work_filter(source_work_id),
        )
      # The context holds these exact results. Each must be a settled run of
      # its helper that has not already been delivered. A helper reopened
      # since the context was built is fine: this turn admits the result it
      # saw, and the newer one stays owed.
      activity_rows = db.query(models.Delegation.id).join(
        models.ChatRun, models.ChatRun.chat_id == models.Delegation.child_chat_id,
      ).filter(
        *ownership_filters,
        or_(*(
          and_(models.Delegation.id == item, models.ChatRun.id == run_id)
          for item, run_id in activity_results.items()
        )),
        models.ChatRun.status.in_(WAKE_ELIGIBLE_RUN_STATUSES),
        or_(
          models.Delegation.delivered_run_id.is_(None),
          models.Delegation.delivered_run_id != models.ChatRun.id,
        ),
      ).all()
      if {str(row[0]) for row in activity_rows} != set(activity_ids):
        raise _PersistFailed(
          "AdmitProviderExecution: activity delivery is no longer available"
        )
    run.admitted_dependency_results_json = list(cmd.dependency_results)
    run.admitted_wait_results_json = list(cmd.wait_results)
    run.provider_execution_admitted = True
    run.peer_message_delivery_pending = bool(cmd.has_peer_context_delivery)
    delivery_envelope = (
      {
        "delegation_ids": list(activity_ids),
        "result_run_ids": activity_results,
        "delivery_contract": ACTIVITY_DELIVERY_FINALIZE_ATOMIC,
      }
      if activity_ids else None
    )
    if source_work_id is not None:
      delivery_envelope = delivery_envelope or {
        "delegation_ids": [],
        "delivery_contract": ACTIVITY_DELIVERY_FINALIZE_ATOMIC,
      }
      delivery_envelope["source_work_id"] = source_work_id
    run.activity_delivery_json = delivery_envelope
    if not _commit_or_rollback(db):
      raise _PersistFailed("AdmitProviderExecution did not persist")

  def _acknowledge_provider_success(
    self, db, cmd: AcknowledgeProviderSuccess,
  ) -> None:
    """Record what the provider received; heal availability on a response."""
    from app.models import ChatRun

    delivered_at = cmd.peer_message_through_created_at
    delivered_id = cmd.peer_message_through_id
    if (
      (delivered_at is None) != (delivered_id is None)
      or (delivered_id is not None and not delivered_id)
    ):
      raise _PersistFailed(
        "AcknowledgeProviderSuccess: peer-message cursor is incomplete"
      )
    run = db.query(ChatRun).filter(
      ChatRun.id == cmd.run_token,
      ChatRun.chat_id == cmd.chat_id,
      ChatRun.provider_execution_admitted.is_(True),
    ).first()
    if run is None:
      raise _PersistFailed(
        "AcknowledgeProviderSuccess: admitted run not found"
      )
    if delivered_at is not None and delivered_id:
      current = None
      if (
        run.peer_message_through_created_at is not None
        and run.peer_message_through_id is not None
      ):
        current = (
          run.peer_message_through_created_at,
          str(run.peer_message_through_id),
        )
      candidate = (delivered_at, delivered_id)
      if current is None or candidate > current:
        run.peer_message_through_created_at = delivered_at
        run.peer_message_through_id = delivered_id
      run.peer_message_delivery_pending = False
    if cmd.provider_responded:
      from app.provider_availability import (
        clear_provider_availability_after_response,
      )
      clear_provider_availability_after_response(
        db, run.provider, run.started_at,
      )
    from app.chat_waits import stage_wait_results_delivered
    stage_wait_results_delivered(db, cmd.chat_id, cmd.wait_results, run_id=run.id)
    from app.goal_dependencies import stage_dependency_results_delivered
    # Includes settled cards returned by declare_wait(decision) during this turn,
    # not only the result ids snapshotted before provider entry.
    stage_dependency_results_delivered(db, cmd.chat_id,
      run.admitted_dependency_results_json or (), run_id=run.id)
    self._stage_context_delivered(db, cmd.chat_id, cmd.context_cids)
    if not _commit_or_rollback(db):
      raise _PersistFailed("AcknowledgeProviderSuccess did not persist")

  def _stage_context_delivered(
    self, db, chat_id: str, cids: tuple[str, ...],
  ) -> None:
    """Record, in the ack's transaction, that the agent got these added rows."""
    if not cids:
      return
    chat = _active_chat(db, chat_id)
    if chat is None:
      return
    for cid in cids:
      seq = transcript_rows.client_message_seq(db, chat, cid)
      if seq is None:
        continue
      body = transcript_rows.at(db, chat, seq)
      if (
        isinstance(body, dict)
        and body.get("kind") in ADDED_CONTEXT_KINDS
        and body.get("delivered_to_agent") is not True
      ):
        transcript_rows.update_at(
          db, chat, seq, {**body, "delivered_to_agent": True},
        )

  def _append_side_question(self, db, cmd: AppendSideQuestion) -> dict:
    """Append one kept side question; see AppendSideQuestion."""
    if not cmd.cid or not cmd.question.strip() or not cmd.answer.strip():
      raise _PersistFailed("AppendSideQuestion needs a cid, question and answer")
    chat = _active_chat(db, cmd.chat_id)
    if chat is None:
      raise _PersistFailed("AppendSideQuestion: chat not found or deleted")
    existing = transcript_rows.client_message_seq(db, chat, cmd.cid)
    if existing is not None:
      db.rollback()
      return {"status": "stored", "stored": transcript_rows.at(db, chat, existing)}
    if chat.pending_question_id is not None:
      db.rollback()
      return {"status": "conflict", "reason": "question_open"}
    from app.side_questions import side_question_row_content
    row = self._stage_context_row(
      db, chat, cid=cmd.cid, kind=SIDE_QUESTION_MESSAGE_KIND,
      content=side_question_row_content(cmd.question, cmd.answer),
      side_question={
        "question": cmd.question,
        "answer": cmd.answer,
        "provider": cmd.provider,
      },
    )
    if not _commit_or_rollback(db):
      raise _PersistFailed("AppendSideQuestion did not persist")
    return {"status": "stored", "stored": row}

  def _stage_context_row(self, db, chat, *, cid: str, kind: str, content: str, **more) -> dict:
    """Append a row the agent is told of at its next turn (ADDED_CONTEXT_KINDS)."""
    from datetime import UTC, datetime

    row = {
      "role": "user", "kind": kind, "content": content, **more,
      "delivered_to_agent": False, "cid": cid,
      "ts": _next_row_ts(db, chat, list(chat.pending_messages or [])),
    }
    transcript_rows.append(db, chat, row)
    chat.updated_at = datetime.now(UTC)
    return row

  def _append_guest_agent_message(self, db, cmd: AppendGuestAgentMessage) -> dict:
    """Append one message of a guest's own agent; see AppendGuestAgentMessage."""
    if (not cmd.cid or not cmd.content.strip() or not chat_authors.is_guest_author(cmd.author)
        or cmd.kind not in GUEST_SIDE_KINDS):
      raise _PersistFailed("AppendGuestAgentMessage needs a cid, content, its guest and its kind")
    chat = _active_chat(db, cmd.chat_id)
    if chat is None:
      raise _PersistFailed("AppendGuestAgentMessage: chat not found or deleted")
    seq = transcript_rows.client_message_seq(db, chat, cmd.cid)
    held = transcript_rows.at(db, chat, seq) if seq is not None else next(
      (row for row in chat.pending_messages or [] if cid_of(row) == cmd.cid), None,
    )
    if held is not None:
      db.rollback()
      if (held.get("kind") == cmd.kind and held.get("content") == cmd.content
          and chat_authors.retry_of(held, cmd.author)):
        return {"status": "stored", "stored": held}
      return {"status": "conflict", "reason": "cid_taken"}
    if chat.pending_question_id is not None:
      db.rollback()
      return {"status": "conflict", "reason": "question_open"}
    row = self._stage_context_row(
      db, chat, cid=cmd.cid, kind=cmd.kind, content=cmd.content,
      **{chat_authors.STAMP: dict(cmd.author)},
    )
    _announce_shared_change_on_commit(chat)
    _require_guest_access(db, chat, cmd.author)
    if not _commit_or_rollback(db):
      raise _PersistFailed("AppendGuestAgentMessage did not persist")
    return {"status": "stored", "stored": row}

  def _stage_activity_delivery_consumption(
    self, db, *, chat_id: str, run_token: str,
  ) -> None:
    """Stage eligible result incorporation for the Finalize commit.

    A stopped run may still finalize partial assistant output, but only the
    exact current running owner can consume the helper envelope. The actor's
    FIFO plus this durable/in-process ownership check closes the interval
    between provider return and terminal Finalize without adding another
    acceptance commit.
    """
    if not run_token:
      return
    from app.models import ChatRun

    run = db.query(ChatRun).filter(
      ChatRun.id == run_token,
      ChatRun.chat_id == chat_id,
      ChatRun.provider_execution_admitted.is_(True),
    ).first()
    if (
      run is None
      or run.status != "running"
      or self._run_token_owner.get(chat_id) != run_token
      or not self._run_is_latest(db, run)
    ):
      return
    envelope = run.activity_delivery_json
    if not isinstance(envelope, dict):
      return
    from app.delegations import ACTIVITY_DELIVERY_FINALIZE_ATOMIC, delegation_source_work_filter
    if (
      envelope.get("delivery_contract")
      != ACTIVITY_DELIVERY_FINALIZE_ATOMIC
    ):
      raise _PersistFailed("Finalize: unsupported activity delivery contract")
    raw_ids = envelope.get("delegation_ids")
    if not isinstance(raw_ids, list) or not raw_ids:
      return
    ids = tuple(dict.fromkeys(
      item for item in raw_ids if isinstance(item, str) and item
    ))
    if len(ids) != len(raw_ids):
      raise _PersistFailed("Finalize: malformed activity delivery envelope")
    ownership_filters = [
      models.Delegation.id.in_(ids),
      models.Delegation.parent_chat_id == chat_id,
    ]
    source_work_id = envelope.get("source_work_id")
    if source_work_id is not None:
      if not isinstance(source_work_id, str) or not source_work_id:
        raise _PersistFailed("Finalize: malformed activity delivery scope")
      ownership_filters.append(
        delegation_source_work_filter(source_work_id),
      )
    matching = db.query(models.Delegation.id).filter(
      *ownership_filters,
    ).all()
    if {str(row[0]) for row in matching} != set(ids):
      raise _PersistFailed("Finalize: activity ownership changed")
    from app.delegations import envelope_results, mark_results_delivered
    # Mark exactly the results this turn admitted. A follow-up the turn sent
    # (message_agent) runs as a newer child run, so it stays owed.
    results = envelope_results(db, envelope, run.started_at)
    # incorporated_run_id is the sole durable proof that the provider did more
    # than receive a result; delivery alone also closes inline claims and
    # owner notifications before any agent response.
    mark_results_delivered(
      db, results, incorporated=True, filters=tuple(ownership_filters),
    )

  def _session_cost_baseline_run(self, db, run, chat_id: str, start: dict):
    """The latest earlier run whose session total this call's start restored.

    A resume restores this chat's own session; a fork restores its source
    session, recorded under the chat it was branched from. Excluding this exact
    row keeps repeated metric acknowledgements idempotent, and a late result
    must never subtract a successor's spend.
    """
    from sqlalchemy import and_, or_
    from app.models import ChatRun

    same_session = ChatRun.provider_session_id == start["session_id"]
    if start["kind"] == "resumed":
      # A run that died before reporting its session id may still have spent
      # on this session, so it leaves the baseline unknown.
      same_session = and_(ChatRun.chat_id == chat_id, or_(
        same_session,
        (ChatRun.provider_session_id.is_(None)
         & ChatRun.provider_execution_admitted.is_not(False)),
      ))
    return db.query(ChatRun).filter(
      same_session,
      ChatRun.provider == run.provider,
      ChatRun.id != run.id,
      ChatRun.started_at < run.started_at,
    ).order_by(ChatRun.started_at.desc(), ChatRun.id.desc()).first()

  def _record_run_metrics(self, db, cmd: RecordRunMetrics) -> dict:
    """Attach provider usage/cost to the exact durable run row."""
    if not cmd.chat_id or not cmd.run_token:
      return {"cost_usd": None}
    from app.models import ChatRun

    run = db.query(ChatRun).filter(
      ChatRun.id == cmd.run_token,
      ChatRun.chat_id == cmd.chat_id,
    ).first()
    if run is None:
      raise _PersistFailed("RecordRunMetrics: run not found")

    if cmd.provider_session_id:
      run.provider_session_id = cmd.provider_session_id
    usage = copy.deepcopy(cmd.usage) if cmd.usage else None
    if cmd.cost_scope == "session" and cmd.cost_usd is not None:
      from app.claude_costs import (
        counters_cover_turn, session_cost_snapshot, turn_cost,
      )

      usage = usage or copy.deepcopy(run.usage_json) or {}
      start = cmd.session_start or {}
      baseline = 0.0 if start.get("kind") == "fresh" else None
      restored_baseline = baseline is not None
      if start.get("kind") in ("resumed", "forked") and start.get("session_id"):
        previous = self._session_cost_baseline_run(db, run, cmd.chat_id, start)
        if previous is not None:
          baseline = session_cost_snapshot(previous.usage_json, previous.cost_usd)
          # The CLI saves totals only on a normal exit; an older restore would
          # make total - baseline a silent under-count.
          restored_baseline = counters_cover_turn(usage, previous.usage_json)
      run.cost_usd = turn_cost(cmd.cost_usd, baseline) if restored_baseline else None
      usage["provider_cost"] = {
        "scope": "session", "total_usd": cmd.cost_usd,
        "baseline_usd": baseline,
      }
    elif cmd.cost_usd is not None:
      run.cost_usd = float(cmd.cost_usd)
    if usage is not None:
      run.usage_json = usage
      for field_name in (
        "input_tokens",
        "output_tokens",
        "cache_read_input_tokens",
        "cache_creation_input_tokens",
        "reasoning_output_tokens",
        "total_tokens",
        "model_context_window",
      ):
        if cmd.usage is None:
          continue  # A cost-only acknowledgement must not erase token metrics.
        value = usage.get(field_name)
        setattr(
          run,
          field_name,
          int(value) if value is not None else None,
        )
    if not _commit_or_rollback(db):
      raise _PersistFailed("RecordRunMetrics did not persist")
    return {"cost_usd": run.cost_usd}

  def _stash_tool_output(self, db, cmd: "StashToolOutput") -> bool:
    """Insert/upsert a large tool output's full text into `tool_outputs`.

    Keyed by the composite PK `(chat_id, tool_use_id)`, so a repeated stash for
    the same tool (e.g. a streamed intermediate then the final aggregate)
    overwrites in place — last write wins, which is correct (the final output is
    authoritative). Does not touch `Chat.messages`, so it is outside the
    lost-update guardrail. Fire-and-forget: raising on a dropped commit only
    logs via the caller's done-callback; the UI keeps the inline excerpt."""
    if not cmd.chat_id or not cmd.tool_use_id:
      return False
    from app.models import ToolOutput

    row = db.query(ToolOutput).filter(
      ToolOutput.chat_id == cmd.chat_id,
      ToolOutput.tool_use_id == cmd.tool_use_id,
    ).first()
    if row is None:
      db.add(ToolOutput(
        chat_id=cmd.chat_id,
        tool_use_id=cmd.tool_use_id,
        output=cmd.output or "",
      ))
    else:
      row.output = cmd.output or ""
    if not _commit_or_rollback(db):
      raise _PersistFailed("StashToolOutput did not persist")
    return True

  def _record_generated_file(self, db, cmd: "RecordGeneratedFile") -> str | None:
    """Persist one detected deliverable, keeping `name` unique within a chat.

    The row and its transcript link are one transaction. A crash can therefore
    leave, at worst, an unreferenced frozen byte copy for retention cleanup; it
    cannot consume the inbox source after committing only half of the visible
    download contract.
    """
    if (
      not cmd.chat_id or not cmd.name or not cmd.path
      or not cmd.placeholder or not isinstance(cmd.snapshot, dict)
    ):
      return None
    from app.generated_files import MAX_RECORDED_ROWS_PER_CHAT
    from app.models import GeneratedFile

    existing_names = {
      row[0] for row in db.query(GeneratedFile.name).filter(
      GeneratedFile.chat_id == cmd.chat_id,
      ).limit(MAX_RECORDED_ROWS_PER_CHAT).all()
    }
    if len(existing_names) >= MAX_RECORDED_ROWS_PER_CHAT:
      # Agent-driven, unlike uploads, so the row count has no natural
      # ceiling. Stop recording rather than let one long chat grow the
      # table (and this insert's own collision probing) without bound.
      log.warning(
        "generated-file cap reached for chat %s; not recording %s",
        cmd.chat_id, cmd.name,
      )
      return None

    name = _unique_generated_file_name(
      cmd.name, existing_names, max_length=GeneratedFile.name.type.length,
    )
    snapshot = copy.deepcopy(cmd.snapshot)
    replaced = False
    for block in reversed(snapshot.get("blocks") or []):
      if block.get("type") != "generated_files":
        continue
      for item in reversed(block.get("files") or []):
        if item.get("name") == cmd.placeholder:
          item["name"] = name
          replaced = True
          break
      if replaced:
        break
    if not replaced:
      raise _PersistFailed("RecordGeneratedFile placeholder missing from snapshot")

    db.add(GeneratedFile(
      chat_id=cmd.chat_id,
      name=name,
      path=cmd.path,
      size=cmd.size,
      mime_type=cmd.mime_type,
    ))
    if cmd.thinking_stashes:
      self._stage_thinking_stashes(db, cmd.thinking_stashes)
    persisted = update_live_assistant(
      db, cmd.chat_id, snapshot, require_row=True, commit=False,
    )
    if persisted is not True:
      db.rollback()
      raise _PersistFailed("RecordGeneratedFile transcript association missing")
    if not _commit_or_rollback(db):
      raise _PersistFailed("RecordGeneratedFile did not persist")
    return name

  def _stash_thinking_trace(self, db, cmd: "StashThinkingTrace") -> bool:
    """Monotonic upsert for a deferred reasoning run.

    A delayed/coalesced snapshot may submit an older revision after a newer
    one. Never regress content, revision, or completion in that case.
    """
    if not cmd.chat_id or not cmd.thinking_id:
      return False
    self._stage_thinking_stashes(db, [cmd])
    if not _commit_or_rollback(db):
      raise _PersistFailed("StashThinkingTrace did not persist")
    return True

  def _stage_thinking_stashes(self, db, stashes: list) -> None:
    """Stage monotonic sidecar upserts; the caller owns the transaction."""
    from app.models import ThinkingTrace

    for stash in stashes:
      row = db.query(ThinkingTrace).filter(
        ThinkingTrace.chat_id == stash.chat_id,
        ThinkingTrace.thinking_id == stash.thinking_id,
      ).first()
      revision = max(0, int(stash.revision or len(stash.content or "")))
      if row is None:
        db.add(ThinkingTrace(
          chat_id=stash.chat_id,
          thinking_id=stash.thinking_id,
          content=stash.content or "",
          revision=revision,
          complete=bool(stash.complete),
        ))
      elif revision >= int(row.revision or 0):
        row.content = stash.content or ""
        row.revision = revision
        row.complete = bool(row.complete or stash.complete)
      elif stash.complete and not row.complete:
        row.complete = True

  def _backfill_assistant_identity(
    self, db, cmd: "BackfillAssistantIdentity",
  ) -> int:
    """Backfill one pre-identity assistant owner through the writer actor."""
    from app.models import Chat

    chat = _active_chat(db, cmd.chat_id)
    if chat is None or chat.active_assistant_message_id is not None:
      return 0

    owner_id = None
    repaired_row = None
    question_id = chat.pending_question_id
    if isinstance(question_id, str) and 0 < len(question_id) <= 64:
      for index, message in transcript_rows.reverse_iter(db, chat):
        if not isinstance(message, dict) or message.get("hidden"):
          continue
        if message.get("role") != "assistant":
          continue
        matches_question = any(
          isinstance(block, dict)
          and block.get("type") == "question"
          and block.get("question_id") == question_id
          and not block.get("answers")
          for block in (message.get("blocks") or [])
        )
        if not matches_question:
          continue
        owner_id = _assistant_message_id(message)
        if owner_id is None:
          generated = f"assistant-question-{question_id}"
          if len(generated) <= 128:
            owner_id = generated
            repaired = dict(message)
            repaired["id"] = owner_id
            repaired_row = (index, repaired)
        break

    if owner_id is None:
      owner_id = _assistant_message_id(chat.live_assistant)
    if owner_id is None:
      return 0

    values = {"active_assistant_message_id": owner_id}
    result = db.execute(
      update(Chat)
      .where(
        Chat.id == cmd.chat_id,
        Chat.deleted_at.is_(None),
        Chat.active_assistant_message_id.is_(None),
      )
      .values(**values)
    )
    if result.rowcount != 1:
      db.rollback()
      return 0
    if repaired_row is not None:
      transcript_rows.update_at(db, chat, *repaired_row)
    if not _commit_or_rollback(db):
      raise _PersistFailed("BackfillAssistantIdentity did not persist")
    return 1

  def _reconcile_startup_chat(
    self, db, cmd: "ReconcileStartupChat",
  ) -> bool:
    """Commit one boot recovery plan without bypassing transcript ownership."""
    from app.models import Chat, ChatRun, ChatLiveAssistant

    if not cmd.chat_id or cmd.recovered_at is None:
      return False
    pending_question_id, active_assistant_message_id = (
      _tail_open_question_state(cmd.messages)
    )
    previous_question_id = db.query(Chat.pending_question_id).filter(Chat.id == cmd.chat_id).scalar()
    chat_update = db.execute(
      update(Chat)
      .where(Chat.id == cmd.chat_id, Chat.deleted_at.is_(None))
      .values(
        # Startup repair owns the durable transcript after a process loss.
        # Rebuild the protocol barrier from that repaired source instead of
        # preserving a marker that Finalize may have cleared just before the
        # process died (or that an older write may have left stale).
        pending_question_id=pending_question_id,
        active_assistant_message_id=active_assistant_message_id,
      )
    )
    if chat_update.rowcount != 1:
      db.rollback()
      return False
    if previous_question_id != pending_question_id:
      # The barring card decides `hidden` in the owner projection: a change
      # bumps its clock, as `set_pending_question_id` does.
      from app.owner_input_requests import bump_owner_requests_version
      bump_owner_requests_version(db, cmd.chat_id)
    chat = db.get(Chat, cmd.chat_id)
    transcript_rows.replace_all(db, chat, cmd.messages)
    db.query(ChatLiveAssistant).filter_by(chat_id=cmd.chat_id).delete()
    interrupted_ids = tuple(
      run_id for run_id in cmd.running_run_ids
      if run_id != cmd.restart_run_id
    )
    if interrupted_ids:
      interrupted_runs = db.query(ChatRun).filter(
          ChatRun.chat_id == cmd.chat_id,
          ChatRun.id.in_(interrupted_ids),
          ChatRun.status == "running",
      ).all()
      for run in interrupted_runs:
        # Mapper-owned assignment keeps the append-only lifecycle cursor in
        # the same transaction as startup recovery. A Core UPDATE bypassed
        # that listener and stranded the last projection at ``running``.
        run.status = "interrupted"
        run.end_reason = "server_restart"
        run.ended_at = cmd.recovered_at
        run.restart_nonce = None
      from app.chat_failure_activity import mark_failed
      mark_failed(
        db,
        chat_id=cmd.chat_id,
        run_id=interrupted_ids[-1],
        failed_at=cmd.recovered_at,
      )
    if cmd.restart_run_id:
      restart_run = db.query(ChatRun).filter(
          ChatRun.chat_id == cmd.chat_id,
          ChatRun.id == cmd.restart_run_id,
          ChatRun.status == "running",
      ).first()
      if restart_run is not None:
        restart_run.status = "parked"
        restart_run.parked_until = cmd.recovered_at
        restart_run.park_reason = "restart"
        # Preserve restart_nonce: the reset sweep authenticates it again.
    if not _commit_or_rollback(db):
      raise _PersistFailed("ReconcileStartupChat did not persist")
    return True

  def _migrate_chat(self, db, cmd: "MigrateChat") -> dict:
    """Forward-migrate one chat (card-221 B1+B2). See `MigrateChat`.

    Returns a per-chat report dict the migration script aggregates. Raises
    `_PersistFailed` only on a round-trip verification failure (a botched
    extraction) so that ONE chat fails loudly and rolls back rather than
    committing a block whose full text the side table can't reproduce — the
    actor's `except` rolls the transaction back and keeps serving other chats.
    """
    from app.models import Chat, ChatRun, ToolOutput

    cid = cmd.chat_id
    chat = db.get(Chat, cid)
    if chat is None:
      return {"chat_id": cid, "status": "missing"}
    messages = transcript_rows.read_all(db, chat)
    pending, snap_updated_at = chat.pending_messages, chat.updated_at

    # Never touch a chat with live or parked work. The ChatRun row is created
    # atomically with the turn's first transcript write.
    if db.query(ChatRun.id).filter(
      ChatRun.chat_id == cid,
      ChatRun.status.in_(models.NONTERMINAL_RUN_STATUSES),
    ).first() is not None:
      return {"chat_id": cid, "status": "skipped_active"}

    plan = plan_chat_migration(messages or [], pending or [])

    base = {
      "chat_id": cid,
      "backfilled": plan.backfilled,
      "extracted": plan.extracted,
      "thinking_extracted": plan.thinking_extracted,
      "bytes_moved": plan.bytes_moved,
      "unfixable": plan.unfixable,
    }
    if cmd.dry_run:
      return {**base, "status": "dry_run"}
    if not plan.changed:
      # Idempotent no-op: nothing to backfill or extract (already migrated, or
      # only-unfixable rows). Do NOT write, so updated_at is left untouched.
      return {**base, "status": "noop"}

    from sqlalchemy.exc import OperationalError

    # Stash the full text of every extracted block FIRST, then prove each row
    # round-trips through the side table BEFORE the block rewrite is committed.
    # The stash inserts and the blob rewrite share ONE transaction, so a
    # verification failure (or a raced CAS) rolls BOTH back — a block is never
    # left pointing at a stash that isn't there.
    #
    # The flush + CAS write can hit a transient SQLite lock (another process's
    # actor commits between our snapshot and our write). Treat that like the
    # commit-lock case below: roll back (dropping the flushed stashes too) and
    # report deferred_locked so a re-run migrates the chat, instead of letting
    # the OperationalError propagate as a hard failure (exit 1). A round-trip
    # mismatch still raises _PersistFailed — only lock contention is caught here.
    try:
      from app.models import ThinkingTrace
      for tool_use_id, full in plan.stashes:
        existing = db.query(ToolOutput).filter(
          ToolOutput.chat_id == cid,
          ToolOutput.tool_use_id == tool_use_id,
        ).first()
        if existing is None:
          db.add(ToolOutput(chat_id=cid, tool_use_id=tool_use_id, output=full))
        else:
          existing.output = full
      for thinking_id, full, revision, complete in plan.thinking_stashes:
        existing = db.query(ThinkingTrace).filter(
          ThinkingTrace.chat_id == cid,
          ThinkingTrace.thinking_id == thinking_id,
        ).first()
        if existing is None:
          db.add(ThinkingTrace(
            chat_id=cid, thinking_id=thinking_id, content=full,
            revision=revision, complete=complete,
          ))
        else:
          existing.content = full
          existing.revision = revision
          existing.complete = complete
      db.flush()
      self._verify_round_trip(db, cid, plan.stashes)
      self._verify_thinking_round_trip(db, cid, plan.thinking_stashes)

      # Optimistic CAS: commit the rewritten blobs only while the chat is still
      # idle AND unchanged since the snapshot. A concurrent live turn inserts a
      # nonterminal ChatRun and bumps updated_at, matching 0 rows here — we roll
      # back (dropping the flushed stashes too) and defer the chat.
      active_run_exists = select(ChatRun.id).where(
        ChatRun.chat_id == cid,
        ChatRun.status.in_(models.NONTERMINAL_RUN_STATUSES),
      ).exists()
      result = db.execute(
        update(Chat)
        .where(
          Chat.id == cid,
          ~active_run_exists,
          Chat.updated_at == snap_updated_at,
        )
        .values(
          pending_messages=plan.new_pending,
          pending_revision=Chat.pending_revision + 1,
        )
      )
      if result.rowcount == 1:
        transcript_rows.replace_all(db, chat, plan.new_messages)
    except OperationalError:
      db.rollback()
      return {**base, "status": "deferred_locked"}
    if result.rowcount != 1:
      db.rollback()
      return {**base, "status": "skipped_active"}
    if not _commit_or_rollback(db):
      # A transient SQLite lock dropped the commit. Report as deferred (a
      # re-run migrates it) rather than raising — nothing was corrupted.
      return {**base, "status": "deferred_locked"}
    return {**base, "status": "migrated"}

  def _verify_round_trip(self, db, chat_id: str, stashes: list) -> None:
    """Prove every stashed full text reads back byte-identically from the side
    table (length + SHA-256) BEFORE the block rewrite commits.

    Runs after the inserts are flushed but before commit, so a mismatch (a
    botched extraction) raises `_PersistFailed` and the whole per-chat
    transaction rolls back — a block is never left excerpted with a stash that
    can't reproduce its full text. A read-your-writes SELECT on the actor's own
    connection sees the flushed-but-uncommitted rows.
    """
    from app.models import ToolOutput

    for tool_use_id, full in stashes:
      got = db.execute(
        select(ToolOutput.output).where(
          ToolOutput.chat_id == chat_id,
          ToolOutput.tool_use_id == tool_use_id,
        )
      ).scalar_one_or_none()
      if (got is None or len(got) != len(full)
          or hashlib.sha256(got.encode("utf-8")).digest()
          != hashlib.sha256(full.encode("utf-8")).digest()):
        raise _PersistFailed(
          f"tool-output round-trip verify failed chat={chat_id} "
          f"tool_use_id={tool_use_id}"
        )

  def _verify_thinking_round_trip(
    self, db, chat_id: str, stashes: list,
  ) -> None:
    from app.models import ThinkingTrace

    for thinking_id, full, revision, _complete in stashes:
      got = db.execute(
        select(ThinkingTrace.content, ThinkingTrace.revision).where(
          ThinkingTrace.chat_id == chat_id,
          ThinkingTrace.thinking_id == thinking_id,
        )
      ).first()
      if (
        got is None
        or got[1] != revision
        or len(got[0]) != len(full)
        or hashlib.sha256(got[0].encode("utf-8")).digest()
        != hashlib.sha256(full.encode("utf-8")).digest()
      ):
        raise _PersistFailed(
          f"thinking-trace round-trip verify failed chat={chat_id} "
          f"thinking_id={thinking_id}"
        )

  def _start_turn(
    self, db, cmd: StartTurn,
  ) -> dict | StartTurnBlockedByPendingQuestion | StartTurnRecoveryChanged:
    """Append the initial user message, set title/provider, mark the run.

    Replicates the fresh-start branch of `send_message`: builds the agent
    history, appends `user_msg`, sets the title from `title_source` on the
    first message, sets the provider when the chat had no messages, sets
    the durable run marker, commits.  Returns history/session/provider.
    """
    from datetime import UTC, datetime

    chat = _active_chat(db, cmd.chat_id)
    if chat is None:
      raise _PersistFailed("StartTurn: chat not found or deleted")
    from app.chat_waits import wait_result_message_blocker
    from app.goal_dependencies import dependency_result_message_blocker
    if dependency_result_message_blocker(db, cmd.chat_id, cmd.user_msg):
      raise _PersistFailed("StartTurn: dependency result is no longer receivable")
    if wait_result_message_blocker(db, cmd.chat_id, cmd.user_msg):
      raise _PersistFailed("StartTurn: Wait result is no longer receivable")
    ensure_user_cid(cmd.user_msg)
    from app.continuations import continuation_reason
    resuming = continuation_reason(cmd.user_msg) == "manual"
    existing = transcript_rows.read_all(db, chat)
    pending = list(chat.pending_messages or [])
    incoming_cid = cid_of(cmd.user_msg)
    if resuming:
      existing_run = db.query(models.ChatRun).filter(
        models.ChatRun.id == cmd.run_token,
        models.ChatRun.chat_id == cmd.chat_id,
      ).first()
      if existing_run is not None:
        control = existing_run.continuation_json or {}
        from app.continuations import manual_resume_matches
        if not manual_resume_matches(
          control, control_id=incoming_cid, run_id=cmd.resume_run_id,
          goal_id=cmd.resume_goal_id, goal_revision=cmd.resume_goal_revision,
          allow_low_storage=cmd.allow_low_storage,
        ):
          db.rollback()
          return StartTurnRecoveryChanged()
        db.rollback()
        return {
          "duplicate": True,
          "duplicate_location": "control",
          "message": None,
          "session_id": chat.session_id,
          "provider": chat.provider,
        }
    if incoming_cid is not None:
      # The transition lock normally routes a retry that lands while the
      # original turn is still active through AppendPending, whose cid gate
      # already makes it idempotent. StartTurn owns the remaining race: the
      # original POST committed and completed, its response was lost, and the
      # owner retried after the chat became idle. Treat the durable cid as the
      # acknowledgement. Do not append another row, open a ChatRun, or wake the
      # provider again.
      for row in existing:
        if row.get("role") == "user" and cid_of(row) == incoming_cid:
          if not chat_authors.retry_of(row, cmd.author):
            if chat_authors.is_guest_author(cmd.author):
              db.rollback()
              raise _PersistFailed("StartTurn: that message id belongs to someone else")
            continue
          return {
            "duplicate": True,
            "duplicate_location": "transcript",
            "message": row,
            "session_id": chat.session_id,
            "provider": chat.provider,
          }
      # Resume can start while follow-ups remain pending. The symmetric CID
      # gate keeps that path from turning a queued retry into a second run.
      for row in pending:
        if cid_of(row) == incoming_cid:
          if not chat_authors.retry_of(row, cmd.author):
            if chat_authors.is_guest_author(cmd.author):
              db.rollback()
              raise _PersistFailed("StartTurn: that message id belongs to someone else")
            continue
          return {
            "duplicate": True,
            "duplicate_location": "pending",
            "message": row,
            "pending": pending,
            "pending_revision": chat.pending_revision,
            "session_id": chat.session_id,
            "provider": chat.provider,
          }
    # The actor owns the durable StartTurn transition, so every caller gets
    # the same question gate and a question cannot open in a caller's
    # check-to-commit window. Duplicate retries above remain acknowledgements.
    if chat.pending_question_id is not None:
      question_id = chat.pending_question_id
      db.rollback()  # End the actor's read transaction on this non-write path.
      return StartTurnBlockedByPendingQuestion(question_id)
    from app.platform_restart import activation_barrier_wait_id
    if resuming and activation_barrier_wait_id(db, cmd.chat_id) is not None:
      db.rollback()
      return StartTurnRecoveryChanged()
    from app.run_state import latest_run
    prior = latest_run(db, cmd.chat_id) if resuming else None
    if cmd.resume_run_id is not None and (
      not resuming or prior is None or prior.id != cmd.resume_run_id
    ):
      db.rollback()
      return StartTurnRecoveryChanged()
    if cmd.resume_goal_id is not None:
      target = db.get(models.ChatGoal, cmd.resume_goal_id)
      if (
        not resuming or target is None or target.chat_id != cmd.chat_id
        or target.status not in {"open", "stopped"}
        or target.revision != cmd.resume_goal_revision
        or chat.dismissed_goal_id == target.id
        or (prior is not None and (
          prior.status == "running"
          or (prior.goal_id != target.id
              and prior.status in models.CONTINUATION_RUN_STATUSES)
        ))
      ):
        db.rollback()
        return StartTurnRecoveryChanged()
      # A targeted Resume may replace this Goal's park, never another work's
      # pending recovery. The UI's competing-action guard is not authority.
      prior = db.query(models.ChatRun).filter(
        models.ChatRun.chat_id == cmd.chat_id, models.ChatRun.goal_id == target.id,
      ).order_by(models.ChatRun.started_at.desc(), models.ChatRun.id.desc()).first()
      if prior is None:
        db.rollback()
        return StartTurnRecoveryChanged()
    # The resume_run_id check above already pinned prior to that exact run.
    if cmd.allow_low_storage and (
      not cmd.owner_input or cmd.resume_run_id is None
      or prior.park_reason not in models.OWNER_OVERRIDABLE_RESOURCES
      or prior.status not in {"parked", "resume_pending", "interrupted"}
    ):
      db.rollback()
      return StartTurnRecoveryChanged()
    grant_id = cmd.browser_grant_id
    if resuming and prior is not None:
      if grant_id is not None and grant_id != prior.browser_grant_id:
        raise _PersistFailed("Browser grant cannot resume a foreign run")
      grant_id = prior.browser_grant_id
    elif grant_id is None:
      grant_id = _delegation_browser_lineage(db, cmd.chat_id)
    _require_browser_grant(db, grant_id)
    if not existing:
      chat.provider = cmd.default_provider or "claude"
    if cmd.initial_agent_settings is not None:
      from app.chat_visibility import coerce_agent_settings
      chat.agent_settings_json = {
        **cmd.initial_agent_settings,
        **(coerce_agent_settings(chat.agent_settings_json) or {}),
      }
    # Build the agent history as schemas.ChatMessage objects, exactly as the
    # production initial-send path in routes/chats_stream.py does — run_chat
    # consumes `messages[-1].content` (attribute access), so a raw dict would
    # break.  An initial send starts a fresh chat (no prior transcript) so a
    # malformed entry is not expected here; if one ever appeared, the
    # ValidationError surfaces (the consumer fails the ack) rather than being
    # silently consumed, matching how production validates.
    history = [
      schemas.ChatMessage(
        role=m.get("role", "user"), content=m.get("content", "") or ""
      )
      for m in existing
    ]
    provider_source = cmd.user_msg
    carried: list[dict] = []
    if resuming:
      from app.continuations import continuation_protocol_source, undelivered_input
      carried = undelivered_input(db, chat, prior)
      provider_source = continuation_protocol_source(
        reason="manual",
        control_id=incoming_cid or cmd.run_token,
        run_token=cmd.run_token,
        goal_id=prior.goal_id if prior is not None else None,
        undelivered=carried,
      )
      # Explicit null keeps an unrelated reply's recovery goal-less.
      provider_source["goal_id"] = prior.goal_id if prior is not None else None
    history.append(schemas.ChatMessage(
      role=provider_source.get("role", "user"),
      content=provider_source.get("content", "") or "",
      cid=cid_of(carried[0]) if carried else None,
    ))
    # Same monotonic-display-ts guarantee as every other append path: the
    # client's batch insert/dedup still key ORDERING on ts, so a same-ms
    # collision with the last transcript row must bump, never collide
    # (identity is the cid and is untouched by the bump).
    if not resuming:
      # Only this writer stamps provenance, never message data.
      _stamp_sender(cmd.user_msg, cmd)
      ensure_user_cid(cmd.user_msg)
      owner_typed_messages.stamp(cmd.chat_id, cmd.user_msg, cmd.owner_typed_by)
      chat_authors.stamp(cmd.user_msg, cmd.author)
      # The provider's copy names its sender (chat_authors.for_agent).
      history[-1].content = chat_authors.for_agent(cmd.user_msg) or history[-1].content
      _stamp_past_owner_requests(db, cmd.chat_id, cmd.user_msg, cmd.owner_input)
      _ensure_unique_ts(cmd.user_msg, existing)
      history[-1].cid = cid_of(cmd.user_msg)
      self._remember_reply_origin(cmd.chat_id, cmd.run_token, [cmd.user_msg])
      existing.append(cmd.user_msg)
    if not resuming:
      transcript_rows.append(db, chat, cmd.user_msg)
      claim_uploads(chat, cmd.user_msg.get("attachments"))
      # Same commit as the accepted message: see app_chat_scopes.
      admit_scoped_first_turn(db, chat, cmd.scoped_start)
    # Allocate the current assistant's stable display id while history and the
    # queue are already in memory. Streaming snapshots can then update only the
    # small live value without rereading the historical JSON blob.
    chat.live_assistant = {
      "id": cmd.run_token,
      "role": "assistant",
      "blocks": [],
      "ts": next_message_ts(existing + pending),
    }
    chat.active_assistant_message_id = cmd.run_token
    # A guest's words never name the owner's chat (as `first_user_message_title`).
    if not resuming and len(existing) == 1 and not chat_authors.is_guest(cmd.user_msg):
      _name_chat_from_first_message(chat, cmd.title_source)
    started_at = datetime.now(UTC)
    chat.updated_at = datetime.now(UTC)
    # Owner-send: advance the drawer ordering key (see models.Chat.activity_at).
    if not resuming:
      chat.activity_at = datetime.now(UTC)
    chat_archive.restore_on_accepted_input(
      chat, cmd.restore_archived and not resuming, typed=is_owner_typed(cmd.user_msg),
    )
    # The durable run row is inserted in the SAME commit as the user message.
    # Its id is the one identity the sink and FinishRun also carry.
    # A fresh start claims an idle chat (mark_starting guarantees no live run),
    # so any still-running row is a prior run whose clear was dropped — mark it
    # interrupted before opening this one (at most one run is ever live).
    from app.models import ChatRun
    from app.run_state import goal_identity_for_run_start
    goal_objective, goal_id = goal_identity_for_run_start(
      db, cmd.chat_id, provider_source,
    )
    if cmd.owner_input:
      # An unrelated owner turn cannot incorporate a Goal-owned Wait. Save
      # exact supersession evidence before closing its unentered carrier;
      # startup interruption alone must never authorize an automatic retry.
      for displaced in db.query(ChatRun).filter(
        ChatRun.chat_id == cmd.chat_id, ChatRun.status == "running",
        or_(ChatRun.id.startswith("wait-resume-"), ChatRun.id.startswith("dependency-resume-")),
        ChatRun.goal_id.is_not(None),
        ChatRun.provider_execution_admitted.is_(False),
      ).all():
        displaced.owner_superseded_by_run_id = cmd.run_token
    self._close_nonterminal_runs(
      db, cmd.chat_id, "interrupted", end_reason="superseded",
    )
    from app.continuations import continuation_control_envelope
    admit_goal(db, cmd.chat_id, goal_id, goal_objective, provider_source)
    db.add(ChatRun(
      id=cmd.run_token, chat_id=cmd.chat_id, status="running",
      root_run_id=(
        (prior.root_run_id or prior.id) if prior is not None else cmd.run_token
      ),
      provider=chat.provider, started_at=started_at,
      initiated_by_app_id=(
        prior.initiated_by_app_id if prior is not None else cmd.initiated_by_app_id
      ),
      browser_grant_id=grant_id,
      goal_objective=goal_objective,
      goal_id=goal_id,
      owner_input_at=started_at if cmd.owner_input else None,
      started_by_guests=(
        not resuming and goal_id is None and grant_id is None and cmd.initiated_by_app_id is None
        and chat_authors.started_by_guests([cmd.user_msg])
      ),
      continuation_json=(
        continuation_control_envelope(
          reason="manual",
          control_id=incoming_cid or cmd.run_token,
          goal_id=goal_id,
          supersedes_run_token=prior.id if prior is not None else None,
          goal_revision=cmd.resume_goal_revision,
          allow_low_storage=cmd.allow_low_storage,
        )
        if resuming else None
      ),
    ))
    if cmd.remember_owner_model_use:
      from app.chat_visibility import coerce_agent_settings
      self._remember_admitted_owner_model_use(
        db, (coerce_agent_settings(chat.agent_settings_json) or {}).get("model"),
      )
    _require_guest_access(db, chat, cmd.author)
    if not _commit_or_rollback(db):
      raise _PersistFailed("StartTurn did not persist")
    if goal_id is not None:
      _publish_goal_runtime_changed(db, cmd.chat_id)
    # This run_token now owns the in-process handoff fence.
    self._run_token_owner[cmd.chat_id] = cmd.run_token
    return {
      "history": history,
      "session_id": chat.session_id,
      "provider": chat.provider,
    }

  def _start_continuation(
    self, db, cmd: StartContinuation,
  ) -> dict | StartContinuationAttached | StartContinuationBlocked:
    """Append and open an idle, same-root continuation in one commit.

    A deterministic ``run_token`` makes a retry attach to an already-created
    physical run. A deterministic ``cid`` also lets this command adopt its
    exact synthetic row from ``pending_messages`` after a busy/input-blocked
    wake or a crash before promotion. Ordinary coordinator calls reject foreign
    pending work. Recovery replaces the exact parked attempt without consuming
    follow-ups: they belong to the next ordinary turn, not this continuation.
    """
    from datetime import UTC, datetime

    from app.continuations import (
      continuation_control_envelope,
      continues_logical_root,
    )
    from app.models import ChatRun

    chat = _active_chat(db, cmd.chat_id)
    if chat is None:
      raise _PersistFailed("StartContinuation: chat not found or deleted")

    from app.chat_waits import wait_result_message_blocker
    blocker = wait_result_message_blocker(db, cmd.chat_id, {
      "kind": cmd.message_kind, "cid": cmd.cid, "source_work_id": cmd.source_work_id,
    })
    if blocker:
      db.rollback()
      return StartContinuationBlocked(blocker)

    from app.goal_dependencies import dependency_result_message_blocker
    blocker = dependency_result_message_blocker(db, cmd.chat_id, {
      "kind": cmd.message_kind, "cid": cmd.cid, "source_work_id": cmd.source_work_id,
    })
    if blocker:
      db.rollback()
      return StartContinuationBlocked(blocker)

    activation_wait = None
    if cmd.activation_wait_id is not None:
      from app.platform_restart import (
        ACTIVATION_WAIT_KIND,
        activation_notice,
      )
      activation_wait = db.query(models.ChatWait).filter(
        models.ChatWait.id == cmd.activation_wait_id,
        models.ChatWait.chat_id == cmd.chat_id,
        models.ChatWait.kind == ACTIVATION_WAIT_KIND,
        models.ChatWait.status.in_(("met", "expired", "failed")),
        models.ChatWait.resume_delivered_at.is_(None),
        models.ChatWait.result_disposition.is_(None),
      ).first()
      if (
        activation_wait is None
        or activation_wait.root_run_id != cmd.root_run_id
        or activation_wait.created_by_run_id != cmd.source_work_id
        or cmd.content != activation_notice(
          activation_wait,
          "met" if activation_wait.status == "met" else "uncertain",
        )
      ):
        raise _PersistFailed("StartContinuation: invalid activation wait")
      # A stopped or dismissed Goal cannot be revived as a goal-less runner.
      # The stored source identity is authoritative, not whichever Goal is
      # currently presented in this chat.
      source = db.get(ChatRun, activation_wait.created_by_run_id)
      if source is None or source.chat_id != cmd.chat_id:
        raise _PersistFailed("StartContinuation: activation source missing")
      from app.run_state import _recoverable_result_goal
      if (
        source.goal_objective is not None
        and (
          chat.dismissed_goal_id == source.goal_id
          or _recoverable_result_goal(db, cmd.chat_id, source)[0] is None
        )
      ):
        _cancel_activation_owners(db, chat, goal_id=activation_wait.goal_id)
        if not _commit_or_rollback(db):
          raise _PersistFailed("StartContinuation cancellation did not persist")
        return StartContinuationBlocked("goal_stopped")
      # The typed bypass owns only its linked question and foreign pending B.
      # Usage-limit and arbitrary-crash recovery remain independent barriers.
      from app.chat import _parked_until_for_chat, _restart_manual_hold_for_chat
      if (
        _parked_until_for_chat(db, cmd.chat_id) is not None
        or _restart_manual_hold_for_chat(db, cmd.chat_id)
      ):
        db.rollback()
        return StartContinuationBlocked("recovery_barrier")

    def settle_activation_card() -> None:
      if activation_wait is None:
        return
      if _settle_activation_request(db, chat, activation_wait):
        return
      messages = transcript_rows.reverse_iter(db, chat)
      found = False
      for seq, original in messages:
        message = copy.deepcopy(original)
        if not isinstance(message, dict) or message.get("role") != "assistant":
          continue
        for block in message.get("blocks") or []:
          if not isinstance(block, dict):
            continue
          action = block.get("platform_action")
          if (
            block.get("type") == "question"
            and block.get("question_id") == activation_wait.linked_question_id
            and isinstance(action, dict)
            and action.get("type") == "restart"
            and action.get("wait_id") == activation_wait.id
            and action.get("requirement") == activation_wait.condition_json
          ):
            action["status"] = (
              "activated" if activation_wait.status == "met"
              else "activation_uncertain"
            )
            transcript_rows.update_at(db, chat, seq, message)
            found = True
            break
        if found:
          break
      if not found:
        raise _PersistFailed("StartContinuation: linked activation card missing")
      live = copy.deepcopy(chat.live_assistant)
      if isinstance(live, dict):
        for block in live.get("blocks") or []:
          if not isinstance(block, dict):
            continue
          action = block.get("platform_action")
          if (
            block.get("question_id") == activation_wait.linked_question_id
            and isinstance(action, dict)
            and action.get("wait_id") == activation_wait.id
          ):
            action["status"] = (
              "activated" if activation_wait.status == "met"
              else "activation_uncertain"
            )
            chat.live_assistant = live
            break
      if chat.pending_question_id == activation_wait.linked_question_id:
        set_pending_question_id(db, chat, None)

    existing_run = db.query(ChatRun).filter(
      ChatRun.id == cmd.run_token,
      ChatRun.chat_id == cmd.chat_id,
    ).first()
    if existing_run is not None:
      if (existing_run.root_run_id or existing_run.id) != cmd.root_run_id:
        raise _PersistFailed(
          "StartContinuation: run token belongs to a different logical root"
        )
      if existing_run.initiated_by_app_id != cmd.initiated_by_app_id:
        raise _PersistFailed(
          "StartContinuation: run token has different app attribution"
        )
      db.rollback()
      return StartContinuationAttached()

    root = db.query(ChatRun.id).filter(
      ChatRun.id == cmd.root_run_id,
      ChatRun.chat_id == cmd.chat_id,
    ).first()
    if root is None:
      raise _PersistFailed(
        "StartContinuation: logical root does not belong to chat"
      )
    if (
      chat.pending_question_id is not None
      and (
        activation_wait is None
        or chat.pending_question_id != activation_wait.linked_question_id
      )
    ):
      db.rollback()
      return StartContinuationBlocked("pending_question")
    other_run = db.query(ChatRun).filter(
      ChatRun.chat_id == cmd.chat_id,
      ChatRun.status.in_(models.NONTERMINAL_RUN_STATUSES),
    ).first()
    superseded = None
    if cmd.supersedes_run_token is not None:
      if (
        other_run is None
        or other_run.id != cmd.supersedes_run_token
        or other_run.status != "resume_pending"
      ):
        db.rollback()
        return StartContinuationBlocked("superseded_run_changed")
      superseded = other_run
    elif other_run is not None:
      if (
        activation_wait is not None
        and cmd.activation_attach_run_token == other_run.id
        and other_run.status == "running"
        and (other_run.root_run_id or other_run.id) == cmd.root_run_id
      ):
        # Planned restart recovery already owns the same interrupted A. Clear
        # only this activation barrier and attach the wait to that work; never
        # create a duplicate provider runner.
        settle_activation_card()
        if not _commit_or_rollback(db):
          raise _PersistFailed("StartContinuation activation attach failed")
        return StartContinuationAttached()
      db.rollback()
      return StartContinuationBlocked("active_run")

    if cmd.reason == "compaction" and (
      superseded is None or superseded.park_reason != "compaction"
      or has_runnable_pending(chat.pending_messages) or chat.pending_question_id
      or chat.session_id is not None
    ):
      db.rollback()
      return StartContinuationBlocked("compaction_recovery_changed")
    if superseded is not None and cmd.reason != "manual":
      from app.goals import goal_allows_automatic_resume
      if not goal_allows_automatic_resume(db, superseded):
        db.rollback()
        return StartContinuationBlocked("goal_held")

    existing = transcript_rows.read_all(db, chat)
    pending = list(chat.pending_messages or [])
    control_only = (
      cmd.message_kind == "continuation"
      and cmd.supersedes_run_token is not None
    )
    if not control_only:
      for row in existing:
        if row.get("role") == "user" and cid_of(row) == cmd.cid:
          raise _PersistFailed(
            "StartContinuation: continuation cid exists without its ChatRun"
          )

    carried: list[dict] = []
    if control_only:
      from app.continuations import continuation_protocol_source, undelivered_input
      carried = undelivered_input(db, chat, superseded)
      source = continuation_protocol_source(
        reason=cmd.reason,
        control_id=cmd.cid,
        run_token=cmd.run_token,
        source_work_id=cmd.source_work_id,
        goal_id=superseded.goal_id if superseded is not None else None,
        undelivered=carried,
      )
      source["goal_id"] = superseded.goal_id if superseded is not None else None
      source["ts"] = next_message_ts(existing + pending)
    else:
      source = {
        "role": "user",
        "content": cmd.content,
        "ts": next_message_ts(existing + pending),
        "cid": cmd.cid,
        "kind": cmd.message_kind,
      }
      if cmd.message_kind == "continuation":
        source["continuation_reason"] = cmd.reason
      if cmd.source_work_id is not None:
        source["source_work_id"] = cmd.source_work_id
      if cmd.hidden:
        source["hidden"] = True
      if cmd.initiated_by_app_id is not None:
        source["_initiated_by_app_id"] = cmd.initiated_by_app_id

    # Rows a Stop held wait for the owner, not for this continuation: they
    # neither block it nor are consumed by it.
    held = [row for row in pending if isinstance(row, dict) and row.get("held")]
    free = [row for row in pending if not (isinstance(row, dict) and row.get("held"))]
    remaining_pending: list[dict] = pending if activation_wait is not None else held
    if cmd.supersedes_run_token is not None:
      # A physical recovery continues the interrupted input. Later owner or
      # product rows keep their original queue boundary and attribution.
      remaining_pending = pending
    elif free and activation_wait is None:
      # Recover only the exact row the retired AppendPending -> PromotePending
      # sequence could have stranded.  Never consume a real owner queue or an
      # app-attributed row in order to make coordinator progress.
      if len(free) != 1:
        db.rollback()
        return StartContinuationBlocked("foreign_pending")
      queued = free[0]
      expected = (
        queued.get("role") == "user"
        and cid_of(queued) == cmd.cid
        and queued.get("content") == cmd.content
        and queued.get("kind") == cmd.message_kind
        and queued.get("continuation_reason") == (
          cmd.reason if cmd.message_kind == "continuation" else None
        )
        and queued.get("source_work_id") == cmd.source_work_id
        and bool(queued.get("hidden")) == cmd.hidden
        and queued.get("_initiated_by_app_id") == cmd.initiated_by_app_id
      )
      if not expected:
        db.rollback()
        return StartContinuationBlocked("foreign_pending")
      source = dict(queued)

    # Programmatic continuations have no browser request of their own. Carry
    # the latest owner viewport/timezone forward so visual testing exercises
    # the partner's real dimensions rather than provider defaults.
    for key in ("viewport", "timezone"):
      if source.get(key) is not None:
        continue
      for prior in reversed(existing):
        if prior.get("role") == "user" and prior.get(key) is not None:
          source[key] = copy.deepcopy(prior[key])
          break

    ensure_user_cid(source)
    # Recovery markers never enter the follow-up queue.
    provider_sources = [source]
    if cmd.supersedes_run_token is not None:
      # Persist the minimum causal envelope needed to reconstruct the exact
      # provider prompt after a crash between this commit and task creation.
      # The transcript rows remain the source of truth; this records only
      # which contiguous tail rows participated and which parked run the
      # continuation atomically replaced.
      source["_continuation_run_token"] = cmd.run_token
      source["_continuation_supersedes_run_token"] = (
        cmd.supersedes_run_token
      )
      source["_continuation_consumed_cids"] = []
      source["_continuation_provider_cids"] = [
        cid_of(row) for row in provider_sources if cid_of(row) is not None
      ]
    agent_message = _combine_pending_messages(provider_sources)
    stored_rows = [] if control_only else _pending_messages_for_transcript(
      [source], existing,
    )
    self._remember_reply_origin(cmd.chat_id, cmd.run_token, stored_rows)
    try:
      history = [
        schemas.ChatMessage(
          role=row.get("role", "user"),
          content=row.get("content", "") or "",
        )
        for row in existing
      ]
      history.append(schemas.ChatMessage(
        role="user", content=agent_message.get("content", "") or "",
        cid=next((cid_of(row) for row in stored_rows or carried), None),
      ))
    except Exception as exc:
      raise _PersistFailed(
        "StartContinuation: malformed controller transcript"
      ) from exc

    transcript_rows.append_many(db, chat, stored_rows)
    pending_revision = _replace_pending(chat, remaining_pending)
    chat.live_assistant = {
      "id": cmd.run_token,
      "role": "assistant",
      "blocks": [],
      "ts": next_message_ts(existing + stored_rows + remaining_pending),
    }
    chat.active_assistant_message_id = cmd.run_token
    settle_activation_card()
    started_at = datetime.now(UTC)
    chat.updated_at = started_at
    provider = chat.provider or "claude"
    from app.run_state import goal_identity_for_run_start
    goal_objective, goal_id = goal_identity_for_run_start(
      db, cmd.chat_id, agent_message,
    )
    admit_goal(db, cmd.chat_id, goal_id, goal_objective, agent_message)
    if superseded is not None:
      superseded.status = "completed"
      superseded.ended_at = started_at
      superseded.restart_nonce = None
      _require_browser_grant(db, superseded.browser_grant_id)
    continuation_grant = (
      superseded.browser_grant_id
      if superseded is not None else _root_browser_lineage(db, cmd.root_run_id)
    )
    # A readable card may be answered by a guest even when the interrupted
    # run belonged to the owner. The answerer's queued provenance wins for the
    # newly admitted physical run; never mint a clean owner bearer for it.
    if source.get("_browser_grant_id") is not None:
      continuation_grant = source["_browser_grant_id"]
      _require_browser_grant(db, continuation_grant)
    db.add(ChatRun(
      id=cmd.run_token,
      chat_id=cmd.chat_id,
      status="running",
      browser_grant_id=continuation_grant,
      root_run_id=(
        cmd.root_run_id
        if continues_logical_root(agent_message)
        else cmd.run_token
      ),
      provider=provider,
      started_at=started_at,
      initiated_by_app_id=cmd.initiated_by_app_id,
      goal_objective=goal_objective,
      goal_id=goal_id,
      owner_input_at=(
        superseded.owner_input_at if control_only and superseded is not None else None
      ),
      continuation_json=(
        continuation_control_envelope(
          reason=cmd.reason,
          control_id=cmd.cid,
          source_work_id=cmd.source_work_id,
          goal_id=goal_id,
          supersedes_run_token=cmd.supersedes_run_token,
          # A physical retry continues the same follow-up, so it keeps that
          # follow-up's progress mark; only the owner's Resume clears it.
          goal_follow_up=(
            (superseded.continuation_json or {}).get("goal_follow_up")
            if superseded is not None and cmd.reason != "manual" else None
          ),
        )
        if control_only else None
      ),
    ))
    if not _commit_or_rollback(db):
      raise _PersistFailed("StartContinuation did not persist")
    if goal_id is not None:
      _publish_goal_runtime_changed(db, cmd.chat_id)
    self._run_token_owner[cmd.chat_id] = cmd.run_token
    return {
      "history": history,
      "promoted": {
        **agent_message,
        "_messages": stored_rows,
        "_consumed_cids": [],
        "_pending_revision": pending_revision,
      },
      "session_id": chat.session_id,
      "provider": provider,
    }

  def _start_activity_continuation(
    self, db, cmd: StartActivityContinuation,
  ) -> dict | StartContinuationAttached | StartContinuationBlocked:
    """Open an explicitly awaited helper checkpoint without a transcript row."""
    from app.delegations import (
      WAKE_ELIGIBLE_STATUSES,
      _activity_continuation_run_id,
      _parent_wake_continuation_root,
      current_result_undelivered,
      derived_status,
      delegation_goal_id,
      delegation_source_work_filter,
      held_at_stop_boundary,
      not_held_at_stop_boundary,
      parent_wake_blocker,
    )
    from app.models import ChatRun

    chat = _active_chat(db, cmd.chat_id)
    if chat is None:
      raise _PersistFailed(
        "StartActivityContinuation: chat not found or deleted"
      )
    trigger = db.query(models.Delegation).filter(
      models.Delegation.id == cmd.activity_id,
      models.Delegation.parent_chat_id == cmd.chat_id,
      delegation_source_work_filter(cmd.source_work_id),
      models.Delegation.notify_parent_on_complete.is_(True),
      current_result_undelivered(),
      # A Stop may have reached this helper after the caller planned the wake.
      not_held_at_stop_boundary(),
      models.Delegation.cancelled_at.is_(None),
    ).first()
    if (
      trigger is None
      or derived_status(db, trigger, load_result=False)[0]
        not in WAKE_ELIGIBLE_STATUSES
      # The recorded run may have been continued by a recovery under a new id.
      or held_at_stop_boundary(db, trigger)
    ):
      db.rollback()
      return StartContinuationBlocked("activity_unavailable")
    existing_run = db.query(ChatRun).filter(
      ChatRun.id == cmd.run_token,
      ChatRun.chat_id == cmd.chat_id,
    ).first()
    # A new run must carry this result's identity. An existing run (a retry
    # or a restart orphan, possibly from an earlier id basis) is recognized by
    # the helper it recorded when it started.
    if existing_run is None and (
      cmd.run_token != _activity_continuation_run_id(db, trigger)
    ):
      raise _PersistFailed(
        "StartActivityContinuation: run identity does not match activity"
      )
    expected_root_run_id = _parent_wake_continuation_root(
      db, cmd.chat_id, cmd.source_work_id,
    )
    if expected_root_run_id != cmd.root_run_id:
      raise _PersistFailed(
        "StartActivityContinuation: source work belongs to another root"
      )

    # Caller-side admission may race card settlement. The actor owns the
    # final A-before-activity boundary, including duplicate attach attempts.
    from app.platform_restart import activation_barrier_wait_id
    if activation_barrier_wait_id(db, cmd.chat_id) is not None:
      db.rollback()
      return StartContinuationBlocked("activation_pending")

    if existing_run is not None:
      existing_envelope = existing_run.activity_delivery_json
      existing_source_work_id = (
        existing_envelope.get("source_work_id")
        if isinstance(existing_envelope, dict) else None
      )
      existing_ids = (
        existing_envelope.get("delegation_ids")
        if isinstance(existing_envelope, dict) else None
      )
      if (
        (existing_run.root_run_id or existing_run.id) != cmd.root_run_id
        or existing_run.initiated_by_app_id is not None
        or existing_source_work_id not in (None, cmd.source_work_id)
        or (
          cmd.run_token != _activity_continuation_run_id(db, trigger)
          and existing_ids != [trigger.id]
        )
      ):
        raise _PersistFailed(
          "StartActivityContinuation: run identity belongs to other work"
        )
      db.rollback()
      return StartContinuationAttached()

    if chat.pending_question_id is not None:
      db.rollback()
      return StartContinuationBlocked("pending_question")
    if has_runnable_pending(chat.pending_messages):
      db.rollback()
      return StartContinuationBlocked("pending_input")
    if db.query(ChatRun.id).filter(
      ChatRun.chat_id == cmd.chat_id,
      ChatRun.status.in_(models.NONTERMINAL_RUN_STATUSES),
    ).first() is not None:
      db.rollback()
      return StartContinuationBlocked("active_run")

    blocker, source = parent_wake_blocker(
      db, cmd.chat_id, cmd.source_work_id, cmd.root_run_id,
    )
    if blocker is not None:
      db.rollback()
      return StartContinuationBlocked(blocker)
    goal_id = delegation_goal_id(db, trigger)
    # A nested helper works in its coordinator's Goal, but this physical run
    # belongs to the helper chat: bind only an open Goal this chat owns. The
    # shared Goal stays in the activity source and the assignment chain.
    from app.run_state import open_goal_identity_for_chat
    goal_objective, goal_id = open_goal_identity_for_chat(db, cmd.chat_id, goal_id)

    existing = transcript_rows.read_all(db, chat)
    try:
      history = [
        schemas.ChatMessage(
          role=row.get("role", "user"),
          content=row.get("content", "") or "",
        )
        for row in existing
      ]
    except Exception as exc:
      raise _PersistFailed(
        "StartActivityContinuation: malformed controller transcript"
      ) from exc

    started_at = datetime.now(UTC)
    chat.live_assistant = {
      "id": cmd.run_token,
      "role": "assistant",
      "blocks": [],
      "ts": next_message_ts(existing),
    }
    chat.active_assistant_message_id = cmd.run_token
    chat.updated_at = started_at
    provider = chat.provider or "claude"
    admit_goal(db, cmd.chat_id, goal_id, goal_objective)
    activity_grant = _root_browser_lineage(db, cmd.root_run_id)
    db.add(ChatRun(
      id=cmd.run_token,
      chat_id=cmd.chat_id,
      status="running",
      root_run_id=cmd.root_run_id,
      browser_grant_id=activity_grant,
      provider=provider,
      started_at=started_at,
      initiated_by_app_id=None,
      goal_objective=goal_objective,
      goal_id=goal_id,
      activity_delivery_json={
        "delegation_ids": [trigger.id],
        "source_work_id": cmd.source_work_id,
      },
    ))
    if not _commit_or_rollback(db):
      raise _PersistFailed("StartActivityContinuation did not persist")
    self._run_token_owner[cmd.chat_id] = cmd.run_token
    return {
      "history": history,
      "session_id": chat.session_id,
      "provider": provider,
    }

  def _promote_run_to_goal(
    self, db, cmd: PromoteRunToGoal,
  ) -> dict | GoalPromotionRejected:
    """Atomically bind one exact live attempt to durable intent."""
    # Promotion adopts exact acquisitions, changing subscriber graph edges.
    # Serialize the identity read as well as adoption with follows/refreshes.
    from app.decision_cards import fence_owner
    fence_owner(db)
    run = db.query(models.ChatRun).filter(
      models.ChatRun.id == cmd.run_token,
      models.ChatRun.chat_id == cmd.chat_id,
    ).first()
    if run is None or run.status != "running":
      db.rollback()
      return GoalPromotionRejected("run_not_active")

    latest = (
      db.query(models.ChatRun.id)
      .filter(models.ChatRun.chat_id == cmd.chat_id)
      .order_by(models.ChatRun.started_at.desc(), models.ChatRun.id.desc())
      .first()
    )
    if latest is None or latest[0] != run.id:
      db.rollback()
      return GoalPromotionRejected("run_not_current")
    current_goal = db.get(models.ChatGoal, run.goal_id) if run.goal_id else None
    terminal = {"completed", "cannot_complete", "cancelled"}
    if run.goal_id and (current_goal is None or current_goal.chat_id != cmd.chat_id):
      db.rollback()
      return GoalPromotionRejected("goal_not_open")
    replacing = current_goal is not None and current_goal.status in terminal
    if current_goal is not None and not replacing and (
      current_goal.objective != cmd.objective
      or cmd.resume_goal_id not in (None, current_goal.id)
    ):
      db.rollback()
      return GoalPromotionRejected("different_goal_active")
    if current_goal is not None and current_goal.status not in terminal | {"open"}:
      db.rollback()
      return GoalPromotionRejected("attempt_was_stopped")

    if cmd.resume_goal_id is not None:
      target = db.get(models.ChatGoal, cmd.resume_goal_id)
      if (target is None or target.chat_id != cmd.chat_id
          or target.status not in {"open", "stopped"}
          or target.objective != cmd.objective):
        db.rollback()
        return GoalPromotionRejected("goal_not_open")
      from app.goals import goal_hold
      hold = goal_hold(target)
      if target.status == "stopped" and (
        run.goal_id == target.id or (hold and hold.get("run_id") == run.id)
      ):
        db.rollback()
        return GoalPromotionRejected("attempt_was_stopped")
      from app.goals import has_owner_input_after_hold
      if target.status == "stopped" and not has_owner_input_after_hold(run, target):
        db.rollback()
        return GoalPromotionRejected("owner_continuation_required")

    root_id = run.root_run_id or run.id
    root = db.query(models.ChatRun).filter(
      models.ChatRun.id == root_id,
      models.ChatRun.chat_id == cmd.chat_id,
    ).first()
    if root is None:
      db.rollback()
      return GoalPromotionRejected("logical_root_missing")
    # Promotion cannot hide a previous unfinished obligation. Resume the
    # original work rather than minting a narrower replacement after a crash.
    outstanding = db.query(models.ChatGoal).filter(
      models.ChatGoal.chat_id == cmd.chat_id,
      models.ChatGoal.status == "open",
    ).order_by(models.ChatGoal.created_at.desc(), models.ChatGoal.id.desc()).first()
    if (cmd.resume_goal_id is None and outstanding is not None
        and outstanding.id != run.goal_id):
      db.rollback()
      return GoalPromotionRejected("unfinished_goal_exists")
    goal_id = cmd.resume_goal_id or (
      current_goal.id if current_goal is not None and not replacing else uuid.uuid4().hex
    )
    if replacing and db.query(models.ChatGoal.id).filter(
      models.ChatGoal.chat_id == cmd.chat_id,
      models.ChatGoal.status == "open", models.ChatGoal.id != goal_id,
    ).first() is not None:
      db.rollback()
      return GoalPromotionRejected("unfinished_goal_exists")
    goal_was_missing = db.get(models.ChatGoal, goal_id) is None
    goal = db.get(models.ChatGoal, goal_id)
    reopening = goal is not None and goal.status == "stopped"
    admit_goal(db, cmd.chat_id, goal_id, cmd.objective, (
      {"kind": "continuation", "continuation_reason": "manual"}
      if cmd.resume_goal_id is not None else None
    ))
    identity_changed = (
      run.goal_objective != cmd.objective
      or run.goal_id != goal_id
    )
    was_goal_less = run.goal_id is None
    run.goal_objective = cmd.objective
    run.goal_id = goal_id
    if was_goal_less:
      try:
        _stage_attempt_claims_and_waits(db, run, root_id)
      except ValueError:
        db.rollback()
        return GoalPromotionRejected("claim_adoption_conflict")
    if cmd.tasks is not None:
      # The same plan contract as update_goal, in the promotion's transaction.
      from app.goal_plans import staged_task_edits, GoalPlanError
      from app.delegations import adopt_goal_helpers, without_helper_adoptions
      from app.owner_input_requests import RequestError, require_tasks_not_waiting_on_owner
      try:
        db.flush()
        goal = db.get(models.ChatGoal, goal_id)
        require_tasks_not_waiting_on_owner(db, goal, cmd.tasks, completing=False)
        document = staged_task_edits(goal, without_helper_adoptions(cmd.tasks))
        adopt_goal_helpers(db, cmd.chat_id, goal_id, cmd.tasks)
      except (GoalPlanError, RequestError) as exc:
        db.rollback()
        return GoalPromotionRejected("plan_invalid", str(exc))
      goal.plan_json = document
      goal.revision += 1
    if was_goal_less:
      _stage_attempt_helpers(db, run, root_id)
    if (identity_changed or goal_was_missing or reopening or cmd.tasks is not None) and not _commit_or_rollback(db):
      raise _PersistFailed("PromoteRunToGoal did not persist")
    if not identity_changed and not goal_was_missing and not reopening and cmd.tasks is None:
      db.rollback()
    else:
      _publish_goal_runtime_changed(db, cmd.chat_id)
    from app.delegations import uncounted_goal_helper_notice
    return {
      "objective": cmd.objective,
      "goal_id": goal_id,
      "root_run_id": root_id,
      "run_id": run.id,
      "state": "promoted" if identity_changed else "active",
      **uncounted_goal_helper_notice(db, cmd.chat_id),
    }

  def _clear_presented_goal(
    self, db, cmd: ClearPresentedGoal,
  ) -> dict:
    """Record an exact Goal dismissal while preserving its run history."""
    from datetime import UTC, datetime

    chat = _active_chat(db, cmd.chat_id)
    if chat is None:
      raise _PersistFailed("ClearPresentedGoal: chat not found or deleted")
    physical = (
      db.query(models.ChatRun)
      .filter(
        models.ChatRun.chat_id == cmd.chat_id,
        models.ChatRun.goal_objective.isnot(None),
      )
      .order_by(
        models.ChatRun.started_at.desc(), models.ChatRun.id.desc(),
      )
      .first()
    )
    if physical is None:
      db.rollback()
      return {"status": "missing", "goal_id": None}
    goal_id = physical.goal_id or physical.root_run_id or physical.id
    if goal_id != cmd.expected_goal_id:
      db.rollback()
      return {"status": "conflict", "goal_id": goal_id}
    if chat.dismissed_goal_id == goal_id:
      db.rollback()
      return {"status": "cleared", "goal_id": goal_id}
    chat.dismissed_goal_id = goal_id
    goal = db.get(models.ChatGoal, goal_id)
    if goal is not None and goal.status not in {"completed", "cannot_complete", "cancelled"}:
      goal.status = "dismissed"
      goal.revision += 1
      _settle_ended_goal_claims(db, goal)
    # Exact Goal dismissal does not cancel another Goal or generic wait.
    _cancel_activation_owners(db, chat, goal_id=goal_id)
    if not cmd.preserve_execution:
      cleared_at = datetime.now(UTC)
      for run in db.query(models.ChatRun).filter(
        models.ChatRun.chat_id == cmd.chat_id,
        models.ChatRun.goal_id == goal_id,
        models.ChatRun.status.in_(models.NONTERMINAL_RUN_STATUSES),
      ).all():
        run.status = "stopped"
        run.ended_at = run.ended_at or cleared_at
        run.restart_nonce = None
    if not _commit_or_rollback(db):
      raise _PersistFailed("ClearPresentedGoal did not persist")
    _publish_goal_runtime_changed(db, cmd.chat_id)
    return {"status": "cleared", "goal_id": goal_id}

  def _settle_secure_input(self, db, cmd: SettleSecureInput) -> dict:
    from app.saved_secure_inputs import SAFE_OUTCOMES

    if cmd.status not in {"completed", "failed", "interrupted", "cancelled"}:
      raise _PersistFailed("Invalid secure input terminal status")
    if cmd.outcome not in SAFE_OUTCOMES:
      raise _PersistFailed("Invalid secure input outcome")
    row = db.get(models.SavedSecureInput, cmd.request_id)
    chat = _active_chat(db, cmd.chat_id)
    if row is None or row.chat_id != cmd.chat_id:
      return {"status": "closed"}
    request = db.get(models.OwnerInputRequest, cmd.request_id)
    if request is not None:
      return self._settle_sealed_request(db, cmd, chat, row, request)
    if row.status not in {"pending", "consuming"}:
      return {"status": row.status}
    if cmd.status == "cancelled" and row.status != "pending":
      # Card Cancel cannot pretend an already-admitted side effect never ran.
      # Stop owns process interruption and suppresses continuation separately.
      return {"status": row.status}
    if cmd.status != "cancelled" and row.status != "consuming":
      return {"status": "pending"}
    if chat is None or chat.pending_question_id != cmd.request_id:
      row.status = "cancelled"
      row.outcome = SAFE_OUTCOMES["cancelled"]
      if not _commit_or_rollback(db):
        raise _PersistFailed("Secure input cancellation did not persist")
      return {"status": "cancelled"}
    row.status = cmd.status
    row.outcome = SAFE_OUTCOMES[cmd.outcome]
    answers = {"Secure input": row.outcome, "Status": cmd.status}
    queued = self._append_pending(db, AppendPending(
      chat_id=cmd.chat_id, question_id=cmd.request_id, answers=answers,
      require_answer_match=True, front=True,
      user_msg={"role": "user", "hidden": True,
                "kind": "continuation", "continuation_reason": "question_answer",
                "cid": f"secure-input:{cmd.request_id}",
                "content": f"Secure input: {row.outcome}"},
    ))
    return {"status": cmd.status, "queued": True, "answers": answers,
            "message": queued["stored"]}

  def _show_owner_requests(self, db, cmd: ShowOwnerRequests) -> list[dict] | None:
    """See `ShowOwnerRequests`: what the owner had not yet seen, or None."""
    from app.chat import current_run_generation
    from app.owner_input_requests import stage_turn_end_show

    chat = _active_chat(db, cmd.chat_id)
    if chat is None or chat.pending_question_id is not None:
      db.rollback()
      return None
    run = db.get(models.ChatRun, cmd.run_token) if cmd.run_token else None
    stopped = (cmd.run_generation is not None
               and current_run_generation(cmd.chat_id) != cmd.run_generation)
    shown = stage_turn_end_show(db, chat, run=run, stopped=stopped,
                                restart_requirement=cmd.restart_requirement)
    if not _commit_or_rollback(db):
      raise _PersistFailed("ShowOwnerRequests did not persist")
    return shown

  def _mute_owner_requests(self, db, cmd: MuteOwnerRequests) -> bool:
    """See `MuteOwnerRequests`: whether the projection changed."""
    from app.owner_input_requests import bump_owner_requests_version, set_muted

    chat = _active_chat(db, cmd.chat_id)
    if chat is None or not set_muted(db, chat.id, list(cmd.requests), cmd.muted):
      db.rollback()
      return False
    bump_owner_requests_version(db, chat.id)
    if not _commit_or_rollback(db):
      raise _PersistFailed("MuteOwnerRequests did not persist")
    return True

  def _press_restart_request(self, db, cmd: PressRestartRequest) -> dict:
    """Restart now, at most once (see `PressRestartRequest`).

    The approved wait is the fence: a duplicate click or a retry after a lost
    response finds the request answered by this press and returns it without
    a second dispatch.
    """
    from app import owner_input_requests as requests
    from app.timeutil import now_naive_utc

    chat = _active_chat(db, cmd.chat_id)
    row = db.get(models.OwnerInputRequest, cmd.request_id)
    if (chat is None or row is None or row.chat_id != chat.id
        or requests.request_kind(row) != requests.RESTART):
      raise RestartCardStateChanged("Restart request: not in this chat")
    wait = db.get(models.ChatWait, requests.restart_wait_id(row.id))
    answer = row.answer_json if isinstance(row.answer_json, dict) else {}
    if (row.status == "answered" and row.answered_revision == cmd.revision
        and (answer.get("status") == requests.RESTART_PRESSED
             or (answer.get("status") in requests.RESTART_OUTCOMES and answer.get("pressed")))):
      # This press, repeated (a lost response, a second tab): never a second
      # restart, before or after the one it asked for.
      db.rollback()
      return {"status": answer["status"], "dispatch": False}
    if not requests.offered(row, chat, cmd.revision):
      raise RestartCardStateChanged("Restart request: no longer offered at this revision")
    if (wait is None or wait.chat_id != chat.id or wait.kind != requests.RESTART_WAIT_KIND
        or wait.linked_question_id != row.id or wait.action_approved_at is not None
        or wait.resume_delivered_at is not None
        or wait.result_disposition == "retired_by_goal_outcome"
        or wait.status not in ("armed", "met", "expired", "failed", "cancelled")):
      raise RestartCardActionConflict(
        "This restart is no longer active. Tell the agent to check it again."
      )
    from app.restart_util import RestartSourceInvalid, validate_restart_source
    try:
      validate_restart_source()
    except RestartSourceInvalid as exc:
      raise RestartCardActionConflict(str(exc)) from exc
    now = now_naive_utc()
    wait.action_approved_at = now
    site = requests.validated_answer_site(db, chat, cmd.answer_site_run_id)
    recorded_in = (requests.press_record_cid(db, chat, row.id)
                   or requests.stage_press_record(db, chat, row, wait, site))
    if not requests.stage_answered(
      db, row, requests.press_answer(recorded_in, block_run_id=site), revision=cmd.revision,
    ):
      # Reworded or withdrawn after the read above: the writer rolls back.
      raise RestartCardStateChanged("Restart request: changed while it was pressed")
    chat.activity_at = now
    chat_archive.restore_on_accepted_input(chat, cmd.restore_archived)
    if not _commit_or_rollback(db):
      raise _PersistFailed("Restart press did not persist")
    return {"status": "restart_requested", "dispatch": True}

  def _claim_sealed_request(self, db, cmd: ClaimSecureInput, chat, row, request) -> dict:
    """Claim a secret request's one-use consumer, once, before it runs.

    Claimable only while the owner is offered exactly the revision they
    filled in, asserted in the claiming commit: an agent's reword or
    withdrawal landing after the read refuses the claim, and one that read
    the request before fails its own condition. The pending -> consuming
    transition on the request's single receipt is the at-most-once fence: a
    duplicate submission or a retry finds it consuming.
    """
    from app.owner_input_requests import offered, stage_fenced, secure_settlement_snapshot

    if row is None or row.chat_id != cmd.chat_id:
      return {"status": "closed"}
    if row.status != "pending":
      return {"status": row.status}
    if not offered(request, chat, cmd.revision) or not stage_fenced(db, request, cmd.revision):
      db.rollback()
      return {"status": "closed"}
    row.status = "consuming"
    row.settlement_json = secure_settlement_snapshot(db, chat, owner_input=cmd.owner_input)
    from app.owner_input_requests import bump_owner_requests_version
    bump_owner_requests_version(db, chat.id)
    if not _commit_or_rollback(db):
      raise _PersistFailed("ClaimSecureInput did not persist")
    return {"status": "claimed", "command": list(row.command_json),
            "cwd": row.cwd, "action": row.action}

  def _settle_sealed_request(self, db, cmd: SettleSecureInput, chat, row, request) -> dict:
    """Commit a secret request's fixed safe outcome and its continuation.

    A consumer's outcome answers the request whatever it shows now, because
    its values already reached the immutable consumer: it must never be
    offered again. The owner's Cancel applies only to the revision shown,
    asserted by its settling write; refused, it writes nothing.
    """
    from app.owner_input_requests import offered, stage_answered, secure_settlement_snapshot, secure_settlement_record
    from app.saved_secure_inputs import SAFE_OUTCOMES

    if request.chat_id != cmd.chat_id:
      return {"status": "closed"}
    if row.status not in {"pending", "consuming"}:
      return {"status": row.status}
    if cmd.status == "cancelled" and row.status != "pending":
      return {"status": row.status}
    if cmd.status != "cancelled" and row.status != "consuming":
      return {"status": "pending"}
    outcome = SAFE_OUTCOMES[cmd.outcome]
    if cmd.status == "cancelled" and chat is not None:
      row.settlement_json = secure_settlement_snapshot(db, chat, owner_input=cmd.owner_input)
    if cmd.status == "cancelled" and not (
      offered(request, chat, cmd.revision)
      and stage_answered(db, request, {"text": outcome, "status": cmd.status},
                         revision=cmd.revision)
    ):
      # A stale tab, or a reword or withdrawal since the read, cancels nothing.
      db.rollback()
      return {"status": "closed"}
    if cmd.status != "cancelled" and request.status == "open":
      stage_answered(db, request, {"text": outcome, "status": cmd.status})
    row.status = cmd.status
    row.outcome = outcome
    if chat is None:
      if not _commit_or_rollback(db):
        raise _PersistFailed("Secure input outcome did not persist")
      return {"status": cmd.status}
    queued = self._append_pending(db, AppendPending(
      chat_id=cmd.chat_id, front=True,
      user_msg=secure_settlement_record(request, row, outcome),
    ))
    return {"status": cmd.status, "queued": True, "request": True,
            "message": queued["stored"]}

  def _append_pending(self, db, cmd: AppendPending) -> dict:
    """Queue `user_msg` behind the active turn; optionally apply answers.

    Replicates `_append_to_pending`: applies `answers` to the last question
    block (when present), bumps the message `ts` so it is unique within the
    queue + transcript, appends or prepends to `pending_messages`, commits.
    Returns the stored message (with its final ts) and the resulting queue.
    """
    from datetime import UTC, datetime

    chat = _active_chat(db, cmd.chat_id)
    if chat is None:
      raise _PersistFailed("AppendPending: chat not found or deleted")
    pending = list(chat.pending_messages or [])
    from app.goal_dependencies import dependency_result_message_blocker
    if dependency_result_message_blocker(db, cmd.chat_id, cmd.user_msg) in {
      "disposed", "dependency_missing", "goal_closed", "chat_deleted",
    }:
      raise _PersistFailed("AppendPending: dependency result is no longer receivable")
    new_msg = dict(cmd.user_msg)
    _require_browser_grant(db, cmd.browser_grant_id)
    _stamp_sender(new_msg, cmd)
    new_msg.pop("_owner_input_at", None)
    _stamp_past_owner_requests(db, cmd.chat_id, new_msg, cmd.owner_input)
    if cmd.owner_input:
      new_msg["_owner_input_at"] = datetime.now(UTC).isoformat()
    ensure_user_cid(new_msg)
    # Only this writer stamps owner-typed provenance, never message data; an
    # agent-queued row (`_agent_input`) is never stamped.
    owner_typed_messages.stamp(cmd.chat_id, new_msg, cmd.owner_typed_by)
    chat_authors.stamp(new_msg, cmd.author)
    incoming_cid = new_msg.get("cid")
    existing_message = None
    if incoming_cid is not None:
      for existing in pending:
        if cid_of(existing) == incoming_cid:
          existing_message = existing
          break
      if existing_message is None:
        seq = transcript_rows.client_message_seq(db, chat, incoming_cid)
        if seq is not None:
          existing_message = transcript_rows.at(db, chat, seq)
      # A cid repeat is a retry only from the same sender (`retry_of`). A
      # guest whose id names someone else's row is refused; anyone else's row
      # is never dropped because a guest's row holds its id.
      if existing_message is not None and not chat_authors.retry_of(existing_message, cmd.author):
        if chat_authors.is_guest_author(cmd.author):
          db.rollback()
          raise _PersistFailed("AppendPending: that message id belongs to someone else")
        existing_message = None

    edit_mode_turned_on = False
    if cmd.owner_answers is not None:
      applied = False
      if existing_message is None:
        edit_mode_turned_on = _stage_owner_answers(db, chat, cmd, new_msg)
        # The words typed on the cards, now that the row carries them.
        owner_typed_messages.stamp(cmd.chat_id, new_msg, cmd.owner_typed_by)
    else:
      metadata = {}
      if cmd.selected_options is not None:
        metadata["selected_options"] = cmd.selected_options
      if cmd.answers and new_msg.get("attachments"):
        metadata["attachments"] = new_msg["attachments"]
      applied = apply_answers_to_last_question(
        chat, cmd.answers, cmd.question_id, metadata=metadata,
      )
    if cmd.require_answer_match and not applied:
      raise _PersistFailed("AppendPending: no matching question block")
    if applied:
      owner_run = _question_owner_run(db, chat, cmd.question_id)
      # The saved card, not the queue tail or newest Goal, owns its answer.
      new_msg["goal_id"] = owner_run.goal_id if owner_run is not None else None
      new_msg["source_work_id"] = owner_run.id if owner_run is not None else None
    if cmd.initiated_by_app_id is not None:
      new_msg["_initiated_by_app_id"] = cmd.initiated_by_app_id
    # Idempotent append: `cid` is untrusted client input, and a retried POST
    # (flaky network, double-tap) carries the SAME cid. If that cid already
    # names a durable row — queued OR already promoted into the transcript —
    # treat this as a duplicate POST retry and return the existing row without
    # appending a twin. The answer merge above still ran (harmless if already
    # applied). cid is never an auth boundary — this only de-dups retries.
    #
    # Every accepted user row has a cid here: client-minted when supplied,
    # otherwise server-minted above. A caller that retries without supplying
    # a cid receives a fresh identity (there is no cross-request key to match),
    # while retries carrying the returned cid remain idempotent.
    if existing_message is not None:
      # This branch is a read-only idempotent acknowledgement. End the actor's
      # transaction explicitly instead of leaving a read transaction open for
      # the shared session lifecycle to clean up.
      db.rollback()
      return {"stored": existing_message, "pending": pending, "duplicate": True}
    _ensure_unique_row_ts(db, chat, new_msg, pending)
    if cmd.front:
      # Ahead of everything but the answers given before it.
      from app.continuations import is_owner_answer
      ahead = next((i for i, row in enumerate(pending) if not is_owner_answer(row)), len(pending))
      pending.insert(ahead, new_msg)
    else:
      pending.append(new_msg)
    _replace_pending(chat, pending)
    claim_uploads(chat, new_msg.get("attachments"))
    # Same commit as the accepted message: see app_chat_scopes.
    admit_scoped_first_turn(db, chat, cmd.scoped_start)
    if applied:
      # Both a recovered answer and an early continuation-card answer use the
      # queue. Retire the question, but leave a still-running turn's browser
      # identity intact until its terminal transition owns the handoff.
      set_pending_question_id(db, chat, None)
      if db.query(models.ChatRun.id).filter_by(
        chat_id=cmd.chat_id, status="running",
      ).first() is None:
        chat.active_assistant_message_id = None
    chat.updated_at = datetime.now(UTC)
    chat.activity_at = datetime.now(UTC)
    chat_archive.restore_on_accepted_input(
      chat, cmd.restore_archived, typed=not applied and is_owner_typed(new_msg),
    )
    _require_guest_access(db, chat, cmd.author)
    if not _commit_or_rollback(db):
      raise _PersistFailed("AppendPending did not persist")
    if edit_mode_turned_on:
      from app import platform_edit_mode
      platform_edit_mode.turn_on_by_owner_answer()
    return {"stored": new_msg, "pending": pending, "duplicate": False}

  def _append_steered_user_message(
    self, db, cmd: AppendSteeredUserMessage
  ) -> dict:
    """Append the steered user message at the END of the transcript; commit.

    The message lands LAST so a reload renders Q1, A1, Q2, A2. The split
    path seals the streamed-so-far assistant text as its own message before
    submitting this, so the trailing message is that sealed assistant and
    appending the user row after it leaves the transcript tail a user
    message — which makes the runner's next snapshot APPEND the post-steer
    continuation as a fresh assistant rather than merging it into the
    pre-steer text. The `ts` is bumped past every message in the transcript
    and the pending queue so it can't collide with a sibling's React key.
    """
    from datetime import UTC, datetime

    chat = _active_chat(db, cmd.chat_id)
    if chat is None:
      raise _PersistFailed(
        "AppendSteeredUserMessage: chat not found or deleted"
      )
    raw_user_msgs = list(cmd.user_msgs or [])
    if not raw_user_msgs:
      raise _PersistFailed("AppendSteeredUserMessage had no user messages")

    pending = list(chat.pending_messages or [])
    if cmd.consume_pending_cids:
      pending_cids = {cid_of(m) for m in pending}
      missing_cids = [
        cid for cid in cmd.consume_pending_cids if cid not in pending_cids
      ]
      if missing_cids:
        # A row named for consumption is no longer in pending — a concurrent
        # Stop cleared the queue between the fast-forward's acceptance and this
        # (now runner-deferred) write. Do NOT raise: the steered rows were
        # already validated against the queue at the route and must land in the
        # transcript, or the fast-forwarded message silently vanishes. Append
        # them anyway and consume whatever is still present. (Double-consume of
        # the SAME row is prevented upstream: the frontend guards against two
        # fast-forwards of one cid, and the route validates against live
        # pending.)
        log.warning(
          "AppendSteeredUserMessage pending rows already gone chat_id=%s "
          "cid=%s; appending steered rows anyway",
          cmd.chat_id, ",".join(str(c) for c in missing_cids),
        )
    used_messages = [{"ts": transcript_rows.max_timestamp(db, chat)}] + pending

    # Authoritative idempotency (defense-in-depth behind the runner-side dedup).
    # A queued row must never become two durable transcript entries. A repeated
    # force-steer of the same still-live pending row can deliver the same message
    # more than once in a single drain; key on the stable `cid` so only a true
    # re-delivery of one queued row is dropped. Genuinely distinct sends always
    # carry a distinct cid — even two sends with identical text — so this can't
    # drop a real message. Keying on cid rather than (ts, content) is what makes
    # that hold: a (ts, content) key leans on the +1ms ts bump to tell two
    # identical-text sends apart, which can disguise a real duplicate as
    # distinct. Runs on the single-writer thread — no lost-update.
    seen_cids: set[str] = set()
    stored_messages: list[dict] = []
    for raw_msg in raw_user_msgs:
      new_msg = dict(raw_msg)
      new_msg.pop("_owner_authored", None)
      new_msg.pop("_owner_input_at", None)
      # Framed when it was steered; a later turn did not start with it.
      new_msg.pop("_past_request_card", None)
      new_msg.pop("held", None)
      # This provenance is part of the durable transcript contract, not a UI
      # hint.  A normal Q1/A1/Q2/A2 exchange is indistinguishable from a
      # mid-turn steer after reload unless the committed Q2 row names the
      # boundary.  The renderer may then join an exact provider replay without
      # guessing from content alone; every non-steer row fails closed.
      new_msg["steered"] = True
      key = ensure_user_cid(new_msg)
      if key is not None and key not in seen_cids:
        # Only the incoming identity is relevant; do not scan transcript
        # bodies (or every row's metadata) to deduplicate one steer.
        # Rows store cid_of(body), so a cid-less legacy row's derived
        # legacy-<ts> identity matches here too.
        seq = transcript_rows.client_message_seq(db, chat, key)
        # Only the same sender's earlier row makes this a re-delivery: a
        # row is never dropped because a guest's row holds its id.
        if seq is not None and chat_authors.retry_of(
          transcript_rows.at(db, chat, seq), chat_authors.of(new_msg),
        ):
          seen_cids.add(key)
      if key is not None and key in seen_cids:
        log.warning(
          "AppendSteeredUserMessage dropping duplicate steered row "
          "chat_id=%s cid=%s", cmd.chat_id, key,
        )
        continue
      if key is not None:
        seen_cids.add(key)
      _ensure_unique_ts(new_msg, used_messages)
      used_messages.append(new_msg)
      stored_messages.append(new_msg)
    _stamp_provider_batch(stored_messages)
    # The sink owns the next segment's exact identity. Keep the steer command's
    # empty run_token: it must not claim ownership of a different run's writes.
    self._remember_reply_origin(
      cmd.chat_id, cmd.reply_segment_id, stored_messages,
    )
    transcript_rows.append_many(db, chat, stored_messages)
    if any(not chat_authors.is_guest(row) for row in stored_messages):
      # The turn now carries someone else's words, so it stops being one a
      # guest's Stop may end (`chat.guest_may_stop`).
      from app.run_state import latest_run
      run = latest_run(db, cmd.chat_id)
      if run is not None and run.started_by_guests:
        run.started_by_guests = False
    # The cut, not the fast-forwarding POST, owns delivery. Prefer the current
    # durable row's provenance. Stop may have removed it after the route's
    # queue selection but before this deferred cut: only for a selected cid
    # missing from pending, use that server-captured row. AppendPending stamped
    # its owner/app/browser provenance; the route never accepts client-supplied
    # transcript rows. A duplicate cut has no newly stored cid to promote.
    stored_cids = {cid_of(msg) for msg in stored_messages}
    pending_by_cid = {cid_of(row): row for row in pending}
    captured_by_cid = {}
    for row in raw_user_msgs:
      captured_by_cid.setdefault(cid_of(row), row)
    selected_cids = set(cmd.consume_pending_cids)
    from app.continuations import continuation_reason

    def admitted_owner_row(cid):
      row = pending_by_cid.get(cid)
      if row is None and cid in selected_cids:
        row = captured_by_cid.get(cid)
      return bool(
        row and row.get("_owner_input_at") and not row.get("hidden")
        and continuation_reason(row) != "question_answer"
        and row.get("_initiated_by_app_id") is None
        and row.get("_browser_grant_id") is None
      )

    if (
      cmd.active_model and stored_cids
      and any(admitted_owner_row(cid) for cid in stored_cids)
      and not db.query(models.Delegation.id).filter(
        models.Delegation.child_chat_id == chat.id,
      ).first()
    ):
      self._remember_admitted_owner_model_use(db, cmd.active_model)
    # The steer cut is where a steered helper result reaches its provider, so
    # its delivery is recorded in this same commit.
    from app.delegations import carrier_results, mark_results_delivered
    for stored in stored_messages:
      mark_results_delivered(
        db, carrier_results(db, stored),
        filters=(models.Delegation.parent_chat_id == cmd.chat_id,),
      )
    # The cut is also where the owner's answers reach the turn they joined.
    goal_attached = _stage_joined_answers(db, cmd.chat_id, stored_messages)
    if cmd.consume_pending_cids:
      consumed = set(cmd.consume_pending_cids)
      _replace_pending(chat, [m for m in pending if cid_of(m) not in consumed])
    chat.updated_at = datetime.now(UTC)
    chat.activity_at = datetime.now(UTC)
    if not _commit_or_rollback(db):
      raise _PersistFailed("AppendSteeredUserMessage did not persist")
    if goal_attached:
      _publish_goal_runtime_changed(db, cmd.chat_id)
    return {
      "stored_messages": stored_messages,
      "pending": list(chat.pending_messages or []),
      "pending_revision": chat.pending_revision,
    }

  def _switch_provider_with_compaction(
    self, db, cmd: SwitchProviderWithCompaction,
  ) -> dict:
    """Commit a provider handoff if its source chat is still idle/current."""
    from datetime import UTC, datetime

    from app.models import ChatRun

    chat = _active_chat(db, cmd.chat_id)
    if chat is None:
      raise _PersistFailed(
        "SwitchProviderWithCompaction: chat not found or deleted"
      )
    messages = transcript_rows.read_all(db, chat)
    for message in reversed(messages):
      if (
        isinstance(message, dict)
        and message.get("kind") == "compaction"
        and message.get("switch_id") == cmd.switch_id
      ):
        if (
          message.get("request_fingerprint")
          and message.get("request_fingerprint") != cmd.request_fingerprint
        ):
          return {"status": "conflict", "reason": "request_mismatch"}
        if (chat.provider or "claude") != cmd.provider:
          return {"status": "conflict", "reason": "provider_changed"}
        return {
          "status": "already_committed",
          "stored": message,
          "provider": chat.provider,
          "agent_settings_json": chat.agent_settings_json,
        }

    # Visibility can change between the route's check and this commit.
    # Recheck at the writer-owned commit boundary so a chat that was
    # hidden in the meantime never lands a provider mutation. Keep idempotent
    # retries above this gate: an already-committed switch remains reportable
    # even if the chat is hidden later.
    from app.chat_visibility import provider_switch_allowed
    if not provider_switch_allowed(chat):
      return {"status": "conflict", "reason": "provider_pinned"}

    from app.run_state import has_running_run
    if has_runnable_pending(chat.pending_messages) or has_running_run(db, cmd.chat_id):
      return {"status": "conflict", "reason": "busy"}
    if (chat.provider or "claude") != cmd.expected_provider:
      return {"status": "conflict", "reason": "provider_changed"}
    if messages_fingerprint(messages) != cmd.source_messages_hash:
      return {"status": "conflict", "reason": "chat_changed"}

    new_msg = {
      "role": "assistant",
      "kind": "compaction",
      "content": cmd.summary,
      # Saved state handed over as it stands, not a model-written briefing.
      "handover": "direct",
      # The replayed block points the incoming provider at these originals.
      "source_evidence": {"chat_id": chat.id, "message_count": len(messages)},
      "switch_id": cmd.switch_id,
      "request_fingerprint": cmd.request_fingerprint,
      "from_provider": cmd.expected_provider,
      "to_provider": cmd.provider,
      "ts": next_message_ts(messages),
    }
    messages.append(new_msg)
    raw_settings = chat.agent_settings_json
    if isinstance(raw_settings, dict):
      settings = dict(raw_settings)
    elif isinstance(raw_settings, str):
      try:
        parsed = json.loads(raw_settings)
        settings = dict(parsed) if isinstance(parsed, dict) else {}
      except (TypeError, ValueError):
        settings = {}
    else:
      settings = {}
    for key, value in cmd.settings_patch.items():
      if value is None:
        settings.pop(key, None)
      else:
        settings[key] = value

    transcript_rows.append(db, chat, new_msg)
    chat.provider = cmd.provider
    chat.session_id = None
    chat.agent_settings_json = settings or None
    chat.updated_at = datetime.now(UTC)
    # A provider-limit park belongs to the outgoing runtime.  Retire it in
    # the same transaction as the handoff so the reset sweep cannot later
    # notify or auto-resume the old provider after the new provider owns the
    # chat.  Already-resolved ``parked_notified`` rows remain historical.
    for run in db.query(ChatRun).filter(
      ChatRun.chat_id == cmd.chat_id,
      ChatRun.status.in_(models.CONTINUATION_RUN_STATUSES),
    ).all():
      run.status = "interrupted"
      run.end_reason = "provider_switch"
      run.ended_at = datetime.now(UTC)
      run.restart_nonce = None
    if not _commit_or_rollback(db):
      raise _PersistFailed("SwitchProviderWithCompaction did not persist")
    return {
      "status": "committed",
      "stored": new_msg,
      "provider": chat.provider,
      "agent_settings_json": chat.agent_settings_json,
    }

  def _live_run_refusal(self, db, chat_id: str, run_token: str):
    """Why ``run_token`` is not the chat's live owner run, or ``None``.

    The reason is a stable code a caller can show an agent; ``_owned_live_run``
    is the same check for callers that only need the run. The run is bound to
    ``chat_id`` before anything about the chat is consulted, so a run asking
    about another chat learns only ``run_unknown``, never that chat's state.
    """
    run = db.get(models.ChatRun, run_token) if run_token else None
    if run is None or run.chat_id != chat_id:
      return "run_unknown"
    if _active_chat(db, chat_id) is None:
      return "chat_inactive"
    if run.status != "running":
      return "run_not_running"
    if self._run_token_owner.get(chat_id) != run_token:
      return "run_not_owner"
    if not self._run_is_latest(db, run):
      return "run_not_latest"
    return None

  def _owned_live_run(self, db, chat_id: str, run_token: str):
    if self._live_run_refusal(db, chat_id, run_token) is not None:
      return None
    return db.get(models.ChatRun, run_token)

  def _authorize_checkpoint(self, db, cmd: AuthorizeCheckpoint) -> dict:
    chat = _active_chat(db, cmd.chat_id)
    reason = self._live_run_refusal(db, cmd.chat_id, cmd.run_token)
    if reason is not None:
      db.rollback()
      return {"status": "stale_run", "reason": reason}
    title_applied = bool(cmd.title and apply_generated_title(chat, cmd.title))
    if title_applied and not _commit_or_rollback(db):
      raise _PersistFailed("AuthorizeCheckpoint title did not persist")
    return {"status": "ok", "title_applied": title_applied}

  def _note_recovery_owner(self, db, chat, run) -> bool:
    """Automatic reseeding belongs only to an unchanged owner conversation.

    App jobs and delegated helpers carry independent replay permissions. Do
    not turn a size failure into permission to restart their side effects.
    """
    from app.goals import goal_for_run
    goal = goal_for_run(db, run) if run is not None else None
    return bool(
      chat is not None and run is not None and run.chat_id == chat.id
      and run.status == "running"
      and self._run_token_owner.get(chat.id) == run.id
      and self._run_is_latest(db, run)
      and chat.created_by_app_id is None and run.initiated_by_app_id is None
      and not chat.pending_messages and not chat.pending_question_id
      and not _tail_open_question_id([
        next((message for _seq, message in transcript_rows.reverse_iter(db, chat)
              if isinstance(message, dict) and not message.get("hidden")), None)
      ])
      and (not run.goal_id or (goal is not None and goal.status == "open"))
      and db.query(models.Delegation.id).filter(
        models.Delegation.child_chat_id == chat.id,
      ).first() is None
    )

  def _begin_note_recovery(self, db, cmd: BeginNoteRecovery):
    from app.chat_continuity import read_note
    from app.compaction import NoteRecoverySource
    from app.config import get_settings

    from app.runner_registry import registry
    if cmd.generation is None or registry.current_generation(cmd.chat_id) != cmd.generation:
      return None
    chat = _active_chat(db, cmd.chat_id)
    run = db.get(models.ChatRun, cmd.run_token)
    if not self._note_recovery_owner(db, chat, run) or not chat.session_id:
      return None
    # The logical root survives restart/resource/manual continuation. Neither
    # a process death during recovery nor a failed second request renews it.
    attempted = db.query(models.ChatRun.id).filter(
      models.ChatRun.chat_id == chat.id,
      models.ChatRun.note_recovery_attempted.is_(True),
      or_(models.ChatRun.root_run_id == (run.root_run_id or run.id),
          models.ChatRun.id == (run.root_run_id or run.id)),
    ).first()
    if attempted is not None:
      return None
    # The handover is built from the transcript; a missing note only means it
    # has no summary or journal to add.
    note = read_note(get_settings().data_dir, chat.id)
    source = NoteRecoverySource(
      messages=copy.deepcopy(transcript_rows.read_all(db, chat)), note=note,
      generation=cmd.generation, chat_id=chat.id,
      provider=chat.provider or "claude", session_id=chat.session_id,
      agent_settings=copy.deepcopy(chat.agent_settings_json or {}),
    )
    run.note_recovery_attempted = True
    if not _commit_or_rollback(db):
      raise _PersistFailed("BeginNoteRecovery did not persist")
    return source

  def _stage_note_compaction(self, db, chat, run, prepared) -> bool:
    from app.chat_continuity import read_note
    from app.compaction import _validated_briefing
    from app.config import get_settings

    if (not self._note_recovery_owner(db, chat, run)
        or not run.note_recovery_attempted):
      return False
    source = prepared.source
    from app.runner_registry import registry
    if registry.current_generation(chat.id) != source.generation:
      return False
    current_note = read_note(get_settings().data_dir, chat.id)
    if (source.provider != (chat.provider or "claude")
        or source.session_id != chat.session_id
        or source.agent_settings != (chat.agent_settings_json or {})
        or source.note != current_note
        or messages_fingerprint(source.messages) != messages_fingerprint(transcript_rows.read_all(db, chat))):
      return False
    briefing = _validated_briefing(prepared.briefing)
    messages = transcript_rows.read_all(db, chat)
    messages.append({
      "role": "assistant", "kind": "compaction", "content": briefing,
      "from_provider": source.provider, "recovery_run_id": run.id,
      # A direct handover, not a model briefing: a later handover or
      # compaction must not carry it forward (``latest_model_briefing``).
      # Only "direct" renders as a provider switch in the shell;
      # "recovery" renders as a refreshed session.
      "handover": "recovery",
      # The replayed block points the fresh session at these originals.
      "source_evidence": {"chat_id": chat.id, "message_count": len(messages)},
      "ts": next_message_ts(messages),
    })
    transcript_rows.append(db, chat, messages[-1])
    chat.session_id = None
    return True

  def _persist_compaction(self, db, cmd: PersistCompaction) -> dict:
    """Append one marker and reset the resumable provider session."""
    from datetime import UTC, datetime

    from app.models import ChatRun

    chat = _active_chat(db, cmd.chat_id)
    if chat is None:
      raise _PersistFailed("PersistCompaction: chat not found or deleted")
    draft = None
    if cmd.recovery_id is not None:
      from app.manual_compaction import checked_draft
      draft = checked_draft(db, chat, cmd.recovery_id, cmd.batch_id, cmd.generation)
      if draft is None or draft.state["next_chunk"] != draft.state["total_chunks"]:
        return {"status": "conflict", "reason": "recovery_changed"}
    messages = transcript_rows.read_all(db, chat)
    from app.run_state import has_nonterminal_run
    if has_runnable_pending(chat.pending_messages) or has_nonterminal_run(db, cmd.chat_id):
      return {"status": "conflict", "reason": "busy"}
    if (chat.provider or "claude") != cmd.expected_provider:
      return {"status": "conflict", "reason": "provider_changed"}
    if messages_fingerprint(messages) != cmd.source_messages_hash:
      return {"status": "conflict", "reason": "chat_changed"}
    new_msg = {
      "role": "assistant",
      "kind": "compaction",
      "content": cmd.summary,
      "legacy_switch_ready": True,
      "from_provider": cmd.expected_provider,
      "ts": next_message_ts(messages + list(chat.pending_messages or [])),
    }
    if draft is not None:
      new_msg["source_evidence"] = {"chat_id": chat.id, **draft.state["evidence"]}
      new_msg["recovery_id"] = cmd.recovery_id
    messages.append(new_msg)
    transcript_rows.append(db, chat, new_msg)
    chat.session_id = None
    chat.updated_at = datetime.now(UTC)
    if draft is not None:
      draft.state = {**draft.state, "status": "complete", "briefing": None, "error": None}
    if not _commit_or_rollback(db):
      raise _PersistFailed("PersistCompaction did not persist")
    return {"status": "committed", "stored": new_msg}

  def _reject_browser_pending(self, db, cmd: RejectBrowserPending) -> dict:
    """Durably settle queued grant input after revocation, retaining exact rows."""
    if not cmd.browser_grant_id:
      raise _PersistFailed("RejectBrowserPending requires a grant")
    from app.browser_access import BrowserAccessGrant
    grant = db.get(BrowserAccessGrant, cmd.browser_grant_id)
    if grant is not None and grant.revoked_at is None:
      raise _PersistFailed("RejectBrowserPending requires a revoked grant")
    chat = _active_chat(db, cmd.chat_id)
    if chat is None:
      return {"rejected": 0}
    pending = list(chat.pending_messages or [])
    rejected = 0
    for index, row in enumerate(pending):
      if (row.get("_browser_grant_id") != cmd.browser_grant_id
          or row.get("delivery_status") == "rejected"):
        continue
      updated = dict(row)
      updated["delivery_status"] = "rejected"
      updated["delivery_error"] = "browser_grant_unavailable"
      pending[index] = updated
      rejected += 1
    if rejected:
      _replace_pending(chat, pending)
      if not _commit_or_rollback(db):
        raise _PersistFailed("RejectBrowserPending did not persist")
    return {"rejected": rejected}

  @staticmethod
  def _remember_admitted_owner_model_use(db, model_id: str | None) -> None:
    """Include model recency in the same commit as a new owner-driven run."""
    if not isinstance(model_id, str) or not model_id.strip():
      return
    from app import providers
    owner = db.query(models.Owner).first()
    if owner is not None:
      owner.model_prefs_json = providers.remember_recent_model(
        owner.model_prefs_json, model_id,
      )

  def _promote_pending(self, db, cmd: PromotePending) -> dict:
    """Run one promotion; a PRE-commit lock timeout becomes a `CommitDropped`.

    Row inserts (the promoted transcript rows) execute before the commit — a
    later query autoflushes them, or ``commit()`` does — so SQLite's busy
    timeout can surface at any statement up to and including the commit.
    Rolled back there, nothing landed and the queue caller may resubmit.

    A lock that surfaces AFTER the commit (the handoff is already durable) must
    never reach this handler as an `OperationalError`: resubmitting would
    re-run a promotion that already succeeded and overwrite the live run it
    handed off. `_promote_pending_once` therefore does no refreshing DB read
    past its commit, and `_commit_admitted_run_start` swallows a post-commit
    notification lock. So an `OperationalError` here is always pre-commit.
    """
    from sqlalchemy.exc import OperationalError

    try:
      return self._promote_pending_once(db, cmd)
    except OperationalError as exc:
      if not _is_sqlite_lock_error(exc):
        raise
      log.warning(
        "PromotePending rolled back behind a lock: %s", _dbapi_error_text(exc),
      )
      db.rollback()
      # Do not retain the parameter-bearing SQLAlchemy wrapper as a logged
      # traceback cause when a caller reports this dropped command.
      raise CommitDropped("PromotePending rolled back behind a lock") from None

  def _promote_pending_once(self, db, cmd: PromotePending) -> dict:
    """Move pending follow-ups into the transcript and mark the run.

    Replicates `promote_pending_messages_locked`: builds the next-turn
    history BEFORE committing (a malformed entry can't silently consume a
    turn), moves one causal queue group into `messages`, sets the durable run
    marker, commits. Product Wait/delegation results are never coalesced across
    their independent receipts and replace the provisional token with a stable
    identity. `promoted` is None (queue left intact) only when there was
    nothing to promote; a malformed head that fails schema construction
    instead RAISES `_PersistFailed` (the drain maps that to
    FAILED_LEAVE_MARKER, not an empty-queue clear).
    """
    from datetime import UTC, datetime

    chat = _active_chat(db, cmd.chat_id)
    if chat is None:
      raise _PersistFailed("PromotePending: chat not found or deleted")
    # Read the session id now, while the row is attached and current. The
    # session expires attributes on commit, so reading it to build a return
    # value AFTER the commit would issue a refreshing SELECT — a lock there
    # would be mistaken for a pre-commit rollback and resubmit a promotion
    # that already landed. PromotePending never changes session_id.
    session_id = chat.session_id
    # Moving queued rows into the transcript is a turn-admission operation,
    # just like StartTurn / StartContinuation. Keep the owner-question barrier
    # at the actor-owned commit boundary so every caller — including recovery
    # sweepers and future programmatic wakes — gets the same TOCTOU-safe rule.
    if chat.pending_question_id is not None:
      question_id = chat.pending_question_id
      db.rollback()
      return PromotePendingBlocked("question", question_id=question_id)
    from app.platform_restart import activation_barrier_wait_id
    activation_wait_id = activation_barrier_wait_id(db, cmd.chat_id)
    if activation_wait_id is not None:
      db.rollback()
      return PromotePendingBlocked("activation", wait_id=activation_wait_id)
    # A parent's Stop holds this helper. Its own turn ending, or the idle
    # sweep after an interrupt, is not a resume: nothing starts (no queued
    # row, no Goal settlement) except the parent's answer accepted after its
    # latest Stop (`admitted_under_stop_hold`). Every other row stays queued
    # for the explicit act that resumes the helper.
    from app.delegations import admitted_under_stop_hold, chat_stop_hold
    stop_hold = None
    if (cmd.ending_run_token or cmd.unattended) and not cmd.owner_send:
      stop_hold = chat_stop_hold(db, cmd.chat_id)
      if stop_hold is not None and not admitted_under_stop_hold(
        chat.pending_messages or [], stop_hold,
      ):
        session_id = chat.session_id
        db.rollback()
        return {"history": [], "promoted": None, "session_id": session_id}
    pending = list(chat.pending_messages or [])
    # `/goal clear` and a retired automatic-Goal control are never runnable.
    from app.continuations import is_retired_goal_handoff
    from app.goal_commands import goal_clear_requested

    # A revoked browser send is terminal, not a permanent head-of-line hold.
    # Keep its exact content/cid in the durable queue with an explicit status,
    # but never put it in provider history. Later owner messages can pass it.
    examined = []
    rejected_changed = False
    for row in pending:
      row = dict(row)
      if row.get("delivery_status") == "rejected":
        examined.append(row)
        continue
      grant_id = row.get("_browser_grant_id")
      if grant_id is not None:
        try:
          _require_browser_grant(db, grant_id)
        except _PersistFailed:
          row["delivery_status"] = "rejected"
          row["delivery_error"] = "browser_grant_unavailable"
          rejected_changed = True
          examined.append(row)
          continue
      examined.append(row)
    pending = examined
    rejected = [row for row in pending if row.get("delivery_status") == "rejected"]
    from app.chat_waits import wait_result_message_blocker
    from app.continuations import DELEGATION_RESULT_MESSAGE_KIND
    from app.goal_dependencies import dependency_result_message_blocker
    from app.project_agent_access import holds_background_results
    # Like a Wait's, a helper's queued result leaves the queue of a chat that
    # now runs in a shared project's room; it stays owed on its own row.
    held_results = holds_background_results(db, cmd.chat_id)
    from app.agent_coordination import without_carriers_kept_from_room
    from app.chat_shares import may_still_run
    from app.owner_input import closed_question_blocker
    runnable = [
      row for row in without_carriers_kept_from_room(db, cmd.chat_id, pending)
      if row.get("delivery_status") != "rejected"
      if not (held_results and row.get("kind") == DELEGATION_RESULT_MESSAGE_KIND)
      if not wait_result_message_blocker(db, cmd.chat_id, row)
      if not dependency_result_message_blocker(db, cmd.chat_id, row)
      if not closed_question_blocker(db, cmd.chat_id, row)
      # A removed guest's row never runs, even before `drop_queued` takes it.
      if may_still_run(db, chat, row)
      if not goal_clear_requested(str(row.get("content") or ""))
      and not is_retired_goal_handoff(row)
    ]
    retired_control = len(runnable) + len(rejected) != len(pending)
    if retired_control or rejected_changed:
      _replace_pending(chat, rejected + runnable)
    # Rows a Stop held wait for the owner (`HoldPending`, `ReleaseHeld`):
    # only unheld rows run, unless this is the owner's empty Send.
    if cmd.owner_send:
      runnable = release_holds(runnable, datetime.now(UTC).isoformat())
    pool = admitted_under_stop_hold(
      [row for row in runnable if not row.get("held")], stop_hold,
    )
    if not pool:
      settlement = (
        self._settle_unhanded_goal(db, chat, cmd) if stop_hold is None
        else None
      )
      if settlement is not None:
        return settlement
      if retired_control or rejected_changed:
        _commit_or_drop(db, "PromotePending could not retire stale control")
      return {"history": [], "promoted": None, "session_id": session_id}
    if stop_hold is not None:
      # Claim the answer's resume in this commit. A later Stop clears it in
      # its own commit first, so one of the two wins on the row: a lost claim
      # starts nothing, and a won one is the run that Stop then records.
      claimed = db.query(models.Delegation).filter(
        models.Delegation.id == stop_hold.id,
        models.Delegation.stop_resume_question_id
        == stop_hold.stop_resume_question_id,
      ).update(
        {models.Delegation.stop_resume_question_id: None},
        synchronize_session=False,
      )
      if not claimed:
        db.rollback()
        return {"history": [], "promoted": None, "session_id": session_id}
    existing = transcript_rows.read_all(db, chat)
    from app.continuations import (
      continuation_reason,
      pending_message_group_key,
      product_result_run_token,
    )
    head_group = pending_message_group_key(pool[0])
    head_grant = pool[0].get("_browser_grant_id")
    promote_count = 0
    for msg in pool:
      if (pending_message_group_key(msg) != head_group
          or msg.get("_browser_grant_id") != head_grant):
        break
      promote_count += 1
    promoted_group = pool[:promote_count]
    promoted_ids = {id(row) for row in promoted_group}
    remaining_pending = [row for row in runnable if id(row) not in promoted_ids]
    # The owner's next message runs first and the held queue follows it.
    if any(releases_holds(row) for row in promoted_group):
      remaining_pending = release_holds(remaining_pending, datetime.now(UTC).isoformat())
    agent_pending = _combine_pending_messages(promoted_group)
    consumed_cids = agent_pending.pop("_consumed_cids", [])
    initiated_by_app_id = agent_pending.pop("_initiated_by_app_id", None)
    grant_id = agent_pending.pop("_browser_grant_id", None)
    # Rows queued before the grant epoch retired still carry it; drop it.
    agent_pending.pop("_browser_grant_epoch", None)
    _require_browser_grant(db, grant_id)
    agent_pending.pop("_owner_authored", None)
    owner_inputs = [
      row["_owner_input_at"] for row in promoted_group if row.get("_owner_input_at")
    ]
    owner_input_at = datetime.fromisoformat(max(owner_inputs)) if owner_inputs else None
    agent_pending.pop("_owner_input_at", None)
    agent_pending.pop("_agent_input", None)
    agent_pending.pop("_past_request_card", None)
    durable_run_token = (
      product_result_run_token(cmd.chat_id, agent_pending) or cmd.run_token
    )
    stored_messages = _pending_messages_for_transcript(
      promoted_group, existing,
    )
    self._remember_reply_origin(cmd.chat_id, durable_run_token, stored_messages)
    returned_promoted = {
      **agent_pending,
      "_run_token": durable_run_token,
      "_consumed_cids": consumed_cids,
      "_messages": stored_messages,
      # Exact pre-promote rows for the auto-resume scheduling rollback. Kept
      # private so provider runners ignore it; ordinary continuations never
      # inspect it. The rollback validates their stable cids against the
      # transcript tail before reversing anything.
      "_promoted_pending": promoted_group,
    }
    # Build the next-turn history as schemas.ChatMessage objects BEFORE
    # committing, exactly as chat_queue.promote_pending_messages_locked does —
    # run_chat consumes `messages[-1].content` (attribute access).  A
    # malformed transcript entry (e.g. a non-string content) raises here, so
    # the except below leaves the pending queue intact for retry rather than
    # silently consuming the turn — the validation a raw-dict build skipped.
    try:
      history = [
        schemas.ChatMessage(
          role=m.get("role", "user"), content=m.get("content", "") or ""
        )
        for m in existing
      ]
      history.append(
        schemas.ChatMessage(
          role=agent_pending.get("role", "user"),
          content=agent_pending.get("content", "") or "",
          cid=cid_of(stored_messages[0]) if stored_messages else None,
        )
      )
    except Exception as exc:
      # A malformed head can't be turned into a turn. RAISE (not return
      # promoted=None) so the ack fails and the turn-end drain maps it to
      # FAILED_LEAVE_MARKER — the run marker is LEFT set and the queue is
      # left intact for reconciliation / next-POST self-heal. Returning
      # promoted=None here would be indistinguishable from an empty queue,
      # so drain_and_release would clear the marker + forget the chat while
      # the malformed message still sits in the queue (claiming
      # EMPTY_TERMINAL_CLEARED while work remains). No DB mutation has
      # happened yet (transcript rows and pending_messages are changed only
      # below, after this try), so nothing is half-written.
      log.exception(
        "promote: next_messages construction failed chat_id=%s — leaving "
        "pending queue intact, failing the ack so the marker is kept",
        cmd.chat_id,
      )
      raise _PersistFailed("PromotePending: malformed queue head") from exc
    transcript_rows.append_many(db, chat, stored_messages)
    # Event-only, like the Goal fields below: the browser removes the
    # promoted rows itself and ignores any queue list older than this.
    returned_promoted["_pending_revision"] = _replace_pending(
      chat, rejected + remaining_pending,
    )
    chat_archive.restore_on_accepted_input(
      chat, cmd.owner_send and cmd.restore_archived, typed=True,
    )
    assistant_ts = next_message_ts(
      existing + stored_messages + list(chat.pending_messages or [])
    )
    started_at = datetime.now(UTC)
    chat.updated_at = datetime.now(UTC)
    # Restart recovery can route the first send through PromotePending instead
    # of StartTurn, but both paths share the same naming precedence.
    if not existing and stored_messages:
      # Named from the words as typed, not their sender envelope, and from
      # the first row that is not a guest's: a guest never names the chat.
      namer = next((row for row in promoted_group if not chat_authors.is_guest(row)), None)
      if namer is not None:
        _name_chat_from_first_message(chat, str(namer.get("content") or ""))
      chat.activity_at = datetime.now(UTC)
    # The prior turn finished (the queue had more) and hands off to this
    # continuation. Close its run record and open the continuation's in the
    # SAME commit as the queue handoff.
    from app.models import ChatRun
    from app.continuations import continues_logical_root
    from app.run_state import (
      goal_identity_for_run_start,
      queued_continuation_root,
    )
    goal_objective, goal_id = goal_identity_for_run_start(
      db, cmd.chat_id, agent_pending,
    )
    # Event-only metadata lets the mounted UI cross the physical-turn
    # boundary without briefly clearing a Goal while the runtime refetch lands.
    # It is deliberately not written into the transcript row.
    returned_promoted["_goal_objective"] = goal_objective
    returned_promoted["_goal_id"] = goal_id
    prior_run = (
      db.query(ChatRun)
      .filter(
        ChatRun.chat_id == cmd.chat_id,
        ChatRun.status.in_(models.NONTERMINAL_RUN_STATUSES),
      )
      .order_by(ChatRun.started_at.desc(), ChatRun.id.desc())
      .first()
    )
    causal_root = queued_continuation_root(
      db, cmd.chat_id, agent_pending,
    )
    root_run_id = (
      causal_root
      or (
        (prior_run.root_run_id or prior_run.id)
        if prior_run is not None and continues_logical_root(agent_pending)
        else durable_run_token
      )
    )
    if root_run_id != durable_run_token and grant_id is None:
      grant_id = _root_browser_lineage(db, root_run_id)
    # `ending_status` is the outcome of the one turn that handed off here, so
    # it closes that exact run only. Any other row still open (a parked run
    # the owner's message replaces, a run whose close was dropped) did not
    # end that way: this start supersedes it, as StartTurn records.
    self._close_nonterminal_runs(
      db, cmd.chat_id, "interrupted", except_token=durable_run_token,
      end_reason="superseded",
      ending=(cmd.ending_run_token, cmd.ending_status),
    )
    admit_goal(db, cmd.chat_id, goal_id, goal_objective, agent_pending)
    new_run = ChatRun(
      id=durable_run_token, chat_id=cmd.chat_id, status="running",
      root_run_id=root_run_id,
      provider=chat.provider, started_at=started_at,
      initiated_by_app_id=initiated_by_app_id,
      browser_grant_id=grant_id,
      owner_input_at=owner_input_at,
      goal_objective=goal_objective,
      goal_id=goal_id,
      started_by_guests=(
        goal_id is None and grant_id is None and initiated_by_app_id is None
        and owner_input_at is None and chat_authors.started_by_guests(promoted_group)
      ),
    )
    # This group's own provenance, not the POST that happened to wake a stale
    # queue, decides whether it records owner use. Freeze the resolved model
    # before the runner can observe later global-default edits.
    owner_model_use = (
      grant_id is None
      and any(row.get("_owner_input_at")
              and row.get("_initiated_by_app_id") is None
              and not row.get("hidden")
              and continuation_reason(row) != "question_answer"
              for row in promoted_group)
      and not db.query(models.Delegation.id).filter(
        models.Delegation.child_chat_id == chat.id,
      ).first()
    )
    if owner_model_use:
      from app import providers
      from app.chat_visibility import coerce_agent_settings
      from app.config import get_settings
      settings = coerce_agent_settings(chat.agent_settings_json) or {}
      effective = providers.effective_agent_settings(
        get_settings().data_dir, settings or None, provider=chat.provider,
      )
      if not settings.get("model") and effective.get("model"):
        settings["model"] = effective["model"]
        if effective.get("model_installation"):
          settings["model_installation"] = effective["model_installation"]
        chat.agent_settings_json = settings
      self._remember_admitted_owner_model_use(db, effective.get("model"))
    notification_failed = self._commit_admitted_run_start(
      db, chat, new_run, assistant_ts,
      failure_message="PromotePending did not persist",
    )
    if notification_failed:
      returned_promoted["_post_commit_notification_failed"] = True
    return {
      "history": history,
      "promoted": returned_promoted,
      "session_id": session_id,
    }

  def _clean_recovery_owner(self, db, chat, cmd: PromotePending):
    """Prove common execution authority before either clean recovery path.

    The durable row alone is not authority: the ending attempt must still
    own this writer, its browser grant, and any delegated task. Each caller
    separately proves its reason and exact handoff/budget constraints.
    """
    if cmd.ending_status != "completed" or not cmd.ending_run_token:
      return None
    prior = self._owned_live_run(db, chat.id, cmd.ending_run_token)
    if prior is None or prior.provider_execution_admitted is not True:
      return None
    try:
      _require_browser_grant(db, prior.browser_grant_id)
    except _PersistFailed:
      return None
    from app.delegations import delegation_recovery_allowed
    if not delegation_recovery_allowed(
      db, child_chat_id=chat.id, initiated_by_app_id=prior.initiated_by_app_id,
    ):
      return None
    return prior

  def _settle_unhanded_goal(self, db, chat, cmd: PromotePending) -> dict | None:
    """Keep exact clean Goal responsibility, bounded by checklist progress.

    This is attempt admission at the existing queue drain, not a Goal worker
    or a reconstruction of promises from prose. Owner queue/card barriers win
    before this seam. Physical failure, Stop, parks and unrelated turns never
    grant it authority. The control is provider-only, not synthetic owner speech.
    """
    prior = self._clean_recovery_owner(db, chat, cmd)
    if prior is None or prior.initiated_by_app_id is not None or not prior.goal_id:
      return None
    goal = db.get(models.ChatGoal, prior.goal_id)
    if (
      goal is None or goal.chat_id != chat.id or goal.status != "open"
      or chat.dismissed_goal_id == goal.id
    ):
      return None
    from app.chat_handoffs import after_clean_end, goal_handoffs
    from app.continuations import goal_follow_up_allowed, GOAL_SETTLEMENT_UNFINISHED_MESSAGE
    # The Goal status reads this same owner; admission remains authoritative
    # here and at each receiving run's provider boundary. The ending run is
    # still the chat's live attempt in this transaction, but owns nothing once
    # it ends.
    owner = replace(goal_handoffs(db, goal), running=False).next_step_owner
    outcome = after_clean_end(
      owner, follow_up_allowed=goal_follow_up_allowed(db, prior, goal),
    )
    if outcome == "owned":
      return None
    if outcome == "unfinished_note":
      # A broken execution is not a declaration that the owner's outcome is
      # impossible. Preserve intent and surface technical recovery, with no
      # unlimited provider loop and no manufactured success/capitulation.
      note = GOAL_SETTLEMENT_UNFINISHED_MESSAGE
      from app.chat_message_identity import assistant_message_run_id
      # Only the exact terminal reply row changes; the newest rows are read
      # first and the scan stops at that reply.
      found = next(((seq, copy.deepcopy(message))
                    for seq, message in transcript_rows.reverse_iter(db, chat)
                    if message.get("role") == "assistant"
                    and assistant_message_run_id(message.get("id")) == prior.id), None)
      if found is None:
        raise _PersistFailed("Goal settlement has no exact terminal reply")
      target_seq, target = found
      blocks = list(target.get("blocks") or [])
      if not any(block.get("code") == "goal_settlement_unfinished" for block in blocks):
        blocks.append({"type": "error", "message": note, "resumable": True,
                       "code": "goal_settlement_unfinished"})
      target["blocks"] = blocks
      transcript_rows.update_at(db, chat, target_seq, target)
      # Captured before the commit: reading it after would refresh the expired
      # row and a lock on that read must not look like a dropped commit.
      session_id = chat.session_id
      _commit_or_drop(db, "Goal settlement recovery note did not persist")
      return {"history": [], "promoted": None, "session_id": session_id,
              "settlement_error": note}
    return self._admit_goal_settlement(db, chat, prior, goal=goal)

  def _admit_goal_settlement(self, db, chat, prior, *, goal) -> dict:
    """One actor-owned admission for a bounded, provider-only Goal follow-up."""
    from app.continuations import (
      continuation_control_envelope, continuation_protocol_source, goal_follow_up_mark,
    )
    token = "goal-settlement-" + hashlib.sha256(prior.id.encode()).hexdigest()[:48]
    source = continuation_protocol_source(
      reason="goal_settlement", control_id=token, run_token=token,
      source_work_id=prior.id, goal_id=goal.id if goal else None,
    )
    from app.delegations import uncounted_goal_helper_notice
    notice = uncounted_goal_helper_notice(db, chat.id)
    uncounted = notice["uncounted_helpers"]
    if uncounted:
      named = ", ".join(
        f"{item['name']} ({item['title']}, helper_id {item['helper_id']}, {item['status']})"
        for item in uncounted
      )
      source["content"] += (
        "\n\nHelpers of this chat not owned by any Goal: " + named
        + (f"; {notice['uncounted_helpers_omitted']} more" if notice.get("uncounted_helpers_omitted") else "")
        + ". Adopt a live helper with helper on its task in update_goal tasks. "
        "For a settled unconsumed result, read list_agents(helper=helper_id) and reconcile it manually; it is not Goal work."
      )
    source["ts"] = _next_row_ts(db, chat)
    for key in ("viewport", "timezone"):
      for _seq, message in transcript_rows.reverse_iter(db, chat):
        if message.get("role") == "user" and message.get(key) is not None:
          source[key] = copy.deepcopy(message[key])
          break
    history = [schemas.ChatMessage(role=message.get("role", "user"),
                                  content=message.get("content", "") or "")
               for message in transcript_rows.iterate(db, chat)]
    history.append(schemas.ChatMessage(role="user", content=source["content"]))
    now = datetime.now(UTC)
    prior.status = "completed"
    prior.ended_at = now
    new_run = models.ChatRun(
      id=token, chat_id=chat.id, status="running", provider=prior.provider,
      root_run_id=prior.root_run_id or prior.id, started_at=now,
      owner_input_at=prior.owner_input_at,
      goal_id=goal.id if goal else None, goal_objective=goal.objective if goal else None,
      initiated_by_app_id=prior.initiated_by_app_id,
      browser_grant_id=prior.browser_grant_id,
      continuation_json=continuation_control_envelope(
        reason="goal_settlement", control_id=token, source_work_id=prior.id,
        goal_id=goal.id if goal else None, supersedes_run_token=prior.id,
        goal_follow_up=goal_follow_up_mark(goal) if goal else None,
      ),
    )
    chat.updated_at = now
    # Captured before the commit expires these rows; see `_promote_pending_once`.
    # A post-commit attribute refresh (session_id, goal.id/objective) could hit
    # the lock and be misread as a dropped commit, resubmitting a durable run.
    session_id = chat.session_id
    goal_id = goal.id if goal else None
    goal_objective = goal.objective if goal else None
    notification_failed = self._commit_admitted_run_start(
      db, chat, new_run, source["ts"],
      failure_message="Clean recovery attempt did not persist",
    )
    return {"history": history, "session_id": session_id,
            "promoted": {**source, "_messages": [], "_consumed_cids": [],
                         "_goal_id": goal_id,
                         "_goal_objective": goal_objective,
                         "_post_commit_notification_failed": notification_failed}}

  def _commit_admitted_run_start(
    self, db, chat, run: models.ChatRun, assistant_ts: float,
    *, failure_message: str,
  ) -> bool:
    """Persist an already-authorized run and fence its token only after commit.

    Callers own queue/history, root/Goal attribution, and admission policy.
    Nothing here grants provider execution permission or retries; a dropped
    commit raises `CommitDropped` so the submitting caller can decide to.
    """
    chat.live_assistant = {
      "id": run.id, "role": "assistant", "blocks": [], "ts": assistant_ts,
    }
    chat.active_assistant_message_id = run.id
    db.add(run)
    # SQLAlchemy expires persistent rows on commit. Never refresh these ORM
    # attributes after the handoff has already become durable.
    chat_id, run_id, run_goal_id = chat.id, run.id, run.goal_id
    _commit_or_drop(db, failure_message)
    # Past the commit the run is durable. The remaining work is a cache
    # invalidation only, and its query can itself hit SQLite's lock; swallow
    # that so the committed handoff is never unwound or resubmitted (that
    # would re-run a promotion that already landed). The owner's view
    # self-heals on its next fetch.
    self._run_token_owner[chat_id] = run_id
    if run_goal_id is not None:
      try:
        self._publish_goal_runtime_after_commit(db, chat_id)
      except Exception as exc:
        # The handoff is already committed. Return its success to the caller
        # so it can schedule the runner, while reporting this separate
        # notification failure. Never retry the promotion or log SQL params.
        log.error(
          "goal-runtime notification failed after committed run start "
          "chat_id=%s error_type=%s", chat_id, type(exc).__name__,
        )
        return True
    return False

  def _publish_goal_runtime_after_commit(self, db, chat_id: str) -> None:
    """Best-effort post-commit Goal-runtime publish; a lock here is swallowed.

    A transient SQLite lock on this notification must not propagate: the
    submitting caller treats a lock as a dropped commit and resubmits, but
    the commit this follows already succeeded.
    """
    from sqlalchemy.exc import OperationalError

    try:
      _publish_goal_runtime_changed(db, chat_id)
    except OperationalError as exc:
      if not _is_sqlite_lock_error(exc):
        raise
      log.warning(
        "goal-runtime publish skipped after a committed run start (lock): %s",
        _dbapi_error_text(exc),
      )
      try:
        db.rollback()
      except Exception:
        pass

  def _cancel_pending(self, db, cmd: CancelPending) -> dict:
    """Remove the queued message whose `cid` matches; return the remainder.

    Replicates the `DELETE /pending/{cid}` route: stamps `updated_at` and
    commits only when something was removed. Matches on `cid_of` — the row's
    explicit cid (client-minted, or a card-221 backfilled `legacy-<ts>`).
    """
    from datetime import UTC, datetime

    from app.models import Chat

    chat = db.query(Chat).filter(Chat.id == cmd.chat_id).first()
    if chat is None:
      raise _PersistFailed("CancelPending: chat not found")
    pending = list(chat.pending_messages or [])
    if any(cid_of(m) == cmd.cid and not chat_authors.may_change_queued(m, cmd.author) for m in pending):
      return {"pending": pending, "pending_revision": chat.pending_revision, "refused": True}
    remaining = [m for m in pending if cid_of(m) != cmd.cid]
    revision = chat.pending_revision
    if len(remaining) != len(pending):
      revision = _replace_pending(chat, remaining)
      release_uploads(chat, [m for m in pending if cid_of(m) == cmd.cid])
      chat.updated_at = datetime.now(UTC)
      if not _commit_or_rollback(db):
        raise _PersistFailed("CancelPending did not persist")
    return {"pending": remaining, "pending_revision": revision}

  def _update_pending(self, db, cmd: UpdatePending) -> dict:
    """Edit one still-queued message and preserve its identity.

    Matches on `cid_of` like `_cancel_pending`. `updated` reports whether the
    row is still queued (True even for a no-op edit to identical text); the
    commit and `updated_at` bump happen only when the content or attachments changed,
    mirroring `_cancel_pending`. `updated` is False only when a racing promote
    or cancel already removed the row, so the caller can distinguish a real
    edit from a message that has already left the queue. A non-owner editor
    cannot carry the original owner's steering authority onto rewritten text,
    and cannot rewrite a row a Stop held for the owner or another sender's
    guest row: neither has a provenance that editor's own send could produce.
    """
    from datetime import UTC, datetime

    from app.models import Chat

    chat = db.query(Chat).filter(Chat.id == cmd.chat_id).first()
    if chat is None:
      raise _PersistFailed("UpdatePending: chat not found")
    pending = list(chat.pending_messages or [])
    updated = False
    changed = False
    replaced = None
    next_pending = []
    for message in pending:
      if not updated and cid_of(message) == cmd.cid:
        if (not cmd.owner_input and (
          message.get("held")
          or message.get("_browser_grant_id") != cmd.browser_grant_id
          or not chat_authors.may_change_queued(message, cmd.author)
        )) or not chat_authors.may_edit_queued(message, cmd.author):
          return {
            "updated": False, "refused": True, "pending": pending,
            "pending_revision": chat.pending_revision,
          }
        updated = True
        if message.get("content") == cmd.content and (
          cmd.attachments is None or (message.get("attachments") or []) == cmd.attachments
        ):
          next_pending.append(message)
        else:
          replacement = {**message, "content": cmd.content}
          if cmd.attachments is not None:
            replaced = message
            if cmd.attachments:
              replacement["attachments"] = cmd.attachments
            else:
              replacement.pop("attachments", None)
            claim_uploads(chat, cmd.attachments)
          # Same provenance AppendPending gives a row this editor queues.
          if cmd.owner_input:
            replacement.pop("_agent_input", None)
            replacement["_owner_input_at"] = datetime.now(UTC).isoformat()
          else:
            replacement.pop("_owner_input_at", None)
            if (replacement.get("_initiated_by_app_id") is None
                and replacement.get("_browser_grant_id") is None
                and not replacement.get("hidden")
                and not _from_chat_guest(cmd.author)):
              replacement["_agent_input"] = True
          # Owner-typed only when the owner typed both the queued text and the edit.
          owner_typed_messages.restamp_edit(cmd.chat_id, message, replacement, cmd.owner_typed_by)
          chat_authors.stamp(replacement, cmd.author)
          next_pending.append(replacement)
          changed = True
      else:
        next_pending.append(message)
    revision = chat.pending_revision
    if changed:
      revision = _replace_pending(chat, next_pending)
      if replaced is not None:
        # Reads the queue just written, so files the row kept stay claimed.
        release_uploads(chat, [replaced])
      chat.updated_at = datetime.now(UTC)
      if not _commit_or_rollback(db):
        raise _PersistFailed("UpdatePending did not persist")
    return {"updated": updated, "pending": next_pending, "pending_revision": revision}

  def _hold_pending(self, db, cmd: HoldPending) -> dict:
    """Hold owner-typed queued messages; preserve machine-owned carriers.

    A held row stays queued and visible but is never promoted by itself: the
    owner's next send releases it (`PromotePending`). So a Stop neither loses
    what the owner typed nor starts it behind their back. A row an app or a
    browser guest queued, or a visible row an agent queued (`is_owner_typed`
    is false), goes with the Stop, as the work that stops expects.

    A ``hidden`` queued row is never owner speech: it is usually a machine-owned
    carrier (wait/activation result, a peer-message wake, or a secure-input
    answer continuation) with its own idempotent delivery latch, and keeps its
    own delivery semantics here. Two kinds go with a Stop: a queued helper-result
    carrier only transports a result its Delegation row still owes, so stopped
    work stays quiet and the owner's next turn carries the result instead, and
    a retired Goal control is never runnable.
    """
    from app.models import Chat

    chat = db.query(Chat).filter(Chat.id == cmd.chat_id).first()
    if chat is None:
      raise _PersistFailed("HoldPending: chat not found")
    pending = list(chat.pending_messages or [])
    from app.continuations import (
      DELEGATION_RESULT_MESSAGE_KIND,
      helper_answer_question_id,
      is_retired_goal_handoff,
    )

    kept = []
    for message in pending:
      if not isinstance(message, dict):
        continue
      if helper_answer_question_id(message):
        kept.append(message)
      elif message.get("hidden"):
        if (message.get("kind") != DELEGATION_RESULT_MESSAGE_KIND
            and not is_retired_goal_handoff(message)):
          kept.append(message)
      elif is_owner_typed(message) or chat_authors.is_guest(message):
        # A shared chat's guest is a person: their row waits too, but it is
        # never the owner's input (continuations.release_holds).
        kept.append({**message, "held": True})
      # An app's request or a browser guest's message goes with the Stop.
    held = sum(1 for message in kept if message.get("held"))
    if kept != pending:
      _replace_pending(chat, kept)
      if not _commit_or_rollback(db):
        raise _PersistFailed("HoldPending did not persist")
    return {"held": held}

  def _release_held(self, db, cmd: ReleaseHeld) -> dict:
    chat = _active_chat(db, cmd.chat_id)
    if chat is None:
      raise _PersistFailed("ReleaseHeld: chat not found or deleted")
    pending = list(chat.pending_messages or [])
    released = sum(1 for row in pending if isinstance(row, dict) and row.get("held"))
    if released:
      _replace_pending(chat, release_holds(pending, datetime.now(UTC).isoformat()))
      chat_archive.restore_on_accepted_input(chat, cmd.restore_archived, typed=True)
      if not _commit_or_rollback(db):
        raise _PersistFailed("ReleaseHeld did not persist")
    return {"released": released}

  def _replace_transcript(self, db, cmd: ReplaceTranscript) -> bool:
    """Replace the whole `messages` blob (and optional title); commit.

    Replicates `update_chat`'s transcript branch.  Routes through the actor
    so it serializes with streaming snapshots for the same chat.
    """
    from datetime import UTC, datetime

    chat = _active_chat(db, cmd.chat_id)
    if chat is None:
      raise _PersistFailed("ReplaceTranscript: chat not found or deleted")
    if cmd.title is not None:
      chat.title = cmd.title
    if cmd.messages is not None:
      from app.decision_cards import stage_replace_decisions
      # A caller-supplied transcript cannot revive a dropped owner-typed row.
      cmd.messages = owner_typed_messages.keep_only_stored_stamps(
        transcript_rows.iterate(db, chat), cmd.messages)
      # Nor attribute words to anyone (chat_authors).
      cmd.messages = chat_authors.keep_only_stored_authors(
        transcript_rows.iterate(db, chat), cmd.messages)
      stage_replace_decisions(db, chat, cmd.messages, _tail_open_question_id(cmd.messages))
      transcript_rows.replace_all(db, chat, cmd.messages)
      chat.live_assistant = None
      (
        chat.pending_question_id,
        chat.active_assistant_message_id,
      ) = _tail_open_question_state(cmd.messages)
    chat.updated_at = datetime.now(UTC)
    if not _commit_or_rollback(db):
      raise _PersistFailed("ReplaceTranscript did not persist")
    return True

  def _prepare_chat_stop(self, db, cmd: PrepareChatStop):
    from app.goal_plans import presented_goal_rows
    from app.goals import stage_goal_hold
    from app.run_state import latest_run

    chat = _active_chat(db, cmd.chat_id)
    if chat is None:
      return ChatStopPrepared(cancelled_activations=0, run_id=None)
    latest = latest_run(db, chat.id)
    if cmd.actor is not None:
      current = latest
      # While another turn runs, Stop belongs to that turn, not a retained
      # Goal behind it. When idle it addresses the Goal actually presented.
      if current is not None and current.status in models.NONTERMINAL_RUN_STATUSES:
        goal = db.get(models.ChatGoal, current.goal_id) if current.goal_id else None
      else:
        rows = presented_goal_rows(db, chat.id)
        current, goal = rows if rows is not None else (None, None)
      if goal is not None and stage_goal_hold(
        goal, cause="stop", actor=cmd.actor, source_id=cmd.source_id,
        run_id=current.id if current else None, actor_id=cmd.actor_id,
      ):
        _settle_ended_goal_claims(db, goal)
    if latest is not None and latest.status == "running":
      # A server that is killed before this turn settles must not continue it.
      latest.restart_nonce = None
    count = 0 if cmd.keep_activations else _cancel_activation_owners(db, chat)
    if not _commit_or_rollback(db):
      raise _PersistFailed("PrepareChatStop did not persist")
    _publish_goal_runtime_changed(db, cmd.chat_id)
    return ChatStopPrepared(
      cancelled_activations=count, run_id=latest.id if latest else None,
    )

  @staticmethod
  def _close_nonterminal_runs(
    db, chat_id, status, except_token=None, end_reason=None, ending=None,
  ):
    """Mark every superseded nonterminal run for a chat terminal.

    At most one run is current per chat. When a new run takes over or the chat
    goes idle, any OTHER running/parked/resume-pending row is superseded.
    `except_token` keeps the incoming run's own row untouched. `ending` is
    `(run_token, status)` for the one turn that just ended and hands off: that
    exact run closes with its own outcome, in the same pass, while every other
    row takes `status`. Returns True when it changed a row (the caller folds
    the commit in).
    """
    from datetime import UTC, datetime

    from app.models import ChatRun

    ending_token, ending_status = ending or (None, status)
    for terminal in (status, ending_status):
      if terminal not in _TERMINAL_RUN_STATUSES:
        raise _PersistFailed(f"invalid terminal ChatRun status: {terminal!r}")

    # "parked" rows (a provider-limit park, design §2.4) are superseded here
    # too: a fresh StartTurn / PromotePending on a parked chat means the owner
    # resumed it themselves (one-tap Resume, or any new send), so the stale
    # park must be closed — otherwise it would fire a spurious reset notify /
    # auto-resume later. "parked_notified" rows are already resolved and stay
    # untouched.
    q = db.query(ChatRun).filter(
      ChatRun.chat_id == chat_id,
      ChatRun.status.in_(models.NONTERMINAL_RUN_STATUSES),
    )
    if except_token is not None:
      q = q.filter(ChatRun.id != except_token)
    changed = False
    failed_run = None
    for run in q.order_by(ChatRun.started_at.asc(), ChatRun.id.asc()).all():
      is_ending = bool(ending_token) and run.id == ending_token
      run.status = ending_status if is_ending else status
      # The ending run closes `completed` or `failed`: a Stop or park makes
      # drain_and_release return before it promotes anything.
      if run.status == "interrupted" and not is_ending:
        run.end_reason = end_reason
      run.ended_at = datetime.now(UTC)
      run.restart_nonce = None
      changed = True
      if run.status == "failed":
        failed_run = run
    if failed_run is not None:
      from app.chat_failure_activity import mark_failed
      mark_failed(
        db,
        chat_id=chat_id,
        run_id=failed_run.id,
        failed_at=failed_run.ended_at,
      )
    return changed

  def _finish_run(self, db, cmd: FinishRun):
    """Close the exact durable run, or every nonterminal row tokenlessly.

    A tokened finish never mutates a successor: it can close only its own row,
    and releases the in-process owner only when the same token still owns it.
    Tokenless finish is reserved for lifecycle paths (such as deletion) that
    intentionally retire all nonterminal work for the chat.
    """
    from datetime import UTC, datetime

    from app.models import ChatRun

    if cmd.terminal_status not in _TERMINAL_RUN_STATUSES:
      raise _PersistFailed(
        f"invalid terminal ChatRun status: {cmd.terminal_status!r}"
      )
    if cmd.only_if_running and not cmd.run_token:
      raise _PersistFailed("FinishRun only_if_running requires a run token")

    owner = self._run_token_owner.get(cmd.chat_id)
    run = None
    run_changed = False
    # Whether this finish may change state shared with a successor turn.
    touches_chat = True
    if cmd.run_token:
      run = db.query(ChatRun).filter(
        ChatRun.id == cmd.run_token,
        ChatRun.chat_id == cmd.chat_id,
      ).first()
      if cmd.only_if_running:
        can_finish = run is not None and run.status == "running"
        touches_chat = self._run_is_current(db, run, owner, cmd.run_token)
      else:
        can_finish = (
          run is not None and run.status in models.NONTERMINAL_RUN_STATUSES
        )
      if can_finish:
        run.status = cmd.terminal_status
        if cmd.terminal_status == "interrupted":
          run.end_reason = cmd.end_reason
        run.ended_at = datetime.now(UTC)
        run.restart_nonce = None
        run_changed = True
        if cmd.terminal_status == "failed" and touches_chat:
          from app.chat_failure_activity import mark_failed
          mark_failed(
            db,
            chat_id=cmd.chat_id,
            run_id=run.id,
            failed_at=run.ended_at,
          )
    else:
      run_changed = self._close_nonterminal_runs(
        db, cmd.chat_id, cmd.terminal_status, end_reason=cmd.end_reason,
      )
    changed = run_changed
    # A tokened terminal may retire browser ownership only when it actually
    # closed that exact run. Otherwise a delayed FinishRun from predecessor A
    # could erase successor B's question/assistant owner. Tokenless lifecycle
    # cleanup intentionally retires all work, including on a soft-deleted row.
    should_retire_surface = not cmd.run_token or (run_changed and touches_chat)
    if should_retire_surface:
      from app.models import Chat, ProjectWorkClaim
      from app.project_activity import PROJECT_AGENT, append_project_change

      chat = db.query(Chat).filter(Chat.id == cmd.chat_id).first()
      if cmd.terminal_status == "stopped":
        for request in db.query(models.SavedSecureInput).filter(
          models.SavedSecureInput.chat_id == cmd.chat_id,
          models.SavedSecureInput.status.in_(("pending", "consuming")),
        ).all():
          secret = db.get(models.OwnerInputRequest, request.request_id)
          if secret is not None and secret.chat_id == cmd.chat_id:
            # A secret request, which Stop leaves open: a waiting one stays
            # waiting. One whose consumer already claimed execution may have
            # acted, so it is settled with the unknown outcome and never
            # offered again.
            if request.status == "pending":
              continue
            if secret.status == "open":
              from app.owner_input_requests import stage_answered, secure_settlement_record
              from app.saved_secure_inputs import SAFE_OUTCOMES
              outcome = SAFE_OUTCOMES["interrupted"]
              if stage_answered(db, secret, {
                "text": outcome, "status": "interrupted",
              }) and chat is not None:
                # Stop records history in this commit, but schedules no
                # continuation; a late consumer outcome cannot add another.
                transcript_rows.append(db, chat,
                                       secure_settlement_record(secret, request, outcome))
          request.status = "cancelled"
          request.outcome = "Secure input was cancelled."
          changed = True
      preserve_parked_question = bool(
        chat is not None
        and cmd.terminal_status == "interrupted"
        and chat.pending_question_id is not None
      )
      from app.questions import open_continuation_question

      preserve_owner_question = bool(
        chat is not None
        and cmd.terminal_status != "stopped"
        and open_continuation_question(chat, chat.pending_question_id) is not None
      )
      if chat is not None and not preserve_parked_question:
        if not preserve_owner_question:
          # Finalize may have cleared a native card's marker before this
          # terminal transition. Its retained transcript identity still owns
          # cancellation/supersession; ParkRun instead preserves it.
          terminal_question_id = chat.pending_question_id or _tail_open_question_id([
            next((message for _seq, message in transcript_rows.reverse_iter(db, chat)
                  if isinstance(message, dict) and not message.get("hidden")), None)
          ])
          from app.decision_cards import stage_decision_outcome
          if stage_decision_outcome(db, chat, terminal_question_id,
              "cancelled" if cmd.terminal_status == "stopped" else "superseded") is not None:
            changed = True
          if chat.pending_question_id is not None:
            set_pending_question_id(db, chat, None)
            changed = True
        if chat.active_assistant_message_id is not None:
          chat.active_assistant_message_id = None
          changed = True
      # Finalize writes no reply when there is nothing to show (a Stop during a
      # compaction that opened the turn), so nothing else retires the snapshot
      # and it would read as an empty reply.
      live = chat.live_assistant if chat is not None else None
      if (
        isinstance(live, dict)
        and live.get("blocks")
        and not blocks_have_renderable_content(live["blocks"])
        and (not cmd.run_token
             or assistant_message_run_id(live.get("id")) == cmd.run_token)
      ):
        chat.live_assistant = None
        changed = True
      if (
        chat is not None
        and chat.project_id is not None
        and chat.deleted_at is None
        and run_changed
      ):
        # A project chat is itself a visible work surface. Agent completion is
        # durable Recents activity even when no owner message preceded the run,
        # and a project-wide change cursor wakes collaborator workspaces after
        # direct agent filesystem edits that bypass the HTTP file routes.
        chat.activity_at = datetime.now(UTC)
        db.query(ProjectWorkClaim).filter(
          ProjectWorkClaim.project_id == chat.project_id,
          ProjectWorkClaim.actor_key == f"agent:{chat.id}",
        ).delete(synchronize_session=False)
        append_project_change(
          db,
          project_id=chat.project_id,
          kind="agent_run_completed",
          path=None,
          prior_path=None,
          revision=None,
          actor_key=f"agent:{chat.id}",
          display_name=PROJECT_AGENT,
        )
        changed = True
    if (
      should_retire_surface
      and run_changed
      and chat is not None
      and chat.deleted_at is None
      and chat.pending_question_id is None
    ):
      from app.owner_input_requests import stage_turn_end_show
      try:
        # A broken projection must not roll back the terminal run itself.
        # Recovery can retry every revision that remains unshown. A natural
        # end already showed in its own command (`ShowOwnerRequests`), so
        # this finds nothing new; a Stop or a failed start shows here.
        with db.begin_nested():
          shown = stage_turn_end_show(db, chat, run=run,
                                      stopped=cmd.terminal_status == "stopped")
        changed = bool(shown) or changed
      except Exception:
        shown = []
        log.exception("owner requests were not shown at FinishRun chat_id=%s", cmd.chat_id)
    else:
      shown = []
    if changed and not _commit_or_rollback(db):
      raise _PersistFailed("FinishRun did not persist")
    if changed:
      _publish_goal_runtime_changed(db, cmd.chat_id)
    if not cmd.run_token or owner == cmd.run_token:
      self._run_token_owner.pop(cmd.chat_id, None)
    # The requests this close showed the owner for the first time, if any.
    # Callers send no push for them: a Stop is the owner's own action, and a
    # failed start's requests reach the open view through the publish hook.
    return shown or None

  def _recover_wedged_run(self, db, cmd: RecoverWedgedRun):
    """Recover a finished turn without creating a silent transcript gap.

    The exact run must still be latest and own the in-process fence before its
    transcript can change. A stale command may close only its own old row.
    """
    from datetime import UTC, datetime

    from app.models import Chat, ChatRun
    from app.chat_message_identity import assistant_message_run_id

    if cmd.terminal_status not in ("failed", "interrupted"):
      raise _PersistFailed(
        f"invalid RecoverWedgedRun status: {cmd.terminal_status!r}"
      )
    if cmd.parked_until is not None and cmd.terminal_status != "interrupted":
      raise _PersistFailed("parked RecoverWedgedRun cannot be failed")

    owner = self._run_token_owner.get(cmd.chat_id)
    changed = False
    run = db.query(ChatRun).filter(
      ChatRun.id == cmd.run_token,
      ChatRun.chat_id == cmd.chat_id,
    ).first()
    run_is_current = self._run_is_current(db, run, owner, cmd.run_token)
    parks = cmd.parked_until is not None and run_is_current
    if run is not None and run.status == "running":
      if parks:
        run.status = "parked"
        run.parked_until = cmd.parked_until
        run.park_reason = cmd.park_reason
      else:
        run.status = cmd.terminal_status
        if cmd.terminal_status == "interrupted":
          run.end_reason = cmd.end_reason
      run.ended_at = datetime.now(UTC)
      run.restart_nonce = None
      changed = True

    if not run_is_current:
      if changed and not _commit_or_rollback(db):
        raise _PersistFailed("RecoverWedgedRun did not persist stale close")
      return False

    chat = db.query(Chat).filter(Chat.id == cmd.chat_id).first()
    if chat is not None and chat.deleted_at is None:
      if not parks:
        # A parked wait continues by itself; only a real interruption earns
        # the drawer's attention mark.
        from app.chat_failure_activity import mark_failed
        mark_failed(
          db,
          chat_id=cmd.chat_id,
          run_id=cmd.run_token,
          failed_at=run.ended_at,
        )
      # At most two positions change (the live overlay and the recovery
      # row), so read and write only those rows, never the whole history.
      live = copy.deepcopy(chat.live_assistant)
      if (
        isinstance(live, dict)
        and live.get("role") == "assistant"
        and isinstance(live.get("blocks"), list)
        and live["blocks"]
      ):
        live_index = transcript_rows.assistant_index(db, chat, live)
        if live_index >= 0:
          transcript_rows.update_at(db, chat, live_index, live)
        else:
          transcript_rows.append(db, chat, live)

      # Only the transcript tail can be this run's terminal segment. A steer
      # gives the later reply a suffixed ID; looking up the bare run ID would
      # instead find and patch its pre-steer reply. Read the tail by its seq
      # (one bounded row), never an unbounded scan of the possibly
      # multi-megabyte transcript.
      tail_index = transcript_rows.count(db, chat) - 1
      tail_message = (
        transcript_rows.at(db, chat, tail_index) if tail_index >= 0 else None
      )
      recovery_index = -1
      if isinstance(tail_message, dict):
        if (
          tail_message.get("role") == "assistant"
          and (tail_message.get("id") is None or
               assistant_message_run_id(tail_message.get("id")) == cmd.run_token)
        ):
          # A trailing id-less assistant retains rolling-upgrade adoption,
          # but never proves the current run's reply was saved.
          recovery_index = tail_index
      previous = (
        transcript_rows.at(db, chat, recovery_index)
        if recovery_index >= 0 else None
      )
      reply_was_saved = (
        cmd.saved_reply_block is not None
        and not (isinstance(live, dict) and live.get("blocks"))
        and previous is not None
        # Only this run's own row proves its reply was saved: the trailing
        # id-less fallback could be an earlier turn's reply.
        and assistant_message_run_id(previous.get("id")) == cmd.run_token
        and any(block.get("type") == "text" and block.get("content")
                for block in previous.get("blocks") or [])
      )
      note = copy.deepcopy(
        cmd.saved_reply_block if reply_was_saved else cmd.interruption_block
      )
      if not isinstance(note, dict) or note.get("type") != "error":
        raise _PersistFailed("RecoverWedgedRun requires an error block")

      pending = list(chat.pending_messages or [])
      def fresh_recovery_id() -> str:
        candidate = cmd.run_token or f"assistant-{uuid.uuid4().hex}"
        segment = 0
        while True:
          index = transcript_rows.assistant_index(db, chat, {"id": candidate})
          row = transcript_rows.at(db, chat, index) if index >= 0 else None
          # assistant_index may adopt a trailing id-less row; that is not an
          # exact collision with this candidate.
          if row is None or row.get("id") != candidate:
            return candidate
          segment += 1
          candidate = f"{cmd.run_token}:assistant:{segment}"

      if previous is not None:
        blocks = copy.deepcopy(previous.get("blocks") or [])
        finalize_blocks(blocks)
        # Keep unanswered question cards as the terminal affordance.  The
        # recovery note belongs immediately before them and must not compete
        # with a second Resume button.
        open_question_start = len(blocks)
        while open_question_start > 0:
          block = blocks[open_question_start - 1]
          if block.get("type") != "question" or block.get("answers"):
            break
          open_question_start -= 1
        if open_question_start < len(blocks):
          note.pop("resumable", None)
          blocks.insert(open_question_start, note)
        else:
          blocks.append(note)
        recovered = build_assistant_message(blocks)
        recovered["id"] = (
          previous.get("id")
          or fresh_recovery_id()
        )
        recovered["ts"] = (
          previous.get("ts")
          if previous.get("ts") is not None
          else _next_row_ts(db, chat, pending)
        )
        transcript_rows.update_at(db, chat, recovery_index, recovered)
      else:
        recovered = build_assistant_message([note])
        # A pre-steer root or earlier segment may already exist. Give this
        # missing terminal segment a fresh run-scoped identity, never a
        # duplicate of an earlier row that future snapshots could mis-target.
        recovered["id"] = fresh_recovery_id()
        recovered["ts"] = _next_row_ts(db, chat, pending)
        transcript_rows.append(db, chat, recovered)

      chat.live_assistant = None
      pending_question_id, question_owner_id = _tail_open_question_state(
        transcript_rows.history(chat),
      )
      set_pending_question_id(db, chat, pending_question_id)
      chat.active_assistant_message_id = question_owner_id
      changed = True

    if changed and not _commit_or_rollback(db):
      raise _PersistFailed("RecoverWedgedRun did not persist")
    if owner is None or owner == cmd.run_token:
      self._run_token_owner.pop(cmd.chat_id, None)
    return True

  def _park_run(self, db, cmd: ParkRun):
    """Park the current durable run for continuation.

    The exact run must still be latest and own the in-process fence. A stale
    dying run is completed instead, so it cannot resurrect a continuation
    after a successor has taken over.
    """
    from datetime import UTC, datetime

    from app.models import ChatRun

    owner = self._run_token_owner.get(cmd.chat_id)
    owner_is_ours = not (
      cmd.run_token and owner is not None and owner != cmd.run_token
    )
    changed = False
    parked = False
    if cmd.run_token:
      run = (
        db.query(ChatRun).filter(ChatRun.id == cmd.run_token).first()
      )
      # A tokened transition is useful only when the exact running row exists.
      if run is None or run.status != "running":
        return bool(
          run is not None
          and run.status in ("parked", "resume_pending")
          and run.park_reason == (cmd.park_reason or None)
          and (
            run.park_reason != "restart"
            or run.restart_nonce == (cmd.restart_nonce or None)
          )
        )
      run_is_current = owner_is_ours and self._run_is_latest(db, run)
      if cmd.park_reason == "compaction":
        chat = _active_chat(db, cmd.chat_id)
        if (not run_is_current or cmd.compaction is None
            or not self._stage_note_compaction(db, chat, run, cmd.compaction)):
          db.rollback()
          return False
      elif cmd.compaction is not None:
        raise _PersistFailed("Compaction belongs only to its recovery park")
      if run_is_current:
        run.status = "parked"
        run.parked_until = cmd.parked_until
        run.park_reason = (cmd.park_reason or None)
        run.restart_nonce = (
          cmd.restart_nonce if cmd.park_reason == "restart" else None
        )
        parked = True
        # Suppress background selection until the bounded retry check, not an
        # untrusted reported reset that could exclude a provider indefinitely.
        if run.park_reason in ("usage_limit", "rate_limit"):
          from app.provider_availability import mark_provider_limited
          from app.models import Chat as _Chat
          provider = run.provider
          if not provider:
            chat_row = db.get(_Chat, cmd.chat_id)
            provider = chat_row.provider if chat_row else None
          mark_provider_limited(db, provider, run.parked_until, run.park_reason)
      else:
        run.status = "completed"
        run.restart_nonce = None
      run.ended_at = datetime.now(UTC)
      changed = True
    if not owner_is_ours or not parked:
      if changed and not _commit_or_rollback(db):
        raise _PersistFailed("ParkRun did not persist")
      return False
    # A resumable pause preserves an open AskUserQuestion — the answer IS the
    # continuation. Re-derive the durable marker from the transcript being
    # parked so it holds even though the drain's preceding Finalize cleared it
    # (and self-heals a restart that preempted QuestionCommit). Committed with
    # the park so the run status and the marker land together.
    chat = _active_chat(db, cmd.chat_id)
    if chat is not None:
      (
        chat.pending_question_id,
        chat.active_assistant_message_id,
      ) = _tail_open_question_state([
        next((message for _seq, message in transcript_rows.reverse_iter(db, chat)
              if isinstance(message, dict) and not message.get("hidden")), None)
      ])
    if changed and not _commit_or_rollback(db):
      raise _PersistFailed("ParkRun did not persist")
    if owner is None or owner == cmd.run_token:
      self._run_token_owner.pop(cmd.chat_id, None)
    return parked

  def _prepare_restart_intents(
    self, db, cmd: PrepareRestartIntents,
  ) -> list[dict[str, str]]:
    """Carry exact live runs and acknowledged parks into one planned boot."""
    from app.models import Chat, ChatRun

    if not cmd.restart_nonce:
      return []

    accepted: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()
    changed = False
    starting = {
      run.id: run for run in db.query(ChatRun).filter(
        ChatRun.chat_id.in_(cmd.starting_chat_ids),
        ChatRun.status == "running",
      )
    } if cmd.starting_chat_ids else {}
    for item in [*cmd.runs, *(
      {"chat_id": run.chat_id, "run_token": run.id} for run in starting.values()
    )]:
      chat_id = str(item.get("chat_id") or "")
      run_token = str(item.get("run_token") or "")
      key = (chat_id, run_token)
      if not chat_id or not run_token or key in seen:
        continue
      seen.add(key)

      owner = self._run_token_owner.get(chat_id)
      if owner is not None and owner != run_token:
        continue
      run = db.query(ChatRun).filter(
        ChatRun.id == run_token,
        ChatRun.chat_id == chat_id,
        ChatRun.status == "running",
      ).first()
      chat = db.query(Chat).filter(
        Chat.id == chat_id,
        Chat.deleted_at.is_(None),
      ).first()
      if run is None or chat is None or not self._run_is_latest(db, run):
        continue
      if run.restart_nonce != cmd.restart_nonce:
        run.restart_nonce = cmd.restart_nonce
        changed = True
      live = chat.live_assistant or {}
      if (
        run_token in starting and run.provider_execution_admitted
        and live.get("id") == run_token and not live.get("blocks")
      ):
        run.provider_execution_admitted = False
        run.admitted_wait_results_json = []
        run.admitted_dependency_results_json = []
        run.peer_message_delivery_pending = False
        changed = True
      accepted.append({"chat_id": chat_id, "run_token": run_token})

    # A second planned boot can happen before every park from the first has
    # resumed. Carry only parks authorized by this boot's trusted nonce;
    # never adopt an old crash, superseded turn, or a different kind of park.
    if cmd.previous_restart_nonce:
      parks = db.query(ChatRun).join(Chat, Chat.id == ChatRun.chat_id).filter(
        ChatRun.status.in_(("parked", "resume_pending")),
        ChatRun.park_reason == "restart",
        ChatRun.restart_nonce.in_((cmd.previous_restart_nonce, cmd.restart_nonce)),
        Chat.deleted_at.is_(None),
      ).all()
      for run in parks:
        key = (run.chat_id, run.id)
        owner = self._run_token_owner.get(run.chat_id)
        if (key in seen or (owner is not None and owner != run.id)
            or not self._run_is_latest(db, run)):
          continue
        if run.restart_nonce != cmd.restart_nonce:
          run.restart_nonce = cmd.restart_nonce
          changed = True
        accepted.append({"chat_id": run.chat_id, "run_token": run.id})

    if changed and not _commit_or_rollback(db):
      raise _PersistFailed("PrepareRestartIntents did not persist")
    return accepted

  def _resolve_park(self, db, cmd: ResolvePark):
    """Resolve a parked/pending row without continuing; idempotent."""
    from datetime import UTC, datetime

    from app.models import ChatRun

    run = db.query(ChatRun).filter(ChatRun.id == cmd.run_token).first()
    if run is None or run.status not in ("parked", "resume_pending"):
      return False
    if not self._run_is_latest(db, run):
      # A newer run already superseded this park. Retire the stale signal but
      # report False so the sweep neither notifies nor claims it resolved.
      run.status = "completed"
      run.restart_nonce = None
      if run.ended_at is None:
        run.ended_at = datetime.now(UTC)
      if not _commit_or_rollback(db):
        raise _PersistFailed("ResolvePark stale-run retire did not persist")
      return False
    # A planned restart with automatic continuation disabled (or cancelled by
    # a later policy/ownership check) is an ordinary manual interruption, not a
    # provider park that was notified. Keep the historical run outcome honest.
    run.status = (
      "interrupted" if run.park_reason == "restart" else "parked_notified"
    )
    if run.park_reason == "restart":
      run.end_reason = "restart_drain"
      run.restart_nonce = None
      _mark_restart_pause_manual(_active_chat(db, run.chat_id))
    if run.ended_at is None:
      run.ended_at = datetime.now(UTC)
    if not _commit_or_rollback(db):
      raise _PersistFailed("ResolvePark did not persist")
    return True

  def _postpone_resource_park(self, db, cmd: PostponeResourcePark):
    """Push a resource park's due time later; True when it moved."""
    from app.models import RESOURCE_PARK_REASONS, ChatRun

    run = db.query(ChatRun).filter(
      ChatRun.id == cmd.run_token,
      ChatRun.chat_id == cmd.chat_id,
    ).first()
    if (
      run is None
      or run.status not in ("parked", "resume_pending")
      or run.park_reason not in RESOURCE_PARK_REASONS
      or not self._run_is_latest(db, run)
    ):
      return False
    run.parked_until = cmd.parked_until
    card_changed = cmd.message is not None and self._refresh_waiting_card(
      db, cmd, run.park_reason,
    )
    if not _commit_or_rollback(db):
      raise _PersistFailed("PostponeResourcePark did not persist")
    if card_changed:
      from app.chat_waits import _broadcast_changed
      _broadcast_changed(cmd.chat_id)
    return True

  def _refresh_waiting_card(self, db, cmd: PostponeResourcePark, resource: str) -> bool:
    """Save the check's answer on the run's own waiting card; True if it changed."""
    from app.chat_message_identity import assistant_message_run_id

    chat = _active_chat(db, cmd.chat_id)
    # The chat's newest reply, not its last row: added context can follow it.
    message = copy.deepcopy(transcript_rows.last_assistant(db, chat)) if chat is not None else None
    if (
      not isinstance(message, dict)
      or assistant_message_run_id(message.get("id")) != cmd.run_token
    ):
      return False
    card = next((
      block for block in reversed(message.get("blocks") or [])
      if block.get("type") == "error" and (block.get("pause") or {}).get("kind") == resource
    ), None)
    if card is None or card["pause"].get("can_continue", True) == cmd.can_continue:
      return False
    card["message"] = cmd.message
    # As every card is saved (chat_event_sink._pause_note): only a refusal is written.
    card["pause"].pop("can_continue", None)
    if not cmd.can_continue:
      card["pause"]["can_continue"] = False
    transcript_rows.update_at(db, chat, transcript_rows.assistant_index(db, chat, message), message)
    return True

  def _prepare_auto_resume(self, db, cmd: PrepareAutoResume):
    """Keep auto-resume retryable with one best-effort notify attempt."""
    from datetime import UTC, datetime

    from app.models import ChatRun

    run = db.query(ChatRun).filter(ChatRun.id == cmd.run_token).first()
    if run is None or run.status not in (
      "parked", "resume_pending", "parked_notified",
    ):
      return {"active": False, "notify": False}
    if not self._run_is_latest(db, run):
      run.status = "completed"
      run.restart_nonce = None
      if run.ended_at is None:
        run.ended_at = datetime.now(UTC)
      if not _commit_or_rollback(db):
        raise _PersistFailed(
          "PrepareAutoResume stale-run retire did not persist"
        )
      return {"active": False, "notify": False}
    if run.status == "resume_pending":
      return {"active": True, "notify": False}
    run.status = "resume_pending"
    if not _commit_or_rollback(db):
      raise _PersistFailed("PrepareAutoResume did not persist")
    return {"active": True, "notify": True}

  @staticmethod
  def _run_is_latest(db, run) -> bool:
    from app.run_state import run_is_latest
    return run_is_latest(db, run)

  def _run_superseded(self, db, chat_id: str, run_token: str) -> bool:
    """True when a newer run owns ``chat_id``: every run-tied save asks this.

    A save can reach the writer after a newer run started, or even finished
    (a stopped turn's teardown still preparing it when the owner sent again).
    The in-process owner names a run only while it is in flight, so the
    durable run order decides too. An empty token is not run-tied.
    """
    if not run_token:
      return False
    owner = self._run_token_owner.get(chat_id)
    if owner is not None and owner != run_token:
      return True
    run = db.get(models.ChatRun, run_token)
    return bool(
      run is not None and run.chat_id == chat_id
      and not self._run_is_latest(db, run)
    )

  _REPLY_ORIGIN_LIMIT = 512

  def _remember_reply_origin(
    self, chat_id: str, reply_id: str | None, rows: list[dict],
  ) -> None:
    """Record the owner row a reply segment follows (see `_reply_origins`)."""
    anchor = cid_of(rows[-1]) if rows else None
    if not reply_id or anchor is None:
      return
    origins = self._reply_origins
    origins.pop((chat_id, reply_id), None)
    origins[(chat_id, reply_id)] = anchor
    while len(origins) > self._REPLY_ORIGIN_LIMIT:
      origins.pop(next(iter(origins)))

  def _run_is_current(self, db, run, owner, run_token: str) -> bool:
    """True while ``run`` is still running, latest, and not fenced by another
    run's in-process owner token."""
    return bool(
      run is not None
      and run.status == "running"
      and not (run_token and owner is not None and owner != run_token)
      and self._run_is_latest(db, run)
    )

  @staticmethod
  def _commit_snapshot(db, snapshot: dict):
    """Record one snapshot through the test recording stub.

    The mechanics tests in `test_chat_writer.py` drive the actor with a
    `_RecordingSession` (no real DB) to assert ordering / coalescing /
    fencing: `_test_payload` (FIFO test) records the bare payload, anything
    else the full snapshot.  Real DB writes go through the per-command
    dispatch methods above; this stays only as the DB-free test seam.
    """
    if "_test_payload" in snapshot:
      db.commit_test(snapshot["_test_payload"])
    else:
      db.record_commit(snapshot)
    return True

  def _go_fatal(self) -> None:
    """Mark the actor fatal, wake an idle consumer, and fail every queued ack.

    Holding the lock across set-fatal + drain serializes with `submit`,
    which checks `_fatal` and enqueues under the same lock.  So a
    concurrent `submit` either (a) sees `_fatal=True` and fails its ack
    inline without enqueuing, or (b) finished its enqueue first, in which
    case the drain below catches that command.  Either way no awaiter is
    stranded.  Snapshot markers carry no ack (their `PersistTranscript`'s
    ack is the submitter's, already failed by submit or by being in
    `_pending`), so failing them is a harmless no-op.  Also fail any
    pending coalesced snapshots so their acks don't hang.

    A caller outside the consumer thread must also wake a consumer blocked
    in `Queue.get()`. Enqueue one private `DrainAndStop` AFTER the drain so
    it cannot be removed by a concurrent `stop()`/fatal race and no command
    can queue behind it once `_fatal` is set. Fatal paths running on the
    consumer itself return directly from `_run`, so they need no marker.

    Ack resolution is hoisted OUT of both locks: the queue is fully drained
    (and `_pending` snapshotted) under the lock — preserving the
    set-fatal-then-drain race contract above — but every `_safe_set_*` runs
    after the `with` block, so a synchronous `add_done_callback` re-entering
    `submit()`/`stop()` can't deadlock on `_fatal_lock`/`_pending_lock`.
    """
    dead = RuntimeError("chat writer is dead")
    drained: list[Future | None] = []
    with self._fatal_lock:
      self._fatal = True
      while True:
        try:
          cmd = self._q.get_nowait()
        except queue.Empty:
          break
        drained.append(cmd.ack)
      if (
        self._thread is not None
        and threading.current_thread() is not self._thread
      ):
        self._q.put(DrainAndStop())
    with self._pending_lock:
      pending = list(self._pending.values())
      self._pending.clear()
      self._outstanding.clear()
    # Locks released — resolve every collected ack now.
    for ack in drained:
      _safe_set_exception(ack, dead)
    for snap in pending:
      _safe_set_exception(snap.ack, dead)
    # Belt-and-suspenders: if a popped-but-uncommitted snapshot's ack is
    # still in flight (it's no longer in `_pending`, so the loop above
    # missed it), fail it too.  Already-resolved acks are a no-op.
    _safe_set_exception(self._inflight_ack, dead)
    self._inflight_ack = None


# -- ack guards (double-set + cancellation-race safe) --------------------
# The `done()` check + `set_*` is NOT atomic: a concurrent cancellation
# (a caller's `asyncio.wrap_future` future being cancelled) can land between
# the two and make `set_*` raise `InvalidStateError`.  These guards run on
# producer paths mid-enqueue too, so an unguarded raise would abort an
# unrelated submission.  Treat an already-done/cancelled future as a no-op.
def _safe_set_result(ack: Future | None, value) -> None:
  if ack is None or ack.done():
    return
  try:
    ack.set_result(value)
  except InvalidStateError:
    pass


def _safe_set_exception(ack: Future | None, exc: BaseException | None) -> None:
  if ack is None or ack.done():
    return
  try:
    ack.set_exception(exc or RuntimeError("chat writer failed"))
  except InvalidStateError:
    pass


# -- per-turn run identity ------------------------------------------------
# One token is allocated per TURN (initial send and each continuation get
# their own), centrally — outside the per-turn sink — so run identity has a
# single source rather than being derived from sink/chat state. The token is
# an OPAQUE string with no semantics callers may lean on; it IS the durable
# `chat_runs.id` (077 Step 3).
#
# It MUST be unique across process RESTARTS, not merely within one process.
# A process-local monotonic counter resets to 1 on every boot, and terminal
# `chat_runs` rows live forever (reconciliation only flips them, never
# deletes), so the first post-restart turn would reissue `rt-1` and collide
# with a surviving row on the `chat_runs.id` PRIMARY KEY — a UNIQUE-constraint
# IntegrityError that fails the turn. A random 128-bit token can't collide
# (within a process or across restarts), needs no DB-seeded high-water mark,
# and `secrets.token_hex` is itself thread-safe, so no lock is required.


def alloc_run_token() -> str:
  """Allocate a process-unique, restart-stable run token.

  Returns an opaque `"rt-<random hex>"` string — callers must treat it as an
  identity tag, not a number (nothing relies on ordering or the integer form).
  It is the durable `chat_runs.id`, so it is random rather than a per-process
  counter that would reissue PKs after a restart and collide with surviving
  terminal rows.
  """
  return f"rt-{secrets.token_hex(16)}"


class _PersistFailed(Exception):
  """A must-persist command's write did not land (no row, no block, or a
  dropped commit).  Raised inside `_dispatch` so the consumer's generic
  `except Exception` fails that command's ack — the awaiting caller then
  declines to broadcast / resolve, per the design's failure semantics —
  without poisoning the actor.  Distinct from `SQLAlchemyError`, so it
  does NOT trigger a session recreate (the session is fine; the write was
  legitimately impossible)."""


class CommitDropped(_PersistFailed):
  """The command's whole transaction was rolled back by a transient database
  error (normally SQLite's busy timeout behind another writer's lock).

  Unlike an ack timeout this is definitive: nothing from the command landed,
  so the caller may submit the same command again as though it were simply
  late. Raised only where the rollback covers every change the command made.
  """


def _commit_or_drop(db, failure_message: str) -> None:
  """Commit, or raise `CommitDropped` after rolling the whole command back."""
  if not _commit_or_rollback(db):
    raise CommitDropped(failure_message)


class _SelectedResultUnavailable(_PersistFailed):
  """A selected result changed before provider entry; reselect the prompt."""


# -- chat-transcript persistence helpers ---------------------------------
# Transcript rows and the Chat pending queue share the actor transaction.
# These helpers live here so the writer actor can call them
# on its own thread without importing back into `chat.py` (which imports
# `alloc_run_token` from this module — the reverse import would cycle).
# `chat.py` re-imports the few it still needs BACK from here, so the
# dependency runs one way (chat.py -> chat_writer).


def cid_of(msg: dict) -> str | None:
  """The stable identity of a user message.

  A `cid` is the canonical identity — React key, DOM pin target, queue cancel
  key, steer dedup key. Current clients mint it (see schemas.SendMessage.cid),
  and the server stamps one when a caller omits it. Card-221 backfilled older
  rows, but a pre-migration or interrupted-migration row can still be observed;
  for that legacy-only case derive the same `legacy-<ts>` identity the
  migration writes. New writes never rely on this fallback. `ts` remains
  display/ordering metadata for current rows.
  """
  if not isinstance(msg, dict):
    return None
  explicit = msg.get("cid")
  if explicit:
    return explicit
  if msg.get("role") == "user" and msg.get("ts") is not None:
    return f"legacy-{msg['ts']}"
  return None


def ensure_user_cid(msg: dict) -> str | None:
  """Stamp and return a durable identity before a user row is persisted.

  Browser clients normally supply their compose-time cid. API and internal
  callers are allowed to omit it, so the single-writer boundary also enforces
  the invariant instead of trusting every producer to remember. The minted id
  is opaque, carries no authority, and stays unchanged across queue, promote,
  transcript, SSE echo, cancel, and fast-forward paths.
  """
  if not isinstance(msg, dict) or msg.get("role") != "user":
    return None
  existing = msg.get("cid")
  if existing:
    return existing
  cid = f"server-{secrets.token_urlsafe(18)}"
  msg["cid"] = cid
  return cid


@dataclass
class _MigrationPlan:
  """The computed forward-migration for one chat's two JSON blobs (card-221).

  Pure data: `new_messages` / `new_pending` are the rewritten blobs, `stashes`
  the `(tool_use_id, full_text)` rows to insert into `tool_outputs`, and the
  counters + `unfixable` list feed the run summary. `changed` is False for an
  already-migrated (or only-unfixable) chat so the actor can skip the write.
  """

  new_messages: list
  new_pending: list
  stashes: list  # list[tuple[str, str]]
  thinking_stashes: list  # list[tuple[str, str, int, bool]]
  backfilled: int
  extracted: int
  thinking_extracted: int
  bytes_moved: int
  unfixable: list  # list[dict]
  changed: bool


def _collect_existing_tool_ids(*blob_lists) -> set[str]:
  """Every `tool_use_id` already present on any tool block across the blobs.

  Seeds the mint's uniqueness set so a synthetic `legacy-<ts>-<i>` id can never
  collide with a real (runner-assigned) id already keying a `tool_outputs` row.
  """
  ids: set[str] = set()
  for blob in blob_lists:
    for m in blob:
      if not isinstance(m, dict):
        continue
      for blk in m.get("blocks") or []:
        if isinstance(blk, dict) and blk.get("tool_use_id"):
          ids.add(blk["tool_use_id"])
  return ids


def _collect_existing_thinking_ids(*blob_lists) -> set[str]:
  ids: set[str] = set()
  for blob in blob_lists:
    for message in blob:
      if not isinstance(message, dict):
        continue
      for block in message.get("blocks") or []:
        if isinstance(block, dict) and block.get("thinking_id"):
          ids.add(block["thinking_id"])
  return ids


def _mint_unique_tool_id(base: str, used: set[str]) -> str:
  """`base`, or `base-2`/`base-3`/… — the first not already in `used`.

  Guarantees uniqueness within the chat even for ts-less blocks (whose base
  discriminates on message index, not ts) or a base that collides with a real
  id. Records the winner in `used` so the next mint sees it.
  """
  candidate = base
  suffix = 2
  while candidate in used:
    candidate = f"{base}-{suffix}"
    suffix += 1
  used.add(candidate)
  return candidate


def _backfill_cids(msg_list: list, unfixable: list) -> int:
  """B2: stamp `cid = legacy-<ts>` on every user row lacking one, in place.

  Mirrors `cid_of` exactly: a row with a truthy `cid` is left alone (already
  identified); a row with no cid but a `ts` (0 counts — `ts is not None`) gets
  `legacy-<ts>`; a row with neither is UNFIXABLE (recorded, never guessed).
  Returns the count backfilled.
  """
  backfilled = 0
  for idx, m in enumerate(msg_list):
    if not isinstance(m, dict) or m.get("role") != "user":
      continue
    if m.get("cid"):
      continue
    ts = m.get("ts")
    if ts is not None:
      m["cid"] = f"legacy-{ts}"
      backfilled += 1
    else:
      unfixable.append({"kind": "user_no_cid_no_ts", "index": idx})
  return backfilled


def _extract_tool_outputs(
  msg_list: list, used_ids: set[str],
) -> tuple[int, int, list]:
  """B1: extract fat inline tool outputs into stashes + rewrite blocks in place.

  A block qualifies when its `output` is a string over
  `TOOL_OUTPUT_INLINE_THRESHOLD`, it is NOT already reduced
  (`output_truncated`), and it carries NO `tool_use_id` (a tagged block was
  already stashed by the live funnel). The rewrite mirrors the live funnel's
  `_reduce_tool_output` exactly — bounded excerpt via `excerpt_tool_output`,
  plus `output_truncated`, `output_full_len`, `output_exit_code` (only when
  non-None), and the minted `tool_use_id` (this is what makes the block fetch
  its full text via the by-id endpoint). Returns
  `(extracted, bytes_moved, stashes)`.
  """
  extracted = 0
  bytes_moved = 0
  stashes: list = []
  for mi, m in enumerate(msg_list):
    if not isinstance(m, dict):
      continue
    blocks = m.get("blocks")
    if not isinstance(blocks, list):
      continue
    ts = m.get("ts")
    for i, blk in enumerate(blocks):
      if not isinstance(blk, dict) or blk.get("type") != "tool":
        continue
      if blk.get("output_truncated") or blk.get("tool_use_id"):
        continue
      output = blk.get("output")
      if (not isinstance(output, str)
          or len(output) <= TOOL_OUTPUT_INLINE_THRESHOLD):
        continue
      base = f"legacy-{ts}-{i}" if ts is not None else f"legacy-m{mi}-{i}"
      tool_use_id = _mint_unique_tool_id(base, used_ids)
      excerpt, full_len, exit_code = excerpt_tool_output(output)
      blk["output"] = excerpt
      blk["output_truncated"] = True
      blk["output_full_len"] = full_len
      if exit_code is not None:
        blk["output_exit_code"] = exit_code
      blk["tool_use_id"] = tool_use_id
      stashes.append((tool_use_id, output))
      extracted += 1
      bytes_moved += full_len
  return extracted, bytes_moved, stashes


def _extract_thinking_traces(
  msg_list: list, used_ids: set[str],
) -> tuple[int, int, list]:
  """Move large legacy adjacent reasoning runs into ``thinking_traces``.

  Old transcripts may contain fragmented adjacent blocks from provider
  bookkeeping. The frontend historically concatenated those verbatim and
  summed durations, so migration applies that exact repair before deciding
  whether the run crosses the threshold. Small runs stay byte-for-byte intact.
  """
  from app.events import THINKING_INLINE_THRESHOLD

  extracted = 0
  bytes_moved = 0
  stashes = []
  for mi, message in enumerate(msg_list):
    if not isinstance(message, dict) or not isinstance(message.get("blocks"), list):
      continue
    blocks = message["blocks"]
    rewritten = []
    i = 0
    while i < len(blocks):
      block = blocks[i]
      if (
        not isinstance(block, dict)
        or block.get("type") != "thinking"
        or block.get("thinking_id")
        or block.get("thinking_deferred")
      ):
        rewritten.append(block)
        i += 1
        continue
      run = [block]
      j = i + 1
      while j < len(blocks):
        nxt = blocks[j]
        if (
          not isinstance(nxt, dict)
          or nxt.get("type") != "thinking"
          or nxt.get("thinking_id")
          or nxt.get("thinking_deferred")
        ):
          break
        run.append(nxt)
        j += 1
      content = "".join(str(part.get("content") or "") for part in run)
      if len(content) <= THINKING_INLINE_THRESHOLD:
        rewritten.extend(run)
        i = j
        continue
      ts = message.get("ts")
      base = (
        f"legacy-thinking-{ts}-{i}"
        if ts is not None else f"legacy-thinking-m{mi}-{i}"
      )
      thinking_id = _mint_unique_tool_id(base, used_ids)
      duration = sum(int(part.get("duration_ms") or 0) for part in run)
      revision = len(content)
      rewritten.append({
        "type": "thinking",
        "thinking_id": thinking_id,
        "thinking_deferred": True,
        "thinking_revision": revision,
        "thinking_complete": True,
        "duration_ms": duration,
      })
      stashes.append((thinking_id, content, revision, True))
      extracted += 1
      bytes_moved += revision
      i = j
    message["blocks"] = rewritten
  return extracted, bytes_moved, stashes


def plan_chat_migration(messages: list, pending_messages: list) -> _MigrationPlan:
  """Compute the forward-migration for one chat (card-221 B1+B2), purely.

  Deep-copies the inputs, so it never mutates the caller's lists and is safe to
  call on a dry-run. Idempotent: an already-migrated chat plans no changes
  (`changed == False`). The actor handler applies the plan under a CAS guard;
  tests exercise this planner directly, no DB needed.
  """
  new_messages = copy.deepcopy(messages) if messages else []
  new_pending = copy.deepcopy(pending_messages) if pending_messages else []
  unfixable: list = []
  backfilled = _backfill_cids(new_messages, unfixable)
  backfilled += _backfill_cids(new_pending, unfixable)
  # Seed the mint's collision set with every real id already in the chat.
  used_ids = _collect_existing_tool_ids(new_messages, new_pending)
  extracted, bytes_moved, stashes = _extract_tool_outputs(new_messages, used_ids)
  # pending_messages hold queued USER rows (no blocks) in practice; scan anyway
  # so a stray tool block there is not silently stranded fat.
  p_extracted, p_bytes, p_stashes = _extract_tool_outputs(new_pending, used_ids)
  extracted += p_extracted
  bytes_moved += p_bytes
  stashes.extend(p_stashes)
  used_thinking_ids = _collect_existing_thinking_ids(new_messages, new_pending)
  thinking_extracted, thinking_bytes, thinking_stashes = (
    _extract_thinking_traces(new_messages, used_thinking_ids)
  )
  p_thinking_extracted, p_thinking_bytes, p_thinking_stashes = (
    _extract_thinking_traces(new_pending, used_thinking_ids)
  )
  thinking_extracted += p_thinking_extracted
  thinking_bytes += p_thinking_bytes
  thinking_stashes.extend(p_thinking_stashes)
  bytes_moved += thinking_bytes
  return _MigrationPlan(
    new_messages=new_messages,
    new_pending=new_pending,
    stashes=stashes,
    thinking_stashes=thinking_stashes,
    backfilled=backfilled,
    extracted=extracted,
    thinking_extracted=thinking_extracted,
    bytes_moved=bytes_moved,
    unfixable=unfixable,
    changed=bool(backfilled or extracted or thinking_extracted),
  )


def _ensure_unique_ts(new_msg: dict, others: list) -> None:
  """Bump `new_msg['ts']` so it's strictly greater than every ts in `others`.

  DEMOTED: `ts` is display/ordering metadata only — message identity is now
  `cid` (React keys, DELETE-by-cid, steer dedup all key on it). This bump no
  longer serves identity; it keeps the display `ts` strictly monotonic within
  a chat so the timestamp tooltip stays sane and the ts-ordered transcript
  batch inserts (`insertMessageBatchByTs`, `appendMessageBatch` seenTs) sort
  deterministically. Callers pass the union of pending + persisted messages so
  a queued ts stays past every persisted/assistant ts once it promotes.
  """
  if not others:
    return
  max_ts = max((m.get("ts", 0) for m in others), default=0)
  if new_msg.get("ts", 0) <= max_ts:
    new_msg["ts"] = max_ts + 1


def _from_chat_guest(author: dict | None) -> bool:
  """Whether the route found this send to be a shared chat's guest: a person,
  so never an agent's row, yet never the owner's input (chat_authors)."""
  return isinstance(author, dict) and author.get("role") == "guest"


def _stamp_sender(message: dict, cmd: StartTurn | AppendPending) -> None:
  """Mark a shared browser's row and an agent's row, replacing any mark the
  message itself carried: only the authenticated route says who sent it.

  An agent's row is a visible one that neither the owner, an app, a browser
  guest nor a shared chat's guest sent. While queued, Stop drops it and it
  never releases the owner's held rows; saved, it keeps the mark, so a shared
  chat never shows its words as the owner's."""
  message.pop("_browser_grant_id", None)
  message.pop("_agent_input", None)
  if cmd.browser_grant_id is not None:
    message["_browser_grant_id"] = cmd.browser_grant_id
  elif (not cmd.owner_input and cmd.initiated_by_app_id is None
        and not message.get("hidden") and not _from_chat_guest(cmd.author)):
    message["_agent_input"] = True


def _combine_pending_messages(pending: list[dict]) -> dict:
  """Return the provider-facing user message for pending follow-ups.

  The visible transcript stores queued follow-ups as separate user rows. The
  provider still receives one continuation prompt for the promoted turn, so
  this helper builds that agent-facing combined text and merged attachment /
  viewport metadata. The first pending message owns the promoted turn's
  timestamp so the
  `queued_turn_starting` SSE event can still identify the same anchor the
  client already knows about. Content is joined in send order; attachments
  are de-duplicated while preserving first occurrence.
  """
  if not pending:
    raise _PersistFailed("PromotePending: no pending messages to combine")
  first = dict(pending[0])
  contents = []
  attachments = []
  seen_attachments = set()
  for msg in pending:
    content = msg.get("content", "")
    if content:
      if not isinstance(content, str):
        raise _PersistFailed("PromotePending: malformed queue content")
      # Each person's row keeps its own sender envelope in the batch.
      contents.append(chat_authors.for_agent(msg))
    for att in msg.get("attachments") or []:
      key = (
        att.get("name") or att.get("filename") or "",
        att.get("url") or att.get("path") or "",
        att.get("size") or 0,
        att.get("mime_type") or att.get("type") or "",
      )
      if key in seen_attachments:
        continue
      seen_attachments.add(key)
      attachments.append(att)
  combined = {
    **first,
    "role": "user",
    "content": "\n".join(contents),
    # Commands are read from the owner's own words, never from envelopes or
    # a guest's rows (chat_authors.command_text). Private: never stored.
    chat_authors.COMMAND_TEXT: "\n".join(
      msg["content"] for msg in pending
      if isinstance(msg.get("content"), str) and msg.get("content")
      and not chat_authors.is_guest(msg)
    ),
    "ts": first.get("ts"),
    "_consumed_cids": [
      cid_of(msg) for msg in pending if cid_of(msg) is not None
    ],
  }
  # Queue rows remain separate in the visible transcript, but the provider
  # receives one coalesced message. Preserve a controller continuation's
  # semantics even when ordinary owner follow-ups precede it: otherwise the
  # resumed physical run silently mints a new logical root and drops an
  # unfinished Goal merely because the owner added useful context while the
  # provider was parked.
  from app.continuations import is_continuation_message
  # A guest's row is never a controller continuation (guest_requests).
  continuation = next(
    (msg for msg in reversed(pending)
     if is_continuation_message(msg) and not chat_authors.is_guest(msg)),
    None,
  )
  if continuation is not None:
    combined["kind"] = "continuation"
    combined["continuation_reason"] = (
      continuation.get("continuation_reason") or "automatic recovery"
    )
  if attachments:
    combined["attachments"] = attachments
  else:
    combined.pop("attachments", None)
  for key in ("timezone", "viewport"):
    for msg in reversed(pending):
      if msg.get(key) is not None:
        combined[key] = msg.get(key)
        break
  return combined


def _pending_messages_for_transcript(
  pending: list[dict],
  existing: list[dict],
) -> list[dict]:
  """Return separate visible transcript rows for promoted pending messages."""
  stored: list[dict] = []
  used = list(existing)
  for pending_msg in pending:
    msg = dict(pending_msg)
    msg["role"] = "user"
    msg.pop("queued", None)
    msg.pop("serverTs", None)
    msg.pop("position", None)
    msg.pop("_initiated_by_app_id", None)
    # Queue rows written before 2026-09-27 may still carry this retired
    # owner-steer marker; strip it so it never reaches the transcript.
    msg.pop("_owner_authored", None)
    msg.pop("_owner_input_at", None)
    msg.pop("held", None)
    # Preserve an explicit cid, or stamp the legacy fallback before changing
    # ts so queue identity stays byte-identical across promotion.
    msg["cid"] = cid_of(msg)
    ensure_user_cid(msg)
    _ensure_unique_ts(msg, used)
    used.append(msg)
    stored.append(msg)
  _stamp_provider_batch(stored)
  return stored


def _stage_attempt_claims_and_waits(db, run, root_id: str) -> None:
  """Bring what a turn began outside any Goal into the one it now works for.

  Raises ValueError when a claim changed meanwhile; the caller rolls back.
  """
  # First attachment owns this attempt's claims whether the Goal is new
  # or retained. Replacing a prior Goal still needs explicit claim refresh.
  from app.agent_work_claims import stage_adopt_pre_goal_claims
  stage_adopt_pre_goal_claims(db, run)
  # Bind the same attempt's live ordinary Waits too: native progress and
  # later result admission must agree on one saved ownership snapshot.
  # Card-owned activation and already-disposed history keep their identity.
  from app.chat_waits import _FIRED_UNDELIVERED
  db.query(models.ChatWait).filter(
    models.ChatWait.chat_id == run.chat_id,
    models.ChatWait.created_by_run_id == run.id,
    models.ChatWait.root_run_id == root_id,
    models.ChatWait.goal_id.is_(None),
    models.ChatWait.kind != "platform_activation",
    models.ChatWait.linked_question_id.is_(None),
    models.ChatWait.result_disposition.is_(None),
    models.ChatWait.resume_delivered_at.is_(None),
    (models.ChatWait.status == "armed") | _FIRED_UNDELIVERED,
  ).update({models.ChatWait.goal_id: run.goal_id}, synchronize_session=False)


def _stage_attempt_helpers(db, run, root_id: str) -> None:
  # Helpers born in this physical attempt are already part of its work.
  # Preserve the original same-turn adoption, including settled children;
  # explicit task adoption additionally covers earlier attempts.
  frontier = [run.chat_id]
  first = True
  while frontier:
    rows = db.query(models.Delegation).filter(
      models.Delegation.parent_chat_id.in_(frontier),
      models.Delegation.goal_id.is_(None),
      models.Delegation.app_id.is_(None),
      models.Delegation.source_work_id.is_(None),
      *((models.Delegation.parent_root_run_id == root_id,
         models.Delegation.created_at >= run.started_at) if first else ()),
    ).all()
    for row in rows:
      row.goal_id = run.goal_id
    frontier = [row.child_chat_id for row in rows]
    first = False


def _stage_joined_answers(db, chat_id: str, stored: list[dict]) -> bool:
  """Hand the owner's answers in these rows to the running turn; whether it
  took on the Goal they resume."""
  from app.continuations import is_owner_answer
  from app.decision_cards import fence_owner
  from app.owner_input_requests import goal_joined_answers_resume, stage_answers_joined
  from app.run_state import latest_run

  answers = [row for row in stored if is_owner_answer(row)]
  run = latest_run(db, chat_id) if answers else None
  if run is None or run.status != "running":
    return False
  attached = False
  for message in answers:
    joins, goal = goal_joined_answers_resume(db, run, message)
    if not joins:
      # The turn took on another Goal since: the asking Goal is still told.
      continue
    if goal is not None:
      fence_owner(db)
      try:
        with db.begin_nested():
          run.goal_id, run.goal_objective = goal.id, goal.objective
          root_id = run.root_run_id or run.id
          _stage_attempt_claims_and_waits(db, run, root_id)
          _stage_attempt_helpers(db, run, root_id)
        attached = True
      except ValueError:
        # The turn has the answers but not their Goal: left unmarked, so the
        # Goal's next turn is still told of them.
        log.warning("answers joined a turn that could not take their Goal chat_id=%s", chat_id)
        continue
    stage_answers_joined(db, run, message)
  return attached


def _stamp_past_owner_requests(db, chat_id: str, msg: dict, owner_input: bool) -> None:
  """Record on an owner message, as it is accepted, that the owner was shown
  an open request: the owner wrote instead of answering it.

  Decided here because the writer orders this append against the turn end
  that shows requests; a message queued before any request was shown never
  chose not to answer it. An answer is a hidden continuation, never stamped.
  The transcript row keeps the stamp (promotion stores it), so the turn it
  starts and a steer of it read the same fact
  (`owner_input_requests.owner_wrote_past_open_card`).
  """
  msg.pop("_past_request_card", None)
  if not owner_input or msg.get("hidden"):
    return
  from app.owner_input_requests import owner_waiting
  if owner_waiting(db, chat_id):
    msg["_past_request_card"] = True


def _stage_owner_answers(db, chat, cmd: AppendPending, new_msg: dict) -> bool:
  """Record the owner's answers to open requests on the continuation that
  carries them to the agent, in its commit; whether they turn on changing
  Möbius itself, which the caller saves only after that commit.

  The continuation's text says what was picked and what was typed, apart,
  and keeps any upload note the route added (each attached file is named
  under the answer it belongs to); `owner_answers`, with
  `owner_unanswered` (the rest of the block answered on), is what the
  transcript keeps as the answered block, where it was answered. Its Goal and
  source are the answered requests' own when they share one.
  """
  from app.owner_input_requests import (
    answers_message, asked_entry, owner_record, owner_requests, stage_owner_answers,
    turns_on_edit_mode, validated_answer_site,
  )

  files: dict[str, list[str]] = {}
  for attachment in new_msg.get("attachments") or []:
    files.setdefault(attachment["request_id"], []).append(attachment["name"])
  # The block as the owner was shown it, read before the answers settle it.
  shown = {entry["id"]: asked_entry(entry) for entry in owner_requests(db, chat)}
  # A saved answer belongs at the reply where its live block sat, not at the
  # aggregate asking anchor. Validate within this same transcript transaction.
  answer_site = validated_answer_site(db, chat, cmd.answer_site_run_id)
  guest = cmd.author if chat_authors.is_guest_author(cmd.author) else None
  reports = stage_owner_answers(
    db, chat, cmd.owner_answers, owner=cmd.owner_input,
    guest=cmd.browser_grant_id is not None, owner_session=cmd.owner_session, files=files,
    author=guest,
  )
  rows = [db.get(models.OwnerInputRequest, item["request_id"]) for item in cmd.owner_answers]
  # Each answer keeps what it answered, so the transcript can show the
  # block where it was asked; the history row names a participant other
  # than the owner as such.
  answers = [{**report, "asked": {**shown[row.id], "revision": row.revision},
              **({} if cmd.owner_input else {"by": "participant"}),
              **({"author": guest.get("handle")} if guest else {})}
             for report, row in zip(reports, rows)]
  if guest:
    # Who answered, kept on the carrier (not an `_author` stamp: a carrier is
    # not a person's row) so history and exports can name them.
    new_msg["_answered_by"] = dict(guest)
  # The rest of that block, still open: kept folded under the answers.
  unanswered = [entry for request_id, entry in shown.items()
                if request_id not in {row.id for row in rows}]
  owner_record(answer_site, answers=answers, unanswered=unanswered, rows=rows, into=new_msg,
               content="\n\n".join(part for part in (
                 answers_message(reports, owner=cmd.owner_input, typed=cmd.owner_typed_by is not None, by=cmd.author), new_msg.get("content"),
               ) if part))
  return turns_on_edit_mode(reports)


def _stamp_provider_batch(messages: list[dict]) -> None:
  """Mark visible rows that reached the provider as one combined input.

  Both queued-turn promotion and in-turn steering call this, so the shell can
  render the rows as one message without the two paths drifting apart. Every
  row already carries a cid; the first one names the batch. Hidden rows and
  continuation markers are not owner speech, so they stay outside the batch.
  """
  from app.continuations import is_continuation_message

  owner_rows = [
    msg for msg in messages
    if not msg.get("hidden") and not is_continuation_message(msg)
  ]
  for msg in messages:
    msg.pop("provider_batch", None)
  if len(owner_rows) < 2:
    return
  for index, msg in enumerate(owner_rows):
    msg["provider_batch"] = {
      "id": owner_rows[0]["cid"], "index": index, "count": len(owner_rows),
    }


def _require_browser_grant(db, grant_id: str | None) -> None:
  """Fail closed before admitting work carrying a browser initiator."""
  if grant_id is None:
    return
  from app.browser_access import BrowserLineage, is_live
  try:
    browser = BrowserLineage(grant_id)
  except ValueError as exc:
    raise _PersistFailed("Invalid browser grant lineage") from exc
  if not is_live(db, browser, db.query(models.Owner.id).scalar()):
    raise _PersistFailed("Browser grant is no longer active")


def _require_guest_access(db, chat: models.Chat, author: dict | None) -> None:
  """Refuse a shared chat's guest whose access ended after the route let their
  request in. Called last before the commit that accepts their message."""
  if not _from_chat_guest(author):
    return
  from app.chat_shares import AccessEnded, guest_may_enter
  db.flush()  # Takes the write lock, so no removal lands before the commit.
  db.expire_all()
  if not guest_may_enter(db, chat, author["member"]):
    raise AccessEnded()


def _root_browser_lineage(db, root_run_id: str) -> str | None:
  run = db.get(models.ChatRun, root_run_id)
  if run is None:
    raise _PersistFailed("Continuation root is unavailable")
  _require_browser_grant(db, run.browser_grant_id)
  return run.browser_grant_id


def _delegation_browser_lineage(db, child_chat_id: str) -> str | None:
  row = db.query(models.Delegation).filter(
    models.Delegation.child_chat_id == child_chat_id,
    models.Delegation.cancelled_at.is_(None),
  ).first()
  if row is None:
    return None
  _require_browser_grant(db, row.browser_grant_id)
  return row.browser_grant_id


def _dbapi_error_text(exc: BaseException) -> str:
  """Safe diagnostic: never format SQLAlchemy's bound statement parameters."""
  orig = getattr(exc, "orig", None)
  code = getattr(orig, "sqlite_errorcode", None)
  if isinstance(code, int):
    return f"sqlite error {code} ({getattr(orig, 'sqlite_errorname', 'unknown')})"
  return type(orig).__name__ if orig is not None else type(exc).__name__


def _is_sqlite_lock_error(exc: BaseException) -> bool:
  """Use SQLite's primary DBAPI result code, including extended variants."""
  import sqlite3

  orig = getattr(exc, "orig", None)
  code = getattr(orig, "sqlite_errorcode", None)
  return isinstance(orig, sqlite3.Error) and isinstance(code, int) and (
    code & 0xFF
  ) in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)


def _commit_or_rollback(db) -> bool:
  """Commit and return True; on OperationalError roll back and return False.

  A local copy of `chat._safe_commit` so this module doesn't import back
  into `chat.py`.  A transient SQLite lock returns False (the caller skips
  and a later write repairs) rather than poisoning the session — without
  it one lock burst raises PendingRollbackError on every subsequent
  operation in the turn.
  """
  from sqlalchemy.exc import OperationalError

  try:
    db.commit()
    return True
  except OperationalError as exc:
    if not _is_sqlite_lock_error(exc):
      raise
    log.warning("db commit dropped (rolled back): %s", _dbapi_error_text(exc))
    try:
      db.rollback()
    except Exception:
      pass
    return False


def messages_fingerprint(messages: list) -> str:
  """Stable source identity for a synthesized provider handoff."""
  encoded = json.dumps(
    messages, ensure_ascii=True, sort_keys=True, separators=(",", ":"),
    default=str,
  ).encode("utf-8")
  return hashlib.sha256(encoded).hexdigest()


def next_message_ts(existing: list) -> int:
  """A wall-clock-ms timestamp strictly greater than every ts in `existing`.

  The streamed-assistant path doesn't flow through the queue's
  `_ensure_unique_ts`, so a fast first assistant write could otherwise
  land in the same millisecond as the user message — two sibling messages
  with equal ts produce duplicate React keys client-side.  Callers pass
  the union of persisted + pending messages so the new ts clears both
  collections.
  """
  now = int(time.time() * 1000)
  max_ts = max((m.get("ts") or 0 for m in existing), default=0)
  return max(now, max_ts + 1)


class _WriteOutcome(enum.Enum):
  """Tri-state result of an assistant-message write.

  The streaming sink path treats NOOP as success (a write with "nothing to
  update yet" is normal mid-stream).  A MUST-PERSIST command
  (`QuestionCommit`/`Finalize`) instead treats NOOP as a FAILURE: there was a
  durable write the caller depends on (the question card it's about to
  broadcast, the terminal turn state), and "nothing was written" must fail
  the ack rather than falsely succeed (silent loss).
  `_apply_last_assistant_message` returns this; `update_last_assistant_message`
  collapses it to the bool the sink caller still expects.
  """

  APPLIED = "applied"  # found a row + assistant slot, committed cleanly
  NOOP = "noop"  # no chat_id / missing row / no messages to write into
  DROPPED = "dropped"  # write attempted but the commit dropped (lock)


def _assistant_message_id(message: object) -> str | None:
  """Return a message id that fits the durable assistant-owner column."""
  if not isinstance(message, dict):
    return None
  value = message.get("id")
  return value if isinstance(value, str) and 0 < len(value) <= 128 else None


def _tail_open_question_state(
  messages,
) -> tuple[str | None, str | None]:
  """Open question id and its assistant row id at the transcript tail.

  The durable `pending_question_id` marker is, by definition, "the transcript
  tail is an unanswered question." Deriving it from the messages is the single
  rule every writer that needs to (re)establish the marker can share, so the
  marker and assistant owner cannot drift from each other. This mirrors the
  schema backfills and applies both columns' length constraints.
  """
  for message in reversed(messages or []):
    if not isinstance(message, dict) or message.get("hidden"):
      continue
    if message.get("role") != "assistant":
      break
    for block in reversed(message.get("blocks") or []):
      if not isinstance(block, dict):
        continue
      candidate = block.get("question_id")
      if (
        block.get("type") == "question"
        and not block.get("answers")
        and isinstance(candidate, str)
        and 0 < len(candidate) <= 64
      ):
        return candidate, _assistant_message_id(message)
    break
  return None, None


def _tail_open_question_id(messages) -> str | None:
  """Compatibility projection for callers that only need the question id."""
  return _tail_open_question_state(messages)[0]


def _mark_restart_pause_manual(chat) -> None:
  """Stop the latest restart pause card from promising a continuation.

  The drain writes its note before the next boot decides whether the parked
  turn may continue. When that decision falls back to manual recovery, the note
  must say so; otherwise the card keeps promising an automatic continuation.
  """
  if chat is None:
    return
  from sqlalchemy.orm import object_session

  db = object_session(chat)
  latest_seq = None
  latest = None
  for seq, message in transcript_rows.reverse_iter(db, chat):
    if isinstance(message, dict) and message.get("role") == "assistant":
      latest_seq, latest = seq, copy.deepcopy(message)
      break
  pause = next((
    block["pause"]
    for block in reversed((latest or {}).get("blocks") or [])
    if isinstance(block, dict)
    and block.get("type") == "error"
    and isinstance(block.get("pause"), dict)
    and block["pause"].get("kind") == "restart"
  ), None)
  if pause is None or pause.get("manual"):
    return
  pause["manual"] = True
  transcript_rows.update_at(db, chat, latest_seq, latest)


def _active_chat(db, chat_id: str):
  """The chat row for `chat_id`, or None if it is missing OR soft-deleted.

  The single gate for "may an actor command write to this chat." Every command
  that ADDS content or SETS the run marker — StartTurn, PromotePending,
  AppendPending, AnswerQuestion, ReplaceTranscript, and the assistant-message
  write below — loads the row through this, so a command queued before a
  concurrent delete and processed after the soft-delete commits cannot write to
  (and thereby resurrect) the dead row. The route handlers check `deleted_at`
  at request time; this closes the TOCTOU against the asynchronous actor.
  Treating deleted like missing means each command's existing `chat is None`
  branch already does the right thing (raise → the ack fails, so no marker or
  continuation lands on the dead row; reconciliation skips deleted chats).
  Clear/cancel commands deliberately do NOT gate on `deleted_at` — removing
  state from a deleted chat cannot resurrect it.
  """
  from app.models import Chat

  return db.query(Chat).filter(
    Chat.id == chat_id, Chat.deleted_at.is_(None)
  ).first()


def _next_row_ts(db, chat, pending: list | None = None) -> int:
  """Allocate display ts from small columns, never decoded history bodies."""
  max_ts = max((row.get("ts") or 0 for row in (pending or [])
                if isinstance(row, dict)), default=0)
  return max(int(time.time() * 1000),
             transcript_rows.max_timestamp(db, chat) + 1, max_ts + 1)


def _ensure_unique_row_ts(db, chat, message: dict, pending: list | None = None) -> None:
  """Preserve the legacy no-prior-message case without decoding history."""
  pending = pending or []
  if not pending and not transcript_rows.count(db, chat):
    return
  max_ts = max(transcript_rows.max_timestamp(db, chat),
               max((row.get("ts", 0) for row in pending), default=0))
  if message.get("ts", 0) <= max_ts:
    message["ts"] = max_ts + 1


@dataclass(frozen=True)
class _SupersededSave:
  """A save from a run a newer run superseded (`_run_superseded`).

  It writes only its own row and leaves the chat's live reply and assistant
  identity to the newer run. `origin_cid` names the owner row its reply
  segment follows, if known.
  """

  origin_cid: str | None = None


def _is_numeric_ts(ts) -> bool:
  return isinstance(ts, (int, float)) and not isinstance(ts, bool)


def _insert_after_origin(
  db, chat, message: dict, origin_cid: str, reserved_ts=None,
) -> bool:
  """Insert `message` right after the owner row `origin_cid`.

  A superseded run's reply saved for the first time belongs where that segment
  began, before the turns that followed it, not after them. Its display ts
  is the first free ms after every row before it and stays below every row
  after it, never a queued row's ts or the newer run's reserved
  `reserved_ts`, so ts-ordered clients agree with the stored order and no
  existing identity changes. Without that anchor, a later row, numeric ts
  after it or a free ms there, it returns False, writing nothing, and the
  caller appends instead.
  """
  messages = transcript_rows.read_all(db, chat)
  anchor = next((
    index for index in range(len(messages) - 1, -1, -1)
    if isinstance(messages[index], dict)
    and messages[index].get("role") == "user"
    and cid_of(messages[index]) == origin_cid
  ), None)
  if anchor is None or anchor == len(messages) - 1:
    return False
  later = [row.get("ts") if isinstance(row, dict) else None
           for row in messages[anchor + 1:]]
  if not all(_is_numeric_ts(ts) for ts in later):
    return False
  earlier = [row.get("ts") for row in messages[:anchor + 1]
             if isinstance(row, dict) and _is_numeric_ts(row.get("ts"))]
  taken = {row.get("ts") for row in chat.pending_messages or []
           if isinstance(row, dict)}
  if _is_numeric_ts(reserved_ts):
    taken.add(reserved_ts)
  ts = int(max(earlier, default=0)) + 1
  while ts in taken:
    ts += 1
  if ts >= min(later):
    return False
  message["ts"] = ts
  transcript_rows.replace_all(
    db, chat, [*messages[:anchor + 1], message, *messages[anchor + 1:]],
  )
  return True


def _append_in_ts_order(db, chat, message: dict) -> None:
  """Append `message`, or insert it before older runs' late-saved replies.

  A reply keeps the ts reserved when its run started. If a superseded run's
  late save had to append after that reservation, this reply goes before
  that row, so the stored order still rises with ts and neither row changes
  identity. Every other row keeps its stored position.
  """
  ts = message.get("ts")
  if not _is_numeric_ts(ts) or transcript_rows.max_timestamp(db, chat) <= ts:
    transcript_rows.append(db, chat, message)
    return
  run_id = assistant_message_run_id(message.get("id"))
  rows = transcript_rows.metadata(db, chat)
  index = len(rows)
  while index:
    row = rows[index - 1]
    row_run = assistant_message_run_id(row.get("id"))
    if not (
      row.get("role") == "assistant" and row_run is not None
      and row_run != run_id and _is_numeric_ts(row.get("ts"))
      and row["ts"] > ts
    ):
      break
    index -= 1
  if index == len(rows):
    transcript_rows.append(db, chat, message)
    return
  messages = transcript_rows.read_all(db, chat)
  transcript_rows.replace_all(
    db, chat, [*messages[:index], message, *messages[index:]],
  )


def _apply_last_assistant_message(
  db, chat_id: str, message: dict, *, commit: bool = True,
  superseded: _SupersededSave | None = None,
):
  """Core assistant-message write, returning a `_WriteOutcome`.

  Distinguishes APPLIED (the write landed), NOOP (no chat_id / missing row /
  empty transcript — nothing to update yet), and DROPPED (the commit dropped
  on a transient lock).  The lenient sink path (`PersistTranscript`/
  `PersistError`) and `update_last_assistant_message` map NOOP to success; a
  must-persist command maps it to a raised ack.

  By default the written message also claims the chat: its live reply is
  cleared and its identity becomes the active assistant. A `superseded` save
  writes the row only: its first write never takes the ts the newer run
  reserved for its reply, and goes right after its `origin_cid` row instead
  of at the transcript's end when it can (see `_insert_after_origin`).
  """
  if not chat_id:
    return _WriteOutcome.NOOP
  message = json_safe(copy.deepcopy(message))
  if not isinstance(message, dict):
    return _WriteOutcome.NOOP
  # `_active_chat` filters soft-deleted rows, so a finalize/snapshot enqueued
  # before a delete maps to NOOP here instead of resurrecting the dead row.
  chat = _active_chat(db, chat_id)
  if not chat or not transcript_rows.count(db, chat):
    return _WriteOutcome.NOOP
  assistant_index = transcript_rows.assistant_index(db, chat, message)
  existing_message = (
    transcript_rows.at(db, chat, assistant_index) if assistant_index >= 0
    else None
  )
  # The lookup falls back to a trailing id-less assistant row: a legacy reply
  # the owning run is still writing. A superseded run never owns that row (it
  # may be a newer run's or a compaction briefing), so it rewrites only the
  # row carrying its own id and otherwise writes a new row.
  if existing_message is not None and superseded is not None and (
    message.get("id") is None
    or str(existing_message.get("id")) != str(message.get("id"))
  ):
    assistant_index, existing_message = -1, None
  if existing_message is not None:
    # Carry answers forward: apply_answers_to_last_question writes
    # them here; the runner rebuilds from assistant_blocks (no
    # answers), so merge keyed by question_block_key to avoid wiping
    # them on writeback. Multi-question turns are supported.
    existing_answers_by_key = {}
    for ob in existing_message.get("blocks") or []:
      if ob.get("type") == "question":
        existing_answers_by_key[question_block_key(ob)] = _question_answer_fields(ob)
    for nb in message.get("blocks") or []:
      if nb.get("type") == "question":
        carried = existing_answers_by_key.get(question_block_key(nb))
        if carried:
          nb.update(carried)
    # Carry a STABLE per-turn ts. build_assistant_message omits ts, so
    # assistant messages historically persisted with ts=None — which
    # silently defeated the frontend bridge gate (useBridgePartial keys
    # the kept partial by ts). On reconnect mid-question the persisted
    # card AND the replayed stream card both rendered (the duplicate
    # question/answer bug). Preserve the existing message's ts across
    # every streaming replace so the id stays stable for the whole turn;
    # backfill one only if an older, tsless message is being updated.
    message["ts"] = existing_message.get("ts")
    if message["ts"] is None:
      # Backfilling an older, tsless assistant message. Allocate against
      # persisted messages EXCLUDING msgs[-1] (it's the tsless one being
      # stamped, so it can only contribute 0) plus queued messages, so the
      # new ts can't collide with a pending user msg once it promotes into
      # chat.messages (equal ts -> duplicate React keys). The pending read
      # is here, not on the hot path, so the common replace does no extra
      # work. Mirrors `_ensure_unique_ts` (the queue allocator, which also
      # unions in chat.messages), so the two allocators can't hand out the
      # same ms.
      message["ts"] = _next_row_ts(db, chat, list(chat.pending_messages or []))
    transcript_rows.update_at(db, chat, assistant_index, message)
  else:
    # First write of this turn's assistant message — stamp a ts greater
    # than every persisted AND queued message so the bridge gate and the
    # frontend's ts-keyed rendering get a stable, collision-free id.
    live = chat.live_assistant if isinstance(chat.live_assistant, dict) else None
    message_id = message.get("id")
    live_id = live.get("id") if live is not None else None
    same_live_segment = (
      message_id is None
      or live_id is None
      or str(message_id) == str(live_id)
    )
    live_ts = live.get("ts") if live is not None and same_live_segment else None
    # A row that does not claim the chat leaves a newer run's reserved reply
    # ts to that run.
    reserved_ts = (
      live.get("ts")
      if superseded is not None and live is not None and not same_live_segment
      else None
    )
    if superseded is not None and superseded.origin_cid and _insert_after_origin(
      db, chat, message, superseded.origin_cid, reserved_ts,
    ):
      pass
    elif live_ts:
      message["ts"] = live_ts
      _append_in_ts_order(db, chat, message)
    else:
      ts = _next_row_ts(db, chat, list(chat.pending_messages or []))
      if _is_numeric_ts(reserved_ts) and ts <= reserved_ts:
        ts = int(reserved_ts) + 1
      message["ts"] = ts
      transcript_rows.append(db, chat, message)
  if superseded is None:
    chat.live_assistant = None
    message_owner_id = _assistant_message_id(message)
    if message_owner_id is not None:
      chat.active_assistant_message_id = message_owner_id
  if not commit:
    return _WriteOutcome.APPLIED
  return (
    _WriteOutcome.APPLIED if _commit_or_rollback(db) else _WriteOutcome.DROPPED
  )


def update_last_assistant_message(db, chat_id: str, message: dict) -> bool:
  """Updates the last assistant message in the chat (for streaming updates).

  The bool adapter the streaming sink still consumes: APPLIED/NOOP -> True
  (a mid-stream write with nothing to update yet is fine), DROPPED -> False.
  Must-persist commands call `_apply_last_assistant_message` directly so they
  can fail their ack on a NOOP (silent-loss guard); this wrapper's semantics
  are unchanged for the sink caller.
  """
  return _apply_last_assistant_message(db, chat_id, message) is not (
    _WriteOutcome.DROPPED
  )


def update_live_assistant(
  db,
  chat_id: str,
  message: dict,
  *,
  require_row: bool = False,
  commit: bool = True,
) -> bool | None:
  """Persist the current assistant snapshot without rewriting history."""
  if not chat_id:
    return True
  from app.models import Chat, ChatLiveAssistant

  row = db.execute(
    select(ChatLiveAssistant, Chat.active_assistant_message_id)
    .select_from(Chat)
    .outerjoin(ChatLiveAssistant, ChatLiveAssistant.chat_id == Chat.id)
    .where(Chat.id == chat_id, Chat.deleted_at.is_(None))
  ).first()
  if row is None:
    return None if require_row else True
  live_row = row[0]
  existing = live_row.snapshot if live_row is not None else None
  existing = existing if isinstance(existing, dict) else None
  existing_owner_id = row[1] if isinstance(row[1], str) else None
  snapshot = json_safe(copy.deepcopy(message))
  if not isinstance(snapshot, dict):
    return True
  state = None
  answer_source = None
  if existing is not None:
    snapshot_id = snapshot.get("id")
    existing_id = existing.get("id")
    if (
      snapshot_id is None
      or existing_id is None
      or str(snapshot_id) == str(existing_id)
    ):
      answer_source = existing
  if existing is None:
    # QuestionCommit intentionally clears the live field after merging the
    # barrier into history. The first resumed snapshot reads that trailing
    # assistant once so it preserves the stable ts and any submitted answers.
    chat = db.get(Chat, chat_id)
    state = chat
    assistant_index = transcript_rows.assistant_index(db, chat, snapshot) if chat else -1
    if assistant_index >= 0:
      answer_source = transcript_rows.at(db, chat, assistant_index)
  if answer_source is not None:
    if snapshot.get("id") is None and answer_source.get("id") is not None:
      snapshot["id"] = answer_source["id"]
    snapshot["ts"] = answer_source.get("ts")
    existing_answers = {
      question_block_key(block): _question_answer_fields(block)
      for block in (answer_source.get("blocks") or [])
      if block.get("type") == "question"
    }
    for block in snapshot.get("blocks") or []:
      if block.get("type") == "question":
        answers = existing_answers.get(question_block_key(block))
        if answers:
          block.update(answers)
  if snapshot.get("ts") is None:
    # A turn created by a pre-column process pays one scalar max read. Every
    # later snapshot reuses the allocated timestamp from `live_assistant`.
    if state is None:
      state = db.get(Chat, chat_id)
    if state is None:
      return True
    snapshot["ts"] = _next_row_ts(db, state, list(state.pending_messages or []))
  # Keep the active-chat predicate on the WRITE too: retention can delete a
  # chat after the read, and SQLite installs do not rely on FK enforcement.
  from sqlalchemy import JSON, bindparam, insert
  active_chat = select(Chat.id).where(Chat.id == chat_id, Chat.deleted_at.is_(None))
  if live_row is None:
    result = db.execute(
      insert(ChatLiveAssistant).from_select(
        ["chat_id", "snapshot"],
        select(Chat.id, bindparam("snapshot", snapshot, type_=JSON))
        .where(Chat.id == chat_id, Chat.deleted_at.is_(None)),
      )
    )
  else:
    result = db.execute(
      update(ChatLiveAssistant)
      .where(ChatLiveAssistant.chat_id == chat_id, active_chat.exists())
      .values(snapshot=snapshot)
    )
  if result.rowcount != 1:
    db.rollback()
    return None if require_row else True
  owner_id = _assistant_message_id(snapshot) or existing_owner_id
  if owner_id != existing_owner_id:
    # Identity changes are turn boundaries, not per-token writes. Never touch
    # the large history row merely to reaffirm the already-current owner.
    db.execute(
      update(Chat)
      .where(Chat.id == chat_id, Chat.deleted_at.is_(None))
      .values(active_assistant_message_id=owner_id, updated_at=Chat.updated_at)
    )
  return _commit_or_rollback(db) if commit else True


def finalize_response_outcome(
  db, chat_id: str, assistant_message: dict, *, commit: bool = True,
  superseded: _SupersededSave | None = None,
):
  """End-of-response cleanup, returning a `_WriteOutcome`.

  Empty blocks -> NOOP (no terminal state to write); otherwise force-complete
  the tool blocks on the complete assistant snapshot and delegate to
  `_apply_last_assistant_message`, which distinguishes APPLIED / NOOP (missing
  row, empty transcript) / DROPPED. Preserving the complete snapshot is
  load-bearing: its `id` owns the exact durable row. A must-persist `Finalize`
  raises on anything but APPLIED so it never acks success on a write that did
  not land.
  """
  if not isinstance(assistant_message, dict):
    return _WriteOutcome.NOOP
  terminal_message = copy.deepcopy(assistant_message)
  assistant_blocks = terminal_message.get("blocks")
  if not isinstance(assistant_blocks, list) or not assistant_blocks:
    return _WriteOutcome.NOOP
  finalize_blocks(assistant_blocks)
  return _apply_last_assistant_message(
    db, chat_id, terminal_message, commit=commit, superseded=superseded,
  )


def _question_owner_run(db, chat, question_id):
  """Resolve an exact saved card through its physical assistant identity."""
  if not question_id:
    return None
  from app.chat_message_identity import assistant_message_run_id
  live = chat.live_assistant if isinstance(chat.live_assistant, dict) else None
  # Newest first: the live reply, then saved rows until the card's reply.
  newest_first = itertools.chain(
    [live] if live else [],
    (message for _seq, message in transcript_rows.reverse_iter(db, chat)),
  )
  for message in newest_first:
    if message.get("role") != "assistant" or not any(
      block.get("type") == "question" and block.get("question_id") == question_id
      for block in message.get("blocks") or []
    ):
      continue
    run_id = assistant_message_run_id(message.get("id"))
    run = db.get(models.ChatRun, run_id) if run_id else None
    return run if run is not None and run.chat_id == chat.id else None
  return None


def _settle_ended_goal_claims(db, goal) -> None:
  """Settle atomically when possible without making owner Stop/dismiss fail.

  The savepoint rolls back partial claim/outcome changes together. Durable Goal
  state lets the existing settlement-notice repair retry after this commit.
  """
  from app.agent_work_claims import stage_settle_goal_claims
  from app.goal_dependencies import stage_retire_goal_dependencies

  try:
    with db.begin_nested():
      stage_settle_goal_claims(
        db, chat_id=goal.chat_id, goal_id=goal.id, status=goal.status,
        result=goal.result,
      )
  except Exception:
    log.exception("Failed to settle ended Goal claims for %s; settlement notice will retry", goal.id)
  if goal.status not in {"open", "stopped"}:
    stage_retire_goal_dependencies(db, goal.chat_id, goal.id)


def _cancel_activation_owners(db, chat, *, goal_id: str | None = None) -> int:
  """Retire continuation ownership without revoking an offered restart."""

  query = db.query(models.ChatWait).filter(
    models.ChatWait.chat_id == chat.id,
    models.ChatWait.kind == "platform_activation",
    models.ChatWait.status.in_(("armed", "met", "expired", "failed")),
    models.ChatWait.resume_delivered_at.is_(None),
    models.ChatWait.result_disposition.is_(None),
  )
  if goal_id is not None:
    query = query.filter(models.ChatWait.goal_id == goal_id)
  waits = query.all()
  if not waits:
    return 0
  linked = {wait.linked_question_id for wait in waits}
  now = datetime.now(UTC).replace(tzinfo=None)
  for wait in waits:
    wait.status = "cancelled"
    wait.cancelled_at = now
    wait.result_disposition = "withdrawn"
    wait.result_disposed_at = now

  if chat.pending_question_id in linked:
    set_pending_question_id(db, chat, None)
  return len(waits)


def _settle_activation_request(db, chat, activation_wait) -> bool:
  """A later ready boot settles the restart request its wait was made for.

  An unpressed request closes with an unanswered trace; only an owner's
  actual press becomes an answer. The press moves to its activation outcome
  (the check that saw the ready boot normally did so already). False when
  the wait belongs to a legacy card.
  """
  from app import owner_input_requests as requests

  row = db.get(models.OwnerInputRequest, activation_wait.linked_question_id or "")
  if (row is None or row.chat_id != chat.id
      or activation_wait.id != requests.restart_wait_id(row.id)):
    return False
  if row.status == "open":
    # A restart completed by somebody else is not an owner press. Leave the
    # shown request's durable unanswered trace rather than inventing Yes.
    row.status = "withdrawn"
    row.outcome_json = {"reason": "restart completed without owner press", "by": "platform"}
    requests.bump_owner_requests_version(db, chat.id)
    requests._stage_unanswered_record(db, chat.id, row)
  else:
    requests.stage_restart_outcome(db, row, activation_wait)
  return True


def _question_answer_fields(block: dict) -> dict:
  """Persisted settlement wins over stale streaming snapshots, even without Yes."""
  return {
    key: copy.deepcopy(block[key])
    for key in ("answers", "answer_turn", "selected_options", "platform_action", "attachments")
    if key in block
  }


def apply_answers_to_last_question(
  chat, answers: dict | None, question_id: str | None = None, *, metadata: dict | None = None,
) -> bool:
  """Writes `answers` into the question block being answered.

  When `question_id` is supplied, the answers are written into the block
  whose `question_id` matches EXACTLY — this routes the answer to the
  right question when two are open at once (the latest-question search
  below would hit the wrong, later one). An unknown id matches nothing
  and returns False rather than silently falling back, which would
  re-introduce the wrong-block bug. When `question_id` is absent, the
  LAST assistant message's last question block is updated (backward-
  compatible with clients that don't send the id).

  Returns True if a question block was found and updated.
  """
  if not answers:
    return False
  from sqlalchemy.orm import object_session

  db = object_session(chat)
  if db is None:
    raise _PersistFailed("AnswerQuestion: detached chat")

  def stamp_answer(block, message):
    from app.decision_cards import stage_decision_outcome
    from app.chat_message_identity import assistant_message_run_id
    stage_decision_outcome(db, chat, block.get("question_id"),
      "closed_without_reply" if block.get("answer_turn") == "none" else "answered",
      card=block, source_run_id=assistant_message_run_id(message.get("id")) or "")

  def sync_live_answer(match_id: str | None) -> bool:
    live = copy.deepcopy(chat.live_assistant)
    if not isinstance(live, dict):
      return False
    blocks = live.get("blocks") or []
    candidates = blocks if match_id is not None else reversed(blocks)
    for block in candidates:
      if block.get("type") != "question":
        continue
      if match_id is not None and block.get("question_id") != match_id:
        continue
      if isinstance(block.get("platform_action"), dict):
        return False
      block.update({"answers": answers, **(metadata or {})})
      stamp_answer(block, live)
      chat.live_assistant = live
      return True
    return False

  if question_id:
    # Identity match: scan every assistant message's question blocks for
    # the exact id. Precise — never falls back to "latest".
    for seq, original in transcript_rows.reverse_iter(db, chat):
      msg = copy.deepcopy(original)
      if msg.get("role") != "assistant":
        continue
      for block in msg.get("blocks") or []:
        if (
          block.get("type") == "question"
          and block.get("question_id") == question_id
        ):
          if isinstance(block.get("platform_action"), dict):
            return False
          block.update({"answers": answers, **(metadata or {})})
          stamp_answer(block, msg)
          transcript_rows.update_at(db, chat, seq, msg)
          sync_live_answer(question_id)
          return True
    return sync_live_answer(question_id)

  # No question_id supplied — preserve the legacy latest-question
  # behaviour (older clients that don't send the id).
  log.debug(
    "answer applied without question_id; using latest-question fallback "
    "chat_id=%s",
    getattr(chat, "id", "?"),
  )
  for seq, original in transcript_rows.reverse_iter(db, chat):
    msg = copy.deepcopy(original)
    if msg.get("role") != "assistant":
      continue
    for block in reversed(msg.get("blocks") or []):
      if block.get("type") == "question":
        if isinstance(block.get("platform_action"), dict):
          return False
        block.update({"answers": answers, **(metadata or {})})
        stamp_answer(block, msg)
        transcript_rows.update_at(db, chat, seq, msg)
        sync_live_answer(None)
        return True
  return sync_live_answer(None)


# -- module singleton + lifespan accessors -------------------------------
# One actor per process.  `start_writer` is called from the FastAPI
# lifespan immediately after DB initialization, before startup transcript
# migrations and crash reconciliation submit their must-persist repairs;
# `stop_writer` drains on shutdown.
_writer: ChatWriterActor | None = None
# Serializes the singleton check+create in `start_writer` (and the
# clear in `stop_writer`) so two concurrent callers can't both pass the
# "already started" check and each construct + start a writer, orphaning one
# daemon thread that keeps consuming a stranded queue.
_writer_lock = threading.Lock()


def start_writer(session_factory=None) -> None:
  """Construct and start the process writer, idempotently.

  Defaults to `app.database.SessionLocal`.  A startup failure (thread
  spawn) is caught and the writer is marked fatal rather than raised —
  the app must boot even when persistence is degraded, so the recovery
  surface stays reachable.  A session factory that only raises when
  CALLED is tolerated separately on the writer thread (see `_run`), which
  sets `_fatal` and fails acks rather than dying silently.

  Idempotent + concurrency-safe: the singleton check+create runs under
  `_writer_lock`, so concurrent callers see exactly one writer.  If a live
  (non-fatal) writer already exists this is a no-op rather than overwriting
  the singleton — that would orphan the old daemon thread (still consuming
  its queue) and strand its awaiters.  A previously-fatal writer IS replaced
  so a degraded process can recover by re-calling `start_writer`.
  """
  global _writer
  with _writer_lock:
    current_thread = _writer._thread if _writer is not None else None
    if (
      _writer is not None
      and not _writer._fatal
      and current_thread is not None
      and current_thread.is_alive()
    ):
      log.debug("chat writer already started; start_writer is a no-op")
      return
    if session_factory is None:
      from app.database import SessionLocal
      session_factory = SessionLocal
    writer = ChatWriterActor(session_factory)
    try:
      writer.start()
    except Exception:
      log.exception("chat writer failed to start; persistence degraded")
      writer._fatal = True  # submit() will ack-with-exception
    # Publish only after construction + start, so a concurrent caller either
    # sees the old singleton (and no-ops) or the fully-started new one.
    _writer = writer


def get_writer() -> ChatWriterActor:
  """Return the process writer; raise if `start_writer` hasn't run."""
  if _writer is None:
    raise RuntimeError("chat writer not started")
  return _writer


def writer_memory_diagnostics() -> dict[str, object]:
  """Expose bounded actor ownership counters for memory investigations."""
  writer = _writer
  if writer is None:
    return {"present": False}
  with writer._pending_lock:
    pending_snapshots = len(writer._pending)
    outstanding_snapshots = len(writer._outstanding)
    generation_keys = len(writer._generation)
  thread = writer._thread
  return {
    "present": True,
    "queue_depth": writer._q.qsize(),
    "pending_snapshots": pending_snapshots,
    "outstanding_snapshots": outstanding_snapshots,
    "generation_keys": generation_keys,
    "run_token_owners": len(writer._run_token_owner),
    "thread_alive": bool(thread and thread.is_alive()),
    "fatal": writer._fatal,
    "stopping": writer._stopping,
  }


def stop_writer(timeout: float = 10.0) -> None:
  """Drain + join the process writer if it exists."""
  global _writer
  with _writer_lock:
    writer = _writer
    _writer = None
  if writer is not None:
    writer.stop(timeout=timeout)


def writer_readiness() -> tuple[bool, str | None]:
  """Report whether the process writer can serve chat persistence right now.

  Returns `(ready, reason)`: `ready` is True only when the writer can
  actually accept and commit a command, and `reason` is a short
  human-readable explanation of the FIRST failed condition (None when
  ready) so a readiness probe can log WHY it failed without poking the
  actor's privates itself.

  Liveness (`/api/health`) is not the same as readiness. A writer can be
  the published singleton yet unable to persist a single chat write, in
  five distinct ways — all of them matter, and "alive + not fatal" alone is
  incomplete (a stopping writer, or one whose session hasn't opened, would
  wrongly report ready):

  - no singleton: `start_writer` hasn't run (or `stop_writer` cleared it),
    so there is nothing to write through;
  - dead thread: the worker thread never spawned, or exited (its `_run`
    loop returned at a `DrainAndStop` or crashed out), so the FIFO queue
    has no consumer;
  - session not open: the thread is alive but its DB session hasn't opened
    yet — `start()` publishes the actor BEFORE `_run` opens the session, so a
    live (or session-hung) thread can't persist until `_session_ready` fires;
  - fatal: the worker hit a thread-fatal error (e.g. the session factory
    raised at first use) and now fails every ack rather than committing;
  - stopping: `stop()` flipped `_stopping`, so `submit()` rejects every
    new command — the writer is draining toward exit and cannot accept work.

  Centralizing the predicate here keeps the readiness route (and the
  deploy gate it backs) from reaching into the actor's internals, and
  keeps all five conditions in one place where the actor's own contract
  lives.
  """
  writer = _writer
  if writer is None:
    return False, "writer not started"
  thread = writer._thread
  if thread is None or not thread.is_alive():
    return False, "writer thread not alive"
  if not writer._session_ready.is_set():
    # Thread is alive but its DB session hasn't opened yet (`start()` publishes
    # the actor before `_run` opens the session) — not yet able to persist.
    return False, "writer session not ready"
  if writer._fatal:
    return False, "writer is fatal"
  if writer._stopping:
    return False, "writer is stopping"
  return True, None


def is_writer_ready() -> bool:
  """True when the process writer can accept and commit a command.

  Thin boolean wrapper over `writer_readiness` for callers that only need
  the verdict (see `writer_readiness` for the five conditions and why each
  matters).
  """
  ready, _ = writer_readiness()
  return ready


def writer_needs_respawn() -> bool:
  """True only for fatal or thread-dead writer states."""
  writer = _writer
  if writer is None:
    return False
  if writer._stopping:
    return False
  if writer._fatal:
    return True
  thread = writer._thread
  return thread is None or not thread.is_alive()


def supervise_writer() -> bool:
  """Respawn one fatal or thread-dead writer per supervisor tick."""
  if not writer_needs_respawn():
    return False
  log.error("chat writer not serving persistence; respawning the actor")
  start_writer()
  if writer_needs_respawn():
    log.error("chat writer respawn did not produce a live actor")
  else:
    # A clean recovery is loud but not an ERROR: the standing error
    # monitor greps chat.log for ERROR, and a self-healed blip must not
    # read as an active incident. The fatal entry itself already logged
    # at ERROR.
    log.warning("chat writer respawn launched a fresh actor")
  return True
