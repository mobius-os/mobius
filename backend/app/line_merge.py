"""Combine two edits of one file made since a common base, line by line.

A write made on an older version of a file is combined with what changed
since through ``merge_lines`` (``project_mutations``):

- edits on different lines combine, neighbouring lines included (two
  people editing consecutive lines is not a clash);
- edits to the same lines, two different insertions at the same place, or a
  version that is not text are a clash (``None``), for the caller to keep
  both versions and decide.
"""

from __future__ import annotations

import re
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
  # An edit removed the last newline while the other side appended a
  # line. Joining these bytes would silently turn two lines into one.
  if any(not line.endswith((b"\n", b"\r")) for line in merged[:-1]):
    return None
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


def bring_back(base: bytes, now: bytes, mine: bytes) -> bytes | None:
  """``now`` with the lines of ``mine`` that it replaced put back, both edited
  from ``base``: on the same lines ``mine`` stands, everything else ``now``
  changed stays, and where both only added lines both are kept. None when a
  version is not text or too long to compare."""
  versions = (base, now, mine)
  if not all(is_text(version) for version in versions):
    return None
  if max(version.count(b"\n") for version in versions) > MERGE_IN_PROCESS_LINES:
    return None
  newline = b"\r\n" if b"\r\n" in now else b"\n"

  def split(version: bytes) -> list[bytes]:
    lines = version.splitlines(keepends=True)
    if lines and not lines[-1].endswith((b"\n", b"\r")):
      lines[-1] += newline  # so a line added after it stays its own
    return lines

  lines = split(base)
  theirs, own = _line_edits(lines, split(now)), _line_edits(lines, split(mine))
  merged, at, tagged = [], 0, sorted([(*edit, 0) for edit in theirs] + [(*edit, 1) for edit in own], key=lambda e: e[:2])
  while tagged:
    # Edits that share a base line, or add at one place, are settled together.
    group = [tagged.pop(0)]
    first, last = group[0][:2]
    while tagged and (tagged[0][0] < last or tagged[0][:2] == (first, last)):
      group.append(tagged.pop(0))
      last = max(last, group[-1][1])
    sides = [[edit for edit in group if edit[3] == side] for side in (0, 1)]
    theirs_text, own_text = (_applied(lines, first, last, side) for side in sides)
    merged += lines[at:first]
    if first == last and all(sides):
      merged += _both(theirs_text, own_text)
    else:
      merged += own_text if sides[1] else theirs_text
    at = last
  merged += lines[at:]
  # The last line ends the way it did in the version it comes from.
  unended = [version.splitlines()[-1] for version in (now, mine) if version and not version.endswith((b"\n", b"\r"))]
  if merged and merged[-1].removesuffix(newline) in unended:
    merged[-1] = merged[-1].removesuffix(newline)
  return b"".join(merged)


# Above this many lines comparing with ``difflib`` in full takes seconds.
_LONG_LINES = 2000


def _line_edits(base: list[bytes], other: list[bytes]) -> list[tuple[int, int, tuple[bytes, ...]]]:
  """``_edits``, with a block replaced by as many lines taken line by line, so
  one shared line does not claim its whole block. Only what lies between the
  first and the last difference is compared."""
  start, most = 0, min(len(base), len(other))
  while start < most and base[start] == other[start]:
    start += 1
  end = 0
  while end < most - start and base[-1 - end] == other[-1 - end]:
    end += 1
  before, after = base[start:len(base) - end], other[start:len(other) - end]
  spans = _spans(before, after)
  if len(before) == len(after):
    # Among identical lines (a table's empty rows) a line typed in place can
    # be read as one line added and another copy removed. Where taking the
    # lines one by one changes fewer of them, that is what was typed.
    in_place = [(index, index + 1, index, index + 1) for index, line in enumerate(before) if line != after[index]]
    if len(in_place) < sum(max(i2 - i1, j2 - j1) for i1, i2, j1, j2 in spans):
      spans = in_place
  edits = []
  for i1, i2, j1, j2 in spans:
    first, new = start + i1, tuple(after[j1:j2])
    if i2 - i1 == len(new):
      edits += [(first + index, first + index + 1, (line,)) for index, line in enumerate(new)]
    else:
      edits.append((first, start + i2, new))
  return edits


def _spans(before: list[bytes], after: list[bytes]) -> list[tuple[int, int, int, int]]:
  """Where ``after`` differs: ``before[i1:i2]`` became ``after[j1:j2]``."""
  if max(len(before), len(after)) > _LONG_LINES:
    spans = _git_spans(before, after)
    if spans is not None:
      return spans
  return [tuple(span) for tag, *span in _matcher(before, after).get_opcodes() if tag != "equal"]


def _matcher(before: list[bytes], after: list[bytes]):
  import difflib
  return difflib.SequenceMatcher(None, before, after, autojunk=max(len(before), len(after)) > _LONG_LINES)


def _git_spans(before: list[bytes], after: list[bytes]) -> list[tuple[int, int, int, int]] | None:
  """``_spans`` by git, which is quick and exact on long files. None where git
  counts lines differently (a lone carriage return) or could not be run."""
  if not all(line.endswith(b"\n") for line in (*before, *after)):
    return None
  with tempfile.TemporaryDirectory(prefix="mobius-line-merge-") as tmp:
    for name, lines in (("before", before), ("after", after)):
      (Path(tmp) / name).write_bytes(b"".join(lines))
    try:
      result = subprocess.run(
        ["git", "diff", "--no-index", "--text", "--no-color", "--no-ext-diff", "--no-textconv", "-U0", "before", "after"],
        cwd=tmp, capture_output=True, timeout=_MERGE_TIMEOUT_S, check=False, stdin=subprocess.DEVNULL,
      )
    except (OSError, subprocess.TimeoutExpired):
      return None
  if result.returncode not in (0, 1):
    return None
  spans = []
  for hunk in re.finditer(rb"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@", result.stdout, re.MULTILINE):
    (i1, removed), (j1, added) = ((int(hunk[n]), int(hunk[n + 1] or 1)) for n in (1, 3))
    # A side with no lines is named by the line before it.
    i1, j1 = i1 - (removed > 0), j1 - (added > 0)
    spans.append((i1, i1 + removed, j1, j1 + added))
  return spans


def _applied(base: list[bytes], first: int, last: int, edits: list) -> list[bytes]:
  out = []
  for start, end, new, _side in edits:
    out += [*base[first:start], *new]
    first = end
  return out + base[first:last]


def _both(theirs: list[bytes], own: list[bytes]) -> list[bytes]:
  """Both additions, or only the longer one when it already holds the other.
  Two versions of one addition (most of the shorter one's lines are in the
  other) are lined up instead, ``own`` where they differ."""
  def holds(whole: list[bytes], part: list[bytes]) -> bool:
    return any(whole[index:index + len(part)] == part for index in range(len(whole) - len(part) + 1))
  if holds(theirs, own):
    return theirs
  if holds(own, theirs):
    return own
  matcher = _matcher(theirs, own)
  shared = sum(bool(line.strip()) for start, _own, size in matcher.get_matching_blocks() for line in theirs[start:start + size])
  if 2 * shared <= min(sum(bool(line.strip()) for line in side) for side in (theirs, own)):
    return theirs + own
  out = []
  for tag, i1, i2, j1, j2 in matcher.get_opcodes():
    out += theirs[i1:i2] if tag == "delete" else own[j1:j2]
  return out
