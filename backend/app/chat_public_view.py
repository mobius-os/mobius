"""What a public read-only link shows of a shared chat: an allow-list, built here.

Anyone holding a chat's live public link (``models.ChatShare.link_*``) reads
it without signing in (``routes/chat_public``). Nothing is hidden in the
browser: the server builds every field the page receives from this
allow-list, and anything not named here never leaves the server.

Shown: each visible user message's words (without the server's upload
manifest) and its author's @handle, each reply's prose (its ``text`` blocks
only), and the images a shown message displays from the chat's own media.

Never shown, by construction: thinking, tool calls and output, errors,
files and paths, queued messages, owner requests and their answers, hidden
or product rows, continuations, helper and agent rows, usage, model,
provider, settings, other chats, and the owner's app additions.

The link's token is ``HMAC(secret key, link id)``: unguessable, shown to the
owner again whenever she copies it, never stored; only its digest is, for
lookup. Turning the link off clears both; on again draws a new link id.
"""

from __future__ import annotations

import hashlib
import hmac
import re
import secrets
from pathlib import Path

from sqlalchemy.orm import Session

from app import chat_authors, models, transcript_rows
from app.chat_message_content import strip_upload_augmentation
from app.timeutil import now_naive_utc

IMAGE_TYPES = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
               ".gif": "image/gif", ".webp": "image/webp", ".avif": "image/avif"}
_NAME = r"[A-Za-z0-9][A-Za-z0-9._-]{0,200}"


def _media_ref(chat_id: str) -> re.Pattern[str]:
  """A markdown image or link to one of this chat's own media files."""
  return re.compile(rf"/api/chats/{re.escape(chat_id)}/media/({_NAME})")


def link_token(link_id: str) -> str:
  from app.config import get_settings
  mac = hmac.new(get_settings().secret_key.encode(), f"mobius-chat-link-v1:{link_id}".encode(), hashlib.sha256)
  return mac.hexdigest()


def token_digest(token: str) -> str:
  return hashlib.sha256(token.encode("utf-8")).hexdigest()


def link_url(share: models.ChatShare) -> str | None:
  if share is None or not share.link_id:
    return None
  from app.config import get_settings
  return get_settings().frontend_origin.rstrip("/") + "/view-chat#" + link_token(share.link_id)


def set_link(db: Session, share: models.ChatShare, on: bool) -> None:
  """Turn the public link on (always a new one) or off. The caller commits."""
  if on:
    if share.link_id:
      return
    share.link_id = secrets.token_hex(16)
    share.link_token_hash = token_digest(link_token(share.link_id))
    share.link_enabled_at = now_naive_utc()
  else:
    share.link_id = None
    share.link_token_hash = None
    share.link_enabled_at = None


def share_for_token(db: Session, token: str) -> models.ChatShare | None:
  """The live share this public token opens, for a chat still shareable."""
  if not isinstance(token, str) or not re.fullmatch(r"[0-9a-f]{64}", token):
    return None
  share = db.query(models.ChatShare).filter(
    models.ChatShare.link_token_hash == token_digest(token),
  ).first()
  if share is None or not share.link_id:
    return None
  if not hmac.compare_digest(link_token(share.link_id), token):
    return None
  chat = db.get(models.Chat, share.chat_id)
  from app.chat_shares import refusal
  if chat is None or refusal(db, chat) is not None:
    return None
  return share


def _with_public_images(chat_id: str, text: str, token: str) -> str:
  """The text with this chat's own images pointed at the public route. Every
  other ``/api/`` address stays as written and needs the owner's sign-in."""
  def public(match: re.Match) -> str:
    name = match.group(1)
    if Path(name).suffix.lower() not in IMAGE_TYPES:
      return match.group(0)
    return f"/api/public-chats/{token}/media/{name}"

  return _media_ref(chat_id).sub(public, text)


def _reply_text(row: dict) -> str:
  """The reply's prose. What it wrote before and after a tool call are
  paragraphs of their own, as the chat shows them."""
  blocks = row.get("blocks")
  if isinstance(blocks, list):
    parts = (
      block["content"].strip() for block in blocks
      if isinstance(block, dict) and block.get("type") == "text" and isinstance(block.get("content"), str)
    )
    return "\n\n".join(part for part in parts if part)
  content = row.get("content")
  return content.strip() if isinstance(content, str) else ""


def _agent_prose(row: dict) -> str:
  """A shown reply's text, the only text public images are taken from; empty
  for any other row."""
  if row.get("role") != "assistant" or row.get("kind") is not None or row.get("hidden"):
    return ""
  return _reply_text(row)


def project(db: Session, share: models.ChatShare, token: str) -> dict:
  """The public page's whole payload."""
  chat = db.get(models.Chat, share.chat_id)
  owner = {"handle": chat_authors.clean_handle(share.owner_handle), "role": "owner"}
  messages = []
  for row in transcript_rows.iterate(db, chat):
    if not isinstance(row, dict):
      continue
    if row.get("role") == "user":
      # A person's visible words only; ``of`` already refuses hidden,
      # continuation and agent rows, and an unstamped person's row is the owner's.
      if row.get("hidden") or row.get("kind") is not None or row.get("_agent_input"):
        continue
      content = row.get("content")
      text = strip_upload_augmentation(content) if isinstance(content, str) else ""
      mark = chat_authors.of(row)
      if mark:
        author = {"handle": mark["handle"], "role": mark["role"]}
      elif row.get("_initiated_by_app_id") is not None:
        # An app's request, not the owner's words.
        author = {"handle": None, "role": "app", "label": "An app"}
      elif row.get("_browser_grant_id") is not None:
        author = {"handle": None, "role": "browser_guest", "label": "A guest in a shared browser"}
      else:
        author = owner
    elif row.get("role") == "assistant":
      text, author = _agent_prose(row), None
    else:
      continue
    if not text:
      continue
    # Media links are taken from the agent's own prose only: a person's typed
    # text could otherwise name any file of the chat (an image a tool viewed)
    # and make it public. A person's words stay as written.
    if row["role"] == "assistant":
      text = _with_public_images(chat.id, text, token)
    messages.append({
      "cid": row.get("cid") if isinstance(row.get("cid"), str) else None,
      "role": row["role"], "ts": row.get("ts") if isinstance(row.get("ts"), int) else None,
      "author": author, "text": text,
    })
  return {"title": chat.title or "Chat", "messages": messages}


def shown_image(db: Session, share: models.ChatShare, name: str) -> Path | None:
  """The file of an image a shown message displays, else None."""
  if not re.fullmatch(_NAME, name) or Path(name).suffix.lower() not in IMAGE_TYPES:
    return None
  # The images the page shows are the ones the agent's prose links (project).
  chat = db.get(models.Chat, share.chat_id)
  linked = _media_ref(share.chat_id)
  if not any(match.group(1) == name
             for row in transcript_rows.iterate(db, chat) if isinstance(row, dict)
             for match in linked.finditer(_agent_prose(row))):
    return None
  from app.config import get_settings
  base = (Path(get_settings().data_dir) / "chats" / share.chat_id / "media").resolve()
  path = (base / name).resolve()
  if path.parent != base or not path.is_file():
    return None
  return path
