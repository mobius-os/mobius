"""Routes for agent message sending and SSE streaming."""

import asyncio
import hashlib
import json
import logging
import time
import uuid
from contextlib import nullcontext

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from fastapi.responses import JSONResponse, StreamingResponse
from starlette.background import BackgroundTask
from starlette.responses import Response
from sqlalchemy.orm import Session, object_session

from app import transcript_rows
from app import activity, chat_archive, models, questions, schemas
from app.broadcast import create_broadcast, get_broadcast, get_system_broadcast
from app.chat_turn_tasks import spawn_chat_turn
from app.chat_event_sink import active_sink_stream_snapshot
from app.chat import (
  _future_auto_resuming_limit_park_for_chat,
  _schedule_continuation,
  discard_starting,
  is_chat_running,
  is_draining,
  mark_starting,
  run_chat,
)
from app import chat_queue
from app.settled import run_settled
from app.chat_writer import (
  AnswerQuestion,
  AppendPending,
  AppendRestartFeedback,
  CancelPending,
  StartTurn,
  StartTurnBlockedByPendingQuestion,
  StartTurnRecoveryChanged,
  UpdatePending,
  alloc_run_token,
  await_ack,
  cid_of,
  ensure_user_cid,
  get_writer,
  PressRestartRequest,
  MuteOwnerRequests,
  RestartCardActionConflict,
  ResolvePlatformRestartCard,
  RestartCardStateChanged,
)
from app.app_chat_scopes import ScopedStartRefused
from app.continuations import has_runnable_pending
from app.delegations import (
  followup_locks,
  followup_refusal,
  helper_titles,
  owner_message_for_helper,
)
from app.chat_steering import (
  has_live_steerable_turn,
  steer_into_active_turn,
)
from app.chat_visibility import coerce_agent_settings
from app.providers import (
  PROVIDERS,
  _fetch_model_entries,
  _load_agent_settings,
  effective_agent_settings,
  owner_default_provider,
  provider_of_model,
)
from app.config import get_settings
from app.database import get_db
from app.memory_observability import record_memory_checkpoint_once
from app.goal_commands import goal_clear_requested
from app import connector_confirmations
from app.owner_input import publish_owner_input_changed
from app.upload_lifecycle import attachment_names, is_draft, sweep_expired_uploads, upload_file
from app.deps import (
  Principal, get_chat_view_principal, get_owner_or_chat_embed_principal,
  get_current_owner, reject_cross_site,
  chat_embed_session_is_active, require_chat_embed_operation,
  is_owner_input_principal, require_nondelegated_owner_control,
  revocable_browser_stream,
)
from app.resource_access import (
  get_active_chat_for_principal, get_active_chat_or_404,
  require_active_chat_access,
)

router = APIRouter(prefix="/api/chats", tags=["chats"])

log = logging.getLogger(__name__)


async def start_queued_owner_continuation(
  chat_id: str, db: Session, *, owner_send: bool = False, restore_archived: bool = False,
) -> dict | None:
  """Start an already-committed owner response through the ordinary queue.

  Caller holds the queue lock (saved input also holds the transition gate).
  A still-finishing publishing turn
  owns its terminal drain; otherwise this is the one immediate admission path
  shared by saved questions, sealed consumer outcomes and the owner's empty
  send (`owner_send`, which releases the held queue in the starting commit).
  """
  if is_chat_running(chat_id):
    return None
  chat = db.get(models.Chat, chat_id)
  db.refresh(chat)
  if not await _model_available_for_queued_start(chat):
    raise _model_selection_required_conflict()
  if not mark_starting(chat_id):
    raise HTTPException(409, detail="The chat is starting another turn; please try again.")
  try:
    drain_token = alloc_run_token()
    messages, next_user, session_id = await chat_queue.promote_pending_messages_locked(
      db, chat_id, drain_token,
      owner_send=owner_send, restore_archived=restore_archived,
    )
    if not next_user:
      if owner_send:
        # Nothing was held or runnable any more: the empty send's caller
        # settles that without an error (`_send_queue`).
        discard_starting(chat_id)
        return None
      raise HTTPException(503, detail="Could not resume the question; please try again.")
    get_system_broadcast().publish({"type": "chat_run_started", "chatId": chat_id})
    _schedule_continuation(
      chat_id=chat_id, messages=messages, session_id=session_id,
      provider_id=chat.provider, next_user=next_user, run_token=drain_token,
    )
    return next_user
  except Exception:
    discard_starting(chat_id)
    raise


def _input_must_queue(db: Session, chat_id: str, *, waits_for_park: bool) -> bool:
  """Whether new input must join the queue behind work that already owns the
  chat, whether or not a turn is running.

  - A restart drain: no turn may start until the restart (design §2.2). The
    input self-heals on the owner's next action after it. Steers queue too: a
    steer into a dying runner could start provider work mid-shutdown.
  - An approved typed restart wait (unfinished work A): later input B is
    durable but cannot be promoted until the ready-boot continuation owns A.
  - A provider-limit park that resumes by itself, when the caller says this
    input waits for it (`waits_for_park`): the input waits for the resumed
    turn rather than spending a new attempt or disabling the automatic
    recovery.

  The typed send and the owner's empty send (`_send_queue`) share this one
  admission rule.
  """
  from app.platform_restart import activation_barrier_wait_id
  return (
    is_draining()
    or activation_barrier_wait_id(db, chat_id) is not None
    or (
      waits_for_park
      and _future_auto_resuming_limit_park_for_chat(db, chat_id) is not None
    )
  )


async def _send_queue(
  chat_id: str, db: Session, principal: Principal, restore_archived: bool,
):
  """The owner's empty send: release the queue a Stop held.

  The held rows rejoin the ordinary queue as owner input of this moment, so
  they take exactly the admission a typed owner message would: while other
  work owns the chat (a running turn, or `_input_must_queue`) they rejoin
  the queue and drain after it (`ReleaseHeld`); otherwise they start now as
  the same turn the queue would drain into, released in the commit that
  starts it, so a refused start leaves them held. When nothing is held any
  more (another device already sent or cancelled them) the send has nothing
  left to do and says so, rather than failing. A shared browser guest cannot
  send the owner's queue: it would run as the owner's work, outside the
  guest's revocable grant.
  """
  if not is_owner_input_principal(principal) or principal.browser is not None:
    raise HTTPException(403, detail="Only the owner can send queued messages.")
  # The held rows are the owner's own, never stamped as app work, so waiting
  # behind an auto-resuming park keeps its recovery for every viewer.
  if not (is_chat_running(chat_id) or _input_must_queue(db, chat_id, waits_for_park=True)):
    try:
      started = await start_queued_owner_continuation(
        chat_id, db, owner_send=True, restore_archived=restore_archived,
      )
    except chat_queue.PendingAdmissionBlocksPromotion as exc:
      if exc.reason != "activation":
        raise _pending_question_open_conflict() from exc
      started = None  # An activation armed meanwhile: wait behind it.
    if started:
      return JSONResponse(status_code=202, content={"status": "started", "message": started})
  from app.chat_writer import ReleaseHeld
  released = await await_ack(get_writer().submit(ReleaseHeld(
    chat_id=chat_id, restore_archived=restore_archived,
  )))
  if not released["released"]:
    return JSONResponse(status_code=200, content={
      "status": "duplicate", "running": is_chat_running(chat_id),
    })
  return JSONResponse(status_code=202, content={
    "status": "queued", "running": is_chat_running(chat_id),
  })


def _managing_delegation(db: Session, chat_id: str) -> models.Delegation | None:
  """The delegation that owns this chat, if any.

  Keep the send gate beside the route that enforces it. Delegation policy
  loading is intentionally a separate concern and may evolve independently;
  this guard only needs the durable ownership row already available through
  the request session. The chat detail reads the same row, so a helper's
  recovery card and its send refusal can never disagree about ownership.
  """
  return db.query(models.Delegation).filter(
    models.Delegation.child_chat_id == chat_id,
  ).limit(1).first()


def _delegation_manages_chat(db: Session, chat_id: str) -> str | None:
  """The parent chat whose delegation owns this chat's send lifecycle, if any."""
  row = _managing_delegation(db, chat_id)
  return row.parent_chat_id if row is not None else None


def _owner_chat_above(db: Session, chat_id: str, parent_chat_id: str) -> str | None:
  """The nearest live chat above a helper that accepts owner messages.

  A nested helper's parent is itself a helper chat, which only takes an
  owner message its helper can admit, so walk the delegation rows up to the
  first chat no delegation owns.
  A cycle or a deleted chat yields None: there is nowhere useful to link.
  """
  seen = {chat_id}
  while parent_chat_id not in seen:
    seen.add(parent_chat_id)
    above = _delegation_manages_chat(db, parent_chat_id)
    if above is None:
      live = db.query(models.Chat.id).filter(
        models.Chat.id == parent_chat_id,
        models.Chat.deleted_at.is_(None),
      ).first()
      return parent_chat_id if live is not None else None
    parent_chat_id = above
  return None


def helper_chat_ref(db: Session, chat_id: str) -> dict | None:
  """A helper chat's delegation and the nearest chat the owner can write in.

  Recovery retries that exact delegation; every other action belongs to the
  parent, which the card links exactly as the send refusal does.
  """
  row = _managing_delegation(db, chat_id)
  if row is None:
    return None
  return {
    "delegation": row,
    "delegation_id": row.id,
    "parent_chat_id": _owner_chat_above(db, chat_id, row.parent_chat_id),
  }


# What the owner reads when a helper cannot take their message now. Any reason
# but the helper's own state means its parent could not own a new result.
_OWNER_HELPER_REFUSALS = {
  "helper_stopped": "This helper was stopped. Ask its parent chat to start a new one.",
  "helper_cannot_resume": "This helper can't continue. Ask its parent chat to start a new one.",
  "parent_helper_stopped": (
    "The helper that started this one was stopped. Resume that helper's chat "
    "first, then message this one."
  ),
  "helper_awaiting_parent": (
    "This helper is waiting for its parent chat to answer a question. "
    "Message it once that is answered, or stop it."
  ),
  "followup_owner_unavailable": (
    "This helper's original work has ended, so a new result would have "
    "nowhere to go. Ask its parent chat to start a new helper."
  ),
}


def _delegation_managed_conflict(
  db: Session, chat_id: str, parent_chat_id: str, reason: str | None = None,
) -> HTTPException:
  # Agents, apps and guests message a helper through its parent
  # (message_agent), and the owner does too when the helper cannot take a
  # direct message now (``reason``, from followup_refusal). The refusal names
  # that route and, when it can, links the chat where the owner can write.
  detail = {
    "code": "delegation_managed",
    "message": "This is a helper's chat. Message it from its parent chat.",
  }
  if reason is not None:
    if reason not in _OWNER_HELPER_REFUSALS:
      reason = "followup_owner_unavailable"
    detail.update(reason=reason, message=_OWNER_HELPER_REFUSALS[reason])
  owner_chat_id = _owner_chat_above(db, chat_id, parent_chat_id)
  if owner_chat_id is not None:
    detail["parent_chat_id"] = owner_chat_id
  return HTTPException(status_code=409, detail=detail)


def owner_may_message_helper(principal: Principal) -> bool:
  """Only the installation owner's own browser input messages a helper directly.

  Agent run tokens, delegated bearers, apps, chat embeds and shared-browser
  guests keep the ``delegation_managed`` refusal: their messages reach a
  helper through its parent (message_agent) or not at all.
  """
  return (
    principal.scope == "owner" and principal.browser is None
    and is_owner_input_principal(principal)
  )


def _core_helper_row(db: Session, chat_id: str) -> models.Delegation | None:
  """The core helper whose chat this is; an app's helper stays the app's."""
  return db.query(models.Delegation).filter(
    models.Delegation.child_chat_id == chat_id,
    models.Delegation.app_id.is_(None),
    models.Delegation.source_work_id.is_(None),
  ).first()


async def send_owner_message_to_helper(
  db: Session,
  row: models.Delegation,
  body: schemas.SendMessage,
  principal: Principal,
) -> JSONResponse:
  """Deliver an owner message into a helper's own chat, then tell its parent.

  The message is an ordinary owner send into the child chat: a running
  helper takes it as a steer into its current turn or queues it for its next
  turn, and a settled one starts a follow-up turn. This holds the Goal
  owner's and the parent's transition locks (``followup_locks``); the send
  takes the helper chat's own and judges the message under all three
  (``_refuse_owner_helper_send``). A refused message saves nothing.
  """
  body._helper_owner_message = True
  # The parent's note is keyed on the message's own identity, so a retried
  # send never posts a second note.
  body.cid = body.cid or f"owner-{uuid.uuid4().hex}"
  note_send_id = "owner-" + hashlib.sha256(body.cid.encode("utf-8")).hexdigest()[:40]
  child_chat_id, parent_chat_id = row.child_chat_id, row.parent_chat_id
  async with followup_locks(db, row, helper=False):
    response = await _send_message_impl(
      body, child_chat_id, principal, db, restore_archived=False,
    )
    try:
      status = json.loads(bytes(response.body)).get("status")
    except (AttributeError, TypeError, ValueError):
      status = None
    if status in ("queued", "started"):
      # The writer accepted a message that becomes a new helper run, so its
      # result is the parent's to receive on its wake path, like
      # message_agent's follow-up. A steer leaves the running turn's routing
      # as it was. Nothing can run the message before this commits. A steer
      # the turn accepted but ended before consuming becomes a new turn with
      # the flag unchanged, so a parent that claimed the result inline is not
      # woken for that turn.
      db.rollback()
      row.notify_parent_on_complete = True
      db.commit()
  # A force-steer or an empty Send moves rows the owner already sent, whose
  # note went out when they were sent.
  if (
    status in ("queued", "steered", "started") and not body.force_steer
    and body.continuation != "queue"
  ):
    from app.agent_coordination import note_owner_message_to_parent
    try:
      db.rollback()
      note_owner_message_to_parent(
        db,
        owner_id=principal.owner.id,
        helper_chat_id=child_chat_id,
        parent_chat_id=parent_chat_id,
        body=(
          f"The owner messaged your helper {helper_titles(db, [row])[row.id]} "
          f"(helper_id {row.id}) directly in its chat. Its result still "
          f"returns to you. The owner wrote:\n\n{body.content}"
        ),
        send_id=note_send_id,
      )
    except Exception:
      # Advisory: the helper already has the message, and its result still
      # reaches the parent; only this heads-up is lost.
      log.exception("owner helper note failed delegation_id=%s", row.id)
  return response


def _refuse_owner_helper_send(
  db: Session, chat_id: str, parent_chat_id: str,
) -> None:
  """Raise the refusal for an owner message this helper cannot take now.

  Runs inside ``_send_message_locked``: the helper chat's transition lock is
  held, and ``send_owner_message_to_helper`` holds the Goal owner's and the
  parent's, so a Stop or settle that landed while this send waited is judged
  as it is now.
  """
  row = _core_helper_row(db, chat_id)
  if row is None:
    raise _delegation_managed_conflict(db, chat_id, parent_chat_id)
  reason = followup_refusal(db, row, running_ok=True)
  if reason is not None:
    raise _delegation_managed_conflict(db, chat_id, row.parent_chat_id, reason)


def _pending_question_open_conflict() -> HTTPException:
  return HTTPException(
    status_code=409,
    detail={
      "code": "pending_question_open",
      "message": "Answer the pending question, or Stop the turn, before sending.",
    },
  )


def _model_selection_required_conflict() -> HTTPException:
  return HTTPException(
    status_code=409,
    detail={
      "code": "model_selection_required",
      "message": "Choose a model before sending this chat.",
    },
  )


def _selected_model_for_chat(
  chat: models.Chat, *, provider: str | None = None,
) -> str | None:
  """Return the explicit model this chat would use, never an SDK fallback."""
  effective = effective_agent_settings(
    get_settings().data_dir,
    coerce_agent_settings(chat.agent_settings_json) or None,
    provider=provider or chat.provider or "claude",
  )
  model = effective.get("model")
  return model.strip() if isinstance(model, str) and model.strip() else None


async def _selected_settings_for_send(
  chat: models.Chat, provider: str,
) -> dict | None:
  """Validate the current catalogue before accepting an owner send.

  Möbius starts with an empty catalogue. Its ordinary settings resolver cannot
  reject a saved removed ID until discovery has populated the service list.
  Keep that async read outside the single writer and ahead of transcript,
  pending, and model-recency admission.
  """
  if provider == "mobius":
    await _fetch_model_entries(get_settings().data_dir, provider)
  selected = effective_agent_settings(
    get_settings().data_dir,
    coerce_agent_settings(chat.agent_settings_json) or None,
    provider=provider,
  )
  model = selected.get("model")
  if not isinstance(model, str) or not model.strip():
    return None
  if provider == "mobius" and model not in {
    row["id"] for row in PROVIDERS[provider].declaration["models"]
  }:
    return None
  return selected


async def _model_available_for_queued_start(chat: models.Chat) -> bool:
  # Native-provider checks keep their existing side-effect-free contract;
  # only a cold service catalogue needs discovery before queue promotion.
  if chat.provider != "mobius":
    return _selected_model_for_chat(chat) is not None
  return (await _selected_settings_for_send(chat, "mobius")) is not None


def _next_execution_provider(db: Session, chat: models.Chat) -> str:
  """Match the provider the current send path will actually execute on."""
  provider = chat.provider or "claude"
  # A model saved on the chat is more specific than the owner's latest global
  # pick. New owner chats snapshot their model at creation, and an app, test or
  # API client may choose one before the first send. Re-routing it to an
  # unrelated global provider makes the model invalid and rejects the turn. A
  # saved model this process does not know yet (a discovered id after a
  # restart) stays with the provider saved beside it. Only a chat with no model
  # of its own follows the latest owner selection below.
  chat_settings = coerce_agent_settings(chat.agent_settings_json) or {}
  model = chat_settings.get("model")
  if isinstance(model, str) and model.strip():
    return provider_of_model(model, preferred=provider) or provider
  # StartTurn alone re-reads the owner's latest provider for a pristine owner
  # chat. Queued, draining, app-owned, and already-started chats keep their
  # durable provider, so the model check must evaluate against that same value.
  if (
    chat.created_by_app_id is None
    and not chat.has_messages
    and not (chat.pending_messages or [])
    and not is_chat_running(chat.id)
    and not is_draining()
  ):
    owner = db.query(models.Owner).first()
    # Provider follows the last-selected model, matching new-chat creation, so a
    # pristine chat's first send can't re-diverge onto a family whose remembered
    # model belongs to the other provider.
    return owner_default_provider(
      get_settings().data_dir, owner.provider if owner else None,
    )
  return provider

# Keepalive interval for the SSE stream to prevent proxy timeouts.
_KEEPALIVE_INTERVAL = 30  # seconds

# A server-owned assistant snapshot already contains every content-bearing
# event reduced by ChatEventSink. These few replay-safe control facts live
# outside that block list and remain necessary when a reconnect skips the full
# content log. They are replay-safe by contract: cumulative, idempotent by
# identity, or a durable transcript boundary that tells the client to refresh.
_SNAPSHOT_REPLAY_EVENT_TYPES = frozenset({
  "answers_applied",
  # The whole current projection; the newest is the state.
  "owner_requests_changed",
  "app_updated",
  "build_phase",
  # A complete current reading; the log keeps only the newest.
  "context_usage",
  # A running helper's current activity line: live-only (never persisted into
  # the snapshot's blocks) and coalesced to the newest tick per task, so a
  # viewer who opens the chat mid-run still sees what each helper is doing.
  "task_progress",
  "goal_plan_updated",
  "goal_activated",
  "chat_run_finished",
  "chat_run_started",
  "queued_turn_starting",
  "steer_delivery_failed",
  "steered_into_turn",
  "theme_updated",
})


def _message_persist_unavailable(exc: Exception, *, chat_id: str) -> HTTPException:
  """Normalize writer failures at the user-send boundary.

  The writer is the durability boundary for both fresh and queued messages. If
  it is dead or cannot acquire a DB connection, the request is retryable service
  unavailability—not an opaque route-specific 500.
  """
  log.warning("message persistence unavailable chat_id=%s: %r", chat_id, exc)
  return HTTPException(
    status_code=503,
    detail="Could not save your message; please try again.",
  )


def _sse(data: dict) -> str:
  """Formats a dict as a Server-Sent Events data line."""
  return f"data: {json.dumps(data)}\n\n"


def _content_with_uploads(
  chat: models.Chat, content: str, attachments: list[dict] | None = None,
) -> str:
  """Returns message content with the session upload notice appended.

  It lists the files already sent in this chat plus this message's own
  `attachments`, which it marks, so the agent can tell what a message or
  answer refers to. Unsent drafts (another card's or the composer's) stay out
  until a message carrying them is admitted.
  """
  # Force-steer resends the exact canonical pending-message content. Pending
  # rows already include this hidden upload manifest; appending it again makes
  # steered multi-message turns look duplicated/newline-heavy in the client and
  # changes what the provider sees. If the body already carries the manifest,
  # leave it as-is.
  if "[Files in this session:" in content:
    return content
  if chat.uploads:
    own = attachment_names(attachments)
    safe_entries = []
    for f in chat.uploads:
      if is_draft(f) and f.get("name") not in own:
        continue
      safe = upload_file(chat.id, f.get('name'))
      if safe is not None:
        safe_entries.append(
          f"- {f['name']} → {safe}"
          f" ({f.get('mime_type', 'unknown')}, {round(f['size'] / 1024)} KB)"
          + (" — attached to this message" if f.get("name") in own else "")
        )
    if safe_entries:
      lines = "\n".join(safe_entries)
      content += f"\n\n[Files in this session:\n{lines}]"
  return content


# One answer's files, bounded before canonicalization. Composer sends keep
# their existing (unbounded) contract; this applies to card answers only.
MAX_QUESTION_ATTACHMENTS = 20


def _canonical_question_attachments(
  chat: models.Chat, attachments: list[dict] | None, card: dict | None = None,
  *, request_ids: set[str] | None = None,
) -> list[dict] | None:
  """Resolve an answer's file references once, before either answer path writes.

  A file may name the saved card's `question` it answers, so the card shows it
  under that answer; untagged files (older clients) stay card-level. Answers
  to open requests (``request_ids``) instead tag every file with the
  `request_id` of one answer the submission carries.
  """
  if not attachments:
    return None
  if len(attachments) > MAX_QUESTION_ATTACHMENTS:
    raise HTTPException(
      status_code=422,
      detail=f"Attach at most {MAX_QUESTION_ATTACHMENTS} files to one card.",
    )
  uploads = {entry.get("name"): entry for entry in (chat.uploads or [])}
  tag = "question" if request_ids is None else "request_id"
  asked = request_ids if request_ids is not None else {
    q.get("question") for q in (card or {}).get("questions") or []}
  canonical: dict[tuple[str, str | None], dict] = {}
  for attachment in attachments:
    name = attachment.get("name") if isinstance(attachment, dict) else None
    label = name if isinstance(name, str) and name else "An attached file"
    entry = uploads.get(name) if isinstance(name, str) and name else None
    if not entry or upload_file(chat.id, name) is None:
      raise HTTPException(
        status_code=409,
        detail=f"{label} is no longer available. Remove it and attach it again.",
      )
    question = attachment.get(tag)
    if ((question is not None or request_ids is not None)
        and (not isinstance(question, str) or question not in asked)):
      raise HTTPException(
        status_code=422,
        detail=f"{label} is attached to a question this card does not ask."
        if request_ids is None else f"{label} is not attached to an answer this submission sends.",
      )
    # Same shape as composer attachments: the file is addressed by name.
    canonical.setdefault((name, question), {
      "name": name,
      "size": entry.get("size", 0),
      "mime_type": entry.get("mime_type", "application/octet-stream"),
      **({tag: question} if question is not None else {}),
    })
  return list(canonical.values())


async def _append_to_pending(
  chat: models.Chat, body: schemas.SendMessage, db: Session,
  *, initiated_by_app_id: int | None = None, owner_input: bool = False,
  browser_grant_id: str | None = None,
  front: bool = False,
  require_answer_match: bool = False,
  restore_archived: bool = False,
) -> dict:
  """Queue a message via the actor's AppendPending; return the stored dict.

  The JSON-blob RMW (collision-free ts, append, optional answer merge,
  commit) is the actor's `AppendPending` command — the SOLE runtime
  mutator of `pending_messages`, so concurrent POST/DELETE/promote can't
  lost-update. The per-chat queue lock is still held by the caller around
  the compound queue decision; the actor never acquires it.

  AskUserQuestion answers ride along: when the body carries `answers`,
  AppendPending merges them into the matching question block in the SAME
  commit as the append, so the answer + the queued message land
  atomically (the race that used to leave answers missing on a mid-stream
  remount).

  The append is keyed on an empty run_token: a queued message isn't a
  streaming turn, so it has no snapshot key of its own to fence.
  """
  result = await _submit_pending_message(
    chat, db, AppendPending(
      chat_id=chat.id, run_token="",
      user_msg=_user_message_from_body(chat, body), answers=body.answers,
      selected_options=body.selected_options, question_id=body.question_id,
      initiated_by_app_id=initiated_by_app_id,
      browser_grant_id=browser_grant_id,
      owner_input=owner_input,
      front=front, require_answer_match=require_answer_match,
      restore_archived=restore_archived,
      scoped_start=body._scoped_start,
    ),
  )
  return result["stored"]


async def _append_restart_feedback_to_pending(
  chat: models.Chat, body: schemas.SendMessage, db: Session,
  *, initiated_by_app_id: int | None = None, owner_input: bool = False,
  browser_grant_id: str | None = None,
  restore_archived: bool = False,
) -> dict:
  """Settle a Restart card and queue its written response as one command."""
  return await _submit_pending_message(
    chat, db, AppendRestartFeedback(
      chat_id=chat.id, run_token="",
      user_msg=_user_message_from_body(chat, body), answers=body.answers,
      question_id=body.question_id, initiated_by_app_id=initiated_by_app_id,
      browser_grant_id=browser_grant_id,
      restore_archived=restore_archived,
      owner_input=owner_input,
    ),
  )


async def _submit_pending_message(
  chat: models.Chat, db: Session, command: AppendPending,
) -> dict:
  """Await one writer-owned pending append and refresh the route session."""
  ack = get_writer().submit(command)
  try:
    result = await await_ack(ack)
  except (RestartCardStateChanged, RestartCardActionConflict, ScopedStartRefused):
    raise
  except Exception as exc:
    raise _message_persist_unavailable(exc, chat_id=chat.id) from exc
  # Reflect the committed state on the request's session so a later
  # `db.refresh(chat)` in this handler sees the actor's write.
  db.expire(chat)
  return result


def _answer_delivered_response(chat_id: str) -> JSONResponse:
  """202 for an AskUserQuestion answer that was delivered in-process
  to a blocked SDK PreToolUse hook. The SDK resumes the active turn
  with the answer; no new turn is queued."""
  return JSONResponse(
    status_code=202,
    content={
      "status": "answer_delivered",
      "answer_turn": "same",
      "chat_id": chat_id,
    },
  )



def _queued_response(
  new_msg: dict,
  position: int,
  pending_revision: int,
  *,
  started: bool = False,
  message: dict | None = None,
) -> JSONResponse:
  """Standard 202 response for a queued message."""
  payload = {
    "status": "queued",
    "position": position,
    "ts": new_msg["ts"],
    # Echo the canonical persisted row back to the client. The frontend's
    # optimistic queue row is built from the visible composer text, while
    # _user_message_from_body appends hidden session/upload context before
    # storing it. Force-steer compares against the server's canonical pending
    # content, so the client must swap to this exact row as soon as the queue
    # POST acks; waiting for a remount/hydrate leaves fast-forward rejected.
    "pending_message": new_msg,
    # The queue revision this acknowledgement was read at: the client ignores
    # any queue list older than it, which would not yet contain this row.
    "pending_revision": pending_revision,
  }
  if started:
    payload["started"] = True
  if message is not None:
    payload["message"] = message
  return JSONResponse(
    status_code=202,
    content=payload,
  )


def _duplicate_send_response(
  chat_id: str, chat: models.Chat, cid: str | None,
) -> JSONResponse | None:
  """Acknowledge a durable cid before any provider-side send effect.

  The transition lock makes this the ordinary retry gate. Actor-level cid
  checks remain as the persistence backstop for future callers and cross-
  process races, but steering must also be stopped here: de-duplicating only
  after injecting text into a live provider would be too late.
  """
  if not cid:
    return None
  pending = list(chat.pending_messages or [])
  for position, row in enumerate(pending, start=1):
    if cid_of(row) == cid:
      if row.get("delivery_status") == "rejected":
        return JSONResponse(status_code=200, content={
          "status": "rejected", "message": row, "running": is_chat_running(chat_id),
        })
      if is_chat_running(chat_id):
        return _queued_response(row, position, chat.pending_revision)
      # Preserve the existing stale-queue self-heal: the normal queue branch
      # will idempotently find this cid via AppendPending, then promote the
      # idle queue into exactly one run. A preflight acknowledgement here
      # would leave durable work parked until some later user action.
      return None
  db = object_session(chat)
  seq = transcript_rows.client_message_seq(db, chat, cid)
  if seq is not None:
    return JSONResponse(
      status_code=200,
      content={
        "status": "duplicate",
        "message": transcript_rows.at(db, chat, seq),
        # A retry can race a later turn. The client must not tear down that
        # unrelated live stream while reconciling this durable message.
        "running": is_chat_running(chat_id),
      },
    )
  return None


def _user_message_from_body(
  chat: models.Chat,
  body: schemas.SendMessage,
) -> dict:
  """Builds the durable user message payload for a send request."""
  user_msg = {
    "role": "user",
    "content": _content_with_uploads(chat, body.content, body.attachments),
    "ts": int(time.time() * 1000),
  }
  # Carry the client-minted identity when present; API clients may omit it, so
  # stamp an opaque server identity before the row reaches any queue/transcript
  # command. The writer repeats this invariant for non-HTTP producers.
  if body.cid:
    user_msg["cid"] = body.cid
  ensure_user_cid(user_msg)
  # A recovered question answer resumes the interrupted logical turn even
  # though its provider prompt contains the human-readable answer.
  continuation_reason = (
    "question_answer" if body.answers else body.continuation
  )
  if continuation_reason:
    user_msg["kind"] = "continuation"
    user_msg["continuation_reason"] = continuation_reason
  if body.hidden:
    user_msg["hidden"] = True
  if body.attachments:
    user_msg["attachments"] = body.attachments
  if body.timezone:
    user_msg["timezone"] = body.timezone
  if body.viewport:
    user_msg["viewport"] = body.viewport
  return user_msg


def _confine_agent_card_answer(
  body: schemas.SendMessage, card: dict,
) -> schemas.SendMessage:
  """Keep an agent card response from becoming an unrelated chat send.

  A non-owner participant may answer the exact visible card, not attach an
  arbitrary hidden message or upload to that authority. Rebuild any provider
  continuation from the structured answers while retaining only the cid used
  as the downstream queue identity.
  """
  answers = body.answers or {}
  if not isinstance(card.get("platform_action"), dict):
    try:
      questions.validate_saved_answer(card, answers, body.selected_options)
    except questions.AnswerConflict as exc:
      raise HTTPException(status_code=409, detail=str(exc)) from exc

  lines = []
  for question, answer in answers.items():
    rendered = (
      answer if isinstance(answer, str)
      else json.dumps(answer, ensure_ascii=False, sort_keys=True)
    )
    lines.append(f"- {question}: {rendered}")
  return schemas.SendMessage(
    content="\n".join(lines),
    hidden=True,
    cid=body.cid,
    answers=body.answers,
    selected_options=body.selected_options,
    question_id=body.question_id,
  )


def _is_exact_agent_card_retry(
  body: schemas.SendMessage, card: dict,
) -> bool:
  if (isinstance(card.get("platform_action"), dict)
      or ("answers" not in card and "selected_options" not in card)):
    return False
  if (
    card.get("answers") != body.answers
    or (card.get("selected_options") or {}) != (body.selected_options or {})
  ):
    raise HTTPException(
      status_code=409,
      detail="This question already has a different answer.",
    )
  return True


# The answer-merge logic lives in `chat_writer.apply_answers_to_last_
# question` and is no longer called from this route directly: C2 routes
# every answer write through the writer actor's `AnswerQuestion` command
# (the sole runtime mutator of transcript rows), and the queue append
# carries answers via `AppendPending`. The merge runs on the actor thread
# so it can't lost-update against a concurrent streaming snapshot.


def _browser_may_steer_run(db: Session, chat_id: str, principal: Principal) -> bool:
  """A guest may only steer its own currently attributed physical run."""
  if principal.browser_grant_id is None:
    return True
  run = db.query(models.ChatRun).filter(
    models.ChatRun.chat_id == chat_id,
    models.ChatRun.status == "running",
  ).order_by(models.ChatRun.started_at.desc()).first()
  return run is not None and run.browser_grant_id == principal.browser_grant_id


def _steer_enabled(chat: models.Chat) -> bool:
  """Whether AUTO-steering is opted in for this chat.

  This is the "steer every mid-turn send" flag, DISTINCT from the fast-forward
  button (which sends `force_steer` and steers regardless of this flag). It
  DEFAULTS OFF — queuing is the default; a mid-turn send only auto-steers when
  `steer_enabled: true` is set globally (`/data/shared/agent-settings.json`) or
  on the chat.

  Read DIRECTLY from the settings file merged with the per-chat override, like
  `skills_enabled` — NOT through `effective_agent_settings`, whose model/effort
  allowlist silently DROPPED this flag so a global `steer_enabled` was never
  respected.
  """
  settings = get_settings()
  merged = dict(_load_agent_settings(settings.data_dir))
  raw = chat.agent_settings_json
  if isinstance(raw, str):
    try:
      raw = json.loads(raw)
    except (ValueError, TypeError):
      raw = None
  if isinstance(raw, dict):
    merged.update(raw)  # per-chat override wins over the global file
  return bool(merged.get("steer_enabled"))


def _steered_response(
  chat_id: str,
  pending_messages: list[dict],
  pending_revision: int,
  *,
  cut_deferred: bool = False,
) -> JSONResponse:
  """202 for a message steered into the live turn.

  The live handle has admitted the durable row via `steer()`. Where the message
  lives right now depends on whether its transcript cut has settled, and
  `cut_deferred` states which:

  Both providers now return ``cut_deferred=True``: admission is complete, but
  the row remains in ``pending_messages`` until the live handle receives its
  provider acknowledgement and publishes the authoritative
  ``steered_into_turn`` cut. This keeps provider I/O outside the route's queue
  lock while preserving an exactly-once durable reserve.
  """
  payload = {
    "status": "steered", "chat_id": chat_id,
    "pending_messages": pending_messages, "pending_revision": pending_revision,
  }
  if cut_deferred:
    payload["cut_deferred"] = True
  return JSONResponse(status_code=202, content=payload)


def _not_steered_response(chat_id: str) -> JSONResponse:
  return JSONResponse(
    status_code=202,
    content={"status": "not_steered", "chat_id": chat_id},
  )


def _selected_force_steer_pending(
  chat: models.Chat,
  body: schemas.SendMessage,
) -> list[dict] | None:
  """Return selected pending rows in queue order if force-steer is valid.

  Force-steer is only for converting already-queued UI messages. The browser
  may send a newer `steered_messages` hint so it can render a batch as
  separate rows, but durable rows are reconstructed from the server-owned
  pending queue here; the client cannot forge transcript entries.

  Selection is keyed on the stable `cid` (matched via cid_of, which retains a
  legacy `legacy-<ts>` fallback for rows missed by migration). The old content
  byte-match is GONE — cid binds the request to specific queued rows directly,
  with no fragile "\n\n"-join contract against the composer text.
  """
  requested_cids = set(body.consume_pending_cids or [])
  if not requested_cids:
    return None
  selected = [
    m for m in list(chat.pending_messages or [])
    if cid_of(m) in requested_cids and m.get("delivery_status") != "rejected"
  ]
  if len(selected) != len(requested_cids):
    return None
  return selected


def _user_messages_from_pending(
  selected_pending: list[dict],
  fallback_user_msg: dict,
) -> list[dict]:
  """Build durable transcript rows for a force-steered pending batch."""
  user_msgs: list[dict] = []
  for pending in selected_pending:
    msg = dict(pending)
    msg["role"] = "user"
    msg.pop("queued", None)
    msg.pop("serverTs", None)
    msg.pop("position", None)
    # Preserve the stable identity across the queue→transcript hop. A legacy
    # pending row without a cid gets its `legacy-<ts>` fallback stamped so
    # the steered transcript row and its echo carry the same value the client
    # will compare against.
    if not msg.get("cid"):
      derived = cid_of(pending)
      if derived is not None:
        msg["cid"] = derived
    user_msgs.append(msg)
  return user_msgs or [fallback_user_msg]


@router.post(
  "/{chat_id}/messages",
  status_code=202,
  dependencies=[Depends(reject_cross_site)],
)
async def send_message(
  body: schemas.SendMessage,
  chat_id: str,
  principal: Principal = Depends(get_chat_view_principal),
  db: Session = Depends(get_db),
):
  # The writer joins restoration to the first accepted owner-input commit.
  # This route only publishes the committed drawer change on the event loop;
  # the actor must never touch ChatBroadcast.
  restore = (
    principal.scope == "owner" and is_owner_input_principal(principal)
    and body.continuation != "manual" and not body.force_steer
  )
  # Chat row reads run off the event loop: SQLite stores the transcript
  # inline, so reading a row walks the chat's whole history.
  was_archived = restore and await run_settled(
    lambda: bool(get_active_chat_for_principal(db, chat_id, principal).archived_at),
  )
  if (
    owner_may_message_helper(principal) and body.continuation != "manual"
    and not (body.answers or body.selected_options)
  ):
    helper = _core_helper_row(db, chat_id)
    if helper is not None:
      return await send_owner_message_to_helper(db, helper, body, principal)
  try:
    return await _send_message_impl(body, chat_id, principal, db, restore)
  finally:
    if was_archived:
      db.rollback()  # See the writer's committed row, including on a later 410.
      chat = get_active_chat_for_principal(db, chat_id, principal)
      if chat.archived_at is None:
        chat_archive.publish_archive_changed(chat)


async def _send_message_impl(
  body: schemas.SendMessage,
  chat_id: str,
  principal: Principal,
  db: Session,
  restore_archived: bool,
):
  """Saves the user message, starts the agent as a background task,
  and returns 202 immediately.  The client streams via GET /stream.

  Owner tokens may send to any active chat. App tokens may send only to
  a chat they created (`created_by_app_id == app_id`) — the app-
  attributed contract (design §1). Foreign chats are 403; the runner /
  queue / SSE internals are reused unchanged for both actors. Delegated
  execution bearers use peer/delegation channels for ordinary messages, but
  may answer a card they can read through this same route.
  """
  require_chat_embed_operation(principal, "chat:send")
  # A card response uses the same authenticated chat access as rendering the
  # card. Ordinary sends retain their existing owner/delegation boundary.
  is_card_answer = bool(body.answers or body.selected_options)
  if not is_card_answer:
    require_nondelegated_owner_control(principal)
  # The disk and process floors protect the whole installation, so only its
  # owner may lift them: never a shared-browser guest, an app, an embed or an
  # agent.
  if body.allow_low_storage and (
    principal.scope != "owner" or principal.browser is not None
    or not is_owner_input_principal(principal)
  ):
    raise HTTPException(
      status_code=403,
      detail="Only the installation owner can continue past a resource floor.",
    )
  chat = await run_settled(get_active_chat_for_principal, db, chat_id, principal)
  agent_exact_retry = False
  if is_card_answer and not is_owner_input_principal(principal):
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
    if connector_confirmations.owner_only_card(exact_card):
      # A connected service's held action or permission: only the owner may
      # answer, so an agent can never approve its own call.
      raise HTTPException(status_code=403, detail="Only the owner can answer this.")
    exact_retry = "answers" in exact_card or "selected_options" in exact_card
    if not exact_retry and not questions.accepts_saved_answer(
      chat, body.question_id,
    ):
      raise HTTPException(
        status_code=410,
        detail="The question is no longer accepting answers.",
      )
    body = _confine_agent_card_answer(body, exact_card)
    if exact_retry:
      agent_exact_retry = _is_exact_agent_card_retry(body, exact_card)

  # A typed Restart card is a platform action, not a prose continuation. The
  # writer re-matches the exact card and option identity inside its mutation;
  # this route only supplies lifecycle locking and side-effect admission after
  # the durable claim commits.
  from app.platform_restart import restart_action_block
  restart_block = restart_action_block(chat, body.question_id)
  if restart_block is not None:
    if body.attachments:
      raise HTTPException(409, detail="A Restart card can't take files. Remove the attachment to continue.")
    selections = body.selected_options
    if not selections:
      feedback = list((body.answers or {}).values())
      if (len(feedback) != 1 or not isinstance(feedback[0], str)
          or not feedback[0].strip()):
        raise HTTPException(
          status_code=409,
          detail="Choose Restart now or write what you would like to do instead.",
        )
      async with chat_queue.get_transition_lock(chat_id):
        async with chat_queue.get_lock(chat_id):
          try:
            append_result = await _append_restart_feedback_to_pending(
              chat, body, db, initiated_by_app_id=principal.app_id,
              browser_grant_id=principal.browser_grant_id,
              restore_archived=restore_archived,
              owner_input=is_owner_input_principal(principal),
            )
            stored = append_result["stored"]
            duplicate = append_result.get("duplicate") is True
            started_message = None
            if not duplicate:
              try:
                started_message = await start_queued_owner_continuation(chat_id, db)
              except Exception:
                # The response is already committed. If admission failed
                # before promotion, acknowledge the durable queued row rather
                # than asking the browser to retry a write that succeeded.
                db.expire(chat)
                db.refresh(chat)
                stored_cid = cid_of(stored)
                still_queued = stored_cid is not None and any(
                  cid_of(row) == stored_cid
                  for row in list(chat.pending_messages or [])
                )
                if not still_queued:
                  raise
                log.warning(
                  "Restart feedback committed but remains queued chat_id=%s cid=%s",
                  chat_id, stored_cid,
                )
            db.expire(chat)
            db.refresh(chat)
            settled = restart_action_block(chat, body.question_id)
            settled_action = (
              settled.get("platform_action") if isinstance(settled, dict) else None
            )
          except RestartCardStateChanged as exc:
            log.info(
              "Restart feedback refused chat_id=%s question_id=%s: %s",
              chat_id, body.question_id, exc,
            )
            raise HTTPException(
              status_code=410,
              detail={
                "code": "question_state_changed",
                "message": "This Restart card has already been settled.",
              },
            ) from exc
          except RestartCardActionConflict as exc:
            raise HTTPException(
              status_code=409,
              detail={
                "code": "restart_action_conflict",
                "message": str(exc),
              },
            ) from exc
          except HTTPException:
            raise
          except Exception as exc:
            log.exception(
              "Restart feedback failed chat_id=%s question_id=%s",
              chat_id, body.question_id,
            )
            raise HTTPException(
              status_code=503,
              detail="Möbius could not save that Restart response. Please try again.",
            ) from exc
      event = {
        "type": "answers_applied",
        "question_id": body.question_id,
        "answers": body.answers,
        "selected_options": {},
        "platform_action": settled_action,
      }
      from app.chat_event_sink import get_active_sink
      sink = get_active_sink(chat_id)
      bc = get_broadcast(chat_id)
      if sink is not None:
        sink.publish(event)
      elif bc is not None:
        bc.publish(event)
      publish_owner_input_changed(chat_id, None, question_id=None)
      answer_turn = (
        "none" if duplicate
        else "new" if started_message is not None
        else "queued"
      )
      return JSONResponse(status_code=202, content={
        "status": (
          "duplicate" if duplicate
          else "started" if started_message is not None
          else "queued"
        ),
        "answer_turn": answer_turn,
        "running": is_chat_running(chat_id),
        "answers": body.answers,
        "selected_options": {},
        "platform_action": settled_action,
        "message": started_message or stored,
        "question_id": body.question_id,
      })
    if (
      not isinstance(selections, dict)
      or set(selections) != {"restart"}
      or not isinstance(selections.get("restart"), list)
      or len(selections["restart"]) != 1
      or not isinstance(selections["restart"][0], str)
    ):
      raise HTTPException(
        status_code=409,
        detail="Use one of the Restart card's current buttons.",
      )
    async with chat_queue.get_transition_lock(chat_id):
      async with chat_queue.get_lock(chat_id):
        try:
          result = await await_ack(get_writer().submit(
            ResolvePlatformRestartCard(
              chat_id=chat_id,
              run_token="",
              question_id=body.question_id or "",
              selected_option_id=selections["restart"][0],
              restore_archived=restore_archived,
            )
          ))
        except RestartCardStateChanged as exc:
          log.info(
            "Restart card resolution refused chat_id=%s question_id=%s: %s",
            chat_id, body.question_id, exc,
          )
          raise HTTPException(
            status_code=410,
            detail={
              "code": "question_state_changed",
              "message": "This Restart card has already been settled.",
            },
          ) from exc
        except RestartCardActionConflict as exc:
          raise HTTPException(
            status_code=409,
            detail={
              "code": "restart_action_conflict",
              "message": str(exc),
            },
          ) from exc
        except Exception as exc:
          log.exception(
            "Restart card resolution failed chat_id=%s question_id=%s",
            chat_id, body.question_id,
          )
          raise HTTPException(
            status_code=503,
            detail="Möbius could not save that Restart choice. Please try again.",
          ) from exc
    event = {
      "type": "answers_applied",
      "question_id": body.question_id,
      "answers": result["answers"],
      "selected_options": result["selected_options"],
      "answer_turn": "none",
      "platform_action": result["platform_action"],
    }
    from app.chat_event_sink import get_active_sink
    sink = get_active_sink(chat_id)
    bc = get_broadcast(chat_id)
    if sink is not None:
      sink.publish(event)
    elif bc is not None:
      bc.publish(event)
    db.refresh(chat)
    publish_owner_input_changed(chat_id,
      "question" if chat.pending_question_id else None, question_id=chat.pending_question_id)
    background = None
    if result["dispatch"]:
      async def execute_restart() -> None:
        from app.restart_util import restart_this_worker
        await restart_this_worker()
      background = BackgroundTask(execute_restart)
    return JSONResponse(
      status_code=202, content={
      "status": result["status"],
      "answers": result["answers"],
      "selected_options": result["selected_options"],
      "platform_action": result["platform_action"],
      "answer_turn": "none",
      "running": is_chat_running(chat_id),
      "question_id": body.question_id,
      "action_id": result["action_id"],
    }, background=background)

  # Supplying typed identities for a missing/foreign card must not fall back
  # to the generic question resolver or manufacture an ordinary continuation.
  if body.selected_options and not (body.answers and questions.saved_question(chat, body.question_id)):
    raise HTTPException(
      status_code=410,
      detail="The selected card is no longer accepting this action.",
    )
  if goal_clear_requested(body.content or ""):
    raise HTTPException(
      status_code=409,
      detail={
        "code": "goal_clear_retired",
        "message": "Clear the Goal from its confirmed × control instead.",
      },
    )
  managing_parent = _delegation_manages_chat(db, chat_id)
  if managing_parent is not None and not body._helper_owner_message:
    raise _delegation_managed_conflict(db, chat_id, managing_parent)
  # AskUserQuestion answer delivery. If a live SDK turn is blocked waiting for
  # the answer (held in `questions._pending[chat_id]`), persist through the
  # writer actor, then resolve the future in-place and return — the SDK
  # continues the active turn. If the process restarted and only the durable
  # question block remains, save the answer and start a hidden continuation
  # below. The answer merge is NO LONGER written inline on this request's
  # session: the actor owns the JSON blob so the answer can't lost-update
  # against a concurrent streaming snapshot.
  #
  # The shared question bridge registers the live pending owner before its
  # save-before-broadcast barrier can show the card. A visible question must
  # therefore have either that exact live owner or a durable saved block after
  # restart; there is no third, timer-dependent registration state.
  if body.answers:
    # Secure cards share the saved question pause, never its plaintext answer
    # input. Only the sealed consumer may queue their fixed safe outcome.
    if questions.is_secure_question(chat, body.question_id):
      raise HTTPException(409, detail="Use the secure input card to respond.")
    # A key card records an answer the owner already gave the vault.
    key_card = questions.saved_question(chat, body.question_id)
    if key_card and key_card.get("key_request"):
      if body.attachments:
        raise HTTPException(409, detail="A key request can't take files.")
      from app import key_request_cards
      await key_request_cards.check_answer(key_card, body.selected_options)
    # Snapshot the Stop tombstone BEFORE waiting on the queue lock. A Stop
    # that lands after this request began must still win the race (410); a
    # Stop that had already completed is different: pressing Submit afterward
    # is a fresh, explicit request to continue from the durable tail question.
    # The old unconditional tombstone check made that later Submit impossible
    # until the whole server restarted and forgot the in-memory tombstone.
    cancelled_when_submitted = questions.was_cancelled(
      chat_id, body.question_id,
    )
    saved_card = questions.saved_question(chat, body.question_id)
    continuation_when_submitted = bool(
      saved_card and saved_card.get("response_mode") == "continuation"
    )
    from app.chat import current_run_generation

    answer_generation = current_run_generation(chat_id)
    # A continuation answer is a queued send and shares Stop's transition
    # gate. Native answers MUST NOT take that gate: Stop needs to cancel their
    # provider future while answer persistence is in flight.
    answer_gate = (
      chat_queue.get_transition_lock(chat_id)
      if continuation_when_submitted else nullcontext()
    )
    async with answer_gate, chat_queue.get_lock(chat_id):
      if (continuation_when_submitted
          and current_run_generation(chat_id) != answer_generation):
        raise HTTPException(
          status_code=410, detail="The question was stopped while submitting.",
        )
      db.expire(chat)
      continuation_card = questions.open_continuation_question(
        chat, body.question_id,
      )
      saved_card = questions.saved_question(chat, body.question_id)
      if (is_card_answer and not is_owner_input_principal(principal)
          and saved_card is not None):
        body = _confine_agent_card_answer(body, saved_card)
        agent_exact_retry = _is_exact_agent_card_retry(body, saved_card)
      body = body.model_copy(update={
        "attachments": _canonical_question_attachments(
          chat, body.attachments, saved_card,
        ),
      })
      try:
        quiet_answer = bool(saved_card and questions.closes_without_reply(
          saved_card, body.answers, body.selected_options,
        ))
      except questions.AnswerConflict as exc:
        raise HTTPException(409, detail=str(exc)) from exc
      if quiet_answer and body.attachments:
        raise HTTPException(409, detail="This choice closes the card without sending files. Remove the attachment to continue.")
      try:
        if quiet_answer:
          await await_ack(get_writer().submit(AnswerQuestion(
            chat_id=chat_id, question_id=body.question_id,
            answers=body.answers, selected_options=body.selected_options,
            close_without_reply=True,
            restore_archived=restore_archived,
            answer_actor="owner" if is_owner_input_principal(principal) else "agent",
            answer_actor_id=principal.run_id or principal.chat_id or principal.embed_session_id,
          )))
      except questions.AnswerConflict as exc:
        raise HTTPException(409, detail=str(exc)) from exc
      except Exception as exc:
        log.warning("Quiet answer did not persist chat_id=%s: %s", chat_id, exc)
        raise HTTPException(503, detail="Could not save your answer; please try again.") from exc
      if quiet_answer:
        # The exact Goal's deliberate owner hold can release its work claims;
        # notify followers off the lifecycle locks after the answer committed.
        from app.agent_coordination import schedule_claim_settlement
        schedule_claim_settlement(chat_id)
        from app.chat_event_sink import get_active_sink
        event = {"type": "answers_applied", "question_id": body.question_id,
                 "answers": body.answers, "answer_turn": "none"}
        sink = get_active_sink(chat_id)
        bc = get_broadcast(chat_id)
        if sink is not None:
          sink.publish(event)
        elif bc is not None:
          bc.publish(event)
        db.refresh(chat)
        # Closing is not a model turn. If it releases an already requested
        # follow-up, use the ordinary queue admission (or the live publisher's
        # terminal drain), never append a synthetic answer continuation.
        from app.run_state import latest_run
        current = latest_run(db, chat_id)
        if (has_runnable_pending(chat.pending_messages) and not chat.pending_question_id
            and not is_chat_running(chat_id)
            and (current is None or current.status != "stopped")):
          await start_queued_owner_continuation(chat_id, db)
        publish_owner_input_changed(chat_id,
          "question" if chat.pending_question_id else None,
          question_id=chat.pending_question_id)
        return JSONResponse(content={
          "status": "answered", "answer_turn": "none", "running": is_chat_running(chat_id),
        })
      if agent_exact_retry:
        return JSONResponse(status_code=202, content={
          "status": "answered", "answer_turn": "retry",
          "running": is_chat_running(chat_id),
        })
      if continuation_card is not None and is_chat_running(chat_id):
        # A saved approval does not park a provider future. An immediate
        # answer belongs to the next turn, even before this one has settled.
        # Answer + queue commit together; ordinary terminal draining owns the
        # wake, so neither a second runner nor a polling task is needed.
        stored = await _append_to_pending(
          chat, body, db, initiated_by_app_id=principal.app_id,
          browser_grant_id=principal.browser_grant_id,
          restore_archived=restore_archived,
          owner_input=is_owner_input_principal(principal),
          front=True, require_answer_match=True,
        )
        from app.chat_event_sink import get_active_sink

        event = {
          "type": "answers_applied", "question_id": body.question_id,
          "answers": body.answers,
          "attachments": body.attachments or [],
        }
        sink = get_active_sink(chat_id)
        if sink is not None:
          sink.publish(event)
        else:
          bc = get_broadcast(chat_id)
          if bc is not None:
            bc.publish(event)
        publish_owner_input_changed(chat_id, None, question_id=None)
        return JSONResponse(status_code=202, content={
          "status": "queued", "answer_turn": "queued", "message": stored,
        })
      pending = questions.get(chat_id)
      if pending is not None and body.attachments:
        # Provider-native parked questions are disabled for Claude and Codex;
        # only saved cards carry files. Refuse rather than drop them.
        raise HTTPException(409, detail="This question can't take files. Remove the attachment to continue.")
      if pending is not None:
        if (
          body.question_id is not None
          and body.question_id != pending.question_id
        ):
          raise HTTPException(
            status_code=410,
            detail="The question is no longer accepting answers.",
          )
        # Persist the answer through the actor FIRST (commit-before-
        # resolve). Keyed on the turn's run_token so the actor fences the
        # right (chat_id, run_token) snapshot; a tokenless pending (no
        # run_token) submits an empty token, which broad-fences by chat.
        # The body question_id was checked against the live pending entry
        # above, so a stale card cannot resolve a newer question.
        ack = get_writer().submit(
          AnswerQuestion(
            chat_id=chat_id,
            run_token=pending.run_token or "",
            question_id=(body.question_id or pending.question_id),
            answers=body.answers,
            selected_options=body.selected_options,
            restore_archived=restore_archived,
          )
        )
        try:
          await await_ack(ack)
        except Exception as exc:
          # The answer write did NOT land (no matching block, dropped
          # commit, or a wedged writer past the timeout). Do NOT resolve
          # the future — the pending question stays registered so the
          # user can retry. 503 tells the client "try again".
          log.warning(
            "AnswerQuestion did not persist chat_id=%s: %s", chat_id, exc,
          )
          raise HTTPException(
            status_code=503,
            detail="Could not save your answer; please try again.",
          )
        # Stop-races-answer guard: a concurrent Stop may have cancelled
        # this question (popping the entry + cancelling the future) WHILE
        # we awaited the ack. Re-claim by identity before resolving — if
        # the registry no longer holds exactly this pending entry, Stop
        # (or a superseding question) took it; do NOT resolve a cancelled
        # / foreign future. The answer is durable regardless (the actor
        # committed it); 410 tells the client the card is no longer live.
        if not questions.claim_if(chat_id, pending):
          raise HTTPException(
            status_code=410,
            detail="The question is no longer accepting answers.",
          )
        if not pending.future.done():
          pending.future.set_result(body.answers)
        # Tell every connected client (and the catch-up replay) the question
        # is answered. Without this, an already-open stream — or any client
        # that reconnects mid-turn — never learns the answer: the live
        # AskUserQuestion card stays pending/blank even though the DB block
        # carries the answers, because the persisted answered block is
        # suppressed while a same-id streaming card is still in flight. The
        # event rides the broadcast's event_log, so catch-up replay sees it
        # too.
        from app.chat_event_sink import get_active_sink

        event = {
          "type": "answers_applied",
          "question_id": body.question_id or pending.question_id,
          "answers": body.answers,
        }
        sink = get_active_sink(chat_id)
        bc = get_broadcast(chat_id)
        if sink is not None:
          sink.publish(event)
        elif bc is not None:
          bc.publish(event)
        publish_owner_input_changed(chat_id, None, question_id=None)
        return _answer_delivered_response(chat_id)
      # No in-memory pending question. If the chat is still alive, this is a
      # stale/foreign card (or Stop cancelled the question) and must not answer
      # whichever turn is now running. If the chat is idle, however, the process
      # may have restarted while the durable transcript still carries the open
      # question. Treat that transcript question as the source of truth: save
      # the answer, queue the hidden continuation at the FRONT of pending work,
      # and immediately promote it into a new run. The human wait survives the
      # process; only the SDK future needed rehydrating.
      if is_chat_running(chat_id):
        raise HTTPException(
          status_code=410,
          detail="The question is no longer accepting answers.",
        )
      if (
        questions.was_cancelled(chat_id, body.question_id)
        and not cancelled_when_submitted
      ):
        raise HTTPException(
          status_code=410,
          detail="The question is no longer accepting answers.",
        )

      db.expire(chat)
      if not questions.accepts_saved_answer(chat, body.question_id):
        raise HTTPException(
          status_code=410,
          detail="The question is no longer accepting answers.",
        )

      if not await _model_available_for_queued_start(chat):
        raise _model_selection_required_conflict()

      started_message = None
      try:
        await _append_to_pending(
          chat,
          body,
          db,
          initiated_by_app_id=principal.app_id,
          browser_grant_id=principal.browser_grant_id,
          restore_archived=restore_archived,
          owner_input=is_owner_input_principal(principal),
          front=True,
          require_answer_match=True,
        )
        started_message = await start_queued_owner_continuation(chat_id, db)
        bc = get_broadcast(chat_id)
        if bc is not None:
          bc.publish({
            "type": "answers_applied",
            "question_id": body.question_id,
            "answers": body.answers,
            "attachments": body.attachments or [],
          })
      except chat_queue.PendingAdmissionBlocksPromotion as exc:
        if exc.reason == "activation":
          raise HTTPException(409, detail="This chat is waiting for its platform changes to load.") from exc
        raise _pending_question_open_conflict()
      except HTTPException:
        raise
      except Exception as exc:
        log.warning(
          "Could not resume durable question chat_id=%s: %s", chat_id, exc,
        )
        raise HTTPException(
          status_code=503,
          detail="Could not save your answer; please try again.",
        ) from exc

      return JSONResponse(
        status_code=202,
        content={
          "status": "started",
          "answer_turn": "new",
          "message": started_message,
        },
      )

  # A durable open question parks the turn on the owner's decision. Only an
  # answer (handled above) or Stop advances it; a plain send must not slip past
  # and orphan it. That was the pre-fix bug: once the parked turn hit a terminal
  # error, a follow-up send started a fresh turn and stranded the still-open
  # card. The composer is disabled client-side while a question is open — this
  # is the authoritative guard for API clients and post-restart races. Answers
  # short-circuit above; force_steer keeps its own refusal below.
  if not body.force_steer and chat.pending_question_id is not None:
    raise _pending_question_open_conflict()

  # A pending question parks the provider's control channel inside the
  # synchronous request_user_input bridge. A force-steer cannot be accepted
  # until that question is released, so waiting for it while holding the
  # transition + queue locks circularly blocks Stop, the only deterministic
  # escape. Refuse before either lock; the queued rows remain durable and the
  # frontend restores them from the not_steered response.
  if body.force_steer and questions.is_waiting(chat_id):
    return _not_steered_response(chat_id)

  # Serialize an ordinary send with the provider-switch commit.
  # Whichever request owns the lock first establishes the state the other
  # observes: a send first makes the switch see a busy chat; a switch first
  # makes the send reload and start on the newly committed provider. This
  # removes the actor-order race where a message could begin on the outgoing
  # provider while its handoff was still being synthesized.
  # Lock order is transition then queue; all send predicates refresh inside.
  async with chat_queue.get_transition_lock(chat_id):
    async with chat_queue.get_lock(chat_id):
      # End the pre-lock read snapshot, then evaluate all admission predicates
      # against state committed by a concurrent provider switch that may have
      # won the transition lock first.
      db.rollback()
      chat = get_active_chat_for_principal(db, chat_id, principal)
      return await _send_message_locked(
        body, chat_id, principal, db, chat, restore_archived,
      )


def _owner_model_use_send(principal: Principal, body: schemas.SendMessage) -> bool:
  """Only a visible, direct human send can change owner picker recency."""
  return (
    principal.scope == "owner" and principal.browser is None
    and is_owner_input_principal(principal)
    and not body.hidden and not body._helper_owner_message
    and not body.answers and not body.selected_options
    and not body._scoped_start and not body.force_steer
    and body.continuation not in ("manual", "queue")
  )


async def _send_message_locked(
  body: schemas.SendMessage,
  chat_id: str,
  principal: Principal,
  db: Session,
  chat: models.Chat,
  restore_archived: bool,
):
  """Handle a normal send while holding the per-chat transition lock."""

  duplicate = _duplicate_send_response(chat_id, chat, body.cid)
  if duplicate is not None:
    return duplicate
  await sweep_expired_uploads(db, chat, attachment_names(body.attachments))

  managing_parent = _delegation_manages_chat(db, chat_id)
  if managing_parent is not None:
    if not body._helper_owner_message:
      raise _delegation_managed_conflict(db, chat_id, managing_parent)
    _refuse_owner_helper_send(db, chat_id, managing_parent)

  if body.continuation == "manual" and principal.app_id is not None:
    raise HTTPException(
      status_code=403,
      detail="Only the owner can resume a paused chat.",
    )
  next_execution_provider = _next_execution_provider(db, chat)
  selected_settings = await _selected_settings_for_send(chat, next_execution_provider)
  if selected_settings is None:
    raise _model_selection_required_conflict()
  if body.continuation == "queue":
    return await _send_queue(chat_id, db, principal, restore_archived)
  record_memory_checkpoint_once(
    "chat_send_first_request",
    chat_id=chat_id,
    provider=chat.provider or "claude",
  )

  # One choke point for every genuine user send (initial / queued / direct
  # steer all pass here, after the answer-delivery returns above). Skip
  # force_steer — it converts already-counted queued messages. direct_steer is
  # a new composer send and is counted normally. Counts a turn ARRIVAL, not a
  # durable commit (a rare failed store can overcount by one) — fine for a
  # usage signal, not a billing counter. app_id = the originating app for
  # window.mobius.chat sends, null for the owner; metadata only.
  if not body.force_steer:
    activity.log_event(
      "chat_sent",
      chat_id=chat_id,
      provider=next_execution_provider,
      app_id=principal.app_id,
    )

  # Local helper used by both code paths below: coerces the chat's
  # JSON-column settings to a plain dict (defends against the
  # SQLite-driver string-mode quirk that _coerce_agent_settings in
  # routes/chats.py exists for).
  def _coerce_chat_settings(c):
    raw = c.agent_settings_json
    if raw is None:
      return {}
    if isinstance(raw, dict):
      return dict(raw)
    if isinstance(raw, str):
      import json as _json
      try:
        parsed = _json.loads(raw)
        return dict(parsed) if isinstance(parsed, dict) else {}
      except (ValueError, TypeError):
        return {}
    return {}

  # Resume is a control for the interrupted turn, never a new queued input.
  # Refuse while another physical attempt owns the chat; retrying the same cid
  # after a lost acknowledgement is recognized by its deterministic ChatRun.
  manual_resume = body.continuation == "manual"
  if manual_resume:
    from app.continuations import manual_continuation_run_token
    body.cid = body.cid or alloc_run_token()
    manual_run_token = manual_continuation_run_token(chat_id, body.cid)
    existing_resume = db.query(models.ChatRun).filter(
      models.ChatRun.id == manual_run_token,
      models.ChatRun.chat_id == chat_id,
    ).first()
    if existing_resume is not None:
      control = existing_resume.continuation_json or {}
      from app.continuations import manual_resume_matches
      if not manual_resume_matches(
        control, control_id=body.cid, run_id=body.resume_run_id,
        goal_id=body.resume_goal_id, goal_revision=body.resume_goal_revision,
        allow_low_storage=body.allow_low_storage,
      ):
        raise HTTPException(409, detail={
          "code": "recovery_changed",
          "message": "This Resume identity belongs to different work.",
        })
      return JSONResponse(status_code=200, content={
        "status": "duplicate",
        "running": is_chat_running(chat_id),
      })
  if manual_resume and (is_draining() or is_chat_running(chat_id)):
    raise HTTPException(409, detail={
      "code": "recovery_changed",
      "message": "This chat is already continuing or restarting. Refresh its state before resuming.",
    })

  # Work that already owns the chat (a restart drain, an approved restart's
  # activation, an auto-resuming limit park) takes new input into its queue
  # before the queue-or-start branches below could spawn a turn. A typed send
  # through an app carries the app's id, which the park's auto-resume treats
  # as app work, so only input without one waits for the park. Resume bypasses
  # the park; a drain refused it above, so only an activation is left to
  # refuse it here.
  if _input_must_queue(
    db, chat_id, waits_for_park=principal.app_id is None and not manual_resume,
  ):
    if manual_resume:
      raise HTTPException(409, detail={
        "code": "recovery_changed",
        "message": "The saved restart must finish before this chat can resume.",
      })
    new_msg = await _append_to_pending(
      chat, body, db, initiated_by_app_id=principal.app_id,
      browser_grant_id=principal.browser_grant_id,
      restore_archived=restore_archived,
      owner_input=is_owner_input_principal(principal),
    )
    db.expire(chat)
    return _queued_response(
      new_msg, len(chat.pending_messages or []), chat.pending_revision,
    )

  # Queue path: agent is running OR stale pending exists from a
  # previous crash. Appending the new send at the END of pending
  # preserves chronological order. When pending was stale (server
  # crashed mid-turn), we additionally spawn a run that drains the
  # queue from the head, so the queued messages actually get answered
  # rather than sitting forever.
  if not manual_resume and (is_chat_running(chat_id) or chat.pending_messages):
    selected_force_pending = (
      _selected_force_steer_pending(chat, body)
      if body.force_steer else None
    )
    if body.force_steer and selected_force_pending is None:
      return _not_steered_response(chat_id)

    # Mid-turn steering:
    #   - ordinary sends require the chat's opt-in flag;
    #   - direct_steer requests this new composer row explicitly;
    #   - force_steer converts named already-queued rows.
    # Every new-message path reserves the row durably before provider delivery.
    # Each live handle admits those rows immediately, then owns provider
    # settlement and the eventual transcript cut outside this queue lock.
    provider = chat.provider or "claude"
    if (
      is_chat_running(chat_id)
      and not questions.is_waiting(chat_id)
      and (
        body.force_steer
        or body.direct_steer
        # Hidden sends are product control carriers, not owner-authored course
        # corrections.  They must keep their queue boundary even when the
        # owner has enabled automatic steering; explicit internal direct/force
        # steering above remains available for the few flows that own it.
        or (not body.hidden and _steer_enabled(chat))
      )
      and (
        body.force_steer
        or body.direct_steer
        # Held rows count here on purpose: steering past them would never
        # release them, while a queued owner message releases them at its turn.
        or not chat.pending_messages
      )
      and has_live_steerable_turn(chat_id, provider)
      and _browser_may_steer_run(db, chat_id, principal)
      and (
        principal.browser_grant_id is None
        or not body.force_steer
        or all(row.get("_browser_grant_id") == principal.browser_grant_id
               for row in (selected_force_pending or []))
      )
    ):
      # Every provider delivery names a row already durable in pending.
      user_msg = _user_message_from_body(chat, body)
      if body.force_steer:
        user_msgs = _user_messages_from_pending(
          selected_force_pending or [], user_msg,
        )
        consume_cids = list(body.consume_pending_cids or [])
        steer_content = user_msg["content"]
        reserved = None
      else:
        reserved = await _append_to_pending(
          chat, body, db, initiated_by_app_id=principal.app_id,
          browser_grant_id=principal.browser_grant_id,
          restore_archived=restore_archived,
          owner_input=is_owner_input_principal(principal),
        )
        db.expire(chat)
        reserved_cid = cid_of(reserved)
        user_msgs = [reserved]
        consume_cids = [reserved_cid] if reserved_cid is not None else []
        steer_content = reserved.get("content", "")
      if body._helper_owner_message:
        # The provider's copy puts the owner's words in the owner block.
        steer_content = owner_message_for_helper(steer_content)
      if is_owner_input_principal(principal) and not body.hidden:
        # The owner wrote into a running turn while requests are open, as a new
        # turn's start says too: the agent settles what the message answers, by
        # key. The running context holds the requests it asked, so the keys are
        # enough. Read now, so they are the ones this message lands beside; only
        # the provider's copy is framed. The message is written instead of
        # answering only when the writer found an open request shown to the
        # owner as it accepted the message (`_past_request_card`); one recorded
        # earlier in this turn has not been shown yet. A helper chat records no
        # requests, so it never gets this list.
        from app.owner_input_requests import build_open_requests_context
        requests_text = build_open_requests_context(
          db, chat_id, full=False,
          owner_wrote_instead=any(row.get("_past_request_card") for row in user_msgs),
        )
        if requests_text:
          steer_content = f"{requests_text}\n\n{steer_content}"
      if questions.is_waiting(chat_id):
        # A new-message steer awaits AppendPending above. A question can
        # register during that actor round-trip even though the entry gate was
        # clear, so re-check immediately before touching the provider channel.
        steered = False
      else:
        try:
          steered = await steer_into_active_turn(
            provider, chat_id, steer_content,
            user_msgs, consume_cids,
          )
        except Exception:
          # A failed delivery leaves the reserved row pending.
          steered = False
      if steered:
        # Nothing has been converted yet: the handle owns provider settlement,
        # then commits + publishes the authoritative cut. Echo the durable
        # queue exactly as it stands so the client can retain the accepted row
        # through this deferred window.
        return _steered_response(
          chat_id, list(chat.pending_messages or []), chat.pending_revision,
          cut_deferred=True,
        )
      if body.force_steer:
        return _not_steered_response(chat_id)
      # A failed new-message steer reports its existing reservation as queued.
      db.expire(chat)
      remaining = list(chat.pending_messages or [])
      try:
        position = (
          [cid_of(m) for m in remaining].index(cid_of(reserved)) + 1
        )
      except ValueError:
        position = len(remaining)
      return _queued_response(reserved, position, chat.pending_revision)
    if body.force_steer:
      return _not_steered_response(chat_id)

    new_msg = await _append_to_pending(
      chat, body, db, initiated_by_app_id=principal.app_id,
      browser_grant_id=principal.browser_grant_id,
      restore_archived=restore_archived,
      owner_input=is_owner_input_principal(principal),
    )
    started_message = None

    if not is_chat_running(chat_id):
      # Stale pending — try to claim and drain. mark_starting prevents
      # a duplicate spawn if a concurrent request already started one
      # (e.g., two stale-pending POSTs racing).
      if mark_starting(chat_id):
        try:
          # The drained turn gets its own run_token: PromotePending sets
          # its run marker under it, and the spawned runner reuses it.
          drain_token = alloc_run_token()
          next_messages, next_user, next_session_id = (
            await chat_queue.promote_pending_messages_locked(
              db,
              chat_id,
              drain_token,
            )
          )
          if next_user:
            started_message = next_user
            get_system_broadcast().publish({
              "type": "chat_run_started",
              "chatId": chat_id,
            })
            _schedule_continuation(
              chat_id=chat_id,
              messages=next_messages,
              session_id=next_session_id,
              provider_id=chat.provider,
              next_user=next_user,
              run_token=drain_token,
            )
          else:
            # Nothing to promote (empty queue / queue race) — release. A
            # MALFORMED head no longer lands here: it raises in the actor and
            # is handled by the `except` below (→ FAILED_LEAVE_MARKER).
            discard_starting(chat_id)
        except chat_queue.PendingAdmissionBlocksPromotion as exc:
          discard_starting(chat_id)
          if exc.reason == "activation":
            raise HTTPException(409, detail="This chat is waiting for its platform changes to load.") from exc
          raise _pending_question_open_conflict()
        except Exception:
          discard_starting(chat_id)
          raise

    # Re-read pending after the potential promote so the reported
    # position reflects the user-visible queue (excludes the message
    # that just became the active turn). expire() drops the identity-map
    # copy so this read reflects the actor's committed write.
    db.expire(chat)
    remaining = list(chat.pending_messages or [])
    try:
      position = [m.get("ts") for m in remaining].index(new_msg["ts"]) + 1
    except ValueError:
      # Queue-collapse recovery consumed the message we just appended into
      # the newly-started combined turn. Tell the client to connect to the
      # stream instead of keeping a queued chip that no longer exists.
      position = 0
    if position == 0:
      payload = {"status": "started"}
      if started_message is not None:
        payload["message"] = started_message
      return JSONResponse(status_code=202, content=payload)
    return _queued_response(
      new_msg,
      position,
      chat.pending_revision,
      started=started_message is not None,
      message=started_message,
    )

  if not mark_starting(chat_id):
    if manual_resume:
      raise HTTPException(409, detail={
        "code": "recovery_changed",
        "message": "The chat cannot resume while Möbius is restarting. Try again when it reconnects.",
      })
    new_msg = await _append_to_pending(
      chat, body, db, initiated_by_app_id=principal.app_id,
      browser_grant_id=principal.browser_grant_id,
      restore_archived=restore_archived,
      owner_input=is_owner_input_principal(principal),
    )
    return _queued_response(
      new_msg, len(chat.pending_messages), chat.pending_revision,
    )

  # From here until spawn_chat_turn, any exception must discard the
  # starting guard — otherwise the chat_id stays in the set forever and
  # the chat is stuck "starting" until process restart.  run_chat's
  # outer finally only fires after the task is scheduled.
  try:
    # The initial-send write — append the user message, set the title +
    # provider on the first message, AND set the run marker — is one
    # atomic actor command (StartTurn). Keyed on this turn's run_token,
    # which the spawned runner reuses, so the marker StartTurn sets
    # matches the runner's streaming/terminal writes. Building the user
    # message (uploads notice, attachments, ts) stays on the route; the
    # actor owns the JSON-blob mutation.
    from app.chat import current_run_generation
    # Capture the run generation BEFORE the StartTurn await. A Stop that
    # lands during the await bumps the generation, clears the marker, and
    # releases _starting (stop_chat_for, while no live handle is registered
    # yet). Reading the generation AFTER the ack (as this code once did)
    # would adopt Stop's bumped value, so the spawned run_chat's run_gen
    # would MATCH current and the already-stopped turn would run anyway —
    # with no durable marker (Stop cleared it), invisible to crash
    # recovery. Capturing here + revalidating after the ack closes that
    # window; a Stop that lands AFTER the spawn is caught by run_chat's own
    # generation guard.
    start_gen = current_run_generation(chat_id)
    if manual_resume:
      run_token = manual_run_token
    else:
      run_token = alloc_run_token()
    user_msg = _user_message_from_body(chat, body)
    # An app-owned chat chooses its provider when the app creates the chat.
    # Preserve that explicit contract through the first StartTurn instead of
    # replacing it with whichever provider the owner most recently selected
    # in an unrelated chat. Owner-created empty chats deliberately retain the
    # live-default behavior documented by create_chat.
    default_provider = next_execution_provider
    initial_agent_settings = None
    if not manual_resume and not _coerce_chat_settings(chat).get("model"):
      initial_agent_settings = {
        key: selected_settings[key]
        for key in ("model", "effort", "effort_by_provider")
        if key in selected_settings
      }

    ack = get_writer().submit(
      StartTurn(
        chat_id=chat_id,
        run_token=run_token,
        user_msg=user_msg,
        title_source=body.content,
        default_provider=default_provider,
        initial_agent_settings=initial_agent_settings,
        remember_owner_model_use=_owner_model_use_send(principal, body),
        initiated_by_app_id=principal.app_id,
        browser_grant_id=principal.browser_grant_id,
        restore_archived=restore_archived,
        owner_input=is_owner_input_principal(principal),
        resume_run_id=body.resume_run_id,
        resume_goal_id=body.resume_goal_id,
        resume_goal_revision=body.resume_goal_revision,
        scoped_start=body._scoped_start,
        allow_low_storage=body.allow_low_storage,
      )
    )
    # StartTurn returns the agent history (schemas.ChatMessage list built
    # exactly as the pre-C2 inline path), the session_id, and the
    # provider it set/kept. Awaited so the user message + run marker are
    # durable before the background task starts (the chat list reflects
    # the send immediately, and run_chat sees the marker).
    try:
      result = await await_ack(ack)
    except ScopedStartRefused:
      raise
    except Exception as exc:
      raise _message_persist_unavailable(exc, chat_id=chat_id) from exc
    if isinstance(result, StartTurnRecoveryChanged):
      raise HTTPException(409, detail={
        "code": "recovery_changed",
        "message": "This interrupted turn has already been continued. Refresh the chat to see its current state.",
      })
    if isinstance(result, StartTurnBlockedByPendingQuestion):
      # The question opened after the route's early check but before the
      # actor-owned transition. The outer cleanup releases this route's claim.
      raise _pending_question_open_conflict()
    if result.get("duplicate"):
      # The first POST committed but its acknowledgement was lost. The actor
      # found this cid in durable state, so the retry is complete without a
      # new run. Release the speculative route claim before responding.
      discard_starting(chat_id)
      if result.get("duplicate_location") == "pending":
        pending = list(result.get("pending") or [])
        existing = result.get("message") or user_msg
        try:
          position = [cid_of(row) for row in pending].index(cid_of(existing)) + 1
        except ValueError:
          position = len(pending)
        return _queued_response(existing, position, result["pending_revision"])
      return JSONResponse(
        status_code=200,
        content={
          "status": "duplicate",
          **(
            {} if result.get("duplicate_location") == "control"
            else {"message": result.get("message") or user_msg}
          ),
          "running": is_chat_running(chat_id),
        },
      )
    msgs = result["history"]
    session_id = result["session_id"]
    provider = result["provider"]
    record_memory_checkpoint_once(
      "chat_history_first_prepared",
      chat_id=chat_id,
      provider=provider,
      history_messages=len(msgs),
    )

    if current_run_generation(chat_id) == start_gen:
      # No Stop raced during the StartTurn commit. Create the broadcast
      # before spawning so the stream endpoint can subscribe without a
      # race, then spawn the turn keyed on the generation we captured.
      bc = create_broadcast(chat_id)  # noqa: F841 — registered in global registry
      get_system_broadcast().publish({
        "type": "chat_run_started",
        "chatId": chat_id,
      })
      spawn_chat_turn(
        run_chat(
          msgs, chat_id=chat_id, session_id=session_id,
          provider_id=provider, run_gen=start_gen,
          attachments=body.attachments, timezone=body.timezone,
          viewport=body.viewport, run_token=run_token,
        ),
        chat_id=chat_id,
      )
    else:
      # A Stop raced during the StartTurn commit: it bumped the generation,
      # cleared the marker, and released _starting. The user message is
      # durable (StartTurn committed it) and the chat is now idle. Do NOT
      # spawn — running the already-stopped turn here would leave no durable
      # marker. Release _starting (idempotent — Stop already did) and let
      # the response fall through; the client's reconnect gets a 204 (no
      # active broadcast) and refreshes the now-idle, message-saved chat.
      discard_starting(chat_id)
  except Exception:
    discard_starting(chat_id)
    raise

  return JSONResponse(
    status_code=202,
    content={
      "status": "started",
      **({} if manual_resume else {"message": user_msg}),
    },
  )


# ---- Answering the owner's requests -------------------------------------------

def _request_changed(exc) -> HTTPException:
  return HTTPException(status_code=409, detail={
    "code": exc.code, "message": str(exc),
    **({"request_ids": exc.request_ids} if hasattr(exc, "request_ids") else {}),
  })


def _owner_requests_now(db: Session, chat_id: str) -> list[dict]:
  from app.owner_input_requests import owner_requests

  db.expire_all()
  chat = db.get(models.Chat, chat_id)
  return owner_requests(db, chat) if chat is not None else []


@router.post(
  "/{chat_id}/input-requests/answers",
  status_code=202,
  dependencies=[Depends(reject_cross_site)],
)
async def answer_owner_requests(
  body: schemas.OwnerRequestAnswers,
  chat_id: str,
  principal: Principal = Depends(get_chat_view_principal),
  db: Session = Depends(get_db),
):
  """Answer some or all of the chat's open requests, by id and revision.

  The answers and the one hidden continuation that carries them to the agent
  commit together (`AppendPending.owner_answers`); the continuation starts a
  turn now, or waits behind the running one. Refused whole, with nothing
  written, when any item names a request no longer offered at that revision.
  Any participant that can read the chat may answer a question; only the
  owner settles an approval or a restart. A retry with the same ``cid`` is
  acknowledged without a second answer.
  """
  require_chat_embed_operation(principal, "chat:send")
  owner = is_owner_input_principal(principal)
  restore = principal.scope == "owner" and owner
  chat = get_active_chat_for_principal(db, chat_id, principal)
  was_archived = bool(restore and chat.archived_at)
  if body.attachments and not owner:
    # As on a card: another participant answers, but attaches nothing.
    raise HTTPException(status_code=409, detail={
      "code": "answer_invalid", "message": "Only the owner attaches files to an answer.",
    })
  attachments = _canonical_question_attachments(
    chat, body.attachments, request_ids={item.request_id for item in body.answers},
  )
  user_msg = {
    "role": "user", "hidden": True, "kind": "continuation",
    "continuation_reason": "question_answer",
    "content": _content_with_uploads(chat, "", attachments),
    "ts": int(time.time() * 1000),
    **({"cid": body.cid} if body.cid else {}),
    **({"attachments": attachments} if attachments else {}),
  }
  ensure_user_cid(user_msg)
  from app.owner_input_requests import RequestError
  try:
    async with chat_queue.get_transition_lock(chat_id), chat_queue.get_lock(chat_id):
      running = is_chat_running(chat_id)
      if not running and not await _model_available_for_queued_start(chat):
        raise _model_selection_required_conflict()
      if running:
        # Answered while that run writes below the block: its record belongs
        # where the block was then, not after the run's reply.
        run = (db.query(models.ChatRun.id)
               .filter(models.ChatRun.chat_id == chat_id, models.ChatRun.status == "running")
               .order_by(models.ChatRun.started_at.desc()).first())
        if run is not None:
          user_msg["answered_during_run"] = run.id
      try:
        result = await await_ack(get_writer().submit(AppendPending(
          chat_id=chat_id, run_token="", user_msg=user_msg, front=True,
          owner_answers=[item.model_dump() for item in body.answers],
          answer_site_run_id=body.answer_site_run_id,
          initiated_by_app_id=principal.app_id,
          browser_grant_id=principal.browser_grant_id,
          owner_input=owner, restore_archived=restore,
        )))
      except RequestError as exc:
        raise _request_changed(exc) from exc
      except Exception as exc:
        raise _message_persist_unavailable(exc, chat_id=chat_id) from exc
      started = None
      if not result.get("duplicate") and not is_chat_running(chat_id):
        try:
          started = await start_queued_owner_continuation(chat_id, db)
        except chat_queue.PendingAdmissionBlocksPromotion:
          # Durable and queued; the blocking admission (a restart, a
          # barrier) releases it as it would any queued message.
          started = None
  finally:
    if was_archived:
      db.rollback()
      chat = get_active_chat_for_principal(db, chat_id, principal)
      if chat.archived_at is None:
        chat_archive.publish_archive_changed(chat)
  from app.chat import publish_owner_requests_changed
  publish_owner_requests_changed(chat_id)
  return JSONResponse(status_code=202, content={
    "status": "duplicate" if result.get("duplicate") else "started" if started else "queued",
    "answer_turn": "none" if result.get("duplicate") else "new" if started else "queued",
    "message": started or result["stored"],
    "requests": _owner_requests_now(db, chat_id),
    "block_run_id": db.get(models.Chat, chat_id).owner_block_run_id,
    "requests_version": db.get(models.Chat, chat_id).owner_requests_version,
  })


@router.post(
  "/{chat_id}/input-requests/{request_id}/restart",
  status_code=202,
  dependencies=[Depends(reject_cross_site)],
)
async def press_restart_request(
  body: schemas.RestartRequestPress,
  chat_id: str,
  request_id: str,
  principal: Principal = Depends(get_chat_view_principal),
  db: Session = Depends(get_db),
):
  """Restart now on an open restart request, dispatched at most once.

  Only the owner presses it. The writer approves the request's activation
  wait and answers it in one commit and dispatches only on that commit; a
  repeat finds the recorded press. It is not a message: no ordinary send
  check (queueing, a running turn, model admission) guards anything it needs.
  """
  require_chat_embed_operation(principal, "chat:send")
  if not is_owner_input_principal(principal):
    raise HTTPException(403, detail="Only the owner can restart Möbius.")
  chat = get_active_chat_for_principal(db, chat_id, principal)
  async with chat_queue.get_transition_lock(chat_id), chat_queue.get_lock(chat_id):
    try:
      result = await await_ack(get_writer().submit(PressRestartRequest(
        chat_id=chat_id, request_id=request_id, revision=body.revision,
        restore_archived=principal.scope == "owner" and bool(chat.archived_at),
      )))
    except RestartCardStateChanged as exc:
      raise HTTPException(status_code=409, detail={
        "code": "request_changed", "message": "This restart is no longer offered.",
        "request_ids": [request_id],
      }) from exc
    except RestartCardActionConflict as exc:
      raise HTTPException(status_code=409, detail={
        "code": "restart_unavailable", "message": str(exc),
      }) from exc
    except Exception as exc:
      log.exception("Restart press failed chat_id=%s request_id=%s", chat_id, request_id)
      raise HTTPException(
        status_code=503, detail="Möbius could not save that Restart choice. Please try again.",
      ) from exc
  from app.chat import publish_owner_requests_changed
  publish_owner_requests_changed(chat_id)
  background = None
  if result["dispatch"]:
    async def execute_restart() -> None:
      from app.restart_util import restart_this_worker
      await restart_this_worker()
    background = BackgroundTask(execute_restart)
  return JSONResponse(status_code=202, content={
    "status": result["status"], "requests": _owner_requests_now(db, chat_id),
    "block_run_id": db.get(models.Chat, chat_id).owner_block_run_id,
    "requests_version": db.get(models.Chat, chat_id).owner_requests_version,
  }, background=background)


@router.post(
  "/{chat_id}/input-requests/mute",
  dependencies=[Depends(reject_cross_site)],
)
async def mute_owner_requests(
  body: schemas.OwnerRequestsMute,
  chat_id: str,
  principal: Principal = Depends(get_chat_view_principal),
  db: Session = Depends(get_db),
):
  """Mute or unmute the open requests shown, by id and revision.

  Only whether they need the owner changes (the drawer's marker, a waiting
  status): they stay open and answerable as they are, and the agent is not
  told. A request since closed or reworded is left as it is. Only the owner
  mutes, never a shared browser guest: it is the owner's attention.
  """
  require_chat_embed_operation(principal, "chat:send")
  if not is_owner_input_principal(principal) or principal.browser is not None:
    raise HTTPException(403, detail="Only the owner can mute these questions.")
  get_active_chat_for_principal(db, chat_id, principal)
  try:
    changed = await await_ack(get_writer().submit(MuteOwnerRequests(
      chat_id=chat_id, muted=body.muted,
      requests=tuple((item.request_id, item.revision) for item in body.requests),
    )))
  except Exception as exc:
    log.exception("Mute failed chat_id=%s", chat_id)
    raise HTTPException(status_code=503, detail="Möbius could not save that. Please try again.") from exc
  if changed:
    from app.chat import publish_owner_requests_changed
    publish_owner_requests_changed(chat_id)
  chat = db.get(models.Chat, chat_id)
  return {
    "requests": _owner_requests_now(db, chat_id),
    "block_run_id": chat.owner_block_run_id,
    "requests_version": chat.owner_requests_version,
  }


@router.delete(
  "/{chat_id}/pending/{cid}",
  status_code=200,
  dependencies=[Depends(reject_cross_site)],
)
async def cancel_pending_message(
  chat_id: str,
  cid: str,
  principal: Principal = Depends(get_owner_or_chat_embed_principal),
  db: Session = Depends(get_db),
):
  """Removes a queued (not-yet-started) user message from the pending
  queue. Identifies the message by its stable `cid` (client-minted, or a
  `legacy-<ts>` derivation for pre-cid rows).

  Returns the updated pending queue so the client can reconcile any
  drift (e.g. the backend promoted a message into the active turn
  between the user clicking X and the DELETE landing).
  """
  # Existence check only — the actor's CancelPending does the RMW. The
  # 404 here keeps the route's contract (unknown / deleted chat → 404).
  if principal.scope == "app":
    raise HTTPException(status_code=403, detail="App token is not valid here.")
  require_chat_embed_operation(principal, "chat:send")
  require_nondelegated_owner_control(principal)
  require_active_chat_access(db, chat_id, principal)

  # The actor's CancelPending removes the matching cid and commits — the
  # SOLE runtime mutator of pending_messages, so a DELETE racing a
  # concurrent POST/promote can't lost-update. Returns the remaining
  # queue so the client can reconcile drift (e.g. the backend promoted a
  # message into the active turn between the click and the DELETE).
  # Cancelling can release the row's uploads, so it holds the same per-chat
  # lock as admission, upload and discard while the writer commits.
  async with chat_queue.get_lock(chat_id):
    result = await await_ack(get_writer().submit(
      CancelPending(chat_id=chat_id, run_token="", cid=cid)
    ))
  return {
    "pending_messages": result["pending"],
    "pending_revision": result["pending_revision"],
  }


@router.patch(
  "/{chat_id}/pending/{cid}",
  status_code=200,
  dependencies=[Depends(reject_cross_site)],
)
async def update_pending_message(
  chat_id: str,
  cid: str,
  body: schemas.PendingMessageUpdate,
  principal: Principal = Depends(get_owner_or_chat_embed_principal),
  db: Session = Depends(get_db),
):
  """Edit text and add uploaded files to a still-queued row, in place.

  Text and canonical attachment references commit together under the same
  lock as upload/discard and message admission. Existing files are kept.
  """
  if principal.scope == "app":
    raise HTTPException(status_code=403, detail="App token is not valid here.")
  require_chat_embed_operation(principal, "chat:send")
  require_nondelegated_owner_control(principal)
  async with chat_queue.get_lock(chat_id):
    db.rollback()  # Read the queue after the lock, not the auth read snapshot.
    chat = get_active_chat_for_principal(
      db, chat_id, principal,
      load_fields=(models.Chat.uploads, models.Chat.pending_messages, models.Chat.pending_revision),
    )
    row = next((m for m in chat.pending_messages or [] if cid_of(m) == cid), None)
    if row is None:
      return {
        "updated": False,
        "pending_messages": chat.pending_messages or [],
        "pending_revision": chat.pending_revision,
      }
    content = body.content.strip()
    attachments = list(row.get("attachments") or [])
    existing = attachment_names(attachments)
    uploads = {item.get("name"): item for item in (chat.uploads or [])}
    for name in dict.fromkeys(body.add_attachments):
      upload = uploads.get(name)
      if upload is None or upload_file(chat_id, name) is None:
        raise HTTPException(409, detail=f"{name or 'An attached file'} is no longer available. Attach it again.")
      if name not in existing:
        attachments.append({key: upload[key] for key in ("name", "size", "mime_type")})
    if not content and not attachments:
      raise HTTPException(status_code=422, detail="Queued message cannot be empty.")
    content = _content_with_uploads(chat, content, attachments)
    result = await await_ack(get_writer().submit(
      UpdatePending(
        chat_id=chat_id, run_token="", cid=cid, content=content,
        attachments=attachments if body.add_attachments else None,
        # A guest's rewrite cannot run as the owner's input either.
        owner_input=(
          is_owner_input_principal(principal) and principal.browser is None
        ),
        browser_grant_id=principal.browser_grant_id,
      )
    ))
  if result.get("refused"):
    raise HTTPException(
      status_code=403,
      detail="Only the owner can edit a held queued message or another sender's.",
    )
  return {
    "updated": result["updated"],
    "pending_messages": result["pending"],
    "pending_revision": result["pending_revision"],
  }


@router.get("/{chat_id}/stream")
async def stream_chat(
  request: Request,
  chat_id: str,
  snapshot: bool = Header(False, alias="X-Mobius-Stream-Snapshot"),
  principal: Principal = Depends(get_chat_view_principal),
  db: Session = Depends(get_db),
):
  """SSE endpoint: subscribes to the chat's broadcast and streams events.

  Snapshot-capable clients receive the live sink's current assistant items plus
  the small set of replay-safe control facts that are not represented there;
  older clients receive the full prior event log. Both then stream only new
  events until completion or disconnect. Keepalive comments are sent every
  30 s to prevent proxy timeouts.

  Same actor gate as send_message: owner streams any chat; an app token
  streams only a chat it created (403 otherwise). The ownership check
  runs against the DB row up front so an app can't read another chat's
  event stream by guessing its id, even though the events themselves
  flow from the in-memory broadcast.
  """
  # Gate before touching the broadcast. Raises 404 (missing/deleted) or
  # 403 (app token, foreign chat) — matching send_message's surface.
  require_chat_embed_operation(principal, "chat:stream")
  await run_settled(require_active_chat_access, db, chat_id, principal)
  embed_session_id = (
    principal.embed_session_id if principal.scope == "chat_embed" else None
  )

  # Release the DB connection before the stream loop. Like the shell SSE
  # in notify.py, this StreamingResponse would otherwise pin a pooled
  # connection for the whole life of the stream (FastAPI defers get_db's
  # teardown until the body finishes), and enough concurrent chat streams
  # would exhaust the Postgres QueuePool. The gate above is the only DB
  # use here; the generator never touches `db`.
  db.close()

  bc = get_broadcast(chat_id)
  if bc is None:
    # No broadcast either because none was ever created or because the
    # completed-broadcast TTL (30s) elapsed. The third case is a real
    # race: a continuation is being scheduled and the client reconnect
    # lands in the gap. Hard to fix without restructuring the
    # broadcast lifecycle; logging makes it visible if it gets noisy.
    log.debug(
      "stream subscribe: no broadcast for chat_id=%s "
      "(likely between turns or TTL)", chat_id,
    )
    return Response(status_code=204)

  async def generate():
    # Subscribe INSIDE the generator, before the try, so it pairs with
    # the `finally: bc.unsubscribe(queue)` below across the generator's
    # whole lifecycle. If we subscribed at the endpoint (before building
    # the StreamingResponse) and the client disconnected before the
    # generator's body ever ran, the finally would never fire and the
    # queue would leak in bc.subscribers until the broadcast completed.
    # subscribe() is synchronous (snapshots the event_log and registers
    # the queue with no await in between), so the catch-up burst still
    # captures exactly the events present when this subscriber attaches.
    catch_up, queue = bc.subscribe()
    snapshot_state = (
      active_sink_stream_snapshot(chat_id, bc) if snapshot else None
    )
    if snapshot_state is not None:
      catch_up = [
        event for event in catch_up
        if event.get("type") in _SNAPSHOT_REPLAY_EVENT_TYPES
      ]
    last_embed_auth_check = 0.0

    def embed_session_active() -> bool:
      nonlocal last_embed_auth_check
      if embed_session_id is None:
        return True
      now_mono = time.monotonic()
      if now_mono - last_embed_auth_check < 1.0:
        return True
      last_embed_auth_check = now_mono
      return chat_embed_session_is_active(embed_session_id)
    try:
      if not embed_session_active():
        return
      if snapshot_state is not None:
        yield _sse({"type": "stream_snapshot", **snapshot_state})
      # Send all events buffered before this client connected.
      has_done = False
      for event in catch_up:
        yield _sse(event)
        if event.get("type") == "done":
          has_done = True

      # Signal the client that catch-up is complete and live events follow.
      # The client uses this to switch from instant rendering to typewriter.
      # Include the server clock at replay completion. Thinking deltas retain
      # their original server timestamps in the broadcast log; the frontend
      # uses this marker to restore the quiet interval after the last delta
      # instead of restarting the visible timer when a chat remounts.
      yield _sse({"type": "catch_up_done", "ts": int(time.time() * 1000)})

      # If the broadcast already finished and the catch-up included the
      # done event, we're done — no need to wait on the live queue.
      if not bc.running and has_done:
        return

      # If the broadcast already finished but the catch-up had no done
      # event, synthesise one so the client unblocks.
      if not bc.running and not has_done:
        yield _sse({"type": "done"})
        return

      # Stream live events from the queue.
      while True:
        if not embed_session_active():
          return
        if await request.is_disconnected():
          break

        try:
          event = await asyncio.wait_for(
            queue.get(), timeout=_KEEPALIVE_INTERVAL
          )
        except asyncio.TimeoutError:
          # Send a keepalive comment — invisible to EventSource clients
          # but keeps the TCP connection alive through proxies.
          yield ": keepalive\n\n"
          continue

        # None is the sentinel pushed by mark_completed().
        if event is None:
          break

        yield _sse(event)

        if event.get("type") == "done":
          break

    finally:
      bc.unsubscribe(queue)

  return StreamingResponse(
    revocable_browser_stream(generate(), principal),
    media_type="text/event-stream",
    headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
  )
