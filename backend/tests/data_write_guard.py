"""Fail tests that write to literal ``/data`` paths.

Only ``DATA_DIR`` is isolated per test run. On a Möbius host the real ``/data``
is writable, so code that writes a hardcoded ``/data/...`` path (rather than one
derived from ``settings.data_dir``) passes locally while CI, which has no
``/data``, fails that write or silently degrades. This guard fails it locally
too, a little more strictly than CI, and names the offender.

A Python audit hook denies write-shaped filesystem operations on ``/data`` and
anything beneath it with ``PermissionError``, and records each denial so the
owning test fails even when the code swallows the error. Subprocess writes
(git, shell), metadata changes (chmod, utime, chown) and SQLite opening a
database file are outside it and remain unguarded.

Allowed beneath ``/data``: the checkout under test (a worktree may live there),
the test ``DATA_DIR`` and temp dir, and bytecode caches.
"""

from __future__ import annotations

import os
import sys
import threading

DATA_ROOT = "/data"

_WRITE_FLAGS = (
  os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_APPEND | os.O_TRUNC
)
# Audit events: (argument position of a path being changed, position of the
# dir_fd it is relative to, or None).
_MUTATING_EVENTS = {
  "os.mkdir": ((0, 2),),
  "os.remove": ((0, 1),),
  "os.rmdir": ((0, 1),),
  "os.rename": ((0, 2), (1, 3)),
  "os.symlink": ((1, 2),),
  "os.link": ((1, 3),),
  "os.truncate": ((0, None),),
  "shutil.rmtree": ((0, 1),),
}

_state = threading.local()
_violations: list[str] = []
_allowed_roots: tuple[str, ...] = ()


def _literal_data_path(value) -> str | None:
  if isinstance(value, bytes):
    value = os.fsdecode(value)
  elif isinstance(value, os.PathLike):
    value = os.fspath(value)
    if isinstance(value, bytes):
      value = os.fsdecode(value)
  if not isinstance(value, str):
    return None  # a file descriptor
  path = os.path.abspath(value)
  if path != DATA_ROOT and not path.startswith(DATA_ROOT + "/"):
    return None
  if "__pycache__" in path.split("/"):
    return None
  for root in _allowed_roots:
    if path == root or path.startswith(root + "/"):
      return None
  return path


def _hook(event: str, args: tuple) -> None:
  if getattr(_state, "inside", False):
    return
  if event == "open":
    path, mode, flags = (tuple(args) + (None, None, None))[:3]
    writing = (
      any(ch in mode for ch in "wax+") if isinstance(mode, str)
      else isinstance(flags, int) and bool(flags & _WRITE_FLAGS)
    )
    targets = (path,) if writing else ()
  else:
    positions = _MUTATING_EVENTS.get(event)
    if positions is None:
      return
    # A relative name under a dir_fd resolves against that directory, which
    # the hook cannot see; only absolute names are checked there.
    targets = tuple(
      args[path_at] for path_at, dir_fd_at in positions
      if path_at < len(args) and not (
        dir_fd_at is not None and dir_fd_at < len(args)
        and args[dir_fd_at] is not None
        and not os.path.isabs(os.fsdecode(os.fspath(args[path_at])))
      )
    )
  _state.inside = True
  try:
    for target in targets:
      denied = _literal_data_path(target)
      if denied is not None:
        message = f"{event} {denied}"
        _violations.append(message)
        raise PermissionError(
          f"tests must not write the live data volume ({message}); derive the "
          "path from settings.data_dir / DATA_DIR, or allowlist it in "
          "backend/tests/data_write_guard.py with a reason",
        )
  finally:
    _state.inside = False


def install(*allowed_roots: str) -> None:
  """Install once per process; later calls only widen the allowlist."""
  global _allowed_roots
  roots = {
    os.path.abspath(os.fspath(root)).rstrip("/")
    for root in allowed_roots if root
  }
  _allowed_roots = tuple(sorted(set(_allowed_roots) | roots))
  if not getattr(sys, "_mobius_data_write_guard", False):
    sys.addaudithook(_hook)
    sys._mobius_data_write_guard = True


def take_violations() -> list[str]:
  """Return and clear the denials recorded since the last call."""
  taken = list(_violations)
  del _violations[: len(taken)]
  return taken

