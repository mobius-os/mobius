"""Folders an agent could write to, as the server measures and deletes them.

An agent, or a tool it runs, may take permissions off its own folders: Go's
module cache is read-only, and a folder with mode ``0333`` takes new files but
cannot be listed. ``os.walk`` and ``shutil.rmtree(ignore_errors=True)`` pass
over those in silence, so what they hold would be neither counted nor deleted.
Both functions here first give the server's own user back what they need on
each folder. A command may still be running there, so a folder is opened from
its parent and changed through that handle: never through a link.
"""

from __future__ import annotations

import contextlib
import itertools
import logging
import os
import secrets
import stat
from pathlib import Path

log = logging.getLogger(__name__)

_LIST = stat.S_IRUSR | stat.S_IXUSR
# Every folder on the way down is held open; the server has few handles to spare.
MAX_DEPTH = 128


def _open_folder(name: str | Path, access: int, parent: int | None = None) -> int:
  """A real folder opened for listing, its owner given ``access`` back.
  ``NotADirectoryError`` for a link or anything else."""
  found = os.open(name, os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=parent)
  try:
    mode = stat.S_IMODE(os.fstat(found).st_mode)
    if mode & access != access:
      os.chmod(f"/proc/self/fd/{found}", mode | access)
    return os.open(".", os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC, dir_fd=found)
  finally:
    os.close(found)


def disk_bytes(*folders: Path) -> int | None:
  """What the folders take on the volume together: a sparse file only what it
  holds, a hard-linked one once. None when that cannot be told, because a
  folder cannot be listed even so or lies deeper than ``MAX_DEPTH``."""
  total = 0
  linked: set[tuple[int, int]] = set()
  held: list[tuple[int, list[str]]] = []  # the way down: each folder and its subfolders still to count

  def enter(name: str | Path, parent: int | None = None) -> None:
    nonlocal total
    try:
      folder = _open_folder(name, _LIST, parent)
    except (FileNotFoundError, NotADirectoryError):
      return  # gone or replaced meanwhile
    subfolders: list[str] = []
    held.append((folder, subfolders))
    with os.scandir(folder) as entries:
      for entry in entries:
        if entry.is_dir(follow_symlinks=False):
          subfolders.append(entry.name)
          continue
        try:
          info = entry.stat(follow_symlinks=False)
        except FileNotFoundError:
          continue
        if info.st_nlink > 1:
          if (info.st_dev, info.st_ino) in linked:
            continue
          linked.add((info.st_dev, info.st_ino))
        total += info.st_blocks * 512

  try:
    for folder in folders:
      enter(folder)
      while held:
        current, subfolders = held[-1]
        if not subfolders:
          os.close(held.pop()[0])
        elif len(held) == MAX_DEPTH:
          return None
        else:
          enter(subfolders.pop(), current)
  except PermissionError:
    return None
  finally:
    for current, _subfolders in held:
      os.close(current)
  return total


def remove(folder: Path) -> int:
  """Delete a folder and everything in it; what is missing is already gone.
  Returns the bytes freed, and raises ``OSError`` when any of it is left.

  Each subfolder is moved up into ``folder`` before it is emptied, so however
  deep an agent nested them, neither handles nor recursion run out."""
  try:
    top = _open_folder(folder, stat.S_IRWXU)
  except FileNotFoundError:
    return 0
  freed = 0
  names = (f".removing-{secrets.token_hex(8)}-{number}" for number in itertools.count())
  waiting: list[str] = []

  def empty(current: int) -> None:
    nonlocal freed
    with os.scandir(current) as entries:
      inside = list(entries)
    for entry in inside:
      with contextlib.suppress(FileNotFoundError):  # another clean-up got to it first
        if entry.is_dir(follow_symlinks=False):
          # Moving a folder to another parent takes write access to it too.
          os.close(_open_folder(entry.name, stat.S_IRWXU, current))
          name = next(names)
          os.rename(entry.name, name, src_dir_fd=current, dst_dir_fd=top)
          waiting.append(name)
        else:
          info = entry.stat(follow_symlinks=False)
          os.unlink(entry.name, dir_fd=current)
          if info.st_nlink == 1:
            freed += info.st_blocks * 512

  try:
    empty(top)
    while waiting:
      name = waiting.pop()
      with contextlib.suppress(FileNotFoundError):
        current = _open_folder(name, stat.S_IRWXU, top)
        try:
          empty(current)
        finally:
          os.close(current)
        os.rmdir(name, dir_fd=top)
  finally:
    os.close(top)
  with contextlib.suppress(FileNotFoundError):
    os.rmdir(folder)
  return freed


def try_remove(folder: Path) -> int:
  """``remove`` for a clean-up nothing depends on: what cannot be deleted is
  logged and left."""
  try:
    return remove(folder)
  except OSError:
    log.warning("could not delete all of %s", folder, exc_info=True)
    return 0
