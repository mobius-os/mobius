"""The three-way line merge every writer's save goes through.

Changes on different lines combine, neighbouring lines included; changes to
the same lines (or two different insertions at one place) are a clash.
Randomised tests check its properties over many generated edits.
"""

from __future__ import annotations

import random
import time

import pytest

from app.line_merge import _merge_file, bring_back, merge3, merge_lines

B = b"one\ntwo\nthree\nfour\nfive\n"


@pytest.mark.parametrize("ours,theirs,expected", [
  # neighbouring lines: combined (git takes these as a clash)
  (b"ONE\ntwo\nthree\nfour\nfive\n", b"one\nTWO\nthree\nfour\nfive\n", b"ONE\nTWO\nthree\nfour\nfive\n"),
  (b"one\ntwo\nTHREE\nfour\nfive\n", b"one\ntwo\nthree\nFOUR\nfive\n", b"one\ntwo\nTHREE\nFOUR\nfive\n"),
  # an insertion next to the other side's change
  (b"one\ntwo\nnew\nthree\nfour\nfive\n", b"one\ntwo\nTHREE\nfour\nfive\n", b"one\ntwo\nnew\nTHREE\nfour\nfive\n"),
  (b"one\ntwo\nTHREE\nnew\nfour\nfive\n", b"one\ntwo\nthree\nFOUR\nfive\n", b"one\ntwo\nTHREE\nnew\nFOUR\nfive\n"),
  # a deletion next to a change
  (b"one\nthree\nfour\nfive\n", b"one\ntwo\nTHREE\nfour\nfive\n", b"one\nTHREE\nfour\nfive\n"),
  # the same change on both sides counts once
  (b"one\nTWO\nthree\nfour\nfive\n", b"one\nTWO\nthree\nfour\nfive\n", b"one\nTWO\nthree\nfour\nfive\n"),
  (b"one\nTWO\nthree\nfour\nFIVE\n", b"one\nTWO\nthree\nfour\nfive\n", b"one\nTWO\nthree\nfour\nFIVE\n"),
])
def test_changes_on_different_lines_combine(ours, theirs, expected):
  assert merge_lines(B, ours, theirs) == expected
  assert merge_lines(B, theirs, ours) == expected


@pytest.mark.parametrize("ours,theirs", [
  (b"one\nTWO (a)\nthree\nfour\nfive\n", b"one\nTWO (b)\nthree\nfour\nfive\n"),        # same line
  (b"one\nx\ntwo\nthree\nfour\nfive\n", b"one\ny\ntwo\nthree\nfour\nfive\n"),            # two insertions at one place
  (b"one\nTWO\nTHREE\nfour\nfive\n", b"one\ntwo\nnew\nthree\nfour\nfive\n"),           # insertion inside a change
  (b"one\nfour\nfive\n", b"one\ntwo\nTHREE\nfour\nfive\n"),                            # deleted what the other changed
])
def test_changes_to_the_same_lines_clash(ours, theirs):
  assert merge_lines(B, ours, theirs) is None
  assert merge_lines(B, theirs, ours) is None


@pytest.mark.parametrize("ending", [b"\n", b"\r\n"])
def test_a_new_line_cannot_be_fused_to_an_unterminated_edit(ending):
  base = b"first" + ending
  edited = b"changed"
  appended = base + b"second" + ending
  assert merge_lines(base, edited, appended) is None
  assert merge_lines(base, appended, edited) is None
  assert merge_lines(base, edited + ending, appended) == edited + ending + b"second" + ending


def test_line_endings_are_kept_as_they_are():
  base = b"a\r\nb\r\nc\r\n"
  assert merge_lines(base, b"A\r\nb\r\nc\r\n", b"a\r\nb\r\nC\r\n") == b"A\r\nb\r\nC\r\n"
  assert merge_lines(b"a\nb", b"A\nb", b"a\nB") == b"A\nB"  # no final newline


# -- randomised -----------------------------------------------------------------------------

WORDS = [b"alpha\n", b"beta\n", b"gamma\n", b"delta\n", b"\n", b"}\n", b"return x\n"]


def _random_text(rng, n):
  return [rng.choice(WORDS) for _ in range(n)]


def _edit(rng, lines, count):
  """Apply ``count`` random edits; returns (new lines, touched base-ish positions)."""
  lines = list(lines)
  for _ in range(count):
    kind = rng.choice(["insert", "delete", "replace"])
    at = rng.randrange(0, len(lines) + 1)
    if kind == "insert" or not lines:
      lines[at:at] = [f"new {rng.random():.6f}\n".encode()]
    elif kind == "delete":
      del lines[min(at, len(lines) - 1)]
    else:
      lines[min(at, len(lines) - 1)] = f"changed {rng.random():.6f}\n".encode()
  return lines


def _region_edit(rng, base, start, end):
  """Random edits confined to base[start:end]."""
  middle = _edit(rng, base[start:end], rng.randint(1, 3))
  return base[:start] + middle + base[end:]


@pytest.mark.parametrize("seed", range(300))
def test_random_merges_hold_the_merge_properties(seed):
  rng = random.Random(seed)
  base_lines = _random_text(rng, rng.randint(0, 25))
  base = b"".join(base_lines)
  ours = b"".join(_edit(rng, base_lines, rng.randint(0, 4)))
  theirs = b"".join(_edit(rng, base_lines, rng.randint(0, 4)))
  # identity laws
  assert merge_lines(base, base, theirs) == theirs
  assert merge_lines(base, ours, base) == ours
  assert merge_lines(base, ours, ours) == ours
  merged = merge3(base, ours, theirs)
  other = merge3(base, theirs, ours)
  # symmetric: the same answer whichever side is "ours"
  assert (merged is None) == (other is None)
  if merged is not None:
    assert merged == other
    # the result holds both sides: merging it again with either side never
    # yields a different text (with repeated lines, a diff of the result may
    # line up differently and report a clash instead, as git's would)
    assert merge3(base, ours, merged) in (merged, None)
    assert merge3(base, theirs, merged) in (merged, None)
    # every new line either side added is in the result
    for added in set(ours.splitlines(keepends=True) + theirs.splitlines(keepends=True)) - set(base_lines):
      if added.startswith((b"new ", b"changed ")):
        assert added in merged.splitlines(keepends=True)


@pytest.mark.parametrize("seed", range(200))
def test_random_edits_in_separate_regions_always_combine(seed):
  rng = random.Random(1000 + seed)
  base = _random_text(rng, rng.randint(6, 30))
  cut = rng.randint(2, len(base) - 2)
  # ours edits strictly before the cut, theirs strictly after: never the same lines
  ours = _region_edit(rng, base, 0, cut - 1)
  theirs = _region_edit(rng, base, cut + 1, len(base))
  merged = merge3(b"".join(base), b"".join(ours), b"".join(theirs))
  assert merged is not None
  for line in set(ours + theirs) - set(base):
    assert line in merged.splitlines(keepends=True)


@pytest.mark.parametrize("seed", range(150))
def test_where_git_combines_this_merge_combines_too(seed):
  rng = random.Random(5000 + seed)
  base_lines = _random_text(rng, rng.randint(3, 20))
  base = b"".join(base_lines)
  ours = b"".join(_edit(rng, base_lines, rng.randint(1, 3)))
  theirs = b"".join(_edit(rng, base_lines, rng.randint(1, 3)))
  git = _merge_file(base, ours, theirs)
  if git.returncode == 0 and ours != theirs:
    assert merge3(base, ours, theirs) is not None


@pytest.mark.parametrize(("base", "now", "mine", "expected"), [
  # One shared line of a block both rewrote: the rest of theirs stays.
  (b"a\nb\nc\n", b"A\nB\nC\n", b"a\nmine\nc\n", b"A\nmine\nC\n"),
  # A block rewritten to another length is one place.
  (b"a\nb\nc\n", b"X\nc\nnew\n", b"mine\nb\nc\n", b"mine\nb\nc\nnew\n"),
  # A line only mine removed, and one only theirs did.
  (b"a\nb\nc\n", b"a\nb\n", b"b\nc\n", b"b\n"),
  # Lines both added at one place, also after a last line without its break.
  (b"a", b"a\ntheirs", b"a\nmine", b"a\ntheirs\nmine"),
  (b"", b"theirs\n", b"mine", b"theirs\nmine"),
  # Mine is already there with theirs after it.
  (b"a\n", b"a\nmine\ntheirs\n", b"a\nmine\n", b"a\nmine\ntheirs\n"),
  # Two versions of one added section are one section, mine where they differ.
  (b"t\n", b"t\n## Style\nplain words\nshort\ntheirs too\n", b"t\n## Style\nsimple words\nshort\n", b"t\n## Style\nsimple words\nshort\ntheirs too\n"),
  # A blank line both added at one place is one blank line.
  (b"a\nb\nc\n", b"A\nb\n\nc\n", b"mine\nb\n\nc\n", b"mine\nb\n\nc\n"),
  # Rows filled in among identical empty ones: only the shared row is mine.
  (b"| |\n| |\n| |\n", b"Mon Sam\nTue Sam\n| |\n", b"Mon Me\n| |\nWed Me\n", b"Mon Me\nTue Sam\nWed Me\n"),
  # Two sections that share only a blank line, or a heading, are both kept.
  (b"t\n", b"t\n## Tone\n\nwarm\n", b"t\n## Prices\n\nin KM\n", b"t\n## Tone\n\nwarm\n## Prices\n\nin KM\n"),
  (b"t\n", b"t\n## Notes\ntheirs\n", b"t\n## Notes\nmine\n", b"t\n## Notes\ntheirs\n## Notes\nmine\n"),
  (b"a\r\nb\r\n", b"A\r\nb\r\nnew", b"mine\r\nb\r\n", b"mine\r\nb\r\nnew"),
  (b"a\n", b"\x00", b"b\n", None),
])
def test_lines_brought_back_leave_the_rest_of_the_newer_edit(base, now, mine, expected):
  assert bring_back(base, now, mine) == expected


@pytest.mark.parametrize("ending", [b"\n", b"\r\n", b"\r"])
@pytest.mark.parametrize("inserted", [False, True])
def test_lines_are_brought_back_into_a_very_long_repetitive_file(inserted, ending):
  """Every edit lands once, also where someone added a line. Git, which
  compares such files, does not count a lone carriage return as a line end."""
  if inserted and ending == b"\r":
    pytest.skip("compared without git, where a repeated line can still match another copy")
  base = [b"x", b"x", b"x", b"y"] * 1000
  now, mine = list(base), list(base)
  now[10], now[1000], now[2000], now[3990] = b"theirs 1", b"theirs 2", b"theirs 3", b"theirs 4"
  mine[20], mine[2000], mine[3980] = b"mine 1", b"mine 2", b"mine 3"
  expected = list(now)
  expected[20], expected[2000], expected[3980] = b"mine 1", b"mine 2", b"mine 3"
  if inserted:
    now.insert(3000, b"theirs added")
    expected.insert(3000, b"theirs added")
  text = lambda lines: b"".join(line + ending for line in lines)
  assert bring_back(text(base), text(now), text(mine)) == text(expected)


def test_long_additions_at_one_place_are_combined_quickly():
  theirs, mine = ([f"{who} {n % 7}\n".encode() if n % 9 == 0 else b"x\n" for n in range(9000)] for who in ("theirs", "mine"))
  started = time.monotonic()
  result = bring_back(b"a\n", b"a\n" + b"".join(theirs), b"a\n" + b"".join(mine))
  assert time.monotonic() - started < 5
  assert set(mine) <= set(result.splitlines(keepends=True))
