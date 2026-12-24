"""The room a shared project's members' own agents are given on the owner's disk.

What members add to the project itself is counted in
``project_member_storage``. Their agents also write where the project never
sees it: installed packages, downloads and results in each chat's own copy of
the project (``agent_workspaces``), its room's home, its deliverables and its
temporary files. One member's chats together may hold
``MEMBER_AGENTS_MAX_BYTES`` beyond what one new copy of the project starts
with, and none may grow while the volume has less free than members' writes
must leave (``project_member_storage.MEMBER_DISK_RESERVE_BYTES``): the owner's
own agents stop only below that. The owner's agents are held to neither.

Past a limit, idle copies that hold nothing unpublished go first. Then a
command that keeps adding is stopped, while one that frees room runs on, so
the agent can delete what it no longer needs; its notes say so after every
tool call (``agent_workspaces.StepReport.over_room``). A chat that grows again
before it is back within its room has its turn ended. A chat without a copy (a
shared project on an app's source folder) is held to the same.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import shutil
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Collection
from pathlib import Path

from app import project_member_storage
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

# What each chat held when it was last measured, so one chat's check does not
# walk every other. Forgotten when a run ends or its files go (``forget``); a
# chat that is not here is measured, never taken as empty.
_held: dict[str, int] = {}


def forget(chat_id: str) -> None:
  _held.pop(chat_id, None)


def _room_home(chat_id: str) -> Path:
  return Path(get_settings().data_dir) / "chats" / chat_id


def chat_bytes(chat_id: str) -> int:
  """Everything one chat's agent can write to: its copy of the project, its
  room's home and deliverables, and its temporary files."""
  from app import agent_workspaces
  return sum(map(agent_workspaces.disk_bytes, (
    agent_workspaces.workspaces_root() / chat_id, _room_home(chat_id), agent_scratch_root() / chat_id,
  )))


def _measure(chat_id: str) -> int:
  size = _held[chat_id] = chat_bytes(chat_id)
  return size


async def release(chat_id: str) -> None:
  """Delete what the agent of a chat nobody can use any more kept outside its
  copy (``agent_workspaces.discard``): its room's home and its temporary
  files. The chat's own files and deliverables stay as long as the chat."""
  from app import agent_scratch
  await asyncio.to_thread(shutil.rmtree, _room_home(chat_id) / "agent-rooms", ignore_errors=True)
  await agent_scratch.release_if_idle(chat_id)
  forget(chat_id)


def _member_of(chat_id: str) -> str | None:
  """The member whose own chat this is, if any."""
  from app import project_guest_chats
  from app.database import SessionLocal
  with SessionLocal() as db:
    row = project_guest_chats.row(db, chat_id) if chat_id else None
    return str(row.member_id) if row is not None else None


def _other_chats(chat_id: str, member_id: str) -> set[str]:
  from app import project_guest_chats
  from app.database import SessionLocal
  with SessionLocal() as db:
    return {str(row.chat_id) for row in project_guest_chats.chats_of(db, member_id)} - {chat_id}


def _stop_commands(chat_id: str) -> int:
  """Stop the commands of the chat's current run; its agent keeps running."""
  from app.chat_event_sink import get_active_sink
  from app.process_groups import run_marker, stop_room_commands
  marker = run_marker(getattr(get_active_sink(chat_id), "run_token", None))
  return stop_room_commands(marker) if marker else 0


TURN_ENDED_MESSAGE = (
  "The agent was stopped because it kept adding files after there was no more room for them. Ask it to delete installed "
  "packages, downloads or build output it no longer needs, or delete a chat of yours in this project you no longer need."
)


async def _end_turn(chat_id: str) -> None:
  """End the chat's current run as Stop does, saying why in the chat."""
  from app.chat import stop_chat_for
  from app.chat_event_sink import _pause_note, get_active_sink
  sink = get_active_sink(chat_id)
  if sink is not None:
    sink.publish(_pause_note(TURN_ENDED_MESSAGE))
  await stop_chat_for(chat_id)


class RoomKeeper:
  """Keeps one running member's chat within its room; ``look`` is the whole
  policy. ``copy`` is the run's ``agent_workspaces.Workspace``, None for a chat
  that works in none."""

  def __init__(
    self, chat_id: str, member_id: str, copy, *,
    stop: Callable[[str], int] = _stop_commands, end: Callable[[str], Awaitable[None]] = _end_turn,
  ) -> None:
    self.chat_id, self.member_id, self.copy = chat_id, member_id, copy
    self.stop, self.end = stop, end
    self.over_room: str | None = None
    self.starting_bytes = 0
    self.floor: int | None = None  # the least it held since it was last within its room
    self.stopped = False  # its commands were stopped since then
    self.ending: asyncio.Task | None = None
    self.took = 0.0

  async def _others_bytes(self, others: Collection[str], *, again: Collection[str] = ()) -> int:
    for chat_id in others:
      if chat_id in again or chat_id not in _held:
        await asyncio.to_thread(_measure, chat_id)
    return sum(_held.get(chat_id, 0) for chat_id in others)

  async def look(self) -> None:
    from app import agent_workspaces
    began = time.monotonic()
    size = await asyncio.to_thread(_measure, self.chat_id)
    self.took = time.monotonic() - began
    others = await asyncio.to_thread(_other_chats, self.chat_id, self.member_id)
    first = self.floor is None
    if first and self.copy is not None:
      self.starting_bytes = await asyncio.to_thread(agent_workspaces.starting_bytes, self.copy)
    allowed = self.starting_bytes + MEMBER_AGENTS_MAX_BYTES
    # Idle chats' temporary files are swept without a run: each run looks at them anew.
    beyond = size + await self._others_bytes(others, again=others if first else ()) - allowed
    if beyond > 0 and others:
      await agent_workspaces.reclaim_idle(0, only=others)
      beyond = size + await self._others_bytes(others) - allowed
    room = project_member_storage.room_above_reserve()
    if beyond > 0:
      self.over_room = (
        f"Your chats in this project hold {beyond // MIB + 1} MB more than the {MEMBER_AGENTS_MAX_BYTES // MIB} MB "
        "a collaborator's agents may add on this Möbius, so commands that add more are stopped. Delete what you "
        "no longer need (installed packages, downloads, build output) and carry on. If that is not enough, ask "
        "the person you work for to delete chats of theirs they no longer need."
      )
    elif room is not None and room < 0:
      self.over_room = (
        "This Möbius is low on disk space, so commands that add files are stopped. Delete what you no longer "
        "need, and tell the person you work for that the project owner has to free some space."
      )
    else:
      self.over_room = None
    if self.copy is not None:
      self.copy.over_room = self.over_room
    if self.over_room is None or first:
      self.floor, self.stopped = size, False
      return
    self.floor = min(self.floor, size)
    if size - self.floor <= GROWTH_TOLERANCE_BYTES:
      return
    self.floor = size
    count = await asyncio.to_thread(self.stop, self.chat_id)
    log.warning("member chat %s is over its room: stopped %d command(s)", self.chat_id, count)
    if self.stopped and self.ending is None:
      # A task of its own: ending the run ends this keeper with it.
      self.ending = asyncio.create_task(self.end(self.chat_id), name=f"room-end-{self.chat_id}")
      _ending.add(self.ending)
      self.ending.add_done_callback(_ended)
    self.stopped = True


_ending: set[asyncio.Task] = set()


def _ended(task: asyncio.Task) -> None:
  _ending.discard(task)
  if not task.cancelled() and task.exception() is not None:
    log.error("ending a member's turn over its room failed", exc_info=task.exception())


async def _keep(keeper: RoomKeeper) -> None:
  while True:
    try:
      await keeper.look()
    except Exception:
      log.exception("measuring member chat %s failed", keeper.chat_id)
    await asyncio.sleep(max(CHECK_SECS, keeper.took * _MEASURING_SHARE))


@contextlib.asynccontextmanager
async def kept_within_room(chat_id: str, copy) -> AsyncIterator[None]:
  """Around a run (``agent_workspaces.session``): keep it within its room when
  the chat is a member's own, and nothing for any other chat."""
  member_id = await asyncio.to_thread(_member_of, chat_id)
  if member_id is None:
    yield
    return
  watcher = asyncio.create_task(_keep(RoomKeeper(chat_id, member_id, copy)), name=f"room-{chat_id}")
  try:
    yield
  finally:
    watcher.cancel()
    await asyncio.gather(watcher, return_exceptions=True)
    forget(chat_id)  # it may have grown since the last look
