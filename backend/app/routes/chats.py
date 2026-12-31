"""Routes for chat CRUD operations."""

import asyncio
import contextlib
import hashlib
import json
import logging
import re
import threading
import time
from datetime import UTC, datetime, timedelta
from dataclasses import dataclass
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import JSONResponse, PlainTextResponse, Response
from starlette.concurrency import run_in_threadpool
from pydantic import AfterValidator, BaseModel, Field, field_validator
from sqlalchemy import JSON, Text, and_, case, cast, func, or_, select, tuple_, type_coerce
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.context_budget import CLAIM_SUMMARY_CHARS, CLAIM_TEXT_CHARS
from app import chat_authors, chat_shares, chat_writer, transcript_rows
from app.app_chat_scopes import (
  SCOPE_MAX, ScopedStartRefused, chat_scope, chat_scope_is,
)
from app.chat_handoffs import project_handoff, read_page_handoff_facts
from app import (
  activity,
  agent_relay,
  auth,
  chat_archive,
  chat_failure_activity,
  chat_search,
  connector_confirmations,
  drawer_pins,
  guest_responses,
  models,
  project_agent_access,
  project_guest_chats,
  providers,
  questions,
  schemas,
  secure_inputs,
  side_questions,
)
from app.chat_visibility import (
  coerce_agent_settings,
  listed_in_owner_drawer,
  provider_switch_allowed,
  visible_in_owner_drawer,
)
from app.chat_event_sink import active_sink_assistant_message_id
from app.chat_message_identity import assistant_message_run_id
from app.run_end_times import restart_paused_ts, run_ended_ts
from app.owner_input_requests import (
  needs_owner_chat_ids, owner_projection, owner_waiting_chat_ids, requests_need_owner,
)
from app.chat_activity import chat_activity_page
from app.chat_waits import (
  outstanding_wait_chat_ids,
  outstanding_waits_for_chat,
  serialize_wait,
)
from app.turn_results import running_turn_results
from app.config import get_settings
from app.chat import (
  _finish_run,
  _global_stop_targets,
  bump_run_generation,
  guest_may_stop,
  is_chat_running,
  is_chat_busy,
  mark_chat_deleted,
  recover_chat_generation,
  stop_chat_for,
  continuation_handoff_for_chat,
  continuation_wait_for_chat,
)
from app.broadcast import get_system_broadcast
from app.chat_compaction_state import compaction_kind
from app.recovery_notifications import (
  complete_recovery_action,
  publish_recovery_notification,
  recovery_resource_generation,
  validate_recovery_action,
  stage_recovery_notification,
)
from app.chat_retention import purge_expired_chat_tombstones
from app.project_retention import serialize_project_lifecycle
from app.chat_titles import (
  apply_generated_title,
  first_user_message_title,
  renamed_event,
)
from app.database import SessionLocal, get_db
from app.settled import run_settled
from app.delegations import (
  background_helper_chat_ids, delegation_statuses, serialize_background_helpers,
)
from app.goal_plans import (
  goal_handoff_candidate_chat_ids,
  presented_deferred_goals,
  presented_dependency_goals,
  presented_goal,
)
from app.helper_transcripts import read_helper_conversation
from app.memory_observability import record_memory_checkpoint_once
from app.owner_input import OwnerInputKind
from app.deps import (
  Principal, acts_for_guest, get_current_owner_for_lifecycle_control,
  get_current_owner_for_full_access_control,
  get_chat_lifecycle_observer, get_chat_lifecycle_principal,
  get_chat_view_principal, get_owner_or_chat_embed_principal,
  get_owner_chat_embed_or_guest_principal,
  get_current_owner, get_principal,
  reject_cross_site, require_nondelegated_owner_control,
  require_chat_embed_operation, is_chat_guest, is_owner_input_principal,
)
from app.resource_access import (
  get_active_chat_for_principal,
  get_active_chat_or_404,
  require_active_chat_access,
)
from app.run_state import (
  has_nonterminal_run,
  has_running_run,
  running_chat_ids,
  running_goal_objective,
)
from app.schemas import ChatCompactRequest, ChatPatch, ChatProviderSwitch
from app.timeutil import now_naive_utc, SOFT_DELETE_TTL
from app.tool_output_storage import (
  TOOL_OUTPUT_STORAGE_PREFIX,
  decode_tool_output,
  tool_output_length,
)
from app.usage_metrics import (
  CHAT_TOKEN_FIELDS,
  cost_is_estimate,
  run_usage_quality,
  summarize_chat_run_tokens,
)

log = logging.getLogger(__name__)

router = APIRouter(prefix="/api/chats", tags=["chats"])
_OWNER_CHAT_CREATE_LOCK = threading.Lock()


def _open_question_id_for(chat: models.Chat) -> str | None:
  """The chat's open AskUserQuestion id, for the read APIs.

  The durable `pending_question_id` marker is the source of truth (survives
  restart, position-independent). The in-memory registry covers only the brief
  live window before QuestionCommit persists the marker. Reads `chat.id` and the
  scalar column, so it is safe on the lightweight /runtime load too.
  """
  if chat.pending_question_id is not None:
    return chat.pending_question_id
  pending = questions.get(chat.id)
  return pending.question_id if pending is not None else None


def _recovery_run_id(db: Session, chat_id: str) -> str | None:
  """Name the exact idle physical attempt a rendered Resume may replace."""
  if is_chat_running(chat_id):
    return None
  row = db.query(models.ChatRun.id).filter(
    models.ChatRun.chat_id == chat_id,
  ).order_by(models.ChatRun.started_at.desc(), models.ChatRun.id.desc()).first()
  return row[0] if row is not None else None


def _latest_run_snapshot(
  db: Session, chat_id: str,
) -> tuple[str | None, str | None, int]:
  """Return one revisioned runtime identity for browser reconciliation."""
  row = db.query(
    models.ChatRunUpdate.chat_run_id,
    models.ChatRunUpdate.status,
    models.ChatRunUpdate.id,
  ).filter(
    models.ChatRunUpdate.chat_id == chat_id,
  ).order_by(models.ChatRunUpdate.id.desc()).first()
  return (row[0], row[1], row[2]) if row is not None else (None, None, 0)


# The version key detects change in a dependency's outcome without reading
# it whole: its first _KEY_TEXT_CHARS characters plus its total length. An
# outcome is written whole once, when the dependency resolves (or its source
# is retained), so a later write changes its length or its head. The head
# is sized to hold what a Goal card shows of a claim (its summary and outcome
# at their display limits) with room for the outcome's other fields.
_KEY_TEXT_CHARS = 2 * (CLAIM_SUMMARY_CHARS + CLAIM_TEXT_CHARS)


def _lifecycle_projection_key(
  db: Session, chat_id: str, runtime_revision: int, *, include_foreign_context: bool,
) -> str:
  """Version the detail cards projected from lifecycle rows, not Chat.messages.

  Settled Wait, terminal Goal and dependency cards, restart receipts and their
  continuation hold, and "needed by" backlinks on this chat's question cards
  change without a transcript write, so ``updated_at`` alone cannot prove a
  retained detail page current. Their anchors come from the transcript, which
  ``updated_at`` already versions. Armed waits and open Goals are left out:
  runtime carries them itself, and a routine check or plan revision must not
  invalidate the page. Keep this in step with the read-side projections in
  ``_chat_detail_response``.
  """
  from app.goal_dependencies import outstanding_dependencies

  wait, goal, dependency = models.ChatWait, models.ChatGoal, models.GoalDependency
  waits = db.query(
    wait.id, wait.kind, wait.status, wait.checks_count, wait.met_at, wait.cancelled_at,
    wait.last_checked_at, wait.resume_delivered_at, wait.received_run_id,
    wait.result_disposition, wait.result_disposed_at,
  ).filter(
    wait.chat_id == chat_id, wait.status.in_(("met", "expired", "failed", "cancelled")),
  ).order_by(wait.id).all()
  goals = db.query(goal.id, goal.status, goal.revision, goal.completed_at).filter(
    goal.chat_id == chat_id, goal.status.in_(("completed", "cannot_complete", "cancelled")),
  ).order_by(goal.id).all()
  # A dependency's outcome and a claim's summary can be long: the key reads
  # what the cards show of them (a bounded head) and their length, never the
  # whole text. An outcome is written whole when it resolves.
  outcome_text = cast(dependency.outcome_json, Text)
  dependencies = db.query(
    dependency.id, dependency.resolved_at, dependency.result_disposition,
    dependency.result_disposed_at, dependency.received_run_id, dependency.withdrawn_at,
    func.substr(outcome_text, 1, _KEY_TEXT_CHARS).label("outcome_head"),
    func.length(outcome_text).label("outcome_chars"),
    dependency.outcome_json["source_chat_id"].as_string().label("outcome_source"),
    dependency.target_chat_id, dependency.target_claim_id,
  ).filter(dependency.waiting_chat_id == chat_id).order_by(dependency.id).all()
  # Goal cards also carry their helper tree, whose statuses follow child runs.
  helpers = db.query(
    models.Delegation.id, models.Delegation.cancelled_at,
    models.Delegation.interrupted_at, models.Delegation.child_chat_id,
  ).filter(
    models.Delegation.goal_id.in_([row.id for row in goals]),
  ).order_by(models.Delegation.id).all() if goals else []
  helper_runs = db.query(func.max(models.ChatRunUpdate.id)).filter(
    models.ChatRunUpdate.chat_id.in_({row.child_chat_id for row in helpers}),
  ).scalar() if helpers else None
  parts = [
    # Wait and Goal cards also read this chat's run rows (receipts, goal links).
    runtime_revision,
    *([list(row) for row in rows] for rows in (waits, goals, dependencies, helpers)),
    helper_runs,
  ]
  if include_foreign_context:
    # Dependency cards name their source chat, and question cards name the
    # chats whose live Goals need them.
    claim_ids = {row.target_claim_id for row in dependencies if row.target_claim_id}
    claims = db.query(
      models.AgentWorkClaim.id, models.AgentWorkClaim.acquisition_id,
      models.AgentWorkClaim.owner_chat_id,
      func.substr(models.AgentWorkClaim.summary, 1, _KEY_TEXT_CHARS),
      func.length(models.AgentWorkClaim.summary),
    ).filter(
      models.AgentWorkClaim.id.in_(claim_ids),
    ).order_by(models.AgentWorkClaim.id).all() if claim_ids else []
    source_ids = {row.target_chat_id for row in dependencies} | {
      row.outcome_source for row in dependencies
    } | {row.owner_chat_id for row in claims}
    source_ids.discard(None)
    sources = db.query(models.Chat.id, models.Chat.title, models.Chat.deleted_at).filter(
      models.Chat.id.in_(source_ids),
    ).order_by(models.Chat.id).all() if source_ids else []
    backlinks = outstanding_dependencies(db).join(
      goal, goal.id == dependency.waiting_goal_id,
    ).join(models.Chat, models.Chat.id == dependency.waiting_chat_id).filter(
      dependency.target_kind == "owner_card", dependency.target_chat_id == chat_id,
      goal.status.in_(("open", "stopped")), goal.chat_id == models.Chat.id,
      models.Chat.deleted_at.is_(None),
    ).with_entities(
      dependency.id, dependency.target_question_id, models.Chat.id, models.Chat.title,
    ).order_by(dependency.id).all()
    parts += [[list(row) for row in rows] for rows in (claims, sources, backlinks)]
  encoded = json.dumps(parts, default=str, sort_keys=True, separators=(",", ":"))
  return hashlib.sha256(encoded.encode()).hexdigest()[:24]


def _active_assistant_message_id(
  chat: models.Chat,
) -> str | None:
  """Return the one assistant row allowed to own a live browser surface.

  The in-process sink wins during a steer because it rotates before its next
  snapshot commits. Otherwise the actor-owned durable scalar covers both the
  bounded live snapshot and a question already merged into history. The latter
  is why this cannot be inferred from `live_assistant`: QuestionCommit clears
  that JSON value by design while the parked card still owns the browser row.
  """
  sink_id = active_sink_assistant_message_id(chat.id)
  if sink_id:
    return sink_id
  value = chat.active_assistant_message_id
  return str(value) if value else None

# Separate router for the app-attributed chat contract (design §1). It
# lives under its own /api/app-chats prefix so the owner-only /api/chats
# surface stays unambiguously owner-only — the app path is additive and
# greppable, not a flag threaded through the owner routes.
app_chat_router = APIRouter(prefix="/api/app-chats", tags=["app-chats"])

# SOFT_DELETE_TTL is imported from app.timeutil — one shared window for chat +
# app soft-delete so the two recovery periods can't drift.

# The expanded tool UI renders at most this much text. Slice in SQLite so a
# multi-megabyte result is never materialized in the API process or browser just
# to paint the preview. Read one extra sentinel character to detect truncation
# without making SQLite scan the full value with ``length()``. The exact value
# remains available through the same endpoint when the user explicitly copies.
TOOL_OUTPUT_PREVIEW_CHARS = 20_000
THINKING_TRACE_PREVIEW_CHARS = 20_000


def _project_legacy_memory_recall_sidecars(
  messages: list[dict],
  *,
  chat_id: str,
  db: Session,
  live_message: dict | None = None,
) -> list[dict]:
  """Recover old Memory receipts before large-output excerpts are removed.

  Only legacy Memory tool ids are queried, and SQL returns at most the bounded
  tail that can contain the structured receipt. This preserves lazy loading for
  every ordinary tool and avoids repeatedly hydrating complete recalled notes
  on chat reads.
  """
  from app.chat_transcript import (
    legacy_memory_recall_output_ids,
    project_legacy_memory_recalls,
  )
  from app.memory_provider import resolve_recall_binding
  from app.memory_recall import MAX_RECALL_RESULT_SCAN_CHARS

  # Recognizing HISTORY only requires that the path once belonged to a
  # grant holder. Uninstalling Memory must not retroactively strip citations
  # from transcripts the owner already read, so the read path deliberately
  # accepts soft-deleted providers where the mint path would not.
  binding = resolve_recall_binding(db, include_uninstalled=True)
  tool_ids = legacy_memory_recall_output_ids(
    messages,
    binding=binding,
    live_message=live_message,
  )
  if not tool_ids:
    return messages

  # Keep legacy plain-text reads bounded in SQL. A compressed frame must be
  # selected whole so the codec can inflate its tail, but it is already much
  # smaller than the original note bodies.
  stored_output = cast(models.ToolOutput.output, Text)
  output_length = func.length(stored_output)
  legacy_tail_start = case(
    (
      output_length > MAX_RECALL_RESULT_SCAN_CHARS,
      output_length - MAX_RECALL_RESULT_SCAN_CHARS + 1,
    ),
    else_=1,
  )
  stored_or_legacy_tail = case(
    (
      func.substr(
        stored_output, 1, len(TOOL_OUTPUT_STORAGE_PREFIX),
      ) == TOOL_OUTPUT_STORAGE_PREFIX,
      stored_output,
    ),
    else_=func.substr(
      stored_output,
      legacy_tail_start,
      MAX_RECALL_RESULT_SCAN_CHARS,
    ),
  )
  rows = db.query(
    models.ToolOutput.tool_use_id,
    stored_or_legacy_tail,
  ).filter(
    models.ToolOutput.chat_id == chat_id,
    models.ToolOutput.tool_use_id.in_(tool_ids),
  ).all()
  return project_legacy_memory_recalls(
    messages,
    binding=binding,
    output_tails={
      tool_use_id: decode_tool_output(stored)[-MAX_RECALL_RESULT_SCAN_CHARS:]
      for tool_use_id, stored in rows
    },
    live_message=live_message,
  )


def _drain_writer_before_sidecar_read(
  db: Session,
  chat_id: str,
  sidecar: str,
) -> None:
  """Fence queued sidecar writes and refresh the request's read snapshot."""
  from app.chat_writer import ACK_TIMEOUT_SECS, Barrier, get_writer

  try:
    get_writer().submit(Barrier()).result(timeout=ACK_TIMEOUT_SECS)
  except Exception as exc:
    log.warning("%s barrier failed for chat %s: %s", sidecar, chat_id, exc)
    raise HTTPException(
      status_code=503,
      detail=f"{sidecar} is temporarily unavailable",
    )

  # Authentication dependencies may already have opened a read transaction on
  # this request-scoped session. End that read-only snapshot after the barrier
  # so the query can see the writer's just-committed stash.
  db.rollback()


class ChatUpdate(BaseModel):
  title: str | None = None
  messages: list[dict] | None = None


class ChatCreate(ChatUpdate):
  # Stable identity for a client retry whose first response may have been lost.
  # It is owner-scoped by the route and derives an opaque UUID rather than being
  # stored as user-visible chat metadata.
  recovery_request_id: str | None = Field(default=None, min_length=1, max_length=128)
  # A client-minted chat id. A brand-new chat's draft surface mounts before its
  # allocation request settles, so the client owns the id from birth: the
  # surface (keyed by chat id) never has to be renamed or remounted when the row
  # lands. Create is idempotent on it — a retried allocation returns the same row
  # instead of duplicating it — exactly like
  # recovery_request_id. Validated as a real UUID below so it matches the shape
  # the server otherwise mints and cannot be an arbitrary primary key.
  id: str | None = Field(default=None, min_length=1, max_length=64)
  agent: schemas.UpdateAgentChoice | None = None
  # One-shot filing only after this chat explicitly completes a Goal.
  archive_on_goal_complete: bool = False


def _project_ref_for_chat(db: Session, chat) -> dict | None:
  """Live project membership for one chat, or None.

  Membership is the chat's ``Chat.project_id`` link, as in the drawer query. A
  soft-deleted project is excluded, so its chip never appears.
  """
  project_id = getattr(chat, "project_id", None)
  if not project_id:
    return None
  row = (
    db.query(
      models.Project.id,
      models.Project.name,
      models.Project.root_path,
      models.Project.color,
    )
    .filter(
      models.Project.deleted_at.is_(None),
      models.Project.id == project_id,
    )
    .first()
  )
  if row is None:
    return None
  # root_path is the project's logical locator under the data dir; the composer
  # uses it to turn an @-mentioned file into an ordinary path for the agent.
  return {
    "id": row[0],
    "name": row[1],
    "root_path": row[2],
    "color": row[3],
  }


def _chat_create_response(chat: models.Chat, db: Session) -> dict:
  detail = _chat_detail_response(chat, db=db)
  return {
    **_owner_chat_summary(chat, project_ref=_project_ref_for_chat(db, chat), shared_with=[]),
    "messages": detail["messages"],
    "detail": detail,
  }


class PinnedOrderItem(BaseModel):
  """One identity in the drawer's combined pinned list."""

  kind: Literal["chat", "app", "project"]
  id: str = Field(min_length=1, max_length=128)


class PinnedOrderUpdate(BaseModel):
  """The complete top-to-bottom order of every currently pinned item."""

  items: list[PinnedOrderItem] = Field(min_length=1, max_length=5000)
  pin_intent_client: str | None = Field(default=None, min_length=1, max_length=64)
  pin_intent_version: int | None = Field(default=None, ge=1)


_coerce_agent_settings = coerce_agent_settings


def _mirror_agent_defaults(
  db: Session,
  *,
  data_dir: str,
  provider_id: str,
  settings_obj: dict,
  owner_pick: bool,
) -> None:
  """Repair the best-effort defaults mirrored from a committed chat choice.

  Only the owner's own pick becomes the default for new chats; an agent
  switching one chat's provider leaves it alone.
  """
  if not owner_pick:
    return
  _save_picker_choice(data_dir, provider_id, settings_obj)
  owner = db.query(models.Owner).first()
  if owner is not None and owner.provider != provider_id:
    owner.provider = provider_id
    db.commit()


def _bind_model_installation(
  body: ChatPatch | ChatProviderSwitch, patch: dict, adapter: providers.BaseProvider | None,
) -> None:
  """An old picker, retry or copy cannot select a replacement installation."""
  installation = adapter.model_installation if isinstance(adapter, providers.AppModelProvider) else None
  if "expected_model_installation" in body.model_fields_set and (
    not installation or installation != body.expected_model_installation
  ):
    raise HTTPException(409, "The model installation changed. Choose a model again.")
  # None removes any previous binding on a switch back to a built-in.
  patch["model_installation"] = installation


def _save_picker_choice(data_dir: str, provider_id: str, settings: dict) -> None:
  """Mirror the committed choice, including on an idempotent switch retry."""
  def merge(current):
    current["provider"] = provider_id
    if settings.get("model"):
      current.pop("model_installation", None)
    current.update({k: settings[k] for k in providers.CHAT_MODEL_KEYS if settings.get(k) is not None})
    return current

  providers.update_agent_settings(data_dir, merge)


def _switch_request_fingerprint(provider_id: str, settings_patch: dict) -> str:
  """Bind an idempotency key to the provider/settings it represents."""
  payload = json.dumps(
    {"provider": provider_id, "settings": settings_patch},
    ensure_ascii=True,
    sort_keys=True,
    separators=(",", ":"),
  ).encode("utf-8")
  return hashlib.sha256(payload).hexdigest()


_visible_in_owner_drawer = visible_in_owner_drawer


def _owner_projection_fields(db: Session, chat, *, guest: bool = False) -> dict:
  """Chat detail's and runtime's names for the one owner projection; a shared
  chat's guest gets its questions only."""
  projection = owner_projection(db, chat)
  if guest:
    projection = guest_responses.questions_only(projection)
  return {"owner_requests": projection["requests"],
          "owner_block_run_id": projection["block_run_id"],
          "owner_requests_version": projection["requests_version"]}


_MAX_CHAT_SUMMARY_IDS = 200


def _owner_waiting_kind(
  chat,
  shows_requests: set[str],
  secure_input_chats: frozenset[str],
  *,
  running: bool,
) -> OwnerInputKind | None:
  """Which owner interaction a drawer row waits on, if any.

  The same signal surfaces a normally hidden chat in the drawer
  (``listed_in_owner_drawer``) and marks the row's "waiting for you" state.
  """
  if questions.owner_waiting(
    chat.pending_question_id, chat.id in shows_requests, running=running,
  ):
    return "question"
  return "secure_input" if chat.id in secure_input_chats else None


@router.post(
  "/{chat_id}/media-token",
  dependencies=[Depends(reject_cross_site)],
)
def issue_media_token(
  chat_id: str,
  principal: Principal = Depends(get_owner_chat_embed_or_guest_principal),
  db: Session = Depends(get_db),
):
  """Issues a short-lived media token scoped to one chat's uploads and media.

  <img> tags and direct image fetches can't set Authorization headers, so they
  must use ?token= query params. Passing the full 30-day owner JWT as a query
  param leaks it into access logs, browser history, and Referer headers.

  This endpoint mints a 15-minute token with scope='media' and media_chat=chat_id.
  The serve routes (uploads and media) accept ONLY these tokens on ?token=;
  they explicitly reject owner JWTs arriving via query params.

  Cache the returned token client-side (~10 min) and refresh on 401. The token is
  revoked by "sign out everywhere" like all other tokens (carries token_epoch).
  """
  if principal.scope == "app":
    raise HTTPException(status_code=403, detail="App token is not valid here.")
  require_chat_embed_operation(principal, "chat:media")
  require_active_chat_access(db, chat_id, principal)
  if principal.scope == "chat_embed":
    if principal.embed_session_id is None:
      raise HTTPException(status_code=401, detail="Malformed chat embed session.")
    token = auth.create_chat_embed_media_token(
      owner_username=principal.owner.username,
      token_epoch=principal.owner.token_epoch,
      app_id=principal.app_id,
      app_nonce=principal.app_instance_id,
      chat_id=chat_id,
      session_id=principal.embed_session_id,
      browser=principal.browser,
    )
  else:
    token = auth.create_media_token(
      chat_id=chat_id,
      owner_username=principal.owner.username,
      token_epoch=principal.owner.token_epoch,
      browser=principal.browser,
    )
  return {"token": token, "expires_in": 900}



def _owner_chat_summary(
  chat,
  *,
  durable_running: bool = False,
  handoff: dict | None = None,
  transient_owner_input_kind: OwnerInputKind | None = None,
  unseen_failure_version: int | None = None,
  project_ref: dict | None = None,
  shared: bool = False,
  shared_with: list[str] | None = None,
) -> dict:
  """Canonical owner-list shape for a Chat or its lightweight projection.

  ``project_ref`` is ``{"id", "name", "root_path", "color"}`` when the chat belongs to a live project,
  else None — the drawer renders it as a clickable project chip on the Recents
  row.
  """
  return {
    "id": chat.id,
    "title": chat.title,
    "updated_at": chat.updated_at.isoformat(),
    "activity_at": chat.activity_at.isoformat() if chat.activity_at else None,
    "pinned_at": chat.pinned_at.isoformat() if chat.pinned_at else None,
    # Archived chats stay in this list so the drawer can show them (and their
    # needs-you badges) under Archived; see app.chat_archive.
    "archived_at": chat.archived_at.isoformat() if chat.archived_at else None,
    "has_messages": bool(chat.has_messages),
    "created_by_app_id": chat.created_by_app_id,
    "project": project_ref,
    "running": durable_running or is_chat_running(chat.id),
    # Waiting is durable idle work, distinct from an agent actively streaming.
    # The drawer renders it explicitly rather than making an armed chat look
    # inactive or overloading the running indicator.
    "waiting": bool(handoff and handoff["kind"] == "automatic"),
    "handoff": handoff or {"kind": "none", "reason": None},
    # A turn parked on the owner's AskUserQuestion answer is `running` but is
    # NOT streaming — nothing to interrupt, and the card is durable — so the
    # shell excludes it from the reload-defer's active-turn test. The durable
    # column is the source of truth (see `_open_question_id_for`).
    "pending_question_id": chat.pending_question_id,
    # The shell only needs to know which non-secret interaction is waiting.
    # Questions win if a transient interaction somehow overlaps because their
    # durable id also governs answer routing and restart recovery.
    "owner_input_kind": (
      "question"
      if chat.pending_question_id is not None
      else transient_owner_input_kind
    ),
    "has_unseen_failure": unseen_failure_version is not None,
    "unseen_failure_version": unseen_failure_version,
    # Listed under Shared rather than Chats (chat_shares.live_shared).
    "shared": shared,
    # The people in it, by @handle: none when only a public link is on, and
    # null for a reader who is not told (the sharing sheet refuses them too).
    "shared_with": shared_with,
  }


def _reclaim_expired_tombstones_after_chat_write(db: Session) -> None:
  """Run unrelated retention cleanup without changing the write's outcome."""
  try:
    purge_expired_chat_tombstones(db)
  except Exception:
    db.rollback()
    # The requested create/delete is already committed. Retention retries at
    # the next chat lifecycle write or boot rather than falsifying its result.
    log.exception("Expired chat tombstone cleanup failed after chat write")


def _chat_message_matches_key(
  message: object,
  index: int,
  key: str,
) -> bool:
  """Match every durable address a frontend transcript row can carry."""
  if not isinstance(message, dict):
    return False
  target = str(key)
  if target.startswith("question:"):
    return any(isinstance(block, dict) and block.get("type") == "question" and block.get("question_id") == target[9:]
               for block in message.get("blocks") or [])
  message_id = message.get("id")
  if message_id is not None and str(message_id) == target:
    return True
  client_id = message.get("cid")
  if client_id is not None and str(client_id) == target:
    return True
  role = message.get("role")
  timestamp = message.get("ts")
  if timestamp is not None and f"{role}-{timestamp}" == target:
    return True
  return f"{role}-{index}" == target


def _question_anchor_index(messages, anchor_key):
  """Locate the nested card without hydrating every historical message.

  Saved rows are searched as nested JSON in storage, returning one scalar
  coordinate; an in-memory list is scanned. Live overlays stay dominant.
  """
  from app.chat_transcript import MaterializedHistory
  if not isinstance(messages, MaterializedHistory):
    return next((index for index, message in enumerate(messages)
      if _chat_message_matches_key(message, index, anchor_key)), None)
  if messages.live is not None and _chat_message_matches_key(messages.live, 0, anchor_key):
    return messages.live_index if messages.live_index >= 0 else len(messages.history)
  db = messages.history.db
  row = models.ChatMessage
  question_id = anchor_key[len("question:"):]
  if db.bind.dialect.name == "sqlite":
    blocks = func.json_each(case(
      (func.json_type(row.body, "$.blocks") == "array", func.json_extract(row.body, "$.blocks")),
      else_="[]",
    )).table_valued("value", "type")
    body = case((blocks.c.type == "object", blocks.c.value), else_="{}")
    match = select(1).select_from(blocks).where(
      func.json_extract(body, "$.type") == "question",
      func.json_extract(body, "$.question_id") == question_id,
    ).exists()
  else:
    saved_blocks = cast(row.body, JSON)["blocks"]
    blocks = func.json_array_elements(case(
      (func.json_typeof(saved_blocks) == "array", saved_blocks),
      else_=func.json_build_array(),
    )).table_valued("value")
    match = select(1).select_from(blocks).where(
      blocks.c.value.op("->>")("type") == "question",
      blocks.c.value.op("->>")("question_id") == question_id,
    ).exists()
  query = db.query(row.seq).filter(row.chat_id == messages.chat.id,
    row.seq < len(messages.history), match)
  if messages.live is not None and messages.live_index >= 0:
    query = query.filter(row.seq != messages.live_index)
  found = query.order_by(row.seq).first()
  return found[0] if found is not None else None


def _as_read_by(principal: Principal, db: Session, chat_id: str, response: dict) -> dict:
  """A read of the transcript: a shared chat's guest gets the guest's own, and
  another project member's reader gets it without the author's notes."""
  if is_chat_guest(principal):
    return guest_responses.chat(response)
  from app.agent_coordination import read_by_another
  from app.peer_message import without_notes
  return without_notes(response) if read_by_another(db, chat_id, principal.embed_reader) else response


def _chat_detail_window(
  messages: list,
  *,
  limit: int,
  before: int | None,
  anchor_key: str | None,
  after: int | None = None,
  metadata: list | None = None,
) -> tuple[list, int, bool | None]:
  """Select one authoritative detail window and report anchor coverage.

  Every window holds at most `limit` rows past its first (an anchor adds one
  predecessor), so a reopened long chat never hydrates its whole tail. The
  client compares `offset + len(messages)` with `total` to know whether the
  window reaches the latest message, and pages forward with `after`.
  """
  total = len(messages)
  if anchor_key is not None:
    is_question = anchor_key.startswith("question:")
    anchor_index = (_question_anchor_index(messages, anchor_key) if is_question else next((
      index for index, message in enumerate(metadata if metadata is not None else messages)
      if _chat_message_matches_key(message, index, anchor_key)
    ), None))
    if anchor_index is not None:
      # Keep one predecessor above the saved row. Without that small amount
      # of real scroll range, a row that becomes first in the cold window can
      # only sit at the list's 8px top padding; a saved positive viewport
      # offset is clamped even though the requested row was found. The reader
      # then returns to the right message at the wrong vertical position.
      # A bounded following range is enough to expose the requested row without
      # hydrating every later turn in a long-running chat; newer rows load
      # through the `after` cursor as the reader scrolls down.
      start = max(0, anchor_index - 1)
      end = min(total, anchor_index + limit)
      return messages[start:end], start, True
    start = max(0, total - limit)
    return messages[start:], start, False
  if after is not None:
    # `after` is the absolute index of the first message the client does NOT
    # have at the newer end of its window. Clamp like `before` so the reported
    # offset always equals the first returned row's index.
    start = min(max(after, 0), total)
    return messages[start:start + limit], start, None
  if before is not None:
    # `before` is an absolute index cursor. Clamp it to the transcript so a
    # negative value can't wrap to Python's from-the-end slicing, and an
    # out-of-range one can't report an offset past the last message.
    end = min(max(before, 0), total)
    start = max(0, end - limit)
    return messages[start:end], start, None
  start = max(0, total - limit)
  return messages[start:], start, None


def _branch_origin_ref(db: Session, chat: models.Chat) -> dict | None:
  """What the "Branched from" divider shows: the source's current title and
  whether it can still be opened. The provider fork point stays server-side."""
  origin = chat.branch_origin
  if not isinstance(origin, dict) or not origin.get("chat_id"):
    return None
  source = db.query(models.Chat.title, models.Chat.deleted_at).filter(
    models.Chat.id == origin["chat_id"],
  ).first()
  return {
    "chat_id": origin["chat_id"],
    "title": source.title if source is not None else origin.get("title"),
    "through_count": origin.get("through_count"),
    "available": source is not None and source.deleted_at is None,
  }


def _project_run_ended_times(db: Session, chat_id: str, page: list) -> list:
  """Give each assistant row of an ended run that run's end, `run_ended_ts`
  (see app.run_end_times), and each restart-paused row its park time,
  `restart_paused_ts` (a resumed run moves `run_ended_ts`), without touching
  the stored row."""
  def run_of(message):
    return (assistant_message_run_id(message.get("id"))
            if isinstance(message, dict) and message.get("role") == "assistant" else None)
  run_ids = [run_of(message) for message in page]
  ended = run_ended_ts(db, chat_id, set(run_ids))
  restart_rows = {
    index for index, (message, run_id) in enumerate(zip(page, run_ids))
    if run_id and any(
      isinstance(block.get("pause"), dict) and block["pause"].get("kind") == "restart"
      for block in (message.get("blocks") or []) if isinstance(block, dict)
    )
  }
  paused = restart_paused_ts(db, chat_id, {run_ids[index] for index in restart_rows})
  if not ended and not paused:
    return page
  result = list(page)
  for index, run_id in enumerate(run_ids):
    fields = {}
    if run_id in ended:
      fields["run_ended_ts"] = ended[run_id]
    if index in restart_rows and run_id in paused:
      fields["restart_paused_ts"] = paused[run_id]
    if fields:
      result[index] = {**page[index], **fields}
  return result


def _chat_detail_response(
  chat: models.Chat,
  *,
  db: Session,
  limit: int = 20,
  before: int | None = None,
  after: int | None = None,
  anchor_key: str | None = None,
  expose_session: bool = True,
  compact: bool = False,
  guest: bool = False,
) -> dict:
  """Canonical paginated chat payload shared by create and detail reads."""
  from app.chat_transcript import (
    compact_messages_for_detail,
    historical_tool_output_ids,
    materialized_messages,
    materialized_metadata,
    project_messages_for_detail,
  )
  from app.providers import effective_agent_settings

  # This read owner pins the scalar/live snapshot and every body window.
  # General History views must not hold an old read transaction across an
  # external writer acknowledgement (startup repair and send planning use it).
  transcript_rows.pin_read_snapshot(db)
  db.refresh(chat)
  all_msgs = materialized_messages(chat)
  running = is_chat_running(chat.id) or has_running_run(db, chat.id)
  live_message = all_msgs.live if running else None
  coordinates = materialized_metadata(chat, all_msgs)
  # A genuinely streaming assistant row must remain self-contained: the live
  # surface may need every block before the next event arrives. A runner parked
  # on an owner question is different. Nothing can extend that row until the
  # question is answered, so its already-settled activity can use the same lazy
  # compact projection as immutable history. The frontend deliberately does
  # not attach to the replay stream during this pause; answering reconnects it
  # before the provider can add more output.
  compact_exempt_live_message = (
    live_message
    if not (compact and questions.is_waiting(chat.id))
    else None
  )
  total = len(all_msgs)
  page, start, requested_anchor_found = _chat_detail_window(
    all_msgs,
    limit=limit,
    before=before,
    after=after,
    anchor_key=anchor_key,
    metadata=coordinates if anchor_key is not None else None,
  )
  page = _project_legacy_memory_recall_sidecars(
    page,
    chat_id=chat.id,
    db=db,
    live_message=live_message,
  )
  # The lifecycle cards projected below are versioned by _lifecycle_projection_key.
  from app.goal_plans import terminal_goal_summaries_by_message_index
  summaries_by_index = terminal_goal_summaries_by_message_index(
    db, chat.id, coordinates, message_start=start, message_end=start + len(page),
    include_foreign_context=expose_session,
  )
  # Insert read-side lifecycle blocks before activity compaction. The completion
  # call then ends its stretch, and later prose/tools cannot drag the card down.
  # The durable Goal remains the single owner; Chat.messages is untouched.
  if summaries_by_index:
    next_page = list(page)
    for relative_index, message in enumerate(page):
      summaries = summaries_by_index.get(start + relative_index)
      if not summaries:
        continue
      anchored = {s["completion_tool_use_id"]: s for s in summaries
                  if s.get("completion_tool_use_id")}
      blocks = []
      placed = set()
      for raw_index, block in enumerate(message.get("blocks") or []):
        # Compacted disclosures and positioned activity retain the coordinates
        # of the stored transcript, not these inserted read-side cards.
        blocks.append({**block, "raw_index": raw_index} if isinstance(block, dict) else block)
        tool_id = block.get("tool_use_id") if isinstance(block, dict) else None
        if tool_id in anchored:
          blocks.append({"type": "goal_history", "summary": anchored[tool_id], "raw_index": None})
          placed.add(anchored[tool_id]["id"])
      projected_message = dict(message)
      if placed:
        projected_message["blocks"] = blocks
      unplaced = [s for s in summaries if s["id"] not in placed]
      if unplaced:
        projected_message["goal_summaries"] = unplaced
      next_page[relative_index] = projected_message
    page = next_page
  candidate_tool_ids = historical_tool_output_ids(
    page,
    live_message=live_message,
  )
  fetchable_tool_ids = (
    {
      row[0]
      for row in db.query(models.ToolOutput.tool_use_id).filter(
        models.ToolOutput.chat_id == chat.id,
        models.ToolOutput.tool_use_id.in_(candidate_tool_ids),
      ).all()
    }
    if candidate_tool_ids
    else set()
  )
  page = project_messages_for_detail(
    page,
    chat_id=chat.id,
    fetchable_tool_output_ids=fetchable_tool_ids,
    live_message=live_message,
  )
  if compact:
    from app.memory_provider import resolve_recall_binding
    page = compact_messages_for_detail(
      page,
      message_offset=start,
      # Read path: an uninstalled provider's past citations stay readable.
      binding=resolve_recall_binding(db, include_uninstalled=True),
      live_message=compact_exempt_live_message,
    )
  from app.owner_input_activity import with_resolution_prompts
  page = with_resolution_prompts(page, db=db, chat_id=chat.id)
  from app.chat_media_dimensions import project_message_image_dimensions
  page = project_message_image_dimensions(
    page,
    db=db,
    chat_id=chat.id,
    data_dir=get_settings().data_dir,
  )
  from app.chat_waits import terminal_wait_summaries_by_message_index
  wait_summaries_by_index = terminal_wait_summaries_by_message_index(
    db, chat.id, coordinates,
  )
  if wait_summaries_by_index:
    next_page = list(page)
    for relative_index, message in enumerate(page):
      summaries = wait_summaries_by_index.get(start + relative_index)
      if not summaries:
        continue
      projected_message = dict(message)
      projected_message["wait_summaries"] = summaries
      next_page[relative_index] = projected_message
    page = next_page
  from app.goal_dependencies import (source_dependency_backlinks,
    terminal_dependency_summaries_by_message_index)
  question_ids = {block.get("question_id") for message in page
    for block in (message.get("blocks") or []) if isinstance(block, dict) and block.get("type") == "question"}
  backlinks = source_dependency_backlinks(db, chat.id, question_ids=question_ids) if expose_session else {}
  dependency_summaries = terminal_dependency_summaries_by_message_index(
    db, chat.id, coordinates, message_start=start, message_end=start + len(page),
    include_foreign_context=expose_session)
  if backlinks or dependency_summaries:
    page = [{**message,
      **({"blocks": [{**block, "needed_by": backlinks[block["question_id"]]}
        if isinstance(block, dict) and block.get("type") == "question" and block.get("question_id") in backlinks
        else block for block in message["blocks"]]} if backlinks and isinstance(message.get("blocks"), list)
        and any(isinstance(block, dict) and block.get("type") == "question"
          and block.get("question_id") in backlinks for block in message["blocks"]) else {}),
      **({"wait_summaries": [*message.get("wait_summaries", []), *dependency_summaries[start + index]]}
        if start + index in dependency_summaries else {}),
    } for index, message in enumerate(page)]
  from app.continuations import recovery_reasons_by_message_index
  recovery_reasons = recovery_reasons_by_message_index(
    db, chat.id, coordinates, message_start=start, message_end=start + len(page),
  )
  if recovery_reasons:
    next_page = list(page)
    for relative_index, message in enumerate(page):
      reason = recovery_reasons.get(start + relative_index)
      if message.get("role") != "assistant" or reason is None:
        continue
      next_page[relative_index] = {**message, "continuation_reason": reason}
    page = next_page

  page = _project_run_ended_times(db, chat.id, page)

  from app.platform_restart import project_restart_observations
  page = project_restart_observations(db, chat.id, page)
  from app.owner_input_requests import project_restart_records
  page = project_restart_records(db, chat.id, page)

  settings_obj = _coerce_agent_settings(chat.agent_settings_json) or None
  # The picker's current model must match what a message would actually use. A
  # chat with no per-chat model reads the LIVE global default model, but its
  # stored provider was frozen at creation; if the global model's family has
  # since changed, effective_agent_settings(provider=chat.provider) resolves no
  # model and the picker shows nothing. Derive the display provider the same way
  # the send path does: a per-chat model wins, staying with the saved provider
  # when this process does not know the id yet (a discovered id after a
  # restart); otherwise a pristine chat follows the current global model (the
  # single source of truth); a chat that already ran keeps its committed provider.
  _has_assistant_turns = any(m.get("role") == "assistant" for m in coordinates)
  _chat_model = (settings_obj or {}).get("model")
  if isinstance(_chat_model, str) and _chat_model.strip():
    provider = providers.saved_chat_provider(_chat_model, chat.provider or "claude")
  elif _has_assistant_turns:
    provider = chat.provider or "claude"
  else:
    provider = providers.owner_default_provider(get_settings().data_dir, chat.provider)
  active_goal_objective = (
    running_goal_objective(db, chat.id) if running else None
  )
  goal = presented_goal(db, chat.id, include_foreign_context=expose_session)
  run_id, run_status, runtime_revision = _latest_run_snapshot(db, chat.id)
  # Parent metadata is foreign context: embedded chat surfaces never see it.
  helper = None
  if expose_session:
    from app.routes.chats_stream import helper_chat_ref
    helper = helper_chat_ref(db, chat.id)
  helper_status = None
  if helper is not None:
    row = helper["delegation"]
    helper_status = delegation_statuses(db, [row], load_failed_results=True)[row.id]
  response = {
    "id": chat.id,
    "title": chat.title,
    # An owner-named or pinned chat is kept on purpose; a fresh read of an
    # empty one must say so before a project's New chat may reopen it.
    "title_locked": bool(chat.title_locked),
    "pinned_at": chat.pinned_at.isoformat() if chat.pinned_at else None,
    "updated_at": chat.updated_at.isoformat() if chat.updated_at else None,
    # Settled large-output excerpts are omitted here because the disclosure
    # already fetches them from their durable sidecar on demand. Live turns
    # retain excerpts so the in-progress surface remains self-contained.
    "messages": page,
    "lifecycle_projection_key": _lifecycle_projection_key(
      db, chat.id, runtime_revision, include_foreign_context=expose_session,
    ),
    "pending_messages": list(chat.pending_messages or []),
    "pending_revision": chat.pending_revision,
    "total": total,
    "offset": start,
    "running": running,
    "compacting": compaction_kind(chat.id),
    "run_id": run_id,
    "run_status": "running" if running and run_id else run_status,
    "runtime_revision": runtime_revision,
    "active_assistant_message_id": _active_assistant_message_id(chat),
    "recovery_run_id": _recovery_run_id(db, chat.id),
    "continuation_wait": continuation_wait_for_chat(db, chat.id),
    "active_goal_objective": active_goal_objective,
    "goal": goal,
    "pending_question_id": _open_question_id_for(chat),
    # Whether a guest's Stop would end the turn (one guests alone started);
    # a guest's screen offers Stop only then.
    "guest_may_stop": bool(running) and guest_may_stop(chat.id),
    # The open requests the owner has been shown, as the block draws them
    # (one versioned projection, `owner_projection`). They never lock the
    # composer or park a turn, unlike a barring card.
    **_owner_projection_fields(db, chat, guest=guest),
    "session_id": chat.session_id if expose_session else None,
    "provider": provider,
    "created_by_app_id": chat.created_by_app_id,
    # Owner-visible chats (shown in Recents) can switch provider; hidden
    # background/subagent chats stay pinned to their original provider.
    "provider_switch_locked": not provider_switch_allowed(chat),
    "auto_resume_on_limit": bool(chat.auto_resume_on_limit),
    "agent_settings_json": settings_obj,
    "effective_agent_settings": effective_agent_settings(
      get_settings().data_dir,
      settings_obj,
      provider=provider,
    ),
    "has_assistant_turns": _has_assistant_turns,
    # Same ref shape as the chat list rows: the composer's @-mention of
    # project files activates only for a chat that belongs to a live project.
    "project": _project_ref_for_chat(db, chat),
    "branch_origin": _branch_origin_ref(db, chat),
    # How many of the first messages a shared project's agent never got
    # (0: all known); the transcript marks where they end.
    "agent_unseen_count": project_agent_access.unseen_messages(db, chat, len(coordinates)),
    # Retry the existing delegated attempt, never an independent owner turn;
    # anything else a helper's recovery card needs is done in its parent.
    "helper_delegation_id": (helper or {}).get("delegation_id"),
    "helper_parent_chat_id": (helper or {}).get("parent_chat_id"),
    # The status the parent's helper rows show, so a preview of this chat
    # learns how its helper ended after those rows are gone.
    "helper_status": helper_status,
    # Armed durable waits: the visible "Waiting for …" state. Refreshed by the
    # detail refetches the run lifecycle already triggers, so declare (during a
    # run) and resume (a new run) both reach the UI without extra plumbing.
    # Owner surface only — wait check commands are backend operational detail
    # an embedded app frame has no business reading (same boundary as
    # session_id).
    "waits": [
      serialize_wait(row, db=db) for row in outstanding_waits_for_chat(db, chat.id)
    ] if expose_session else [],
    # What the running turn carries: those waits left the composer for its reply.
    "turn_results": running_turn_results(db, chat.id, run_id) if expose_session else None,
    "background_helpers": (
      serialize_background_helpers(db, chat.id, goal=goal)
      if expose_session else {"count": 0, "items": []}
    ),
  }
  response["handoff"] = project_handoff(
    owner_input=questions.owner_waiting(
      response["pending_question_id"],
      requests_need_owner(response["owner_requests"]), running=running,
    ) or chat.id in secure_inputs.pending_chat_ids(),
    running=running,
    waits=response["waits"],
    helper_count=response["background_helpers"]["count"],
    park=continuation_handoff_for_chat(db, chat.id),
    goal=response["goal"],
  )
  if requested_anchor_found is not None:
    response["requested_anchor_found"] = requested_anchor_found
  return response


@dataclass(frozen=True)
class _DrawerAttention:
  """The drawer state facts, each read from its own small table in one pass.

  A chat that is running, waits on its owner, has a non-"none" handoff or an
  unseen failure must be visible wherever it sits in Recents, so the first
  drawer read takes these facts for every chat (the tables hold only the few
  live rows) instead of per listed chat; ``chat_ids`` names the chats they
  surface. A read of known rows scopes the costlier facts to those rows.
  """

  secure_input_chats: frozenset[str]
  # Open requests the owner has been shown (owner_input_requests).
  request_chat_ids: set[str]
  durable_running: set[str]
  # In-process runs are re-checked per row (``running``); this snapshot only
  # finds them.
  live_running: set[str]
  wait_chat_ids: set[str]
  helper_chat_ids: set[str]
  park_chat_ids: set[str]
  unseen_failures: dict[str, int]
  # The normally shown chats among them: the ones worth adding to the read
  # (every chat when reading all, else none: known rows add nothing).
  listed_unseen_failures: set[str]
  goal_chat_ids: set[str]

  @classmethod
  def read(
    cls, db: Session, chat_ids: list[str] | None, *,
    request_chat_ids: set[str], secure_input_chats: frozenset[str],
  ) -> "_DrawerAttention":
    """``request_chat_ids`` and ``secure_input_chats`` come from the caller,
    which already read them (any superset of ``chat_ids``' answer works)."""
    parked = db.query(models.ChatRun.chat_id).filter(
      models.ChatRun.status.in_(("parked", "resume_pending")),
    )
    if chat_ids is None:
      unseen, listed_unseen = chat_failure_activity.all_unseen(db)
    else:
      parked = parked.filter(models.ChatRun.chat_id.in_(chat_ids))
      unseen, listed_unseen = chat_failure_activity.unseen_versions(db, chat_ids), set()
    return cls(
      secure_input_chats=secure_input_chats,
      request_chat_ids=request_chat_ids,
      durable_running=running_chat_ids(db, chat_ids),
      live_running=_global_stop_targets(),
      wait_chat_ids=outstanding_wait_chat_ids(db),
      # Helper wake eligibility is the costliest fact (per-helper checks), so
      # it is the one most worth scoping when the rows are already known.
      helper_chat_ids=background_helper_chat_ids(db, chat_ids),
      park_chat_ids={str(row[0]) for row in parked.distinct().all()},
      unseen_failures=unseen,
      listed_unseen_failures=listed_unseen,
      goal_chat_ids=goal_handoff_candidate_chat_ids(db),
    )

  def running(self, chat_id: str) -> bool:
    return chat_id in self.durable_running or is_chat_running(chat_id)

  def chat_ids(self) -> set[str]:
    """Chats any of these facts could surface (a superset; rows settle it)."""
    return (
      self.secure_input_chats | self.request_chat_ids | self.durable_running
      | self.live_running | self.wait_chat_ids | self.helper_chat_ids
      | self.park_chat_ids | self.listed_unseen_failures | self.goal_chat_ids
    )


# The drawer's bounded read (see list_chats). A page is small enough to build
# cheaply and large enough to fill a tall sidebar before the owner scrolls.
DRAWER_PAGE_SIZE = 60
_MAX_DRAWER_PAGE_SIZE = 200
# The position after a page's last row, or absent when nothing follows. Its
# value is ``<sort stamp>|<chat id>``: the stamp is the row's stored sort time
# (``activity_at`` in Recents, ``archived_at`` in Archived), which the shell
# compares to its rows to know which part of the list a response covered. The
# response body stays a plain row list.
CHAT_LIST_NEXT_CURSOR_HEADER = "X-Chat-List-Next-Cursor"


def _drawer_segment_order(archived: bool):
  """A drawer segment's membership and its stored sort stamp as text.

  Keyset paging compares the same text the ORDER BY sorts, so a legacy stamp
  stored without fractional seconds still pages exactly once. Pinned chats are
  not Recents rows: every first read returns all of them.
  """
  if archived:
    return models.Chat.archived_at.is_not(None), cast(models.Chat.archived_at, Text)
  return (
    models.Chat.archived_at.is_(None) & models.Chat.pinned_at.is_(None),
    # The bare column (its stored text), so ix_chats_recents holds the order.
    type_coerce(models.Chat.activity_at, Text),
  )


def _parse_drawer_cursor(raw: str) -> tuple[str, str]:
  stamp, separator, chat_id = raw.partition("|")
  try:
    datetime.fromisoformat(stamp)
  except ValueError:
    stamp = ""
  if not separator or not stamp or not chat_id:
    raise HTTPException(status_code=422, detail="Malformed chat list cursor.")
  return stamp, chat_id


def _drawer_page(
  db: Session,
  *,
  archived: bool,
  cursor: tuple[str, str] | None,
  limit: int,
  shows_requests: set[str],
  secure_input_chats: frozenset[str],
) -> tuple[list[str], str | None]:
  """One page of listed drawer rows after ``cursor``, and the cursor after it.

  Reads only covering indexes, in batches, keeping the rows the drawer lists
  (``listed_in_owner_drawer``). Recents comes from ``ix_chats_recents``, already
  in this order, so a page reads its own stretch of the list and never sorts
  every chat. Hidden app and helper chats are most rows, so a page reads past
  them. A hidden chat that could be waiting on its owner keeps its place in the
  page (``list_chats`` settles it once running is known), so a later page never
  drops a surfaced row.
  """
  scope, sort_at = _drawer_segment_order(archived)
  base = db.query(
    models.Chat.id,
    sort_at.label("sort_at"),
    models.Chat.created_by_app_id,
    models.Chat.agent_settings_json,
    models.Chat.pending_question_id,
  ).filter(
    models.Chat.deleted_at.is_(None),
    ~models.Chat.id.in_(select(models.ProjectGuestChat.chat_id)),
    scope,
  ).order_by(
    sort_at.desc(), models.Chat.id.desc(),
  )
  batch = max(2 * limit, 100)
  listed = []
  after = cursor
  while len(listed) <= limit:
    query = base
    if after is not None:
      query = query.filter(tuple_(sort_at, models.Chat.id) < after)
    rows = query.limit(batch).all()
    listed.extend(row for row in rows if listed_in_owner_drawer(
      row, waiting_on_owner=_owner_waiting_kind(
        row, shows_requests, secure_input_chats, running=False,
      ) is not None,
    ))
    if len(rows) < batch:
      break
    after = (rows[-1].sort_at, rows[-1].id)
  page = listed[:limit]
  next_cursor = (
    f"{page[-1].sort_at}|{page[-1].id}" if len(listed) > limit else None
  )
  return [row.id for row in page], next_cursor


def _always_listed_chat_ids(db: Session, attention: _DrawerAttention, shared_ids: set[str]) -> set[str]:
  """Chats the drawer shows wherever they sit: pins, shared chats (their own
  tab) and anything needing note."""
  marked = db.query(models.Chat.id).filter(
    models.Chat.deleted_at.is_(None),
    models.Chat.pinned_at.is_not(None) | models.Chat.pending_question_id.is_not(None),
  ).all()
  return {row[0] for row in marked} | attention.chat_ids() | shared_ids


def _drawer_handoffs(
  db: Session,
  chats: list,
  attention: _DrawerAttention,
  owner_kinds: dict[str, OwnerInputKind | None],
) -> dict[str, dict]:
  """Each drawer row's handoff, from facts read once for all of these rows
  (``read_page_handoff_facts``): their Waits, parks and helpers, and the
  lifecycle rows and resume carriers that classify them. The Goals the rows
  present classify from those same facts. The classification itself is the
  per-chat one; only its reads are shared.
  """
  goal_chats = [chat.id for chat in chats if chat.id in attention.goal_chat_ids]
  page = read_page_handoff_facts(
    db, [chat.id for chat in chats], wait_chat_ids=attention.wait_chat_ids,
    park_chat_ids=attention.park_chat_ids, goal_chat_ids=attention.goal_chat_ids,
  )
  dependency_goals = presented_dependency_goals(db, goal_chats, page=page)
  deferred_goals = presented_deferred_goals(db, goal_chats)
  handoffs = {}
  for chat in chats:
    handoffs[chat.id] = project_handoff(
      owner_input=bool(owner_kinds[chat.id]),
      running=attention.running(chat.id),
      waits=[page.wait_facts[row.id] for row in page.waits.get(chat.id, ())],
      helper_count=1 if chat.id in attention.helper_chat_ids else 0,
      park=page.parks.get(chat.id) or {"kind": "none", "reason": None},
      goal=deferred_goals.get(chat.id) or dependency_goals.get(chat.id),
    )
  return handoffs


def live_chat_states(db: Session, chats: list) -> dict[str, dict]:
  """``running`` and ``waiting`` for these chats exactly as their drawer rows
  show them, read for all of them at once. ``chats`` carry ``id`` and
  ``pending_question_id``. Waiting is durable automatic work (a Wait, a
  helper, a parked run), not waiting on the owner."""
  if not chats:
    return {}
  chat_ids = [chat.id for chat in chats]
  shows_requests = needs_owner_chat_ids(db, chat_ids)
  secure_input_chats = secure_inputs.pending_chat_ids()
  attention = _DrawerAttention.read(
    db, chat_ids, request_chat_ids=shows_requests, secure_input_chats=secure_input_chats,
  )
  owner_kinds = {
    chat.id: _owner_waiting_kind(
      chat, shows_requests, secure_input_chats, running=attention.running(chat.id),
    )
    for chat in chats
  }
  handoffs = _drawer_handoffs(db, chats, attention, owner_kinds)
  return {
    chat.id: {
      "running": attention.running(chat.id),
      "waiting": handoffs[chat.id]["kind"] == "automatic",
    }
    for chat in chats
  }


@router.get("")
def list_chats(
  include_app_chats: bool = False,
  ids: list[str] | None = Query(default=None),
  limit: int = Query(default=DRAWER_PAGE_SIZE, ge=1, le=_MAX_DRAWER_PAGE_SIZE),
  cursor: str | None = Query(default=None, max_length=512),
  archived: bool = False,
  _: models.Owner = Depends(get_current_owner),
  principal: Principal = Depends(get_principal),
  db: Session = Depends(get_db),
):
  """The owner's drawer rows, a page at a time, in drawer order.

  Without ``cursor`` the answer is the first ``limit`` Recents rows (unpinned,
  unarchived, newest owner activity first) plus every chat the drawer shows
  wherever it sits: all pinned chats and every chat that is running, waits on
  its owner, has a non-"none" handoff or an unseen failure (archived or not).
  ``cursor`` (the ``X-Chat-List-Next-Cursor`` of the previous page) continues
  Recents with just its next page. ``archived`` pages the Archived section the
  same way, most recently archived first, without the always-shown chats.

  ``ids`` narrows the same projection to those chats so a run or wait event
  can refresh its rows without re-reading the list. An id missing from the
  answer is deleted or no longer visible; the caller drops that row.

  ``include_app_chats`` returns the complete roster including hidden app and
  helper chats, unpaged: owner apps (Workflows) reconcile against all of it.
  """
  if ids is not None and len(ids) > _MAX_CHAT_SUMMARY_IDS:
    raise HTTPException(
      status_code=422,
      detail=f"At most {_MAX_CHAT_SUMMARY_IDS} chat ids per request.",
    )
  drawer_page = ids is None and not include_app_chats
  first_drawer_read = drawer_page and cursor is None and not archived
  if first_drawer_read:
    # Startup memory evidence describes the drawer's first read, not a row refresh.
    record_memory_checkpoint_once("shell_chat_list_first_request")
  next_cursor = None
  scope = ids
  page_ids: set[str] = set()
  # Read the open requests and pending secure inputs once: the global sets
  # answer any scoped membership check too.
  shows_requests = needs_owner_chat_ids(db, None if drawer_page else ids)
  secure_input_chats = secure_inputs.pending_chat_ids()
  if drawer_page:
    scope, next_cursor = _drawer_page(
      db, archived=archived,
      cursor=None if cursor is None else _parse_drawer_cursor(cursor), limit=limit,
      shows_requests=shows_requests,
      secure_input_chats=secure_input_chats,
    )
    page_ids = set(scope)
  attention = _DrawerAttention.read(
    db, None if first_drawer_read or scope is None else scope,
    request_chat_ids=shows_requests, secure_input_chats=secure_input_chats,
  )
  shared = chat_shares.live_shared(db)
  untold = acts_for_guest(principal)
  if first_drawer_read:
    scope = [*scope, *_always_listed_chat_ids(db, attention, set(shared))]

  # Pinned chats sort first (newest pin at top of the pinned group),
  # then unpinned by owner-send recency. `activity_at` is the drawer
  # ordering key; `updated_at` remains the generic row-modified time.
  # `pinned_at IS NOT NULL` is the primary key on SQLite's order_by —
  # a `desc()` on a nullable column would put NULL last under our
  # SQLite collation, but making the boolean explicit is clearer and
  # portable.
  # Drawer projection only. ``ix_chats_drawer_v2`` (migration 0077) holds every
  # column, so a long list never visits the chat rows. A new projected column
  # needs a new migration that replaces the index under a new name (IF NOT
  # EXISTS matches names only).
  # ``has_messages`` is recomputed from the transcript rows in the same commit
  # as every row change (transcript_rows), so this hot query never reads a
  # transcript.
  # Recents now INCLUDES project chats, each carrying its project so the drawer
  # can render a project chip. The LEFT JOIN attaches the owning live project
  # through ``Chat.project_id``, and its ``deleted_at IS NULL`` guard means a
  # soft-deleted project never supplies a chip (and its chats are already
  # tombstoned by the cascade, so they do not appear at all). Project identity
  # columns are labelled to avoid colliding with the ``Chat.id`` projection.
  q = db.query(
    models.Chat.id,
    models.Chat.title,
    models.Chat.updated_at,
    models.Chat.activity_at,
    models.Chat.pinned_at,
    models.Chat.archived_at,
    models.Chat.created_by_app_id,
    # App-created owner-visible chats carry their visibility bit here. Owner
    # chats normally keep this NULL, so this remains a tiny projection rather
    # than pulling transcript/runtime JSON into the hot path.
    models.Chat.agent_settings_json,
    models.Chat.has_messages,
    # Scalar "parked on the owner's AskUserQuestion answer" marker — lets the
    # shell tell a parked turn from a live stream without decoding the messages
    # JSON. Consumed by _owner_chat_summary below.
    models.Chat.pending_question_id,
    models.Project.id.label("project_ref_id"),
    models.Project.name.label("project_name"),
    models.Project.root_path.label("project_root_path"),
    models.Project.color.label("project_color"),
  ).outerjoin(
    models.Project,
    (models.Chat.project_id == models.Project.id)
    & models.Project.deleted_at.is_(None),
  ).filter(
    models.Chat.deleted_at.is_(None),
    # A project member's own chats are theirs alone (project_guest_chats).
    ~models.Chat.id.in_(select(models.ProjectGuestChat.chat_id)),
  )
  if scope is not None:
    q = q.filter(models.Chat.id.in_(scope))
  chats = (
    q.order_by(
      models.Chat.pinned_at.is_(None),
      models.Chat.pinned_at.desc(),
      models.Chat.activity_at.desc(),
    )
    .all()
  )
  if not include_app_chats:
    # Drawer history is the owner's browse list. Most app-attributed chats are
    # embedded app panels and stay hidden; an app can opt a spawned, first-class
    # owner conversation into the drawer by setting owner_visible at creation.
    # A hidden chat waiting on the owner is listed too (listed_in_owner_drawer);
    # the first drawer read always reads it (_always_listed_chat_ids), so paging
    # never pushes it out. Running is not known yet, so keep every chat that
    # could be waiting (the not-running reading is the wider one) and settle it
    # once it is.
    chats = [c for c in chats if listed_in_owner_drawer(
      c, waiting_on_owner=_owner_waiting_kind(
        c, shows_requests, secure_input_chats, running=False,
      ) is not None,
    )]
  owner_kinds = {
    chat.id: _owner_waiting_kind(
      chat, shows_requests, secure_input_chats,
      running=attention.running(chat.id),
    )
    for chat in chats
  }
  if not include_app_chats:
    chats = [c for c in chats if listed_in_owner_drawer(
      c, waiting_on_owner=owner_kinds[c.id] is not None,
    )]
  if first_drawer_read:
    record_memory_checkpoint_once(
      "shell_chat_list_first_response",
      chat_count=len(chats),
    )
  handoffs = _drawer_handoffs(db, chats, attention, owner_kinds)
  result = []
  for chat in chats:
    owner_kind = owner_kinds[chat.id]
    handoff = handoffs[chat.id]
    unseen_failure = attention.unseen_failures.get(chat.id)
    if (
      first_drawer_read and chat.id not in page_ids and chat.pinned_at is None
      and handoff["kind"] == "none" and unseen_failure is None
      and chat.id not in shared
    ):
      # Read as a possible attention row from a loose candidate set (a stopped
      # Goal without a hold, a park with no handoff), but quiet: it belongs at
      # its own place in Recents, which a later page lists.
      continue
    result.append(_owner_chat_summary(
      chat,
      durable_running=chat.id in attention.durable_running,
      handoff=handoff,
      transient_owner_input_kind=owner_kind,
      unseen_failure_version=unseen_failure,
      project_ref=(
        {
          "id": chat.project_ref_id,
          "name": chat.project_name,
          "root_path": chat.project_root_path,
          "color": chat.project_color,
        }
        if chat.project_ref_id is not None else None
      ),
      shared=chat.id in shared,
      shared_with=None if untold else shared.get(chat.id, []),
    ))
  # Every row is already plain JSON (isoformat strings, dicts, lists), so skip
  # FastAPI's generic re-encoding walk: on a long list it cost about as much as
  # building the rows.
  response = JSONResponse(result)
  if next_cursor is not None:
    response.headers[CHAT_LIST_NEXT_CURSOR_HEADER] = next_cursor
  return response


class ChatFailureSeenRequest(BaseModel):
  activity_version: int = Field(ge=1, le=(2**63 - 1))


@router.post(
  "/{chat_id}/failure-activity/seen",
  status_code=204,
  dependencies=[Depends(reject_cross_site)],
)
def mark_chat_failure_seen(
  chat_id: str,
  body: ChatFailureSeenRequest,
  db: Session = Depends(get_db),
  _: models.Owner = Depends(get_current_owner),
):
  """Clear the exact durable failure marker an opened chat observed."""
  get_active_chat_or_404(db, chat_id)
  chat_failure_activity.mark_seen(db, chat_id, body.activity_version)
  db.commit()
  return Response(status_code=204)


@router.get("/search")
def search_chats(
  q: str = Query("", max_length=256),
  _: models.Owner = Depends(get_current_owner),
  db: Session = Depends(get_db),
):
  """Full-text search over chat titles and conversation prose.

  Registered before ``/{chat_id}`` so the literal path wins. Search entries
  are maintained by schema triggers with every write (see ``chat_search``).
  Snippets mark matches with private-use sentinels U+E000/U+E001; the drawer
  converts them to highlight marks.
  """
  query = q.strip()
  if not query:
    return []
  return chat_search.search(db, query)


@router.get("/session-links")
def list_session_links(
  _: models.Owner = Depends(get_current_owner),
  db: Session = Depends(get_db),
):
  """Returns the append-only provider-session -> chat identity map.

  Owner-only observability over ``chat_session_links`` (session_links.py):
  every provider session id a chat has ever been persisted under, newest
  sighting first. Survives the provider switches / session resets that NULL
  ``Chat.session_id``, so a session id still resolves to its chat here.

  No pagination yet — the map grows a handful of rows per chat over its life (a
  fresh session, a Codex thread after a switch, a re-resumed id) and rides the
  chat's hard-purge, so a single instance's table stays small enough to return
  whole. Add limit/offset here if a long-lived instance ever makes the response
  unwieldy.

  Declared before the ``/{chat_id}`` route below so FastAPI does not match
  "session-links" as a chat id.
  """
  rows = db.query(models.ChatSessionLink).order_by(
    models.ChatSessionLink.last_seen_at.desc()
  ).all()
  return {
    "links": [
      {
        "provider": r.provider,
        "session_id": r.session_id,
        "chat_id": r.chat_id,
        "first_seen_at": (
          r.first_seen_at.isoformat() if r.first_seen_at else None
        ),
        "last_seen_at": (
          r.last_seen_at.isoformat() if r.last_seen_at else None
        ),
      }
      for r in rows
    ]
  }


def _iso(value):
  return value.isoformat() if value is not None else None


@router.get("/lifecycle-events")
def list_agent_lifecycle(
  after_id: int = Query(default=0, ge=0),
  runs_after_id: int = Query(default=0, ge=0),
  limit: int = Query(default=500, ge=1, le=1000),
  run_limit: int = Query(default=500, ge=1, le=1000),
  chat_id: str | None = Query(default=None, min_length=1, max_length=64),
  _: models.Owner = Depends(get_current_owner),
  db: Session = Depends(get_db),
):
  """Incremental owner-only feed of normalized chat and helper lifecycle events.

  Event ``id`` is an ingestion cursor, not visual chronology. Consumers sort by
  provider ``occurred_at`` where present and fall back to server
  ``observed_at``. Root ChatRun snapshots have an independent append-only
  ``runs_after_id`` cursor, so a late ``ended_at`` update is visible without
  rescanning or returning all historical runs. ``chat_id`` provides a current
  scoped replay for a chat that re-enters the owner roster after recovery.
  SQLite AUTOINCREMENT guarantees consumed cursors are never reused.
  """
  query = (
    db.query(models.AgentLifecycleEvent)
    .join(models.Chat, models.Chat.id == models.AgentLifecycleEvent.chat_id)
    .filter(
      models.Chat.deleted_at.is_(None),
      # A project member's own chats are theirs alone (project_guest_chats).
      ~models.Chat.id.in_(select(models.ProjectGuestChat.chat_id)),
      models.AgentLifecycleEvent.id > after_id,
    )
    .order_by(models.AgentLifecycleEvent.id.asc())
  )
  if chat_id is not None:
    query = query.filter(models.AgentLifecycleEvent.chat_id == chat_id)
  fetched = query.limit(limit + 1).all()
  has_more = len(fetched) > limit
  rows = fetched[:limit]

  run_query = (
    db.query(
      models.ChatRunUpdate,
      models.ChatRun.root_run_id,
    )
    .join(models.Chat, models.Chat.id == models.ChatRunUpdate.chat_id)
    .outerjoin(
      models.ChatRun,
      models.ChatRun.id == models.ChatRunUpdate.chat_run_id,
    )
    .outerjoin(
      models.Delegation,
      models.Delegation.child_chat_id
      == models.ChatRunUpdate.chat_id,
    )
    .filter(
      models.Chat.deleted_at.is_(None),
      # Durable delegation children are projected as normalized lifecycle
      # events under their parent root. Suppressing their private child
      # ChatRun here prevents Workflows from rendering a duplicate root.
      models.Delegation.id.is_(None),
      ~models.Chat.id.in_(select(models.ProjectGuestChat.chat_id)),
      models.ChatRunUpdate.id > runs_after_id,
    )
    .order_by(models.ChatRunUpdate.id.asc())
  )
  if chat_id is not None:
    run_query = run_query.filter(
      models.ChatRunUpdate.chat_id == chat_id
    )
  fetched_runs = run_query.limit(run_limit + 1).all()
  runs_has_more = len(fetched_runs) > run_limit
  runs = fetched_runs[:run_limit]
  return {
    "events": [{
      "id": row.id,
      "event_key": row.event_key,
      "chat_id": row.chat_id,
      "chat_run_id": row.chat_run_id,
      "provider": row.provider,
      "provider_session_id": row.provider_session_id,
      "agent_id": row.agent_id,
      "agent_run_id": row.activation_id,
      "provider_agent_id": row.provider_agent_id,
      "parent_agent_id": row.parent_agent_id,
      "parent_agent_run_id": row.parent_activation_id,
      "parent_kind": row.parent_kind,
      "parent_source_id": row.parent_source_id,
      "type": row.event_type,
      "state": row.state,
      "agent_type": row.agent_type,
      "summary": row.summary,
      "occurred_at": _iso(row.occurred_at),
      "observed_at": _iso(row.observed_at),
      "time_quality": row.time_quality,
      "source": row.source,
      "source_event_id": row.source_event_id,
    } for row in rows],
    "runs": [{
      "update_id": run.id,
      # Continuations/restart resumes update one logical Workflows root even
      # though each provider process has a distinct physical ChatRun id.
      "id": root_run_id or run.chat_run_id,
      "physical_run_id": run.chat_run_id,
      "chat_id": run.chat_id,
      "provider": run.provider,
      "status": run.status,
      "started_at": _iso(run.started_at),
      "ended_at": _iso(run.ended_at),
    } for run, root_run_id in runs],
    "next_after_id": rows[-1].id if rows else after_id,
    "next_runs_after_id": runs[-1][0].id if runs else runs_after_id,
    "has_more": has_more,
    "runs_has_more": runs_has_more,
  }


def _existing_chat_for_owner(db: Session, chat_id: str) -> models.Chat | None:
  """The chat a client-supplied id already names, live or deleted, for an
  idempotent create. A project member's chat is not the owner's to have: its
  id is taken, but to her that chat does not exist."""
  existing = db.query(models.Chat).filter(models.Chat.id == chat_id).first()
  if existing is not None and project_guest_chats.row(db, chat_id) is not None:
    raise HTTPException(status_code=409, detail="chat id is unavailable")
  return existing


@router.post("", dependencies=[Depends(reject_cross_site)])
def create_chat(
  body: ChatCreate,
  _: models.Owner = Depends(get_current_owner),
  db: Session = Depends(get_db),
):
  """Create a chat with the owner's latest complete picker choice.

  The sole nullable-model exception is the first chat on a fresh install,
  before the owner has ever selected a model. Every later chat snapshots an
  explicit model at creation; if that first chat somehow remains unselected
  while another chat is requested, the connected provider's safe default is
  persisted rather than creating a second model-less row.
  """
  import uuid

  chat_id = str(uuid.uuid4())
  if body.recovery_request_id:
    chat_id = str(uuid.uuid5(
      uuid.NAMESPACE_URL,
      f"mobius:error-repair:{body.recovery_request_id}",
    ))
    existing = _existing_chat_for_owner(db, chat_id)
    if existing is not None:
      if existing.deleted_at is not None:
        raise HTTPException(status_code=409, detail="repair chat was deleted")
      return _chat_create_response(existing, db)
  elif body.id:
    try:
      chat_id = str(uuid.UUID(str(body.id)))
    except (ValueError, AttributeError, TypeError):
      raise HTTPException(status_code=422, detail="invalid chat id")
    existing = _existing_chat_for_owner(db, chat_id)
    if existing is not None:
      if existing.deleted_at is not None:
        raise HTTPException(status_code=409, detail="chat id was deleted")
      return _chat_create_response(existing, db)

  owner = db.query(models.Owner).first()
  data_dir = get_settings().data_dir
  with _OWNER_CHAT_CREATE_LOCK:
    if body.agent is not None:
      from app.update_chat import resolve_update_chat_choice
      choice = resolve_update_chat_choice(db, body.agent)
      provider = choice["provider"]
      agent_settings = choice["agent_settings"]
    else:
      provider, agent_settings = providers.snapshot_owner_chat_choice(
        data_dir,
        owner.provider if owner else None,
        allow_unselected=db.query(models.Chat.id).first() is None,
      )
    if body.archive_on_goal_complete:
      agent_settings = {**(agent_settings or {}), "archive_on_goal_complete": True}

    chat = chat_writer.create_chat(
      id=chat_id,
      title=body.title or "New chat",
      messages=[chat_authors.without_stamp(m) for m in (body.messages or [])],
      provider=provider,
      agent_settings_json=agent_settings,
      auto_resume_on_limit=(
        bool(owner.auto_resume_on_limit_default) if owner else False
      ),
    )
    db.add(chat)
    try:
      db.commit()
    except IntegrityError:
      db.rollback()
      # Both client-supplied identities (recovery id and a client-minted chat id)
      # make create idempotent: a concurrent/retried create for the same id
      # returns the row that won the race instead of failing.
      if not body.recovery_request_id and not body.id:
        raise
      existing = _existing_chat_for_owner(db, chat_id)
      if existing is None or existing.deleted_at is not None:
        raise
      return _chat_create_response(existing, db)
  db.refresh(chat)
  activity.log_event("chat_created", chat_id=chat.id)
  _reclaim_expired_tombstones_after_chat_write(db)
  # Preserve the flat summary + messages fields existing callers consume while
  # carrying the exact detail contract under its own forward-compatible key.
  return _chat_create_response(chat, db)


@router.put("/pinned-order", dependencies=[Depends(reject_cross_site)])
def update_pinned_order(
  body: PinnedOrderUpdate,
  _: models.Owner = Depends(get_current_owner),
  db: Session = Depends(get_db),
):
  """Atomically persist the drawer's one combined pinned order.

  Chats, apps, and project drawer state live in separate tables, but the drawer
  presents them as one list. Re-pinning each row through its ordinary resource
  endpoint exposed partially-restamped server state to unrelated list
  refreshes. Validate the complete identity set, assign one coherent timestamp
  sequence, and commit every table once so readers see either order atomically.
  """
  normalized: list[tuple[str, str]] = []
  for item in body.items:
    raw_id = item.id.strip()
    if item.kind == "app":
      try:
        app_id = int(raw_id)
      except (TypeError, ValueError):
        raise HTTPException(status_code=422, detail="Invalid pinned app id.")
      if app_id <= 0:
        raise HTTPException(status_code=422, detail="Invalid pinned app id.")
      raw_id = str(app_id)
    elif not raw_id:
      raise HTTPException(status_code=422, detail="Invalid pinned chat id.")
    normalized.append((item.kind, raw_id))

  if len(set(normalized)) != len(normalized):
    raise HTTPException(status_code=422, detail="Pinned order contains duplicates.")

  with drawer_pins.serialized_write():
    pinned_chats = db.query(models.Chat).filter(
      models.Chat.deleted_at.is_(None),
      models.Chat.pinned_at.isnot(None),
    ).all()
    pinned_apps = db.query(models.App).filter(
      models.App.deleted_at.is_(None),
      models.App.pinned_at.isnot(None),
    ).all()
    pinned_projects = db.query(models.ProjectDrawerState).join(
      models.Project,
      models.Project.id == models.ProjectDrawerState.project_id,
    ).filter(
      models.Project.deleted_at.is_(None),
      models.ProjectDrawerState.pinned_at.isnot(None),
    ).all()
    rows = {
      **{("chat", str(chat.id)): chat for chat in pinned_chats},
      **{("app", str(app.id)): app for app in pinned_apps},
      **{("project", str(state.project_id)): state for state in pinned_projects},
    }
    if drawer_pins.intent_is_superseded(
      body.pin_intent_client, body.pin_intent_version,
    ):
      persisted = [
        {
          "kind": key[0],
          "id": key[1],
          "pinned_at": row.pinned_at.isoformat(),
        }
        for key, row in sorted(rows.items(), key=lambda item: item[1].pinned_at)
      ]
      return {"items": persisted}
    if set(normalized) != set(rows):
      raise HTTPException(
        status_code=409,
        detail="Pinned items changed while reordering; try again.",
      )

    # Keep the last assigned rank at or before `now` so a pin toggled immediately
    # after this transaction still appends below the reordered list.
    anchor = now_naive_utc() - timedelta(microseconds=len(normalized))
    persisted = []
    for index, key in enumerate(normalized, start=1):
      pinned_at = anchor + timedelta(microseconds=index)
      rows[key].pinned_at = pinned_at
      persisted.append({
        "kind": key[0],
        "id": key[1],
        "pinned_at": pinned_at.isoformat(),
      })
    db.commit()
    drawer_pins.record_committed_intent(
      body.pin_intent_client, body.pin_intent_version,
    )
  return {"items": persisted}


@router.put("/{chat_id}", dependencies=[Depends(reject_cross_site)])
async def update_chat(
  body: ChatUpdate,
  chat_id: str,
  principal: Principal = Depends(get_principal),
  db: Session = Depends(get_db),
):
  """Updates a chat's title and/or messages.

  A transcript replacement (`messages` present) MUST route through the
  writer actor's `ReplaceTranscript` — the actor is the sole runtime
  mutator of `messages`, and ReplaceTranscript broad-fences every
  in-flight streaming snapshot for the chat so a concurrent turn's save
  can't clobber the replacement (or vice versa). This holds regardless
  of caller (the agent editing its own transcript, a recovery flow, a
  direct API client).

  A title-only PUT (no `messages`) dirties only the title column — an
  allowed direct write (see the design's "can stay direct" list); it
  stays on this request's session so it does NOT broad-fence and wipe an
  in-flight streaming snapshot the way ReplaceTranscript intentionally
  does for a full replace.
  """
  from app.chat_writer import ReplaceTranscript, await_ack, get_writer

  if principal.scope != "owner" or principal.app_id is not None:
    raise HTTPException(status_code=403, detail="App token is not valid here.")
  if body.messages is not None:
    require_nondelegated_owner_control(principal)

  # Database reads and the commit run off the event loop: a chat row read can
  # walk a long transcript, and a commit can wait out SQLite's busy timeout.
  if body.messages is None:
    await run_settled(_rename_chat_directly, db, chat_id, body.title)
    return {"ok": True}

  from app.chat_queue import get_transition_lock

  await run_settled(get_active_chat_or_404, db, chat_id)

  def recheck_after_lock():
    db.rollback()
    get_active_chat_or_404(db, chat_id)

  async with get_transition_lock(chat_id):
    await run_settled(recheck_after_lock)
    ack = get_writer().submit(
      ReplaceTranscript(
        chat_id=chat_id,
        run_token="",
        messages=body.messages,
        title=body.title,  # None leaves the title unchanged
      )
    )
    await await_ack(ack)
  return {"ok": True}


def _rename_chat_directly(db: Session, chat_id: str, title: str | None) -> None:
  """``PUT /api/chats/{id}`` without messages: a direct title-column write."""
  chat = get_active_chat_or_404(db, chat_id)
  if title is not None:
    chat.title = title
  # Touch updated_at (generic modified time). Ordering is driven by
  # activity_at (owner-send only), so a rename does not reorder the drawer.
  chat.updated_at = datetime.now(UTC)
  db.commit()


@router.patch("/{chat_id}", dependencies=[Depends(reject_cross_site)])
async def patch_chat(
  body: ChatPatch,
  chat_id: str,
  principal: Principal = Depends(get_owner_or_chat_embed_principal),
  db: Session = Depends(get_db),
):
  """Partial-update endpoint used by the `/` slash picker.

  The picker writes per-chat overrides for the agent runtime (model,
  effort, ...) here. The new dict is MERGED into the existing
  `agent_settings_json` (last-write-wins per key) so changing just
  `effort` doesn't blow away a previously-picked `model`.

  Pass `clear_agent_settings=true` to revert this chat to the global
  default. The `effective` field in the response is what the next
  turn will actually use (override merged onto global default).

  Serialized per-chat via the provider transition lock — two PATCHes racing
  on the same chat would otherwise both read the same snapshot and the later
  commit would clobber keys from the earlier one. The same gate excludes sends
  while a provider handoff is being synthesized and committed.
  """
  from app.chat_queue import get_transition_lock

  if principal.scope == "app":
    raise HTTPException(status_code=403, detail="App token is not valid here.")
  require_chat_embed_operation(principal, "chat:settings")
  if (
    body.provider is not None
    or body.clear_agent_settings
    or body.agent_settings_json is not None
    or body.auto_resume_on_limit is not None
  ):
    require_nondelegated_owner_control(principal)
  if principal.scope == "chat_embed" and (
    body.title is not None
    or body.pinned is not None
    or body.auto_resume_on_limit is not None
    or body.by_agent
    or body.clear_title
  ):
    raise HTTPException(
      status_code=403,
      detail="Embedded chat may only change its model/runtime settings.",
    )

  async with get_transition_lock(chat_id):
    # Off the event loop: the row read can walk a long transcript and the
    # commit can wait out SQLite's busy timeout, stalling every other request.
    # Settled, so a cancelled request keeps the lock (and its session) until
    # the patch has finished.
    return await run_settled(_apply_chat_patch, db, chat_id, body, principal)


def _apply_chat_patch(
  db: Session, chat_id: str, body: ChatPatch, principal: Principal,
) -> dict:
  """Apply one ``PATCH /api/chats/{id}`` under the chat's transition lock."""
  from sqlalchemy.orm.attributes import flag_modified
  from app.config import get_settings as get_app_settings
  from app.providers import effective_agent_settings

  chat = get_active_chat_for_principal(db, chat_id, principal)
  agent_settings_patch = (
    body.agent_settings_json.model_dump(exclude_unset=True)
    if body.agent_settings_json is not None else {}
  )
  picker_settings_changed = bool(
    {"model", "effort", "effort_by_provider"} & agent_settings_patch.keys()
  )

  # Naming precedence (user > agent > first-message). A clear resets the name;
  # a manual rename locks it; an agent by_agent sync only fills the name when
  # it isn't locked, so it can never clobber a name the owner chose.
  previous_title = chat.title
  if body.clear_title:
    chat.title = first_user_message_title(transcript_rows.history(chat)) or "New chat"
    chat.title_locked = False
  elif body.title is not None:
    new_title = body.title.strip()
    if new_title:
      if body.by_agent:
        apply_generated_title(chat, new_title)
      else:
        chat.title = new_title
        chat.title_locked = True

  data_dir = get_app_settings().data_dir
  if "model" in agent_settings_patch and not (
    isinstance(agent_settings_patch.get("model"), str)
    and agent_settings_patch["model"].strip()
  ):
    raise HTTPException(
      status_code=422,
      detail="A chat must always keep an explicitly selected model.",
    )

  # Resolve provider identity before mutating either the provider column or
  # its model/settings companion. Hidden chats are pinned at creation even
  # while empty; all direct and model-implied switch paths must reject under
  # this transition lock so the row cannot land half-switched.
  target_provider = body.provider
  new_model = agent_settings_patch.get("model")
  if target_provider is None and new_model:
    current_provider = chat.provider or "claude"
    if providers._model_belongs_to_other_provider(new_model, current_provider):
      target_provider = providers.provider_of_model(new_model)
  provider_changing = (
    target_provider is not None
    and target_provider != (chat.provider or "claude")
  )
  if provider_changing and not provider_switch_allowed(chat):
    raise HTTPException(
      status_code=409,
      detail=(
        "This chat runs in the background and stays on its original "
        "provider; its provider can't be switched."
      ),
    )

  if (target_provider or chat.provider or "claude") == "mobius" and (
    "model" in agent_settings_patch or "effort" in agent_settings_patch
  ):
    selected_model = new_model or _coerce_agent_settings(chat.agent_settings_json).get("model")
    selected_effort = agent_settings_patch.get(
      "effort", _coerce_agent_settings(chat.agent_settings_json).get("effort"),
    )
    if "model" in agent_settings_patch and "effort" not in agent_settings_patch and (
      providers.PROVIDERS["mobius"].model_effort_levels(selected_model) == []
    ):
      selected_effort = None
      agent_settings_patch["effort"] = None
    if not providers.PROVIDERS["mobius"].validate_model_effort(
      selected_model, selected_effort,
    ):
      raise HTTPException(
        status_code=422, detail="Effort does not belong to the selected Möbius model.",
      )

  if new_model:
    model_provider = target_provider or chat.provider or "claude"
    _bind_model_installation(body, agent_settings_patch, providers.PROVIDERS.get(model_provider))

  if body.clear_agent_settings:
    # Clearing picker overrides must not erase independent lifecycle state
    # attached to an update resolver or an auto-filed Goal chat.
    existing = _coerce_agent_settings(chat.agent_settings_json)
    lifecycle = {key: existing[key] for key in (
      "_app_update_resolver_batch", "archive_on_goal_complete",
      chat_archive.FILE_WHEN_FINISHED, "drawer_hidden", "recent_context",
    ) if key in existing}
    provider = chat.provider or "claude"
    try:
      snapshot = providers.snapshot_chat_agent_settings(
        data_dir, provider, fallback_model=providers.default_model(provider),
      )
    except ValueError as exc:
      raise HTTPException(409, str(exc)) from exc
    # Resolving the default can refresh the registry. Check the choice
    # we would actually save, not the adapter from before that refresh.
    if provider.startswith("app-") and (
      not existing.get("model_installation")
      or existing["model_installation"] != (snapshot or {}).get("model_installation")
    ):
      raise HTTPException(409, "The model installation changed. Choose a model again.")
    chat.agent_settings_json = {**(snapshot or {}), **lifecycle} or None
  elif body.agent_settings_json is not None:
    existing = _coerce_agent_settings(chat.agent_settings_json)
    for k, v in agent_settings_patch.items():
      if v is None:
        existing.pop(k, None)
      else:
        existing[k] = v
    chat.agent_settings_json = existing or None
    # SQLAlchemy doesn't always notice in-place JSON mutations even
    # after a fresh dict assignment in older versions; flag_modified
    # is the belt-and-suspenders fix.
    flag_modified(chat, "agent_settings_json")

  if body.auto_resume_on_limit is not None:
    chat.auto_resume_on_limit = body.auto_resume_on_limit
    # Existing chats keep their own stored policy. This only seeds the next
    # chat, matching other "last picked" defaults without making the setting
    # global at runtime. Only the owner's own input records that choice: an
    # agent adjusting one chat must not rewrite the default for later chats.
    if is_owner_input_principal(principal):
      principal.owner.auto_resume_on_limit_default = body.auto_resume_on_limit

  # Determine the effective target provider. The body may set it
  # explicitly, OR it may be implied by a model-only PATCH whose
  # `model` belongs to a different provider than the chat is
  # currently on. The latter case used to leak through silently,
  # leaving `chat.provider=codex` + `chat.agent_settings_json.model
  # = claude-sonnet-X`; the runner's own cross-provider fallback
  # (claude_sdk_runner / codex_sdk_runner) then re-normalized at
  # turn time, masking the picker bug and running the wrong model.
  # Infer the provider from the model whenever the user didn't
  # state one explicitly so the chat row stays self-consistent.
  if new_model:
    from app.providers import _model_belongs_to_other_provider
    model_provider = target_provider or chat.provider or "claude"
    if _model_belongs_to_other_provider(new_model, model_provider):
      raise HTTPException(
        status_code=422,
        detail="The selected model does not belong to that provider.",
      )

  # Capture the provider BEFORE any mutation so provider_switch logs the
  # real transition, and only when it actually changes (see after the commit).
  prev_provider = chat.provider
  latest_message = transcript_rows.at(db, chat, -1)
  legacy_handoff_ready = (
    isinstance(latest_message, dict)
    and latest_message.get("kind") == "compaction"
    and latest_message.get("legacy_switch_ready") is True
    and latest_message.get("from_provider") == (chat.provider or "claude")
  )
  if provider_changing:
    if is_chat_busy(db, chat):
      raise HTTPException(
        status_code=409,
        detail="Chat is busy — finish or stop the current turn before switching.",
      )
  if (
    provider_changing
    and _has_real_assistant_turn(chat)
    and not legacy_handoff_ready
  ):
    raise HTTPException(
      status_code=409,
      detail=(
        "This chat already has assistant turns. Use the provider-switch "
        "handoff so the incoming provider can continue its context."
      ),
    )
  if target_provider is not None and target_provider in providers.PROVIDERS:
    # Reject a switch to a disconnected provider — the picker may
    # have raced ahead of /auth/providers/status, or the user may
    # be on stale state. Without this check the PATCH would succeed
    # silently and then every subsequent message turn would fail
    # auth, leaving the user confused. 409 surfaces the real
    # problem at pick-time. Only a real switch is checked: the picker sends
    # the provider with every pick, and a same-provider pick must not hang
    # on a sign-in check (a network call for Möbius) it did not change.
    if provider_changing:
      from app.providers import get_provider
      candidate = get_provider(target_provider)
      auth_error = agent_relay.sign_in_error(candidate, get_app_settings().data_dir, chat.id)
      if auth_error is not None:
        raise HTTPException(
          status_code=409,
          detail=(
            f"{candidate.name} is not connected. "
            "Open Settings to connect, then try again."
          ),
        )
    if chat.provider != target_provider:
      # Sessions aren't cross-provider portable: a Claude session id
      # is not a valid Codex thread id and vice versa. Wipe the
      # session id when the provider actually changes so the next
      # turn starts a fresh session for the new provider. This direct
      # PATCH path is limited to chats without assistant turns; populated
      # chats use the atomic handoff endpoint below.
      chat.session_id = None
    chat.provider = target_provider

  if chat.title != previous_title and chat.project_id is not None:
    # Project chat names are part of the active workspace. Unlike ordinary
    # auto-retitles, an explicit owner rename should reliably reorder that
    # one chat in Recents.
    chat.activity_at = now_naive_utc()
  if body.pinned is not None:
    # Pin order is one cross-resource collection. Join its commit boundary
    # only after every validation above has completed.
    with drawer_pins.serialized_write():
      superseded = drawer_pins.intent_is_superseded(
        body.pin_intent_client, body.pin_intent_version,
      )
      if not superseded and body.pinned:
        # Pinning keeps a chat in view; archiving files it away and clears
        # the pin (app.chat_archive). One conditional UPDATE decides both,
        # so a stale client cannot pin a chat archived meanwhile.
        pinned = db.query(models.Chat).filter(
          models.Chat.id == chat.id,
          models.Chat.archived_at.is_(None),
        ).update(
          {models.Chat.pinned_at: now_naive_utc()},
          synchronize_session="fetch",
        )
        if not pinned:
          db.rollback()
          raise HTTPException(
            status_code=409, detail="Restore this chat before pinning it.",
          )
        chat_archive.keep_pinned_chat(db, chat)
      elif not superseded:
        chat.pinned_at = None
      db.commit()
      if not superseded:
        drawer_pins.record_committed_intent(
          body.pin_intent_client, body.pin_intent_version,
        )
  else:
    db.commit()
  db.refresh(chat)
  if chat.title != previous_title:
    # Manual renames publish committed route truth here so every open
    # drawer and tab updates without a later poll. Agent-chosen names are
    # published by the continuity checkpoint route.
    get_system_broadcast().publish(renamed_event(chat))
    project_guest_chats.report_listed(db, chat)
  # Record a real provider switch (Claude <-> Codex) once, after this first
  # commit — NOT after the owner-provider mirror commit below, which would
  # double-log. Model/effort tweaks within a provider are deliberately not
  # logged here (high-frequency picker noise the digest doesn't need).
  if target_provider is not None and chat.provider != prev_provider:
    activity.log_event(
      "provider_switch",
      chat_id=chat.id,
      provider=chat.provider,
      from_provider=prev_provider,
    )
  # Mirror the new pick to the global default immediately. New
  # chats read /data/shared/agent-settings.json on creation, so
  # the user's latest model/effort/provider becomes the seed for
  # the next new chat. Mirror is best-effort + ADDITIVE: only
  # keys actually set on the chat are written, preserving any
  # other keys already in the global file.
  settings_obj = _coerce_agent_settings(chat.agent_settings_json) or {}
  # Only the owner's own pick in her own chats seeds the next new chat: not
  # an agent configuring one chat, and not an embedded chat, whose session
  # may be an app's or a project member's. Model and provider are one
  # picker choice, so both mirrors below follow this one rule.
  owners_default_pick = principal.scope != "chat_embed" and is_owner_input_principal(principal)
  # An auto-resume/title/pin-only PATCH must not mirror this chat's old
  # model snapshot back into the global defaults. Only an actual picker
  # mutation owns that side effect.
  if owners_default_pick and settings_obj and picker_settings_changed:
    _save_picker_choice(data_dir, chat.provider, settings_obj)
  # Provider is part of the picker default, so mirror it only when this
  # PATCH actually represents a picker/provider choice. A title, pin, or
  # auto-resume-only PATCH on a historical chat must not change which
  # provider the next new chat inherits.
  if owners_default_pick and not body.by_agent and chat.provider:
    if target_provider is not None or picker_settings_changed:
      owner = db.query(models.Owner).first()
      if owner is not None:
        owner.provider = chat.provider
        db.commit()

  return {
    "ok": True,
    "pinned_at": chat.pinned_at,
    "agent_settings_json": _coerce_agent_settings(chat.agent_settings_json) or None,
    "provider": chat.provider or "claude",
    "auto_resume_on_limit": bool(chat.auto_resume_on_limit),
    "effective": effective_agent_settings(
      data_dir,
      _coerce_agent_settings(chat.agent_settings_json) or None,
      provider=chat.provider or "claude",
    ),
  }


@router.post("/{chat_id}/archive", dependencies=[Depends(reject_cross_site)])
def archive_owner_chat(
  chat_id: str,
  _: models.Owner = Depends(get_current_owner),
  db: Session = Depends(get_db),
):
  """File a chat under Archived without stopping or deleting anything."""
  chat = get_active_chat_or_404(db, chat_id)
  chat_archive.archive_chat(db, chat)
  return {"archived_at": chat.archived_at, "pinned_at": chat.pinned_at}


@router.post("/{chat_id}/unarchive", dependencies=[Depends(reject_cross_site)])
def unarchive_owner_chat(
  chat_id: str,
  _: models.Owner = Depends(get_current_owner),
  db: Session = Depends(get_db),
):
  """Return an archived chat to Recents at its existing activity position."""
  chat = get_active_chat_or_404(db, chat_id)
  chat_archive.unarchive_chat(db, chat)
  return {"archived_at": chat.archived_at, "pinned_at": chat.pinned_at}


class ChatBranchRequest(BaseModel):
  # The chosen reply's stored message id.
  through_id: str = Field(min_length=1, max_length=256)


def _branch_in_own_session(chat_id: str, through_id: str) -> str:
  """Create the branch on a session of its own; returns the new chat's id.

  Runs as one settled thread step: once it has started, it commits or cleans
  up its links before the request can unwind, even if the client goes away.
  """
  from app.chat_branches import BranchPointError, branch_chat

  with SessionLocal() as db:
    source = get_active_chat_or_404(db, chat_id)
    if source.project_id is not None and db.query(models.Project.id).filter(
      models.Project.id == source.project_id,
      models.Project.deleted_at.isnot(None),
    ).first() is not None:
      raise HTTPException(409, "This chat's project was deleted.")
    try:
      # Finding the fork point reads the source's provider session file,
      # which can be large; this keeps it off the event loop.
      return branch_chat(db, source, through_id, data_dir=get_settings().data_dir).id
    except BranchPointError as exc:
      raise HTTPException(409, str(exc)) from exc


@router.post("/{chat_id}/branch", dependencies=[Depends(reject_cross_site)])
async def branch_owner_chat(
  chat_id: str,
  body: ChatBranchRequest,
  _: models.Owner = Depends(get_current_owner),
  db: Session = Depends(get_db),
):
  """Start a new chat that continues this one from the chosen reply."""
  # A project member's own chat is not the owner's to read, so not to copy.
  get_active_chat_or_404(db, chat_id)
  project_id = db.query(models.Chat.project_id).filter(models.Chat.id == chat_id).scalar()
  db.rollback()
  # A branch joins its source's project; serialize with project deletion so
  # it can never land in a project that is being removed.
  async with serialize_project_lifecycle(project_id):
    branch_id = await run_settled(_branch_in_own_session, chat_id, body.through_id)
  branch = db.query(models.Chat).filter(models.Chat.id == branch_id).one()
  activity.log_event("chat_created", chat_id=branch.id)
  _reclaim_expired_tombstones_after_chat_write(db)
  return _chat_create_response(branch, db)


@router.get("/{chat_id}")
def get_chat(
  chat_id: str,
  limit: int = Query(20, ge=1),
  before: int | None = None,
  after: int | None = None,
  anchor: str | None = Query(None, max_length=512),
  compact: bool = False,
  principal: Principal = Depends(get_owner_chat_embed_or_guest_principal),
  db: Session = Depends(get_db),
):
  """Returns a chat with paginated messages and running status.

  Pagination uses a message-index cursor. `before` is the index (in the full
  message list) of the first message the client does NOT have. Omit it (or
  pass None) to fetch the most recent `limit` messages. Pass the index of
  the oldest message from the previous page to load older messages.

  Messages are returned in the order they appear in the list, so newer
  messages have higher indices. The response includes `offset` (the index
  of the first message in this page) and `total` (total message count).

  `after` is the forward cursor: the index of the first message the client
  does not have at the newer end of a window that stops short of `total`. It
  returns up to `limit` messages starting there, with `offset == after`
  (clamped to the transcript).

  `anchor` is a durable rendered-row key used when restoring an older reading
  position. If found, the response includes a predecessor when available and reports
  `requested_anchor_found=true`, then at most `limit` messages starting at the
  matched row; when `offset + len(messages) < total` the client pages newer
  rows with `after`. All forms use one authoritative snapshot. If no row
  matches the anchor, the ordinary latest page returns
  `requested_anchor_found=false`. `anchor` wins over `after`, which wins over
  `before`.
  """
  if principal.scope == "app":
    raise HTTPException(status_code=403, detail="App token is not valid here.")
  require_chat_embed_operation(principal, "chat:read")
  record_memory_checkpoint_once(
    "chat_detail_first_request",
    chat_id=chat_id,
    limit=limit,
    compact=compact,
  )
  chat = get_active_chat_for_principal(db, chat_id, principal)
  response = _chat_detail_response(
    chat,
    db=db,
    limit=limit,
    before=before,
    after=after,
    anchor_key=anchor,
    compact=compact,
    # Provider thread ids are backend continuity state, not part of the
    # embedded participant surface.
    expose_session=principal.scope != "chat_embed",
    guest=is_chat_guest(principal),
  )
  record_memory_checkpoint_once(
    "chat_detail_first_response",
    chat_id=chat_id,
    total_messages=response.get("total"),
    returned_messages=len(response.get("messages") or []),
  )
  return _as_read_by(principal, db, chat_id, response)


@router.get("/{chat_id}/runtime")
def get_chat_runtime(
  chat_id: str,
  principal: Principal = Depends(get_owner_chat_embed_or_guest_principal),
  db: Session = Depends(get_db),
):
  """Return only the mutable runtime fields used by mounted chat controls."""
  if principal.scope == "app":
    raise HTTPException(status_code=403, detail="App token is not valid here.")
  require_chat_embed_operation(principal, "chat:read")
  chat = get_active_chat_for_principal(
    db,
    chat_id,
    principal,
    load_fields=(
      models.Chat.deleted_at,
      models.Chat.pending_messages,
      models.Chat.pending_revision,
      models.Chat.pending_question_id,
      models.Chat.active_assistant_message_id,
      models.Chat.owner_block_run_id,
      models.Chat.owner_requests_version,
      models.Chat.updated_at,
    ),
  )
  running = is_chat_running(chat.id)
  run_id, run_status, runtime_revision = _latest_run_snapshot(db, chat.id)
  goal = presented_goal(db, chat.id, include_foreign_context=principal.scope != "chat_embed")
  response = {
    "running": running,
    "compacting": compaction_kind(chat.id),
    "lifecycle_projection_key": _lifecycle_projection_key(
      db, chat.id, runtime_revision,
      include_foreign_context=principal.scope != "chat_embed",
    ),
    "run_id": run_id,
    "run_status": "running" if running and run_id else run_status,
    "runtime_revision": runtime_revision,
    "active_assistant_message_id": _active_assistant_message_id(chat),
    "recovery_run_id": _recovery_run_id(db, chat.id),
    "continuation_wait": continuation_wait_for_chat(db, chat.id),
    "active_goal_objective": running_goal_objective(db, chat.id),
    "goal": goal,
    "pending_messages": list(chat.pending_messages or []),
    "pending_revision": chat.pending_revision,
    "pending_question_id": _open_question_id_for(chat),
    # Whether a guest's Stop would end the turn (one guests alone started);
    # a guest's screen offers Stop only then.
    "guest_may_stop": bool(running) and guest_may_stop(chat.id),
    # The open requests the owner has been shown, as the block draws them
    # (one versioned projection, `owner_projection`). They never lock the
    # composer or park a turn, unlike a barring card.
    **_owner_projection_fields(db, chat, guest=is_chat_guest(principal)),
    "updated_at": chat.updated_at.isoformat() if chat.updated_at else None,
    "waits": [
      serialize_wait(row, db=db) for row in outstanding_waits_for_chat(db, chat.id)
    ] if principal.scope != "chat_embed" else [],
    "turn_results": running_turn_results(db, chat.id, run_id) if principal.scope != "chat_embed" else None,
    "background_helpers": (
      serialize_background_helpers(db, chat.id, goal=goal)
      if principal.scope != "chat_embed" else {"count": 0, "items": []}
    ),
  }
  response["handoff"] = project_handoff(
    owner_input=questions.owner_waiting(
      response["pending_question_id"],
      requests_need_owner(response["owner_requests"]), running=running,
    ) or chat.id in secure_inputs.pending_chat_ids(),
    running=running, waits=response["waits"],
    helper_count=response["background_helpers"]["count"],
    park=continuation_handoff_for_chat(db, chat.id),
    goal=response["goal"],
  )
  return _as_read_by(principal, db, chat_id, response)


@router.get("/{chat_id}/message-sources")
def get_chat_message_sources(
  chat_id: str,
  message_index: int = Query(ge=0),
  principal: Principal = Depends(get_owner_or_chat_embed_principal),
  db: Session = Depends(get_db),
):
  """Return one answer's references only after its disclosure is opened."""
  from app.chat_transcript import (
    materialized_messages,
    message_sources_for_detail,
  )

  if principal.scope == "app":
    raise HTTPException(status_code=403, detail="App token is not valid here.")
  require_chat_embed_operation(principal, "chat:read")
  transcript_rows.pin_read_snapshot(db)
  chat = get_active_chat_for_principal(db, chat_id, principal)
  messages = materialized_messages(chat)
  if message_index >= len(messages):
    raise HTTPException(status_code=404, detail="Reference message not found.")
  message = messages[message_index]
  if not isinstance(message, dict) or message.get("role") != "assistant":
    raise HTTPException(status_code=404, detail="Reference message not found.")
  return {"sources": message_sources_for_detail(message)}


@router.get("/{chat_id}/activity")
def get_chat_activity(
  chat_id: str,
  before: str | None = Query(default=None, max_length=512),
  limit: int = Query(default=50, ge=1, le=100),
  principal: Principal = Depends(get_owner_or_chat_embed_principal),
  db: Session = Depends(get_db),
):
  """Page durable peer notes and helper results visible to this exact chat."""
  if principal.scope == "app":
    raise HTTPException(status_code=403, detail="App token is not valid here.")
  require_chat_embed_operation(principal, "chat:read")
  get_active_chat_for_principal(db, chat_id, principal)
  try:
    return chat_activity_page(db, chat_id, before=before, limit=limit, reader=principal.embed_reader)
  except ValueError as exc:
    raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.get("/{chat_id}/helpers/{task_id}")
def get_chat_helper_conversation(
  chat_id: str,
  task_id: str,
  principal: Principal = Depends(get_owner_or_chat_embed_principal),
  db: Session = Depends(get_db),
):
  """One helper's own conversation, read-only, for the chat that spawned it."""
  if principal.scope == "app":
    raise HTTPException(status_code=403, detail="App token is not valid here.")
  require_chat_embed_operation(principal, "chat:read")
  get_active_chat_for_principal(db, chat_id, principal)
  conversation = read_helper_conversation(db, chat_id, task_id)
  if conversation is None:
    raise HTTPException(
      status_code=404, detail="This helper's conversation is not available.",
    )
  return _as_read_by(principal, db, chat_id, conversation)


@router.get("/{chat_id}/activity-detail")
def get_chat_activity_detail(
  chat_id: str,
  message_index: int = Query(ge=0),
  start: int = Query(ge=0),
  end: int = Query(gt=0),
  principal: Principal = Depends(get_owner_or_chat_embed_principal),
  db: Session = Depends(get_db),
):
  """Return one deliberately expanded historical activity range.

  The ordinary transcript read projects multi-step activity into collapsed
  metadata. This endpoint resolves that metadata back to the exact stored
  blocks only after the owner opens the line. It never rewrites the transcript.
  """
  from app.chat_transcript import (
    MAX_ACTIVITY_DETAIL_BLOCKS,
    historical_tool_output_ids,
    materialized_messages,
    project_messages_for_detail,
    redundant_interaction_tool_indexes,
  )

  if principal.scope == "app":
    raise HTTPException(status_code=403, detail="App token is not valid here.")
  require_chat_embed_operation(principal, "chat:read")
  if end <= start or end - start > MAX_ACTIVITY_DETAIL_BLOCKS:
    raise HTTPException(status_code=422, detail="Invalid activity range.")

  transcript_rows.pin_read_snapshot(db)
  chat = get_active_chat_for_principal(db, chat_id, principal)
  messages = materialized_messages(chat)
  if message_index >= len(messages):
    raise HTTPException(status_code=404, detail="Activity message not found.")
  message = messages[message_index]
  blocks = message.get("blocks") if isinstance(message, dict) else None
  if not isinstance(blocks, list) or end > len(blocks):
    raise HTTPException(status_code=404, detail="Activity range not found.")

  redundant_tool_indexes = redundant_interaction_tool_indexes(blocks)
  selected = [
    (raw_index, block)
    for raw_index, block in enumerate(blocks[start:end], start=start)
    if isinstance(block, dict)
    and block.get("type") in {"tool", "thinking"}
    and raw_index not in redundant_tool_indexes
  ]
  detail_message = {
    "role": "assistant",
    "blocks": [block for _, block in selected],
  }
  detail_message = _project_legacy_memory_recall_sidecars(
    [detail_message],
    chat_id=chat.id,
    db=db,
  )[0]
  candidate_tool_ids = historical_tool_output_ids([detail_message])
  fetchable_tool_ids = (
    {
      row[0]
      for row in db.query(models.ToolOutput.tool_use_id).filter(
        models.ToolOutput.chat_id == chat.id,
        models.ToolOutput.tool_use_id.in_(candidate_tool_ids),
      ).all()
    }
    if candidate_tool_ids
    else set()
  )
  projected = project_messages_for_detail(
    [detail_message],
    chat_id=chat.id,
    fetchable_tool_output_ids=fetchable_tool_ids,
  )
  from app.owner_input_activity import with_resolution_prompts
  projected = with_resolution_prompts(projected, db=db, chat_id=chat.id)[0]["blocks"]
  return _as_read_by(principal, db, chat_id, {
    "entries": [
      {"item": block, "idx": raw_index}
      for (raw_index, _), block in zip(selected, projected, strict=True)
    ],
  })


def _is_about_other_chats(
  principal: Principal, db: Session, chat_id: str, tool_use_id: str,
) -> bool:
  """Whether a stored result is one ``without_notes`` leaves out for this reader."""
  from app.agent_coordination import read_by_another
  from app.chat_event_sink import get_active_sink
  from app.chat_transcript import materialized_messages
  from app.peer_message import calls_about_other_chats
  if not read_by_another(db, chat_id, principal.embed_reader):
    return False
  sink = get_active_sink(chat_id)
  saved = list(materialized_messages(get_active_chat_for_principal(db, chat_id, principal)))
  return tool_use_id in calls_about_other_chats([*saved, *(sink.assistant_blocks if sink else ())])


@router.get("/{chat_id}/tool-output/{tool_use_id}", response_class=PlainTextResponse)
def get_tool_output_by_id(
  chat_id: str,
  tool_use_id: str,
  preview: bool = False,
  principal: Principal = Depends(get_owner_or_chat_embed_principal),
  db: Session = Depends(get_db),
) -> PlainTextResponse:
  """Return a large tool block's bounded preview or exact full text.

  A block ships only a bounded excerpt in the chat-load payload and live
  stream. Expansion requests ``preview=1``; explicit copy omits it. Before
  reading, a writer barrier drains every stash already queued ahead of the
  request. Since the final tool event queues its stash before it is broadcast,
  a client reacting to that event cannot observe an older intermediate row.

  A missing row is temporarily pending while the chat runs and terminal once
  it settles. This prevents a brief writer delay from becoming a permanently
  cached 404 in the open disclosure.

  This is the sole tool-output fetch path: every large block carries a
  ``tool_use_id`` (both SDK runners tag universally, and card-221 migrated all
  history), so the retired legacy ``?ts=&i=`` sibling endpoint is gone."""
  if principal.scope == "app":
    raise HTTPException(status_code=403, detail="App token is not valid here.")
  require_chat_embed_operation(principal, "chat:read")
  require_active_chat_access(db, chat_id, principal)

  # This sync route runs in FastAPI's worker pool, so waiting on the concurrent
  # Future does not block the event loop.
  _drain_writer_before_sidecar_read(db, chat_id, "tool output")
  # The barrier refreshes the request transaction. Recheck the chat so a
  # concurrent soft-delete cannot expose a sidecar after its parent vanished.
  require_active_chat_access(db, chat_id, principal)
  if _is_about_other_chats(principal, db, chat_id, tool_use_id):
    raise HTTPException(status_code=404, detail="tool output not found")
  query = db.query(models.ToolOutput).filter(
    models.ToolOutput.chat_id == chat_id,
    models.ToolOutput.tool_use_id == tool_use_id,
  )
  # Cast away the ORM compression type so preview decoding can inflate only
  # the requested prefix rather than materializing the full original value.
  row = query.with_entities(
    cast(models.ToolOutput.output, Text),
  ).first()
  if row is None:
    if is_chat_running(chat_id):
      return Response(status_code=202, headers={"Retry-After": "1"})
    raise HTTPException(status_code=404, detail="tool output not found")

  if preview:
    preview_complete = tool_output_length(
      row[0]
    ) <= TOOL_OUTPUT_PREVIEW_CHARS
    output = decode_tool_output(
      row[0],
      max_chars=TOOL_OUTPUT_PREVIEW_CHARS,
    )
    return PlainTextResponse(
      output,
      headers={
        "Cache-Control": "private, no-store",
        "X-Tool-Output-Complete": "1" if preview_complete else "0",
      },
    )
  return PlainTextResponse(
    decode_tool_output(row[0]),
    headers={"Cache-Control": "private, no-store"},
  )


@router.get("/{chat_id}/edit-diffs")
def get_chat_edit_diffs(
  chat_id: str,
  _: models.Owner = Depends(get_current_owner),
  db: Session = Depends(get_db),
) -> dict:
  """Return only the file changes recorded by one chat, with full sidecars.

  The ordinary chat payload keeps edit previews bounded. This explicit owner
  action is the lazy expansion boundary: it scans the transcript for edit
  blocks, fences already-queued sidecar writes, and substitutes complete diff
  text wherever the block names one. Orphaned sidecars are never enumerable.
  """
  from app.chat_transcript import materialized_messages

  # Only check existence before the writer fence. The authoritative transcript
  # is read once below, after rollback has retired the pre-fence snapshot.
  get_active_chat_or_404(db, chat_id, load_fields=(models.Chat.id,))
  _drain_writer_before_sidecar_read(db, chat_id, "chat changes")
  transcript_rows.pin_read_snapshot(db)
  chat = get_active_chat_or_404(db, chat_id)
  messages = materialized_messages(chat)

  entries: list[dict] = []
  full_ids: set[str] = set()
  for message_index, message in enumerate(messages):
    blocks = message.get("blocks") if isinstance(message, dict) else None
    if not isinstance(blocks, list):
      continue
    for block_index, block in enumerate(blocks):
      if not isinstance(block, dict) or block.get("type") != "tool":
        continue
      preview = block.get("edit_preview")
      if not (
        isinstance(preview, dict)
        and isinstance(preview.get("diff"), str)
        and preview["diff"]
      ):
        continue
      projected_preview = {
        "diff": preview["diff"],
        "truncated": preview.get("truncated") is True,
        **({"relative": True} if preview.get("relative") is True else {}),
      }
      full_id = preview.get("full_id")
      if isinstance(full_id, str) and full_id:
        projected_preview["full_id"] = full_id
        full_ids.add(full_id)
      entries.append({
        "id": block.get("tool_use_id") or f"message-{message_index}-block-{block_index}",
        "tool": block.get("tool") or "Edit",
        "ts": message.get("ts"),
        "preview": projected_preview,
      })

  full_by_id: dict[str, str] = {}
  if full_ids:
    rows = db.query(
      models.ToolOutput.tool_use_id,
      cast(models.ToolOutput.output, Text),
    ).filter(
      models.ToolOutput.chat_id == chat_id,
      models.ToolOutput.tool_use_id.in_(full_ids),
    ).all()
    full_by_id = {
      full_id: decode_tool_output(stored)
      for full_id, stored in rows
    }

  for entry in entries:
    preview = entry["preview"]
    full = full_by_id.get(preview.get("full_id"))
    if full is not None:
      preview["diff"] = full
      preview["truncated"] = False

  return {"entries": entries}


@router.get(
  "/{chat_id}/thinking-trace/{thinking_id}",
  response_class=PlainTextResponse,
)
def get_thinking_trace_by_id(
  chat_id: str,
  thinking_id: str,
  revision: int = 0,
  preview: bool = False,
  principal: Principal = Depends(get_owner_or_chat_embed_principal),
  db: Session = Depends(get_db),
) -> Response:
  """Return a deferred reasoning preview or explicitly requested full trace."""
  if principal.scope == "app":
    raise HTTPException(status_code=403, detail="App token is not valid here.")
  require_chat_embed_operation(principal, "chat:read")
  require_active_chat_access(db, chat_id, principal)
  _drain_writer_before_sidecar_read(db, chat_id, "thinking trace")
  require_active_chat_access(db, chat_id, principal)
  query = db.query(models.ThinkingTrace).filter(
    models.ThinkingTrace.chat_id == chat_id,
    models.ThinkingTrace.thinking_id == thinking_id,
  )
  if preview:
    row = query.with_entities(
      func.substr(
        models.ThinkingTrace.content,
        1,
        THINKING_TRACE_PREVIEW_CHARS + 1,
      ),
      models.ThinkingTrace.revision,
      models.ThinkingTrace.complete,
    ).first()
  else:
    row = query.first()
  requested = max(0, revision)
  if row is None:
    if is_chat_running(chat_id):
      return Response(status_code=202, headers={"Retry-After": "1"})
    raise HTTPException(status_code=404, detail="thinking trace not found")

  if preview:
    content, stored_revision, complete = row
  else:
    stored_revision = row.revision
  row_revision = int(stored_revision or 0)
  if row_revision < requested:
    if is_chat_running(chat_id):
      return Response(status_code=202, headers={"Retry-After": "1"})
    raise HTTPException(status_code=404, detail="thinking trace not found")

  if preview:
    content = content or ""
    preview_complete = len(content) <= THINKING_TRACE_PREVIEW_CHARS
    return PlainTextResponse(
      content[:THINKING_TRACE_PREVIEW_CHARS],
      headers={
        "Cache-Control": "private, no-store",
        "X-Thinking-Revision": str(row_revision),
        "X-Thinking-Complete": "1" if complete else "0",
        "X-Thinking-Preview-Complete": "1" if preview_complete else "0",
      },
    )
  return PlainTextResponse(
    row.content or "",
    headers={
      "Cache-Control": "private, no-store",
      "X-Thinking-Revision": str(row_revision),
      "X-Thinking-Complete": "1" if row.complete else "0",
    },
  )


@router.get("/{chat_id}/agent-context")
def get_chat_agent_context(
  chat_id: str,
  _: models.Owner = Depends(get_current_owner),
  db: Session = Depends(get_db),
):
  """Returns the assembled agent context for a chat — read-only observability.

  Exposes exactly what the agent is told, reconstructed the way run_chat
  assembles it but WITHOUT running a turn: the static system prompt (the
  core.md/skill constitution, or this chat's custom override) plus the
  first-turn injected blocks — recent chat Digests, the embedded
  <app_context>, the <app_report> brief, and any compaction summary. Lets the
  owner answer "what does the agent actually know here?", most useful for
  embedded-app chats (Latex/News/Reflection) where the app context + report
  data travel in the prompt rather than the visible message. Owner-only; the
  prompt holds instructions + continuity context, but it is still the owner's
  instance. All the underlying builders are pure/read-only.
  """
  from app import memory
  from app.agent_context import assemble_agent_context
  from app.compaction import load_full_digest

  chat = get_active_chat_or_404(db, chat_id)
  data_dir = get_settings().data_dir
  parts = assemble_agent_context(db, chat, data_dir)
  chat_digest = load_full_digest(data_dir, chat_id)
  chat_summary_metadata = memory.load_chat_summary_metadata(data_dir, chat_id)
  return {
    "system_prompt": parts.system_prompt,
    "system_prompt_source": parts.system_prompt_source,
    "system_prompt_origin": parts.system_prompt_origin,
    # Only bounded recent-chat continuity, never knowledge-graph memory.
    "recent_chats": parts.recent_chats,
    "recent_chat_entries": parts.recent_chat_entries,
    "app_context": parts.app_context,
    "app_report": parts.app_report,
    "compaction_brief": parts.compaction_brief,
    # The title fallback keeps the first layer useful before the first settled
    # turn publishes its note. Once published, expose the one-line summary
    # itself so the owner can inspect all three summary layers together.
    "chat_description": chat_summary_metadata["description"] or chat.title,
    "chat_summary": chat_summary_metadata["summary"],
    "chat_digest": chat_digest,
  }


@router.get("/{chat_id}/context-sizes")
def get_chat_context_sizes(
  chat_id: str,
  _: models.Owner = Depends(get_current_owner),
  db: Session = Depends(get_db),
):
  """Estimated tokens of each part Möbius adds to this chat's context.

  Backs the composer's ``/context`` panel. It reads the same parts as
  ``agent-context`` but returns only their sizes, so opening the panel never
  downloads the prompt texts. No model is called. The panel takes the total
  and the window from the chat's usage reading and shows the remainder as the
  conversation plus the provider's own instructions and tools.

  The sizes describe what Möbius would assemble now, not a replay of what the
  session received: one-time first-turn injections are not re-counted, and a
  part that changed since (a new skill, a fresh summary) shows its current
  size. They are estimates for seeing what dominates, not an audit.
  """
  from app.agent_context import assemble_agent_context, context_part_sizes

  chat = get_active_chat_or_404(db, chat_id)
  parts = assemble_agent_context(db, chat, get_settings().data_dir)
  return {"parts": context_part_sizes(parts)}


@router.get("/{chat_id}/usage")
def get_chat_usage(
  chat_id: str,
  principal: Principal = Depends(get_owner_or_chat_embed_principal),
  db: Session = Depends(get_db),
):
  """Return provider-neutral token accounting for every durable chat run.

  The owner reads any chat's; an app, or a project member who pays for
  their own chat, reads that chat's through its embedded session, which
  carries ``chat:usage``.

  Historical rows created before usage capture remain visible with null
  counters, so callers can distinguish zero usage from missing coverage.
  ``coverage.runs_by_quality`` and each run's ``usage_quality`` (one of
  ``usage_metrics.USAGE_QUALITIES``) say whether the totals are a complete
  aggregate or a lower bound; both fields are additive.
  It is deliberately independent of the transcript: benchmark tooling can
  read it without parsing user-visible messages.
  """
  require_chat_embed_operation(principal, "chat:usage")
  require_active_chat_access(db, chat_id, principal)
  runs = (
    db.query(models.ChatRun)
    .filter(models.ChatRun.chat_id == chat_id)
    .order_by(models.ChatRun.started_at.asc(), models.ChatRun.id.asc())
    .all()
  )
  token_summary = summarize_chat_run_tokens(runs)
  priced = [run for run in runs if run.cost_usd is not None]
  costs = [float(run.cost_usd) for run in priced]

  return {
    "chat_id": chat_id,
    "coverage": {
      **token_summary["coverage"],
      "runs_with_cost": len(costs),
      "runs_with_estimated_cost": sum(cost_is_estimate(run.usage_json) for run in priced),
    },
    "totals": {
      **token_summary["totals"],
      "cost_usd": sum(costs) if costs else None,
    },
    "runs": [
      {
        "id": run.id,
        "status": run.status,
        "provider": run.provider,
        "provider_session_id": run.provider_session_id,
        "started_at": run.started_at,
        "ended_at": run.ended_at,
        "cost_usd": run.cost_usd,
        "cost_estimated": run.cost_usd is not None and cost_is_estimate(run.usage_json),
        **{field: getattr(run, field) for field in CHAT_TOKEN_FIELDS},
        "model_context_window": run.model_context_window,
        "usage": run.usage_json,
        "usage_quality": run_usage_quality(run.usage_json, run.status),
      }
      for run in runs
    ],
  }


def _latest_model_input_tokens(run: models.ChatRun) -> int | None:
  """Read one call's context input from a normalized durable usage row."""
  usage = run.usage_json
  if not isinstance(usage, dict):
    return None
  direct = usage.get("latest_model_input_tokens")
  if isinstance(direct, (int, float)) and not isinstance(direct, bool):
    return max(0, int(direct))
  # Some app-owned providers speak the Codex usage protocol while retaining
  # their own provider identity on the run. Read the normalized shape rather
  # than assuming only a direct Codex run can contain it.
  model_calls = usage.get("model_calls")
  if isinstance(model_calls, list) and model_calls:
    latest = model_calls[-1]
    if isinstance(latest, dict):
      value = latest.get("input_tokens", latest.get("inputTokens"))
      if isinstance(value, (int, float)) and not isinstance(value, bool):
        return max(0, int(value))
  provider_usage = usage.get("provider_usage")
  if isinstance(provider_usage, dict):
    final = provider_usage.get("final")
    if isinstance(final, dict):
      latest = final.get("last")
      if isinstance(latest, dict):
        value = latest.get("input_tokens", latest.get("inputTokens"))
        if isinstance(value, (int, float)) and not isinstance(value, bool):
          return max(0, int(value))
  return None


@router.get("/{chat_id}/usage/current")
def get_current_chat_usage(
  chat_id: str,
  provider: str,
  provider_session_id: str,
  _: models.Owner = Depends(get_current_owner),
  db: Session = Depends(get_db),
):
  """Return the latest exact model-call context occupancy for one session.

  The diagnostic ``/usage`` route intentionally returns every raw run. The
  composer gauge needs only one bounded projection and is mounted for every
  open chat pane, so it must not download an ever-growing usage history.
  """
  get_active_chat_or_404(
    db,
    chat_id,
    load_fields=(models.Chat.id,),
  )
  run = (
    db.query(models.ChatRun)
    .filter(
      models.ChatRun.chat_id == chat_id,
      models.ChatRun.provider == provider,
      models.ChatRun.provider_session_id == provider_session_id,
      models.ChatRun.usage_json.isnot(None),
      models.ChatRun.model_context_window.isnot(None),
    )
    .order_by(models.ChatRun.started_at.desc(), models.ChatRun.id.desc())
    .first()
  )
  if run is None:
    # Before this chat has settled any turn with the provider, its context is
    # genuinely empty so far (live readings take over at the first model
    # call). After one, missing usage stays unknown rather than claiming zero.
    has_settled_turn = db.query(
      db.query(models.ChatRun).filter(
        models.ChatRun.chat_id == chat_id,
        models.ChatRun.provider == provider,
        models.ChatRun.status.notin_(models.NONTERMINAL_RUN_STATUSES),
      ).exists()
    ).scalar()
    return {
      "provider": provider,
      "provider_session_id": provider_session_id,
      "input_tokens": None if has_settled_turn else 0,
      "context_window": None,
    }
  return {
    "provider": run.provider,
    "provider_session_id": run.provider_session_id,
    "input_tokens": _latest_model_input_tokens(run),
    "context_window": run.model_context_window,
  }


@router.delete(
  "/{chat_id}", status_code=204, dependencies=[Depends(reject_cross_site)],
)
async def delete_chat(
  chat_id: str,
  owner: models.Owner = Depends(get_current_owner_for_full_access_control),
  db: Session = Depends(get_db),
):
  """Soft-deletes a chat and stops any running agent for it. A project
  member's own chat is theirs to delete (``routes/project_guest_chats``); to
  the owner it is not there."""
  if db.get(models.ProjectGuestChat, chat_id) is not None:
    raise HTTPException(status_code=404, detail="Chat not found.")
  return await soft_delete_chat(chat_id, owner, db)


async def soft_delete_chat(chat_id: str, owner: models.Owner, db: Session) -> Response:
  """Soft-delete a chat and stop any running agent for it, for whoever may
  delete it: the owner's ``delete_chat``, a member deleting their own chat,
  or a removed member's private chats."""
  released_claims = []
  recovery_notification_id = None
  project_id = db.query(models.Chat.project_id).filter(models.Chat.id == chat_id).scalar()
  db.rollback()
  async with serialize_project_lifecycle(project_id):
    from app.delegations import (
      active_delegation_ids_for_chat,
      cancel_active_delegations_for_chat,
    )
    db.rollback()
    if not await cancel_active_delegations_for_chat(db, chat_id):
      raise HTTPException(
        status_code=409,
        detail=(
          "Could not stop delegated work yet; retry chat deletion after the "
          "active provider process exits."
        ),
      )
    db.rollback()
    db.expire_all()
    # Only attempt to stop if the chat is actually running. An idle chat
    # has no proc/SDK client/session to interrupt, so calling
    # stop_chat_for would be a no-op — but a transient error during the
    # no-op (DB hiccup, lookup glitch) would falsely 409 and make the
    # chat un-deleteable. The 409 only fires when the chat WAS running
    # and we couldn't stop it cleanly — that's the case we actually need
    # to protect against (orphan runner writing to a soft-deleted row).
    if is_chat_running(chat_id):
      try:
        stopped, _ = await stop_chat_for(chat_id, db=db)
      except Exception:
        log.warning("Failed to stop agent for chat %s during delete", chat_id)
        stopped = False
      if not stopped:
        raise HTTPException(
          status_code=409,
          detail="Could not stop active agent; retry",
        )
    # Create and delete share the controller transition lock. Recheck after all
    # potentially blocking stop I/O: a delegation that won the gap must prevent
    # the tombstone, while a tombstone that wins here makes the creator's own
    # locked active-chat recheck fail.
    from app import chat_queue
    async with chat_queue.get_transition_lock(chat_id):
      db.rollback()
      if active_delegation_ids_for_chat(db, chat_id):
        raise HTTPException(
          status_code=409,
          detail=(
            "Delegated work started while deletion was waiting; retry deletion."
          ),
        )
      # Bump generation BEFORE the soft-delete commit so a run that raced the
      # earlier liveness check bows out instead of writing onto the tombstone.
      bump_run_generation(chat_id)
      chat = db.query(models.Chat).filter(models.Chat.id == chat_id).first()
      if chat and chat.deleted_at is None:
        with drawer_pins.serialized_write():
          # Deleting a chat is owner intent to stop its future work too. Keep the
          # wait/claim cleanup and tombstone in the same transaction, and begin
          # that transaction only after the shared pin boundary is owned. A
          # staged DELETE before this point could hold SQLite's writer lock while
          # a reorder held this boundary and waited to commit.
          from app.chat_waits import stage_cancel_waits_for_chat
          from app.agent_work_claims import stage_release_claims_for_chat
          from app.decision_cards import stage_delete_decisions
          stage_delete_decisions(db, chat)
          stage_cancel_waits_for_chat(db, chat_id)
          released_claims = stage_release_claims_for_chat(db, chat_id)
          from app.goal_dependencies import stage_retire_chat_dependencies
          stage_retire_chat_dependencies(db, chat_id)
          chat.deleted_at = now_naive_utc()
          # A project member's own chat was never the owner's to read or
          # recover (project_guest_chats): no recovery notice for it.
          if db.get(models.ProjectGuestChat, chat_id) is None:
            recovery_notification_id = stage_recovery_notification(
              db,
              owner_id=owner.id,
              resource_type="chat",
              resource_id=str(chat_id),
              resource_generation=recovery_resource_generation(
                "chat", chat.created_at,
              ),
              deleted_at=chat.deleted_at,
              expires_at=chat.deleted_at + SOFT_DELETE_TTL,
              resource_name=chat.title or "Untitled chat",
            )
          db.commit()
        # Publish the committed tombstone before best-effort run cleanup. If that
        # cleanup fails after the commit, every live shell must still project the
        # durable deletion rather than retain a stale drawer row.
        get_system_broadcast().publish(
          {"type": "chat_deleted", "chatId": str(chat_id)}
        )
        project_guest_chats.report_listed(db, chat)
        publish_recovery_notification(recovery_notification_id)
      # Flag the chat soft-deleted in the registry (NOT forget_chat, which resets
      # the generation counter to a reusable 0). mark_chat_deleted preserves the
      # finite counter and makes `current_run_generation` return +inf, so a run
      # holding a pre-delete generation — including run_gen=0 on a brand-new chat,
      # the delete-ABA case — reads `we_own_gen=False` and skips finalizing onto
      # the soft-deleted row. recover_chat restores it with a strictly-newer gen.
      questions.cancel(chat_id)
      from app import secure_inputs
      secure_inputs.cancel_chat(chat_id)
      mark_chat_deleted(chat_id)
      # Close the chat's durable run state as part of the delete. A delete with a
      # LIVE handle stops the runner but hands durable closure to run_chat's finally,
      # and the dying run then bows out STALE_NO_ACTION on the +inf generation — so
      # without this the soft-deleted chat keeps a running ChatRun until the next
      # boot sweep. A tokenless FinishRun closes every nonterminal run record and
      # drops the actor's _run_token_owner entry; it is best-effort
      # and safe on a soft-deleted row (clear commands don't resurrect), and
      # idempotent when the run state is already clean (the common idle delete).
      try:
        await _finish_run(chat_id, terminal_status="stopped")
      except Exception:
        # The tombstone is already committed and published. Returning a 500 now
        # would make the client treat an authoritative deletion as inconclusive,
        # recreating the exact stale-row ambiguity this route must eliminate. Boot
        # reconciliation can repair a residual run marker.
        log.exception(
          "Chat %s was deleted but its durable run marker could not be cleared",
          chat_id,
        )
      deleted_at = chat.deleted_at if chat else None
  # Destructive cleanup has settled before releasing transition ownership.
  # The tombstone and releases are already durable. Nudge exact-Goal delivery as a
  # best-effort layer; failure cannot roll back an owner-requested
  # deletion, and the released claim itself remains reclaimable by exact key.
  if released_claims:
    from app.goal_dependencies import deliver_pending_dependencies
    try:
      await deliver_pending_dependencies()
    except Exception:
      log.exception(
        "Chat %s was deleted but claim dependencies were not nudged", chat_id,
      )
  # Its agent's waiting key requests could only be answered on its cards.
  # Withdrawn after the transition lock, so a vault that hangs never holds it;
  # only requests made up to the deletion go, so a late withdrawal never
  # touches what the chat asks for once recovered.
  if deleted_at is not None:
    from app import key_vault
    await key_vault.forget_chat(str(chat_id), deleted_at)
  # The current chat has just entered its recovery window and therefore cannot
  # be selected when this existing lifecycle boundary reclaims older tombstones.
  _reclaim_expired_tombstones_after_chat_write(db)
  return Response(status_code=204, headers={
    "X-Recovery-Notification-Id": recovery_notification_id,
  } if recovery_notification_id else {})


@router.post("/{chat_id}/recover", dependencies=[Depends(reject_cross_site)])
async def recover_chat(
  chat_id: str,
  body: schemas.RecoveryRequest | None = None,
  owner: models.Owner = Depends(get_current_owner_for_full_access_control),
  db: Session = Depends(get_db),
):
  """Restores a soft-deleted chat if the TTL window has not expired. A
  project member's deleted chat was never the owner's to recover."""
  from app import chat_queue
  if db.get(models.ProjectGuestChat, chat_id) is not None:
    raise HTTPException(404, "Chat not found.")
  completed_at = None
  already_completed = False
  project_id = db.query(models.Chat.project_id).filter(models.Chat.id == chat_id).scalar()
  db.rollback()
  async with serialize_project_lifecycle(project_id):
    async with chat_queue.get_transition_lock(chat_id):
      with drawer_pins.serialized_write():
        db.rollback()
        chat = db.query(models.Chat).filter(models.Chat.id == chat_id).first()
        if chat is None:
          raise HTTPException(404, "Chat not found.")
        linked_project = db.query(models.Project.id).filter(
          models.Project.id == chat.project_id,
          models.Project.deleted_at.isnot(None),
        ).first()
        if linked_project is not None:
          raise HTTPException(409, detail={
            "code": "project_deleted",
            "message": "Recover this chat through its project.",
            "project_id": linked_project.id,
          })
        if body is not None:
          completed_at = validate_recovery_action(
            db, owner_id=owner.id, notification_id=body.notification_id,
            resource_type="chat", resource_id=str(chat_id),
            resource_generation=recovery_resource_generation(
              "chat", chat.created_at,
            ),
            deleted_at=chat.deleted_at,
          )
          already_completed = completed_at is not None
        if not already_completed:
          if chat.deleted_at is None:
            raise HTTPException(404, "Chat not found or not deleted.")
          if now_naive_utc() - chat.deleted_at >= SOFT_DELETE_TTL:
            raise HTTPException(410, "Recovery window has expired.")
          chat.deleted_at = None
          if body is not None:
            completed_at = complete_recovery_action(
              db, owner_id=owner.id, notification_id=body.notification_id,
              resource_type="chat", resource_id=str(chat_id),
              resource_generation=recovery_resource_generation(
                "chat", chat.created_at,
              ),
            )
          db.commit()
      # Clear the registry's deleted flag and bump to a generation newer than every
      # pre-delete run, so a resurrected stale run can't reclaim the recovered chat.
      # This convergence is idempotent: a receipt retry after the DB commit must
      # repair a missed post-commit step without bumping a live successor.
      recover_chat_generation(chat_id)
      get_system_broadcast().publish(
        {"type": "chat_recovered", "chatId": str(chat_id)}
      )
      project_guest_chats.report_listed(db, chat)
  response = {"ok": True}
  if completed_at is not None:
    response["completed_at"] = completed_at
  return response


@router.post(
  "/{chat_id}/provider-switch", dependencies=[Depends(reject_cross_site)],
)
async def switch_chat_provider(
  body: ChatProviderSwitch,
  chat_id: str,
  principal: Principal = Depends(get_chat_lifecycle_principal),
  db: Session = Depends(get_db),
):
  """Move a chat to another provider and atomically commit its handover.

  No provider is asked to prepare anything: the handover is assembled from the
  chat's newest messages, summary and journal (``direct_handover``),
  so a switch takes the same moment whatever the chat's size and works while
  either provider is out of allowance. The writer appends that context,
  changes provider/settings, and clears the outgoing session in one
  transaction, refusing if the transcript changed after the handover was
  built. Any contention failure leaves every durable field unchanged.
  A project member who pays for their own chat switches it through its
  embedded session (``get_chat_lifecycle_principal``); their pick never
  becomes the owner's default for new chats.
  """
  from app.chat_queue import get_transition_lock

  async with get_transition_lock(chat_id):
    return await _switch_chat_provider_locked(
      body, chat_id, db, principal,
      owner_pick=principal.scope != "chat_embed" and is_owner_input_principal(principal),
    )


def _switch_handover(data_dir: str, chat_id: str, messages: list[dict]) -> str:
  """Return the handover text built from ``messages`` and the saved note."""
  from app.chat_continuity import read_note
  from app.compaction import CompactionError
  from app.direct_handover import build_direct_handover

  try:
    return build_direct_handover(read_note(data_dir, chat_id), messages)
  except CompactionError as exc:
    raise HTTPException(status_code=422, detail=str(exc))


async def _switch_chat_provider_locked(
  body: ChatProviderSwitch,
  chat_id: str,
  db: Session,
  principal: Principal,
  *,
  owner_pick: bool,
):
  """Run one provider switch while settings PATCHes are excluded."""
  from app.chat_writer import (
    SwitchProviderWithCompaction, await_ack, get_writer,
    messages_fingerprint,
  )

  chat = get_active_chat_for_principal(db, chat_id, principal)
  if not provider_switch_allowed(chat):
    raise HTTPException(
      status_code=409,
      detail=(
        "This chat runs in the background and stays on its original "
        "provider; its provider can't be switched."
      ),
    )
  source_provider = chat.provider or "claude"
  settings_patch = body.agent_settings_json.model_dump(exclude_unset=True)
  # Fingerprint what the picker saw, not whatever is installed on retry.
  if "expected_model_installation" in body.model_fields_set:
    settings_patch["model_installation"] = body.expected_model_installation
  request_fingerprint = _switch_request_fingerprint(body.provider, settings_patch)
  existing_switch = next((
    message
    for message in reversed(transcript_rows.history(chat))
    if isinstance(message, dict)
    and message.get("kind") == "compaction"
    and message.get("switch_id") == body.switch_id
  ), None)
  if existing_switch is not None:
    if existing_switch.get("to_provider") != body.provider:
      raise HTTPException(
        status_code=409,
        detail="That provider-switch request id is already used.",
      )
    if (
      existing_switch.get("request_fingerprint")
      and existing_switch.get("request_fingerprint") != request_fingerprint
    ):
      raise HTTPException(
        status_code=409,
        detail="That provider-switch request id has different settings.",
      )
    if (chat.provider or "claude") != body.provider:
      raise HTTPException(
        status_code=409,
        detail=(
          "That provider switch completed, but the chat has since changed."
        ),
      )
    data_dir = get_settings().data_dir
    settings_obj = _coerce_agent_settings(chat.agent_settings_json)
    # The chat commit is authoritative. A prior request can lose its response
    # (or fail while mirroring these secondary defaults) after that commit, so
    # an idempotent retry also repairs the new-chat defaults before returning.
    _mirror_agent_defaults(
      db,
      data_dir=data_dir,
      provider_id=body.provider,
      settings_obj=settings_obj,
      owner_pick=owner_pick,
    )
    return {
      "ok": True,
      "protocol": "provider-switch-v1",
      "switch_id": body.switch_id,
      "summary": existing_switch.get("content", ""),
      "stored": existing_switch,
      "provider": chat.provider or body.provider,
      "agent_settings_json": settings_obj or None,
      "effective": providers.effective_agent_settings(
        data_dir, settings_obj or None, provider=chat.provider or body.provider,
      ),
    }
  if body.provider == source_provider:
    raise HTTPException(
      status_code=409, detail="This chat already uses that provider."
    )
  # A provider handoff deliberately supersedes parked continuations.
  if is_chat_busy(db, chat, run_statuses=("running",)):
    raise HTTPException(
      status_code=409,
      detail="Chat is busy — finish or stop the current turn before switching.",
    )
  data_dir = get_settings().data_dir
  candidate = providers.get_provider(body.provider)
  _bind_model_installation(body, settings_patch, candidate)
  auth_error = await run_in_threadpool(
    agent_relay.sign_in_error, candidate, data_dir, chat_id,
  )
  if auth_error is not None:
    raise HTTPException(status_code=409, detail=auth_error)

  messages = list(transcript_rows.history(chat))
  handover = _switch_handover(data_dir, chat_id, messages)

  ack = get_writer().submit(
    SwitchProviderWithCompaction(
      chat_id=chat_id,
      switch_id=body.switch_id,
      expected_provider=source_provider,
      provider=body.provider,
      settings_patch=settings_patch,
      summary=handover,
      source_messages_hash=messages_fingerprint(messages),
      data_dir=data_dir,
      request_fingerprint=request_fingerprint,
    )
  )
  try:
    result = await await_ack(ack)
  except Exception:
    raise HTTPException(
      status_code=503, detail="Could not save the provider switch; try again."
    )
  if result.get("status") == "conflict":
    reason = result.get("reason")
    if reason == "busy":
      detail = "Chat is busy — finish or stop the turn before switching."
    elif reason == "provider_pinned":
      detail = (
        "This chat runs in the background and stays on its original "
        "provider; its provider can't be switched."
      )
    elif reason == "request_mismatch":
      detail = "That provider-switch request id has different settings."
    else:
      detail = "The chat changed while switching. Try again."
    raise HTTPException(status_code=409, detail=detail)

  # The actor used its own session. Refresh this request's identity map before
  # mirroring the committed choice to new-chat defaults.
  db.expire_all()
  settings_obj = _coerce_agent_settings(result.get("agent_settings_json"))
  _mirror_agent_defaults(
    db,
    data_dir=data_dir,
    provider_id=body.provider,
    settings_obj=settings_obj,
    owner_pick=owner_pick,
  )
  if result.get("status") == "committed":
    activity.log_event(
      "provider_switch",
      chat_id=chat_id,
      provider=body.provider,
      from_provider=source_provider,
    )

  return {
    "ok": True,
    "protocol": "provider-switch-v1",
    "switch_id": body.switch_id,
    "summary": (result.get("stored") or {}).get("content", ""),
    "stored": result.get("stored"),
    "provider": body.provider,
    "agent_settings_json": settings_obj or None,
    "effective": providers.effective_agent_settings(
      data_dir, settings_obj or None, provider=body.provider,
    ),
  }


@router.post(
  "/{chat_id}/compact", dependencies=[Depends(reject_cross_site)],
)
async def compact_chat(
  chat_id: str,
  body: ChatCompactRequest | None = None,
  principal: Principal = Depends(get_chat_lifecycle_principal),
  db: Session = Depends(get_db),
):
  """Compact the next turn while keeping the old two-call switch compatible.

  Manual compaction stores a briefing and resets the current provider session
  atomically. Older clients may then PATCH the provider; the marker remains
  tagged so ``patch_chat`` accepts it exactly once as the handoff proof. New
  provider switches use the atomic ``/provider-switch`` route. A project
  member who pays for their own chat condenses it through its embedded
  session (``get_chat_lifecycle_principal``); its summary is asked of the
  model through their Möbius (``compaction._summary_access``).
  """
  require_active_chat_access(db, chat_id, principal)
  if body is not None and body.recovery_id is not None and body.batch_id is None:
    raise HTTPException(422, "Continue compaction requires a new batch request identity.")
  if body is not None and body.batch_id is not None:
    from app.manual_compaction import compact_batch
    from app.compaction import CompactionError
    try:
      return await compact_batch(chat_id, body, db)
    except CompactionError as exc:
      raise HTTPException(422, str(exc)) from exc
  from app.chat_queue import get_transition_lock
  from app.chat_continuity import read_note
  from app.chat_writer import (
    PersistCompaction, alloc_run_token, await_ack, get_writer,
    messages_fingerprint,
  )
  from app.chat_compaction_state import compacting
  from app.compaction import (
    CompactionError, summarize_chat,
  )

  async with get_transition_lock(chat_id):
    chat = get_active_chat_for_principal(db, chat_id, principal)
    if not provider_switch_allowed(chat):
      raise HTTPException(
        status_code=409,
        detail=(
          "This chat runs in the background and stays on its original "
          "provider; its provider can't be switched."
        ),
      )
    if is_chat_busy(db, chat):
      raise HTTPException(
        status_code=409,
        detail="Chat is busy — finish or stop the current turn before compacting.",
      )
    # Other tabs, panes and devices learn the chat is busy from this state;
    # a send made meanwhile waits on the transition lock above.
    with compacting(chat_id, "compact"):
      source_provider = chat.provider or "claude"
      messages = list(transcript_rows.history(chat))
      data_dir = get_settings().data_dir
      try:
        instructions = body.instructions if body is not None else None
        settings_obj = chat.agent_settings_json or {}
        summary = await summarize_chat(
          messages,
          data_dir=data_dir,
          provider_id=source_provider,
          note=read_note(data_dir, chat_id),
          model=settings_obj.get("model"),
          effort=settings_obj.get("effort"),
          custom_instructions=instructions,
          chat_id=chat_id,
        )
      except CompactionError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
      except Exception as exc:
        log.warning("legacy compaction failed for chat %s: %s", chat_id, exc)
        raise HTTPException(
          status_code=502, detail="The summarize turn failed; not compacting."
        )
      try:
        result = await await_ack(get_writer().submit(PersistCompaction(
          chat_id=chat_id,
          run_token=alloc_run_token(),
          summary=summary,
          expected_provider=source_provider,
          source_messages_hash=messages_fingerprint(messages),
        )))
      except Exception:
        raise HTTPException(
          status_code=503, detail="Could not store the compaction; try again."
        )
      if result.get("status") == "conflict":
        raise HTTPException(
          status_code=409,
          detail="The chat changed while compacting. Try again.",
        )
      return {
        "ok": True,
        "summary": summary,
        "command": f"POST /api/chats/{chat_id}/compact",
        "stored": result.get("stored"),
      }


@router.get("/{chat_id}/compact-progress")
def get_compaction_progress(
  chat_id: str,
  principal: Principal = Depends(get_chat_lifecycle_observer),
  db: Session = Depends(get_db),
):
  """Read saved manual preparation; observing it never starts provider work."""
  from app.manual_compaction import latest_progress
  return {"progress": latest_progress(db, get_active_chat_for_principal(db, chat_id, principal))}


@router.post("/{chat_id}/compact-stop", dependencies=[Depends(reject_cross_site)])
async def stop_manual_compaction(
  chat_id: str,
  principal: Principal = Depends(get_chat_lifecycle_observer),
  db: Session = Depends(get_db),
):
  """Cancel context preparation only, leaving queued input and session intact."""
  from app.runner_registry import RunnerKind, registry
  require_active_chat_access(db, chat_id, principal)
  db.close()
  handle = registry.get_handle(chat_id, RunnerKind.COMPACTION)
  if handle is not None:
    registry.bump_generation(chat_id)
    if not await handle.stop():
      raise HTTPException(503, "Preparation is still stopping; no new batch was started.")
  return {"ok": True}


class SideQuestionAsk(BaseModel):
  question: str = Field(min_length=1, max_length=side_questions.MAX_QUESTION_CHARS)


class SideQuestionKeep(BaseModel):
  # Client-minted identity: a retried add returns the row it already stored.
  cid: str = Field(min_length=1, max_length=128)
  question: str = Field(min_length=1, max_length=side_questions.MAX_QUESTION_CHARS)
  # answer_side_question bounds its answers the same way, so a card that was
  # shown can always be added.
  answer: str = Field(min_length=1, max_length=side_questions.MAX_ANSWER_CHARS)
  # Matches FORKABLE_PROVIDERS: only a provider whose fork can run tool-less.
  provider: Literal["claude", "codex"]


# How often the ``/btw`` route checks whether its client is still there.
_SIDE_QUESTION_DISCONNECT_POLL_SECS = 1.0


@router.post("/{chat_id}/btw", dependencies=[Depends(reject_cross_site)])
async def ask_chat_side_question(
  chat_id: str,
  body: SideQuestionAsk,
  request: Request,
  _: models.Owner = Depends(get_current_owner_for_lifecycle_control),
  db: Session = Depends(get_db),
):
  """Answer a ``/btw`` question from a temporary copy of this chat.

  The copy forks the chat's provider session with no tools and is never
  saved, so asking neither interrupts a running turn nor joins the queue, and
  nothing reaches the transcript unless the owner adds the answer through
  ``POST /side-questions``. One question runs per chat at a time.
  """
  chat = get_active_chat_or_404(db, chat_id)
  try:
    plan = side_questions.plan_side_question(
      db, chat, body.question, get_settings().data_dir,
    )
  except side_questions.SideQuestionError as exc:
    raise HTTPException(exc.status_code, exc.message) from exc
  # The fork can take minutes; it must not hold a database connection.
  db.close()
  # Closing the card aborts the browser request, but an ASGI disconnect does
  # not cancel this handler by itself. Watch for it and cancel the fork — its
  # CancelledError path kills the fork's process group — so a closed card
  # frees the chat's one side-question slot instead of running the fork out
  # to its timeout.
  answer_task = asyncio.create_task(
    side_questions.answer_side_question(plan, get_settings().data_dir),
  )
  try:
    while True:
      done, _pending = await asyncio.wait(
        {answer_task}, timeout=_SIDE_QUESTION_DISCONNECT_POLL_SECS,
      )
      if done:
        break
      if await request.is_disconnected():
        raise HTTPException(
          499, "The side question was closed before it was answered.",
        )
    answer = answer_task.result()
  except side_questions.SideQuestionError as exc:
    raise HTTPException(exc.status_code, exc.message) from exc
  finally:
    if not answer_task.done():
      answer_task.cancel()
      with contextlib.suppress(asyncio.CancelledError):
        await answer_task
  return {
    "question": answer.question,
    "answer": answer.answer,
    "provider": answer.provider,
  }


@router.post("/{chat_id}/side-questions", dependencies=[Depends(reject_cross_site)])
async def keep_chat_side_question(
  chat_id: str,
  body: SideQuestionKeep,
  _: models.Owner = Depends(get_current_owner_for_lifecycle_control),
  db: Session = Depends(get_db),
):
  """Add a side question's answer to the transcript ("Add to chat").

  It never starts a turn; the agent receives it at the start of its next
  successful one. Refused while a question card waits for the owner.
  """
  from app.chat_writer import AppendSideQuestion, await_ack, get_writer

  get_active_chat_or_404(db, chat_id)
  db.close()
  try:
    result = await await_ack(get_writer().submit(AppendSideQuestion(
      chat_id=chat_id,
      cid=body.cid,
      question=body.question.strip(),
      answer=body.answer.strip(),
      provider=body.provider,
    )))
  except Exception:
    raise HTTPException(503, "Could not add the side question; try again.")
  if result.get("status") == "conflict":
    raise HTTPException(
      409, "Answer the open question first, then add the side question.",
    )
  return {"stored": result.get("stored")}


# An app that opens a chat ABOUT one of its dated reports passes the report's
# date here; chat.py reads it back from agent_settings_json on the first turn
# and injects the stripped brief as context. Validated strictly as an ISO
# calendar date at the boundary because it becomes a path component
# downstream (data/apps/<id>/reports/<date>.html).
_REPORT_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
# A project_id is used directly as a storage path component, so it must be a
# safe slug — alphanumerics, dash, underscore only; no separators or traversal.
_PROJECT_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_CHAT_SCOPE_MAX = SCOPE_MAX
_CHAT_SCOPE_LABEL_MAX = 120


def _clean_app_chat_text(value: str | None, max_len: int, field: str) -> str | None:
  if value is None:
    return None
  value = value.strip()
  if not value:
    return None
  if len(value) > max_len:
    raise ValueError(f"{field} must be <= {max_len} chars")
  if any(ord(ch) < 32 for ch in value):
    raise ValueError(f"{field} must not contain control characters")
  return value


# One app-defined scope, validated alike wherever an app names one.
AppChatScope = Annotated[
  str | None,
  Field(max_length=_CHAT_SCOPE_MAX),
  AfterValidator(lambda value: _clean_app_chat_text(value, _CHAT_SCOPE_MAX, "scope")),
]


class AppChatCreate(BaseModel):
  title: str | None = None
  system_prompt: str | None = Field(default=None, max_length=20000)
  model: str | None = Field(default=None, max_length=256)
  effort: schemas.AgentEffort | None = None
  provider: str | None = None
  report_date: str | None = None
  report_kind: str | None = Field(default=None, max_length=64)
  project_id: str | None = Field(default=None, max_length=64)
  scope: AppChatScope = None
  scope_label: str | None = Field(default=None, max_length=_CHAT_SCOPE_LABEL_MAX)
  owner_visible: bool = False
  # False keeps this chat's summary out of the recent-chat context new
  # sessions receive: for an integration's per-thread or scheduled chats,
  # which would otherwise crowd the owner's own work out of it.
  recent_context: bool = True
  archive_on_goal_complete: bool = False
  # Narrower reach for this one chat's agents than the app's own role, fixed
  # at creation (agent_roles.normalize_chat_access); None keeps the app's.
  agent_access: dict | None = None

  @field_validator("project_id")
  @classmethod
  def _validate_project_id(cls, value: str | None) -> str | None:
    if value is None:
      return None
    value = value.strip()
    if not value:
      return None
    if not _PROJECT_ID_RE.match(value):
      raise ValueError("project_id must be a slug ([A-Za-z0-9_-], <=64 chars)")
    return value

  @field_validator("report_date")
  @classmethod
  def _validate_report_date(cls, value: str | None) -> str | None:
    if value is None:
      return None
    value = value.strip()
    if not value:
      return None
    if not _REPORT_DATE_RE.match(value):
      raise ValueError("report_date must be an ISO date (YYYY-MM-DD)")
    return value

  @field_validator("scope_label")
  @classmethod
  def _validate_scope_label(cls, value: str | None) -> str | None:
    return _clean_app_chat_text(
      value, _CHAT_SCOPE_LABEL_MAX, "scope_label",
    )


class AppChatStart(AppChatCreate):
  """One scoped app conversation plus the first durable agent turn."""

  content: str = Field(min_length=1)
  cid: str | None = None
  timezone: str | None = None
  viewport: dict | None = None

  @field_validator("content")
  @classmethod
  def _validate_content(cls, value: str) -> str:
    if not value.strip():
      raise ValueError("content must not be empty")
    return value


class AppChatPatch(BaseModel):
  title: str | None = Field(default=None, max_length=500)
  owner_visible: bool | None = None
  system_prompt: str | None = Field(default=None, max_length=20000)
  model: str | None = Field(default=None, max_length=256)
  effort: schemas.AgentEffort | None = None
  provider: str | None = None
  scope: AppChatScope = None
  scope_label: str | None = Field(default=None, max_length=_CHAT_SCOPE_LABEL_MAX)

  @field_validator("title")
  @classmethod
  def _validate_title(cls, value: str | None) -> str | None:
    return _clean_app_chat_text(value, 500, "title")

  @field_validator("scope_label")
  @classmethod
  def _validate_scope_label(cls, value: str | None) -> str | None:
    return _clean_app_chat_text(
      value, _CHAT_SCOPE_LABEL_MAX, "scope_label",
    )


def _merge_app_chat_settings(
  chat: models.Chat,
  *,
  system_prompt: str | None = None,
  model_choice: dict | None = None,
  effort: schemas.AgentEffort | None = None,
  report_date: str | None = None,
  report_kind: str | None = None,
  project_id: str | None = None,
  scope: str | None = None,
  scope_label: str | None = None,
  owner_visible: bool | None = None,
  recent_context: bool = True,
  archive_on_goal_complete: bool = False,
) -> None:
  """Merge app-supplied runtime metadata into Chat.agent_settings_json."""
  from sqlalchemy.orm.attributes import flag_modified

  settings = _coerce_agent_settings(chat.agent_settings_json)
  if system_prompt is not None:
    value = system_prompt.strip()
    if value:
      settings["system_prompt"] = value
    else:
      settings.pop("system_prompt", None)
  if model_choice is not None:
    settings.pop("model_installation", None)
    settings.update(model_choice)
  if effort is not None:
    settings["effort"] = effort
  # report_date is already ISO-validated by AppChatCreate; chat.py reads it
  # on the first turn to inject the brief this chat is about. report_kind is
  # a free-form tag (e.g. "reflection") that travels alongside it.
  if report_date is not None:
    value = report_date.strip()
    if value:
      settings["report_date"] = value
    else:
      settings.pop("report_date", None)
  if report_kind is not None:
    value = report_kind.strip()
    if value:
      settings["report_kind"] = value
    else:
      settings.pop("report_kind", None)
  # project_id (already slug-validated by AppChatCreate) scopes an embedded
  # app chat to ONE of the app's projects: chat.py reads it to point the
  # injected <app_context> at projects/<project_id>/ instead of the app root.
  if project_id is not None:
    value = project_id.strip()
    if value:
      settings["project_id"] = value
    else:
      settings.pop("project_id", None)
  # Scoped embedded chats let one app host multiple durable conversations
  # grouped by its own domain object, such as one chat per workout session.
  if scope is not None:
    value = scope.strip()
    if value:
      settings["chat_scope"] = value
  if scope_label is not None:
    value = scope_label.strip()
    if value:
      settings["chat_scope_label"] = value
  if archive_on_goal_complete:
    settings["archive_on_goal_complete"] = True
  if not recent_context:
    settings["recent_context"] = False
  if owner_visible is not None:
    if owner_visible:
      settings["owner_visible"] = True
    else:
      settings.pop("owner_visible", None)
  chat.agent_settings_json = settings or None
  if settings:
    flag_modified(chat, "agent_settings_json")


def _has_real_assistant_turn(chat: models.Chat) -> bool:
  return any(
    isinstance(m, dict)
    and m.get("role") == "assistant"
    and m.get("kind") != "compaction"
    for m in transcript_rows.history(chat)
  )


def _app_chat_scope_label(chat: models.Chat) -> str | None:
  value = _coerce_agent_settings(chat.agent_settings_json).get("chat_scope_label")
  return value.strip() if isinstance(value, str) and value.strip() else None


def _app_chat_sort_ts(chat: models.Chat) -> float:
  ts = chat.activity_at or chat.updated_at or chat.created_at
  if ts is None:
    return 0
  if ts.tzinfo is None:
    ts = ts.replace(tzinfo=UTC)
  return ts.timestamp()


def _app_chat_summary(chat: models.Chat, usage: dict, *, owner_waiting: bool,
                      needs_owner: bool) -> dict:
  running = is_chat_running(chat.id)
  return {
    "id": chat.id,
    "title": chat.title,
    "title_locked": bool(chat.title_locked),
    "owner_visible": bool(
      _coerce_agent_settings(chat.agent_settings_json).get("owner_visible"),
    ),
    "created_by_app_id": chat.created_by_app_id,
    "agent_access": chat.agent_access,
    "created_at": chat.created_at.isoformat() if chat.created_at else None,
    "updated_at": chat.updated_at.isoformat() if chat.updated_at else None,
    "activity_at": chat.activity_at.isoformat() if chat.activity_at else None,
    "has_messages": bool(chat.has_messages),
    # A saved owner-input card is waiting: the app can show that its chat
    # needs the owner without reading the transcript.
    # Identity lets companions replace stale status controls; it exposes no
    # card contents or answers and grants no additional card access.
    "pending_question_id": chat.pending_question_id,
    # Lifecycle: the chat waits on its owner, a muted question included, so
    # an app keeping a chat alive while it is asked never abandons it.
    "awaiting_owner": questions.owner_waiting(
      chat.pending_question_id, owner_waiting, running=running,
    ),
    # Attention: the owner is being asked now (a muted question is not).
    "needs_owner": questions.owner_waiting(
      chat.pending_question_id, needs_owner, running=running,
    ),
    # An agent turn is live now; an app shows this rather than guessing.
    "running": running,
    "provider": chat.provider or "claude",
    "scope": chat_scope(chat),
    "scope_label": _app_chat_scope_label(chat),
    "model": _coerce_agent_settings(chat.agent_settings_json).get("model"),
    "effort": _coerce_agent_settings(chat.agent_settings_json).get("effort"),
    "usage": usage,
  }


def _app_chat_started(chat: models.Chat, db: Session) -> bool:
  """Whether a scoped chat already owns a durable or live first turn."""
  goal = presented_goal(db, chat.id)
  return bool(
    chat.has_messages
    or chat.pending_question_id
    or chat.session_id
    or chat.pending_messages
    or is_chat_busy(db, chat)
    or (goal and goal.get("status") in {"active", "paused", "completed", "cannot_complete", "cancelled"})
  )


# Every column `_app_chat_summary` reads. SQLite stores the legacy transcript
# inline before most of these, so reading them from the chat row walks that
# chat's whole history; the ``ix_chats_app_list`` covering index (migration
# 0123) serves them instead. A new summary column needs a new migration that
# replaces the index under a new name (IF NOT EXISTS matches names only).
_APP_CHAT_SUMMARY_COLUMNS = (
  models.Chat.id,
  models.Chat.title,
  models.Chat.title_locked,
  models.Chat.created_by_app_id,
  models.Chat.created_at,
  models.Chat.updated_at,
  models.Chat.activity_at,
  models.Chat.has_messages,
  models.Chat.pending_question_id,
  models.Chat.provider,
  models.Chat.agent_settings_json,
  models.Chat.agent_access,
)
# Newest first, as `_app_chat_sort_ts` orders loaded chats; the id breaks ties
# so a page boundary is exact. Typed as the stored text so a page cursor
# compares the exact stored value rather than a re-formatted datetime.
_APP_CHAT_SORT_AT = func.coalesce(
  models.Chat.activity_at, models.Chat.updated_at, models.Chat.created_at,
  type_=Text,
)


@app_chat_router.get("")
def list_app_chats(
  scope: str | None = None,
  limit: int | None = Query(default=None, ge=1, le=500),
  before: str | None = Query(default=None, max_length=64),
  principal: Principal = Depends(get_principal),
  db: Session = Depends(get_db),
):
  """Lists active app-owned chats for the calling app token, newest first.

  `scope` is an app-defined grouping key for embedded UX (for example, a
  workout session id). Owner tokens stay on `/api/chats`; this endpoint is the
  app's private chat index and never returns another app's rows.

  Without `limit` the answer is the complete list. With it, the answer is one
  page; pass the last row's id as `before` for the next one, until a page is
  shorter than `limit`. `before` resolves that chat's current position, so a
  chat whose activity moves between reads may appear on two pages.
  """
  if principal.app_id is None:
    raise HTTPException(
      status_code=403,
      detail="App chats may only be listed by an app token.",
    )
  try:
    clean_scope = _clean_app_chat_text(scope, _CHAT_SCOPE_MAX, "scope")
  except ValueError as exc:
    raise HTTPException(status_code=422, detail=str(exc))
  query = db.query(*_APP_CHAT_SUMMARY_COLUMNS).filter(
    models.Chat.created_by_app_id == principal.app_id,
    models.Chat.deleted_at.is_(None),
  )
  if clean_scope is not None:
    query = query.filter(chat_scope_is(clean_scope))
  if before is not None:
    # A deleted chat still marks its place, so a page walk survives the app
    # deleting the row it last read.
    cursor = db.query(_APP_CHAT_SORT_AT, models.Chat.id).filter(
      models.Chat.id == before,
      models.Chat.created_by_app_id == principal.app_id,
    ).first()
    if cursor is None:
      raise HTTPException(status_code=422, detail="Unknown app chat cursor.")
    cursor_at, cursor_id = cursor
    # SQLite sorts undated chats last in a descending order.
    undated_after = and_(
      _APP_CHAT_SORT_AT.is_(None), models.Chat.id < cursor_id,
    )
    query = query.filter(
      or_(
        _APP_CHAT_SORT_AT < cursor_at,
        and_(_APP_CHAT_SORT_AT == cursor_at, models.Chat.id < cursor_id),
        _APP_CHAT_SORT_AT.is_(None),
      )
      if cursor_at is not None else undated_after,
    )
  query = query.order_by(_APP_CHAT_SORT_AT.desc(), models.Chat.id.desc())
  if limit is not None:
    query = query.limit(limit)
  chats = query.all()
  usage_by_chat: dict[str, dict] = {}
  if chats:
    aggregate_fields = [
      func.sum(getattr(models.ChatRun, field)).label(field)
      for field in CHAT_TOKEN_FIELDS
    ]
    rows = db.query(
      models.ChatRun.chat_id,
      func.count(models.ChatRun.id).label("runs"),
      func.sum(case(
        (models.ChatRun.usage_json.is_not(None), 1),
        else_=0,
      )).label("runs_with_usage"),
      *aggregate_fields,
    ).filter(
      models.ChatRun.chat_id.in_([chat.id for chat in chats]),
    ).group_by(models.ChatRun.chat_id).all()
    for row in rows:
      usage_by_chat[row.chat_id] = {
        "coverage": {
          "runs": int(row.runs or 0),
          "runs_with_usage": int(row.runs_with_usage or 0),
        },
        "totals": {
          field: getattr(row, field)
          for field in CHAT_TOKEN_FIELDS
        },
      }
  # The app-chat contract keeps its compact coverage shape; per-run quality
  # labels belong to the owner's /usage view.
  empty_usage = {
    "coverage": {"runs": 0, "runs_with_usage": 0},
    "totals": dict.fromkeys(CHAT_TOKEN_FIELDS),
  }
  chat_ids = [chat.id for chat in chats]
  waiting = owner_waiting_chat_ids(db, chat_ids)
  needing = needs_owner_chat_ids(db, chat_ids)
  return [
    _app_chat_summary(chat, usage_by_chat.get(chat.id, empty_usage),
                      owner_waiting=chat.id in waiting, needs_owner=chat.id in needing)
    for chat in chats
  ]


@app_chat_router.post(
  "", status_code=201, dependencies=[Depends(reject_cross_site)],
)
def create_app_chat(
  body: AppChatCreate,
  principal: Principal = Depends(get_principal),
  db: Session = Depends(get_db),
):
  """Creates a chat owned by the calling app (app-attributed contract).

  App-token-only: the new chat is stamped with `created_by_app_id =
  principal.app_id`, so only that app's token (and the owner) may send
  to it or stream it (see `get_active_chat_for_principal`). The chat is
  hidden from the owner's drawer history (`GET /api/chats` excludes
  `created_by_app_id` rows unless `include_app_chats=1`), so an app's own
  conversations don't clutter the chat list; the owner can still open one
  directly by id, and the reflection agent reads them via the opt-in. This is
  the surface that unblocks an in-iframe app's chat panel, which the default
  `/api/chats` list intentionally omits.

  Owner tokens are rejected here on purpose: the owner's create path is
  `POST /api/chats`, which leaves `created_by_app_id` NULL. Allowing the
  owner through this endpoint would just produce an unattributed chat by
  a second route — needless ambiguity. One path per actor.
  """
  if principal.app_id is None:
    raise HTTPException(
      status_code=403,
      detail="Use POST /api/chats for owner-created chats.",
    )
  chat = _add_app_chat(body, principal.app_id, db)
  db.commit()
  db.refresh(chat)
  return {
    "id": chat.id,
    "title": chat.title,
    "created_by_app_id": chat.created_by_app_id,
    # Echoed so an app can confirm the limit holds before sending a turn: a
    # Möbius without per-chat access ignores the field and omits this.
    "agent_access": chat.agent_access,
  }


def _app_chat_access(requested: dict | None, app_id: int, db: Session) -> dict | None:
  """Validate a requested narrower access for one app chat.

  An app may only narrow: the access must be within the role the owner
  accepted for the app, so a chat can never reach more than its app does.
  """
  if requested is None:
    return None
  from app.agent_roles import AgentRole, normalize_chat_access, role_from_contract
  try:
    access = normalize_chat_access(requested)
  except ValueError as exc:
    raise HTTPException(status_code=422, detail=str(exc)) from exc
  app_role = role_from_contract(
    getattr(db.get(models.App, app_id), "capability_contract", None)
  )
  if "scope" not in access:
    # The app's own access with only some of its connections: an Admin app's,
    # naming only connections it declares.
    declared = (
      set(app_role.connections) | set(app_role.optional_connections)
      if app_role is not None and not app_role.confined else set()
    )
    if not set(access["connections"]) <= declared:
      raise HTTPException(
        status_code=422,
        detail="agent_access can name only connections this app declares.",
      )
    return access
  wanted = AgentRole(access["scope"], tuple(access["allow_tools"]), "")
  if app_role is not None and not app_role.covers(wanted):
    raise HTTPException(
      status_code=422,
      detail="agent_access can only narrow this app's own agent access.",
    )
  return access


def _add_app_chat(
  body: AppChatCreate, app_id: int, db: Session,
) -> models.Chat:
  """Add one app-attributed chat to the session; the caller commits it."""
  import uuid

  owner = db.query(models.Owner).first()
  data_dir = get_settings().data_dir
  # An app that names neither provider nor model is unattended/automatic work:
  # resolve the provider from the owner's background-agents list, walked to the
  # first entry that is connected and within usage quota, instead of the
  # interactive last-used default (which can be a provider the owner has since
  # exhausted). An explicit provider or model from the app still wins.
  background_choice = None
  if not body.provider and not body.model:
    from app import background_agents
    background_choice = background_agents.resolve_background_chat_choice(
      data_dir, db,
    )
    provider = background_choice["provider"]
  elif body.provider:
    provider = body.provider
  else:
    # A model id both a provider and an app declare resolves to the owner's
    # current provider when that provider owns it.
    default_provider = providers.owner_default_provider(
      data_dir, owner.provider if owner else None,
    )
    provider = providers.provider_of_model(
      body.model, preferred=default_provider,
    ) or default_provider
  if provider not in providers.PROVIDERS:
    raise HTTPException(status_code=422, detail=f"unknown provider: {provider}")
  from app.agent_roles import ROOM_PROVIDERS, chat_access_role
  agent_access = _app_chat_access(body.agent_access, app_id, db)
  if (
    provider not in ROOM_PROVIDERS
    and chat_access_role(db.get(models.App, app_id), agent_access)
  ):
    raise HTTPException(
      status_code=422,
      detail="This app's agents run confined, on Claude, Codex or Möbius models.",
    )
  if body.model and providers._model_belongs_to_other_provider(
    body.model, provider,
  ):
    raise HTTPException(
      status_code=422,
      detail="The selected model does not belong to that provider.",
    )

  try:
    agent_settings = (
      background_choice["agent_settings"]
      if background_choice is not None
      else providers.snapshot_chat_agent_settings(
        data_dir,
        provider,
        model=body.model,
        effort=body.effort,
        fallback_model=providers.default_model(provider),
      )
    )
  except ValueError as exc:
    raise HTTPException(status_code=422, detail=str(exc)) from exc
  if agent_settings is None:
    raise HTTPException(
      status_code=422,
      detail="The selected model is unavailable. Refresh models and choose a current model.",
    )
  chat = chat_writer.create_chat(
    id=str(uuid.uuid4()),
    title=body.title or "New chat",
    # An app that names its chat chose that name deliberately, like an owner
    # rename: neither the first message nor a generated name replaces it.
    title_locked=bool(body.title),
    messages=[],
    provider=provider,
    agent_settings_json=agent_settings,
    created_by_app_id=app_id,
    agent_access=agent_access,
  )
  _merge_app_chat_settings(
    chat,
    system_prompt=body.system_prompt,
    effort=agent_settings.get("effort") if agent_settings else body.effort,
    report_date=body.report_date,
    report_kind=body.report_kind,
    project_id=body.project_id,
    scope=body.scope,
    scope_label=body.scope_label,
    owner_visible=body.owner_visible,
    recent_context=body.recent_context,
    archive_on_goal_complete=body.archive_on_goal_complete,
  )
  db.add(chat)
  return chat


def _scoped_start_lock(app_id: int, scope: str):
  """The one lock that orders an app scope's admission and cancellation."""
  from app import chat_queue
  return chat_queue.get_transition_lock(f"app-scope:{app_id}:{scope}")


def _resolve_scoped_start(
  db: Session, app_id: int, scope: str,
) -> tuple[str, models.AppChatScopeStart | None, models.Chat | None]:
  """Resolve one app scope's durable first-start identity, committing what it
  learns; the caller holds ``_scoped_start_lock``.

  Returns ``(state, binding, chat)``. ``absent`` means the scope has no chat;
  ``cancelled`` means the app fenced it; ``pending`` means its live chat has
  no admitted first turn yet; ``started`` means it has one.

  ``started`` rests on the binding's durable ``admitted_at``, which the chat
  writer commits together with the turn it accepts for the bound chat
  (``app_chat_scopes``), so it survives the owner's Stop or queue removal.
  The owner deleting the bound chat (only the owner deletes chats) releases
  the scope: the binding is dropped and the scope resolves like one that
  never started, so the next start creates a fresh chat. A live chat already
  carrying the scope without a binding (created by an earlier release or
  grouped through ``POST /api/app-chats``) is bound on first sight as the
  newest such chat, as the previous lookup chose. Its chat contents are the
  only evidence of a turn admitted before it was bound, so when they show one
  it is recorded at once.
  """
  binding = db.get(models.AppChatScopeStart, (app_id, scope))
  if binding is not None and binding.cancelled_at is not None:
    return "cancelled", binding, None
  if binding is not None:
    chat = db.query(models.Chat).filter(
      models.Chat.id == binding.chat_id,
      models.Chat.created_by_app_id == app_id,
      models.Chat.deleted_at.is_(None),
    ).first()
    if chat is None:
      db.delete(binding)
      db.commit()
      binding = None
  if binding is None:
    matches = db.query(models.Chat).filter(
      models.Chat.created_by_app_id == app_id,
      models.Chat.deleted_at.is_(None),
      chat_scope_is(scope),
    ).all()
    if not matches:
      return "absent", None, None
    chat = max(matches, key=_app_chat_sort_ts)
    binding = models.AppChatScopeStart(app_id=app_id, scope=scope, chat_id=chat.id)
    db.add(binding)
    db.commit()
  if binding.admitted_at is None:
    if not _app_chat_started(chat, db):
      return "pending", binding, chat
    binding.admitted_at = now_naive_utc()
    db.commit()
  return "started", binding, chat


def _require_same_access(
  chat: models.Chat, requested: dict | None, app_id: int, db: Session,
) -> None:
  """A reused scope keeps the access its chat was created with, so a start
  asking for different access is refused rather than silently answered by a
  chat that reaches more (or less) than the app asked for.

  The same access is compared before it is checked against the app's current
  role: an app narrowed since the chat was created can still reuse its scope,
  because every run is intersected with the app's current role anyway."""
  from app.agent_roles import normalize_chat_access
  try:
    same = chat.agent_access == (
      None if requested is None else normalize_chat_access(requested)
    )
  except ValueError:
    same = False
  if same:
    return
  if chat.agent_access != _app_chat_access(requested, app_id, db):
    raise HTTPException(status_code=409, detail={
      "code": "access_mismatch",
      "chat_id": chat.id,
      "message": "This scope's chat was started with different agent access; "
                 "use a new scope for the new access.",
    })


def _scoped_start_reply(chat_id: str, outcome: str, agent_access: dict | None) -> dict:
  return {
    "chat_id": chat_id,
    "outcome": outcome,
    "response": None,
    "agent_access": agent_access,
  }


def _scope_cancelled(chat_id: str | None) -> HTTPException:
  return HTTPException(status_code=409, detail={
    "code": "scope_cancelled",
    "chat_id": chat_id,
    "message": "This scoped job was cancelled, so its first turn is never admitted.",
  })


@app_chat_router.post(
  "/start", dependencies=[Depends(reject_cross_site)],
)
async def start_scoped_app_chat(
  body: AppChatStart,
  principal: Principal = Depends(get_principal),
  db: Session = Depends(get_db),
):
  """Atomically create-or-reuse one app-owned scoped first turn.

  Scope is the idempotency identity while its chat exists, recorded in
  ``AppChatScopeStart``. The lock covers lookup, allocation, and first-send
  admission so two panes cannot both observe an absent conversation. A bound
  empty chat is retried in place; a chat that already owns a durable/live turn
  is returned without submitting the prompt again, as is a retry whose own
  writer command lost to an earlier, timed-out request's. A scope the app
  cancelled answers 409 ``scope_cancelled`` and never admits a turn. Deleting
  the scope's chat releases the scope (``_resolve_scoped_start``).
  """
  if principal.app_id is None:
    raise HTTPException(
      status_code=403,
      detail="Scoped app handoffs may only be started by an app token.",
    )
  if not body.scope:
    raise HTTPException(status_code=422, detail="scope is required")

  from app.routes.chats_stream import send_message

  app_id = principal.app_id
  chat_id: str | None = None
  # Echoed like POST /api/app-chats, so the app can see the limit its chat
  # runs under; an older Möbius omits it (and ignores agent_access).
  agent_access: dict | None = None
  outcome = "failed"
  failure: str | None = None
  started_at = time.monotonic()
  try:
    async with _scoped_start_lock(app_id, body.scope):
      # A concurrent request may have committed while this request waited.
      db.rollback()
      state, binding, chat = _resolve_scoped_start(db, app_id, body.scope)
      if binding is not None:
        chat_id = binding.chat_id
      if state == "cancelled":
        outcome = state
        failure = "scope_cancelled"
        raise _scope_cancelled(chat_id)
      if state in ("started", "pending"):
        _require_same_access(chat, body.agent_access, app_id, db)
        agent_access = chat.agent_access
      if state == "started":
        outcome = "reused"
        return _scoped_start_reply(chat_id, outcome, agent_access)
      if state == "absent":
        # The chat and its scope binding commit together, so no admitted chat
        # can exist without the identity that keeps it the scope's only one.
        chat = _add_app_chat(
          AppChatCreate(**body.model_dump(exclude={
            "content", "cid", "timezone", "viewport",
          })),
          app_id,
          db,
        )
        chat_id = chat.id
        agent_access = chat.agent_access
        db.add(models.AppChatScopeStart(
          app_id=app_id, scope=body.scope, chat_id=chat_id,
        ))
        db.commit()

      first_turn = schemas.SendMessage(
        content=body.content,
        cid=body.cid,
        timezone=body.timezone,
        viewport=body.viewport,
      )
      # This request may time out and release the scope lock while the writer
      # still holds its command, so the writer itself refuses the acceptance
      # if a cancel committed first or another command already admitted one.
      first_turn._scoped_start = (app_id, body.scope)
      response = await send_message(first_turn, chat_id, principal, db)
      status_code = getattr(response, "status_code", 202)
      if status_code >= 400:
        failure = "first_turn_rejected"
        raise HTTPException(
          status_code=502,
          detail={
            "code": failure,
            "chat_id": chat_id,
            "message": "The conversation exists, but its first turn was not accepted.",
          },
        )
      outcome = "started"
      return _scoped_start_reply(chat_id, outcome, agent_access)
  except HTTPException:
    failure = failure or "request_rejected"
    raise
  except ScopedStartRefused as refused:
    if refused.admitted:
      # An earlier /start command for this scope, still queued when its
      # request timed out, admitted the first turn before this retry's did.
      outcome = "reused"
      return _scoped_start_reply(chat_id, outcome, agent_access)
    outcome = "cancelled"
    failure = "scope_cancelled"
    raise _scope_cancelled(chat_id)
  except Exception:
    failure = "start_error"
    log.exception(
      "app chat handoff failed app_id=%s scope=%s chat_id=%s",
      app_id, body.scope, chat_id,
    )
    raise HTTPException(
      status_code=503,
      detail={
        "code": failure,
        "chat_id": chat_id,
        "message": "The app-owned conversation could not be started.",
      },
    )
  finally:
    fields = {
      "app_id": app_id,
      "scope": body.scope,
      "outcome": outcome,
      "duration_ms": max(0, round((time.monotonic() - started_at) * 1000)),
    }
    if chat_id:
      fields["chat_id"] = chat_id
    if failure:
      fields["failure"] = failure
    activity.log_event("app_chat_handoff", **fields)


def _fence_scoped_start(db: Session, app_id: int, scope: str) -> bool:
  """Cancel a scope only while no first turn is admitted; the caller holds
  ``_scoped_start_lock``.

  Only start and cancel create bindings, both under that lock. The chat
  writer stamps admission without it, so fencing an existing binding is a
  compare-and-set rather than a write of what was read: a turn accepted
  between classification and this commit keeps the scope started.
  """
  if db.get(models.AppChatScopeStart, (app_id, scope)) is None:
    db.add(models.AppChatScopeStart(
      app_id=app_id, scope=scope, cancelled_at=now_naive_utc(),
    ))
    db.commit()
    return True
  fenced = db.query(models.AppChatScopeStart).filter(
    models.AppChatScopeStart.app_id == app_id,
    models.AppChatScopeStart.scope == scope,
    models.AppChatScopeStart.admitted_at.is_(None),
    models.AppChatScopeStart.cancelled_at.is_(None),
  ).update({"cancelled_at": now_naive_utc()}, synchronize_session=False)
  db.commit()
  db.expire_all()
  return fenced == 1


class AppChatStartCancel(BaseModel):
  scope: AppChatScope = None


@app_chat_router.post(
  "/start/cancel", dependencies=[Depends(reject_cross_site)],
)
async def cancel_scoped_app_chat_start(
  body: AppChatStartCancel,
  principal: Principal = Depends(get_principal),
  db: Session = Depends(get_db),
):
  """Fence one exact scope so no later start can admit its first turn.

  This is the app's durable answer to an owner Cancel issued before the app
  knows whether its start reached Möbius. It shares admission's lock, so its
  outcome is definitive and a delayed or replayed start can never overtake it:
  ``cancelled`` means no scoped first turn will be admitted any more;
  ``started`` returns the chat whose turn already was, because cancellation
  never stops work (that remains the owner's Stop). Deleting the chat already
  stopped its work and released the scope, so such a scope is fenced as
  ``cancelled`` too. Repeating the call is safe and never un-fences.
  """
  if principal.app_id is None:
    raise HTTPException(
      status_code=403,
      detail="Scoped app handoffs may only be cancelled by an app token.",
    )
  if not body.scope:
    raise HTTPException(status_code=422, detail="scope is required")
  app_id = principal.app_id
  async with _scoped_start_lock(app_id, body.scope):
    db.rollback()
    state = _resolve_scoped_start(db, app_id, body.scope)[0]
    while state in ("absent", "pending"):
      # A failed fence means the scope changed after that read: the chat
      # writer admitted a turn, or the owner deleted the chat and released
      # the scope. Re-read it; a released scope is fenced on the next pass.
      state = (
        "cancelled" if _fence_scoped_start(db, app_id, body.scope)
        else _resolve_scoped_start(db, app_id, body.scope)[0]
      )
    chat_id = db.get(models.AppChatScopeStart, (app_id, body.scope)).chat_id
  fields = {"app_id": app_id, "scope": body.scope, "outcome": f"cancel_{state}"}
  if chat_id:
    fields["chat_id"] = chat_id
  activity.log_event("app_chat_handoff", **fields)
  return {"scope": body.scope, "outcome": state, "chat_id": chat_id}


@app_chat_router.patch(
  "/{chat_id}", dependencies=[Depends(reject_cross_site)],
)
async def patch_app_chat(
  chat_id: str,
  body: AppChatPatch,
  principal: Principal = Depends(get_principal),
  db: Session = Depends(get_db),
):
  """Updates runtime metadata for a chat owned by the calling app.

  A nonblank title locks the chosen name; owner_visible controls drawer
  visibility without changing app ownership. Null fields leave state unchanged.

  An embedded app may configure its custom base prompt while the chat is still
  empty. Once the first turn starts, the complete platform + installed-app prompt
  is immutable for that chat; changing it requires a new chat.
  """
  if principal.app_id is None:
    raise HTTPException(
      status_code=403,
      detail="App chat metadata may only be changed by an app token.",
    )
  from app.chat_queue import get_transition_lock

  async with get_transition_lock(chat_id):
    chat = get_active_chat_for_principal(db, chat_id, principal)
    previous_title = chat.title
    previously_visible = visible_in_owner_drawer(chat)
    if body.system_prompt is not None:
      if (
        chat.system_prompt_snapshot_id
        or chat.has_messages
        or chat.pending_messages
        or chat.session_id
        or has_nonterminal_run(db, chat_id)
      ):
        raise HTTPException(
          status_code=409,
          detail=(
            "Cannot change a system prompt after a chat has started. "
            "Create a new app chat instead."
          ),
        )
    target_provider = body.provider or chat.provider or "claude"
    if body.model is not None and not body.model.strip():
      raise HTTPException(
        status_code=422,
        detail="A chat must always keep an explicitly selected model.",
      )
    if (
      body.model
      and providers._model_belongs_to_other_provider(body.model, target_provider)
    ):
      raise HTTPException(
        status_code=422,
        detail="The selected model does not belong to that provider.",
      )
    model_choice = None
    if body.model:
      model_choice = {"model": body.model.strip()}
      if installation := providers.model_installation(target_provider):
        model_choice["model_installation"] = installation
    if body.provider is not None:
      if body.provider not in providers.PROVIDERS:
        raise HTTPException(
          status_code=422, detail=f"unknown provider: {body.provider}"
        )
      if chat.provider != body.provider:
        # This app-owned setup endpoint is distinct from the owner picker:
        # the creating app may still correct an empty chat's provider before
        # its first turn. Once work starts, the lifecycle gate below pins it.
        if (
          chat.has_messages
          or chat.session_id
          or chat.pending_messages
          or is_chat_busy(db, chat)
        ):
          raise HTTPException(
            status_code=409,
            detail=(
              "Cannot switch provider for an app chat after it has started. "
              "Create a new app chat instead."
            ),
          )
        selection = providers.snapshot_chat_agent_settings(
          get_settings().data_dir,
          body.provider,
          model=body.model,
          fallback_model=providers.default_model(body.provider),
        )
        if selection is None:
          raise HTTPException(
            status_code=422,
            detail="Switching provider requires an explicitly selected model.",
          )
        model_choice = {k: selection[k] for k in ("model", "model_installation") if k in selection}
        chat.provider = body.provider
        chat.session_id = None
    if (
      (body.scope or "").strip() not in ("", chat_scope(chat))
      and db.query(models.AppChatScopeStart.chat_id).filter(
        models.AppChatScopeStart.chat_id == chat.id,
      ).first() is not None
    ):
      # A `/start` binding names this chat as its scope's one job; moving the
      # chat to another scope would let that scope bind it a second time.
      raise HTTPException(
        status_code=409,
        detail="Cannot change the scope of a chat started for a scoped job.",
      )
    if body.title is not None:
      # An explicit app rename has the same title lock as an app-named chat.
      chat.title = body.title
      chat.title_locked = True
    _merge_app_chat_settings(
      chat,
      system_prompt=body.system_prompt,
      model_choice=model_choice,
      effort=body.effort,
      scope=body.scope,
      scope_label=body.scope_label,
      owner_visible=body.owner_visible,
    )
    chat.updated_at = datetime.now(UTC)
    db.commit()
    db.refresh(chat)
    # Publish only committed presentation changes, never inferred run/card state.
    if chat.title != previous_title:
      get_system_broadcast().publish(renamed_event(chat))
    if visible_in_owner_drawer(chat) != previously_visible:
      get_system_broadcast().publish({
        "type": "chat_visibility_changed", "chatId": str(chat.id),
      })
    return {
      "ok": True,
      "id": chat.id,
      "provider": chat.provider or "claude",
      "agent_settings_json": _coerce_agent_settings(chat.agent_settings_json) or None,
    }


class QuestionAnswers(BaseModel):
  answers: dict
  # Optional identity of the question being answered (the runner-
  # published PendingQuestion id). When supplied, the matching block is
  # located by this exact id rather than "the latest question block" —
  # fixing the wrong-block bug when two questions are open. Optional so
  # older clients keep working via the latest-question fallback.
  question_id: str | None = None


@router.post(
  "/{chat_id}/question-answers",
  dependencies=[Depends(reject_cross_site)],
)
async def save_question_answers(
  chat_id: str,
  body: QuestionAnswers,
  principal: Principal = Depends(get_chat_view_principal),
  db: Session = Depends(get_db),
):
  """Saves the user's answers into the question block being answered.

  Legacy path (no live SDK turn waiting): routes the merge through the
  writer actor's `AnswerQuestion` with NO run_token — a tokenless answer
  broad-fences EVERY pending streaming snapshot for the chat (the
  exact-key fence can't reach a snapshot under the live streaming token),
  so a stale snapshot can't clobber the answer after it commits. Prefers
  an exact `question_id` match when supplied (precise routing with two
  open questions); falls back to the LAST assistant message's last
  question block when absent (unchanged behaviour). The actor raises when
  no matching block exists, which maps to the route's 404 contract.
  """
  from app.chat_writer import AnswerQuestion, await_ack, get_writer

  require_chat_embed_operation(principal, "chat:send")
  chat = get_active_chat_for_principal(db, chat_id, principal)
  # The card named and the one waiting: an answer may name no card.
  named, waiting = questions.saved_question(chat, body.question_id), questions.get(chat_id)
  connector_confirmations.refuse_answer(chat, principal, (named or {}).get("questions"))
  connector_confirmations.refuse_answer(chat, principal, waiting and waiting.questions)
  if not is_owner_input_principal(principal):
    if not body.question_id:
      raise HTTPException(
        status_code=409,
        detail="Agent card answers require an exact question_id.",
      )
    exact_card = questions.saved_question(chat, body.question_id)
    if exact_card is None:
      raise HTTPException(
        status_code=410,
        detail="The question is no longer accepting answers.",
      )
    if questions.is_secure_question(chat, body.question_id):
      raise HTTPException(409, detail="Use the secure input card to respond.")
    if "answers" in exact_card:
      if exact_card["answers"] == body.answers:
        return {"ok": True}
      raise HTTPException(
        status_code=409,
        detail="This question already has a different answer.",
      )
    if not questions.accepts_saved_answer(chat, body.question_id):
      raise HTTPException(
        status_code=410,
        detail="The question is no longer accepting answers.",
      )
    try:
      questions.validate_saved_answer(exact_card, body.answers, None)
    except questions.AnswerConflict as exc:
      raise HTTPException(status_code=409, detail=str(exc)) from exc
  if questions.is_secure_question(chat, body.question_id):
    raise HTTPException(409, detail="Use the secure input card to respond.")
  from app import chat_queue
  async with chat_queue.get_lock(chat_id):
    ack = get_writer().submit(
      AnswerQuestion(
        chat_id=chat_id,
        run_token="",  # tokenless → broad-fence by chat
        question_id=body.question_id,
        answers=body.answers,
        legacy_save_only=True,
        require_exact_card=not is_owner_input_principal(principal),
      )
    )
    try:
      await await_ack(ack)
    except questions.AnswerConflict as exc:
      raise HTTPException(409, detail=str(exc)) from exc
    except Exception:
      # No matching question block (or the write dropped). Preserve the
      # route's 404 contract — the client treats it as "the question card
      # is no longer addressable".
      raise HTTPException(status_code=404, detail="No question block found.")
  return {"ok": True}
