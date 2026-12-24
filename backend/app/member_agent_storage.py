"""The room a shared project's members' own agents are given on the owner's disk.

What members add to the project itself is counted in
``project_member_storage``. Their agents also write where the project never
sees it: installed packages, downloads and results in each chat's own copy of
the project (``agent_workspaces``), its room's home, its deliverables and its
temporary files. One member's chats together may hold
``MEMBER_AGENTS_MAX_BYTES`` beyond one copy of the project, and none may grow
while the volume has less free than members' writes must leave
(``project_member_storage.MEMBER_DISK_RESERVE_BYTES``): the owner's own agents
stop only below that. The owner's agents are held to neither.

Past a limit, idle copies that hold nothing unpublished go first. Then a
command that keeps adding is stopped, while one that frees room runs on, so
the agent can delete what it no longer needs; its notes say so after every
tool call (``agent_workspaces.StepReport.over_room``).
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from collections.abc import Callable
from pathlib import Path

from app import project_member_storage, storage_io
from app.config import agent_scratch_root, get_settings
from app.resource_pressure import GIB, MIB

log = logging.getLogger(__name__)

MEMBER_AGENTS_MAX_BYTES = 1 * GIB
CHECK_SECS = 3.0
# A large copy takes a while to measure: at most a twentieth of the time goes to it.
_MEASURING_SHARE = 20
# Others' edits taken in and a transcript grow a chat a little: that is not a
# command filling the disk.
GROWTH_TOLERANCE_BYTES = 1 * MIB
_SIZE_FILE = "size.json"


def _bytes_on_disk(folder: Path) -> int:
  """What a folder takes on the volume (a sparse file only what it holds)."""
  total = 0
  for current, _dirs, files in os.walk(folder, followlinks=False):
    for name in files:
      try:
        total += os.stat(os.path.join(current, name), follow_symlinks=False).st_blocks * 512
      except OSError:
        continue
  return total


def chat_bytes(chat_id: str) -> int:
  """Everything one chat's agent can write to: its copy of the project, its
  room's home and deliverables, and its temporary files."""
  from app import agent_workspaces
  data = Path(get_settings().data_dir)
  return sum(map(_bytes_on_disk, (
    agent_workspaces.workspaces_root() / chat_id, data / "chats" / chat_id, agent_scratch_root() / chat_id,
  )))


def _recorded_bytes(chat_id: str) -> int:
  """What a chat held when its last run measured it: reading that keeps one
  chat's check from walking every other copy."""
  from app import agent_workspaces
  try:
    value = json.loads((agent_workspaces.workspaces_root() / chat_id / "meta" / _SIZE_FILE).read_text())
    return int(value["bytes"])
  except (OSError, ValueError, TypeError, KeyError):
    return 0


def _other_chats(chat_id: str, member_id: str) -> set[str]:
  from app import project_guest_chats
  from app.database import SessionLocal
  with SessionLocal() as db:
    return {str(row.chat_id) for row in project_guest_chats.chats_of(db, member_id)} - {chat_id}


def _stop_commands(chat_id: str) -> int:
  """Stop the commands of the chat's current run; its agent keeps running."""
  from app.chat_event_sink import get_active_sink
  from app.process_groups import run_marker, stop_agent_commands
  marker = run_marker(getattr(get_active_sink(chat_id), "run_token", None))
  return stop_agent_commands(only_marker=marker) if marker else 0


class RoomKeeper:
  """Keeps one running member's chat within its room; ``look`` is the whole
  policy. ``ws`` is the run's ``agent_workspaces.Workspace``."""

  def __init__(self, ws, *, stop: Callable[[str], int] = _stop_commands) -> None:
    self.ws = ws
    self.stop = stop
    self.project_bytes = 0
    self.floor: int | None = None  # the least it held since it was last within its room
    self.took = 0.0

  def _measure(self) -> int:
    began = time.monotonic()
    size = chat_bytes(self.ws.chat_id)
    self.took = time.monotonic() - began
    if size != _recorded_bytes(self.ws.chat_id):
      storage_io.atomic_write(self.ws.meta / _SIZE_FILE, json.dumps({"bytes": size}), mode=0o600)
    return size

  async def look(self) -> None:
    from app import agent_workspaces
    ws = self.ws
    size = await asyncio.to_thread(self._measure)
    if self.floor is None:
      self.project_bytes = await asyncio.to_thread(_bytes_on_disk, ws.root)
    others = await asyncio.to_thread(_other_chats, ws.chat_id, ws.author_key.removeprefix("member:"))

    def over() -> int:
      held = size + sum(map(_recorded_bytes, others))
      return held - self.project_bytes - MEMBER_AGENTS_MAX_BYTES

    if over() > 0 and others:
      await agent_workspaces.reclaim_idle(0, only=others)
    beyond, room = over(), project_member_storage.room_above_reserve()
    if beyond > 0:
      ws.over_room = (
        f"Your chats in this project hold {beyond // MIB + 1} MB more than the {MEMBER_AGENTS_MAX_BYTES // MIB} MB "
        "a collaborator's agents may add on this Möbius, so commands that add more are stopped. Delete what you "
        "no longer need (installed packages, downloads, build output) and carry on. If that is not enough, ask "
        "the person you work for to delete chats of theirs they no longer need."
      )
    elif room is not None and room < 0:
      ws.over_room = (
        "This Möbius is low on disk space, so commands that add files are stopped. Delete what you no longer "
        "need, and tell the person you work for that the project owner has to free some space."
      )
    else:
      ws.over_room = None
    if ws.over_room is None or self.floor is None:
      self.floor = size
      return
    self.floor = min(self.floor, size)
    if size - self.floor > GROWTH_TOLERANCE_BYTES:
      stopped = await asyncio.to_thread(self.stop, ws.chat_id)
      self.floor = size
      log.warning("member chat %s is over its room: stopped %d command(s)", ws.chat_id, stopped)


async def keep_within_room(ws) -> None:
  """For as long as a member's run lasts (``agent_workspaces.session``)."""
  keeper = RoomKeeper(ws)
  while True:
    try:
      await keeper.look()
    except Exception:
      log.exception("measuring member chat %s failed", ws.chat_id)
    await asyncio.sleep(max(CHECK_SECS, keeper.took * _MEASURING_SHARE))
