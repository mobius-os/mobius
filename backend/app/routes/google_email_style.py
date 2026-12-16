"""Settings › Google: learn a private email writing style from the owner's sent Gmail.

On the owner's click, Möbius reads a bounded sample of sent messages through
the Gmail MCP server with the owner's own Google grant (Settings › Google),
measures a few broad habits (greeting, sign-off, length, punctuation) and
saves them as the ``email-writing-style`` skill that drafting agents read.
Mail text stays in this request's memory: it never reaches a model, a chat,
a log or the database, and the skill holds only fixed sentences chosen by the
measurements, never words from the mail.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import tempfile
from collections import Counter
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app import connector_oauth, connectors, models, skills
from app.config import get_settings
from app.database import get_db
from app.deps import get_current_owner, get_current_owner_for_owner_input, reject_cross_site
from app.google_workspace import SERVICES
from app.routes.connectors import _oauth_row
from app.routes.google_connection import _connection

router = APIRouter(
  prefix="/api/google-connection/email-style",
  tags=["google-connection"],
  dependencies=[Depends(reject_cross_site)],
)

GMAIL = next(service for service in SERVICES if service.key == "gmail")
SKILL_NAME = "email-writing-style"
DESCRIPTION = "Private, locally inferred guidance for drafting the owner's emails."
MARKER = "<!-- mobius:generated-email-writing-style:v1 -->"
HEADER = f"---\nname: {SKILL_NAME}\ndescription: {DESCRIPTION}\n---\n\n{MARKER}"
MIN_SAMPLE_SIZE = 4
DEFAULT_SAMPLE_SIZE = 100
MAX_SAMPLE_SIZE = 200
FETCH_BATCH_SIZE = 6
MAX_SEARCH_PAGES = 12
SAMPLE_DEADLINE_SECONDS = 90
_SIGNOFFS = {"thanks", "thank you", "cheers", "best", "best regards", "kind regards", "regards", "sincerely"}
_OCCUPIED = "Another skill already uses the name email-writing-style. Möbius left it unchanged."


class StyleRequest(BaseModel):
  sample_size: int = Field(default=DEFAULT_SAMPLE_SIZE, ge=MIN_SAMPLE_SIZE, le=MAX_SAMPLE_SIZE, strict=True)


def _skill_path() -> Path:
  return Path(get_settings().data_dir) / "shared" / "skills" / f"{SKILL_NAME}.md"


def _existing() -> dict:
  """The generated skill, or why the name is taken by one Möbius did not write."""
  path = _skill_path()
  directory = path.parent / SKILL_NAME
  if directory.exists() or directory.is_symlink():
    return {"status": "blocked", "message": _OCCUPIED}
  if not path.exists() and not path.is_symlink():
    return {"status": "none"}
  if path.is_symlink() or not path.is_file():
    return {"status": "blocked", "message": _OCCUPIED}
  try:
    content = path.read_text(encoding="utf-8")
  except (OSError, UnicodeDecodeError):
    return {"status": "blocked", "message": _OCCUPIED}
  if not content.startswith(HEADER):
    return {"status": "blocked", "message": _OCCUPIED}
  return {"status": "ready", "content": content}


@router.get("")
def get_style(_owner: models.Owner = Depends(get_current_owner)):
  current = _existing()
  if current["status"] == "none":
    current["sample"] = {"default": DEFAULT_SAMPLE_SIZE, "min": MIN_SAMPLE_SIZE, "max": MAX_SAMPLE_SIZE}
  return current


def _own_text(message: dict) -> str:
  """The owner's own words in one sent message: no forwards, quoted replies or signatures."""
  if "SENT" not in (message.get("labelIds") or []) or message.get("originalMessageId"):
    return ""
  body = message.get("plaintextBody")
  if not isinstance(body, str):
    return ""
  kept = []
  lines = body[:12000].splitlines()
  for index, line in enumerate(lines):
    stripped = line.strip()
    # Gmail may wrap a long "On <date> <name> wrote:" over two lines.
    joined = f"{stripped} {lines[index + 1].strip()}" if index + 1 < len(lines) else stripped
    if (stripped.startswith(">") or stripped in ("--", "-- ")
        or any(re.match(r"(?i)^on .{5,200} wrote:$", text) for text in (stripped, joined))
        or re.match(r"(?i)^-{2,}\s*(original message|forwarded message)", stripped)
        or re.match(r"(?i)^from:\s+.+@", stripped)):
      break
    kept.append(line)
  text = "\n".join(kept).strip()
  return text if len(text) >= 20 else ""


def _infer(messages: list[dict]) -> str:
  bodies = [body for body in map(_own_text, messages) if body]
  if len(bodies) < MIN_SAMPLE_SIZE:
    raise HTTPException(422, f"At least {MIN_SAMPLE_SIZE} sent messages with your own writing are needed.")
  greetings = Counter()
  signoffs = 0
  lengths = []
  exclamations = questions = contractions = 0
  for body in bodies:
    lines = [line.strip() for line in body.splitlines() if line.strip()]
    first = lines[0].lower()
    if re.match(r"^(hi|hello|hey)\b", first):
      greetings["casual"] += 1
    elif re.match(r"^dear\b", first):
      greetings["formal"] += 1
    # The sign-off is often followed by a name line.
    if any(line.lower().rstrip(",.! ") in _SIGNOFFS for line in lines[-2:]):
      signoffs += 1
    lengths.append(len(body.split()))
    exclamations += body.count("!")
    questions += body.count("?")
    # Not 's, which is as often a possessive.
    contractions += len(re.findall(r"\b\w+['’](?:t|re|ve|ll|d|m)\b", body, re.I))
  half = len(bodies) / 2
  median_words = sorted(lengths)[len(lengths) // 2]
  # A closed set of observations: nothing here is copied from the mail.
  rules = [
    "Keep emails concise, generally a few short paragraphs." if median_words < 120
    else "Use enough detail to explain the point, but avoid filler.",
    "A simple greeting is common; use one when it fits." if greetings["casual"] > half
    else "A formal greeting is common; use one when it fits." if greetings["formal"] > half
    else "Open directly when appropriate; do not add a greeting by default.",
    "A brief sign-off is common; keep it short." if signoffs > half
    else "Do not force a sign-off when the message ends naturally.",
    "Use exclamation marks sparingly." if exclamations <= len(bodies)
    else "Occasional exclamation marks fit, but avoid overusing them.",
    "When asking for a response, make the question explicit." if questions
    else "State the next step plainly rather than inventing a question.",
    "Natural contractions fit this style." if contractions >= half
    else "Do not add contractions just to sound casual.",
  ]
  return "\n".join([
    HEADER,
    "# Email writing style", "",
    "Use this for drafts written on the owner's behalf. A more specific style skill the owner wrote takes precedence; never replace or merge it without the owner's direction.", "",
    *rules, "",
    "These are broad patterns measured locally from sent mail, not quotations or facts about correspondents. Adapt to the recipient and purpose; ask the owner when tone matters.", "",
  ])


def _tool_payload(result: dict) -> dict:
  if result.get("isError"):
    raise connectors.ConnectorError("A Gmail tool call failed.")
  value = result.get("structuredContent")
  if not isinstance(value, dict):
    texts = [part.get("text") for part in result.get("content") or [] if isinstance(part, dict) and part.get("type") == "text"]
    if len(texts) != 1:
      raise connectors.ConnectorError("Gmail answered in an unexpected shape.")
    try:
      value = json.loads(texts[0])
    except ValueError as exc:
      raise connectors.ConnectorError("Gmail answered in an unexpected shape.") from exc
  if not isinstance(value, dict):
    raise connectors.ConnectorError("Gmail answered in an unexpected shape.")
  return value


async def _sample_messages(call: connectors.ToolCall, limit: int) -> list[dict]:
  """Up to ``limit`` sent messages, newest threads first, a few read at a time."""
  ids: dict[str, None] = {}
  page_token = None
  for _ in range(MAX_SEARCH_PAGES):
    arguments = {"query": "in:sent", "pageSize": 25, "view": "THREAD_VIEW_METADATA_ONLY"}
    if page_token:
      arguments["pageToken"] = page_token
    found = _tool_payload(await call("search_threads", arguments))
    threads = [thread for thread in found.get("threads") or [] if isinstance(thread, dict)]
    for message in (message for thread in threads for message in thread.get("messages") or []):
      if (len(ids) < limit and isinstance(message, dict) and isinstance(message.get("id"), str)
          and "SENT" in (message.get("labelIds") or [])):
        ids[message["id"]] = None
    next_page = found.get("nextPageToken")
    if len(ids) >= limit or not next_page or next_page == page_token:
      break
    page_token = next_page

  async def read(message_id: str) -> dict:
    return _tool_payload(await call("get_message", {"messageId": message_id, "messageFormat": "PLAIN_TEXT"}))

  messages = []
  ordered = list(ids)
  for start in range(0, len(ordered), FETCH_BATCH_SIZE):
    # A task group cancels the other reads in a batch as soon as one fails.
    async with asyncio.TaskGroup() as group:
      batch = [group.create_task(read(message_id)) for message_id in ordered[start:start + FETCH_BATCH_SIZE]]
    messages.extend(task.result() for task in batch)
  return messages


async def _sent_messages(access_token: str, limit: int) -> list[dict]:
  async with asyncio.timeout(SAMPLE_DEADLINE_SECONDS):
    async with connectors.tool_session(GMAIL.url, access_token) as call:
      return await _sample_messages(call, limit)


def _gmail_reader(db: Session) -> models.Connector:
  """Gmail, connected in Settings › Google with a permission that reads mail."""
  row = _connection(db, GMAIL)
  oauth = _oauth_row(db, row.id) if row is not None else None
  if row is None or oauth is None or not oauth.access_token_encrypted or not row.enabled:
    raise HTTPException(409, "Connect Gmail in Settings › Google first.")
  granted = list(oauth.scopes_granted or [])
  if not all(GMAIL.allows_tool(tool, granted) for tool in ("search_threads", "get_message")):
    raise HTTPException(409, "Allow Gmail's Read permission in Settings › Google first.")
  return row


def _publish(content: str) -> dict:
  """Save the skill only where no skill exists: never over one the owner wrote."""
  path = _skill_path()
  path.parent.mkdir(parents=True, exist_ok=True)
  fd, temp = tempfile.mkstemp(prefix=f".{SKILL_NAME}-", dir=path.parent)
  try:
    with os.fdopen(fd, "w", encoding="utf-8") as file:
      # Group-writable like every other shared skill, so agents and the owner can edit or delete it.
      os.fchmod(file.fileno(), 0o664)
      file.write(content)
      file.flush()
      os.fsync(file.fileno())
    try:
      os.link(temp, path, follow_symlinks=False)
    except FileExistsError:
      current = _existing()
      if current["status"] == "ready":
        return current
      raise HTTPException(409, _OCCUPIED) from None
  finally:
    os.unlink(temp)
  skills.write_index(path.parent)
  return {"status": "ready", "content": content}


@router.post("")
async def create_style(
  options: StyleRequest | None = None,
  _owner: models.Owner = Depends(get_current_owner_for_owner_input),
  db: Session = Depends(get_db),
):
  current = _existing()
  if current["status"] == "ready":
    return current
  if current["status"] == "blocked":
    raise HTTPException(409, current["message"])
  row = _gmail_reader(db)
  generation = str(row.capability_id)
  token = await connector_oauth.usable_access_token(db, row.id, generation=generation)
  if not token:
    raise HTTPException(409, "Sign in to Gmail again in Settings › Google.")
  # Hold no database connection while Gmail is read.
  db.close()
  try:
    messages = await _sent_messages(token, (options or StyleRequest()).sample_size)
  except Exception:
    # Never pass on Gmail's error text: it could quote mail.
    raise HTTPException(502, "Could not read sent mail from Gmail. Try again shortly.") from None
  content = _infer(messages)
  # Signing out rotates the generation and disconnecting removes the
  # connection: save nothing learned from a grant that has since ended.
  db.expire_all()
  live = _connection(db, GMAIL)
  if live is None or str(live.capability_id) != generation:
    raise HTTPException(409, "The Gmail connection changed while it was read. Try again.")
  return _publish(content)
