"""The names a project's files and folders may be given.

``require_new_names`` is asked once a writer knows exactly which paths it
will create and which it will free, under the project's source lock, so no
name can slip in between the check and the write. It looks at every part of
a path that is not there yet: saving ``a/b/c.md`` can make two folders and a
file. Names already in the project stay usable whatever they hold."""

from __future__ import annotations

import os
import unicodedata
from collections import defaultdict
from collections.abc import Iterable
from pathlib import Path

# Joiners are part of how some scripts and emoji are written; every other
# format character (direction marks, zero-width spaces) only hides.
_JOINERS = frozenset({"\u200c", "\u200d"})


class NameRefused(ValueError):
  """A new name the project may not be given. ``main.py`` answers it once
  for every route."""

  def __init__(self, status: int, code: str, message: str):
    super().__init__(message)
    self.status, self.code, self.message = status, code, message


def require_new_names(
  root: Path, creates: Iterable[tuple[str, str | None]], frees: Iterable[str] = (),
) -> None:
  """Refuse a name that holds line breaks, tabs or invisible characters, or
  only spaces, or that reads the same as another beside it (the same letters
  in another Unicode form: two "é.md" that only a computer tells apart).

  ``creates``: each path to be written, with the path it is moved from (or
  None). A move that keeps the file's or folder's own name gives it no new
  one, so that name may hold what it held. A file brought back to where it
  was comes from its own path, and so may its folders. ``frees``: the paths this same
  write removes or moves away, which a new name may read the same as."""
  freed = set(frees)
  added: defaultdict[str, set[str]] = defaultdict(set)
  for path, moved_from in creates:
    kept = moved_from.rpartition("/")[2] if moved_from else None
    folder = ""
    parts = path.split("/")
    for depth, name in enumerate(parts, start=1):
      here = f"{folder}/{name}" if folder else name
      if not os.path.lexists(root / here):
        if _hides(name) and moved_from != path and not (depth == len(parts) and name == kept):
          raise NameRefused(400, "name_hides_characters",
                            "Names can’t contain line breaks, tabs or invisible characters.")
        added[folder].add(name)
      folder = here
  for folder, names in added.items():
    try:
      beside = os.listdir(root / folder)
    except OSError:
      beside = []  # the folder is new too (or a file: its own refusal follows)
    reads_as = {
      unicodedata.normalize("NFC", name): name
      for name in beside if (f"{folder}/{name}" if folder else name) not in freed
    }
    for name in sorted(names):
      other = reads_as.setdefault(unicodedata.normalize("NFC", name), name)
      if other != name:
        raise NameRefused(409, "name_reads_the_same",
                          f"“{other}” is already here, written the same way. Open it, or choose another name.")


def _hides(name: str) -> bool:
  return name.isspace() or any(
    unicodedata.category(ch) == "Cc" or (unicodedata.category(ch) == "Cf" and ch not in _JOINERS)
    for ch in name
  )
