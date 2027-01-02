"""SQLAlchemy ORM models.

Served from the editable platform checkout. main.py and many route modules
import these at module load; if a local edit breaks them, normal boot falls back
to the baked platform and preserves the checkout for operator repair.

To add a column to an existing table, edit and restart. For per-chat fields you
can usually skip a migration by
adding to `Chat.agent_settings_json` (a JSON column intentionally
included as the no-migration escape hatch). For non-secret app-scoped data
you'd otherwise add a column for, use per-app storage at
`/data/apps/<app_id>/...` via the storage API. Credentials belong in the
key vault (app/key_vault.py), which apps use without reading.
"""

import logging
import secrets
import json
import uuid
from datetime import UTC, datetime

from sqlalchemy import (
  BigInteger,
  Boolean, CheckConstraint, Column, DateTime, FetchedValue, Float, ForeignKey, Integer, JSON,
  Index, LargeBinary, String, Text, UniqueConstraint, event, false, or_, text,
  true,
)
from sqlalchemy import inspect as sa_inspect

from sqlalchemy.types import TypeDecorator
from sqlalchemy.orm import column_property, relationship

from app.database import Base
from app.shell_install_pass import ShellInstallPassGrant
from app.timeutil import now_naive_utc
from app.tool_output_storage import CompressedToolOutputText


CONTINUATION_RUN_STATUSES = ("parked", "resume_pending")
NONTERMINAL_RUN_STATUSES = ("running", *CONTINUATION_RUN_STATUSES)
# A run in one of these is over. "parked_notified" is neither: a resolved
# park the owner may still resume.
TERMINAL_RUN_STATUSES = frozenset(("completed", "failed", "stopped", "interrupted"))
# Parks that wait for this installation's own memory, storage or process
# headroom. "busy_host" is a project member's wait for memory or processes on
# the owner's Möbius, whose measurements are not theirs to read or act on.
RESOURCE_PARK_REASONS = frozenset({"memory", "storage", "processes", "busy_host"})
# Waits the owner may lift for one warned run (Continue anyway). Never memory:
# past that floor the kernel kills running work, not only the new turn.
OWNER_OVERRIDABLE_RESOURCES = frozenset({"storage", "processes"})


class Owner(Base):
  """Single owner account for this installation."""

  __tablename__ = "owner"

  id = Column(Integer, primary_key=True)
  username = Column(String(64), nullable=False, unique=True)
  hashed_password = Column(String(255), nullable=False)
  # Managed Railway deployments bind the local single-owner row to the stable
  # launcher user id. Null is the ordinary self-hosted/password-only mode.
  # The email is informational and never used as an authorization key.
  sso_subject = Column(String(128), nullable=True)
  sso_email = Column(String(320), nullable=True)
  # Durable owner login mode, mutually exclusive by construction:
  #   'local'  — the username/password form is the only way in.
  #   'mobius' — local password login is refused (403) and the owner signs in
  #              through their mobius.you account, verified against sso_subject.
  # A self-hosted owner is 'local' until an operator flips them host-side; the
  # host operator restores 'local' through a direct DB update or the
  # update-owner-credentials.py script. Non-null with a 'local' default so every
  # existing row reads as password-login without a backfill.
  auth_mode = Column(
    String(16), nullable=False, default="local", server_default="local"
  )
  # Must stay in sync with providers.PROVIDER_NAMES.
  provider = Column(String(32), nullable=False, default="claude")
  # Default provider-limit recovery policy for newly-created chats. Each chat
  # stores its own copy; changing a chat's switch updates this seed for the
  # next chat without rewriting any existing conversation. Automatic provider
  # retries are initially off because they can consume paid usage.
  auto_resume_on_limit_default = Column(
    Boolean, nullable=False, default=False, server_default=false()
  )
  # Per-owner model-picker preferences. Shape:
  #   {"hidden_ids": ["claude-haiku-4-5-20251001", ...]}
  # The picker filters out any registry entry whose ID appears in
  # `hidden_ids`. Stored as JSON so future filter dimensions (sort
  # overrides, pinned models, per-provider hiding) can land without
  # a migration. Null means "show everything" — the picker treats
  # absence as the default state. Stale IDs (an entry referring to
  # a model the registry no longer returns) are tolerated silently:
  # the picker simply doesn't filter anything it can't find, and
  # cleanup happens lazily next time the owner edits prefs.
  model_prefs_json = Column(JSON, nullable=True, default=None)
  # Set the first time the user finishes (or explicitly skips) the
  # post-signup walkthrough. NULL means "show the walkthrough on next
  # sign-in." Once set, never re-shown. The timestamp is kept (rather
  # than a boolean flag) so we can correlate first-completion against
  # other onboarding signals later — same shape as a SCD type 1 row.
  walkthrough_completed_at = Column(DateTime, nullable=True, default=None)
  # The owner's IANA timezone as last reported by the shell's browser. Plain
  # daily app schedules (manifest defaults such as "30 5 * * *") are owned in
  # this zone so they fire at that wall time for the owner. Null until a
  # shell has reported it; server time applies meanwhile.
  timezone = Column(String(64), nullable=True, default=None)
  # Monotonic JWT-validity generation. Every owner-derived token (the
  # 30-day login token, the 8h app token, the run-bound agent token, the
  # 90-day service token) is stamped with the owner's token_epoch at
  # mint time; the owner-resolving dependency in deps.py rejects any
  # token whose stamped epoch differs from this value, or that has none.
  # Incrementing it is "sign out everywhere" — it invalidates every
  # outstanding token at once without rotating SECRET_KEY (which would also
  # break encrypted app secrets and the CLI credential derivation).
  token_epoch = Column(Integer, nullable=False, default=0)
  created_at = Column(DateTime, default=lambda: datetime.now(UTC))


class IdentityLinkAttempt(Base):
  """Single outstanding PKCE account-link attempt for the local owner.

  A new start replaces the previous row, so only the most recent browser
  window can complete. The verifier is encrypted and never enters app code.
  """

  __tablename__ = "identity_link_attempts"

  owner_id = Column(
    Integer, ForeignKey("owner.id", ondelete="CASCADE"), primary_key=True,
  )
  attempt_id = Column(String(64), nullable=False, unique=True, index=True)
  state_digest = Column(String(64), nullable=False)
  verifier_encrypted = Column(Text, nullable=False)
  expires_at = Column(DateTime, nullable=False, index=True)
  created_at = Column(DateTime, nullable=False, default=now_naive_utc)


class IdentityAccountLink(Base):
  """Revocable, encrypted mobius.you grant for a self-hosted owner."""

  __tablename__ = "identity_account_links"

  owner_id = Column(
    Integer, ForeignKey("owner.id", ondelete="CASCADE"), primary_key=True,
  )
  access_token_encrypted = Column(Text, nullable=False)
  scopes_json = Column(JSON, nullable=False, default=list)
  linked_at = Column(DateTime, nullable=False, default=now_naive_utc)


class SystemPromptSnapshot(Base):
  """Deduplicated immutable prompt bytes captured at a chat's first turn."""

  __tablename__ = "system_prompt_snapshots"

  # sha256(content), so identical platform/app compositions across many chats
  # occupy one row and updates naturally create a new immutable identity.
  id = Column(String(64), primary_key=True)
  content = Column(Text, nullable=False)
  created_at = Column(DateTime, default=lambda: datetime.now(UTC))


class SavedSecureInput(Base):
  """Private execution receipt; submitted field values have no durable column.

  The public prompt is an ordinary continuation question. This row owns only
  its pre-authored local operation and the irreversible execution claim.
  """

  __tablename__ = "saved_secure_inputs"

  request_id = Column(String(64), primary_key=True)
  chat_id = Column(String(64), ForeignKey("chats.id", ondelete="CASCADE"), nullable=False, index=True)
  command_json = Column(JSON, nullable=False)
  cwd = Column(Text, nullable=False)
  action = Column(String(32), nullable=False)
  status = Column(String(24), nullable=False, default="pending", index=True)
  outcome = Column(String(320), nullable=True)
  # Safe shown-block snapshot captured with the irreversible claim or Cancel;
  # submitted values have no durable column.
  settlement_json = Column(JSON, nullable=True)
  created_at = Column(DateTime, nullable=False, default=now_naive_utc)


class ChatLiveAssistant(Base):
  """One bounded live snapshot, physically separate from historical chat bytes."""

  __tablename__ = "chat_live_assistants"

  chat_id = Column(
    String(64), ForeignKey("chats.id", ondelete="CASCADE"), primary_key=True,
  )
  snapshot = Column(JSON, nullable=True)


class ChatCompactionDraft(Base):
  """Source-bound manual compaction progress, never an automatic work queue."""

  __tablename__ = "chat_compaction_drafts"
  id = Column(String(64), primary_key=True)
  chat_id = Column(String(64), ForeignKey("chats.id", ondelete="CASCADE"), nullable=False, index=True)
  state = Column(JSON, nullable=False)
  created_at = Column(DateTime, nullable=False, default=lambda: datetime.now(UTC))
  updated_at = Column(DateTime, nullable=False, default=lambda: datetime.now(UTC))


class Chat(Base):
  """A chat conversation with the agent."""

  __tablename__ = "chats"
  # The idle-queue sweep pins this partial index with INDEXED BY (see
  # chat._nonempty_pending_queues), so every SQLite database must have it:
  # migration 0069 adds it to existing ones and create_all to fresh ones.
  __table_args__ = (
    Index(
      "ix_chats_pending_queue", "id",
      sqlite_where=text(
        "deleted_at IS NULL AND CAST(pending_messages AS TEXT) != '[]'"
      ),
    ).ddl_if(dialect="sqlite"),
    # Boot's prompt-snapshot backfill reads only these rows (migration 0121
    # adds it to existing databases, create_all to fresh ones).
    Index(
      "ix_chats_prompt_unsnapshotted", "created_at", "id",
      sqlite_where=text("system_prompt_snapshot_id IS NULL"),
    ).ddl_if(dialect="sqlite"),
    # Covering indexes: the drawer (routes/chats) and an app's chat list
    # (GET /api/app-chats) read only these columns, so SQLite answers them
    # from the index without reading the wide rows.
    Index(
      "ix_chats_drawer_v2", "deleted_at", "id", "title", "updated_at",
      "activity_at", "pinned_at", "archived_at", "created_by_app_id",
      "has_messages", "pending_question_id", "project_id", "agent_settings_json",
    ).ddl_if(dialect="sqlite"),
    Index(
      "ix_chats_app_list", "created_by_app_id", "deleted_at", "id", "title",
      "title_locked", "created_at", "updated_at", "activity_at", "has_messages",
      "pending_question_id", "provider", "agent_settings_json", "agent_access",
    ).ddl_if(dialect="sqlite"),
    # Recents in the order the drawer pages it (routes/chats._drawer_page):
    # its filters, its sort, then the columns a page reads. A page costs its
    # own rows, not a sort of every chat (migration 0149 adds it to existing
    # databases, create_all to fresh ones).
    Index(
      "ix_chats_recents", "deleted_at", "archived_at", "pinned_at", "activity_at",
      "id", "created_by_app_id", "agent_settings_json", "pending_question_id",
    ).ddl_if(dialect="sqlite"),
    # The few chats every drawer read shows wherever they sit
    # (routes/chats._always_listed_chat_ids).
    Index(
      "ix_chats_always_listed", "deleted_at", "pinned_at", "pending_question_id", "id",
      sqlite_where=text("pinned_at IS NOT NULL OR pending_question_id IS NOT NULL"),
    ).ddl_if(dialect="sqlite"),
  )

  id = Column(String(64), primary_key=True)
  title = Column(String(256), nullable=False, default="New chat")
  # Naming precedence: user > agent > first-message. `title_locked` flips true
  # when the OWNER manually renames, and a helper's chat starts locked with the
  # title its parent gave it at spawn; the agent's title-sync (PATCH
  # by_agent=true) then never overwrites it. A clear-title PATCH resets it to false so the name
  # drops back to the agent summary / first message and gets re-derived.
  title_locked = Column(Boolean, nullable=False, default=False)
  # The transcript itself is its ChatMessage rows (transcript_rows); the
  # previous whole-transcript column was retired by migration 0123.
  # Drawer/list reads need only to know whether a transcript is empty. Keeping
  # that fact beside scalar metadata avoids transcript reads in chat lists.
  # Row mutations update this flag through chat_writer's domain commands.
  has_messages = Column(
    Boolean, nullable=False, default=False, server_default=false()
  )
  # The owner-request block's site: the latest finished reply root, moved at
  # every terminal end of a run (owner_input_requests.block_site).
  owner_block_run_id = Column(String(64), nullable=True)
  # Monotone owner-request projection identity for closure confirmation.
  owner_requests_version = Column(Integer, nullable=False, default=0, server_default=text("0"))
  # A separate COLUMN still rewrites SQLite's entire overflow row on every
  # update. Keep streaming bytes in a separate ROW so saving a small snapshot
  # has constant cost as history grows. The writer still owns both atomically.
  live_snapshot = relationship(
    "ChatLiveAssistant", uselist=False, cascade="all, delete-orphan",
  )

  @property
  def live_assistant(self):
    return self.live_snapshot.snapshot if self.live_snapshot is not None else None

  @live_assistant.setter
  def live_assistant(self, value):
    if value is None:
      self.live_snapshot = None
    elif self.live_snapshot is None:
      self.live_snapshot = ChatLiveAssistant(snapshot=value)
    else:
      self.live_snapshot.snapshot = value

  # The one assistant transcript row allowed to own regenerable browser state.
  # Unlike `live_assistant`, this identity deliberately survives QuestionCommit:
  # a parked unanswered card is durable history but can still be preceded by a
  # stale browser replay after reconnect/restart. Start/steer snapshot writes
  # rotate it, terminal run closure clears it, and startup recovery rebuilds it
  # from the repaired open-question row. Keeping the scalar beside the JSON
  # blobs lets /runtime enforce that ownership without hydrating either blob.
  active_assistant_message_id = Column(String(128), nullable=True, default=None)
  # The AskUserQuestion this chat is currently parked on, or NULL. The single
  # durable source of truth for "a question is open": set when the card is
  # committed, cleared when it is answered or the turn ends, and KEPT across a
  # resumable pause (provider limit / planned restart). Position-independent, so
  # parallel tool/subagent output or a terminal error after the card never
  # hides that it is still open. Every read surface — including the lightweight
  # /runtime poll that never loads the transcript — trusts this column.
  pending_question_id = Column(String(64), nullable=True, default=None)
  # Rows marked `held` (a Stop kept them) wait for the owner's next send and
  # are not runnable: test `continuations.has_runnable_pending` when the
  # question is "is work waiting to run", not whether this list is empty.
  pending_messages = Column(JSON, nullable=False, default=list)
  # Advances in the same commit as every pending_messages write
  # (chat_writer._replace_pending) and travels with every response that
  # carries the queue, so a browser can ignore a list older than one it has
  # already seen.
  pending_revision = Column(Integer, nullable=False, default=0, server_default="0")
  # An app chat started with less reach than its app's role
  # ({"scope", "allow_tools"}; agent_roles.confined_role_for_chat). Set once
  # at creation and never changed; None runs with the app's own access.
  agent_access = Column(JSON, nullable=True, default=None)
  uploads = Column(JSON, nullable=False, default=list)
  deleted_at = Column(DateTime, nullable=True, default=None)
  session_id = Column(String(128), nullable=True, default=None)
  # Must stay in sync with providers.PROVIDER_NAMES.
  provider = Column(String(32), nullable=False, default="claude")
  # Per-chat overrides for the agent runtime (model, effort, future
  # fields like thinking budget). When null, the chat uses the global
  # default from /data/shared/agent-settings.json. Stored as JSON
  # rather than dedicated columns so new fields can land without a
  # migration. Read in `chat.py:_run_chat_impl` and merged over the
  # file-loaded defaults; written by `PATCH /api/chats/{id}` from the
  # composer popover's model picker (see `ChatSettingsPanel`).
  agent_settings_json = Column(JSON, nullable=True, default=None)
  # Set once on a branch (app.chat_branches): {"chat_id", "title",
  # "through_count", "fork"}. The shell draws "Branched from" after the first
  # `through_count` rows; `fork` names the source provider session and the
  # point in it the branch's first turn copies (None when it cannot).
  branch_origin = Column(JSON, nullable=True, default=None)
  # Where this chat's agent began in its shared project's room: {"access":
  # which stretch of sharing, "rows": how many transcript rows came before,
  # "run" and "cid": its first run and message (absent in older rows)}
  # (project_agent_access.place_in_room). Any other access makes it stale.
  room_start = Column(JSON, nullable=True, default=None)
  # Content-addressed system-prompt snapshot selected when this chat starts
  # its first turn. The provider receives the referenced bytes on every API
  # call (provider SDKs are stateless at that boundary), but Möbius never
  # recomposes installed-app fragments for an already-started chat. Installing,
  # updating, or uninstalling an app therefore affects only chats that
  # start afterwards. Nullable is the migration/empty-chat state: the first
  # turn snapshots it atomically before invoking a provider.
  system_prompt_snapshot_id = Column(String(64), nullable=True, default=None)
  # Per-chat policy for automatic recovery after provider limits. Initially
  # off because another attempt can consume paid usage.
  auto_resume_on_limit = Column(
    Boolean, nullable=False, default=False, server_default=false()
  )
  # Internal latch for continuing after a supervisor-authenticated planned
  # restart. This is NOT an owner preference — a Möbius-initiated restart
  # should always continue interrupted work, so it is on for every real chat
  # and there is no toggle. It is only ever cleared internally, by
  # delegations.mark_cancelled, so a cancelled delegated child cannot
  # resurrect itself when the boot sweep claims restart parks.
  auto_resume_on_restart = Column(
    Boolean, nullable=False, default=True, server_default=true()
  )
  # The latest Goal presentation the owner explicitly cleared. Goal history
  # remains on ChatRun for summaries, metrics, and audit; this chat-owned
  # pointer suppresses only that stable Goal identity. A later Goal receives a
  # different id and therefore becomes visible without resetting this field.
  dismissed_goal_id = Column(String(64), nullable=True, default=None)
  # Drawer pinning: NOT NULL = pinned, NULL = unpinned. Sort key for
  # the chats list — pinned rows render first, ordered by this
  # column DESC (newest pin at top of pinned group). PATCH
  # /api/chats/{id} accepts `pinned: bool` to toggle.
  pinned_at = Column(DateTime, nullable=True, default=None)
  # Owner filing: NOT NULL = archived. An archived chat is a complete, live
  # chat (history, runs, waits, helpers all untouched) that the drawer lists
  # under Archived instead of Recents and startup continuity skips. Unlike
  # deleted_at it never expires. See app.chat_archive for every transition.
  archived_at = Column(DateTime, nullable=True, default=None)
  # App that created this chat, when it was opened through the
  # app-attributed chat contract (design §1) rather than by the owner
  # in the shell. NULL = an ordinary owner chat. Set, this chat is
  # "owned" by that app: its token (and only its token, plus the owner)
  # may send to it, and app-driven turns are attributable + cappable
  # back to the app. The owner can always see + drive these chats; the
  # column is the actor tag, not an access fence against the owner.
  created_by_app_id = Column(
    Integer, ForeignKey("apps.id"), nullable=True, default=None
  )
  # Optional first-class Project membership. A project may contain any number
  # of chats (including none); each chat remains an ordinary Chat row so the
  # runtime, transcript, recovery, and provider paths stay shared.
  project_id = Column(
    String(64), nullable=True, default=None, index=True,
  )
  created_at = Column(DateTime, default=lambda: datetime.now(UTC))
  updated_at = Column(
    DateTime, default=lambda: datetime.now(UTC), onupdate=lambda: datetime.now(UTC)
  )
  # Advances ONLY when the OWNER sends a message into this chat (initial
  # send, a queued send, or a fast-forward/steer send). This is the drawer
  # ordering key, deliberately decoupled from `updated_at` — which usually
  # bumps on row writes (run markers, session id, the agent's auto-retitle)
  # and would otherwise re-sort the chat to the top on activity the owner did
  # not initiate. No onupdate here. Set on every chat: Recents sorts by it alone.
  activity_at = Column(
    DateTime, nullable=True, default=lambda: datetime.now(UTC)
  )



class ChatGoal(Base):
  """Durable intent. Execution failure never changes its outcome.

  ChatRun owns process lifetime; this row owns the obligation and current plan.
  Plan and outcome share one revision so completion cannot race a scope edit.
  """
  __tablename__ = "chat_goals"
  id = Column(String(64), primary_key=True)
  chat_id = Column(String(36), ForeignKey("chats.id", ondelete="CASCADE"), nullable=False, index=True)
  objective = Column(Text, nullable=False)
  status = Column(
    String(16), nullable=False, default="open", server_default="open", index=True,
  )
  plan_json = Column(JSON, nullable=True)
  hold_json = Column(JSON, nullable=True)
  # The texts a shared project's own agent wrote in this Goal, the only ones
  # it may read back (goals.as_agent_reads): {"access": which stretch of
  # sharing, "texts": {task id, or "" for the Goal: {field: text digest}}}.
  room_texts = Column(JSON, nullable=True)
  revision = Column(Integer, nullable=False, default=0, server_default="0")
  checkpoint = Column(Text, nullable=True)
  next_action = Column(Text, nullable=True)
  result = Column(Text, nullable=True)
  completion_run_id = Column(String(64), nullable=True, index=True)
  created_at = Column(DateTime, nullable=False, default=lambda: datetime.now(UTC))
  completed_at = Column(DateTime, nullable=True)


class ChatRun(Base):
  """Durable per-turn run record and persisted run-state authority.

  One row per turn, keyed by the in-memory run_token (which IS this row's
  `id` — the same identity the actor commands and the sink already carry, not
  a second one). A row left ``status == "running"`` by a process that died is an
  interrupted turn that boot reconciliation resolves. It also carries the
  per-run attribution one shared column never could (provider, cost, the
  initiating app), which the app-attributed-chat contract (077 §1) and the
  redacted chat-log read API (Capability B) build on.

  The writer creates and transitions this row in the same transaction as the
  transcript mutation that starts, parks, or completes a turn. Startup and
  runtime recovery therefore consume the exact same identity the live sink
  carries instead of maintaining a second per-chat status marker.
  """

  __tablename__ = "chat_runs"
  # Boot's agent-lifecycle reconcile compares exactly these columns for every
  # run. They sit after the large usage_json in each row, so without this
  # covering index SQLite reads every row and its overflow pages from a cold
  # disk on each restart (migration 0122 adds it to existing databases,
  # create_all to fresh ones).
  __table_args__ = (
    Index(
      "ix_chat_runs_lifecycle_snapshot",
      "id", "chat_id", "provider", "status", "started_at", "ended_at",
    ).ddl_if(dialect="sqlite"),
    # A chat's runs, newest last: "its latest run" is one step into this index
    # instead of a read and sort of all of them. It also serves every lookup by
    # chat_id alone (migration 0149 adds it to existing databases).
    Index("ix_chat_runs_latest", "chat_id", "started_at", "id"),
  )

  # The run_token, verbatim — one durable identity for the turn.
  id = Column(String(64), primary_key=True)
  # Stable identity for one logical turn across physical restart/resume runs.
  # A fresh turn points at itself; durable continuation markers inherit the
  # first physical run's id. Provider processes may come and go while this
  # value remains the join key used by delegation idempotency + Workflows.
  root_run_id = Column(
    String(64), nullable=True, index=True,
    default=lambda context: context.get_current_parameters().get("id"),
  )
  chat_id = Column(
    String(64), ForeignKey("chats.id"), nullable=False
  )
  # "running" while in flight; terminal outcomes are "completed" for a clean
  # turn, "failed" for a provider/setup error, "stopped" for process Stop
  # (not proof of Goal intent), and "interrupted" for crash/supersession recovery. Provider
  # limits additionally use the parked/resume_pending/parked_notified states.
  # A successfully drained planned restart reuses that retry path with
  # park_reason="restart"; an unplanned crash remains "interrupted".
  status = Column(String(16), nullable=False, default="running", index=True)
  # False proves this physical run has not crossed provider entry. The writer
  # commits True before invoking either runner; a crash after that commit is
  # ambiguous even with no transcript output. NULL preserves that ambiguity
  # for pre-admission-ledger runs upgraded from an older backend.
  provider_execution_admitted = Column(Boolean, nullable=True, default=False)
  # The exact ordinary Wait result set verified at provider entry. Success
  # cannot receipt a result that fired after this immutable prompt snapshot.
  admitted_wait_results_json = Column(JSON, nullable=True, default=None)
  # Exact dependency results admitted to this physical provider run.
  admitted_dependency_results_json = Column(JSON, nullable=True, default=None)
  # Proof that an owner send, rather than crash recovery, displaced this
  # never-entered Wait carrier. Its exact Goal can safely retry once.
  owner_superseded_by_run_id = Column(String(64), nullable=True, default=None)
  # Browser initiator, retained across physical recovery and delegation. NULL
  # means an ordinary local/owner run, never an implicit shared grant.
  # Upgraded databases may also keep a retired, unused browser_grant_epoch.
  browser_grant_id = Column(String(64), nullable=True, index=True)
  # Inclusive boundary of the peer-message page injected into this provider
  # admission. Both fields are NULL when no peer message was delivered. The
  # pair advances only after the provider call returns successfully. Admission
  # alone is intentionally insufficient: a launch exception must redeliver the
  # same oldest unseen page instead of losing it.
  peer_message_through_created_at = Column(DateTime, nullable=True, default=None)
  peer_message_through_id = Column(String(64), nullable=True, default=None)
  # NULL is pre-migration history. New provider admissions write False when no
  # peer context was present and True while an injected page still awaits a
  # successful provider return; only the latter blocks the start-time fallback.
  peer_message_delivery_pending = Column(Boolean, nullable=True, default=None)
  # Exact durable activity records included in this provider admission. The
  # provider-success acknowledgement uses these identities to mark helper
  # results incorporated without adding a synthetic user transcript row. It
  # remains populated after acknowledgement as the restart/idempotency audit.
  activity_delivery_json = Column(JSON, nullable=True, default=None)
  # Product-owned continuation control for a physical recovery run. The
  # provider still receives an ephemeral protocol prompt, but this durable
  # envelope keeps recovery identity out of Chat.messages/pending_messages so
  # it can never masquerade as owner speech or a queued owner send.
  continuation_json = Column(JSON, nullable=True, default=None)
  # Claimed before note-based size recovery makes any model call. This is
  # independent of continuation provenance: a direct owner run remains direct.
  note_recovery_attempted = Column(Boolean, nullable=False, default=False, server_default="0")
  # When direct owner input was accepted. Exact physical recovery inherits it;
  # automatic work and legacy runs have no evidence to override a later hold.
  owner_input_at = Column(DateTime, nullable=True, default=None)
  provider = Column(String(32), nullable=True, default=None)
  # Objective shown by the shell while this exact run is attached to a Goal.
  # This belongs to the run rather than the transcript tail: mid-turn owner
  # questions are steered into the same run and must not make the goal vanish
  # after a reload. NULL is an ordinary non-goal run.
  goal_objective = Column(Text, nullable=True, default=None)
  # Stable identity for one Goal across physical/logical run recovery.
  # Unlike root_run_id this survives a fresh provider turn after a restart or
  # question checkpoint. Explicit /goal starts mint a new identity; genuine
  # continuations inherit it.
  goal_id = Column(String(64), nullable=True, index=True, default=None)
  # Historical plan columns remain in existing databases, but have no runtime
  # mapping: plans and outcomes live solely on ChatGoal.
  # App that initiated this turn under the app-attributed-chat contract
  # (077 §1). NULL = an ordinary owner-driven turn. Reserved now so the
  # attribution lands on the run row, not retrofitted later.
  initiated_by_app_id = Column(
    Integer, ForeignKey("apps.id"), nullable=True, default=None
  )
  # The shared project in whose room this turn's agent ran, or NULL when it had
  # the owner's whole reach. It decides which peer notes a room may read: only
  # those its own project's rooms wrote (``agent_coordination``).
  room_project_id = Column(String(64), nullable=True, default=None)
  # Per-run provider cost. Rows created before usage telemetry remain NULL.
  cost_usd = Column(Float, nullable=True, default=None)
  # Provider session/thread id active for this run. This lets diagnostics
  # distinguish a fresh provider context from a resumed one without relying on
  # Chat.session_id, which is only the latest pointer.
  provider_session_id = Column(String(128), nullable=True, default=None)
  # True only for a turn that is guests' alone in a shared chat (no owner row,
  # Goal, wait, app or schedule): the only turn a guest's Stop may end. The
  # writer decides it from the starting rows and clears it when anyone else's
  # message is steered in.
  started_by_guests = Column(Boolean, nullable=True, default=None)
  # Provider-neutral per-turn totals. `input_tokens` means total context
  # processed for the turn, including cached input; the cache columns split
  # that total where the provider exposes the distinction. Raw/provider-
  # specific cumulative detail stays in usage_json for forward compatibility.
  input_tokens = Column(Integer, nullable=True, default=None)
  output_tokens = Column(Integer, nullable=True, default=None)
  cache_read_input_tokens = Column(Integer, nullable=True, default=None)
  cache_creation_input_tokens = Column(Integer, nullable=True, default=None)
  reasoning_output_tokens = Column(Integer, nullable=True, default=None)
  total_tokens = Column(Integer, nullable=True, default=None)
  model_context_window = Column(Integer, nullable=True, default=None)
  usage_json = Column(JSON, nullable=True, default=None)
  started_at = Column(DateTime, default=lambda: datetime.now(UTC))
  ended_at = Column(DateTime, nullable=True, default=None, index=True)
  # Provider rate/usage-limit parking (design §2.4). When a turn dies on a
  # provider limit, the run is PARKED instead of just cleared: `status` moves
  # to "parked", `parked_until` holds the bounded retry/check time (naive UTC, matching every
  # other DateTime here), and `park_reason` a short label ("rate_limit" /
  # "usage_limit" / …). Planned restarts also use this row with
  # park_reason="restart" and a due time of now. No separate state enum is
  # needed. The liveness checks read it via
  # `chat._parked_until_for_chat`; the periodic retry sweep notifies once at
  # `parked_until`; auto-resume may pass through the retryable
  # "resume_pending" state before the row becomes terminal. Null on every
  # non-parked run and on rows created before this column existed.
  parked_until = Column(DateTime, nullable=True, default=None)
  park_reason = Column(String(32), nullable=True, default=None)
  # Why an "interrupted" run ended (RUN_END_REASONS below). Observational
  # only: no lifecycle decision reads it, so it can explain a run without
  # changing what "interrupted" means to Goals, Waits or question parking.
  # NULL on other statuses and on rows interrupted before 0098_run_end_reason.
  end_reason = Column(String(32), nullable=True, default=None)
  # One-shot platform-authored intent identity for a planned restart. It only
  # authorizes replay when the frozen supervisor's root-owned boot ledger binds
  # the same nonce + exact run id to the current boot.
  restart_nonce = Column(String(128), nullable=True, default=None)


class ChatFailureActivity(Base):
  """Latest unacknowledged terminal failure for one owner-visible chat.

  The monotonic version makes opening a chat race-safe: acknowledging failure
  N can never hide a newer failure N+1 that lands while the request is in
  flight. Planned restart parks never enter this table.
  """

  __tablename__ = "chat_failure_activity"
  # The unseen ones, which every chat list reads; seen ones only accumulate
  # (migration 0149 adds it to existing databases).
  __table_args__ = (
    Index(
      "ix_chat_failure_activity_unseen", "chat_id", "activity_version",
      sqlite_where=text("unseen IS 1"),
    ).ddl_if(dialect="sqlite"),
  )

  chat_id = Column(
    String(64), ForeignKey("chats.id", ondelete="CASCADE"), primary_key=True,
  )
  run_id = Column(String(64), nullable=False)
  failed_at = Column(DateTime, nullable=False, default=now_naive_utc)
  activity_version = Column(
    Integer, nullable=False, default=1, server_default="1",
  )
  unseen = Column(Boolean, nullable=False, default=True, server_default=true())


class Delegation(Base):
  """Durable control plane for one delegated task.

  The child conversation is an ordinary hidden ``Chat`` and its
  physical execution state remains authoritative in ``ChatRun``. This row
  stores the persisted intent/policy needed to attach retries, constrain the
  SDK runner, and relate the child back to its parent logical run. Ordinary
  status is derived from the child run; retired source-attached work rows
  keep only their stored pre-run outcome.
  """

  __tablename__ = "delegations"
  __table_args__ = (
    Index("uq_delegations_goal_root_task", "parent_root_run_id", "goal_id",
          "task_key", unique=True, sqlite_where=text("goal_id IS NOT NULL"),
          postgresql_where=text("goal_id IS NOT NULL")),
    Index("uq_delegations_no_goal_root_task", "parent_root_run_id",
          "task_key", unique=True, sqlite_where=text("goal_id IS NULL"),
          postgresql_where=text("goal_id IS NULL")),
    # The helpers whose current result has not reached their parent: a handful,
    # however many helpers have finished. Its second line is
    # delegations.current_result_undelivered; SQLite uses the index only while
    # the two match (migration 0149 adds it to existing databases).
    Index("ix_delegations_owed_result", "cancelled_at", "source_work_id", "parent_chat_id",
          sqlite_where=text(
            "notify_parent_on_complete IS 1 "
            "AND (delivered_run_id IS NULL OR delivered_run_id != latest_run_id)"
          )).ddl_if(dialect="sqlite"),
  )

  id = Column(String(64), primary_key=True)
  # Ordinary agent delegation is parent-chat-owned. Apps may still own their
  # separately submitted work, whose lifecycle retains app deletion guards.
  app_id = Column(Integer, ForeignKey("apps.id"), nullable=True, index=True)
  parent_chat_id = Column(
    String(64), ForeignKey("chats.id"), nullable=False, index=True
  )
  # References the first physical run by value. Kept free of an FK so durable
  # audit history can outlive an unusual run-row repair without orphaning the
  # child chat or weakening the idempotency key.
  parent_root_run_id = Column(String(64), nullable=False, index=True)
  # Ownership at spawn, or an explicit same-chat Goal/task adoption while live.
  # NULL legacy ambiguity must never attach to a later Goal.
  goal_id = Column(String(64), nullable=True, index=True)
  # Snapshot the spawning physical run's browser initiator. A logical Goal can
  # span later physical turns with different human participants.
  # Upgraded databases may also keep a retired, unused browser_grant_epoch.
  browser_grant_id = Column(String(64), nullable=True, index=True)
  task_key = Column(String(128), nullable=False)
  # The parent Goal plan task this helper works on, recorded at spawn. The
  # helper's name is free; this is what places it under its task.
  goal_task_id = Column(String(128), nullable=True, default=None)
  child_chat_id = Column(
    String(64), ForeignKey("chats.id"), nullable=False, unique=True, index=True
  )
  # The child's newest ChatRun by (started_at, id); NULL before its first.
  # Database triggers maintain it for every writer (migration 0149), so finding
  # the results still owed never looks up every past helper's runs. Compare it
  # in SQL: a loaded row keeps the value it was read with.
  latest_run_id = Column(String(64), FetchedValue(), nullable=True)
  provider = Column(String(32), nullable=False)
  model = Column(String(256), nullable=True)
  effort = Column(String(32), nullable=True)
  scope = Column(String(16), nullable=False)
  cwd = Column(String(1024), nullable=False)
  prompt_sha256 = Column(String(64), nullable=False)
  # Prompt bytes are retained only across the narrow commit-to-ChatRun startup
  # gap. Once the writer creates the first physical run, the immutable digest
  # above and child transcript are sufficient and this transient recovery copy
  # is cleared.
  startup_prompt = Column(Text, nullable=True, default=None)
  created_at = Column(DateTime, nullable=False, default=lambda: now_naive_utc())
  cancelled_at = Column(DateTime, nullable=True, default=None)
  # Unfinished legacy read helpers stay in history but cannot resume as trusted work.
  interrupted_at = Column(DateTime, nullable=True, default=None)
  # Opt-in: the parent explicitly waits for this result and may receive one
  # non-message activity checkpoint after the child settles. Off by default so
  # pre-existing rows and pure-poll submitters never get a surprise turn.
  notify_parent_on_complete = Column(
    Boolean, nullable=False, default=False
  )
  # A helper produces one result per child run: a follow-up (message_agent)
  # starts a new run and so owes a new result. Delivery is therefore recorded
  # as the child ChatRun id whose result reached the parent, never as a flag on
  # the helper: a record naming an earlier run can never cover a later result.
  # The current result is owed while the latest child run differs from this.
  # Depending on the workflow, delivery may mean provider admission, an owner
  # notification, or a historical terminal delivery; it is not proof that an
  # agent incorporated the result. See delegations.current_result_undelivered.
  delivered_run_id = Column(String(64), nullable=True, default=None)
  # Exact acceptance evidence for one result. Only terminal Finalize records
  # it, in the same commit as the assistant response which incorporated the
  # admitted helper envelope. Historical deliveries remain NULL/unknown.
  # (The retired parent_woken_at/result_incorporated_at timestamp columns stay
  # in the table unmapped because a baked fallback platform may still map them.)
  incorporated_run_id = Column(String(64), nullable=True, default=None)
  # The child ChatRun that was this helper's latest when a parent's Stop
  # reached it. While that run is still the latest, the Stop holds: nothing
  # automatic may start the helper and its result does not wake its parent.
  # An explicit act (the parent's answer, a follow-up, the owner's message)
  # starts a newer run, so this stops matching; only an explicit retry of the
  # same parked attempt clears it. NULL means no Stop reached the helper;
  # delegations.STOP_BEFORE_FIRST_RUN means it had no run yet and is held with
  # the helper above it. See delegations.held_at_stop_boundary.
  stop_boundary_run_id = Column(String(64), nullable=True, default=None)
  # The question whose answer, accepted while that Stop held the helper, is
  # its explicit resume. A later Stop clears it in its own commit; the start
  # that admits the answer claims it in the commit that creates the run, so
  # the two are ordered on this row. See delegations.admitted_under_stop_hold.
  stop_resume_question_id = Column(String(64), nullable=True, default=None)
  # Retired: source-attached contribution preparation jobs, started from the
  # chat Changes panel, belonged to the source chat without a ChatRun there.
  # Nothing creates them any more; the columns stay mapped so stored history
  # keeps its status projection, stays out of generic startup and parent-wake
  # paths, and still names its project roots for source-chat discovery.
  source_work_id = Column(String(64), nullable=True, unique=True, index=True)
  source_work_intent = Column(String(32), nullable=True, default=None)
  source_work_context_app_id = Column(
    Integer, ForeignKey("apps.id"), nullable=True, index=True
  )
  source_work_envelope = Column(JSON, nullable=True, default=None)
  source_work_status = Column(String(32), nullable=True, default=None)
  source_work_result = Column(Text, nullable=True, default=None)
  source_work_active_chat_id = Column(
    String(64), nullable=True, unique=True, index=True
  )


class DelegationQuestion(Base):
  """One helper's correlated question to its parent; immutable after insert.

  A physical child run may ask at most once (``asking_run_id`` is unique), so
  a retried ask returns this same receipt. ``answer_run_id`` is reserved up
  front: the parent's answer starts exactly that deterministic continuation
  run, so the run's existence is the durable proof the question was answered
  and a retried answer can only attach to it. Whether the question is still
  open is derived from the child's runs (see ``delegations.open_question``),
  never stored. Rows reference their Delegation by value, like
  ``Delegation.parent_root_run_id``, so a fallback platform that does not map
  this table can still purge delegations.
  """

  __tablename__ = "delegation_questions"

  id = Column(String(64), primary_key=True)
  delegation_id = Column(String(64), nullable=False, index=True)
  child_chat_id = Column(String(64), nullable=False)
  # Logical root of the asking run; restart continuations keep it.
  root_run_id = Column(String(64), nullable=False)
  asking_run_id = Column(String(64), nullable=False, unique=True)
  answer_run_id = Column(String(64), nullable=False, unique=True)
  question = Column(Text, nullable=False)
  options_json = Column(JSON, nullable=False, default=list)
  created_at = Column(DateTime, nullable=False, default=lambda: now_naive_utc())


class ChatWait(Base):
  """One durable declared wait: resume this chat when a condition is met.

  Replaces the anti-pattern of an agent promising a continuation in prose and
  ending the turn with nothing recorded. The row is the promise: a supervisor
  loop runs the check on its interval and resumes the same chat through the
  programmatic-turn boundary when the condition passes or the deadline expires.
  Restart-immune by construction — no live process owns the wait.

  The table itself was introduced additively through ``create_all``. Later
  fields still need numbered migrations because ``create_all`` does not alter
  an existing table; ``condition_owner`` is added by migration 0026.
  """

  __tablename__ = "chat_waits"
  # Finished waits whose result is still owed, for chat_waits._FIRED_UNDELIVERED:
  # a chat list looks at these few, not every past wait. Status comes last: an
  # index led by it ties with the one on status alone, and SQLite then takes
  # either (migration 0149 adds this one to existing databases).
  __table_args__ = (
    Index("ix_chat_waits_undelivered", "resume_delivered_at", "result_disposition", "status"),
  )

  id = Column(String(64), primary_key=True)
  chat_id = Column(
    String(64), ForeignKey("chats.id"), nullable=False, index=True
  )
  # The physical run that declared the wait; audit only, kept FK-free so the
  # wait survives unusual run-row repair.
  created_by_run_id = Column(String(64), nullable=True, default=None)
  description = Column(String(500), nullable=False)
  # The system/person expected to make the condition true. This is distinct
  # from the durable checker (always Möbius) and makes an internal handoff
  # honest: a monitor must name an acknowledged executor before it can imply
  # that work is happening elsewhere. Nullable only for pre-migration rows.
  condition_owner = Column(String(160), nullable=True, default=None)
  # `command`: met when the read-only check command exits 0.
  # `timer`: met when `due_at` passes.
  kind = Column(String(32), nullable=False)
  command = Column(Text, nullable=True, default=None)
  # Typed product waits keep their bounded, server-authored condition here.
  # Command/timer rows leave it NULL. Platform Restart waits retain the action
  # identity and originating boot; a later ready boot wakes the owning chat.
  condition_json = Column(JSON, nullable=True, default=None)
  # The declaring physical/logical execution identities are captured at
  # declaration time.  A later Goal dismissal or physical retry therefore
  # cannot make a shared activation wake attach to the wrong work.
  root_run_id = Column(String(64), nullable=True, default=None, index=True)
  goal_id = Column(String(64), nullable=True, default=None, index=True)
  linked_question_id = Column(
    String(64), nullable=True, default=None, unique=True, index=True,
  )
  action_approved_at = Column(DateTime, nullable=True, default=None)
  due_at = Column(DateTime, nullable=True, default=None)
  interval_secs = Column(Integer, nullable=False, default=300)
  # Command/timer waits never rot silently: on deadline the chat is woken with
  # `deadline_expired` so the agent decides what to do next. Platform
  # activation rows share this required legacy storage column but deliberately
  # do not expose or enforce it; their owner card remains until answer,
  # cancellation, or a later ready boot.
  deadline_at = Column(DateTime, nullable=False)
  # armed -> met | expired | failed | cancelled. `failed` means the check
  # itself broke (distinct from a valid silent exit-1 "not yet"). Terminal
  # rows are kept for audit.
  status = Column(String(16), nullable=False, default="armed", index=True)
  next_check_at = Column(DateTime, nullable=False, index=True)
  checks_count = Column(Integer, nullable=False, default=0)
  last_exit_code = Column(Integer, nullable=True, default=None)
  last_output = Column(Text, nullable=True, default=None)
  last_checked_at = Column(DateTime, nullable=True, default=None)
  met_at = Column(DateTime, nullable=True, default=None)
  cancelled_at = Column(DateTime, nullable=True, default=None)
  # Ordinary results are acknowledged only by a successful exact-Goal run.
  # Activation retains its separate scheduling receipt. Old ambiguous latches
  # are preserved as legacy_consumed, never invented provider receipts.
  resume_delivered_at = Column(DateTime, nullable=True, default=None)
  result_disposition = Column(String(32), nullable=True, default=None)
  result_disposed_at = Column(DateTime, nullable=True, default=None)
  received_run_id = Column(String(64), nullable=True, default=None)
  created_at = Column(DateTime, nullable=False, default=lambda: now_naive_utc())


class PlatformBootSnapshot(Base):
  """Immutable ready-boot receipt captured after DB/writer readiness.

  Source identity remains useful audit context, but Restart waits care only
  that a different boot became ready. The resumed agent verifies its work.
  ``loaded_files_json`` remains for backward-compatible historical rows.
  """

  __tablename__ = "platform_boot_snapshots"

  boot_id = Column(String(160), primary_key=True)
  source_kind = Column(String(32), nullable=False)
  source_sha = Column(String(64), nullable=True, default=None)
  loaded_files_json = Column(JSON, nullable=False, default=dict)
  service_ready = Column(Boolean, nullable=False, default=False)
  captured_at = Column(DateTime, nullable=False, default=lambda: now_naive_utc())


class ChatSessionLink(Base):
  """Append-only provider-session -> chat identity map (subagent observability).

  One row per (provider, session_id) the runner has ever persisted for a chat.
  The invariant is append-only: a first sighting inserts, a re-sighting only
  bumps ``last_seen_at``, and nothing on the normal path deletes a row (they
  ride the chat's hard-purge, same as ``chat_runs``).

  This is deliberately NOT ``Chat.session_id``. That column holds only the
  CURRENT session and is wiped whenever the owner switches providers (a Claude
  session id is not a valid Codex thread id, so the switch NULLs it in
  ``routes/chats.py``) or a session otherwise resets. Once that live pointer
  moves on, the old session id is unrecoverable from ``Chat``. This map never
  forgets, so an observer can resolve any session id a chat was ever seen under
  back to that chat — across provider switches and session resets.

  Composite PK ``(provider, session_id)``: a session id is unique within a
  provider, and one chat legitimately accumulates several rows over its life (a
  fresh Claude session, a Codex thread after a switch, a re-resumed id). All
  writes go through ``session_links.record_session_link`` — do not insert here
  directly.

  ``create_all`` builds this table on the next boot — a new table needs no ALTER
  migration (see ``schema_migrations.run_migrations``); existing
  rows are untouched.
  """

  __tablename__ = "chat_session_links"

  provider = Column(String(32), primary_key=True)
  session_id = Column(String(128), primary_key=True)
  chat_id = Column(
    String(64), ForeignKey("chats.id"), nullable=False, index=True
  )
  # Naive UTC to match SQLite's DATETIME round-trip (see timeutil.now_naive_utc),
  # so `last_seen_at DESC` ordering compares like-for-like values. Both stamps
  # are set explicitly by record_session_link; these defaults are the safety net.
  first_seen_at = Column(DateTime, default=lambda: now_naive_utc())
  last_seen_at = Column(DateTime, default=lambda: now_naive_utc())
  # Set once Möbius must never resume this session: its own provider history
  # teaches an instruction the platform has since withdrawn, so resuming it
  # would keep the model following that instruction. The chat's next turn
  # starts a fresh session instead (see ``session_links.resume_retired``).
  resume_retired_at = Column(DateTime, nullable=True)


class ProviderAvailability(Base):
  """Per-provider quota/availability signal for background provider selection.

  One row per provider. ``limited_until`` (naive UTC) is set when a turn on
  that provider parks on a usage/rate limit. It uses the bounded
  ``ChatRun.parked_until`` retry check, never an unbounded reported reset.
  Passing this deadline permits
  selection again; only a successful call proves restored availability.
  ``unavailable_reason`` records which limit parked it (``usage_limit`` /
  ``rate_limit``) for observability.

  Written ONLY inside the ``chat_writer`` actor (``_park_run`` sets it; an
  explicit provider-success acknowledgement clears an older signal) so the
  single serialized writer owns it; read by
  ``background_agents.resolve_background_provider``.

  ``create_all`` builds this table on the next boot — a new table needs no ALTER
  migration.
  """

  __tablename__ = "provider_availability"

  provider = Column(String(32), primary_key=True)
  limited_until = Column(DateTime, nullable=True, default=None)
  unavailable_reason = Column(String(32), nullable=True, default=None)
  updated_at = Column(DateTime, default=lambda: now_naive_utc())


class AgentLifecycleEvent(Base):
  """Append-only normalized lifecycle milestones for spawned helpers.

  Provider-native identifiers and timestamps are retained for audit, while
  ``agent_id`` is the stable cross-provider identity exposed to Workflows.
  Prompt bodies never belong here; summaries are bounded and scrubbed by
  ``agent_lifecycle.normalize_chat_event`` before insertion.

  ``agent_id`` identifies a logical provider thread/task; ``activation_id``
  identifies one use inside a root ChatRun. ``event_key`` is the unique fact
  idempotency key. ``id`` is the AUTOINCREMENT ingestion cursor used only for
  incremental API reads and is never reused after tail deletion.
  """

  __tablename__ = "agent_lifecycle_events"
  __table_args__ = {"sqlite_autoincrement": True}

  id = Column(Integer, primary_key=True, autoincrement=True)
  event_key = Column(String(64), nullable=False, unique=True, index=True)
  chat_id = Column(
    String(64), ForeignKey("chats.id"), nullable=False, index=True
  )
  chat_run_id = Column(
    String(64), ForeignKey("chat_runs.id"), nullable=True, index=True
  )
  provider = Column(String(32), nullable=False)
  provider_session_id = Column(String(160), nullable=True)
  provider_agent_id = Column(String(160), nullable=False)
  agent_id = Column(String(70), nullable=False, index=True)
  # ``stable_activation_id`` is ``activation-`` (11 chars) plus a 64-char
  # SHA-256 digest. Keep the declared width exact: SQLite does not enforce a
  # VARCHAR length, but PostgreSQL does.
  activation_id = Column(String(75), nullable=False, index=True)
  parent_agent_id = Column(String(70), nullable=True, index=True)
  parent_activation_id = Column(String(75), nullable=True, index=True)
  parent_kind = Column(String(16), nullable=False, default="unknown")
  parent_source_id = Column(String(160), nullable=True)
  event_type = Column(String(32), nullable=False)
  state = Column(String(16), nullable=False)
  agent_type = Column(String(64), nullable=True)
  summary = Column(Text, nullable=True)
  occurred_at = Column(DateTime, nullable=True)
  observed_at = Column(DateTime, nullable=False, default=lambda: now_naive_utc())
  time_quality = Column(String(16), nullable=False, default="observed")
  source = Column(String(32), nullable=False, default="runner")
  source_event_id = Column(String(160), nullable=True)


class ChatRunUpdate(Base):
  """Append-only cursor stream of root ChatRun snapshots for lifecycle consumers.

  A helper event cursor cannot reveal a later root-run status change, while
  returning every historical run on each poll is unbounded. This companion
  stream gives those changes their own never-reused incremental cursor. Its
  run id is deliberately not an FK: a final ``deleted`` tombstone must outlive
  rollback of a speculative ChatRun so consumers can remove the prior snapshot.
  """

  __tablename__ = "chat_run_updates"
  __table_args__ = {"sqlite_autoincrement": True}

  id = Column(Integer, primary_key=True, autoincrement=True)
  chat_id = Column(
    String(64), ForeignKey("chats.id"), nullable=False, index=True
  )
  chat_run_id = Column(
    String(64), nullable=False, index=True
  )
  provider = Column(String(32), nullable=True)
  status = Column(String(16), nullable=False)
  started_at = Column(DateTime, nullable=True)
  ended_at = Column(DateTime, nullable=True)
  observed_at = Column(DateTime, nullable=False, default=lambda: now_naive_utc())


def _append_agent_lifecycle_run_update(_mapper, connection, run) -> None:
  """Record every inserted/updated ChatRun snapshot in the same transaction."""
  connection.execute(ChatRunUpdate.__table__.insert().values(
    chat_id=run.chat_id,
    chat_run_id=run.id,
    provider=run.provider,
    status=run.status,
    started_at=run.started_at,
    ended_at=run.ended_at,
    observed_at=now_naive_utc(),
  ))


def _append_agent_lifecycle_run_tombstone(_mapper, connection, run) -> None:
  """Keep cursor consumers honest when a speculative ChatRun is rolled back."""
  connection.execute(ChatRunUpdate.__table__.insert().values(
    chat_id=run.chat_id,
    chat_run_id=run.id,
    provider=run.provider,
    status="deleted",
    started_at=run.started_at,
    ended_at=run.ended_at or now_naive_utc(),
    observed_at=now_naive_utc(),
  ))


# Every way a run can end as "interrupted". Keep this the single vocabulary so
# a report can group by it.
RUN_END_REASONS = frozenset((
  "owner_input",          # turn ended to wait on a saved owner card
  "activation",           # turn ended for an approved restart/activation
  "restart_drain",        # a planned restart drained the live turn
  "server_restart",       # the server stopped mid-turn (found on boot)
  "superseded",           # a new turn started while this row was still open
  "provider_switch",      # a provider handoff retired the run
  "dependency_withdrawn", # its Goal dependency result was withdrawn
  "wait_withdrawn",       # its never-admitted Wait follow-up was withdrawn
  "chat_deleted",         # the chat was deleted mid-turn
  "recovered",            # the turn wedged and was closed by recovery
))


def _warn_unexplained_interruption(_mapper, _connection, run) -> None:
  """Make a new interrupted path that forgot its reason visible in the log.

  Only the transition counts: rows interrupted before end_reason existed stay
  NULL and may still be updated for unrelated reasons without a warning.
  """
  if run.status != "interrupted" or run.end_reason in RUN_END_REASONS:
    return
  if sa_inspect(run).attrs.status.history.has_changes():
    logging.getLogger(__name__).warning(
      "run %s interrupted without a known end_reason (%r)", run.id, run.end_reason,
    )


event.listen(ChatRun, "before_insert", _warn_unexplained_interruption)
event.listen(ChatRun, "before_update", _warn_unexplained_interruption)
event.listen(ChatRun, "after_insert", _append_agent_lifecycle_run_update)
event.listen(ChatRun, "after_update", _append_agent_lifecycle_run_update)
event.listen(ChatRun, "before_delete", _append_agent_lifecycle_run_tombstone)


class ChatEmbedGrant(Base):
  """One-time bootstrap grant and its revocable embedded-chat session.

  The browser receives the random grant secret once; only its SHA-256 digest is
  stored here. Exchange atomically stamps ``consumed_at`` and ``session_id``,
  closing bootstrap replay. The short-lived session JWT points back to this row
  so revocation/expiry and the live app/chat bindings are enforced on every
  request instead of trusting browser frame metadata.

  Migration ``0116`` rebuilt it when project members became embedders; its
  rows only ever hold short-lived sessions.
  """

  __tablename__ = "chat_embed_grants"

  # Monotonic creation order is security-relevant for refresh handoff: a slow
  # older exchange must never supersede a newer successfully exchanged grant.
  id = Column(Integer, primary_key=True, autoincrement=True)
  token_hash = Column(String(64), nullable=False, unique=True, index=True)
  # Who embeds the chat: an app (``app_id`` with its install nonce), or a
  # project member opening their own or a shared member chat
  # (``project_member_id``; ``project_guest_chats``). Exactly one is set; a
  # removed member's row is revoked, so it never needs an epoch of its own.
  app_id = Column(Integer, ForeignKey("apps.id"), nullable=True, index=True)
  app_nonce = Column(String(64), nullable=True)
  project_member_id = Column(
    String(64), ForeignKey("project_members.id", ondelete="CASCADE"),
    nullable=True, index=True,
  )
  # Or a shared chat's guest (``chat_shares``), writing in the owner's own
  # chat. Added by migration 0145_chat_embed_guest_member; every embed check
  # tests it first, so a guest's grant is never read as the owner's reader view.
  chat_share_member_id = Column(
    String(64), ForeignKey("chat_share_members.id", ondelete="CASCADE"),
    nullable=True, index=True,
  )
  chat_id = Column(
    String(64), ForeignKey("chats.id"), nullable=False, index=True
  )
  instance_id = Column(String(160), nullable=False, index=True)
  owner_epoch = Column(Integer, nullable=False)
  # The opener's browser lineage (browser_access.BrowserLineage). Upgraded
  # databases may also keep a retired, unused browser_grant_epoch.
  browser_grant_id = Column(String(64), nullable=True)
  browser_session_id = Column(String(64), nullable=True)
  # The minting app token's agent lineage (deps.Principal), carried into the
  # session so an embed opened by a helper or agent never becomes owner input.
  # All NULL for an embed the owner opened.
  delegation_id = Column(String(64), nullable=True)
  delegation_chat = Column(String(64), nullable=True)
  via_agent_chat = Column(String(64), nullable=True)
  # The app acceptance (app_consent.session_id) the embed was opened under. As
  # with an app token's claim, a later acceptance never revives this session.
  consent_id = Column(String(64), nullable=True)
  role = Column(String(32), nullable=False, default="participant")
  operations_json = Column(JSON, nullable=False, default=list)
  created_at = Column(DateTime, nullable=False, default=lambda: datetime.now(UTC))
  expires_at = Column(DateTime, nullable=False, index=True)
  consumed_at = Column(DateTime, nullable=True, default=None)
  session_id = Column(String(64), nullable=True, unique=True, index=True)
  session_expires_at = Column(DateTime, nullable=True, default=None, index=True)
  revoked_at = Column(DateTime, nullable=True, default=None, index=True)


class InstallPassGrant(Base):
  """Opaque, one-use bridge into an iOS Home Screen app.

  Only a SHA-256 digest of the browser-visible random secret is stored. The
  row binds that secret to one app and owner epoch; redemption atomically
  stamps ``consumed_at`` before a fresh short session is minted. A restart
  therefore cannot make a spent pass usable again.

  This is a new table, so ``create_all`` adds it to existing installations.
  """

  __tablename__ = "install_pass_grants"

  id = Column(Integer, primary_key=True, autoincrement=True)
  token_hash = Column(String(64), nullable=False, unique=True, index=True)
  app_id = Column(Integer, ForeignKey("apps.id"), nullable=False, index=True)
  owner_epoch = Column(Integer, nullable=False)
  created_at = Column(DateTime, nullable=False, default=now_naive_utc)
  expires_at = Column(DateTime, nullable=False, index=True)
  consumed_at = Column(DateTime, nullable=True, default=None, index=True)


class MobiusLoginHandoffGrant(Base):
  """Durable one-use boundary for the mobius.you browser handoff.

  The short-lived signed cookie carries a random ``jti``; only its SHA-256
  digest is stored. Consumption is an atomic NULL-to-timestamp transition, so
  neither a backend restart nor concurrent workers can make one handoff mint
  more than one owner session.

  This is a new table, so ``create_all`` adds it to existing installations.
  """

  __tablename__ = "mobius_login_handoff_grants"

  id = Column(Integer, primary_key=True, autoincrement=True)
  token_hash = Column(String(64), nullable=False, unique=True, index=True)
  owner_id = Column(Integer, ForeignKey("owner.id"), nullable=False, index=True)
  owner_epoch = Column(Integer, nullable=False)
  created_at = Column(DateTime, nullable=False, default=now_naive_utc)
  expires_at = Column(DateTime, nullable=False, index=True)
  consumed_at = Column(DateTime, nullable=True, default=None, index=True)


class OwnerGrant(Base):
  """The owner's own confirmation of one sensitive action, spent at most once.

  Minted only by the shell with the owner's bearer, after its own confirm
  sheet; bound to an app, an action and the exact request (``binding_sha256``,
  see ``owner_grants``). It carries no secret and is never given to an app:
  the matching request finds it by that binding. The owner epoch and the app's
  token nonce are stored so signing out everywhere or reinstalling the app
  kills it.

  This is a new table, so ``create_all`` creates it on existing installations
  without an ALTER migration.
  """

  __tablename__ = "owner_grants"
  __table_args__ = (Index("ix_owner_grants_binding", "app_id", "action", "binding_sha256"),)

  id = Column(Integer, primary_key=True, autoincrement=True)
  owner_epoch = Column(Integer, nullable=False)
  # No foreign key: a hard delete of the app must not need grant cleanup, and
  # the nonce already voids a grant for a reinstalled app.
  app_id = Column(Integer, nullable=False)
  app_nonce = Column(String(64), nullable=False)
  action = Column(String(32), nullable=False)
  binding_sha256 = Column(String(64), nullable=False)
  # What the owner saw: the digest of the binding and the sheet's words.
  seen_sha256 = Column(String(64), nullable=False)
  created_at = Column(DateTime, nullable=False, default=now_naive_utc)
  expires_at = Column(DateTime, nullable=False, index=True)
  consumed_at = Column(DateTime, nullable=True, default=None)
  consumed_by = Column(String(160), nullable=True, default=None)


class App(Base):
  """A mini-app created and managed by the agent."""

  __tablename__ = "apps"
  __table_args__ = (
    CheckConstraint(
      "length(trim(slug)) > 0", name="ck_apps_slug_nonempty",
    ),
    CheckConstraint(
      "length(trim(source_dir)) > 0", name="ck_apps_source_dir_nonempty",
    ),
  )

  id = Column(Integer, primary_key=True, index=True)
  name = Column(String(128), nullable=False)
  description = Column(Text, nullable=False, default="")
  jsx_source = Column(Text, nullable=False, default="")
  compiled_path = Column(String(512), nullable=False, default="")
  # URL slug for the public standalone surface at /apps/<slug>/. Unique
  # across apps. Derived from `name` at creation time via the same
  # slugify rule as `source_dir`, with a numeric suffix on collision
  # (e.g. `snake-2`) so a user creating two apps with the same name
  # doesn't get a unique-constraint failure. Stable across renames —
  # the slug pins the install identity (manifest `id`), and changing
  # it after a user has installed the standalone PWA would orphan
  # their home-screen icon.
  slug = Column(String(128), nullable=False, unique=True, index=True)
  # Per-app secret stamped into every app-scoped token at mint and
  # verified on each request (deps._enforce_app_scope). It rotates with
  # the row: a freshly-created app gets a fresh random nonce, so a token
  # minted for a DELETED app can't authenticate against a DIFFERENT app
  # that later reused its SQLite integer id (which `INTEGER PRIMARY KEY`
  # does, lacking AUTOINCREMENT). Nullable only because the additive
  # migration added it before backfilling existing rows; every row has one.
  token_nonce = Column(
    String(32), nullable=True, default=lambda: secrets.token_hex(16)
  )
  # This installation's identity, set when the row is created and never
  # changed: trash, recover, a data wipe and updates keep it, unlike
  # ``token_nonce``. The key vault stores it in every app grant, and the server
  # attests it with each app caller (``app:<id>:<install_id>``), so a grant can
  # only ever be used by the installation it was given to, even after SQLite
  # reuses the id. Nullable only so a release without the column can still
  # insert rows; key_vault gives such a row one at the next start.
  install_id = Column(
    String(32), nullable=True, unique=True, index=True, default=lambda: secrets.token_hex(16)
  )
  # URL the app was installed from (manifest URL passed to
  # POST /api/apps/install). Null for user-built apps that didn't
  # come through the install endpoint. The install endpoint matches
  # by this for update-vs-install discrimination — slug collisions
  # between user-built apps and store-installed apps are tolerated
  # because allocate_unique_slug just picks the next free suffix.
  manifest_url = Column(String(1024), nullable=True, index=True)
  # Immutable package identity declared by the app publisher. Names, slugs,
  # repository locations, and owners may all change while this value keeps the
  # same local row and id-keyed storage attached. Nullable only for packages
  # installed before the identity contract existed and for owner-built apps.
  package_id = Column(String(128), nullable=True, unique=True, index=True)
  # Provider-owned immutable source identity (for example ``github:1354986466``).
  # ``manifest_url`` remains the current fetch locator; it is deliberately not
  # the trust identity because repository paths can be renamed or transferred.
  source_identity = Column(String(256), nullable=True, index=True)
  # Stable app-service contract name. Unlike ``slug``, this is not a product or
  # source-directory identity and therefore survives app renames. Null means
  # the app exposes no accepted service (or predates this migration).
  service_id = Column(String(128), nullable=True, unique=True, index=True)
  # Public manifest URL the owner explicitly attached for distributing this app.
  # Kept separate from `manifest_url`: the latter is install/update identity,
  # while a locally-built app may be published later without becoming a
  # Store-managed install or changing how its source updates are reconciled.
  published_manifest_url = Column(String(1024), nullable=True, default=None)
  # Hosted anonymous use is a snapshot, not a live flag. These fields bind the
  # exact immutable module and reviewed public network contract that the owner
  # published. Later source/capability changes therefore remain private until
  # the owner explicitly publishes an update.
  public_name = Column(String(255), nullable=True, default=None)
  public_bundle_path = Column(String(512), nullable=True, default=None)
  public_bundle_digest = Column(String(64), nullable=True, default=None)
  public_source_commit = Column(String(64), nullable=True, default=None)
  public_access_contract = Column(JSON, nullable=True, default=None)
  public_access_digest = Column(String(64), nullable=True, default=None)
  public_token_nonce = Column(String(32), nullable=True, default=None)
  public_published_at = Column(DateTime, nullable=True, default=None)
  # Soft-delete tombstone. Uninstall sets this instead of dropping the row, so
  # the source tree AND the id-keyed runtime storage tree survive — a reinstall
  # (matched by manifest_url) or POST /{id}/recover then revives the SAME id +
  # data instead of orphaning it under a freed integer id. Mirrors
  # Chat.deleted_at; hard-purged after APP_SOFT_DELETE_TTL. See feature 110.
  deleted_at = Column(DateTime, nullable=True, default=None)
  # The manifest's declared version that is currently installed (e.g.
  # "1.7.0"). Stamped on every clean install/update from the manifest;
  # left unchanged on a per-app-git conflict (the served code stays at
  # the old version). Null for user-built apps that never came through
  # the install endpoint, and for rows installed before this column
  # existed (they backfill on their next update). Exposed in AppOut so
  # the store reads the installed version authoritatively rather than
  # from a private side-map it can only populate for its own installs —
  # which is what made out-of-band installs read as "version unknown".
  version = Column(String(32), nullable=True, default=None)
  # Optional manifest-declared standalone PWA colors. Installed apps can
  # declare these in mobius.json so the OS splash/status bar and the
  # standalone loading shell match the app body instead of guessing from the
  # icon. Null falls back to the legacy icon-derived color.
  theme_color = Column(String(16), nullable=True, default=None)
  background_color = Column(String(16), nullable=True, default=None)
  # Optional manifest-declared PWA display mode (web-manifest `display`:
  # "standalone" | "fullscreen" | "minimal-ui" | "browser"). Drives the
  # served per-app manifest's `display`. Null falls back to "standalone".
  # A game declares "fullscreen" so the installed PWA launches with no OS
  # status bar and paints under the phone notch/cutout.
  display = Column(String(16), nullable=True, default=None)
  # Accepted package icon normalized from the manifest declaration.
  icon_png = Column(LargeBinary, nullable=True, default=None)
  # Owner-chosen home-screen artwork is an explicit override, not a second
  # writer racing the manifest-owned package icon.
  icon_override_png = Column(LargeBinary, nullable=True, default=None)
  # Lightweight response projection: advertise a canonical icon reference
  # without hydrating either blob into drawer/catalog queries.
  has_icon = column_property(or_(
    icon_override_png.isnot(None), icon_png.isnot(None),
  ))

  @property
  def effective_icon_png(self) -> bytes | None:
    """The owner override when present, otherwise the accepted package icon."""
    return (
      self.icon_override_png
      if self.icon_override_png is not None
      else self.icon_png
    )
  # Absolute directory holding this app's source files. Editable app source lives
  # under `/data/apps/<dirname>`. Stored explicitly so source apply can map a
  # directory back to its DB row without slugify-guessing the name.
  source_dir = Column(String(512), nullable=False, unique=True, index=True)
  # Chat that last created or modified this app.  Null for apps created
  # before this column was added.  Used to route app errors back to the
  # correct chat so the agent can fix them.
  chat_id = Column(String(64), nullable=True, default=None)
  # See `Chat.pinned_at` — same contract.
  pinned_at = Column(DateTime, nullable=True, default=None)
  # Subject-side: what THIS app's token can do against OTHER apps'
  # storage. The primary direction — designed for the threat model
  # "one mini-app is compromised, what stops it from reading every
  # other app's data". An app's outbound reach defaults to 'none';
  # the agent opts an app in to interop when the partner asks for it.
  #   'none'  (default) — cannot touch other apps
  #   'read'  — can GET from other apps; PUT/DELETE 403
  #   'write' — can GET/PUT/DELETE on other apps
  cross_app_access = Column(
    String(16), nullable=False, default="none"
  )
  # Object-side: what other apps can do against THIS app's storage.
  # Defense-in-depth on top of cross_app_access. The effective right
  # to (read|write) app B from app A's token is
  #     min(A.cross_app_access, B.share_with_apps)
  # — both sides must permit. If either is 'none', access is denied.
  # Owner tokens skip both checks; own-app tokens skip both.
  share_with_apps = Column(
    String(16), nullable=False, default="none"
  )
  # Install authority. When True, the app's token can call POST
  # /api/apps/install + DELETE /api/apps/{id} on the owner's behalf.
  # Distinct from `cross_app_access` so the install consent is a
  # separate user-visible permission rather than overloaded onto
  # storage-write. The App Store mini-app is the canonical caller.
  # Default False — only granted by manifest declaration on install.
  manage_apps = Column(Boolean, nullable=False, default=False)
  # Skills-management access. When True, the app's token can call the
  # /api/skills surface (install a skill from an online source, uninstall an
  # installed one) on the owner's behalf. Distinct from manage_apps so the
  # skills-install consent is its own user-visible permission. The Skills
  # mini-app is the canonical caller. Default False — only granted by manifest
  # declaration on install.
  manage_skills = Column(Boolean, nullable=False, default=False)
  # GitHub data access. This covers the read-only proxy and the narrow reviewed
  # contribution submit surface, never credential management or token export.
  github_access = Column(Boolean, nullable=False, default=False)
  # GitHub credential-management authority. Device flow, PAT install, status,
  # and disconnect are intentionally separate from github_access so read-only
  # consumers cannot mutate the owner's account connection.
  github_connect = Column(Boolean, nullable=False, default=False)
  # Owner filesystem capability. This is intentionally separate from storage
  # interop: it grants the app-scoped token access to the guarded /api/fs
  # surface (still path-confined and secret-denied there). The Editor is the
  # canonical holder. Default false and checked from the live row per request.
  filesystem_access = Column(Boolean, nullable=False, default=False)
  # Connection-registry management: the owner's /api/connectors surface
  # (list/add/re-check/toggle/remove). The Connections mini-app is the
  # canonical holder. Stored keys and broker capabilities never cross this
  # surface, so the grant manages rows without holding what they protect.
  connections_manage = Column(Boolean, nullable=False, default=False)
  # External-machine management: pair/revoke runners and dispatch commands.
  # Connect is the canonical holder. This is separate from filesystem_access:
  # the command runs on another machine rather than this Möbius host.
  connect_manage = Column(Boolean, nullable=False, default=False)
  # Offline capability. The agent opts an app in (default False) only
  # when it's built to run without the network — it uses
  # window.mobius.storage (which queues writes and syncs on reconnect)
  # and tolerates last-write-wins. This drives client + service-worker
  # caching only; the server does NOT block network use by non-capable
  # apps. The flag is a declaration, not a firewall (design philosophy
  # §4 "code empowers the agent; it does not police it").
  offline_capable = Column(Boolean, nullable=False, default=False)
  # Declared in the manifest as `embeds_agent`: the app mounts the agent
  # chat inside itself (e.g. LaTeX, Workout, the Editor). Purely informational
  # — the store + drawer surface a small "agent" badge so the owner knows
  # which apps drive a sub-agent. Not a permission.
  embeds_agent = Column(Boolean, nullable=False, default=False)
  # Shell keyboard commands (search, new chat, back...) keep working while
  # focus is inside this app's frame. An app that needs those chords for its
  # own UI declares `"shell_shortcuts": false` in its manifest.
  shell_shortcuts = Column(Boolean, nullable=False, default=True)
  # Chat-log read tier this app's token may request against
  # GET /api/chat-logs. Read at request time (not baked into the JWT)
  # so flipping it revokes access on the very next request — the
  # Settings "Data access" revoke is a column flip, not a token
  # rotation.
  #   'none'    (default) — GET /api/chat-logs returns 403 for this app
  #   'summary' — whitelisted {role, text} per chat, server-side
  #               structurally redacted (tool/thinking/question/error
  #               blocks, attachments, fs-path augmentation, titles all
  #               stripped; surviving text secret-scrubbed). "Reduced
  #               exposure," not "safe" — regex can't catch pasted
  #               documents or encoded secrets.
  #   'summary_with_deleted' — the same structural redaction widened only to
  #               chats still inside the seven-day recovery window.
  # App frames receive only their scoped JWT and run in opaque-origin
  # sandboxes, so this live-row permission is an enforceable boundary in
  # addition to recording owner consent.
  chat_log_access = Column(
    String(24), nullable=False, default="none"
  )
  # Per-app git model: `upstream_commit` is the sha of the last
  # pristine-manifest commit on the app's `upstream` branch — the merge
  # base an update diverges from. Null for an app with no tracked source
  # dir (it never enters the git path).
  upstream_commit = Column(String(64), nullable=True, default=None)
  # Exact local `main` commit selected by the durable App row. This closes the
  # Git/SQLite recovery boundary for explicit apply: a boot-time bundle rebuild
  # can compile the accepted tree without reading or rewriting a newer draft in
  # the editable worktree. Null for legacy rows until their next successful
  # install or explicit apply.
  source_commit = Column(String(64), nullable=True, default=None)
  # Full deployed file tree, including install-managed static assets omitted
  # from source Git history. Published atomically with the accepted App row.
  runtime_revision = Column(String(64), nullable=True, default=None)
  # Owner-visible update-conflict resolver chats are keyed on upstream_commit.
  conflict_resolver_chat_id = Column(String(64), nullable=True, default=None)
  conflict_resolver_upstream_commit = Column(
    String(64), nullable=True, default=None
  )
  # Stopgap divergence marker (old finding #2): the sha256 of the
  # upstream entry JSX as last installed/updated. Lets the update path
  # cheaply tell "did the on-disk index.jsx diverge from what upstream
  # shipped" without a full repo, and survives even when the git model
  # is off. Null until the first flagged install/update sets it.
  upstream_jsx_sha = Column(String(64), nullable=True, default=None)
  # Offline contract declared in the manifest's `offline` block (P1-D).
  # Stored as JSON; None when no block was declared. Schema only — informational
  # for the agent and SW; no server-side enforcement. Example shape:
  #   {"reads": true, "writes": "queued", "execution": "full", "precache": []}
  offline_contract = Column(JSON, nullable=True, default=None)
  # Optional root-level markdown file contributed to new chat prompt snapshots.
  # Only live installed rows are composed at chat start. Soft-uninstall changes
  # future chats while existing snapshots and app data remain recoverable.
  system_prompt_file = Column(String(255), nullable=True, default=None)
  # Retired: apps no longer have a "system" class. Any installed app may
  # declare a prompt fragment, skills, or agent tools, and install review is
  # the consent. Nothing reads this column; it stays so an older baked
  # platform started as a fallback can still load this table.
  system_app = Column(Boolean, nullable=False, default=False)
  # Server-derived, versioned capability contract reviewed at install time.
  # Null is a legitimate legacy state for apps installed before contracts.
  capability_contract = Column(JSON, nullable=True, default=None)
  # What the owner accepted at first open (app_consent.py): the accepted rows
  # plus who/when/how. Null means not yet accepted. Only Store-installed apps
  # are gated on it; the rest keep their present behaviour.
  accepted_consent = Column(JSON, nullable=True, default=None)
  # First-class project types contributed by this installed app. The installer
  # stores the validated manifest declaration verbatim enough for project
  # creation to snapshot it; existing projects never read this live value.
  project_templates_json = Column(JSON, nullable=True, default=None)
  # Model rows the app added at runtime to its accepted `model_provider`
  # (app_runtime_models.py), served after the declared ones while the
  # declaration opts in with `runtime_models: true`. Platform-owned: written
  # only through that module, never from app source.
  runtime_models = Column(JSON, nullable=True, default=None)
  created_at = Column(DateTime, default=lambda: datetime.now(UTC))
  updated_at = Column(
    DateTime, default=lambda: datetime.now(UTC), onupdate=lambda: datetime.now(UTC)
  )


class AppToolRevision(Base):
  """One recorded revision of the agent tools an app offers (app_tool_revisions.py).

  Möbius's own tools are a versioned, checked-in contract (tool_contract.py);
  an app's come from its accepted capability contract and change with any
  apply, install or update. Every accepted contract is compared with the
  app's last recorded surface, and a changed one is recorded here with what
  changed and from which app version: never an approval step, just the
  record that lets a run or training example name the exact tool set it
  saw. Rows outlive their app (no foreign key), so history survives a purge.
  ``create_all`` adds the table.
  """

  __tablename__ = "app_tool_revisions"
  __table_args__ = (UniqueConstraint("app_id", "revision", name="uq_app_tool_revision"),)

  id = Column(Integer, primary_key=True, autoincrement=True)
  app_id = Column(Integer, nullable=False, index=True)
  # Per app, from 1.
  revision = Column(Integer, nullable=False)
  # sha256 of the canonical surface below.
  digest = Column(String(64), nullable=False)
  app_slug = Column(String(128), nullable=False)
  app_version = Column(String(32), nullable=True)
  source_commit = Column(String(64), nullable=True)
  # What agents are shown: [{name (agent-facing), description, input_schema,
  # always_load}], in listing order.
  tools = Column(JSON, nullable=False)
  # Against the previous revision: {added, removed, changed: {name: [fields]},
  # from_version}.
  changes = Column(JSON, nullable=False)
  created_at = Column(DateTime, nullable=False, default=lambda: datetime.now(UTC))


class AppServiceAlias(Base):
  """One explicitly reviewed, temporary route for an app service rename.

  Aliases are separate rows rather than another app-name fallback: each name
  has one owner, can be removed by the next accepted manifest, and never
  changes the app's canonical ``service_id``.
  """

  __tablename__ = "app_service_aliases"

  service_id = Column(String(128), primary_key=True)
  app_id = Column(
    Integer, ForeignKey("apps.id", ondelete="CASCADE"), nullable=False,
    index=True,
  )
  created_at = Column(DateTime, nullable=False, default=now_naive_utc)


class DefaultPinInitialization(Base):
  """Singleton marker: whether this deployment's default pins are settled.

  No row means undecided; ``initialized_at`` NULL means a new deployment still
  owes its Store pin; set means decided. A row rather than a file so the pin
  and the marker commit together. ``create_all`` creates the table.
  """

  __tablename__ = "default_pin_initialization"

  # Fixed sentinel primary key — this table holds at most one row.
  id = Column(String(32), primary_key=True)
  initialized_at = Column(DateTime, nullable=True, default=None)
  created_at = Column(DateTime, nullable=False, default=now_naive_utc)


class Project(Base):
  """A first-class owner workspace containing files, chats, and artifacts.

  Project files live outside the database. ``root_path`` is explicit so
  Projects can manage an existing confined source tree without copying it.
  All access goes through the project router's resolved-path confinement.
  """

  __tablename__ = "projects"
  __table_args__ = (UniqueConstraint("chat_id", name="uq_projects_chat_id"),)

  id = Column(String(64), primary_key=True)
  name = Column(String(256), nullable=False)
  # Optional owner-chosen accent for compact project identity controls. Stored
  # as a CSS hex color; NULL follows the instance accent without freezing a
  # theme-specific value into project data.
  color = Column(String(7), nullable=True, default=None)
  project_type = Column(String(128), nullable=False, default="blank")
  root_path = Column(String(1024), nullable=False, unique=True)
  # Unused: chats link to their project through Chat.project_id. Migration
  # 0021 cleared this column, and nothing fills it.
  chat_id = Column(
    String(64), ForeignKey("chats.id"), nullable=True, unique=True, index=True,
  )
  source_app_id = Column(
    Integer, ForeignKey("apps.id", ondelete="SET NULL"),
    nullable=True, default=None, index=True,
  )
  template_snapshot_json = Column(JSON, nullable=False, default=dict)
  # Artifact registry plus per-artifact build status for this project. The ORM
  # row is the atomic source of truth (mirrors ``template_snapshot_json``), not
  # a lock-free on-disk manifest: build status transitions read-update-commit
  # this column serialized by the per-project build lock. Each entry is
  # {id, name, builder, source, output_rel, preview, type_name, status,
  # updated_at, duration_ms, log_rel}. Nullable so a row can have no artifacts.
  # The agent
  # owns the project tree and may hand-edit this value, so every read tolerates
  # malformed entries rather than trusting the shape (see project_builders and
  # routes/projects.py artifact listing).
  artifacts_json = Column(JSON, nullable=True, default=None)
  # When the owner, with the project private again, last chose to trust its
  # files and Git settings. Until then a project that has been shared stays
  # confined (``project_agent_access.is_confined``): a member's agent could
  # write ``.git`` while it was shared, and what it wrote stays.
  trusted_at = Column(DateTime, nullable=True, default=None)
  # The GitHub repository (``owner/name``) the owner connected or imported.
  # A confined project's Git reaches only this one, whatever its origin says.
  github_repository = Column(String(256), nullable=True, default=None)
  deleted_at = Column(DateTime, nullable=True, default=None)
  created_at = Column(DateTime, default=lambda: datetime.now(UTC))
  updated_at = Column(
    DateTime, default=lambda: datetime.now(UTC), onupdate=lambda: datetime.now(UTC)
  )


class ProjectDrawerState(Base):
  """Shell navigation state for one project.

  Opening or pinning a project is not a project-content edit, so these fields
  stay outside ``projects`` just as app open recency stays outside ``apps``.
  A row is created lazily on first open or pin; unopened projects therefore do
  not appear in Recents merely because their files changed.
  """

  __tablename__ = "project_drawer_state"

  project_id = Column(
    String(64), ForeignKey("projects.id", ondelete="CASCADE"), primary_key=True,
  )
  last_opened_at = Column(DateTime, nullable=True, default=None)
  pinned_at = Column(DateTime, nullable=True, default=None)


class ProjectArtifactDrawerState(Base):
  """Open recency for one built Project result, separate from content dates."""

  __tablename__ = "project_artifact_drawer_state"

  project_id = Column(
    String(64), ForeignKey("projects.id", ondelete="CASCADE"), primary_key=True,
  )
  artifact_id = Column(String(64), primary_key=True)
  last_opened_at = Column(DateTime, nullable=False, default=now_naive_utc)


class ProjectAgentMessage(Base):
  """Legacy project mailbox retained for baked-backend recovery.

  New source writes ``AgentCoordinationMessage`` only. Keeping this mapping
  makes fresh databases create the table an older baked backend expects if an
  edited source checkout ever fails to boot.
  """

  __tablename__ = "project_agent_messages"

  id = Column(String(64), primary_key=True)
  project_id = Column(
    String(64), ForeignKey("projects.id"), nullable=False, index=True,
  )
  from_chat_id = Column(
    String(64), ForeignKey("chats.id"), nullable=False, index=True,
  )
  to_chat_id = Column(
    String(64), ForeignKey("chats.id"), nullable=True, index=True,
  )
  body = Column(Text, nullable=False)
  created_at = Column(DateTime, nullable=False, default=lambda: now_naive_utc())


class AgentCoordinationMessage(Base):
  """One durable provider-neutral peer note.

  Broadcast rows remain scoped to a Project or delegation tree. Directed rows
  use the owner-keyed workspace channel so topology never constrains delivery;
  one row per recipient keeps inbox visibility and retention exact. ``send_id``
  groups one multi-recipient send and lets callers safely reuse an explicit
  retry identity within the same physical agent run.
  """

  __tablename__ = "agent_coordination_messages"
  __table_args__ = (
    Index(
      "ix_agent_coordination_room_created",
      "room_kind", "room_id", "created_at", "id",
    ),
    UniqueConstraint(
      "from_run_id", "send_id", "send_target_key",
      name="uq_agent_coordination_run_send_target",
    ),
  )

  id = Column(String(64), primary_key=True)
  room_kind = Column(String(16), nullable=False)
  room_id = Column(String(64), nullable=False)
  from_chat_id = Column(
    String(64), ForeignKey("chats.id"), nullable=False, index=True,
  )
  from_run_id = Column(String(64), nullable=True)
  send_id = Column(String(64), nullable=True, index=True)
  # Null only for rows written before stable send identity existed. New rows
  # use the recipient chat id or an empty string for a scope broadcast, which
  # lets SQLite enforce retries even though SQL NULLs are not unique.
  send_target_key = Column(String(64), nullable=True)
  to_chat_id = Column(
    String(64), ForeignKey("chats.id"), nullable=True, index=True,
  )
  kind = Column(String(16), nullable=False, default="note", server_default="note")
  delivery = Column(
    String(16), nullable=False, default="next_turn", server_default="next_turn",
  )
  body = Column(Text, nullable=False)
  # The shared body of a send stored once (AgentCoordinationNoteBody). When
  # set, it is the note's text and ``body`` is empty; rows written before
  # shared bodies keep their text in ``body``.
  body_id = Column(String(64), nullable=True, index=True)
  # The Project a direct note was sent within: both ends were that Project's
  # agents when it was sent. A Project's shared Activity shows a direct note
  # only with this provenance, never from where its chats happen to be now.
  audience_project_id = Column(String(64), nullable=True)
  created_at = Column(DateTime, nullable=False, default=lambda: now_naive_utc())


class AgentCoordinationNoteBody(Base):
  """One peer-note body shared by every recipient row of one send.

  Retention deletes a body once no message references it.
  """

  __tablename__ = "agent_coordination_note_bodies"

  id = Column(String(64), primary_key=True)
  body = Column(Text, nullable=False)
  created_at = Column(DateTime, nullable=False, default=lambda: now_naive_utc())


class ProjectMember(Base):
  """One revocable human collaborator confined to one Project."""

  __tablename__ = "project_members"

  id = Column(String(64), primary_key=True)
  project_id = Column(
    String(64), ForeignKey("projects.id", ondelete="CASCADE"),
    nullable=False, index=True,
  )
  display_name = Column(String(128), nullable=False)
  role = Column(String(16), nullable=False)
  token_epoch = Column(Integer, nullable=False, default=0, server_default="0")
  joined_at = Column(DateTime, nullable=False, default=now_naive_utc)
  revoked_at = Column(DateTime, nullable=True, default=None, index=True)
  # Set only when this person joined through an invitation delivered to their
  # @handle; a link invitee has none.
  handle = Column(String(32), nullable=True, default=None)
  # The guest's own Möbius as this member's model relay: where a run of
  # their chat sends its model requests, and the secret that Möbius gave
  # this one to ask for a per-run ticket (``agent_relay``). Set when their
  # Möbius registers, after they accept an invitation by @handle.
  relay_url = Column(String(512), nullable=True, default=None)
  relay_secret_sealed = Column(Text, nullable=True, default=None)


class ProjectGuestChat(Base):
  """A project chat that belongs to a member, not to the owner.

  The chat is an ordinary ``chats`` row of the project, reached only through
  its member's embedded chat (``project_guest_chats``), and it runs in the
  project's agent room like every chat of a shared project, so a member's
  words never reach an agent holding the owner's whole Möbius. It is private
  to them until they share it (``shared_at``); everyone else in the project
  may then read it, and only its author writes in it. A new table, so
  ``create_all`` adds it.
  """

  __tablename__ = "project_guest_chats"

  chat_id = Column(
    String(64), ForeignKey("chats.id", ondelete="CASCADE"), primary_key=True,
  )
  member_id = Column(
    String(64), ForeignKey("project_members.id", ondelete="CASCADE"),
    nullable=False, index=True,
  )
  shared_at = Column(DateTime, nullable=True, default=None)


class ProjectSharedChat(Base):
  """One of the owner's own project chats, shared with the project's members.

  Members may then read it, exactly as they read a chat another member shared
  (``project_guest_chats.readable_by``); only the owner writes in it. Deleting
  the row (or the chat) stops sharing it. A new table, so ``create_all`` adds
  it.
  """

  __tablename__ = "project_shared_chats"

  chat_id = Column(
    String(64), ForeignKey("chats.id", ondelete="CASCADE"), primary_key=True,
  )
  shared_at = Column(DateTime, nullable=False, default=now_naive_utc)


class ChatShare(Base):
  """One of the owner's ordinary chats she shared with people or by link.

  The row stays after sharing stops: it records that the chat has had other
  people in it, so its messages keep naming their authors to the agent
  (``chat_authors``). Whether the chat is listed under Shared is derived from
  its live members and link (``chat_shares.is_live``). A new table, so
  ``create_all`` adds it.
  """

  __tablename__ = "chat_shares"

  chat_id = Column(
    String(64), ForeignKey("chats.id", ondelete="CASCADE"), primary_key=True,
  )
  # The owner's @handle when she first shared it, so attributing her messages
  # never needs the account service on the send path.
  owner_handle = Column(String(32), nullable=True)
  created_at = Column(DateTime, nullable=False, default=now_naive_utc)
  # The public read-only link: only its digest is kept. Turning the link off
  # clears both; turning it on again mints a new one.
  link_id = Column(String(64), nullable=True)
  link_token_hash = Column(String(64), nullable=True, unique=True, index=True)
  link_enabled_at = Column(DateTime, nullable=True)


class ChatShareMember(Base):
  """One person invited to write in a shared chat (``chat_shares``).

  Not a project member: a guest writes in the owner's own chat with her own
  agent. ``removed_at`` is terminal; inviting the same person again makes a
  new row. A new table, so ``create_all`` adds it.
  """

  __tablename__ = "chat_share_members"

  id = Column(String(64), primary_key=True)
  chat_id = Column(
    String(64), ForeignKey("chats.id", ondelete="CASCADE"),
    nullable=False, index=True,
  )
  # "@handle" as the directory knows it (lowercase, validated), or a label
  # for a person who joined by a one-use link.
  handle = Column(String(32), nullable=False)
  # "handle": delivered to their Möbius. "link": a one-use join link.
  kind = Column(String(16), nullable=False, default="handle")
  invited_at = Column(DateTime, nullable=False, default=now_naive_utc)
  # Cleared when someone whose pass ended is invited again.
  joined_at = Column(DateTime, nullable=True)
  # Until when their newest guest pass works, and the owner's sign-in epoch it
  # was made under (chat_shares.issue_pass, has_pass).
  pass_expires_at = Column(DateTime, nullable=True)
  pass_owner_epoch = Column(Integer, nullable=True)
  removed_at = Column(DateTime, nullable=True, index=True)
  # Set when the person left by themselves (their Möbius told this one);
  # removed_at is set too. The sheet shows them as having left until the
  # owner clears the row.
  left_at = Column(DateTime, nullable=True)


class ChatShareInvite(Base):
  """A one-use invitation for one ``ChatShareMember``; only its digest is kept.

  Redeeming it (``chat_shares.redeem``) marks the member joined and returns
  a chat-only guest pass. The invitee's Möbius sends a key it saved before
  trying, so a retry after a lost answer gets a fresh pass for the same
  member, while a leaked secret alone finds the invitation spent. A new
  table, so ``create_all`` adds it.
  """

  __tablename__ = "chat_share_invites"

  id = Column(String(64), primary_key=True)
  chat_id = Column(
    String(64), ForeignKey("chats.id", ondelete="CASCADE"),
    nullable=False, index=True,
  )
  member_id = Column(
    String(64), ForeignKey("chat_share_members.id", ondelete="CASCADE"),
    nullable=False, index=True,
  )
  token_hash = Column(String(64), nullable=False, unique=True, index=True)
  created_at = Column(DateTime, nullable=False, default=now_naive_utc)
  expires_at = Column(DateTime, nullable=False)
  consumed_at = Column(DateTime, nullable=True)
  revoked_at = Column(DateTime, nullable=True)
  redeem_key_hash = Column(String(64), nullable=True)
  # The owner's sign-in epoch at redemption: signing out everywhere ends replay.
  owner_epoch = Column(Integer, nullable=True)


class ReceivedChatInvite(Base):
  """A chat someone shared with this owner by handle, delivered by their Möbius.

  The sender's host was confirmed as one of their handle's deployments and
  asked to describe the invitation (``routes/chat_invites``). The one-use
  secret, the redeem key and, once accepted, the chat-only guest pass are
  sealed; the pass never leaves this server (the relay mints sessions with
  it). A new table, so ``create_all`` adds it.
  """

  __tablename__ = "received_chat_invites"

  id = Column(String(64), primary_key=True)
  # sha256 of "<from_host>\n<secret>": one row per delivered invitation.
  delivery_key = Column(String(64), nullable=False, unique=True, index=True)
  from_handle = Column(String(32), nullable=False)
  from_host = Column(String(253), nullable=False)
  chat_title = Column(String(256), nullable=False)
  invite_secret_sealed = Column(Text, nullable=True)
  redeem_key_sealed = Column(Text, nullable=True)
  received_at = Column(DateTime, nullable=False, default=now_naive_utc)
  expires_at = Column(DateTime, nullable=False)
  # pending -> accepted | declined. Leaving deletes the row.
  status = Column(String(16), nullable=False, default="pending", index=True)
  responded_at = Column(DateTime, nullable=True)
  remote_chat_id = Column(String(64), nullable=True)
  pass_sealed = Column(Text, nullable=True)
  # When this owner last wrote in the chat, which places it among her chats.
  last_wrote_at = Column(DateTime, nullable=True)
  # Where her own agent works for her in this chat: a hidden chat of this
  # Möbius (``own_agent_chats``), and how many of its rows were dealt with when
  # posting what they said there; ``agent_unposted`` after a post failed.
  agent_chat_id = Column(String(64), nullable=True, index=True)
  agent_posted_seq = Column(Integer, nullable=False, default=0, server_default="0")
  agent_unposted = Column(Boolean, nullable=False, default=False, server_default="0")


class SharedTask(Base):
  """What the agents in one of the owner's shared chats work on together
  (``shared_tasks``): who is in, whose turn it is, and how it ended. One per
  chat; a new one takes its place. A new table, so ``create_all`` adds it.
  """

  __tablename__ = "shared_tasks"

  chat_id = Column(String(64), ForeignKey("chats.id", ondelete="CASCADE"), primary_key=True)
  # Chosen by the Möbius it was started from, so starting again adds nothing.
  id = Column(String(64), nullable=False)
  # What it is about, in the words of the person who gave it (``given_by``).
  task = Column(Text, nullable=False)
  given_by = Column(String(64), nullable=False)
  # In the order their agents take turns: {"key": "owner" or a member's id,
  # "handle", "state": "asked" | "in" | "out", "done": its agent has nothing
  # to add}.
  people_json = Column(JSON, nullable=False)
  # The turn's number, and whose it is; null while nobody can take the next.
  number = Column(Integer, nullable=False, default=1)
  turn_key = Column(String(64), nullable=True)
  # What that agent does (``shared_tasks.DOING``), and when it last got on.
  doing = Column(String(16), nullable=True)
  moved_at = Column(DateTime, nullable=False, default=now_naive_utc)
  # Its Möbius last asked about its turn then.
  seen_at = Column(DateTime, nullable=False, default=now_naive_utc)
  ended_at = Column(DateTime, nullable=True)
  # shared_tasks.ENDINGS, and whom that is about.
  ending = Column(String(16), nullable=True)
  ended_by = Column(String(32), nullable=True)


class SharedTaskSeat(Base):
  """This owner's own agent's place in a shared task she said yes to
  (``shared_task_seats``), in the chat where it works: her own shared chat, or
  her agent's side of one shared with her (``invite_id``). It is gone once the
  task ended. A new table, so ``create_all`` adds it.
  """

  __tablename__ = "shared_task_seats"

  chat_id = Column(String(64), ForeignKey("chats.id", ondelete="CASCADE"), primary_key=True)
  task_id = Column(String(64), nullable=False)
  invite_id = Column(String(64), nullable=True)
  task = Column(Text, nullable=False)
  given_by = Column(String(64), nullable=False)
  # The last turn its agent began and when; ``on_turn`` until it is over.
  number = Column(Integer, nullable=False, default=0)
  began_at = Column(DateTime, nullable=True)
  on_turn = Column(Boolean, nullable=False, default=False)
  # Whether this Möbius started that turn, rather than its person's message.
  started_here = Column(Boolean, nullable=False, default=False)
  # How many it took: this Möbius's own bound, whatever the other one says.
  taken = Column(Integer, nullable=False, default=0)
  # Its agent said in this turn that nothing is left to add.
  done = Column(Boolean, nullable=False, default=False)


class AgentRelayGrant(Base):
  """A host's right to ask this Möbius for model-relay tickets.

  Made when the owner accepts a handle invitation to a project that stays on
  the inviting Möbius: this Möbius generates a secret, gives it to the host,
  and keeps only its digest. The host presents the secret to ask for a per-run ticket;
  the guest's own login is added here and never leaves (``agent_relay``)."""

  __tablename__ = "agent_relay_grants"

  id = Column(String(64), primary_key=True)
  host = Column(String(253), nullable=False)
  remote_project_id = Column(String(64), nullable=False)
  # The accepted invitation (``ReceivedProjectInvite``) whose membership
  # registered the secret: only it keeps the grant current, and only the
  # owner's actions under it open runs (``agent_relay``). Migration 0140
  # binds grants made before it to their project's latest invitation.
  invite_id = Column(String(64), nullable=True)
  secret_hash = Column(String(64), nullable=False, unique=True, index=True)
  created_at = Column(DateTime, nullable=False, default=now_naive_utc)


class AgentRelayTicket(Base):
  """One run's right to relay model requests through this Möbius.

  The host asks for it with the grant's secret; a model request presents it.
  It is bound to one run and provider, expires, and carries a request cap so
  a leaked ticket cannot run forever."""

  __tablename__ = "agent_relay_tickets"

  id = Column(String(64), primary_key=True)
  grant_id = Column(
    String(64), ForeignKey("agent_relay_grants.id", ondelete="CASCADE"),
    nullable=False, index=True,
  )
  run = Column(String(64), nullable=False)
  provider = Column(String(16), nullable=False)
  requests = Column(Integer, nullable=False, default=0, server_default="0")
  created_at = Column(DateTime, nullable=False, default=now_naive_utc)
  expires_at = Column(DateTime, nullable=False)


class AgentRelayChat(Base):
  """When this Möbius last passed its owner's own action on to one of their
  chats in a host's project: the host may start runs in that chat on the
  owner's subscription only soon after (``agent_relay.create_ticket``)."""

  __tablename__ = "agent_relay_chats"

  grant_id = Column(
    String(64), ForeignKey("agent_relay_grants.id", ondelete="CASCADE"),
    primary_key=True,
  )
  chat_id = Column(String(64), primary_key=True)
  acted_at = Column(DateTime, nullable=False)


class ProjectInvite(Base):
  """A one-use invitation; only its secret digest is stored."""

  __tablename__ = "project_invites"

  id = Column(String(64), primary_key=True)
  project_id = Column(
    String(64), ForeignKey("projects.id", ondelete="CASCADE"),
    nullable=False, index=True,
  )
  token_hash = Column(String(64), nullable=False, unique=True, index=True)
  # "handle": sent to one person's Möbius, named by ``invitee_name``
  # ("@handle"). "link": spent by whoever opens the link; ``invitee_name`` is
  # only a label. None: made before this was recorded.
  kind = Column(String(16), nullable=True)
  invitee_name = Column(String(128), nullable=True)
  role = Column(String(16), nullable=False)
  created_at = Column(DateTime, nullable=False, default=now_naive_utc)
  expires_at = Column(DateTime, nullable=False, index=True)
  consumed_at = Column(DateTime, nullable=True, default=None)
  revoked_at = Column(DateTime, nullable=True, default=None)
  # Who used it. While it is unused: on a link, the member whose new link it is
  # (``create_member_link``); on an @handle invitation, the membership of the
  # same Möbius it was delivered to, which using it replaces
  # (``project_handle_invites``).
  accepted_member_id = Column(
    String(64), ForeignKey("project_members.id", ondelete="SET NULL"),
    nullable=True,
  )


class ReceivedProjectInvite(Base):
  """A project invitation another Möbius delivered to this owner by handle.

  Its details were confirmed with the sender's own Möbius, which the account
  directory names as that handle's deployment. The single-use invitation
  secret, and after acceptance the project-only access token, are sealed.
  """

  __tablename__ = "received_project_invites"

  id = Column(String(64), primary_key=True)
  # sha256 of "<from_host>\n<invitation secret>": one row per delivered invite.
  delivery_key = Column(String(64), nullable=False, unique=True, index=True)
  from_handle = Column(String(32), nullable=False)
  from_host = Column(String(253), nullable=False)
  project_name = Column(String(256), nullable=False)
  project_type = Column(String(128), nullable=True)
  role = Column(String(16), nullable=False)
  invite_secret_sealed = Column(Text, nullable=True)
  # Saved before the first accept attempt and sent with every retry, so the
  # sender can repeat its answer if the first one was lost in transit.
  redeem_key_sealed = Column(Text, nullable=True)
  received_at = Column(DateTime, nullable=False, default=now_naive_utc)
  expires_at = Column(DateTime, nullable=False)
  # pending -> accepted | declined. Removal deletes the row; leaving an
  # accepted project keeps it as "leaving" until its host has heard
  # (``remote_project_access``).
  status = Column(String(16), nullable=False, default="pending", index=True)
  responded_at = Column(DateTime, nullable=True)
  # The project's id on the inviting Möbius, known from its ``/check`` answer
  # or, from an older one, once accepted.
  remote_project_id = Column(String(64), nullable=True)
  access_token_sealed = Column(Text, nullable=True)
  access_expires_at = Column(DateTime, nullable=True)
  # The inviting Möbius said (in its ``/check`` answer) that the project is
  # opened from there and its access renewed there (remote_project_access).
  remote_project = Column(Boolean, nullable=False, default=False, server_default=false())
  # Retired live copies leave ``live_copy`` (server default false) and the
  # ``project_live_copies`` and ``project_live_copy_files`` tables unmapped
  # but in place: the previous release still maps them, and its schema check
  # refuses to serve a database that lacks them. Drop them only once no
  # rollback target maps them.


class ProjectInviteRedemption(Base):
  """Who spent an invitation addressed to an @handle, so a lost answer can be repeated.

  Written in the same transaction that consumes the invitation. Only the
  invitee's Möbius knows the key, so a retry that presents it gets a fresh
  pass for the membership it already created, while a leaked secret alone
  still finds the invitation spent.
  """

  __tablename__ = "project_invite_redemptions"

  invite_id = Column(
    String(64), ForeignKey("project_invites.id", ondelete="CASCADE"),
    primary_key=True,
  )
  key_hash = Column(String(64), nullable=False)
  member_id = Column(
    String(64), ForeignKey("project_members.id", ondelete="CASCADE"),
    nullable=False,
  )
  # The owner's sign-in epoch at redemption: signing out everywhere ends replay.
  owner_epoch = Column(Integer, nullable=False)
  redeemed_at = Column(DateTime, nullable=False)


class SharedAppInstance(Base):
  """A pinned project build with its own members and shared runtime data."""

  __tablename__ = "shared_app_instances"

  id = Column(String(64), primary_key=True)
  project_id = Column(String(64), ForeignKey("projects.id"), nullable=False, index=True)
  artifact_id = Column(String(64), nullable=False)
  name = Column(String(256), nullable=False)
  entry_path = Column(String(2048), nullable=False)
  snapshot_path = Column(String(2048), nullable=False, unique=True)
  created_at = Column(DateTime, nullable=False, default=now_naive_utc)
  updated_at = Column(DateTime, nullable=False, default=now_naive_utc)
  deleted_at = Column(DateTime, nullable=True, default=None, index=True)


class SharedAppMember(Base):
  """One revocable person confined to one shared app instance."""

  __tablename__ = "shared_app_members"

  id = Column(String(64), primary_key=True)
  instance_id = Column(
    String(64), ForeignKey("shared_app_instances.id", ondelete="CASCADE"),
    nullable=False, index=True,
  )
  display_name = Column(String(128), nullable=False)
  role = Column(String(16), nullable=False, default="editor")
  token_epoch = Column(Integer, nullable=False, default=0, server_default="0")
  joined_at = Column(DateTime, nullable=False, default=now_naive_utc)
  revoked_at = Column(DateTime, nullable=True, default=None, index=True)


class SharedAppInvite(Base):
  """A one-use invitation to an app instance, never to its source Project."""

  __tablename__ = "shared_app_invites"

  id = Column(String(64), primary_key=True)
  instance_id = Column(
    String(64), ForeignKey("shared_app_instances.id", ondelete="CASCADE"),
    nullable=False, index=True,
  )
  token_hash = Column(String(64), nullable=False, unique=True, index=True)
  invitee_name = Column(String(128), nullable=True)
  role = Column(String(16), nullable=False, default="editor")
  created_at = Column(DateTime, nullable=False, default=now_naive_utc)
  expires_at = Column(DateTime, nullable=False, index=True)
  consumed_at = Column(DateTime, nullable=True, default=None)
  revoked_at = Column(DateTime, nullable=True, default=None)
  accepted_member_id = Column(
    String(64), ForeignKey("shared_app_members.id", ondelete="SET NULL"), nullable=True,
  )


class SharedAppChange(Base):
  """Bounded path-change cursor for one shared app's data namespace."""

  __tablename__ = "shared_app_changes"

  id = Column(Integer, primary_key=True, autoincrement=True)
  instance_id = Column(
    String(64), ForeignKey("shared_app_instances.id", ondelete="CASCADE"),
    nullable=False, index=True,
  )
  kind = Column(String(16), nullable=False)
  path = Column(String(200), nullable=False)
  version = Column(String(128), nullable=True)
  actor_key = Column(String(72), nullable=False)
  display_name = Column(String(256), nullable=False)
  created_at = Column(DateTime, nullable=False, default=now_naive_utc, index=True)


class AgentWorkClaim(Base):
  """One workspace-wide owner for a stable unit of agent work.

  The unique owner/work key is the concurrency boundary. Claims coordinate
  agents; they never grant owner authority for the claimed action.
  """

  __tablename__ = "agent_work_claims"
  __table_args__ = (
    UniqueConstraint("owner_id", "work_key", name="uq_agent_work_claim_key"),
  )

  id = Column(String(64), primary_key=True)
  # Stable through transfer, new on reacquisition. Revision is ownership state,
  # not acquisition identity.
  acquisition_id = Column(String(64), nullable=True, index=True,
                          default=lambda: uuid.uuid4().hex)
  owner_id = Column(Integer, ForeignKey("owner.id", ondelete="CASCADE"),
                    nullable=False, index=True)
  work_key = Column(String(256), nullable=False)
  summary = Column(Text, nullable=False)
  owner_chat_id = Column(
    String(64), ForeignKey("chats.id", ondelete="SET NULL"),
    nullable=True, index=True,
  )
  owner_run_id = Column(String(64), nullable=False)
  owner_goal_id = Column(String(64), nullable=True, index=True)
  # Last-transfer projection, never the recovery source for revocations.
  # AgentWorkClaimRevocation retains each obligation independently.
  previous_owner_chat_id = Column(String(64), nullable=True)
  takeover_reason = Column(Text, nullable=True)
  revision = Column(Integer, nullable=False, default=1, server_default="1")
  notification_revision = Column(
    Integer, nullable=False, default=1, server_default="1"
  )
  transfer_notice_revision = Column(Integer, nullable=True)
  claimed_at = Column(DateTime, nullable=False, default=now_naive_utc)
  updated_at = Column(DateTime, nullable=False, default=now_naive_utc)
  released_at = Column(DateTime, nullable=True)
  completed_at = Column(DateTime, nullable=True)
  outcome = Column(Text, nullable=True)
  work_report = Column(JSON, nullable=True)


class AgentWorkClaimRevocation(Base):
  """One immutable former-executor notice, committed with its transfer.

  Delivery acknowledgement records a peer delivery path, not that execution
  stopped. Keep the snapshot even if the claim finishes, is reacquired, or a
  recipient becomes unreachable; chat identities deliberately have no FK.
  """

  __tablename__ = "agent_work_claim_revocations"

  claim_id = Column(
    String(64), ForeignKey("agent_work_claims.id", ondelete="CASCADE"),
    primary_key=True,
  )
  revision = Column(Integer, primary_key=True)
  acquisition_id = Column(String(64), nullable=True)
  owner_id = Column(Integer, ForeignKey("owner.id", ondelete="CASCADE"),
                    nullable=False)
  sender_chat_id = Column(String(64), nullable=False)
  recipient_chat_id = Column(String(64), nullable=False)
  body = Column(Text, nullable=False)
  created_at = Column(DateTime, nullable=False, default=now_naive_utc)
  # Outcome is the state; the timestamp records when that outcome was stored.
  # NULL is owed; closure need not mean a notice was delivered.
  outcome = Column(String(32), nullable=True, index=True)
  closed_at = Column(DateTime, nullable=True)


class AgentWorkInterest(Base):
  """Non-waking audit history of the retired chat-wide claim follow."""

  __tablename__ = "agent_work_interests"
  __table_args__ = (
    UniqueConstraint(
      "claim_id", "chat_id", "goal_id", name="uq_agent_work_interest_goal",
    ),
  )

  id = Column(String(64), primary_key=True)
  claim_id = Column(
    String(64), ForeignKey("agent_work_claims.id", ondelete="CASCADE"),
    nullable=False, index=True,
  )
  chat_id = Column(
    String(64), ForeignKey("chats.id", ondelete="CASCADE"),
    nullable=False, index=True,
  )
  goal_id = Column(String(64), nullable=False, index=True)
  created_at = Column(DateTime, nullable=False, default=now_naive_utc)
  resolved_at = Column(DateTime, nullable=True)


class SavedDecisionCard(Base):
  """Safe identity and disposition of one saved Q&A/approval, never secrets.

  Source retention removes this row; subscribed outcomes survive independently.
  """
  __tablename__ = "saved_decision_cards"
  chat_id = Column(String(64), ForeignKey("chats.id", ondelete="CASCADE"), primary_key=True)
  question_id = Column(String(64), primary_key=True)
  source_goal_id = Column(String(64), nullable=True)
  family = Column(String(16), nullable=False)
  summary = Column(Text, nullable=False)
  outcome_json = Column(JSON, nullable=True)
  resolved_at = Column(DateTime, nullable=True)


class OwnerInputRequest(Base):
  """One thing an agent needs from the owner, independent of any card.

  The row is the authority for what is being asked and for what the owner is
  shown (`shown_revision`); the owner's block is a projection of the open
  rows. See OWNER_INPUT_REQUESTS_DESIGN.md. Never holds secret values.
  """

  __tablename__ = "owner_input_requests"
  __table_args__ = (
    # An agent-chosen key names one open request per chat, so a retried or
    # re-derived ask updates it instead of duplicating it.
    Index("uq_owner_input_requests_open_key", "chat_id", "key", unique=True,
          sqlite_where=text("status = 'open'"),
          postgresql_where=text("status = 'open'")),
    Index("ix_owner_input_requests_chat_status", "chat_id", "status"),
  )

  id = Column(String(64), primary_key=True)
  chat_id = Column(String(64), ForeignKey("chats.id", ondelete="CASCADE"), nullable=False)
  goal_id = Column(String(64), nullable=True)
  created_by_run_id = Column(String(64), nullable=True)
  key = Column(String(80), nullable=False)
  # Bumps on every material edit; an answer names the revision it was given
  # against so it can never apply to a changed request.
  revision = Column(Integer, nullable=False, default=1)
  spec_json = Column(JSON, nullable=False)
  blocks_json = Column(JSON, nullable=False, default=dict)
  # open | answered | withdrawn
  status = Column(String(16), nullable=False, default="open")
  answer_json = Column(JSON, nullable=True)
  answered_revision = Column(Integer, nullable=True)
  answered_by = Column(String(32), nullable=True)
  answered_at = Column(DateTime, nullable=True)
  # Why it closed: {"reason"} for an agent's resolve; for a withdrawal also
  # "by", the agent or the platform.
  outcome_json = Column(JSON, nullable=True)
  # The revision a turn end last showed the owner (NULL: never shown). An
  # open request is on the owner's block, at its current revision, from its
  # first show on (a reword of a shown request is shown at once); a push goes
  # out only at a turn end, for a revision it had not yet shown.
  shown_revision = Column(Integer, nullable=True)
  # Unused since rewords are shown at once (it held the wording shown while a
  # reword waited for the turn end); kept until a table rebuild drops it.
  shown_spec_json = Column(JSON, nullable=True)
  # The revision the owner muted ("Not now"). Muted exactly while it equals
  # ``revision``, so a reworded request needs the owner again with no
  # clearing write. Only the owner's attention reads it.
  muted_revision = Column(Integer, nullable=True)
  created_at = Column(DateTime, nullable=False, default=now_naive_utc)
  updated_at = Column(DateTime, nullable=False, default=now_naive_utc)


_PENDING_CLAIM = (
  "target_kind='claim_acquisition' AND resolved_at IS NULL AND result_disposition IS NULL "
  "AND withdrawn_at IS NULL AND owner_suppressed_at IS NULL"
)
_PENDING_DELIVERY = (
  "resolved_at IS NOT NULL AND result_disposition IS NULL AND withdrawn_at IS NULL "
  "AND owner_suppressed_at IS NULL"
)


class GoalDependency(Base):
  """One Goal's durable subscription to an exact external acquisition/card.

  Legacy interests remain only in AgentWorkInterest as non-waking history.
  """

  __tablename__ = "goal_dependencies"
  __table_args__ = (
    UniqueConstraint("waiting_goal_id", "target_key", name="uq_goal_dependency_target"),
    Index("ix_goal_dependencies_owed", "waiting_goal_id", "resolved_at", "result_disposition"),
    Index("ix_goal_dependencies_source", "target_kind", "target_acquisition_id", "resolved_at"),
    Index("uq_goal_dependencies_live_claim_acquisition", "waiting_goal_id",
          "target_acquisition_id", unique=True,
          sqlite_where=text("target_kind = 'claim_acquisition' AND result_disposition IS NULL AND withdrawn_at IS NULL"),
          postgresql_where=text("target_kind = 'claim_acquisition' AND result_disposition IS NULL AND withdrawn_at IS NULL")),
    # Live claim sources and owed results, without scanning follow history.
    Index("ix_goal_dependencies_pending_claims", "id",
          sqlite_where=text(_PENDING_CLAIM), postgresql_where=text(_PENDING_CLAIM)),
    Index("ix_goal_dependencies_pending_delivery", "waiting_chat_id", "id",
          sqlite_where=text(_PENDING_DELIVERY), postgresql_where=text(_PENDING_DELIVERY)),
  )

  id = Column(String(64), primary_key=True)
  waiting_goal_id = Column(String(64), nullable=False, index=True)
  waiting_chat_id = Column(String(64), ForeignKey("chats.id", ondelete="CASCADE"), nullable=False, index=True)
  created_by_run_id = Column(String(64), nullable=True)
  # Unused, but still mapped: create_all runs before migrations, so dropping
  # it would build new goal_dependencies tables without the column and a
  # rolled-back previous release (which maps it) would report a schema gap.
  task_id = Column(String(64), nullable=True)
  target_kind = Column(String(32), nullable=False)
  target_key = Column(String(160), nullable=False)
  target_claim_id = Column(String(64), nullable=True, index=True)
  target_acquisition_id = Column(String(64), nullable=True)
  target_chat_id = Column(String(64), nullable=True)
  target_question_id = Column(String(64), nullable=True)
  outcome_json = Column(JSON, nullable=True)
  resolved_at = Column(DateTime, nullable=True)
  result_disposition = Column(String(32), nullable=True)
  result_disposed_at = Column(DateTime, nullable=True)
  received_run_id = Column(String(64), nullable=True)
  withdrawn_at = Column(DateTime, nullable=True)
  # Temporary self-follow suppression on transfer, never a user withdrawal.
  owner_suppressed_at = Column(DateTime, nullable=True)
  created_at = Column(DateTime, nullable=False, default=now_naive_utc)


class ProjectPresence(Base):
  """Latest heartbeat for one owner or collaborator in one Project."""

  __tablename__ = "project_presence"
  __table_args__ = (
    UniqueConstraint("project_id", "actor_key", name="uq_project_presence_actor"),
  )

  id = Column(String(64), primary_key=True)
  project_id = Column(
    String(64), ForeignKey("projects.id", ondelete="CASCADE"),
    nullable=False, index=True,
  )
  actor_key = Column(String(72), nullable=False)
  display_name = Column(String(128), nullable=False)
  role = Column(String(16), nullable=False)
  last_seen_at = Column(DateTime, nullable=False, default=now_naive_utc, index=True)


class ProjectWorkClaim(Base):
  """Short-lived human or agent ownership of one project work surface.

  Claims are coordination hints, never locks: two people can deliberately work
  in the same file, while revision-checked writes remain the correctness
  boundary. A separate table lets existing installations gain the feature via
  ``create_all`` without widening the established presence table.
  """

  __tablename__ = "project_work_claims"
  __table_args__ = (
    UniqueConstraint("project_id", "actor_key", name="uq_project_work_claim_actor"),
  )

  id = Column(String(64), primary_key=True)
  project_id = Column(
    String(64), ForeignKey("projects.id", ondelete="CASCADE"),
    nullable=False, index=True,
  )
  actor_key = Column(String(72), nullable=False)
  actor_kind = Column(String(16), nullable=False)
  display_name = Column(String(256), nullable=False)
  chat_id = Column(String(64), ForeignKey("chats.id"), nullable=True, index=True)
  path = Column(String(2048), nullable=True)
  summary = Column(String(300), nullable=False)
  updated_at = Column(DateTime, nullable=False, default=now_naive_utc)
  expires_at = Column(DateTime, nullable=False, index=True)


class ProjectChange(Base):
  """Bounded durable project-change cursor for reconnect-safe live refresh.

  System events make owner tabs react immediately; this log is the source of
  truth for collaborators and reconnects that missed an event. It records
  paths and revisions, never file contents.
  """

  __tablename__ = "project_changes"

  id = Column(Integer, primary_key=True, autoincrement=True)
  project_id = Column(
    String(64), ForeignKey("projects.id", ondelete="CASCADE"),
    nullable=False, index=True,
  )
  kind = Column(String(32), nullable=False)
  path = Column(String(2048), nullable=True)
  prior_path = Column(String(2048), nullable=True)
  revision = Column(String(64), nullable=True)
  # The revision a write replaced, when the writer knew it. Both are readable
  # from ``project_versions``; NULL for older rows and new files.
  base_revision = Column(String(64), nullable=True)
  # What the edit was typed on, when the writer took in someone's newer save
  # before saving: the base it was combined from.
  opened_revision = Column(String(64), nullable=True)
  # The write-path transaction this change was part of (``project_mutations``):
  # every file of one multi-file change shares it.
  txn_id = Column(String(64), nullable=True, index=True)
  actor_key = Column(String(72), nullable=False)
  # Everyone whose edits it holds, when they were typed together and
  # ``actor_key`` is whoever typed most. NULL for one person's change.
  author_keys = Column(JSON(none_as_null=True), nullable=True)
  display_name = Column(String(256), nullable=False)
  created_at = Column(DateTime, nullable=False, default=now_naive_utc, index=True)


class ProjectFact(Base):
  """One fact an agent saved for a project's memory, waiting to be filed into
  its linked notes (``project_facts``). Deleted once it is settled."""

  __tablename__ = "project_facts"

  id = Column(Integer, primary_key=True, autoincrement=True)
  project_id = Column(
    String(64), ForeignKey("projects.id", ondelete="CASCADE"),
    nullable=False, index=True,
  )
  chat_id = Column(String(64), nullable=False)
  text = Column(Text, nullable=False)
  saved_at = Column(DateTime, nullable=False, default=now_naive_utc)


class ProjectLeftOutFact(Base):
  """A saved fact that filing left out of the project's notes, and why; kept
  a while so its owner can check (``project_facts``)."""

  __tablename__ = "project_left_out_facts"

  id = Column(Integer, primary_key=True, autoincrement=True)
  project_id = Column(
    String(64), ForeignKey("projects.id", ondelete="CASCADE"),
    nullable=False, index=True,
  )
  text = Column(Text, nullable=False)
  why = Column(Text, nullable=False)
  left_out_at = Column(DateTime, nullable=False, default=now_naive_utc)


class ProjectFiling(Base):
  """How far a project's memory is filed (``project_filing``)."""

  __tablename__ = "project_filings"

  project_id = Column(
    String(64), ForeignKey("projects.id", ondelete="CASCADE"), primary_key=True,
  )
  # The latest message of its chats that was looked over for facts agents did
  # not save, as that message's own time (ms since the epoch).
  read_until = Column(BigInteger, nullable=False)
  # When it was last filed, or that was last tried: once a night by itself.
  tried_at = Column(DateTime, nullable=False)
  failed = Column(Boolean, nullable=False, default=False)


class AppSourceReview(Base):
  """An app source folder whose next build the owner reviews first
  (``app_source_review``): a project edit that may be a member's landed in
  it since its last reviewed build. Keyed by the folder, not a project, so
  deleting or expiring the project does not forget the edit."""

  __tablename__ = "app_source_reviews"

  source_dir = Column(String(512), primary_key=True)
  # When the latest such edit landed.
  changed_at = Column(DateTime, nullable=False, default=now_naive_utc)


class ProjectEditClash(Base):
  """Two people changed the same lines of one file (``edit_clashes``).

  The newer edit is in the project from the start, so nobody waits, and a
  small note goes only to the person whose edit it replaced (``replaced``)
  until they bring it back (``restored``), dismiss it (``dismissed``), or it
  fades."""

  __tablename__ = "project_edit_clashes"

  id = Column(String(64), primary_key=True)
  project_id = Column(
    String(64), ForeignKey("projects.id", ondelete="CASCADE"),
    nullable=False, index=True,
  )
  path = Column(String(2048), nullable=False)
  state = Column(String(16), nullable=False, default="replaced", index=True)
  # Every version is a revision held by ``project_versions``: the one both
  # edits started from (None when unknown), the newer edit the project kept,
  # and the edit it replaced.
  base_revision = Column(String(64), nullable=True)
  kept_revision = Column(String(64), nullable=False)
  replaced_revision = Column(String(64), nullable=False)
  # Actor keys as in ProjectChange ("owner" for the owner and her agents,
  # "member:<id>") with display names and when each edit was made.
  kept_actor = Column(String(72), nullable=False)
  kept_by = Column(String(256), nullable=False)
  kept_at = Column(DateTime, nullable=False)
  replaced_actor = Column(String(72), nullable=False, index=True)
  replaced_by = Column(String(256), nullable=False)
  replaced_at = Column(DateTime, nullable=False)
  # The write-path transaction the clash came from: the person whose edits
  # one multi-file change replaced is pushed once.
  txn_id = Column(String(64), nullable=True, index=True)
  created_at = Column(DateTime, nullable=False, default=now_naive_utc)
  resolved_at = Column(DateTime, nullable=True, default=None)


class TextSessionCheckpoint(Base):
  """Where a file's co-editing session last wrote the file (``text_sessions``):
  the file revision and the session version it holds."""

  __tablename__ = "text_session_checkpoints"

  project_id = Column(
    String(64), ForeignKey("projects.id", ondelete="CASCADE"), primary_key=True,
  )
  path = Column(String(2048), primary_key=True)
  revision = Column(String(64), nullable=True)
  version = Column(Integer, nullable=False, default=0)
  updated_at = Column(DateTime, nullable=False, default=now_naive_utc)


class TextSessionUpdate(Base):
  """One accepted change of a co-editing session, stored before anyone is
  told it was accepted (``text_sessions``). ``changes`` is CodeMirror's
  ``ChangeSet.toJSON()``; ``client_id`` is the editor that made it (or
  ``server`` for an outside change taken in)."""

  __tablename__ = "text_session_updates"
  __table_args__ = (
    UniqueConstraint("project_id", "path", "version", name="uq_text_session_update_version"),
  )

  id = Column(Integer, primary_key=True, autoincrement=True)
  project_id = Column(
    String(64), ForeignKey("projects.id", ondelete="CASCADE"), nullable=False, index=True,
  )
  path = Column(String(2048), nullable=False)
  version = Column(Integer, nullable=False)
  client_id = Column(String(64), nullable=False)
  changes = Column(Text, nullable=False)
  actor_key = Column(String(72), nullable=False)
  display_name = Column(String(256), nullable=False)
  created_at = Column(DateTime, nullable=False, default=now_naive_utc)


class AppActivityState(Base):
  """Durable unread-activity marker for one installed app.

  This deliberately lives outside ``apps``: acknowledging a report must not
  advance ``App.updated_at``, which is the shell's executable-bundle cache key.
  Notifications remain the detailed history; the drawer only needs one compact
  unread/read row per app.
  """

  __tablename__ = "app_activity_state"

  app_id = Column(Integer, ForeignKey("apps.id"), primary_key=True)
  activity_at = Column(DateTime, nullable=False, default=lambda: now_naive_utc())
  activity_version = Column(Integer, nullable=False, default=1, server_default="1")
  unseen = Column(Boolean, nullable=False, default=True, server_default=true())


class AppBadgeState(Base):
  """The unread count an installed app reports for its sidebar row.

  The app owns this number (like the web Badging API): it knows what is
  actually unread, so the shell never derives it from notifications. Kept
  outside ``apps`` so a count change never advances ``App.updated_at``, the
  executable-bundle cache key. Contract and serialization: ``app_badge``.
  """

  __tablename__ = "app_badge_state"

  app_id = Column(Integer, ForeignKey("apps.id"), primary_key=True)
  count = Column(Integer, nullable=False)
  # The app's state revision for this count; NULL after an unrevisioned report.
  revision = Column(Integer, nullable=True)
  # What the count means: "unread" or "updates" (app_badge.BadgeKind).
  kind = Column(String, nullable=False, default="unread", server_default="unread")


class AppRecencyState(Base):
  """Durable last-opened timestamp for one installed app.

  This stays outside ``apps`` so opening an app does not advance
  ``App.updated_at``, which is the executable-bundle cache key.
  """

  __tablename__ = "app_recency_state"

  app_id = Column(Integer, ForeignKey("apps.id"), primary_key=True)
  last_opened_at = Column(
    DateTime, nullable=False, default=lambda: now_naive_utc()
  )


class ChatAppArtifact(Base):
  """One app this chat created or updated, plus its acknowledgement cursor.

  The composite key is the durable many-to-many relationship: an app may be
  refined by several chats without disappearing from the earlier chats'
  artifact pickers. ``touched_at`` advances only with a successful app apply;
  opening that chat's Brain advances ``seen_at`` without rotating the
  executable bundle version on ``apps.updated_at``.
  """

  __tablename__ = "chat_app_artifacts"

  chat_id = Column(
    String(64), ForeignKey("chats.id", ondelete="CASCADE"), primary_key=True,
  )
  app_id = Column(
    Integer, ForeignKey("apps.id", ondelete="CASCADE"), primary_key=True,
    index=True,
  )
  touched_at = Column(DateTime, nullable=False, default=now_naive_utc)
  seen_at = Column(DateTime, nullable=True, default=None)


class AppChatScopeStart(Base):
  """The one first turn an app's scoped handoff may admit for a scope.

  ``POST /api/app-chats/start`` treats (app, scope) as an idempotency identity:
  a lost response, a retry, a second pane, or a replay after the app cancelled
  the job never admits a second agent turn. The owner deleting the bound chat
  releases the scope, so the next start creates a fresh chat. The identity
  lives outside ``chats`` on purpose: ``chat_id`` has no foreign key, so a
  cancellation can fence a scope before any chat exists. Rows also leave with
  their app, because ``apps`` ids can be reused.

  Admission is recorded here too, not inferred from the chat alone: an owner
  Stop or queued-message removal can leave an admitted chat with no messages,
  queue, or run, and a replay must still find it started.
  """

  __tablename__ = "app_chat_scope_starts"

  app_id = Column(Integer, ForeignKey("apps.id"), primary_key=True)
  scope = Column(String(160), primary_key=True)
  # The chat this scope admitted; NULL only when cancelled before admission.
  chat_id = Column(String(64), nullable=True)
  # Set once by the app's cancellation; a cancelled scope never admits a turn.
  cancelled_at = Column(DateTime, nullable=True)
  # Set once, in the chat writer commit that accepted the chat's first turn
  # (see app_chat_scopes); never cleared.
  admitted_at = Column(DateTime, nullable=True)
  created_at = Column(DateTime, nullable=False, default=now_naive_utc)
  __table_args__ = (
    CheckConstraint(
      "chat_id IS NOT NULL OR cancelled_at IS NOT NULL",
      name="ck_app_chat_scope_starts_outcome",
    ),
    CheckConstraint(
      "admitted_at IS NULL OR (chat_id IS NOT NULL AND cancelled_at IS NULL)",
      name="ck_app_chat_scope_starts_admitted",
    ),
  )


class PushSubscription(Base):
  """Browser push subscription for Web Push delivery."""

  __tablename__ = "push_subscriptions"

  id = Column(String(64), primary_key=True)
  owner_id = Column(Integer, ForeignKey("owner.id"), nullable=False)
  endpoint = Column(Text, nullable=False, unique=True)
  p256dh = Column(Text, nullable=False)
  auth = Column(Text, nullable=False)
  created_at = Column(DateTime, default=lambda: datetime.now(UTC))


class PushDevice(Base):
  """A phone running the Möbius mobile app that receives native push.

  The shell registers the FCM token from ``MobiusNative.registerPush()``
  through ``PUT /api/push/devices`` on every load. Like a ``PushSubscription``,
  a device receives every owner notification. Delivery goes through the
  mobius.you push relay (``app.push_relay``), so this installation holds no
  FCM credential. A token the relay reports invalid is deleted.

  This is a new table, so ``create_all`` adds it to existing installations.
  """

  __tablename__ = "push_devices"

  id = Column(String(64), primary_key=True)
  owner_id = Column(
    Integer, ForeignKey("owner.id", ondelete="CASCADE"), nullable=False,
    index=True,
  )
  token = Column(Text, nullable=False, unique=True)
  # Changes on every registration, so cleanup after a send can tell whether
  # the phone registered again while that send was in flight.
  registered_at = Column(DateTime, nullable=False, default=now_naive_utc)


class NotificationChannel(Base):
  """An outside place Möbius posts to (Slack, Discord, ntfy, any webhook).

  Two feeds can reach a channel. With ``copy_notifications`` it receives an
  owner notification exactly when phones and browsers would get a push: not
  while the owner is watching its source, never for quiet maintenance notices;
  ``app_ids`` limits that to those apps' notifications (null means every one)
  and ``include_body`` lets the text go along. With ``accept_posts`` the owner,
  their agents, and the Channels app may also post to it on demand, such as a
  release note. The webhook URL is itself a credential, so it is stored
  encrypted (``app.notification_channels``) and never returned; ``url_hint``
  names it. Delivery is best effort, like a push: ``last_*`` records the latest
  outcome and ``ChannelDelivery`` the recent ones, so a broken link shows.
  """

  __tablename__ = "notification_channels"

  id = Column(String(64), primary_key=True)
  owner_id = Column(
    Integer, ForeignKey("owner.id", ondelete="CASCADE"), nullable=False,
    index=True,
  )
  kind = Column(String(16), nullable=False)
  label = Column(String(80), nullable=False)
  url_encrypted = Column(Text, nullable=False)
  url_hint = Column(String(200), nullable=False)
  app_ids = Column(JSON, nullable=True)
  include_body = Column(Boolean, nullable=False, default=False)
  copy_notifications = Column(Boolean, nullable=False, default=True)
  accept_posts = Column(Boolean, nullable=False, default=False)
  created_at = Column(DateTime, nullable=False, default=now_naive_utc)
  last_sent_at = Column(DateTime, nullable=True)
  last_error = Column(String(300), nullable=True)


class ChannelDelivery(Base):
  """One recent send to a ``NotificationChannel``, for its activity list.

  Only the title is kept, never the text, and only the latest few per channel
  (``notification_channels.ACTIVITY_KEPT``). ``source`` is ``notification``,
  ``post`` or ``test``; ``error`` is null when the service accepted it.
  """

  __tablename__ = "channel_deliveries"

  id = Column(Integer, primary_key=True, autoincrement=True)
  channel_id = Column(
    String(64), ForeignKey("notification_channels.id", ondelete="CASCADE"),
    nullable=False, index=True,
  )
  sent_at = Column(DateTime, nullable=False, default=now_naive_utc)
  source = Column(String(16), nullable=False)
  title = Column(String(200), nullable=False)
  error = Column(String(300), nullable=True)


class Notification(Base):
  """Record of a sent push notification."""

  __tablename__ = "notifications"

  id = Column(String(64), primary_key=True)
  owner_id = Column(Integer, ForeignKey("owner.id"), nullable=False)
  source_type = Column(String(16), nullable=False)
  source_id = Column(String(64), nullable=True)
  title = Column(String(256), nullable=False)
  body = Column(Text, nullable=True)
  icon = Column(Text, nullable=True)
  target = Column(Text, nullable=True)
  actions = Column(JSON, nullable=True)
  tag = Column(String(128), nullable=True)
  # {"steps": [...], "current": n} while the work it reports is running; the
  # next send with this tag then updates the row (see push.py).
  progress = Column(JSON(none_as_null=True), nullable=True)
  sent_at = Column(DateTime, default=lambda: datetime.now(UTC))
  clicked_at = Column(DateTime, nullable=True)
  # Explicitly marked read in the notification panel (individually or in bulk).
  # Distinct from clicked_at, which records a tap on the OS push itself —
  # bulk-marking THAT would fabricate click data.
  read_at = Column(DateTime, nullable=True)
  # Opening the panel acknowledges an arrival without marking its row read.
  seen_at = Column(DateTime, nullable=True)


class ToolOutput(Base):
  """Full text of a large tool result, stored compactly out-of-band.

  The chat transcript blob (`Chat.messages`) and the live / catch-up event
  stream carry only a bounded head+tail excerpt of a big tool output; the full
  text lives here, keyed by the tool's stable identity, and `ToolBlock` fetches
  it lazily on expand via GET /api/chats/{chat_id}/tool-output/{tool_use_id}.

  Why a table, not a file: `db/` (ultimate.db) is gitignored, so these blobs
  are correctly EXCLUDED from the nightly `/data` git safety-net (we do not want
  megabytes of tool output versioned every night), and the rows ride the chat
  lifecycle for free — soft-delete keeps them (a recovered chat re-shows its
  outputs), the hard-purge sweep drops them with their chat, and
  `tool_output_retention` releases those of long-idle chats under the owner's
  window (the transcript excerpt stays). Written via the
  single-writer actor's `StashToolOutput` command as an insert/upsert on the
  composite PK (race-immune; see chat_writer.py). The TEXT payload is a
  self-describing compressed frame; the read boundary also accepts legacy
  plain text while a bounded background fix-forward updates old rows. Keeping
  one column preserves SQLite/PostgreSQL portability without a schema migration.
  `create_all` builds this table on the next boot — a new table needs no ALTER
  migration (see schema_migrations.run_migrations)."""

  __tablename__ = "tool_outputs"

  chat_id = Column(
    String(64), ForeignKey("chats.id"), primary_key=True, index=True
  )
  # The tool_use_id (Claude) / ThreadItem id (Codex) — stable emit→read and
  # unique within the chat, which is all the composite PK needs.
  tool_use_id = Column(String(128), primary_key=True)
  output = Column(CompressedToolOutputText(), nullable=False, default="")
  created_at = Column(DateTime, default=lambda: datetime.now(UTC))


class GeneratedFile(Base):
  """Metadata for one immutable agent-created deliverable.

  ``name`` is the chat-scoped display/download key. ``path`` is an opaque
  filename relative to that chat's managed deliverable store, never a provider
  working path. Rows are inserted through the chat writer after the bytes have
  been frozen, so an overwritten inbox file cannot mutate an older transcript
  download.
  """

  __tablename__ = "generated_files"

  chat_id = Column(
    String(64), ForeignKey("chats.id"), primary_key=True, index=True
  )
  name = Column(String(255), primary_key=True)
  path = Column(String(128), nullable=False)
  size = Column(Integer, nullable=False)
  mime_type = Column(String(128), nullable=False)
  created_at = Column(DateTime, default=lambda: datetime.now(UTC))


class Connector(Base):
  """Owner-managed remote MCP endpoint shared by both agent providers."""

  __tablename__ = "connectors"

  id = Column(Integer, primary_key=True, index=True)
  # Stable authorization identity. SQLite may reuse an INTEGER PRIMARY KEY
  # after deletion, so broker capabilities must never authorize by ``id``
  # alone or an old turn could reach a later connector that reused the row id.
  capability_id = Column(
    String(64), nullable=False, unique=True, index=True,
    default=lambda: secrets.token_hex(32),
  )
  slug = Column(String(64), nullable=False, unique=True, index=True)
  name = Column(String(128), nullable=False)
  url = Column(String(2048), nullable=False)
  auth_header = Column(String(64), nullable=True)
  auth_value_encrypted = Column(Text, nullable=True)
  enabled = Column(Boolean, nullable=False, default=True, server_default=true())
  tools_json = Column(JSON, nullable=False, default=list)
  est_tokens = Column(Integer, nullable=False, default=0, server_default="0")
  status = Column(String(16), nullable=False, default="ok", server_default="ok")
  status_detail = Column(Text, nullable=True)
  created_at = Column(DateTime, default=lambda: now_naive_utc())
  last_checked_at = Column(DateTime, nullable=True)


class ConnectorOAuth(Base):
  """OAuth grant state for one connector (MCP authorization, spec 2026-07-28).

  Discovery fields are cached from the probe's 401 challenge so sign-in and
  refresh never re-walk the well-known chain on the hot path. Token fields
  are Fernet-encrypted with their own salt and are write-only: they never
  appear in any API response — the registry exposes only ``signed_in`` and
  the granted scopes. Rows are keyed 1:1 to the connector and die with it.
  """

  __tablename__ = "connector_oauth"

  connector_id = Column(
    Integer,
    ForeignKey("connectors.id", ondelete="CASCADE"),
    primary_key=True,
  )
  # Discovery (RFC 9728 protected-resource metadata → RFC 8414/OIDC).
  resource = Column(String(2048), nullable=False)  # canonical MCP URL (RFC 8707)
  issuer = Column(String(512), nullable=False)
  authorization_endpoint = Column(String(2048), nullable=False)
  token_endpoint = Column(String(2048), nullable=False)
  registration_endpoint = Column(String(2048), nullable=True)
  revocation_endpoint = Column(String(2048), nullable=True)
  scopes_advertised = Column(JSON, nullable=False, default=list)
  # Grant state (all write-only; encrypted with the oauth Fernet salt).
  access_token_encrypted = Column(Text, nullable=True)
  refresh_token_encrypted = Column(Text, nullable=True)
  access_expires_at = Column(DateTime, nullable=True)
  scopes_granted = Column(JSON, nullable=False, default=list)
  connected_at = Column(DateTime, nullable=True)
  # How this grant was obtained. ``browser`` is the standard spec flow (an
  # authorization-server redirect back to this instance's callback). ``gcloud``
  # is the Google-account path: the redirect is Google's own hosted code-display
  # page and the client identity is the Cloud SDK's published installed-app
  # client, so the owner needs no Google Cloud console app. The flavor steers
  # sign-in only; refresh is identical once tokens are sealed.
  auth_mode = Column(
    String(16), nullable=False, default="browser", server_default="browser",
  )
  # Per-connection client identity, used only when the client is NOT the
  # issuer-shared registration — currently the gcloud installed-app client.
  # Preferred over ``OAuthClientRegistration`` at refresh time when present, so
  # a later bring-your-own Google client on the same issuer cannot collide.
  client_id = Column(String(512), nullable=True)
  client_secret_encrypted = Column(Text, nullable=True)
  # Google Cloud requires the caller to name a billing/quota project on every
  # request via the ``x-goog-user-project`` header; stored plainly (a project
  # id is not a secret) and attached by the broker for gcloud-mode grants.
  user_project = Column(String(256), nullable=True)


class OAuthClientRegistration(Base):
  """This instance's OAuth client identity at one authorization server.

  The spec requires client credentials to be keyed by AS issuer and never
  reused across servers. ``mode`` records how the identity was obtained:
  ``cimd`` (the instance's client-metadata URL — no stored secret) or
  ``dcr`` (RFC 7591 registration; secret encrypted when one was issued),
  ``byo`` (the owner's own client; secret encrypted here) or ``vault:<key>``
  (the owner's own client, its secret part ``client_secret`` of that key in
  the key vault; see ``connector_oauth.registration_identity``).
  """

  __tablename__ = "oauth_client_registrations"

  issuer = Column(String(512), primary_key=True)
  mode = Column(String(16), nullable=False)
  client_id = Column(String(512), nullable=False)
  client_secret_encrypted = Column(Text, nullable=True)
  registered_at = Column(DateTime, default=lambda: now_naive_utc())


class ThinkingTrace(Base):
  """Full reasoning text stored outside the bounded chat transcript.

  Thinking blocks at or below the inline threshold remain self-contained.
  Larger runs keep only identity, revision, duration, and completion metadata
  in ``Chat.messages`` / ``live_assistant`` and are fetched when that exact
  nested thought is opened.  A revision is the server-side Python character
  count; it lets a live client ask for at least the version it has observed.
  """

  __tablename__ = "thinking_traces"

  chat_id = Column(
    String(64), ForeignKey("chats.id"), primary_key=True, index=True
  )
  thinking_id = Column(String(128), primary_key=True)
  content = Column(Text, nullable=False, default="")
  revision = Column(Integer, nullable=False, default=0)
  complete = Column(Boolean, nullable=False, default=False)
  created_at = Column(DateTime, default=lambda: datetime.now(UTC))


# Retired Reviewer automatic comments leave the ``reviewer_automation_grants``
# and ``reviewer_automation_posts`` tables unmapped but in place: the previous
# release still maps them, and another installation may hold rows. Drop them
# only once no rollback target maps them.


class ContributionAutopilot(Base):
  """Platform-owned authorization + claim state for one contribution's autopilot.

  The Contribute mini-app's ledger (``contributions/<id>.json`` in app storage)
  is AGENT-WRITABLE, so nothing there can be trusted as consent or as claim
  truth. This table is the trust anchor: one row per (app_id, record_id), written
  ONLY by platform code — the submit endpoints stamp the grant when the owner
  clicks Send, the owner-confirmed toggle stamps it for a PR that is already
  open, and the autopilot endpoints move the claim/round state. A forged
  ``autopilot`` block in the ledger changes nothing; every enforcement path reads
  this row. The ledger block is a one-way MIRROR of these fields for the UI/cron.

  ``create_all`` builds this table on the next boot — a new table needs no ALTER
  migration (see ``schema_migrations.run_migrations``).
  """

  __tablename__ = "contribution_autopilot"

  # (app_id, record_id) — the same identity the ledger file uses, but held here
  # where only the platform can write it. record_id is the ledger record's `id`.
  app_id = Column(
    Integer, ForeignKey("apps.id"), primary_key=True
  )
  record_id = Column(String(128), primary_key=True)
  # The grant: True once Send stamped consent, flipped False by an owner Pause.
  # Absent row = classic manual flow; this is the only authorization autopilot
  # ever consults.
  enabled = Column(Boolean, nullable=False, default=True)
  granted_at = Column(DateTime, nullable=True, default=None)
  # The reviewed head the grant was issued against — a re-send refreshes it.
  granted_head_sha = Column(String(64), nullable=True, default=None)
  # Immutable public/local target stamped from the successful owner-approved
  # submission. The contribution ledger is agent-writable, so follow-up routes
  # must never recover these authority-bearing values from it.
  target_repo = Column(String(256), nullable=True, default=None)
  target_pr_number = Column(Integer, nullable=True, default=None)
  target_head_repository = Column(String(256), nullable=True, default=None)
  target_branch = Column(String(256), nullable=True, default=None)
  target_repo_path = Column(String(1024), nullable=True, default=None)
  # "auto": a round pushes its validated fix itself. "ask": a round only
  # prepares the update and the owner's Update PR press publishes it. Held here
  # because the agent-writable ledger must not be able to widen it.
  push_mode = Column(String(8), nullable=False, default="auto", server_default="auto")
  # "idle" between rounds; "responding" while a round holds the claim;
  # "blocked" while an escalation awaits a reviewed repair. A blocker does
  # not revoke owner consent; only an explicit Pause disables that grant.
  state = Column(String(16), nullable=False, default="idle")
  blocked_at = Column(DateTime, nullable=True, default=None)
  # The live claim. run_id is a fresh uuid per round and is the round's whole
  # identity: /update, /reply, /complete, /escalate require the caller to
  # present it, so a zombie agent from a reclaimed round holds a dead id.
  run_id = Column(String(64), nullable=True, default=None)
  attention_key = Column(String(256), nullable=True, default=None)
  # Canonical timestamp copied from the claimed attention. Completion advances
  # the cursor to this value; an agent cannot choose its own future cursor.
  claimed_event_at = Column(String(40), nullable=True, default=None)
  # Successful server-mediated actions recorded during this claim. Completion
  # derives productivity from these fields instead of trusting agent prose.
  round_action = Column(String(16), nullable=True, default=None)
  round_head_sha = Column(String(64), nullable=True, default=None)
  # Exact GitHub URLs returned by recent server-mediated replies. Mirrored for
  # the scheduler so it ignores only Autopilot's own activity—not every comment
  # written by the owner's GitHub account.
  ignored_event_urls_json = Column(JSON, nullable=True, default=None)
  claimed_at = Column(DateTime, nullable=True, default=None)
  lease_expires_at = Column(DateTime, nullable=True, default=None)
  # The dedicated owner-visible chat where every round for this record runs.
  followup_chat_id = Column(
    String(64), ForeignKey("chats.id"), nullable=True, default=None
  )
  rounds_used = Column(Integer, nullable=False, default=0)
  # Retired: follow-up has no round budget. Kept only because existing
  # databases declare it NOT NULL; nothing reads it.
  max_rounds = Column(Integer, nullable=False, default=5)
  # Consecutive non-productive rounds (stale/failed); 2 in a row auto-escalates.
  consecutive_failures = Column(Integer, nullable=False, default=0)
  # Cursor: attention whose event timestamp is <= this is already settled, so a
  # re-posted event (incl. the agent's own reply seen by the next cron pass)
  # cannot re-trigger. Stored as the ISO string the ledger/GraphQL use.
  last_handled_event_at = Column(String(40), nullable=True, default=None)
  last_handled_attention_key = Column(String(256), nullable=True, default=None)
  # Capped audit log (newest last, trimmed to 30 entries): each entry is
  # {attention_key, run_id, started_at, finished_at, outcome, summary, head_sha}.
  rounds_json = Column(JSON, nullable=True, default=None)
  # The owner's own answers to the choices an escalation handed back, resolved
  # at Resume (contribution_choices.resolve_picks). The next round's brief
  # carries them once, then they are cleared. Held here, not in the ledger,
  # because the agent-writable ledger must not be able to put words in the
  # owner's mouth.
  owner_choices_json = Column(JSON, nullable=True, default=None)
  created_at = Column(DateTime, default=lambda: now_naive_utc())
  updated_at = Column(DateTime, default=lambda: now_naive_utc())


class ContributionReviewRun(Base):
  """Exact owner-approved public PR selection; never sourced from app storage.

  This new table is created by normal startup metadata.create_all. Targets are
  immutable; outcomes are private review evidence and public action receipts.
  """
  __tablename__ = "contribution_review_runs"
  id = Column(String(64), primary_key=True)
  app_id = Column(Integer, ForeignKey("apps.id"), nullable=True, index=True)
  owner_id = Column(Integer, ForeignKey("owner.id"), nullable=False)
  request_id = Column(String(64), nullable=False)
  mode = Column(String(24), nullable=False)
  github_actor_id = Column(String(64), nullable=False)
  app_nonce = Column(String(64), nullable=True)
  options_json = Column(JSON, nullable=True)
  targets_json = Column(JSON, nullable=False)
  outcomes_json = Column(JSON, nullable=False, default=dict)
  chat_id = Column(String(64), ForeignKey("chats.id"), nullable=False)
  revision = Column(Integer, nullable=False, default=0)
  created_at = Column(DateTime, default=lambda: now_naive_utc())
  __table_args__ = (
    UniqueConstraint("app_id", "request_id"),
    Index(
      "uq_contribution_review_runs_core_request",
      "owner_id", "request_id", unique=True,
      sqlite_where=text("app_id IS NULL"),
      postgresql_where=text("app_id IS NULL"),
    ),
  )


class DirectMergeAttempt(Base):
  """The owner's one-tap merge of one exact PR head, saved before its write is sent.

  The unique owner/work key is the fence: the same key a review run's merge
  uses, so one tap and one review grant can never both send a write for the
  same version. A row stays ``attempting`` or ``unknown`` until GitHub's answer
  is known; only a read-only look, or the one-hour dispatch window, frees it.

  This new table is created by normal startup metadata.create_all.
  """
  __tablename__ = "contribution_direct_merge_attempts"
  id = Column(Integer, primary_key=True, autoincrement=True)
  owner_id = Column(Integer, ForeignKey("owner.id"), nullable=False)
  work_key = Column(String(256), nullable=False)
  state = Column(String(16), nullable=False)  # attempting, unknown, merged or queued
  armed_at = Column(String(32), nullable=False)  # UTC ISO, the dispatch window's start
  __table_args__ = (UniqueConstraint("owner_id", "work_key", name="uq_direct_merge_attempt_key"),)


class ProjectSourceCopy(Base):
  """An immutable reviewed source package, separate from live membership."""
  __tablename__ = 'project_source_copies'
  id = Column(String(64), primary_key=True)
  project_id = Column(String(64), ForeignKey('projects.id', ondelete='CASCADE'), nullable=False, index=True)
  token_hash = Column(String(64), nullable=False, unique=True, index=True)
  package_json = Column(JSON(none_as_null=True), nullable=True)
  created_at = Column(DateTime, nullable=False, default=now_naive_utc)
  expires_at = Column(DateTime, nullable=False, index=True)
  revoked_at = Column(DateTime, nullable=True)


class ChatActivityPosition(Base):
  """A display frontier observed when an event became available in one chat.

  Not a delivery receipt. Separate chat keys prevent a broadcast from exposing
  another recipient's transcript identity. Missing historical positions stay
  missing rather than being reconstructed from today's streaming tail.
  """

  __tablename__ = "chat_activity_positions"
  chat_id = Column(String(64), ForeignKey("chats.id", ondelete="CASCADE"), primary_key=True)
  event_id = Column(String(128), primary_key=True)
  position = Column(JSON, nullable=True)


class TranscriptJSONText(TypeDecorator):
  """Exact JSON text for transcript bodies.

  SQLite gives a column declared JSON numeric affinity, which turns 1.0 into
  1 and loses large-integer precision. TEXT keeps the encoder's exact bytes;
  the legacy mirror concatenates these bytes, so they must be default
  ``json.dumps`` output (a JSON null body is the text ``null``).
  """
  impl = Text
  cache_ok = True

  def process_bind_param(self, value, _dialect):
    return json.dumps(value)

  def process_result_value(self, value, _dialect):
    return json.loads(value) if value is not None else None


class TranscriptJSONProjection(TranscriptJSONText):
  """An exact JSON scalar projection; absent (or JSON null) is SQL NULL."""
  cache_ok = True

  def process_bind_param(self, value, _dialect):
    return None if value is None else json.dumps(value)


class ChatMessage(Base):
  """One unchanged transcript item; position, not optional identity, is its key.

  Projections are lookup hints derived from ``body`` by
  ``transcript_rows.attributes``. ``body`` stays the last column so scans of
  the small projections never read a large body's overflow pages. Deleting a
  chat removes its rows through the ``chats_deleted`` trigger (both images).
  """
  __tablename__ = "chat_messages"
  __table_args__ = (
    Index("ix_chat_messages_message_key", "chat_id", "message_key"),
    Index("ix_chat_messages_client_id", "chat_id", "client_id"),
  )
  chat_id = Column(String(64), ForeignKey("chats.id", ondelete="CASCADE"), primary_key=True)
  seq = Column(Integer, primary_key=True)
  # json.dumps(str(body["id"])): the indexed equality key for id lookups.
  message_key = Column(Text, nullable=True)
  # The exact id value (any JSON type) for identity coordinates.
  message_id = Column(TranscriptJSONProjection, nullable=True)
  # The exact cid, or for a cid-less legacy user row its derived legacy-<ts>
  # identity (chat_writer.cid_of, flagged DERIVED_CID): one equality lookup.
  client_id = Column(TranscriptJSONProjection, nullable=True)
  role = Column(Text, nullable=True)
  ts = Column(TranscriptJSONProjection, nullable=True)
  flags = Column(Integer, nullable=False, default=0)
  body = Column(TranscriptJSONText, nullable=False)


class ChatTranscriptDamage(Base):
  """Exact bytes of a legacy transcript value its rows do not reproduce.

  A value that was not a JSON message list is written in the same
  transaction that replaced the chat's rows with a visible recovery
  placeholder; migration 0123 also keeps any legacy value the rows did not
  reproduce when it retired the column. So the original is never lost.
  Removed only with its chat.
  """
  __tablename__ = "chat_transcript_damage"
  id = Column(Integer, primary_key=True, autoincrement=True)
  chat_id = Column(String(64), ForeignKey("chats.id", ondelete="CASCADE"), nullable=False, index=True)
  raw = Column(LargeBinary, nullable=False)
  error = Column(Text, nullable=False)
  recorded_at = Column(DateTime, nullable=False, default=now_naive_utc)


class LocationPosition(Base):
  """One device location fix uploaded by the native mobile app's web view.

  The native app hands positions to the top-frame page through
  ``window.MobiusNative``; the page is the only route to the server, so it
  queues fixes and POSTs them to ``/api/location/batch``. Positions arrive in
  batches, out of order, and a rare batch can be delivered twice — so storage
  is idempotent on ``(owner_id, device_id, device_timestamp_ms)``. The device
  fix time is the identity key, not arrival order.

  ``device_id`` is optional; it defaults to the empty string rather than NULL
  so the uniqueness key stays well-defined (SQLite treats NULLs as distinct,
  which would defeat deduplication for the common single-device case). All
  fields the device could not determine are stored as NULL, except latitude
  and longitude, which a stored fix always has.

  This is a new table, so ``create_all`` adds it to existing installations
  without an ALTER migration.
  """

  __tablename__ = "location_positions"
  __table_args__ = (
    UniqueConstraint(
      "owner_id", "device_id", "device_timestamp_ms",
      name="uq_location_owner_device_ts",
    ),
    Index("ix_location_owner_ts", "owner_id", "device_timestamp_ms"),
  )

  id = Column(Integer, primary_key=True, autoincrement=True)
  owner_id = Column(Integer, ForeignKey("owner.id"), nullable=False)
  # Opaque client-chosen device identifier; "" when the page did not supply one.
  device_id = Column(String(128), nullable=False, default="", server_default="")
  # Milliseconds since the epoch, from the device's location fix. The dedup key.
  device_timestamp_ms = Column(Integer, nullable=False)
  latitude = Column(Float, nullable=False)
  longitude = Column(Float, nullable=False)
  accuracy = Column(Float, nullable=True)
  altitude = Column(Float, nullable=True)
  speed = Column(Float, nullable=True)
  heading = Column(Float, nullable=True)
  # When this server received and stored the fix; distinct from the fix time so
  # delayed offline uploads cannot be mistaken for when the device was there.
  received_at = Column(DateTime, nullable=False, default=now_naive_utc)


class LocationTrackingDevice(Base):
  """Whether one phone is tracking, and its options, as that phone reported.

  Each phone writes only its own row when tracking starts, stops, or changes
  pace, so other surfaces (a viewer on a laptop) can show the current state:
  tracking is on when any phone's row says so. A row never starts or stops a
  phone; each phone resumes only its own tracking after a reload in the same
  app session. ``reported_at`` is the phone's own clock when it decided the
  change, so a slower, older report cannot overwrite a newer one.

  This is a new table, so ``create_all`` adds it to existing installations.
  """

  __tablename__ = "location_tracking_devices"

  owner_id = Column(Integer, ForeignKey("owner.id"), primary_key=True)
  # The same opaque phone id the phone stamps on its uploaded fixes.
  device_id = Column(String(128), primary_key=True)
  enabled = Column(Boolean, nullable=False, default=False, server_default=false())
  # The phone's last startLocation options: {background, interval, distance}.
  # JSON so option shape can grow without a migration.
  options_json = Column(JSON, nullable=False, default=dict)
  # Milliseconds since the epoch on the phone when it made this change.
  reported_at_ms = Column(Integer, nullable=False)
  updated_at = Column(DateTime, nullable=False, default=now_naive_utc)
