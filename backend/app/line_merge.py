"""Combine two edits of one file made since a common base, line by line.

A write made on an older version of a file is combined with what changed
since through ``merge_lines`` (``project_mutations``):

- edits on different lines combine, neighbouring lines included (two
  people editing consecutive lines is not a clash);
- edits to the same lines, two different insertions at the same place, or a
  version that is not text are a clash (``None``), for the caller to keep
  both versions and decide.

``merge_text`` is the variant that never clashes: where both sides changed
the same lines, ``ours`` wins (a live copy keeping its own side of a file too
large to report as a clash).
"""

from __future__ import annotations

import subprocess
import tempfile
from pathlib import Path

_MERGE_TIMEOUT_S = 15


def is_text(data: bytes) -> bool:
  if b"\x00" in data:
    return False
  try:
    data.decode("utf-8")
  except UnicodeDecodeError:
    return False
  return True


def _merge_file(base: bytes, ours: bytes, theirs: bytes, *options: str) -> subprocess.CompletedProcess:
  with tempfile.TemporaryDirectory(prefix="mobius-line-merge-") as tmp:
    names = []
    for name, data in (("ours", ours), ("base", base), ("theirs", theirs)):
      target = Path(tmp) / name
      target.write_bytes(data)
      names.append(str(target))
    return subprocess.run(
      ["git", "merge-file", "-p", "-q", *options, *names],
      capture_output=True, timeout=_MERGE_TIMEOUT_S, check=False,
      stdin=subprocess.DEVNULL,
    )


MERGE_IN_PROCESS_LINES = 20000


def merge_lines(base: bytes, ours: bytes, theirs: bytes) -> bytes | None:
  """Combine two edits of one file made since ``base`` line by line; None
  when they changed the same lines or a version is not text.

  Changes on different lines combine, neighbouring lines included (two
  people editing consecutive lines is not a clash); changes to the same
  lines, or two different insertions at the same place, are (``merge3``).
  Very large files use git's merge, which takes neighbouring changes as a
  clash."""
  if ours == theirs or theirs == base:
    return ours
  if ours == base:
    return theirs
  if not (is_text(base) and is_text(ours) and is_text(theirs)):
    return None
  if max(base.count(b"\n"), ours.count(b"\n"), theirs.count(b"\n")) > MERGE_IN_PROCESS_LINES:
    result = _merge_file(base, ours, theirs)
    return result.stdout if result.returncode == 0 else None
  return merge3(base, ours, theirs)


def _edits(base: list[bytes], other: list[bytes]) -> list[tuple[int, int, tuple[bytes, ...]]]:
  import difflib
  matcher = difflib.SequenceMatcher(None, base, other, autojunk=False)
  return [(first, last, tuple(other[j1:j2])) for tag, first, last, j1, j2 in matcher.get_opcodes() if tag != "equal"]


def merge3(base: bytes, ours: bytes, theirs: bytes) -> bytes | None:
  """Three-way line merge (see ``merge_lines``). Each side's changes are
  spans of ``base`` lines replaced by new lines (an insertion is an empty
  span). Two spans clash when they share a base line, when two different
  insertions are at the same place, or when an insertion falls strictly
  inside the other side's span; identical changes count once."""
  lines = base.splitlines(keepends=True)
  mine = set(_edits(lines, ours.splitlines(keepends=True)))
  yours = set(_edits(lines, theirs.splitlines(keepends=True)))
  common = mine & yours
  edits = sorted(mine | yours, key=lambda edit: (edit[0], edit[1] != edit[0], edit[1]))
  for index, (first, last, new) in enumerate(edits):
    for other_first, other_last, other_new in edits[index + 1:]:
      if other_first > last:
        break
      pair = {(first, last, new), (other_first, other_last, other_new)}
      if pair <= common or (pair <= mine) or (pair <= yours):
        continue  # one side's own spans never clash with each other
      if first < other_last and other_first < last:
        return None  # both changed a base line
      if first == last == other_first == other_last:
        return None  # two different insertions at the same place
      if first == last and other_first < first < other_last or other_first == other_last and first < other_first < last:
        return None  # inserted inside the other side's change
  if _same_run_removed_twice(lines, mine - common, yours - common):
    return None  # each removed "one of" identical neighbouring lines: which is unclear
  merged = list(lines)
  for first, last, new in sorted(edits, key=lambda edit: (edit[0], edit[1] != edit[0], edit[1]), reverse=True):
    merged[first:last] = list(new)
  if _counted_twice(lines, ours.splitlines(keepends=True), theirs.splitlines(keepends=True), merged):
    # Both sides made the same change but their diffs placed it differently,
    # so it would land twice (or a line both removed would go twice): git's
    # stricter merge decides instead, else it is a clash, both kept.
    result = _merge_file(base, ours, theirs)
    if result.returncode != 0 or _counted_twice(lines, ours.splitlines(keepends=True), theirs.splitlines(keepends=True),
                                                result.stdout.splitlines(keepends=True)):
      return None  # git would do the same: a clash, both versions kept
    return result.stdout
  return b"".join(merged)


def _same_run_removed_twice(base: list[bytes], mine: set, yours: set) -> bool:
  """Both sides removed the same lines, but the two diffs placed the
  removal at different copies of a repeating stretch (identical lines, or a
  repeated block): applying both would remove two copies. A clash instead
  (both kept)."""
  def gone(edits):
    lines = set()
    for first, last, _new in edits:
      lines.update(range(first, last))
    return lines
  gone_mine, gone_yours = gone(mine), gone(yours)
  for index in gone_mine - gone_yours:
    # One of a run of identical lines, and the other side took another of it.
    low = high = index
    while low > 0 and base[low - 1] == base[index]:
      low -= 1
    while high + 1 < len(base) and base[high + 1] == base[index]:
      high += 1
    if high > low and any(other in gone_yours - gone_mine for other in range(low, high + 1)):
      return True
  for first, last, _new in mine:
    removed = base[first:last]
    if not removed:
      continue
    for other_first, other_last, _other_new in yours:
      if other_first == first or base[other_first:other_last] != removed:
        continue
      low, high = sorted((first, other_first))
      if (high - low) % len(removed) == 0 and base[low:high] == removed * ((high - low) // len(removed)):
        return True
  return False


def _counted_twice(base: list[bytes], ours: list[bytes], theirs: list[bytes], merged: list[bytes]) -> bool:
  """Whether a new line both sides added (text the base does not have)
  appears more often in ``merged`` than either side put it in: the same
  change, placed differently by the two diffs, applied twice. (Lines the
  base already repeats cannot be told apart by counting: removing two
  different occurrences of one is a legitimate merge.)"""
  from collections import Counter
  before, mine, yours, after = (Counter(version) for version in (base, ours, theirs, merged))
  for line in (set(mine) & set(yours)) - set(before):
    if after[line] > max(mine[line], yours[line]):
      return True
  return False


def merge_text(base: bytes, ours: bytes, theirs: bytes) -> bytes:
  """Combine two edits of one file made since ``base``.

  Lines only one side changed take that side's version; lines both sides
  changed take ``ours``. Anything that is not text keeps ``ours`` whole."""
  if ours == theirs or theirs == base:
    return ours
  if ours == base:
    return theirs
  if not (is_text(base) and is_text(ours) and is_text(theirs)):
    return ours
  result = _merge_file(base, ours, theirs, "--ours")
  # With --ours every overlap resolves to our side, so a non-negative exit is
  # a complete merge; a negative one means git itself failed.
  return result.stdout if result.returncode >= 0 else ours
