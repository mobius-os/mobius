"""Small, fail-closed helpers for isolated Unix process groups."""

from __future__ import annotations

import functools
import logging
import os
import random
import signal
import time
from typing import NamedTuple

BACKGROUND_PROCESS_NICE = 5
# Kernel oom_score_adj (max 1000). The container's own value is inherited by
# every process, so the kernel otherwise kills whichever process is largest —
# usually the server, taking every chat down with it (2026-09-03 incident).
# Marking agent groups as the preferred victim makes an out-of-memory event
# cost the one chat that grew, which then shows an ordinary resumable error.
AGENT_OOM_SCORE_ADJ = 1000
# A turn the owner started directly stays killable before the server (which
# keeps the container's value) but well after helper, delegated, scheduled and
# automatic work, so a helper's test run is what an out-of-memory event takes
# rather than the owner's own chat. Tool commands inherit the value.
OWNER_TURN_OOM_SCORE_ADJ = 300


def agent_oom_score_adj(*, owner_turn: bool) -> int:
  """The OOM preference for one agent turn's processes."""
  return OWNER_TURN_OOM_SCORE_ADJ if owner_turn else AGENT_OOM_SCORE_ADJ


@functools.cache
def agent_cpus() -> frozenset[int] | None:
  """The processors background groups may use; None leaves them unrestricted.

  Nice only orders processes. A container's CPU quota is spent by all of them
  together, so low-priority test runs could use it up early in every period,
  and the kernel then stopped the server as well until the next one (43% of
  periods on 2026-12-24, with requests taking up to a minute). One core of the
  quota therefore stays out of their reach. Tools that size themselves by
  processor count (``nproc``, pytest-xdist) see this number too, instead of
  the whole host's.

  Every group shares one set, because separate sets would add up past the
  quota. It is drawn at random so containers on one host do not all choose the
  same processors. A quota of one core or less has none to spare, so only their
  priority protects the server there.
  """
  from app.local_metrics import cpu_quota_cores

  quota = cpu_quota_cores()
  if quota is None or quota <= 1 or not hasattr(os, "sched_getaffinity"):
    return None
  available = sorted(os.sched_getaffinity(0))
  count = max(1, int(quota) - 1)
  if count >= len(available):
    return None
  return frozenset(random.sample(available, count))


def isolated_process_group_id(pid: object) -> int | None:
  """Return ``pid`` only when it provably leads a private process group."""
  if not isinstance(pid, int) or pid <= 1:
    return None
  try:
    pgid = os.getpgid(pid)
  except (OSError, ProcessLookupError):
    return None
  if pgid != pid or pgid == os.getpgrp():
    return None
  return pgid


def lower_process_group_priority(
  pgid: int | None,
  *,
  logger: logging.Logger,
  label: str,
  oom_score_adj: int = AGENT_OOM_SCORE_ADJ,
) -> bool:
  """Give one proven-private process group background priority.

  Background means three things the kernel decides separately: CPU order
  (nice), which processors it may use (``agent_cpus``), and which process dies
  first when the container runs out of memory (``oom_score_adj``, the
  preferred-victim ``AGENT_OOM_SCORE_ADJ`` unless the caller names another).
  Setting the group leader before it creates most descendants also makes all
  three the inherited default for later children. Failure is intentionally
  non-fatal: isolation and cleanup remain useful even on a runtime without
  ``setpriority`` or ``/proc`` support.
  """
  if not isinstance(pgid, int) or isolated_process_group_id(pgid) != pgid:
    return False
  members = _process_group_members(pgid)
  # Before the priority: a member's room already runs at nice 19, which this
  # server may not raise, and that refusal ends the call.
  _hold_to_agent_cpus(members, logger=logger, label=label)
  try:
    os.setpriority(
      os.PRIO_PGRP,
      pgid,
      BACKGROUND_PROCESS_NICE,
    )
  except (AttributeError, OSError) as exc:
    logger.warning(
      "%s priority adjustment failed pgid=%s: %s",
      label,
      pgid,
      exc,
    )
    return False
  for pid in members:
    try:
      with open(f"/proc/{pid}/oom_score_adj", "w") as handle:
        handle.write(str(oom_score_adj))
    except OSError as exc:
      # A member that already exited (a startup command its parent has not
      # reaped yet) holds no memory, and the kernel gives its /proc files to
      # root, so the write is refused; there is nothing to adjust.
      if _has_exited(pid):
        continue
      logger.warning(
        "%s OOM preference failed pid=%s pgid=%s: %s", label, pid, pgid, exc,
      )
  return True


def _hold_to_agent_cpus(
  pids: list[int], *, logger: logging.Logger, label: str,
) -> None:
  """Keep every thread of ``pids`` on the background processors.

  The kernel keeps this per thread, and a child inherits it from the thread
  that started it, so setting only the main thread would miss some commands.
  A thread with a narrower limit of its own (a member's room) keeps to the
  processors both allow, or takes the shared set when none is in both.
  """
  cpus = agent_cpus()
  if cpus is None:
    return
  for pid in pids:
    try:
      threads = [int(name) for name in os.listdir(f"/proc/{pid}/task")]
    except OSError:
      continue  # exited since the group was listed
    for thread in threads:
      try:
        os.sched_setaffinity(thread, (os.sched_getaffinity(thread) & cpus) or cpus)
      except ProcessLookupError:
        continue
      except OSError as exc:
        logger.warning("%s processor limit failed pid=%s: %s", label, pid, exc)
        break


def _has_exited(pid: int) -> bool:
  """Whether ``pid`` is gone or a zombie awaiting its parent."""
  try:
    with open(f"/proc/{pid}/stat") as handle:
      state = handle.read().rsplit(")", 1)[1].split()[0]
  except (OSError, IndexError):
    return True
  return state in ("Z", "X")


def _process_group_members(pgid: int) -> list[int]:
  """Current members of ``pgid``; the leader alone when /proc is unavailable."""
  members: list[int] = []
  try:
    entries = os.listdir("/proc")
  except OSError:
    return [pgid]
  for entry in entries:
    if not entry.isdigit():
      continue
    pid = int(entry)
    try:
      if os.getpgid(pid) == pgid:
        members.append(pid)
    except (OSError, ProcessLookupError):
      continue
  return members or [pgid]


def terminate_process_group(
  pgid: int | None,
  *,
  logger: logging.Logger,
  label: str,
  grace_seconds: float = 0.25,
) -> bool:
  """TERM then KILL one already-verified private process group."""
  if not isinstance(pgid, int) or pgid <= 1 or pgid == os.getpgrp():
    return False
  try:
    os.killpg(pgid, signal.SIGTERM)
  except ProcessLookupError:
    return False
  except OSError as exc:
    logger.warning("%s SIGTERM failed pgid=%s: %s", label, pgid, exc)
    return False

  deadline = time.monotonic() + max(0.0, grace_seconds)
  while time.monotonic() < deadline:
    try:
      os.killpg(pgid, 0)
    except ProcessLookupError:
      return True
    except OSError:
      break
    time.sleep(min(0.025, max(0.0, deadline - time.monotonic())))

  try:
    os.killpg(pgid, signal.SIGKILL)
  except ProcessLookupError:
    pass
  except OSError as exc:
    logger.warning("%s SIGKILL failed pgid=%s: %s", label, pgid, exc)
  return True


# Every agent run's environment carries a unique run marker (RUN_MARKER_ENV,
# derived from its run token), and every command the agent starts inherits it. Providers start each tool command in its own
# session, so a command is NOT in the agent's process group: when the agent
# process dies abruptly (an out-of-memory kill, a crash) its commands are
# re-parented to container init and keep running. The inherited marker is the
# one ownership record that survives that, so it names exactly this run's
# processes and never another chat's or a later run's.
RUN_TOKEN_ENV = "MOBIUS_RUN_TOKEN"
# The non-secret twin every agent run carries, delegated helpers included (they
# never receive the run token). Scheduled app jobs carry one of their own too,
# so the storage guard can stop a job that is filling the volume. A shared
# helper host names each helper turn's commands with it, and a provider may
# persist it in session history, so it must reveal nothing: it is a one-way
# digest of the run token.
RUN_MARKER_ENV = "MOBIUS_RUN_MARKER"


def run_marker(run_token: str | None) -> str:
  """The public process marker for one run token ("" without a token)."""
  if not run_token:
    return ""
  import hashlib
  return hashlib.sha256(f"mobius-run-marker:{run_token}".encode()).hexdigest()[:32]


def _start_ticks(pid: int) -> int:
  """Process start time, which tells one incarnation of a PID from its reuse."""
  with open(f"/proc/{pid}/stat", "rb") as handle:
    fields = handle.read().rsplit(b") ", 1)[1].split()
  if fields[0] == b"Z":
    raise ProcessLookupError(pid)
  return int(fields[19])


def run_owned_processes(marker: str) -> list[tuple[int, int]]:
  """``(pid, start_ticks)`` of live processes carrying one run marker.

  Unreadable processes are not ours: another user's environment is private,
  and a process that hides its own (non-dumpable) was not started by a shell
  command. Missing processes are ordinary scan races.
  """
  if not marker:
    return []
  # The chat's browser has its own graceful owner (turn teardown closes it so
  # the profile flushes before anything is killed); never pre-empt it here.
  from app.browser_processes import is_browser_argv0
  needle = f"{RUN_MARKER_ENV}={marker}".encode()
  own = os.getpid()
  owned: list[tuple[int, int]] = []
  try:
    entries = os.listdir("/proc")
  except OSError:
    return owned
  for entry in entries:
    if not entry.isdigit() or int(entry) == own:
      continue
    pid = int(entry)
    try:
      with open(f"/proc/{pid}/environ", "rb") as handle:
        if needle not in handle.read().split(b"\0"):
          continue
      with open(f"/proc/{pid}/cmdline", "rb") as handle:
        argv0 = handle.read().split(b"\0", 1)[0].decode("utf-8", "replace")
      if is_browser_argv0(argv0):
        continue
      owned.append((pid, _start_ticks(pid)))
    except (OSError, ProcessLookupError, ValueError, IndexError):
      continue
  return owned


class _MarkedProcess(NamedTuple):
  marker: str
  parent: int
  session: int
  start_ticks: int
  name: str


def _marked_processes() -> dict[int, _MarkedProcess]:
  """Every readable process carrying any run marker, by pid.

  ``name`` is the argv0 basename. Same readability rules as
  :func:`run_owned_processes`.
  """
  prefix = f"{RUN_MARKER_ENV}=".encode()
  own = os.getpid()
  marked: dict[int, _MarkedProcess] = {}
  try:
    entries = os.listdir("/proc")
  except OSError:
    return marked
  for entry in entries:
    if not entry.isdigit() or int(entry) == own:
      continue
    pid = int(entry)
    try:
      with open(f"/proc/{pid}/environ", "rb") as handle:
        marker = next(
          (
            item[len(prefix):].decode("ascii", "replace")
            for item in handle.read().split(b"\0")
            if item.startswith(prefix)
          ),
          "",
        )
      if not marker:
        continue
      with open(f"/proc/{pid}/stat", "rb") as handle:
        fields = handle.read().rsplit(b") ", 1)[1].split()
      if fields[0] == b"Z":
        continue
      with open(f"/proc/{pid}/cmdline", "rb") as handle:
        argv0 = handle.read().split(b"\0", 1)[0].decode("utf-8", "replace")
      marked[pid] = _MarkedProcess(
        marker=marker,
        parent=int(fields[1]),
        session=int(fields[3]),
        start_ticks=int(fields[19]),
        name=os.path.basename(argv0),
      )
    except (OSError, ValueError, IndexError):
      continue
  return marked


def _agent_runtime_processes(marked: dict[int, _MarkedProcess]) -> set[int]:
  """The marked processes that are an agent runtime's own machinery.

  A runtime root is a process this server launched itself (the Claude CLI,
  the Codex app-server wrapper, whatever its executable is called). Everything
  that stayed in its root's session belongs to the runtime: the native Codex
  binary behind its ``node`` wrapper and the stdio MCP servers the runtime
  started. A root launched with ``setsid`` leads that session, so only its
  own processes can be in it. A root launched without it (a development host
  without ``setsid``) shares the server's session, so there a process must
  also descend from the root. An orphaned command re-parented away from its
  runtime can never pass for one.

  This rests on one provider behaviour, which the run marker relies on too
  (see RUN_MARKER_ENV): each tool command starts in a new session, so it and
  its descendants leave the runtime's session. The Claude CLI is observed to
  do this; for Codex it is assumed, not observed. A provider that gave commands
  only a new process group would have them spared here, and they would end
  with the turn's pause instead, a few seconds later.
  """
  server = os.getpid()
  roots = {pid for pid, proc in marked.items() if proc.parent == server}
  runtime = set(roots)
  for pid, proc in marked.items():
    if proc.session in roots:
      runtime.add(pid)
      continue
    ancestor, seen = proc.parent, {pid}
    while ancestor in marked and ancestor not in roots and ancestor not in seen:
      seen.add(ancestor)
      ancestor = marked[ancestor].parent
    if ancestor in roots and proc.session == marked[ancestor].session:
      runtime.add(pid)
  return runtime


def stop_agent_commands(*, spare_markers: frozenset[str] = frozenset()) -> int:
  """Freeze, then kill, every command agent runs or app jobs started.

  For a volume about to fill: the writer is almost always a command an agent
  started (an install, a download, a build) or a scheduled app job, and
  waiting for an agent's turn to be interrupted gives it seconds more to
  write. Every process carrying a run marker is stopped at once (SIGSTOP),
  then killed (SIGKILL also ends a stopped process, so nothing is ever left
  frozen), except runs whose marker is in ``spare_markers``, the agent
  runtimes themselves with their MCP servers (identified by process position,
  :func:`_agent_runtime_processes`, so the turn can still be paused cleanly
  and keep its tools), and browsers, which keep their graceful owners.
  Returns how many processes were killed.
  """
  from app.browser_processes import BROWSERS, DAEMONS
  spared_names = BROWSERS | DAEMONS
  marked = _marked_processes()
  runtime = _agent_runtime_processes(marked)
  victims = [
    (pid, proc.start_ticks)
    for pid, proc in marked.items()
    if proc.marker not in spare_markers
    and pid not in runtime
    and proc.name not in spared_names
  ]
  for pid, ticks in victims:
    _signal_same_process(pid, ticks, signal.SIGSTOP)
  return sum(
    1 for pid, ticks in victims
    if _signal_same_process(pid, ticks, signal.SIGKILL)
  )


def _processes() -> dict[int, tuple[int, int, int]]:
  """Every live process: pid -> (parent, session, start_ticks)."""
  found: dict[int, tuple[int, int, int]] = {}
  for entry in os.listdir("/proc"):
    if not entry.isdigit():
      continue
    try:
      with open(f"/proc/{entry}/stat", "rb") as handle:
        fields = handle.read().rsplit(b") ", 1)[1].split()
    except (OSError, IndexError):
      continue
    if fields[0] != b"Z":
      found[int(entry)] = (int(fields[1]), int(fields[3]), int(fields[19]))
  return found


# Scans for what a command started between being found and being frozen.
_STOP_ROUNDS = 5


def stop_room_commands(marker: str) -> int:
  """Freeze, then kill, every command one guest room's run started, whether
  or not it still carries the run's marker (``env -i`` drops it).

  They are found by position: a guest room's supervisor is its subreaper
  (``mobius_fence --guest-limits``), so whatever the room starts stays below
  it, and a command is what left the runtime's session
  (:func:`_agent_runtime_processes`). Returns how many were killed.
  """
  server = os.getpid()
  sessions = {
    pid: proc.session for pid, proc in _marked_processes().items()
    if proc.marker == marker and proc.parent == server
  }
  killed: set[tuple[int, int]] = set()
  for _round in range(_STOP_ROUNDS):
    processes = _processes()

    def room_of(pid: int) -> int | None:
      seen = set()
      while pid in processes and pid not in seen:
        if pid in sessions:
          return pid
        seen.add(pid)
        pid = processes[pid][0]
      return None

    victims = [
      (pid, ticks) for pid, (_parent, session, ticks) in processes.items()
      if (pid, ticks) not in killed
      and (root := room_of(pid)) is not None and session != sessions[root]
    ]
    if not victims:
      break
    for pid, ticks in victims:
      _signal_same_process(pid, ticks, signal.SIGSTOP)
    killed.update(
      (pid, ticks) for pid, ticks in victims if _signal_same_process(pid, ticks, signal.SIGKILL)
    )
  return len(killed)


def _signal_same_process(pid: int, ticks: int, sig: signal.Signals) -> bool:
  """Signal ``pid`` only if it is still the recorded incarnation."""
  fd = None
  try:
    if hasattr(os, "pidfd_open"):
      fd = os.pidfd_open(pid)
    if _start_ticks(pid) != ticks:
      return False
    if fd is not None:
      signal.pidfd_send_signal(fd, sig)
    else:
      os.kill(pid, sig)
    return True
  except (OSError, ProcessLookupError, ValueError, IndexError):
    return False
  finally:
    if fd is not None:
      os.close(fd)


def terminate_run_processes(
  marker: str | None,
  *,
  logger: logging.Logger,
  label: str,
  grace_seconds: float = 0.25,
) -> int:
  """TERM then KILL every process still carrying one ended run's marker."""
  if not marker:
    return 0
  signalled = terminate_exact_processes(
    run_owned_processes(marker), grace_seconds=grace_seconds,
  )
  if signalled:
    logger.info("%s: ended %d leftover run process(es)", label, signalled)
  return signalled


def terminate_exact_processes(
  processes: list[tuple[int, int]], *, grace_seconds: float = 0.25,
) -> int:
  """TERM, then KILL after ``grace_seconds``, each ``(pid, start_ticks)``.

  Every signal revalidates the start time, so a pid reused since the list was
  taken is never touched. Returns how many processes received SIGTERM.
  """
  signalled = [p for p in processes if _signal_same_process(*p, signal.SIGTERM)]
  survivors = signalled
  deadline = time.monotonic() + max(0.0, grace_seconds)
  while survivors and time.monotonic() < deadline:
    time.sleep(0.025)
    survivors = [p for p in survivors if _is_same_process(*p)]
  for pid, ticks in survivors:
    _signal_same_process(pid, ticks, signal.SIGKILL)
  return len(signalled)


def _is_same_process(pid: int, ticks: int) -> bool:
  try:
    return _start_ticks(pid) == ticks
  except (OSError, ProcessLookupError, ValueError, IndexError):
    return False


def terminate_agent_processes(
  pgid: int | None,
  *,
  run_marker: str | None,
  logger: logging.Logger,
  label: str,
  grace_seconds: float = 0.25,
) -> bool:
  """End everything one agent run started: its group, then its commands.

  The group holds the agent and its direct helpers; commands in their own
  sessions are found by the run marker they inherited (see RUN_MARKER_ENV).
  """
  group_found = terminate_process_group(
    pgid, logger=logger, label=label, grace_seconds=grace_seconds,
  )
  leftovers = terminate_run_processes(
    run_marker, logger=logger, label=label, grace_seconds=grace_seconds,
  )
  return group_found or leftovers > 0
