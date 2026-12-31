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

Words the owner typed on a request card instead of picking an option count
the same way. They are stored on the hidden row that carries the answers
(``chat_writer._stage_owner_answers``), stamped over each request's id,
question and typed words, and are cited by the request's id.
"""

from __future__ import annotations

import hashlib
import json
import hmac
from datetime import datetime

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import Text, cast, select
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
NEWER_CARD_REPLY = "The owner has replied to that request again since. Read their new reply first."
NO_CARD_REPLY = ("The owner's answers to that request are not all words they typed on it in their own "
                 "session. It needs their tick.")
TICK_ONLY = "That approval counts only by the owner's own tick; words typed on it approve nothing."
REWORDED = "That request was reworded after the owner wrote that. Read their answer to the new wording instead."


class OwnerMessageCitation(BaseModel):
  """One transcript message: its chat and its ``cid``, or its 0-based position;
  or the words typed on a request card: its chat and that request's id, with
  ``answer``, the exact label of the option they chose, when the card is an
  agent's own for this action and is settled by them too."""
  model_config = ConfigDict(extra="forbid")
  chat_id: str = Field(min_length=1, max_length=64)
  cid: str | None = Field(default=None, min_length=1, max_length=128)
  index: int | None = Field(default=None, ge=0)
  request_id: str | None = Field(default=None, min_length=1, max_length=64)
  answer: str | None = Field(default=None, min_length=1, max_length=200)

  @model_validator(mode="after")
  def one_reference(self):
    if [self.cid, self.index, self.request_id].count(None) != 2:
      raise ValueError("owner_message names the message by exactly one of cid, index or request_id")
    if self.answer is not None and self.request_id is None:
      raise ValueError("answer names an option of the request named by request_id")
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


def _card_answers(body) -> dict[str, dict]:
  """Each request a row of the owner's answers settled or replied to, by id."""
  if (not isinstance(body, dict) or body.get("role") != "user" or not body.get("hidden")
      or body.get("kind") != "continuation" or body.get("continuation_reason") != "question_answer"):
    return {}
  answers = body.get("owner_answers")
  return {answer["asked"]["id"]: answer for answer in (answers if isinstance(answers, list) else [])
          if isinstance(answer, dict) and isinstance(answer.get("asked"), dict)
          and isinstance(answer["asked"].get("id"), str)}


def _typed_words(body, request_id: str) -> str:
  text = _card_answers(body).get(request_id, {}).get("text")
  return text.strip() if isinstance(text, str) else ""


def _card_digest(body) -> str | None:
  """What the stamp on a row of answers covers: every typed reply under its question, at the wording it answered."""
  typed = {request_id: [answer.get("prompt"), answer["asked"].get("revision"), answer["text"]]
           for request_id, answer in _card_answers(body).items() if _typed_words(body, request_id)}
  if not typed:
    return None
  # Prefixed, so no plain message's digest can equal it.
  return "card-replies:" + content_sha256(json.dumps(typed, sort_keys=True, ensure_ascii=True))


def _signed_digest(body) -> str | None:
  content = _plain_owner_text(body)
  return content_sha256(content) if content is not None else _card_digest(body)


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
  unstamped. The message must already carry its cid, and a row of answers
  its ``owner_answers``.
  """
  if not isinstance(message, dict):
    return
  message.pop(STAMP, None)
  digest = _signed_digest(message)
  cid = message.get("cid")
  if owner_id is None or digest is None or not isinstance(cid, str) or not cid:
    return
  typed_at = now_naive_utc().isoformat() + "Z"
  message[STAMP] = {"owner_id": owner_id, "at": typed_at,
                    "mac": _mac(chat_id, cid, owner_id, typed_at, digest)}


def stamped_by(chat_id: str, message) -> dict | None:
  """The valid stamp on ``message`` in ``chat_id`` (its words unchanged), else None."""
  digest = _signed_digest(message)
  mark = message.get(STAMP) if isinstance(message, dict) else None
  cid = message.get("cid") if isinstance(message, dict) else None
  if digest is None or not isinstance(mark, dict) or not isinstance(cid, str):
    return None
  owner_id, typed_at, mac = mark.get("owner_id"), mark.get("at"), mark.get("mac")
  if not isinstance(owner_id, int) or not isinstance(typed_at, str) or not isinstance(mac, str):
    return None
  expected = _mac(chat_id, cid, owner_id, typed_at, digest)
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


def _latest_card_reply(db: Session, chat_id: str, request_id: str) -> tuple[int, dict, dict]:
  """(position, row, stamp) of the newest words the owner typed on this chat's request, else 403/404/409.

  Newest by the stamp's own time, never by position, which a transcript
  rewrite can change. Everything else they answered there only refuses: an
  option they picked, a reply still queued, or one that carries no stamp
  (typed while an app shows the chat, or only files). Words on an approval
  that needs the owner's tick, or on an earlier wording, count for nothing.
  """
  from app.owner_input_requests import OWNER_ANSWER, typed_words_route
  request = db.get(models.OwnerInputRequest, request_id)
  if request is None or request.chat_id != chat_id:
    raise HTTPException(404, NOT_FOUND)
  if typed_words_route(request.spec_json or {}) == "tick":
    raise HTTPException(403, TICK_ONLY)
  if request.answered_by == OWNER_ANSWER and (request.answer_json or {}).get("selected"):
    raise HTTPException(403, NO_CARD_REPLY)
  queued = db.execute(select(models.Chat.pending_messages).where(models.Chat.id == chat_id)).scalar() or []
  if any(request_id in _card_answers(body) for body in queued):
    raise HTTPException(409, NEWER_CARD_REPLY)
  rows = db.execute(select(models.ChatMessage.seq, models.ChatMessage.body).where(
    models.ChatMessage.chat_id == chat_id, models.ChatMessage.role == "user",
    cast(models.ChatMessage.body, Text).contains(json.dumps(request_id), autoescape=True)))
  replies = [(seq, body, stamped_by(chat_id, body) if _typed_words(body, request_id) else None)
             for seq, body in rows if request_id in _card_answers(body)]
  if not replies or not all(mark for _seq, _body, mark in replies):
    raise HTTPException(403, NO_CARD_REPLY)
  newest = max(replies, key=lambda reply: datetime.fromisoformat(reply[2]["at"].removesuffix("Z")))
  if _card_answers(newest[1])[request_id]["asked"].get("revision") != request.revision:
    raise HTTPException(409, REWORDED)
  return newest


def verify(db: Session, principal, citation: OwnerMessageCitation) -> dict:
  """The cited message's audit record when the owner typed it, else 403/404/409.

  Only the conversation taking the action counts: the citation must name the
  caller's own chat, the row must be in its transcript (a queued message is
  not yet), and it must carry a valid stamp from the owner this action acts
  for, over its current words. A reply typed on a request card is the words
  of that request's latest answer, under the question they answered.
  """
  from app import transcript_rows
  from app.resource_access import get_active_chat_for_principal

  if citation.chat_id != principal.chat_id:
    raise HTTPException(403, NOT_ACTING_CHAT)
  try:
    get_active_chat_for_principal(db, citation.chat_id, principal, load_fields=())
  except HTTPException as exc:
    raise HTTPException(403, NOT_READABLE) from exc
  if citation.request_id is not None:
    index, body, mark = _latest_card_reply(db, citation.chat_id, citation.request_id)
    if mark["owner_id"] != principal.owner.id:
      raise HTTPException(403, NO_CARD_REPLY)
    words = _typed_words(body, citation.request_id)
    answered = _card_answers(body)[citation.request_id]
    return {"chat_id": citation.chat_id, "cid": body["cid"], "index": index, "typed_at": mark["at"],
            "content_sha256": content_sha256(words), "excerpt": words[:EXCERPT_CHARS],
            "request_id": citation.request_id, "question": answered.get("prompt"),
            "revision": answered["asked"].get("revision")}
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
  content = _plain_owner_text(body)
  mark = stamped_by(citation.chat_id, body)
  if content is None or mark is None or mark["owner_id"] != principal.owner.id:
    raise HTTPException(403, NOT_OWNER_TYPED)
  words = strip_upload_augmentation(content)
  if not words:
    raise HTTPException(403, NO_WORDS)
  return {"chat_id": citation.chat_id, "cid": body["cid"], "index": index, "typed_at": mark["at"],
          "content_sha256": content_sha256(content),
          "excerpt": words[:EXCERPT_CHARS]}
