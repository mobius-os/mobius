#!/usr/bin/env python3
"""Run the container boot, and rerun it in place for a planned restart.

A planned restart used to end the container and rely on the host to start it
again. That made every restart depend on the host's restart policy: Railway's
default ``ON_FAILURE`` never revives the clean exit a planned stop reports, so
an instance whose service was not explicitly set to ``ALWAYS`` stayed down
until someone redeployed it. A restart that never leaves the container works
on every host and restart setting, and reports no stop to the host at all.

This frozen, root-owned process sits between ``tini`` and ``entrypoint.sh``:

* ``SIGUSR1`` is the planned-restart request. Only root can send it to this
  process; the entrypoint's restart poller sends it after the restart ledger
  has accepted the exact authenticated request. The supervisor stops the
  current boot, clears every process that boot left behind, and runs the same
  command again, which begins a fresh boot (new boot id, ledger and source
  selection). The container's filesystem persists, including ``/tmp`` and
  ``/run``, so per-boot files there must be cleared by the boot that owns them.
* Stop signals (``SIGTERM``, ``SIGINT``, ``SIGHUP``, ``SIGQUIT``) belong to the
  host. They are forwarded, and the supervisor then exits with the boot's own
  status, so ``tini -e 143`` still reports a host stop as a clean exit. Before
  exiting it has the restart ledger accept the pause the platform recorded for
  its working chats, so they continue when the host starts Möbius again.
* A boot asked to stop, by either, gets ``BOOT_STOP_SECONDS`` and is then
  killed, however many stop signals arrive meanwhile.
* Any other end of the boot (a crash, a failed start, the restart path's
  ``SIGKILL`` backstop) is never retried here. It ends the container with its
  real status, so the host's own restart policy keeps owning crash recovery and
  an unexpected crash can never look like a planned restart.

The supervisor is a child subreaper: processes the boot orphans reparent to it
rather than escaping to the outer init, so "everything the old boot left
behind" is exactly this process's descendants. That keeps the cleanup inside
the boot's own process tree even if the container shares a host PID namespace.
"""

from __future__ import annotations

import contextlib
import ctypes
import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import NoReturn

PLANNED_RESTART_SIGNAL = signal.SIGUSR1
HOST_STOP_SIGNALS = (signal.SIGTERM, signal.SIGINT, signal.SIGHUP, signal.SIGQUIT)
_HANDLED_SIGNALS = (PLANNED_RESTART_SIGNAL, *HOST_STOP_SIGNALS)
# The entrypoint's restart poller reads this to find the process it signals.
SUPERVISOR_PID_ENV = "MOBIUS_SUPERVISOR_PID"
# The boot's identity. entrypoint.sh keeps an inherited value and only mints a
# fresh one when it is unset.
BOOT_ID_ENV = "MOBIUS_BOOT_ID"
# Inside the ten seconds Docker allows by default before it kills the container.
BOOT_STOP_SECONDS = 5
# Leftovers get a polite SIGTERM, then SIGKILL. Uvicorn's own graceful window
# has already passed by the time the boot's main process exits.
LEFTOVER_TERM_GRACE_SECONDS = 5.0
LEFTOVER_KILL_GRACE_SECONDS = 5.0
_PR_SET_CHILD_SUBREAPER = 36
_PYTHON_IGNORED_SIGNALS = (signal.SIGPIPE, signal.SIGXFSZ)
_PROC = Path("/proc")
_RESTART_LEDGER = Path(__file__).with_name("restart_ledger.py")


def _log(message: str) -> None:
  print(f"container-supervisor: {message}", file=sys.stderr, flush=True)


def _exec_boot(command: list[str], env: dict[str, str]) -> NoReturn:
  """In the forked child: undo this process's own signal setup, then exec.

  The boot must start with the signal handling it would have had directly
  under tini: Python's ignored SIGPIPE and SIGXFSZ restored to default, no
  handler of this supervisor's, and an empty signal mask. The handled signals
  are still blocked here, so none of their handlers can run in the child
  before they are reset. Never returns; a failed exec ends the child with
  status 127, as a shell reports a command it cannot run.
  """
  try:
    for signum in (*_PYTHON_IGNORED_SIGNALS, *_HANDLED_SIGNALS):
      signal.signal(signum, signal.SIG_DFL)
    signal.pthread_sigmask(signal.SIG_SETMASK, ())
    os.execvpe(command[0], command, env)
  except BaseException as error:
    with contextlib.suppress(BaseException):
      os.write(2, f"container-supervisor: cannot start {command[0]}: {error}\n".encode())
  finally:
    os._exit(127)


def _become_child_subreaper() -> None:
  libc = ctypes.CDLL(None, use_errno=True)
  if libc.prctl(_PR_SET_CHILD_SUBREAPER, 1, 0, 0, 0) != 0:
    raise OSError(ctypes.get_errno(), "prctl(PR_SET_CHILD_SUBREAPER) failed")


def _parent_pids() -> dict[int, int]:
  """Map every live, non-zombie process to its parent."""
  parents: dict[int, int] = {}
  for entry in _PROC.iterdir():
    if not entry.name.isdigit():
      continue
    try:
      stat = (entry / "stat").read_text()
    except OSError:
      continue
    # ``comm`` may contain spaces or parentheses; the fields after its last
    # closing parenthesis are fixed: state, ppid, ...
    fields = stat[stat.rfind(")") + 2:].split()
    if len(fields) < 2 or fields[0] == "Z":
      continue
    parents[int(entry.name)] = int(fields[1])
  return parents


def _descendants(root: int) -> list[int]:
  parents = _parent_pids()
  found: list[int] = []
  for pid in parents:
    ancestor = parents.get(pid)
    seen = {pid}
    while ancestor is not None and ancestor not in seen:
      if ancestor == root:
        found.append(pid)
        break
      seen.add(ancestor)
      ancestor = parents.get(ancestor)
  return found


def _reap_finished_children() -> None:
  while True:
    try:
      pid, _ = os.waitpid(-1, os.WNOHANG)
    except ChildProcessError:
      return
    if pid == 0:
      return


def clear_leftover_processes() -> list[int]:
  """Stop every descendant of this supervisor; return any that survived."""
  me = os.getpid()
  for sig, grace in (
    (signal.SIGTERM, LEFTOVER_TERM_GRACE_SECONDS),
    (signal.SIGKILL, LEFTOVER_KILL_GRACE_SECONDS),
  ):
    remaining = _descendants(me)
    if not remaining:
      return []
    for pid in remaining:
      try:
        os.kill(pid, sig)
      except ProcessLookupError:
        pass
    deadline = time.monotonic() + grace
    while time.monotonic() < deadline:
      _reap_finished_children()
      if not _descendants(me):
        return []
      time.sleep(0.05)
  _reap_finished_children()
  return _descendants(me)


def exit_status(wait_status: int) -> int:
  """Shell-style status: a signal death becomes ``128 + signal``."""
  if os.WIFSIGNALED(wait_status):
    return 128 + os.WTERMSIG(wait_status)
  return os.waitstatus_to_exitcode(wait_status)


def _accept_host_stop() -> None:
  """Let the next boot continue the chats the platform paused for this stop.

  Best effort: without it those chats wait for a manual Resume.
  """
  try:
    subprocess.run(
      [sys.executable, "-P", str(_RESTART_LEDGER), "accept-host-stop"],
      stdout=subprocess.DEVNULL, timeout=5, check=False,
    )
  except (OSError, subprocess.SubprocessError) as error:
    _log(f"could not record the host stop: {error}")


class Supervisor:
  def __init__(self, command: list[str]) -> None:
    self.command = command
    self.child: int | None = None
    self.restart_requested = False
    self.stop_signal: int | None = None
    self.stop_timed_out = False
    self.boots_started = 0

  def _on_planned_restart(self, signum, frame) -> None:
    self.restart_requested = True
    self._stop_child(signal.SIGTERM)

  def _on_host_stop(self, signum, frame) -> None:
    self.stop_signal = signum
    self._stop_child(signum)

  def _on_stop_timeout(self, signum, frame) -> None:
    self.stop_timed_out = True
    self._signal_child(signal.SIGKILL)

  def _stop_child(self, signum: int) -> None:
    self._signal_child(signum)
    if self.child is not None and signal.getitimer(signal.ITIMER_REAL)[0] == 0:
      signal.setitimer(signal.ITIMER_REAL, BOOT_STOP_SECONDS)

  def _signal_child(self, signum: int) -> None:
    if self.child is None:
      return
    try:
      os.kill(self.child, signum)
    except ProcessLookupError:
      pass

  def _start_boot(self) -> bool:
    """Start a fresh boot, unless a host stop has already arrived.

    The handled signals stay blocked from the stop check until ``self.child``
    is set, so a stop or restart signal is either seen by that check or
    forwarded to the new boot, never lost in between. A restart request can
    only belong to the boot that is running when it arrives.

    Only the first boot keeps an inherited boot id: a wrapper that admitted
    this container (the self-hosted boot-admission gate) bound that id to the
    first boot alone. Every rerun is a new boot and must mint its own id, or
    the restart ledger would not bind the accepted restart to it and nothing
    could tell the new boot from the old one.
    """
    env = dict(os.environ)
    env[SUPERVISOR_PID_ENV] = str(os.getpid())
    if self.boots_started:
      env.pop(BOOT_ID_ENV, None)
    previous = signal.pthread_sigmask(signal.SIG_BLOCK, _HANDLED_SIGNALS)
    try:
      if self.stop_signal is not None:
        return False
      self.restart_requested = False
      self.stop_timed_out = False
      self.boots_started += 1
      # fork and exec, like tini, rather than posix_spawn: where clone3 is
      # unavailable (container seccomp profiles commonly reject it), glibc's
      # posix_spawn leaves its internal signals 32 and 33 ignored in the
      # child, and those cannot be named in setsigdef to undo it.
      pid = os.fork()
      if pid == 0:
        _exec_boot(self.command, env)
      self.child = pid
      return True
    finally:
      signal.pthread_sigmask(signal.SIG_SETMASK, previous)

  def _wait_for_boot(self) -> int:
    # As a subreaper this process also inherits the boot's orphans; reap them
    # while waiting so they never accumulate as zombies.
    while True:
      pid, status = os.waitpid(-1, 0)
      if pid == self.child:
        self.child = None
        signal.setitimer(signal.ITIMER_REAL, 0)
        return status

  def run(self) -> int:
    _become_child_subreaper()
    signal.signal(PLANNED_RESTART_SIGNAL, self._on_planned_restart)
    for signum in HOST_STOP_SIGNALS:
      signal.signal(signum, self._on_host_stop)
    signal.signal(signal.SIGALRM, self._on_stop_timeout)
    while True:
      if not self._start_boot():
        return 128 + self.stop_signal
      status = self._wait_for_boot()
      if self.stop_signal is not None:
        _accept_host_stop()
        # Killing a slow stop is still the stop the host asked for.
        return 128 + self.stop_signal if self.stop_timed_out else exit_status(status)
      if not self.restart_requested:
        return exit_status(status)
      survivors = clear_leftover_processes()
      if survivors:
        # Rebooting beside processes that ignore SIGKILL could double-start
        # services; end the container and let the host replace it instead.
        _log(f"{len(survivors)} process(es) survived cleanup; stopping the container.")
        return 1
      _log("planned restart: starting a fresh boot in this container.")


def main(argv: list[str]) -> int:
  if len(argv) < 2:
    _log("usage: container_supervisor.py COMMAND [ARG...]")
    return 2
  return Supervisor(argv[1:]).run()


if __name__ == "__main__":
  sys.exit(main(sys.argv))
