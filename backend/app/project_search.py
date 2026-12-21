"""Search a project's files by name and by the text inside them.

Every file the project shares is searched; nothing is sampled. Results come a
page at a time, file names first (best match first), then lines inside text
files in a stable path order, and each page names the ``next`` cursor to ask
for the rest. A page also ends early once it has spent ``TIME_BUDGET_S``
reading, so a large project answers promptly and simply continues on the next
request; only ``next`` being ``None`` means the search has seen every file.

What is searched is what the project shares (``project_scan.eligible``):
version-control data, dependency and cache folders, credentials and build
output under ``artifacts/`` are left out, as are symbolic links.
"""

from __future__ import annotations

import bisect
import os
import stat
import time
from pathlib import Path

from app import project_scan, workspace_files


PAGE_SIZE = 100
TIME_BUDGET_S = 2.0
# A file with a NUL byte near its start is binary, whatever its name says.
_SNIFF_BYTES = 8192
# Lines are shown around the first match, so a hit far along a long line is
# still visible and highlighted.
_BEFORE = 60
_AFTER = 180


class BadCursor(ValueError):
  """The cursor was not one this module hands out."""


def _files(root: Path) -> list[str]:
  """Every searchable file under ``root``, in stable path order."""
  found: list[str] = []
  folders: list[tuple[str, tuple[str, ...]]] = [(str(root), ())]
  while folders:
    folder, parts = folders.pop()
    try:
      with os.scandir(folder) as entries:
        children = list(entries)
    except OSError:
      continue
    for child in children:
      try:
        if child.is_symlink():
          continue
        directory = child.is_dir(follow_symlinks=False)
        plain_file = not directory and child.is_file(follow_symlinks=False)
      except OSError:
        continue
      relative = "/".join((*parts, child.name))
      if directory:
        # A folder is entered only when a file in it could be shared.
        if project_scan.eligible(f"{relative}/x"):
          folders.append((child.path, (*parts, child.name)))
      elif plain_file and project_scan.eligible(relative):
        found.append(relative)
  found.sort(key=_order)
  return found


def _order(path: str) -> list[str]:
  return path.split("/")


def _text(target: Path) -> str | None:
  """A plain file's UTF-8 text, or ``None`` for anything else (binary, too
  large to open, unreadable, or no longer a plain file)."""
  try:
    fd = os.open(target, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
  except OSError:
    return None
  try:
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode) or info.st_size > workspace_files.READ_MAX:
      return None
    with os.fdopen(fd, "rb", closefd=False) as handle:
      raw = handle.read(workspace_files.READ_MAX + 1)
  except OSError:
    return None
  finally:
    os.close(fd)
  if len(raw) > workspace_files.READ_MAX or b"\0" in raw[:_SNIFF_BYTES]:
    return None
  try:
    return raw.decode("utf-8")
  except UnicodeDecodeError:
    return None


def _snippet(line: str, at: int, length: int) -> str:
  start = max(0, at - _BEFORE)
  end = min(len(line), at + length + _AFTER)
  return ("…" if start else "") + line[start:end] + ("…" if end < len(line) else "")


def _name(path: str) -> str:
  return path.rsplit("/", 1)[-1]


def _parse(cursor: str | None) -> tuple[str, int, str]:
  """``("names", offset, "")`` or ``("text", line, path)``."""
  if not cursor:
    return "names", 0, ""
  kind, _, rest = cursor.partition(":")
  try:
    if kind == "n":
      offset = int(rest)
      if offset >= 0:
        return "names", offset, ""
    elif kind == "t":
      line, _, path = rest.partition(":")
      if int(line) >= 0 and path:
        return "text", int(line), path
  except ValueError:
    pass
  raise BadCursor(cursor)


def search(root: Path, query: str, cursor: str | None = None) -> dict:
  """One page of matches for ``query`` (case-insensitive) under ``root``.

  ``names`` are files whose path contains the query; ``lines`` are lines of
  text files that contain it (``line`` counts from 1). ``next`` continues the
  search, or is ``None`` once every file has been searched.
  """
  needle = query.lower()
  files = _files(root)
  names: list[dict] = []
  lines: list[dict] = []
  kind, position, start_path = _parse(cursor)

  if kind == "names":
    matched = sorted(
      (path for path in files if needle in path.lower()),
      key=lambda path: (not _name(path).lower().startswith(needle), len(path), _order(path)),
    )
    names = [{"path": path, "name": _name(path)} for path in matched[position:position + PAGE_SIZE]]
    if position + PAGE_SIZE < len(matched):
      return {"names": names, "lines": [], "next": f"n:{position + PAGE_SIZE}"}
    index, first_line = 0, 0
  else:
    index = bisect.bisect_left([_order(path) for path in files], _order(start_path))
    first_line = position if index < len(files) and files[index] == start_path else 0

  room = PAGE_SIZE - len(names)
  deadline = time.monotonic() + TIME_BUDGET_S
  for at in range(index, len(files)):
    path = files[at]
    text = _text(root / path)
    if text is not None:
      skip = first_line if at == index else 0
      for number, value in enumerate(text.split("\n")[skip:], start=skip):
        found = value.lower().find(needle)
        if found < 0:
          continue
        if len(lines) >= room:
          return {"names": names, "lines": lines, "next": f"t:{number}:{path}"}
        value = value.rstrip("\r")
        lines.append({
          "path": path,
          "name": _name(path),
          "line": number + 1,
          "text": _snippet(value, found, len(needle)),
        })
    if time.monotonic() > deadline and at + 1 < len(files):
      return {"names": names, "lines": lines, "next": f"t:0:{files[at + 1]}"}
  return {"names": names, "lines": lines, "next": None}
