"""Agent edits to its chat's owner-input request list.

Editing the list never ends the turn and never shows the owner anything by
itself: publication belongs to the turn's end. Every response names what the
edit did and carries the complete open list; it adds no guidance, except the
follower result of an approval another chat owns.
"""

from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session

from app import models, owner_input_requests as requests, owner_typed_messages, platform_edit_mode
from app.database import get_db
from app.deps import (
  Principal, get_agent_run_principal, get_principal, refuse_app_agent, reject_cross_site,
  require_account_owner, require_owner_input_principal,
)
from app.agent_work_claims import claim_work
from app.resource_access import get_active_chat_for_principal

router = APIRouter(prefix="/api/chats", tags=["owner-input-requests"])


class RequestEdit(BaseModel):
  model_config = ConfigDict(extra="forbid")

  op: Literal["add", "update", "withdraw", "resolve", "list"]
  kind: Literal["question", "approval", "restart", "secret", "edit_mode"] | None = None
  key: str | None = Field(default=None, max_length=80)
  prompt: str | None = None
  context: str | None = None
  options: list[dict] | None = None
  multiple: bool | None = None
  links: list[dict] | None = None
  # question, in a shared chat: the one person it is for
  for_: str | None = Field(default=None, alias="for", max_length=40)
  # approval: the exact action it authorises, claimed when the request is added
  work_key: str | None = None
  # secret: the sealed card's prompts and its pre-authored local consumer
  title: str | None = None
  description: str | None = None
  fields: list[dict] | None = None
  command: list[str] | None = None
  cwd: str | None = None
  preset: Literal["owner_credentials"] | None = None
  blocks: dict | None = None
  # withdraw and resolve: why; an edit_mode request's add or update: what
  # the change is for
  reason: str | None = None
  answer: str | None = None
  source: str | None = None
  # edit_mode add, with its reason: the owner's own typed message in this
  # chat that asked for the Möbius change, which settles it for this chat
  # instead of a card
  owner_message: owner_typed_messages.OwnerMessageCitation | None = None

  def spec(self) -> dict:
    return self.model_dump(
      include={
        "kind", "prompt", "context", "options", "multiple", "links", "for_", "work_key",
        "title", "description", "fields", "command", "cwd", "preset",
        # An update names no kind, so its reason is an edit_mode reason
        # too; any other kind refuses it as a field it does not take.
        *(("reason",) if self.kind == requests.EDIT_MODE or self.op == "update" else ()),
      },
      exclude_none=True, by_alias=True,
    )


@router.get("/input-requests/approvals", dependencies=[Depends(require_account_owner)])
def list_open_approvals(
  principal: Principal = Depends(get_principal), db: Session = Depends(get_db),
):
  """The owner's own list of the approvals open in every chat. Never an
  agent's, an app's or a guest's: each asks and answers inside one chat."""
  require_owner_input_principal(principal)
  return requests.open_approvals(db)


@router.post("/{chat_id}/input-requests", dependencies=[Depends(reject_cross_site)])
def edit_input_requests(
  chat_id: str,
  body: RequestEdit,
  principal: Principal = Depends(get_agent_run_principal),
  db: Session = Depends(get_db),
):
  if principal.chat_id != chat_id:
    raise HTTPException(status_code=403, detail="Agent run belongs to another chat.")
  spec = _confined_spec(principal, chat_id, body.spec())
  chat = get_active_chat_for_principal(db, chat_id, principal, load_fields=())
  run = db.get(models.ChatRun, principal.run_id)
  if run is None or run.status != "running":
    raise HTTPException(status_code=409, detail="This agent turn is no longer current.")
  if body.op == "list":
    return requests.list_snapshot(db, chat_id)
  # Status approvals are platform-authored, exact-payload requests. An agent
  # cannot replace their words, choose their answer, or recycle their key.
  if body.op != "withdraw" and (body.key or "").startswith(("pr-status-", "pull-set-")):
    raise HTTPException(403, "This status approval is controlled by the platform.")
  # A shown request the agent withdrew, resolved or reworded changes the
  # owner's block at once (its commit publishes that); a new request waits
  # for the turn end.
  return _edit(db, chat, run, principal, body, spec)


def _edit(db: Session, chat: models.Chat, run: models.ChatRun, principal: Principal,
          body: RequestEdit, spec: dict) -> dict:
  chat_id = chat.id
  try:
    # An update may omit kind. A project that became shared can still hold
    # sensitive requests made by its earlier owner-only run, so authorize the
    # stored kind before add/revise, withdraw or resolve touches that row.
    if principal.app_agent is not None and body.key:
      existing = requests.open_request_by_key(db, chat_id, body.key)
      if existing is not None:
        existing_kind = requests.request_kind(existing)
        if existing_kind == requests.SECRET:
          refuse_app_agent(principal, "change a password or key request")
        if existing_kind == requests.RESTART:
          refuse_app_agent(principal, "change a platform restart request")
        if existing_kind == requests.EDIT_MODE:
          refuse_app_agent(principal, "change a request to change Möbius")
    if body.owner_message is not None:
      return _edit_mode_by_owner_message(db, chat, run, principal, body, spec)
    if body.op == "add":
      return _add(db, chat, run, principal, body, spec)
    if not body.key:
      raise requests.RequestError(f"{body.op} needs the request's key")
    if body.op == "update":
      # An update states only what changes; unstated content is kept.
      row, result = requests.revise_request(
        db, chat_id=chat_id, ref=body.key, spec=spec or None, blocks=body.blocks,
        goal_id=run.goal_id,
      )
      return _result(db, chat_id, result, row, revision=True)
    if body.op == "resolve" and body.source == "owner_message" and requests.find_open(
        db, chat_id, body.key).spec_json.get("kind") == requests.APPROVAL:
      return _settle_by_typed_words(db, principal, chat_id, body)
    if body.op == "resolve":
      row = requests.resolve_request(
        db, chat_id=chat_id, ref=body.key, answer=body.answer or "",
        source=body.source or "", reason=body.reason or "",
      )
      return _result(db, chat_id, "resolved", row)
    row, released = requests.withdraw(
      db, chat_id=chat_id, ref=body.key, reason=body.reason or "",
    )
    return {**_result(db, chat_id, "withdrawn", row),
            **({"released": released} if released is not None else {})}
  except requests.RequestError as exc:
    raise HTTPException(status_code=422, detail=str(exc)) from exc


def _settle_by_typed_words(db: Session, principal: Principal, chat_id: str, body: RequestEdit) -> dict:
  """The owner wrote their decision on this approval instead of ticking it."""
  row = requests.find_open(db, chat_id, body.key)
  read_at = row.updated_at
  cited = owner_typed_messages.verify(
    db, principal, owner_typed_messages.OwnerMessageCitation(chat_id=chat_id, request_id=row.id))
  requests.settle_by_typed_words(db, row, option=body.answer or "", cited=cited, unchanged_since=read_at)
  return _result(db, chat_id, "resolved", row)


def _result(db: Session, chat_id: str, result: str, row: models.OwnerInputRequest,
            *, revision: bool = False) -> dict:
  """What one edit did, and the complete open list it left."""
  return {
    "result": result, "key": row.key,
    **({"revision": row.revision} if revision else {}),
    **requests.open_snapshot(db, chat_id),
  }


def _confined_spec(principal: Principal, chat_id: str, spec: dict) -> dict:
  """A confined agent (an app's, or a shared project's) asks questions and
  approvals only.

  Its approval's claim stays inside its own app (or project) and chat, so it can never
  reserve owner work that another chat is about to do. A work_key copied
  from the list already carries that prefix and keeps it as it is. Secrets
  and restarts are refused here for supplied specs and by the stored-kind
  check in ``_edit`` for existing rows.
  """
  if principal.app_agent is None:
    return spec
  if spec.get("kind") == requests.SECRET:
    refuse_app_agent(principal, "ask for a password or key")
  if spec.get("kind") == requests.RESTART:
    refuse_app_agent(principal, "ask to restart Möbius")
  if spec.get("kind") == requests.EDIT_MODE:
    refuse_app_agent(principal, "ask to change Möbius")
  prefix = f"{principal.app_agent.subject}:chat:{chat_id}:"
  if isinstance(spec.get("work_key"), str) and not spec["work_key"].startswith(prefix):
    spec = {**spec, "work_key": prefix + spec["work_key"]}
  return spec


def _add(db: Session, chat: models.Chat, run: models.ChatRun, principal: Principal,
         body: RequestEdit, raw_spec: dict) -> dict:
  """Record one request; for a new approval, claim its exact action first.

  Everything that could refuse the request is checked before the claim, so a
  refused request never takes ownership of an action; a refusal that can
  only arise after it (a concurrent add of the same key for another action)
  releases the claim this call took. A chat that loses the claim to a peer
  (or finds the action completed) records nothing and gets the follower
  result instead.
  """
  key = requests.require_valid_key(body.key)
  acquired = None
  if requests.open_request_by_key(db, chat.id, key) is None:
    # A new request; one on an open key revises it as update does, and its
    # kind and action cannot change (`record_request`).
    spec = requests.normalize_spec(raw_spec)
    requests.normalize_blocks(body.blocks, task_ids=requests.goal_task_ids(db, run.goal_id))
    kind = requests.request_kind(spec)
    if kind == requests.SECRET and chat.created_by_app_id is not None:
      raise requests.RequestError("secure input is available only in owner chats")
    if kind == requests.EDIT_MODE and platform_edit_mode.agent_may_change_mobius():
      raise requests.RequestError("changing Möbius itself is already on; no request is needed")
    if kind == requests.RESTART:
      from app import restart_ledger
      if not restart_ledger.current_boot_id():
        raise HTTPException(status_code=409, detail={
          "code": "platform_source_is_not_loaded",
          "message": "Möbius is not running a restart-loadable platform boot.",
        })
    if kind == requests.APPROVAL:
      requests.require_can_add(db, chat.id, spec)
      try:
        claim = claim_work(
          db, owner_id=principal.owner.id, chat_id=chat.id, run_id=run.id,
          work_key=spec["work_key"], summary=spec["prompt"][:500],
        )
      except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
      if claim["state"] == "completed" or claim["owner_chat_id"] != chat.id:
        return {**_approval_follower_result(claim), **requests.open_snapshot(db, chat.id)}
      if claim["state"] == "claimed":
        acquired = spec["work_key"]
  try:
    row, result = requests.record_request(
      db, chat_id=chat.id, run_id=run.id, goal_id=run.goal_id,
      key=key, spec=raw_spec, blocks=body.blocks,
    )
  except requests.RequestError:
    if acquired is not None:
      _release_unrecorded_claim(db, chat.id, run.id, acquired)
    raise
  return _result(db, chat.id, result, row, revision=True)


def _edit_mode_by_owner_message(db: Session, chat: models.Chat, run: models.ChatRun,
                                principal: Principal, body: RequestEdit, spec: dict) -> dict:
  """The owner's own typed message in this chat asked for a Möbius change:
  verify it (as a guarded GitHub action does) and record it, which allows
  the change in this chat only and leaves the switch as it is."""
  if body.op != "add" or body.kind != requests.EDIT_MODE:
    raise requests.RequestError("owner_message is only for adding an edit_mode request")
  if body.owner_message.request_id is not None:
    raise requests.RequestError("words typed on a card do not allow Möbius changes; ask with edit_mode and a reason")
  if platform_edit_mode.agent_may_change_mobius():
    raise requests.RequestError("changing Möbius itself is already on; no request is needed")
  key = requests.require_valid_key(body.key)
  try:
    cited = owner_typed_messages.verify(db, principal, body.owner_message)
  except HTTPException as exc:
    raise HTTPException(exc.status_code, (
      f"{exc.detail} Ask with edit_mode and a reason instead, without owner_message."
    )) from exc
  row = requests.record_edit_mode_by_owner_message(
    db, chat_id=chat.id, run_id=run.id, goal_id=run.goal_id, key=key, spec=spec, cited=cited,
  )
  return {
    **_result(db, chat.id, "allowed_by_owner_message", row),
    "next_action": (
      "You may change Möbius in this chat and its helpers. Tell the owner you are "
      "changing Möbius because they asked, and that changing Möbius stays off for "
      "other chats (Settings › Customization)."
    ),
  }


def _release_unrecorded_claim(db: Session, chat_id: str, run_id: str, work_key: str) -> None:
  """Release the claim this run just took for an approval that was not
  recorded, unless an open request of this chat is for the same action."""
  db.rollback()
  if requests.stage_release_approval_claim(
    db, chat_id, work_key, run_id=run_id,
    outcome="The approval request it was claimed for was not recorded.",
  ):
    db.commit()


def _approval_follower_result(claim: dict) -> dict:
  """No request: another chat owns this exact action, or it already completed."""
  if claim["state"] == "completed":
    claim["next_action"] = (
      "No approval request was recorded and your turn continues. This exact "
      "action already completed; do not repeat it. Reconcile your Goal with "
      "the recorded outcome."
    )
  else:
    claim["next_action"] = (
      "No approval request was recorded and your turn continues. "
      f"{claim['owner_name']} owns this exact action and its approval. Do "
      "not request approval for or perform it yourself. Continue independent "
      "work and settle the overlapping plan task; your Goal stays yours."
    )
    if claim.get("follow_status") in ("followed", "result_owed"):
      claim["next_action"] += (
        " Your open Goal follows this acquisition and will receive its result."
      )
    else:
      claim["next_action"] += (
        " No Goal follow was created ("
        + str(claim.get("follow_status") or "no_open_top_level_goal")
        + "); tell your coordinator if this work belongs to its Goal."
      )
  return claim
