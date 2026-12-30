#!/usr/bin/env python3
"""Run one program, such as an app's AI agent, inside a Möbius room.

Usage:
  mobius_fence.py --home DIR [--tmp DIR] [--rw PATH]... [--rw-links PATH]...
                  [--ro PATH]... [--cwd PATH]
                  [--door HOST:PORT]... [--keep-env NAME]...
                  [--guest-limits [--full-mark FILE]] -- CMD...
  mobius_fence.py --check      # can this host build rooms? (JSON)

A room is built only from unprivileged Linux features that work in an
ordinary container (no namespaces, no root), and everything started inside
inherits it and can only narrow it further:

- Walls (Landlock): system folders are read-only, ``--home`` and ``--rw`` are
  writable, ``--ro`` is readable. Nothing else on disk can be opened. In a
  ``--rw`` folder the program may make only ordinary files and folders: code
  outside the room reads what it leaves there, so a symlink planted there must
  not point that code at a file the room itself cannot open. A ``--rw-links``
  folder also takes symlinks (package managers need them); only a caller
  whose own readers never follow a link there passes one. The
  program cannot signal or inspect processes outside the room, nor set their
  limits, and ``no_new_privs`` stops ``sudo``. It may change CPU and I/O
  priority, CPUs and scheduling only of the calling thread (id 0 or its own
  thread id); naming any other thread, process, group or user is refused.
- Processes: the kernel shows every process's command line to the whole
  container, and a command can hold what its chat is about. Landlock can allow
  all of ``/proc`` or none of its process folders, so it allows none, and the
  supervisor opens a room process's own details (``PROCESS_FILES``) for the
  room: ``/proc/self`` and ``ps`` work, and show nothing outside. Every open()
  therefore asks the supervisor first; it adds no more than that, and Landlock
  still decides the rest. A signal whose handler does not restart calls can end
  such an open() with EINTR, even of an ordinary file.
- Doors (Landlock ports + seccomp user notification): a connect() succeeds
  only to an exact ``--door`` address. Landlock alone matches ports, not
  hosts, so a supervisor *outside* the room checks each connect(), makes the
  connection itself and puts the connected socket in place of the program's
  own: the checked address is the one used. Docker's default seccomp profile
  allows that, but not reaching into the program for its socket. The new socket
  keeps the descriptor and its flags; other socket options set before connect()
  are lost.
  Only TCP sockets (and route netlink, to list interfaces) can be made;
  io_uring and TCP Fast Open (ways around the doors) are refused. If the supervisor dies, every connect() fails.
- The supervisor lives as long as the program. What runs on after that, outside
  a guest room, can neither connect nor open() a file any more, so a tool that
  leaves work to a detached process (as Git does with its upkeep) must do it as
  a room command of its own.

- Guest limits (``--guest-limits``, for what a shared project's members can
  make the owner's server run): the lowest CPU priority, half the CPUs, no core dumps,
  files of at most ``GUEST_FILE_BYTES``, and the kernel stops this room first
  when memory runs out. Every process and thread the room starts waits for the
  supervisor, which counts the room's tasks against its share of the
  container's task cap (``GuestTasks``) and refuses one past it, as the kernel
  would at the cap itself; when the program exits, whatever it left running is
  ended. If the supervisor dies, every new process or thread fails, as every
  connect() does. Memory has no such limit: it is counted per user, and the
  room shares the server's user.

The environment is an allow-list: a few basics plus the ``--keep-env`` names.
Exit status 125 means the room could not be built and the program never ran.
"""

from __future__ import annotations

import argparse
import array  # noqa: F401  # socket.send_fds needs it when the room can no longer open files
import contextlib
import ctypes
import ctypes.util
import errno
import functools
import ipaddress
import json
import os
import queue
import re
import resource
import signal
import socket
import struct
import sys
import threading
import time
from collections.abc import Iterable

EXIT_ROOM_UNAVAILABLE = 125
# ABI 6 scopes signals: below it, the room could signal processes outside.
MIN_LANDLOCK_ABI = 6

_SYS_LANDLOCK_CREATE_RULESET = 444
_SYS_LANDLOCK_ADD_RULE = 445
_SYS_LANDLOCK_RESTRICT_SELF = 446
_LANDLOCK_RULE_PATH_BENEATH = 1
_LANDLOCK_RULE_NET_PORT = 2
_PR_SET_NO_NEW_PRIVS = 38
_MSG_FASTOPEN = 0x20000000

FS_EXECUTE, FS_WRITE_FILE, FS_READ_FILE, FS_READ_DIR = 1, 2, 4, 8
FS_REFER, FS_TRUNCATE, FS_IOCTL_DEV = 1 << 13, 1 << 14, 1 << 15
FS_MAKE_SYM = 1 << 12
FS_MAKE_SPECIAL = (
  (1 << 6) | (1 << 9) | (1 << 10) | (1 << 11) | FS_MAKE_SYM
)  # char, sock, fifo, block, sym
NET_BIND_TCP, NET_CONNECT_TCP = 1, 2
SCOPE_ABSTRACT_UNIX, SCOPE_SIGNAL = 1, 2
FILE_RIGHTS = FS_EXECUTE | FS_WRITE_FILE | FS_READ_FILE | FS_TRUNCATE | FS_IOCTL_DEV
READ_EXEC = FS_EXECUTE | FS_READ_FILE | FS_READ_DIR

SYSTEM_READ_PATHS = (
  "/usr",
  "/bin",
  "/sbin",
  "/lib",
  "/lib32",
  "/lib64",
  "/etc",
  "/sys",
  # The Python Möbius runs on, wherever it is installed (a virtualenv in
  # development or CI), so the platform's own tools also run inside.
  sys.prefix,
  sys.base_prefix,
)
BASE_ENV = (
  "PATH",
  "LANG",
  "LC_ALL",
  "LC_CTYPE",
  "TERM",
  "TZ",
  "USER",
  "LOGNAME",
  "SHELL",
)


GUEST_NICE = 19
GUEST_FILE_BYTES = 1024 * 1024 * 1024
# Shares of the container's task cap (``pids.max``, which counts threads): one
# guest room holds at most an eighth, and no guest room starts a task while the
# container is half full, well below where the server defers its own turns.
GUEST_ROOM_TASK_SHARE = 8
GUEST_ALL_ROOMS_TASK_SHARE = 2
# A room found full is not recounted again for this long, so a program that
# keeps retrying at its limit cannot keep the supervisor busy.
GUEST_RECOUNT_SECONDS = 0.1
# How long a guest room's leftovers get to end before the supervisor exits.
GUEST_END_SECONDS = 2.0
# Allowed connect() calls are made in parallel by this many supervisor threads.
CONNECT_WORKERS = 4
# Connects that may wait for one of them; more are refused, so a room cannot
# grow the supervisor's memory, which its own limits do not cover.
CONNECT_QUEUE = 256
_PR_SET_CHILD_SUBREAPER = 36
_SECCOMP_USER_NOTIF_FLAG_CONTINUE = 1
_TASK_SYSCALLS = ("clone", "clone3", "fork", "vfork")
# Calls that change CPU or I/O priority, CPUs or scheduling, with the position
# of the id they act on. The room shares the server's user, so the kernel lets
# it name any of the server's processes; only the caller itself is allowed,
# since any other id could pass to another process between check and call.
_SCHEDULING_SYSCALLS = {
  "setpriority": 1, "ioprio_set": 1,
  "sched_setaffinity": 0, "sched_setscheduler": 0, "sched_setparam": 0, "sched_setattr": 0,
}
_PRIO_PROCESS, _IOPRIO_WHO_PROCESS = 0, 1
# Calls that open a file by name, with the position of the name (the flags
# follow it). Not every machine has open(). Any other way to open a file still
# meets the walls.
_OPEN_SYSCALLS = {"open": 0, "openat": 1}
_AT_FDCWD = -100
# What a room may read of its own processes, in ``/proc/<pid>`` and in
# ``/proc/<pid>/task/<tid>``. No links (``root``, ``cwd``, ``fd``): the
# supervisor, which has no walls, opens these.
PROCESS_FILES = frozenset({
  "auxv", "cgroup", "cmdline", "comm", "environ", "io", "limits", "maps", "mountinfo", "mounts", "oom_score",
  "oom_score_adj", "sched", "schedstat", "smaps", "smaps_rollup", "stat", "statm", "status", "wchan",
})


class RoomUnavailable(RuntimeError):
  """The kernel or libraries cannot build the room on this host."""


class _RulesetAttr(ctypes.Structure):
  _fields_ = [
    ("fs", ctypes.c_uint64),
    ("net", ctypes.c_uint64),
    ("scoped", ctypes.c_uint64),
  ]


class _PathBeneath(ctypes.Structure):
  _pack_ = 1
  _fields_ = [("allowed_access", ctypes.c_uint64), ("parent_fd", ctypes.c_int32)]


class _NetPort(ctypes.Structure):
  _fields_ = [("allowed_access", ctypes.c_uint64), ("port", ctypes.c_uint64)]


class _ArgCmp(ctypes.Structure):
  _fields_ = [
    ("arg", ctypes.c_uint),
    ("op", ctypes.c_int),
    ("datum_a", ctypes.c_uint64),
    ("datum_b", ctypes.c_uint64),
  ]


class _SeccompData(ctypes.Structure):
  _fields_ = [
    ("nr", ctypes.c_int),
    ("arch", ctypes.c_uint32),
    ("ip", ctypes.c_uint64),
    ("args", ctypes.c_uint64 * 6),
  ]


class _Notif(ctypes.Structure):
  _fields_ = [
    ("id", ctypes.c_uint64),
    ("pid", ctypes.c_uint32),
    ("flags", ctypes.c_uint32),
    ("data", _SeccompData),
  ]


class _NotifResp(ctypes.Structure):
  _fields_ = [
    ("id", ctypes.c_uint64),
    ("val", ctypes.c_int64),
    ("error", ctypes.c_int32),
    ("flags", ctypes.c_uint32),
  ]


class _NotifAddFd(ctypes.Structure):
  _fields_ = [
    ("id", ctypes.c_uint64),
    ("flags", ctypes.c_uint32),
    ("srcfd", ctypes.c_uint32),
    ("newfd", ctypes.c_uint32),
    ("newfd_flags", ctypes.c_uint32),
  ]


def _iowr(nr: int, size: int) -> int:
  return (3 << 30) | (size << 16) | (ord("!") << 8) | nr


_NOTIF_RECV = _iowr(0, ctypes.sizeof(_Notif))
_NOTIF_SEND = _iowr(1, ctypes.sizeof(_NotifResp))
_NOTIF_ID_VALID = (1 << 30) | (8 << 16) | (ord("!") << 8) | 2
_NOTIF_ADDFD = (1 << 30) | (ctypes.sizeof(_NotifAddFd) << 16) | (ord("!") << 8) | 3
_ADDFD_FLAG_SETFD, _ADDFD_FLAG_SEND = 1, 2
_libc = ctypes.CDLL(None, use_errno=True)


def landlock_abi() -> int:
  version = _libc.syscall(
    _SYS_LANDLOCK_CREATE_RULESET, None, ctypes.c_size_t(0), ctypes.c_uint32(1)
  )
  return version if version > 0 else 0


@functools.cache  # the room inherits it, so the library is looked up once
def _seccomp_library():
  try:
    lib = ctypes.CDLL(ctypes.util.find_library("seccomp") or "libseccomp.so.2")
  except OSError:
    return None
  lib.seccomp_init.restype = ctypes.c_void_p
  lib.seccomp_init.argtypes = [ctypes.c_uint32]
  lib.seccomp_rule_add_array.argtypes = [
    ctypes.c_void_p,
    ctypes.c_uint32,
    ctypes.c_int,
    ctypes.c_uint,
    ctypes.POINTER(_ArgCmp),
  ]
  lib.seccomp_load.argtypes = [ctypes.c_void_p]
  lib.seccomp_syscall_resolve_name.argtypes = [ctypes.c_char_p]
  lib.seccomp_notify_fd.argtypes = [ctypes.c_void_p]
  return lib


def availability() -> dict:
  abi, seccomp = landlock_abi(), _seccomp_library() is not None
  reasons = []
  if abi < MIN_LANDLOCK_ABI:
    reasons.append(
      f"Landlock ABI {abi} is below {MIN_LANDLOCK_ABI} (needs Linux 6.12 or later)."
    )
  if not seccomp:
    reasons.append("libseccomp is not installed.")
  return {
    "available": not reasons,
    "landlock_abi": abi,
    "seccomp": seccomp,
    "reasons": reasons,
  }


def normal_host(host: str) -> str:
  try:
    ip = ipaddress.ip_address(host)
  except ValueError:
    return host
  if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
    return str(ip.ipv4_mapped)
  return str(ip)


def _parse_sockaddr(raw: bytes) -> tuple[str | None, int | None]:
  family = struct.unpack_from("H", raw, 0)[0] if len(raw) >= 2 else None
  if family == socket.AF_INET and len(raw) >= 8:
    return socket.inet_ntop(socket.AF_INET, raw[4:8]), struct.unpack_from("!H", raw, 2)[
      0
    ]
  if family == socket.AF_INET6 and len(raw) >= 24:
    return socket.inet_ntop(socket.AF_INET6, raw[8:24]), struct.unpack_from(
      "!H", raw, 2
    )[0]
  return None, None


# --- walls and filters (applied in the child, before exec) ---------------------


def guest_cpus(available: set[int]) -> set[int]:
  """The upper half of the CPUs this process may use (at least one)."""
  ordered = sorted(available)
  return set(ordered[len(ordered) // 2:]) or set(ordered)


def _apply_guest_limits() -> None:
  """Inherited by everything the room starts; each step only lowers what the
  process may do, so none needs privileges. Fails closed."""
  try:
    with open("/proc/self/oom_score_adj", "w") as handle:
      handle.write("1000")
    os.setpriority(os.PRIO_PROCESS, 0, GUEST_NICE)
    os.sched_setaffinity(0, guest_cpus(os.sched_getaffinity(0)))
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    resource.setrlimit(resource.RLIMIT_FSIZE, (GUEST_FILE_BYTES, GUEST_FILE_BYTES))
  except (OSError, ValueError) as exc:
    raise RoomUnavailable(f"guest limits could not be applied: {exc}") from exc


def _add_path(ruleset: int, path: str, access: int, handled: int) -> None:
  try:
    fd = os.open(path, os.O_PATH | os.O_CLOEXEC)
  except FileNotFoundError:
    return
  try:
    if not os.path.isdir(path):
      access &= FILE_RIGHTS
    if (
      _libc.syscall(
        _SYS_LANDLOCK_ADD_RULE,
        ruleset,
        _LANDLOCK_RULE_PATH_BENEATH,
        ctypes.byref(_PathBeneath(access & handled, fd)),
        0,
      )
      != 0
    ):
      raise RoomUnavailable(
        f"landlock rule for {path} failed: errno {ctypes.get_errno()}"
      )
  finally:
    os.close(fd)


def _open_system_entries() -> dict[str, int]:
  """The system's own entries in ``/proc``, by path, each held open."""
  entries = {}
  for name in os.listdir("/proc"):
    path = f"/proc/{name}"
    if not name.isdigit() and not os.path.islink(path):
      with contextlib.suppress(FileNotFoundError):
        entries[path] = os.open(path, os.O_PATH | os.O_CLOEXEC)
  return entries


def _apply_walls(
  *, system: Iterable[str], home: str, tmp: str, rw: list[str], ro: list[str], ports: set[int],
  rw_links: list[str] = (),
) -> None:
  handled = ((1 << 13) - 1) | FS_REFER | FS_TRUNCATE | FS_IOCTL_DEV
  attr = _RulesetAttr(
    handled, NET_BIND_TCP | NET_CONNECT_TCP, SCOPE_ABSTRACT_UNIX | SCOPE_SIGNAL
  )
  size = ctypes.sizeof(attr)
  ruleset = _libc.syscall(
    _SYS_LANDLOCK_CREATE_RULESET, ctypes.byref(attr), ctypes.c_size_t(size), 0
  )
  if ruleset < 0:
    raise RoomUnavailable(f"landlock_create_ruleset failed: errno {ctypes.get_errno()}")
  try:
    for path in (*SYSTEM_READ_PATHS, *ro):
      _add_path(ruleset, path, READ_EXEC, handled)
    # The system's own entries; a process's are opened by the supervisor.
    _add_path(ruleset, "/proc", FS_READ_DIR, handled)
    for path in system:
      _add_path(ruleset, path, READ_EXEC, handled)
    _add_path(
      ruleset,
      "/dev",
      FS_READ_FILE | FS_WRITE_FILE | FS_READ_DIR | FS_IOCTL_DEV,
      handled,
    )
    for path in (home, tmp):
      _add_path(ruleset, path, handled, handled)
    for path in rw:
      _add_path(ruleset, path, handled & ~FS_MAKE_SPECIAL, handled)
    for path in rw_links:
      _add_path(ruleset, path, handled & ~(FS_MAKE_SPECIAL & ~FS_MAKE_SYM), handled)
    for port in sorted(ports):
      if (
        _libc.syscall(
          _SYS_LANDLOCK_ADD_RULE,
          ruleset,
          _LANDLOCK_RULE_NET_PORT,
          ctypes.byref(_NetPort(NET_CONNECT_TCP, port)),
          0,
        )
        != 0
      ):
        raise RoomUnavailable(f"landlock port rule {port} failed")
    if _libc.prctl(_PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0) != 0:
      raise RoomUnavailable("prctl(no_new_privs) failed")
    if _libc.syscall(_SYS_LANDLOCK_RESTRICT_SELF, ruleset, 0) != 0:
      raise RoomUnavailable(
        f"landlock_restrict_self failed: errno {ctypes.get_errno()}"
      )
  finally:
    os.close(ruleset)


def _apply_seccomp(*, count_tasks: bool = False) -> int:
  """Refuse the ways around the doors, then hand every connect() to the guard,
  and with ``count_tasks`` every new process or thread too."""
  lib = _seccomp_library()
  if lib is None:
    raise RoomUnavailable("libseccomp is not installed")
  resolve = lambda name: lib.seccomp_syscall_resolve_name(name.encode())  # noqa: E731
  deny, ne, eq, gt, masked_eq = 0x00050000 | errno.EPERM, 1, 4, 6, 7
  ctx = lib.seccomp_init(0x7FFF0000)

  def rule(name: str, *conds: _ArgCmp) -> None:
    arr = (_ArgCmp * len(conds))(*conds) if conds else None
    if lib.seccomp_rule_add_array(ctx, deny, resolve(name), len(conds), arr) != 0:
      raise RoomUnavailable(f"seccomp rule {name} failed")

  # socket() is an allow-list: TCP over IPv4/IPv6, plus route netlink (local
  # and read-only here), which programs use to list network interfaces. One
  # rule cannot compare an argument twice, so it is written as refusals of the
  # rest; anything above the highest allowed value, stray high bits included,
  # is refused.
  families = {socket.AF_INET, socket.AF_INET6, socket.AF_NETLINK}
  rule("socket", _ArgCmp(0, gt, max(families), 0))
  for family in set(range(max(families))) - families:
    rule("socket", _ArgCmp(0, eq, family, 0))
  rule("socket", _ArgCmp(0, eq, socket.AF_NETLINK, 0), _ArgCmp(2, ne, 0, 0))
  for family in (socket.AF_INET, socket.AF_INET6):
    ip = _ArgCmp(0, eq, family, 0)
    for kind in set(range(16)) - {socket.SOCK_STREAM}:  # the type, minus flags
      rule("socket", ip, _ArgCmp(1, masked_eq, 0xF, kind))
    rule("socket", ip, _ArgCmp(2, gt, socket.IPPROTO_TCP, 0))
    for protocol in range(1, socket.IPPROTO_TCP):
      rule("socket", ip, _ArgCmp(2, eq, protocol, 0))
  for name in (
    "ptrace",
    "process_vm_readv",
    "process_vm_writev",
    "io_uring_setup",
    "io_uring_enter",
    "io_uring_register",
  ):
    rule(name)
  # Setting another process's limits: it shares the server's user, so it could
  # leave the server unable to start a process at all.
  rule("prlimit64", _ArgCmp(0, ne, 0, 0), _ArgCmp(2, ne, 0, 0))
  # Process-group and per-user priority: they reach processes outside the room.
  rule("setpriority", _ArgCmp(0, gt, _PRIO_PROCESS, 0))
  rule("ioprio_set", _ArgCmp(0, gt, _IOPRIO_WHO_PROCESS, 0))
  for name, arg in (("sendto", 3), ("sendmsg", 2), ("sendmmsg", 3)):
    rule(name, _ArgCmp(arg, masked_eq, _MSG_FASTOPEN, _MSG_FASTOPEN))
  if lib.seccomp_load(ctx) != 0:
    raise RoomUnavailable("seccomp_load failed")
  # A task has one notification listener, so every request shares it. A
  # scheduling call asks only when it names an id: 0 is the caller itself.
  notify = lib.seccomp_init(0x7FFF0000)
  asks = [(n, ()) for n in ("connect", *(_TASK_SYSCALLS if count_tasks else ()))]
  asks += [(n, ()) for n in _OPEN_SYSCALLS if resolve(n) >= 0]
  asks += [(n, (_ArgCmp(at, ne, 0, 0),)) for n, at in _SCHEDULING_SYSCALLS.items()]
  if (
    any(lib.seccomp_rule_add_array(
          notify, 0x7FC00000, resolve(n), len(c), (_ArgCmp * len(c))(*c) if c else None,
        ) != 0 for n, c in asks)
    or lib.seccomp_load(notify) != 0
  ):
    raise RoomUnavailable("seccomp notify filter failed")
  listener = lib.seccomp_notify_fd(notify)
  if listener < 0:
    raise RoomUnavailable("no seccomp notification listener")
  return listener


# --- the supervisor (outside the room) ------------------------------------------


def _read_int(path: str) -> int | None:
  try:
    with open(path) as handle:
      return int(handle.read().strip())
  except (OSError, ValueError):
    return None


def _task_cap_level(cgroup_root: str = "/sys/fs/cgroup") -> str | None:
  """The cgroup folder whose task cap this process reaches first: of its own
  cgroup and the ancestors it can see, the one with the least headroom (a pod
  or slice may cap an ancestor while the container's own reads ``max``).
  ``None`` when none is capped."""
  try:
    with open("/proc/self/cgroup") as handle:
      path = next(line[3:].strip() for line in handle if line.startswith("0::"))
  except (OSError, StopIteration):
    return None
  level, best, headroom = os.path.normpath(cgroup_root + path), None, None
  while level.startswith(cgroup_root):
    cap = _read_int(f"{level}/pids.max")
    used = _read_int(f"{level}/pids.current")
    if cap is not None and used is not None and (headroom is None or cap - used < headroom):
      best, headroom = level, cap - used
    level = os.path.dirname(level)
  return best


def _room_tasks(supervisor: int) -> dict[int, tuple[int, int]]:
  """Every process below ``supervisor``, with its parent and thread count. The
  supervisor is the room's subreaper, so nothing the room starts leaves this
  tree."""
  parent, threads = {}, {}
  for name in os.listdir("/proc"):
    if not name.isdigit():
      continue
    try:
      with open(f"/proc/{name}/stat", "rb") as handle:
        fields = handle.read().rpartition(b")")[2].split()
    except OSError:
      continue
    parent[int(name)], threads[int(name)] = int(fields[1]), int(fields[17])
  below: dict[int, bool] = {supervisor: True}

  def is_below(pid: int) -> bool:
    chain = []
    while pid not in below:
      chain.append(pid)
      pid = parent.get(pid, 0)
      if pid <= 1:
        below[pid] = False
        break
    answer = below[pid]
    below.update(dict.fromkeys(chain, answer))
    return answer

  return {
    pid: (parent[pid], threads[pid])
    for pid in parent if pid != supervisor and is_below(pid)
  }


class GuestTasks:
  """How many processes and threads a guest room may run.

  The room cannot start one without the supervisor's answer (seccomp user
  notification on every clone, fork and vfork), so even a program that forks
  as fast as it can never gets ahead of the count. Each admitted start counts
  until a recount of the room's tree replaces the total, which happens only
  once the room seems full; a task started just before a recount may show only
  in the next one. Nothing here depends on the user's process count, which
  the kernel keeps across every container sharing the user id.
  """

  def __init__(self, *, budget: int, cap_level: str | None, line: int | None) -> None:
    self.budget, self.cap_level, self.line = budget, cap_level, line
    self.counted, self.full_until, self.closed = 1, 0.0, False
    self.supervisor = os.getpid()
    # Made when the container's fullness, not this room's own budget, refuses
    # a start: whoever ran the room reads it to know why its program failed.
    self.full_mark: str | None = None

  @classmethod
  def for_container(cls) -> "GuestTasks":
    level = _task_cap_level()
    if level is None:  # uncapped: an eighth of the kernel's own ceiling
      cap = _read_int("/proc/sys/kernel/threads-max")
      return cls(budget=cap // GUEST_ROOM_TASK_SHARE, cap_level=None, line=None)
    cap = _read_int(f"{level}/pids.max")
    return cls(
      budget=cap // GUEST_ROOM_TASK_SHARE,
      cap_level=level,
      line=cap // GUEST_ALL_ROOMS_TASK_SHARE,
    )

  def admit(self) -> bool:
    if self.closed:
      return False
    if self.counted >= self.budget:
      now = time.monotonic()
      if now < self.full_until:
        return False
      self.counted = sum(n for _, n in _room_tasks(self.supervisor).values())
      if self.counted >= self.budget:
        self.full_until = now + GUEST_RECOUNT_SECONDS
        return False
    if self.line is not None:
      used = _read_int(f"{self.cap_level}/pids.current")
      if used is None:
        return False
      if used >= self.line:
        if self.full_mark is not None:
          open(self.full_mark, "w").close()
          self.full_mark = None
        return False
    return True

  def end_all(self) -> None:
    """Refuse every further start, then end what the room left running, for
    at most ``GUEST_END_SECONDS``.

    Only the supervisor's own children are signalled: it reaps them, so their
    process ids cannot pass to anyone else first. Each one ended hands its own
    children to the supervisor for the next round. What is still there at the
    deadline (a process stuck in the kernel, its kill pending) passes to the
    container's init when the supervisor exits, and can no longer start a
    task: every start fails once the supervisor is gone."""
    self.closed = True
    deadline = time.monotonic() + GUEST_END_SECONDS
    while time.monotonic() < deadline:
      for pid, (parent, _) in _room_tasks(self.supervisor).items():
        if parent == self.supervisor:
          os.kill(pid, signal.SIGKILL)
      try:
        while os.waitpid(-1, os.WNOHANG)[0]:
          pass
      except ChildProcessError:
        return
      time.sleep(0.01)


def _reply(listener: int, notif_id: int, error: int, flags: int = 0) -> bool:
  """Answer one request; False when a signal withdrew it first."""
  resp = _NotifResp()
  resp.id, resp.val, resp.error, resp.flags = notif_id, 0, error, flags
  return _libc.ioctl(listener, _NOTIF_SEND, ctypes.byref(resp)) == 0


def _open_door(listener: int, notif_id: int, pid: int, fd: int, address: tuple[str, int]) -> int:
  """Connect a new socket to ``address`` and give it to the waiting program as
  its ``fd``; the negative errno connect() returns, or 0.

  A non-blocking connect() is answered once it is settled, as the kernel may.
  A failed one leaves the program's own socket in place, ready to try again."""
  try:
    if not os.readlink(f"/proc/{pid}/fd/{fd}").startswith("socket:"):
      return -errno.ENOTSOCK
    with open(f"/proc/{pid}/fdinfo/{fd}") as info:
      flags = int(next(line for line in info if line.startswith("flags:")).split()[1], 8)
  except FileNotFoundError:
    return -errno.EBADF
  family = socket.AF_INET6 if ":" in address[0] else socket.AF_INET
  with socket.socket(family, socket.SOCK_STREAM) as sock:
    # Clients set this before connecting; without it small requests stall.
    sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    if error := sock.connect_ex(address):
      return -error
    os.set_blocking(sock.fileno(), not flags & os.O_NONBLOCK)
    # Not ADDFD's one-step reply: it answers with the descriptor's number, and
    # callers expect 0. A signal in between ends connect() with EINTR on a
    # connected socket, as when the kernel finishes connecting in background.
    given = _NotifAddFd(notif_id, _ADDFD_FLAG_SETFD, sock.fileno(), fd, flags & os.O_CLOEXEC)
    if _libc.ioctl(listener, _NOTIF_ADDFD, ctypes.byref(given)) < 0:
      return -ctypes.get_errno()
  return 0


def _caller_memory(pid: int, address: int, size: int) -> bytes:
  """What a waiting program's call points at. The address is the program's own
  and can be anything, also one no file offset can hold."""
  with open(f"/proc/{pid}/mem", "rb", buffering=0) as mem:
    try:
      return os.pread(mem.fileno(), size, address)
    except OverflowError:
      raise OSError(errno.EFAULT, os.strerror(errno.EFAULT)) from None


def _answer_connects(
  listener: int, doors: set[tuple[str, int]], pending: queue.Queue,
) -> None:
  """Answer connect() requests from ``pending``: an exact door, or EACCES."""
  while True:
    notif_id, pid, (fd, ptr, length) = pending.get()
    error = -errno.EACCES
    try:
      host, port = _parse_sockaddr(_caller_memory(pid, ptr, min(length, 128)))
      # The request must still be pending, or the memory read may describe
      # another program reusing the thread id.
      if (
        _libc.ioctl(listener, _NOTIF_ID_VALID, ctypes.byref(ctypes.c_uint64(notif_id)))
        != 0
      ):
        continue
      if host is not None and (normal_host(host), port) in doors:
        error = _open_door(listener, notif_id, pid, ctypes.c_int32(fd).value, (host, port))
    except (OSError, StopIteration, ValueError):
      pass
    _reply(listener, notif_id, error)


def _status_id(pid: int, name: str) -> int:
  with open(f"/proc/{pid}/status", "rb") as handle:
    return int(next(line for line in handle if line.startswith(name.encode() + b":")).split()[1])


def _in_room(pid: int, supervisor: int) -> bool:
  while pid > 1:
    pid = _status_id(pid, "PPid")
    if pid == supervisor:
      return True
  return False


def _open_process_file(name: str, caller: int, supervisor: int) -> int | None:
  """Open one of ``PROCESS_FILES`` of the caller or another process of its
  room; None for any other name or process."""
  if name == "/proc/mounts":
    name = "/proc/self/mounts"
  name = name.replace("/proc/thread-self/", f"/proc/self/task/{caller}/", 1)
  found = re.fullmatch(r"/proc/(self|[0-9]+)/((?:task/[0-9]+/)?([a-z_]+))", name)
  if found is None or found[3] not in PROCESS_FILES:
    return None
  own = _status_id(caller, "Tgid")
  pid = own if found[1] == "self" else int(found[1])
  # Held open, the folder stays this process's even if its id is reused.
  folder = os.open(f"/proc/{pid}", os.O_PATH | os.O_CLOEXEC)
  try:
    if pid != own and not _in_room(pid, supervisor):
      return None
    return os.open(found[2], os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW, dir_fd=folder)
  finally:
    os.close(folder)


def _answer_open(listener: int, notif: _Notif, at: int, supervisor: int) -> None:
  """Answer an open(): a room process's own details are opened here; anything
  else goes on to the kernel, where the walls decide, so a name changed after
  this read gains nothing."""
  notif_id, caller, flags = notif.id, notif.pid, notif.data.args[at + 1]
  try:
    name = os.fsdecode(_caller_memory(caller, notif.data.args[at], 64).split(b"\0")[0])
    if not name.startswith("/"):
      # A name in an open folder, as newer versions of ps use, or in the current
      # one. The folder only completes it; it is then checked like any other.
      folder = ctypes.c_int32(notif.data.args[0]).value if at else _AT_FDCWD
      name = f"{os.readlink(f'/proc/{caller}/' + ('cwd' if folder == _AT_FDCWD else f'fd/{folder}'))}/{name}"
    if name.startswith("/proc/") and not flags & os.O_ACCMODE:
      fd = _open_process_file(name, caller, supervisor)
      if fd is not None:
        try:
          # One step: open() returns the descriptor it is given. Refused when
          # the caller is gone, so a reused id never gets another's file.
          given = _NotifAddFd(notif_id, _ADDFD_FLAG_SEND, fd, 0, flags & os.O_CLOEXEC)
          _libc.ioctl(listener, _NOTIF_ADDFD, ctypes.byref(given))
        finally:
          os.close(fd)
  except (OSError, StopIteration, ValueError):
    pass  # gone meanwhile, or not ours to open
  # Already answered when a descriptor was given, and then this is refused.
  _reply(listener, notif_id, 0, _SECCOMP_USER_NOTIF_FLAG_CONTINUE)


def _own_thread(target: int, caller: int) -> bool:
  """Whether a scheduling call's id, read as the kernel reads it (a 32-bit
  int), is the caller itself: blocked in the call, it is the one target that
  cannot pass to another process before the call goes on."""
  return ctypes.c_int32(target).value in (0, caller)


def _guard(listener: int, doors: set[tuple[str, int]], tasks: GuestTasks | None) -> None:
  """Receive every request from the room. A connect() waits as long as the
  program's own socket would, so a few workers make them; a new process or
  thread (with ``tasks``) is answered here at once: continue, or EAGAIN; so are
  a scheduling call, which may name only the calling thread, and an open()."""
  pending: queue.Queue = queue.Queue(CONNECT_QUEUE)
  for _ in range(CONNECT_WORKERS):
    threading.Thread(
      target=_answer_connects, args=(listener, doors, pending), daemon=True
    ).start()
  notif = _Notif()
  lib = _seccomp_library()
  number = lambda name: lib.seccomp_syscall_resolve_name(name.encode())  # noqa: E731
  task_calls = {number(n) for n in _TASK_SYSCALLS} if tasks is not None else set()
  opens = {number(n): at for n, at in _OPEN_SYSCALLS.items()}
  supervisor = os.getpid()
  scheduling = {number(n): at for n, at in _SCHEDULING_SYSCALLS.items()}
  while True:
    ctypes.memset(ctypes.byref(notif), 0, ctypes.sizeof(notif))
    if _libc.ioctl(listener, _NOTIF_RECV, ctypes.byref(notif)) != 0:
      # ENOENT: a signal withdrew the request before it was read.
      if ctypes.get_errno() in (errno.EINTR, errno.ENOENT):
        continue
      return
    if notif.data.nr in opens:
      _answer_open(listener, notif, opens[notif.data.nr], supervisor)
      continue
    if notif.data.nr in scheduling:
      _reply(listener, notif.id, *(
        (0, _SECCOMP_USER_NOTIF_FLAG_CONTINUE)
        if _own_thread(notif.data.args[scheduling[notif.data.nr]], notif.pid)
        else (-errno.EPERM,)
      ))
      continue
    if notif.data.nr not in task_calls:
      try:
        pending.put_nowait(
          (notif.id, notif.pid, tuple(int(notif.data.args[i]) for i in range(3)))
        )
      except queue.Full:
        _reply(listener, notif.id, -errno.EAGAIN)
      continue
    try:
      admitted = tasks.admit()
    except (OSError, ValueError, IndexError):
      admitted = False
    # A withdrawn start is not counted: its restart asks again.
    if not admitted:
      _reply(listener, notif.id, -errno.EAGAIN)
    elif _reply(listener, notif.id, 0, _SECCOMP_USER_NOTIF_FLAG_CONTINUE):
      tasks.counted += 1


def room_environment(home: str, tmp: str, keep: list[str]) -> dict[str, str]:
  names = set(BASE_ENV) | set(keep)
  env = {k: v for k, v in os.environ.items() if k in names}
  scratch = tmp
  env.update(
    {
      "TMPDIR": scratch,
      "TMP": scratch,
      "TEMP": scratch,
      "HOME": home,
      "MOBIUS_ROOM": "1",
    }
  )
  return env


def run_in_room(
  command: list[str],
  *,
  home: str,
  rw: list[str] = (),
  ro: list[str] = (),
  cwd: str | None = None,
  tmp: str | None = None,
  doors: set[tuple[str, int]] = frozenset(),
  keep_env: list[str] = (),
  rw_links: list[str] = (),
  guest_limits: bool = False,
  full_mark: str | None = None,
) -> int:
  """Start ``command`` in the room and supervise its doors until it exits.

  ``tmp`` is the room's temporary folder (default ``home/.tmp``); a caller
  that keeps ``home`` durable passes a disposable one.
  """
  state = availability()
  if tmp is None:
    tmp = os.path.join(home, ".tmp")
    os.makedirs(tmp, exist_ok=True)
  paths = [os.path.realpath(p) for p in (home, tmp, *rw, *rw_links, *ro)]
  missing = [p for p in paths if not os.path.isdir(p)]
  if not state["available"] or missing:
    reason = " ".join(state["reasons"]) or f"room folder {missing[0]} does not exist"
    print(f"mobius-fence: refused to run, room unavailable: {reason}", file=sys.stderr)
    return EXIT_ROOM_UNAVAILABLE
  home, tmp = paths[0], paths[1]
  doors = {(normal_host(h), int(p)) for h, p in doors}
  tasks = None
  if guest_limits:
    tasks = GuestTasks.for_container()
    tasks.full_mark = full_mark
  # What the room leaves in the background stays below the supervisor, and so
  # in the room (``_in_room``), after the program that started it has exited.
  if _libc.prctl(_PR_SET_CHILD_SUBREAPER, 1, 0, 0, 0) != 0:
    print("mobius-fence: refused to run, room unavailable: no subreaper", file=sys.stderr)
    return EXIT_ROOM_UNAVAILABLE
  # Never read or closed: a wall stands on an entry's inode, and the kernel
  # makes a new one, without the wall, once an entry nobody holds has left its
  # cache. The room would lose /proc/meminfo and most others within minutes.
  system = _open_system_entries()
  parent_end, child_end = socket.socketpair()
  pid = os.fork()
  if pid == 0:
    try:
      parent_end.close()
      if guest_limits:
        _apply_guest_limits()
      _apply_walls(
        system=system,
        home=home,
        tmp=tmp,
        rw=list(map(os.path.realpath, rw)),
        ro=list(map(os.path.realpath, ro)),
        ports={p for _, p in doors},
        rw_links=list(map(os.path.realpath, rw_links)),
      )
      listener = _apply_seccomp(count_tasks=guest_limits)
      socket.send_fds(child_end, [b"x"], [listener])
      os.closerange(3, max(resource.getrlimit(resource.RLIMIT_NOFILE)[0], 4096))
      os.chdir(os.path.realpath(cwd) if cwd else home)
      os.execvpe(command[0], command, room_environment(home, tmp, list(keep_env)))
    except (RoomUnavailable, OSError) as exc:
      print(
        f"mobius-fence: refused to run, room unavailable: {exc}",
        file=sys.stderr,
      )
    os._exit(EXIT_ROOM_UNAVAILABLE)
  child_end.close()
  try:
    _msg, fds, _flags, _addr = socket.recv_fds(parent_end, 1, 1)
  except OSError:
    fds = []
  parent_end.close()
  if not fds:
    _, status = os.waitpid(pid, 0)
    return (
      os.waitstatus_to_exitcode(status)
      if os.WIFEXITED(status)
      else EXIT_ROOM_UNAVAILABLE
    )
  devnull = os.open(
    os.devnull, os.O_RDWR
  )  # the supervisor must not hold the program's pipes
  os.dup2(devnull, 0)
  os.dup2(devnull, 1)
  os.close(devnull)
  threading.Thread(target=_guard, args=(fds[0], doors, tasks), daemon=True).start()
  for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
    signal.signal(sig, lambda s, _f: os.kill(pid, s))
  # The room's orphans are reaped as they exit, so they free their slots.
  while (ended := os.waitpid(-1, 0))[0] != pid:
    pass
  status = ended[1]
  if tasks is not None:
    tasks.end_all()
  code = os.waitstatus_to_exitcode(status)
  return 128 - code if code < 0 else code


def _host_port(value: str) -> tuple[str, int]:
  host, _, port = value.rpartition(":")
  return host.strip("[]"), int(port)


def main(argv: list[str]) -> int:
  split = argv.index("--") if "--" in argv else len(argv)
  own, command = argv[:split], argv[split + 1 :]
  parser = argparse.ArgumentParser(prog="mobius-fence")
  parser.add_argument("--home")
  parser.add_argument("--rw", action="append", default=[])
  parser.add_argument("--rw-links", action="append", default=[])
  parser.add_argument("--ro", action="append", default=[])
  parser.add_argument("--cwd")
  parser.add_argument("--tmp")
  parser.add_argument("--door", action="append", default=[], type=_host_port)
  parser.add_argument("--keep-env", action="append", default=[])
  parser.add_argument("--guest-limits", action="store_true")
  parser.add_argument("--full-mark")
  parser.add_argument("--check", action="store_true")
  args = parser.parse_args(own)
  if args.check:
    print(json.dumps(availability()))
    return 0
  if not args.home or not command:
    parser.error("--home and a command after -- are required")
  return run_in_room(
    command,
    home=args.home,
    rw=args.rw,
    ro=args.ro,
    cwd=args.cwd,
    tmp=args.tmp,
    doors=set(args.door),
    keep_env=args.keep_env,
    rw_links=args.rw_links,
    guest_limits=args.guest_limits,
    full_mark=args.full_mark,
  )


if __name__ == "__main__":
  sys.exit(main(sys.argv[1:]))
