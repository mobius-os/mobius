"""What is using the container's memory, by chat, and stopping one chat's share.

The owner reads this when memory pressure holds a turn: each chat's processes
are grouped together so the heavy one can be stopped, while everything no
chat started (the server, its services) stays in one bucket nobody can stop.

Ownership comes from the ``CHAT_ID`` every agent run puts in its environment
(``chat.py`` builds it next to ``RUN_MARKER_ENV``). A command inherits it even
when it detaches with ``setsid`` or ``nohup``, and outlives the run that
started it, so a test run left behind by an earlier turn is still attributed.
A process that dropped its environment belongs to the chat of its nearest
tagged ancestor. Shared helper hosts carry no ``CHAT_ID`` (``helper_hosts``
passes it per turn), so they count as Möbius itself.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import logging
import os
from pathlib import Path
from typing import Any

from app.browser_processes import is_browser_argv0
from app.memory_observability import cgroup_memory_snapshot, process_memory_snapshot
from app.resource_pressure import assess_memory_pressure

log = logging.getLogger(__name__)

PROC_ROOT = Path("/proc")
# Long enough for pytest or vitest to stop their workers on SIGTERM.
STOP_GRACE_SECONDS = 2.0
SERVICES_TITLE = "Möbius and services"

# Kinds whose descendants are its workers (pytest-xdist and vitest workers run
# as plain python or node). The rest name only themselves: the agent CLI is an
# ancestor of every tool command, so it must never absorb them.
_TREE_KINDS = frozenset({"Test run", "Build"})
_BUILD_TOOLS = {"vite", "rolldown", "esbuild", "tsc", "webpack"}


@dataclass(frozen=True)
class _Process:
  pid: int
  parent: int
  start_ticks: int
  own_chat_id: str | None
  kind: str
  bytes: int


def _read(path: Path) -> bytes | None:
  try:
    return path.read_bytes()
  except OSError:
    return None


def _kind(argv: list[str]) -> str:
  """What a process is, as the owner reads it. A fixed word, never the
  command line, which can carry tokens."""
  if argv and is_browser_argv0(argv[0]):
    return "Browser"
  names = [os.path.basename(arg.split(" ", 1)[0]) for arg in argv[:4]]
  if "pytest" in argv[:4] or any(n.startswith(("pytest", "vitest")) for n in names):
    return "Test run"
  if any(n.split(".")[0] in _BUILD_TOOLS for n in names):
    return "Build"
  if any(agent in n for agent in ("claude", "codex") for n in names[:2]):
    return "Agent"
  return "Command"


def _process_table(proc_root: Path, *, measure: bool) -> dict[int, _Process]:
  """Every readable live process except this server, with its memory when
  ``measure`` is set (ownership alone needs none).

  PSS (``smaps_rollup``) counts pages shared between processes once, so the
  workers of one test run do not add up to more than the machine has.
  """
  table: dict[int, _Process] = {}
  own = os.getpid()
  try:
    entries = os.listdir(proc_root)
  except OSError:
    return table
  for entry in entries:
    if not entry.isdigit() or int(entry) == own:
      continue
    pid = int(entry)
    root = proc_root / entry
    stat = _read(root / "stat")
    if stat is None:
      continue
    try:
      fields = stat.rsplit(b") ", 1)[1].split()
      if fields[0] in (b"Z", b"X"):
        continue
      parent, start_ticks = int(fields[1]), int(fields[19])
    except (IndexError, ValueError):
      continue
    environ = _read(root / "environ")
    if environ is None:
      continue  # unreadable (another user's or protected): not ours to count or stop
    chat_id = next(
      (item[8:].decode("ascii", "replace") for item in environ.split(b"\0")
       if item.startswith(b"CHAT_ID=")),
      "",
    ) or None
    argv = [
      part.decode("utf-8", "replace")
      for part in (_read(root / "cmdline") or b"").split(b"\0") if part
    ]
    size = 0
    if measure:
      snapshot = process_memory_snapshot(pid, proc_root=proc_root)
      if not snapshot.get("available"):
        continue
      size = snapshot.get("pss_bytes")
      if size is None:
        size = snapshot.get("rss_bytes") or 0
    table[pid] = _Process(
      pid=pid, parent=parent, start_ticks=start_ticks, own_chat_id=chat_id,
      kind=_kind(argv), bytes=int(size),
    )
  return table


def _ancestors(table: dict[int, _Process], pid: int):
  """``pid``'s ancestors in the table, nearest first.

  A parent that started after its child is a reused pid, not the real parent.
  """
  process, seen = table[pid], {pid}
  while process.parent in table and process.parent not in seen:
    parent = table[process.parent]
    if parent.start_ticks > process.start_ticks:
      return
    seen.add(parent.pid)
    yield parent
    process = parent


def _attribute(table: dict[int, _Process]) -> dict[int, tuple[str | None, str]]:
  """Each pid's owning chat (``None`` for Möbius) and the kind it counts as."""
  owners: dict[int, tuple[str | None, str]] = {}
  for pid, process in table.items():
    chat_id, kind = process.own_chat_id, process.kind
    for ancestor in _ancestors(table, pid):
      if chat_id is None:
        chat_id = ancestor.own_chat_id
      if kind not in _TREE_KINDS and ancestor.kind in _TREE_KINDS:
        kind = ancestor.kind
    owners[pid] = (chat_id, kind)
  return owners


def _chat_details(db, chat_ids: set[str]) -> dict[str, dict[str, Any]]:
  from app import models
  if not chat_ids:
    return {}
  details = {
    chat.id: {"title": chat.title, "parent_chat_id": None}
    for chat in db.query(models.Chat.id, models.Chat.title).filter(
      models.Chat.id.in_(chat_ids),
    )
  }
  for child_id, parent_id in db.query(
    models.Delegation.child_chat_id, models.Delegation.parent_chat_id,
  ).filter(models.Delegation.child_chat_id.in_(chat_ids)):
    if child_id in details:
      details[child_id]["parent_chat_id"] = parent_id
  return details


def _memory_totals() -> dict[str, Any]:
  snapshot = cgroup_memory_snapshot()
  pressure = assess_memory_pressure(snapshot)
  return {
    "used_bytes": snapshot.get("working_set_bytes"),
    "limit_bytes": snapshot.get("limit_bytes"),
    "ratio": pressure.get("working_set_ratio"),
    "state": pressure.get("state"),
    "critical_at_ratio": pressure.get("critical_at_ratio"),
  }


def memory_consumers(db, *, proc_root: Path = PROC_ROOT) -> dict[str, Any]:
  """Memory per chat, largest first, plus the Möbius bucket and cgroup totals.

  Each chat names its largest kind of work (``top``): a plain label such as
  "Test run" and how many processes it spans, for example pytest with its
  workers. Reading every process's ``smaps_rollup`` is proportional to the
  process count; it runs only when the owner asks.
  """
  table = _process_table(proc_root, measure=True)
  owners = _attribute(table)
  groups: dict[str | None, dict[str, dict[str, int]]] = {}
  for pid, (chat_id, label) in owners.items():
    totals = groups.setdefault(chat_id, {}).setdefault(
      label, {"bytes": 0, "process_count": 0},
    )
    totals["bytes"] += table[pid].bytes
    totals["process_count"] += 1

  def summary(kinds: dict[str, dict[str, int]]) -> dict[str, Any]:
    label, top = max(kinds.items(), key=lambda item: item[1]["bytes"])
    return {
      "bytes": sum(kind["bytes"] for kind in kinds.values()),
      "process_count": sum(kind["process_count"] for kind in kinds.values()),
      "top": {"label": label, **top},
    }

  details = _chat_details(db, {cid for cid in groups if cid is not None})
  chats = []
  for chat_id, kinds in groups.items():
    if chat_id is None:
      continue
    detail = details.get(chat_id, {})
    chats.append({
      "chat_id": chat_id,
      "title": detail.get("title"),
      "is_helper": detail.get("parent_chat_id") is not None,
      "parent_chat_id": detail.get("parent_chat_id"),
      # Stop needs the chat row (a deleted chat keeps it); work tagged with an
      # id that has none is listed but cannot be stopped from here.
      "stoppable": chat_id in details,
      **summary(kinds),
    })
  chats.sort(key=lambda row: row["bytes"], reverse=True)
  services = summary(groups[None]) if None in groups else {
    "bytes": 0, "process_count": 0, "top": None,
  }
  # The server reads its own memory too; it is never in the process table.
  server = process_memory_snapshot()
  services["bytes"] += int(server.get("pss_bytes") or server.get("rss_bytes") or 0)
  services["process_count"] += 1
  return {
    "memory": _memory_totals(),
    "chats": chats,
    "services": {"title": SERVICES_TITLE, "stoppable": False, **services},
  }


def chat_processes(
  chat_id: str, *, proc_root: Path = PROC_ROOT,
) -> list[tuple[int, int]]:
  """``(pid, start_ticks)`` of one chat's processes, browsers excluded.

  The chat's browser has its own exact-owner cleanup
  (``browser_processes.reset_browser_processes``), which also finds the
  helpers Chrome strips of their environment.
  """
  table = _process_table(proc_root, measure=False)
  return [
    (pid, table[pid].start_ticks)
    for pid, (owner, kind) in _attribute(table).items()
    if owner == chat_id and kind != "Browser"
  ]


async def stop_chat_processes(chat_id: str, db) -> dict[str, Any]:
  """Stop one chat's work to free memory, keeping the chat and its transcript.

  A running turn ends through the ordinary chat Stop (``stop_chat_for``), which
  already ends that run's process group and every command carrying its run
  marker. What it cannot reach is work an earlier turn of the same chat left
  running, such as a detached test run. Those processes are listed before the
  Stop, then whatever survives is sent SIGTERM and, after a short grace,
  SIGKILL. Listing first means a turn that starts after the Stop is never
  touched. The browser is reset only while no turn runs, because a running
  turn owns its browser.
  """
  from app.browser_processes import SessionResetError, reset_browser_processes
  from app.chat import is_chat_running, stop_chat_for
  from app.process_groups import terminate_exact_processes

  leftovers = await asyncio.to_thread(chat_processes, chat_id)
  turn_stopped = False
  if is_chat_running(chat_id):
    outcome = await stop_chat_for(chat_id, db=db, actor="owner")
    turn_stopped = outcome.stopped
  ended = await asyncio.to_thread(
    terminate_exact_processes, leftovers, grace_seconds=STOP_GRACE_SECONDS,
  )
  browser_closed = False
  if not is_chat_running(chat_id):
    try:
      browser_closed = await asyncio.to_thread(
        reset_browser_processes, chat_id=chat_id,
      )
    except SessionResetError:
      log.warning("memory stop could not close the browser chat_id=%s", chat_id)
  log.info(
    "memory stop chat_id=%s turn_stopped=%s processes_ended=%d browser_closed=%s",
    chat_id, turn_stopped, ended, browser_closed,
  )
  return {
    "chat_id": chat_id,
    "turn_stopped": turn_stopped,
    "processes_ended": ended,
    "browser_closed": browser_closed,
  }
