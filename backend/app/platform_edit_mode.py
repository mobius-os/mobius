"""Whether the agent may change Möbius itself: the owner's switch.

"Möbius itself" is the working tree of ``/data/platform``: the shell, the
server, the constitution and the skills Möbius ships. Its ``.git`` folder is
not part of it, and neither is the updater's merge copy, a sibling folder
(older updaters parked it inside ``.git``), so both stay reachable. Apps,
pages, the theme, Memory and ``/data/shared`` are outside the switch, except
giving an app a part of Möbius to draw (``app_contributions``), which is asked
for the same way.

The switch is one per-instance record, read like the release channel's
(``platform_channel``): no record means on, so an instance that existed
before the switch keeps working exactly as it did. Creating the first owner
writes it off (``mark_new_install``), so a new install starts off. Only the
owner turns it on: the Settings switch, or Turn on on an ``edit_mode``
request (``owner_input_requests``). While it is off, an owner's own typed
message asking for a Möbius change allows it in that chat only
(``chat_may_change_mobius``), until they pick Not now there or turn the
switch off again.

The switch is guidance with a speed bump, not a wall: each turn says it is
off (``turn_context``), and Claude's file tools refuse to write the tree
(``platform_write_refusal``). Bash and Codex stay deliberate paths.
"""

from __future__ import annotations

import json
import logging
import os
from datetime import datetime
from pathlib import Path

from sqlalchemy.orm import Session

from app.config import get_settings
from app.storage_io import atomic_write
from app.timeutil import now_naive_utc

log = logging.getLogger("mobius.platform.edit_mode")

STATE_NAME = ".platform-edit-mode.json"
_KEY = "agent_may_change_mobius"
_TURNED_OFF_AT = "turned_off_at"
# Delegations nest only a few levels; a bound keeps a damaged chain finite.
_MAX_LINEAGE = 16

# One wording for the turn context and the tool refusal, so the agent learns
# the same way to ask from either. A helper has no owner_input: it asks the
# chat that started it, whose permission it then follows.
HOW_TO_ASK = (
  "If the task needs it, ask with owner_input kind edit_mode and a one-line "
  "reason; if the owner's own message in this chat asked for this change, "
  "add owner_message citing it to that call, which records it without asking. "
  "Otherwise do the task without changing Möbius."
)
HOW_TO_ASK_PARENT = (
  "If the task needs it, ask your parent with ask_parent; only the owner can "
  "allow it, through the chat that started you. Otherwise do the task without "
  "changing Möbius."
)
_OFF = (
  "Changing Möbius itself is off on this Möbius: do not edit /data/platform "
  "(its code, constitution and shipped skills) or give an app a new part of "
  "Möbius to change (`contributes.parts`)."
)
_NOT_WRITTEN = (
  "Changing Möbius itself is off on this Möbius, so files under "
  "/data/platform are not written here."
)
TURN_CONTEXT = f"{_OFF} {HOW_TO_ASK}"
WRITE_REFUSAL = f"{_NOT_WRITTEN} {HOW_TO_ASK}"
HELPER_TURN_CONTEXT = f"{_OFF} {HOW_TO_ASK_PARENT}"
HELPER_WRITE_REFUSAL = f"{_NOT_WRITTEN} {HOW_TO_ASK_PARENT}"


def state_path() -> Path:
  return Path(get_settings().data_dir) / STATE_NAME


def platform_root() -> Path:
  return Path(get_settings().data_dir) / "platform"


# ── record ────────────────────────────────────────────────────────────────

def _read_record() -> dict:
  """The saved switch. No record means on: an instance that never chose keeps
  working as it always has.

  A record that cannot be read is empty, which means off. Unlike the release
  channel, off is the safe reading: the agent then asks, and the owner's
  answer rewrites it.
  """
  try:
    raw = json.loads(state_path().read_text())
  except FileNotFoundError:
    return {_KEY: True}
  except (OSError, ValueError):
    return {}
  return raw if isinstance(raw, dict) else {}


def agent_may_change_mobius() -> bool:
  return _read_record().get(_KEY) is True


def turned_off_at() -> datetime | None:
  """When the switch was last turned off (naive UTC), which withdraws what the
  owner's earlier messages allowed. None while it is on, and for a record
  saved before the time was kept."""
  saved = _read_record().get(_TURNED_OFF_AT)
  return datetime.fromisoformat(saved) if saved else None


def set_agent_may_change_mobius(allowed: bool) -> None:
  record: dict[str, bool | str] = {_KEY: allowed}
  if not allowed:
    record[_TURNED_OFF_AT] = now_naive_utc().isoformat()
  atomic_write(state_path(), json.dumps(record, indent=2), mode=0o600)


def turn_on_by_owner_answer() -> None:
  """The owner's Turn on on an edit mode card, saved after its answer has
  committed, so an answer that fails to save turns nothing on. A failed
  write leaves the switch off: the agent is told so and asks again."""
  try:
    set_agent_may_change_mobius(True)
  except OSError as exc:
    log.warning("Could not save the owner's Turn on: %s", exc)


def mark_new_install() -> None:
  """A new install starts with the switch off. Called once the first owner
  exists; a failed write leaves the switch on (as for an existing instance)
  rather than failing the owner's creation."""
  try:
    set_agent_may_change_mobius(False)
  except OSError as exc:
    log.warning("Could not record the new install's edit mode: %s", exc)


# ── who may change it while the switch is off ─────────────────────────────

def _chat_lineage(db: Session, chat_id: str) -> list[str]:
  """This chat and every chat above it: a helper follows the chat that
  started it."""
  from app import models

  lineage = [chat_id]
  while len(lineage) < _MAX_LINEAGE:
    parent = db.query(models.Delegation.parent_chat_id).filter(
      models.Delegation.child_chat_id == lineage[-1],
    ).scalar()
    if parent is None or parent in lineage:
      break
    lineage.append(parent)
  return lineage


def _is_update_resolver(lineage: list[str]) -> bool:
  """Whether the chat merging an update (bound by the updater's conflict
  record) is in this lineage."""
  from app.platform_update import _read_conflict_flag

  try:
    flag = _read_conflict_flag()
  except OSError:
    return False
  return bool(flag and flag.get("chat_id") in lineage)


def chat_may_change_mobius(db: Session, chat_id: str) -> bool:
  """Whether this chat may change Möbius while the switch is off.

  Yes for the chat an update bound to merge its changes, and for a chat
  whose owner asked for a Möbius change in their own message there (an
  ``edit_mode`` request settled by that message) and has not picked Not now
  there or turned the switch off since. A helper follows the chat that
  started it.
  """
  return _lineage_may_change(db, _chat_lineage(db, chat_id))


def _lineage_may_change(db: Session, lineage: list[str]) -> bool:
  from app import owner_input_requests as requests

  return _is_update_resolver(lineage) or any(
    requests.owner_message_allows_edit_mode(db, chat_id) for chat_id in lineage
  )


def _how_chat_asks(chat_id: str) -> str | None:
  """None when this chat may change Möbius while the switch is off, else how
  it asks: a top-level chat asks the owner, a helper its parent."""
  from app.database import SessionLocal

  with SessionLocal() as db:
    lineage = _chat_lineage(db, chat_id)
    if _lineage_may_change(db, lineage):
      return None
  return HOW_TO_ASK_PARENT if len(lineage) > 1 else HOW_TO_ASK


def turn_context(chat_id: str) -> str:
  """The line each turn starts with while the switch is off for this chat,
  else "". Read per turn, never put in the chat's frozen prompt, so a flip
  applies from the next turn."""
  if not chat_id or agent_may_change_mobius():
    return ""
  how = _how_chat_asks(chat_id)
  return "" if how is None else f"{_OFF} {how}"


def _in_platform_tree(file_path: str, cwd: str | None) -> bool:
  """Whether a path (resolved through links) is in /data/platform's working
  tree. Its .git folder is not: Git's own state, where older updaters also
  parked their frozen merge copies."""
  root = os.path.realpath(platform_root())
  path = os.path.realpath(os.path.join(cwd or root, file_path))
  if path != root and not path.startswith(root + os.sep):
    return False
  return not (path + os.sep).startswith(os.path.join(root, ".git") + os.sep)


def platform_write_refusal(chat_id: str, file_path: object, cwd: str | None = None) -> str | None:
  """Why a file tool may not write ``file_path`` in this chat, or None."""
  if not isinstance(file_path, str) or not file_path:
    return None
  if not _in_platform_tree(file_path, cwd) or agent_may_change_mobius():
    return None
  how = _how_chat_asks(chat_id) if chat_id else HOW_TO_ASK
  return None if how is None else f"{_NOT_WRITTEN} {how}"
