"""Messages the owner typed in their own session, citable as their approval.

The owner approves things in chat ("yes, merge it", or a standing "merge my
own PRs once an independent review is all clear"). A guarded GitHub action
may cite such a message instead of an approval card (github-workflows,
"Owner approval in chat"). The server checks provenance only: that the cited
row is a plain, visible user message the owner typed in their own signed-in
session, in a chat the caller can read, with the same words it had then.
What the words mean is the agent's judgement; nothing here reads them.

Provenance is an ``OwnerTypedMessage`` row the chat writer stages in the
commit that accepts the message, only when the route found the send to be
the owner's own (``deps.is_owner_typed_principal``). Message bodies never
carry it, so rows written by an agent, app, helper, embed, shared-browser
guest, import or copy can never claim it. The row pins the content hash: an
edit by anyone but the owner leaves it stale, so the citation stops verifying.
"""

from __future__ import annotations

import hashlib

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy.orm import Session

from app import models
from app.timeutil import now_naive_utc

# What an approval record keeps of the cited words, for the owner and audit.
EXCERPT_CHARS = 500

NOT_READABLE = "The cited message is not in a chat you can read."
NOT_FOUND = "The cited message is not in that chat's transcript."
NOT_OWNER_TYPED = ("The cited message was not typed by the owner in their own session, "
                   "or it changed since. Ask with an approval card instead.")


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


def _plain_visible_user_text(body) -> str | None:
  """The words of a plain, visible user message; None for anything else.

  Hidden product carriers, continuations (question answers, resumes) and
  every non-user row are excluded: only what the owner wrote as a message.
  """
  if (not isinstance(body, dict) or body.get("role") != "user" or body.get("hidden")
      or body.get("kind") is not None):
    return None
  content = body.get("content")
  return content if isinstance(content, str) and content.strip() else None


def stage(db: Session, chat_id: str, message: dict, owner_id: int | None) -> None:
  """Record ``message`` as owner-typed, in the caller's (the writer's) transaction.

  ``owner_id`` is set by the route only for the owner's own session; None
  records nothing. Re-recording the same cid (the owner editing a queued
  message) replaces the pinned hash.
  """
  if owner_id is None:
    return
  content = _plain_visible_user_text(message)
  cid = message.get("cid") if isinstance(message, dict) else None
  if content is None or not isinstance(cid, str) or not cid or len(cid) > 128:
    return
  row = db.get(models.OwnerTypedMessage, (chat_id, cid))
  digest = content_sha256(content)
  if row is None:
    db.add(models.OwnerTypedMessage(chat_id=chat_id, cid=cid, owner_id=owner_id,
                                    content_sha256=digest, typed_at=now_naive_utc()))
  else:
    row.owner_id, row.content_sha256, row.typed_at = owner_id, digest, now_naive_utc()


def verify(db: Session, principal, citation: OwnerMessageCitation) -> dict:
  """The cited message's audit record when the owner typed it, else 403/404.

  The caller must be able to read the chat (a project member's own chat is
  not there for the owner's agents), the row must be a plain visible user
  message whose words still hash to what the owner typed, and the owner who
  typed it must be the owner this action acts for.
  """
  from app import transcript_rows
  from app.chat_writer import cid_of
  from app.resource_access import get_active_chat_for_principal

  try:
    get_active_chat_for_principal(db, citation.chat_id, principal, load_fields=())
  except HTTPException as exc:
    raise HTTPException(403, NOT_READABLE) from exc
  if citation.cid is not None:
    index = transcript_rows.client_message_seq(db, citation.chat_id, citation.cid)
  else:
    index = citation.index
  body = transcript_rows.at(db, citation.chat_id, index) if index is not None else None
  if body is None:
    raise HTTPException(404, NOT_FOUND)
  content = _plain_visible_user_text(body)
  cid = cid_of(body)
  row = db.get(models.OwnerTypedMessage, (citation.chat_id, cid)) if content and cid else None
  if (row is None or row.owner_id != principal.owner.id
      or row.content_sha256 != content_sha256(content)):
    raise HTTPException(403, NOT_OWNER_TYPED)
  return {"chat_id": citation.chat_id, "cid": cid, "index": index,
          "typed_at": row.typed_at.isoformat() + "Z", "content_sha256": row.content_sha256,
          "excerpt": content[:EXCERPT_CHARS]}
