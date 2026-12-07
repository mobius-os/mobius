"""Combine two edits of a file and check the combination still reads.

``combine`` merges two edits line by line (``line_merge.merge_lines``) and
checks the result: a JSON, TOML or YAML file still loads, a Python file
still compiles, and no text keeps conflict markers. A combination that fails
where both edits alone passed is no combination: it is kept as a clash with
both versions instead, never written. A file that was already broken on one
side is never a clash of the combination's making.

Checks are cheap and bounded: files over ``MAX_CHECK_BYTES`` are not
checked. Nothing here runs on an ordinary save, only when a combination is
made.
"""

from __future__ import annotations

import json
import tomllib
from pathlib import PurePosixPath

MAX_CHECK_BYTES = 1024 * 1024


def _conflict_markers(text: str) -> bool:
  return any(line.startswith(("<<<<<<< ", ">>>>>>> ")) or line == "=======" for line in text.splitlines())


def reads(path: str, content: bytes) -> bool:
  """Whether ``content`` still reads as the kind of file ``path`` names."""
  if len(content) > MAX_CHECK_BYTES:
    return True
  try:
    text = content.decode("utf-8")
  except UnicodeDecodeError:
    return True  # not text: never combined (line_merge.merge_lines)
  if _conflict_markers(text):
    return False
  suffix = PurePosixPath(path).suffix.lower()
  try:
    if suffix == ".json":
      json.loads(text)
    elif suffix == ".toml":
      tomllib.loads(text)
    elif suffix in (".yaml", ".yml"):
      import yaml
      for _document in yaml.safe_load_all(text):
        pass
    elif suffix == ".py":
      compile(text, path, "exec", dont_inherit=True)
  except (SyntaxError, ValueError, tomllib.TOMLDecodeError):
    return False
  except (RecursionError, MemoryError):
    return True
  except Exception as exc:  # yaml's errors
    if type(exc).__module__.startswith("yaml"):
      return False
    raise
  return True


def combine(path: str, base: bytes, ours: bytes, theirs: bytes) -> bytes | None:
  """The two edits combined line by line and checked, or None when their
  lines clash or the combination breaks the file where both edits alone did
  not."""
  from app import line_merge
  merged = line_merge.merge_lines(base, ours, theirs)
  if merged is None or merged in (ours, theirs):
    return merged  # nothing of two edits combined: nothing to check
  if not reads(path, merged) and reads(path, ours) and reads(path, theirs):
    return None
  return merged
