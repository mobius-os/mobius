"""Search a project's files by name and by the text inside them.

Every file the project shares is searched; nothing is sampled. Results come a
page at a time, in three passes over the project: files whose name starts with
the query, files whose path contains it otherwise, then lines inside text
files. Each page names the ``next`` cursor to ask for the rest; only ``next``
being ``None`` means the search has seen every file.

A cursor names the last file or folder a page looked at, never a count, and
the walk goes in path order from there: files added or removed between pages
never make it skip or repeat another file. The walk reads one folder at a
time, so a page that has spent ``TIME_BUDGET_S``, finding files or reading
them, stops where it is and the next request goes on, without walking what
came before again. A page that ends inside a file names that file's version.
If the file changed since, its lines are listed again from its start and the
page says so (``again``), once: a file written all the time then continues by
line number rather than holding the search up. If it is gone, or no longer
text, the page says ``again`` with no lines of it.

What is searched is what the project shares (``project_scan.eligible``):
version-control data, dependency and cache folders, credentials and build
output under ``artifacts/`` are left out, as are symbolic links and names that
are not text (no route can open one). A line is found only in a file that
opens as text (``workspace_files.read_text``). Every folder and file is opened
from the project's own open folder, one name at a time and never through a
link (``_open_folder``), so a folder swapped for a link while a page is at
work leads nowhere outside the project.
"""

from __future__ import annotations

import contextlib
import hashlib
import os
import time
from collections.abc import Iterator
from pathlib import Path

from app import project_scan, workspace_files


PAGE_SIZE = 100
TIME_BUDGET_S = 2.0
# The longest phrase asked for at once; the finder says so (ProjectSearch.jsx).
MAX_QUERY = 1000
# Lines are shown around the first match, so a hit far along a long line is
# still visible and highlighted.
_BEFORE = 60
_AFTER = 180

_STARTS, _CONTAINS, _TEXT = "s", "n", "t"
_PASSES = (_STARTS, _CONTAINS, _TEXT)
# A cursor inside a file whose lines were already listed again once.
_ANY_VERSION = "~"


class BadCursor(ValueError):
  """The cursor was not one this module hands out."""


_FOLDER = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC


@contextlib.contextmanager
def _open_folder(root: int, parts: tuple[str, ...]) -> Iterator[int]:
  """The folder ``parts`` names under the open folder ``root``, opened one
  name at a time. OSError when any of them is a link, or no folder."""
  folder = os.dup(root)
  try:
    for name in parts:
      inner = os.open(name, _FOLDER, dir_fd=folder)
      os.close(folder)
      folder = inner
    yield folder
  finally:
    os.close(folder)


def _read(root: int, path: str) -> str | None:
  *parts, name = path.split("/")
  try:
    with _open_folder(root, tuple(parts)) as folder:
      return workspace_files.read_text(name, folder)
  except OSError:
    return None


def _children(root: int, parts: tuple[str, ...]) -> list[tuple[str, bool]]:
  """The shared entries of one folder in name order: (name, is a folder)."""
  found: list[tuple[str, bool]] = []
  try:
    with _open_folder(root, parts) as folder, os.scandir(folder) as entries:
      for child in entries:
        try:
          child.name.encode("utf-8")
          is_folder = child.is_dir(follow_symlinks=False)
          if not is_folder and not child.is_file(follow_symlinks=False):
            continue
        except (OSError, UnicodeEncodeError):
          continue
        relative = "/".join((*parts, child.name))
        # A folder is entered only when a file in it could be shared.
        if project_scan.eligible(f"{relative}/x" if is_folder else relative):
          found.append((child.name, is_folder))
  except OSError:
    return []
  found.sort()
  return found


def _walk(root: int, after: str, *, inclusive: bool = False) -> Iterator[tuple[str, bool]]:
  """(path, is a file) for every shared file and folder past ``after`` in path
  order, a folder just before what is in it. Folders wholly before ``after``
  are not read. ``inclusive`` starts at ``after`` itself, if it is there."""
  def level(parts: tuple[str, ...], bound: tuple[str, ...]):
    for name, is_folder in _children(root, parts):
      if bound and name < bound[0]:
        continue
      on_the_way = bool(bound) and name == bound[0]
      rest = bound[1:] if on_the_way else ()
      yield (*parts, name), is_folder, not on_the_way or (inclusive and not rest), rest

  levels = [level((), tuple(after.split("/")) if after else ())]
  while levels:
    entry = next(levels[-1], None)
    if entry is None:
      levels.pop()
      continue
    parts, is_folder, past, rest = entry
    if past:
      yield "/".join(parts), not is_folder
    if is_folder:
      levels.append(level(parts, rest))


def _in_original(line: str, lowered: str, at: int) -> int:
  """The place in ``line`` that offset ``at`` of its lowercase form comes
  from: a few letters are longer in lowercase ("İ")."""
  if len(line) == len(lowered):
    return at
  seen = 0
  for index, char in enumerate(line):
    seen += len(char.lower())
    if seen > at:
      return index
  return len(line)


def _snippet(line: str, start: int, end: int) -> str:
  first, last = max(0, start - _BEFORE), min(len(line), end + _AFTER)
  return ("…" if first else "") + line[first:last] + ("…" if last < len(line) else "")


def _name(path: str) -> str:
  return path.rsplit("/", 1)[-1]


def _cursor(at_pass: str, path: str, line: int = 0, version: str = "") -> str:
  return f"{at_pass}:{line}:{version}:{path}"


def _parse(cursor: str | None) -> tuple[str, int, str, str]:
  """(pass, line, file version, path); a version only inside a file, and no
  path when a pass has yet to look at anything."""
  if not cursor:
    return _STARTS, 0, "", ""
  fields = cursor.split(":", 3)
  if len(fields) != 4:
    raise BadCursor(cursor)
  at_pass, line, version, path = fields
  if at_pass not in _PASSES or not line.isascii() or not line.isdigit() or (version and (at_pass != _TEXT or not path)):
    raise BadCursor(cursor)
  return at_pass, int(line), version, path


def search(root: Path, query: str, cursor: str | None = None) -> dict:
  """One page of matches for ``query`` (case-insensitive) under ``root``.

  ``names`` are files whose path contains the query; ``lines`` are lines of
  text files that contain it (``line`` counts from 1). ``next`` continues the
  search, or is ``None`` once every file has been searched. ``again`` names
  the file whose lines this page lists anew, replacing earlier ones.
  """
  try:
    folder = os.open(root, _FOLDER)
  except OSError:
    return {"names": [], "lines": [], "next": None}
  try:
    return _search(folder, query, cursor)
  finally:
    os.close(folder)


def _search(root: int, query: str, cursor: str | None) -> dict:
  deadline = time.monotonic() + TIME_BUDGET_S
  needle = query.lower()
  names: list[dict] = []
  lines: list[dict] = []
  first_pass, first_line, first_version, after = _parse(cursor)
  # The file the last page ended in, until its lines are seen to still stand.
  again: str | None = after if first_version else None

  def page(next_cursor: str | None) -> dict:
    # Within a page the shortest path first; pages follow path order.
    names.sort(key=lambda row: (not row["name"].lower().startswith(needle), len(row["path"]), row["path"]))
    return {"names": names, "lines": lines, "next": next_cursor, **({"again": again} if again else {})}

  for at_pass in _PASSES[_PASSES.index(first_pass):]:
    last = after
    for path, is_file in _walk(root, after, inclusive=bool(first_version)):
      full = len(names) + len(lines) >= PAGE_SIZE
      if is_file and at_pass != _TEXT:
        starts = _name(path).lower().startswith(needle)
        if starts if at_pass == _STARTS else not starts and needle in path.lower():
          if full:
            return page(_cursor(at_pass, last))
          names.append({"path": path, "name": _name(path)})
      elif is_file:
        text = _read(root, path)
        if text is not None:
          version, skip = "", 0
          if first_version and path == after:
            if first_version in (_ANY_VERSION, _version(text)):
              version, skip, again = first_version, first_line, None
            else:
              version = _ANY_VERSION
          for number, value in enumerate(text.split("\n")[skip:], start=skip):
            lowered = value.lower()
            found = lowered.find(needle)
            if found < 0:
              continue
            if len(names) + len(lines) >= PAGE_SIZE:
              return page(_cursor(_TEXT, path, number, version or _version(text)))
            value = value.rstrip("\r")
            lines.append({
              "path": path,
              "name": _name(path),
              "line": number + 1,
              "text": _snippet(value, _in_original(value, lowered.rstrip("\r"), found),
                               _in_original(value, lowered.rstrip("\r"), found + len(needle) - 1) + 1),
            })
      last = path
      if time.monotonic() > deadline:
        return page(_cursor(at_pass, path))
    after = first_version = ""
  return page(None)


def _version(text: str) -> str:
  return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]
