"""An installed app's own approvals: the owner's tick, proved to the app.

An app decides which of its agent tools need the owner's yes, and when. It
declares ``"owner_approval": true`` on the tool, and when a call needs one its
service answers with what the owner should read instead of acting::

    {"needs_approval": {"title": "Start a paid training run",
                        "facts": [{"label": "Cost", "value": "at most $4"}],
                        "links": [{"label": "...", "url": "https://..."}],
                        "state": {"estimate_id": "e1"}}}

The platform shows those words on its own approval card in the calling chat,
headed by the app's name, and tells the agent to wait. Once the owner has ticked it, the
agent makes the same call again and the service receives ``approval``
(``{"id", "approved_at", "state"}``) beside the arguments. Only the platform
can reach a service's tool paths, so that field is proof, which an agent's own
word never is. ``state`` is handed back unread: the app compares it with now
and may ask again if what the owner approved has changed.

A tick covers one installed version of one app, one tool and one exact set of
arguments, in one chat, and is used once, before the app is called: a call whose outcome was lost is never
repeated on the same approval.

What the app does with a yes, and what needs one, stays in the app. Nothing
here knows any app or action.
"""

from __future__ import annotations

import json
import re
from typing import Any
import uuid

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app import models, owner_input_requests as requests
from app.agent_work_claims import _goal_id
from app.deps import Principal, acts_for_guest
from app.owner_grants import sha256_json


MAX_FACTS = 20
MAX_TITLE_CHARS = 160  # a card's heading also holds the app's name
MAX_LABEL_CHARS = 80
MAX_CONTEXT_CHARS = 12_000
MAX_STATE_BYTES = 4_096
APPROVE, NOT_NOW = "Approve this exact action", "Not now"

NOT_THIS_CONVERSATION = (
  "This needs the owner's approval, which only a running turn of their own conversation can ask for: not a helper, "
  "an app's own agent, a turn a guest started or a conversation an app created. Nothing was done. A helper reports this to its parent, "
  "which can make the call itself."
)


class ApprovalError(ValueError):
  """An approval that cannot be asked, in words for the agent."""


def require_same_version(db: Session, app: models.App) -> None:
  """Refuse when the app was updated or removed since this call read it: one
  version's approval never reaches another, and an old version's late answer
  never replaces the new one's card."""
  live = db.query(models.App.runtime_revision, models.App.token_nonce).filter(
    models.App.id == app.id, models.App.deleted_at.is_(None)).first()
  if live is None or tuple(live) != (app.runtime_revision, app.token_nonce):
    raise ApprovalError(f"{app.name} was updated during this call, so nothing was done. Call the tool again.")


def _binding(app: models.App, tool: str, arguments: dict[str, Any]) -> str:
  """The one call a tick covers. The nonce changes when the app is reinstalled, the revision when its files change:
  the owner approved what the version that asked would do. Going back to that same version is that version."""
  return sha256_json({"v": 1, "app": app.id, "install": app.token_nonce, "revision": app.runtime_revision,
                      "tool": tool, "arguments": arguments})


def _key(app: models.App, tool: str, arguments: dict[str, Any]) -> str:
  """The same for every version of the app, so a new version's card replaces an open old one."""
  call = sha256_json({"app": app.id, "tool": tool, "arguments": arguments})
  return f"app-{tool[:40].replace('_', '-')}-{call[:32]}"


def _marked(row: models.OwnerInputRequest | None, binding: str) -> bool:
  """Whether this card is for exactly this call. One the agent reworded lost its mark and never is."""
  return row is not None and ((row.spec_json or {}).get("app_approval") or {}).get("binding") == binding


def _newest(db: Session, chat_id: str, app: models.App, tool: str,
            arguments: dict[str, Any]) -> models.OwnerInputRequest | None:
  """The chat's latest card for this call, when it is for exactly this version's."""
  row = db.query(models.OwnerInputRequest).filter_by(chat_id=chat_id, key=_key(app, tool, arguments)).order_by(
    models.OwnerInputRequest.created_at.desc(), models.OwnerInputRequest.id.desc()).first()
  return row if _marked(row, _binding(app, tool, arguments)) else None


def _receipt(row: models.OwnerInputRequest, exposed_name: str) -> dict[str, Any]:
  return {
    "state": "waiting_for_owner", "key": row.key,
    "note": (f"Nothing was done yet. The owner is asked on a card when this turn ends. If they choose “{APPROVE}”, "
             f"call {exposed_name} again with exactly these arguments and it runs once. If they choose “{NOT_NOW}”, "
             "do not call it again unless they ask. The card needs no work claim."),
  }


def waiting(db: Session, chat_id: str, app: models.App, tool: str, exposed_name: str,
            arguments: dict[str, Any]) -> dict[str, Any] | None:
  """The receipt of a card for this exact call that the owner has not answered yet."""
  row = _newest(db, chat_id, app, tool, arguments)
  return _receipt(row, exposed_name) if row is not None and row.status == "open" else None


def spend(db: Session, principal: Principal, app: models.App, tool: str,
          arguments: dict[str, Any]) -> dict[str, Any] | None:
  """Use the owner's tick for this exact call, or None when this caller has none to use."""
  if not _acts_for_owner(principal):
    return None
  row = _newest(db, principal.chat_id, app, tool, arguments)
  if row is None or not requests.owner_approved(row) or not requests.stage_approval_spent(db, row):
    return None
  approval = {"id": row.id, "approved_at": row.answered_at.isoformat() + "Z",
              "state": row.spec_json["app_approval"]["state"]}
  db.commit()
  return approval


def _acts_for_owner(principal: Principal) -> bool:
  """The owner's own agent: not an app, an app's agent, a helper or a shared-browser guest's turn."""
  return (principal.scope == "owner" and principal.app_id is None and principal.app_agent is None
          and principal.via_agent_chat is None and principal.delegation_id is None
          and not acts_for_guest(principal))


def _owner_conversation(db: Session, principal: Principal) -> bool:
  """The owner's own top-level conversation, in a turn that still runs. An app
  can show a conversation it created inside its own frame, where an answer
  does not prove the owner's hand. A turn stopped during the app's work would
  leave a card nobody is waiting for."""
  if not _acts_for_owner(principal):
    return False
  return db.query(models.ChatRun.id).join(models.Chat).filter(
    models.ChatRun.id == principal.run_id, models.ChatRun.status == "running",
    models.ChatRun.chat_id == principal.chat_id, models.Chat.deleted_at.is_(None),
    models.Chat.created_by_app_id.is_(None)).first() is not None


def _line(value: Any, name: str, limit: int) -> str:
  if not isinstance(value, str) or not value.strip() or len(value) > limit or len(value.splitlines()) > 1:
    raise ApprovalError(f"{name} must be one line of at most {limit} characters")
  return value.strip()


def _title(app: models.App, value: Any) -> str:
  """The card's heading, which opens with the app's name so its words never read as Möbius's own.
  The heading is drawn as Markdown, so neither part may hold a link."""
  title = _line(value, "title", MAX_TITLE_CHARS)
  if re.search(r"[\[\]<>]|://|www\.", title, re.IGNORECASE):
    raise ApprovalError("title must be plain words, without a web address, [ ] < or >; put pages in links")
  return f"{re.sub(r'[^\w .&+-]', '', app.name).strip() or app.slug}: {title}"


def _spec(app: models.App, binding: str, asked: Any) -> dict[str, Any]:
  if not isinstance(asked, dict) or not {"title"} <= set(asked) <= {"title", "facts", "links", "state"}:
    raise ApprovalError("needs_approval takes title, and optionally facts, links and state")
  facts = asked.get("facts") or []
  if not isinstance(facts, list) or len(facts) > MAX_FACTS or not all(
      isinstance(fact, dict) and set(fact) == {"label", "value"} and isinstance(fact["value"], str)
      for fact in facts):
    raise ApprovalError(f"facts must be at most {MAX_FACTS} objects of a label and a text value")
  # A value may hold a whole message. Its later lines are marked, so text an
  # agent wrote into it cannot pass for another fact.
  context = "\n".join([f"Asked by the installed app {app.name} ({app.slug})", *(
    f"{_line(fact['label'], 'a fact label', MAX_LABEL_CHARS)}: " + "\n│ ".join(fact["value"].splitlines())
    for fact in facts)])
  if len(context) > MAX_CONTEXT_CHARS:
    raise ApprovalError(f"facts must be at most {MAX_CONTEXT_CHARS} characters together")
  state = asked.get("state")
  if len(json.dumps(state).encode()) > MAX_STATE_BYTES:
    raise ApprovalError(f"state must be at most {MAX_STATE_BYTES} bytes")
  spec = requests.normalize_spec({
    "kind": requests.APPROVAL, "prompt": _title(app, asked["title"]),
    "options": [{"label": APPROVE}, {"label": NOT_NOW}], "links": asked.get("links"),
    "work_key": f"app-tool:{binding}",
  })
  # Set after normalizing, whose limit on context is for an agent's own prose.
  return {**spec, "context": context, "app_approval": {"app_id": app.id, "binding": binding, "state": state}}


def ask(db: Session, principal: Principal, app: models.App, tool: str, exposed_name: str,
        arguments: dict[str, Any], asked: Any) -> dict[str, Any]:
  """Record the app's approval for this exact call as a card in the calling chat."""
  binding = _binding(app, tool, arguments)
  require_same_version(db, app)
  try:
    spec = _spec(app, binding, asked)
    if not _owner_conversation(db, principal):
      raise ApprovalError(NOT_THIS_CONVERSATION)
    old = requests.open_request_by_key(db, principal.chat_id, _key(app, tool, arguments))
    if _marked(old, binding):
      return _receipt(old, exposed_name)
    if old is not None:
      requests.stage_platform_withdrawn(
        db, principal.chat_id, old, "The app was updated or the card was reworded; a new card asks again.")
    requests.require_can_add(db, principal.chat_id, spec)
  except requests.RequestError as exc:
    db.rollback()
    raise ApprovalError(str(exc)) from exc
  row = models.OwnerInputRequest(
    id=str(uuid.uuid4()), chat_id=principal.chat_id, created_by_run_id=principal.run_id,
    goal_id=_goal_id(db, principal.chat_id, principal.run_id), key=_key(app, tool, arguments), revision=1,
    spec_json=spec, blocks_json={}, status="open")
  db.add(row)
  try:
    db.commit()
  except IntegrityError:
    # The same call made twice at once: the other one's card is this one's too.
    db.rollback()
    row = _newest(db, principal.chat_id, app, tool, arguments)
    if row is None or row.status != "open":
      raise ApprovalError("This approval changed while it was being asked. Call the tool again.") from None
  return _receipt(row, exposed_name)
