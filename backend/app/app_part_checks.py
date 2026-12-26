"""After Möbius changes, which apps' parts to look at again.

An app that wraps or replaces a part of Möbius (``app_contributions``) edits no
file of Möbius's, so an update never conflicts with it. What can still break is
what it relies on: a wrapped part's props, or all of a part it replaces. Apply
keeps the version the app was written against (``app_page_code``); when the
server starts on one that differs in that way, or an update that needs no
restart brings it, an agent is asked, in one chat, to bring the app up to date.
Applying the app again settles it.
"""

from __future__ import annotations

import hashlib
import logging
import re
import uuid
from pathlib import Path
from typing import Any

from sqlalchemy.orm import Session

from app import app_contributions, app_page_code, models

log = logging.getLogger(__name__)


def props(source: str, part: str) -> set[str]:
  """The props the component exported as ``part('<name>', …)`` takes."""
  exported = re.search(rf"part\('{part}',\s*(?:memo\()?(\w+)", source)
  declared = exported and re.search(rf"function {exported[1]}\(\{{", source)
  if not declared:
    return set()
  text = re.sub(r"/\*.*?\*/|//[^\n]*", "", source[declared.end():], flags=re.S)
  names, name, depth = set(), "", 0
  for char in text:
    if char in "([{":
      depth += 1
    elif char in ")]}":
      if depth == 0:
        break
      depth -= 1
    if char == "," and depth == 0:
      names.add(name)
      name = ""
    else:
      name += char
  return {
    found[0] for entry in {*names, name}
    if (found := re.match(r"\w+", entry.strip()))
  }


def outdated(app: Any) -> list[dict[str, Any]]:
  """This app's parts whose original changed in a way it relies on: any change
  for one it replaces, a prop that is gone for one it wraps."""
  found = []
  for entry in app_contributions.active(app)["parts"]:
    part = entry["part"]
    kept, now = app_page_code.original_at_apply(app, part), app_page_code.original(part)
    if not kept.is_file():
      continue
    before = kept.read_text(encoding="utf-8")
    after = now.read_text(encoding="utf-8") if now else ""
    gone = sorted(props(before, part) - props(after, part))
    if gone if not entry["replaces"] else before != after:
      found.append({
        **entry, "gone": gone, "kept": kept, "now": now,
        "digest": hashlib.sha256(after.encode()).hexdigest(),
      })
  return found


def _before(item: dict[str, Any]) -> Path:
  """The version to compare with, apart from the one the next Apply replaces."""
  return item["kept"].with_suffix(".before.jsx")


def _asked(item: dict[str, Any]) -> Path:
  return item["kept"].with_suffix(".asked")


def _not_asked(item: dict[str, Any]) -> bool:
  marker = _asked(item)
  return not marker.is_file() or marker.read_text(encoding="utf-8") != item["digest"]


def _line(app: models.App, item: dict[str, Any]) -> str:
  why = ("it replaces that part, and Möbius's own version changed" if item["replaces"]
         else f"it wraps that part, which no longer takes: {', '.join(item['gone'])}")
  return (
    f"- {app.name} ({app.source_dir}), `{item['part']}` drawn by `{item['file']}`: {why}.\n"
    f"  Möbius's version the app was written against: {_before(item)}\n"
    f"  Möbius's version now: {item['now'] or 'none, the part no longer exists'}"
  )


def message(found: list[tuple[models.App, dict[str, Any]]]) -> str:
  return "\n".join([
    "Möbius changed, and these apps draw parts of it that may no longer fit:",
    "",
    *(_line(app, item) for app, item in found),
    "",
    "For each one, compare the two versions and carry over what the app needs: what it "
    "relied on, and for a part it replaces also what Möbius's own version gained. Read "
    "building-apps.md \"Changing a part of Möbius\" first, change only the app, and call "
    "`apply_app` on it even when nothing needed changing: that marks it as checked. Keeping "
    "a part the owner already has working needs no permission to change Möbius itself. Then "
    "look at the part on screen, and tell the owner in a sentence or two what changed.",
  ])


async def ask_agent(db: Session) -> str | None:
  """Start one chat for parts not asked about yet; its id, or None for none."""
  from app import update_chat
  from app.chat_start import start_programmatic_chat_turn
  from app.chat_writer import create_chat

  apps = db.query(models.App).filter(models.App.deleted_at.is_(None)).all()
  found = [(app, item) for app in apps for item in outdated(app) if _not_asked(item)]
  if not found:
    return None
  for _, item in found:
    _before(item).write_text(item["kept"].read_text(encoding="utf-8"), encoding="utf-8")
  choice = update_chat.resolve_update_chat_choice(db, None)
  title = "Check apps that change Möbius’s screens"
  # One chat per set of changes, so a turn that could not start is tried again
  # in the same one.
  chat_id = str(uuid.uuid5(uuid.NAMESPACE_OID, "\n".join(sorted(
    f"{app.id} {item['part']} {item['digest']}" for app, item in found
  ))))
  chat = db.get(models.Chat, chat_id)
  if chat is None:
    chat = create_chat(
      id=chat_id, title=title, messages=[], pending_messages=[],
      provider=choice["provider"], agent_settings_json=choice["agent_settings"],
      created_by_app_id=None,
    )
    db.add(chat)
    db.commit()
  if not await start_programmatic_chat_turn(
    chat_id=chat_id, title=title, content=message(found), provider=chat.provider,
  ):
    return None
  for _, item in found:
    _asked(item).write_text(item["digest"], encoding="utf-8")
  return chat_id


async def check() -> None:
  """Ask about what the running version changed; a failure waits for the next one."""
  from app.database import SessionLocal

  try:
    with SessionLocal() as db:
      chat_id = await ask_agent(db)
  except Exception:
    # Until then the apps keep drawing their parts, and one that breaks shows
    # Möbius's own.
    log.exception("apps' parts could not be checked")
    return
  if chat_id:
    log.info("apps' parts to check: chat %s", chat_id)
