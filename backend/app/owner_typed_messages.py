"""Messages the owner typed in their own session, citable as their approval.

The owner approves things in chat ("yes, merge it", or a standing "merge my
own PRs once an independent review is all clear"). A guarded GitHub action
may cite such a message, in the chat that takes the action, instead of an
approval card (github-workflows, "Chat-approved actions"). The server checks
provenance only; what the words mean is the agent's judgement.

Provenance is a server-only stamp on the stored message itself
(``_owner_typed``): an HMAC under the installation's secret key over the
chat, the message's identity, the owner and the exact words. The chat writer
adds it in the commit that accepts the message, only when the route found the
send to be the owner's own (``deps.is_owner_typed_principal``), and strips
any stamp a caller supplied. A client cannot forge one, a copy into another
chat or another installation does not verify, a rewrite of the words breaks
it, and it lives and dies with its row: a cancelled, deleted, compacted or
replaced row takes it along, and a later send reusing the identity carries
no stamp. An owner's edit of a queued message they typed re-stamps the new
words; any other edit drops the stamp.
"""

from __future__ import annotations

import hashlib
import json
import hmac

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import select
from sqlalchemy.orm import Session

from app import models
from app.chat_message_content import strip_upload_augmentation
from app.timeutil import now_naive_utc

STAMP = "_owner_typed"
# What an approval record keeps of the cited words, for the owner and audit.
EXCERPT_CHARS = 500

NOT_ACTING_CHAT = ("Only a message in this conversation can approve its action. Ask the owner here, "
                   "or with an approval card.")
NOT_READABLE = "The cited message is not in a chat you can read."
NOT_FOUND = "The cited message is not in this chat's transcript yet."
AMBIGUOUS = "More than one message has that cid. Cite it by its index instead."
NOT_OWNER_TYPED = ("The cited message was not typed by the owner in their own session, "
                   "or it changed since. Ask with an approval card instead.")
NO_WORDS = "The cited message is only attached files. Ask with an approval card instead."


class OwnerMessageCitation(BaseModel):
  """One transcript message: its chat and its ``cid``, or its 0-based position."""
  model_config = ConfigDict(extra="forbid")
  chat_id: str = Field(min_length=1, max_length=64)
  cid: str | None = Field(default=None, min_length=1, max_length=128)
  index: int | None = Field(default=None, ge=0)

  @model_validator(mode="after")
  def one_reference(self):
    if (self.cid is None) == (self.index is None):
      raise ValueError("owner_message names the message by exactly one of cid or index")
    return self


def content_sha256(content: str) -> str:
  return hashlib.sha256(content.encode("utf-8", "surrogatepass")).hexdigest()


def _plain_owner_text(body) -> str | None:
  """The words of a plain, visible user message no agent queued; None otherwise.

  Hidden product carriers, continuations (question answers, resumes),
  agent-queued rows and every non-user row are excluded.
  """
  if (not isinstance(body, dict) or body.get("role") != "user" or body.get("hidden")
      or body.get("kind") is not None or body.get("_agent_input")):
    return None
  content = body.get("content")
  return content if isinstance(content, str) and content.strip() else None


def _mac(chat_id: str, cid: str, owner_id: int, typed_at: str, digest: str) -> str:
  """The stamp's MAC over a canonical JSON array, so no two field tuples share an input."""
  from app.config import get_settings
  signed = json.dumps(["mobius-owner-typed", 2, chat_id, cid, owner_id, typed_at, digest],
                      separators=(",", ":"), ensure_ascii=True)
  return hmac.new(get_settings().secret_key.encode(), signed.encode("ascii"), hashlib.sha256).hexdigest()


def stamp(chat_id: str, message: dict, owner_id: int | None) -> None:
  """Replace any caller-supplied stamp, then stamp ``message`` when the owner typed it.

  Runs in the writer, on the dict about to be stored. ``owner_id`` is set by
  the route only for the owner's own session; None leaves the message
  unstamped. The message must already carry its cid.
  """
  if not isinstance(message, dict):
    return
  message.pop(STAMP, None)
  content = _plain_owner_text(message)
  cid = message.get("cid")
  if owner_id is None or content is None or not isinstance(cid, str) or not cid:
    return
  typed_at = now_naive_utc().isoformat() + "Z"
  message[STAMP] = {"owner_id": owner_id, "at": typed_at,
                    "mac": _mac(chat_id, cid, owner_id, typed_at, content_sha256(content))}


def stamped_by(chat_id: str, message) -> dict | None:
  """The valid stamp on ``message`` in ``chat_id`` (its words unchanged), else None."""
  content = _plain_owner_text(message)
  mark = message.get(STAMP) if isinstance(message, dict) else None
  cid = message.get("cid") if isinstance(message, dict) else None
  if content is None or not isinstance(mark, dict) or not isinstance(cid, str):
    return None
  owner_id, typed_at, mac = mark.get("owner_id"), mark.get("at"), mark.get("mac")
  if not isinstance(owner_id, int) or not isinstance(typed_at, str) or not isinstance(mac, str):
    return None
  expected = _mac(chat_id, cid, owner_id, typed_at, content_sha256(content))
  return mark if hmac.compare_digest(mac, expected) else None


def restamp_edit(chat_id: str, original: dict, replacement: dict, owner_id: int | None) -> None:
  """An edited queued message stays owner-typed only when the owner typed both versions."""
  if owner_id is not None and stamped_by(chat_id, original) is not None:
    stamp(chat_id, replacement, owner_id)
  else:
    replacement.pop(STAMP, None)


def keep_only_stored_stamps(stored, incoming: list) -> list:
  """``incoming`` with every stamp the stored transcript does not already hold removed.

  For a whole-transcript replacement from a caller (PUT /api/chats/{id}): a
  row may keep its stamp only by carrying it over unchanged, so a row that
  was dropped cannot be revived as owner-typed by sending its old copy back.
  """
  held = {mark["mac"] for body in stored if isinstance(body, dict)
          for mark in [body.get(STAMP)] if isinstance(mark, dict) and isinstance(mark.get("mac"), str)}
  kept = []
  for body in incoming:
    mark = body.get(STAMP) if isinstance(body, dict) else None
    if mark is not None and not (isinstance(mark, dict) and mark.get("mac") in held):
      body = {key: value for key, value in body.items() if key != STAMP}
    kept.append(body)
  return kept


def verify(db: Session, principal, citation: OwnerMessageCitation) -> dict:
  """The cited message's audit record when the owner typed it, else 403/404/409.

  Only the conversation taking the action counts: the citation must name the
  caller's own chat, the row must be in its transcript (a queued message is
  not yet), and it must carry a valid stamp from the owner this action acts
  for, over its current words.
  """
  from app import transcript_rows
  from app.resource_access import get_active_chat_for_principal

  if citation.chat_id != principal.chat_id:
    raise HTTPException(403, NOT_ACTING_CHAT)
  try:
    get_active_chat_for_principal(db, citation.chat_id, principal, load_fields=())
  except HTTPException as exc:
    raise HTTPException(403, NOT_READABLE) from exc
  if citation.cid is not None:
    rows = db.execute(select(models.ChatMessage.seq).where(
      models.ChatMessage.chat_id == citation.chat_id, models.ChatMessage.role == "user",
      models.ChatMessage.client_id == citation.cid).limit(2)).scalars().all()
    if len(rows) > 1:
      raise HTTPException(409, AMBIGUOUS)
    index = rows[0] if rows else None
  else:
    index = citation.index
  body = transcript_rows.at(db, citation.chat_id, index) if index is not None else None
  if body is None:
    raise HTTPException(404, NOT_FOUND)
  mark = stamped_by(citation.chat_id, body)
  if mark is None or mark["owner_id"] != principal.owner.id:
    raise HTTPException(403, NOT_OWNER_TYPED)
  content = _plain_owner_text(body)
  words = strip_upload_augmentation(content)
  if not words:
    raise HTTPException(403, NO_WORDS)
  return {"chat_id": citation.chat_id, "cid": body["cid"], "index": index, "typed_at": mark["at"],
          "content_sha256": content_sha256(content),
          "excerpt": words[:EXCERPT_CHARS]}
