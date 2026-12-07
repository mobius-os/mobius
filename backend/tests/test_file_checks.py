"""A combination of two edits is kept only while it still reads where both
edits alone did: parse checks per file type, and never blaming a combination
for a side that was already broken."""

from __future__ import annotations

import json
import random

import pytest

from app import file_checks, line_merge


@pytest.mark.parametrize("path, text, ok", [
  ("a.json", '{"a": 1}\n', True), ("a.json", '{"a": 1,}\n', False),
  ("a.toml", 'a = 1\n', True), ("a.toml", 'a = \n', False),
  ("a.yaml", "a: [1, 2]\n---\nb: 3\n", True), ("a.yml", "a: [1, 2\n", False),
  ("a.py", "def f():\n  return 1\n", True), ("a.py", "def f(:\n", False),
  ("a.txt", "<<<<<<< ours\nx\n=======\ny\n>>>>>>> theirs\n", False),
  ("a.txt", "anything at all\n", True),
])
def test_each_kind_is_checked(path, text, ok):
  assert file_checks.reads(path, text.encode()) is ok


def test_a_combination_that_breaks_the_file_is_no_combination():
  # Different lines, so they combine; each side compiles, the combination
  # leaves an indented line with no block above it.
  base = b"def f():\n    a = 1\n\n\nb = 2\n"
  ours = b"\n\nb = 2\n"
  theirs = b"def f():\n    a = 1\n\n    c = 3\n\nb = 2\n"
  assert line_merge.merge_lines(base, ours, theirs) == b"\n    c = 3\n\nb = 2\n"
  assert file_checks.combine("mod.py", base, ours, theirs) is None
  # The same lines in a file no check reads combine as they are.
  assert file_checks.combine("notes.txt", base, ours, theirs) == b"\n    c = 3\n\nb = 2\n"


def test_a_side_already_broken_is_not_the_combinations_doing():
  base = b'{"a": 1}\nx\n'
  ours = b'{"a": 1,}\nx\n'  # already broken
  theirs = b'{"a": 1}\ny\n'
  assert file_checks.combine("a.json", base, ours, theirs) == b'{"a": 1,}\ny\n'


def test_big_files_and_files_that_are_not_text_are_not_checked(monkeypatch):
  monkeypatch.setattr(file_checks, "MAX_CHECK_BYTES", 10)
  assert file_checks.reads("a.json", b'{"a": [1, 2, 3, 4, 5]')
  assert file_checks.reads("a.json", b"\xff\xfe")


def _random_json(rng):
  return {f"k{n}": rng.choice([n, f"v{n}", [n, n + 1], {"x": n}]) for n in range(rng.randint(1, 6))}


def _edit_lines(rng, lines):
  lines = list(lines)
  for _ in range(rng.randint(1, 3)):
    at = rng.randrange(len(lines))
    choice = rng.random()
    if choice < 0.4:
      lines[at] = lines[at].rstrip(",\n") + ("\n" if lines[at].endswith(",\n") is False else ",\n")
    elif choice < 0.7 and len(lines) > 2:
      del lines[at]
    else:
      lines.insert(at, f'  "new{rng.randint(0, 99)}": {rng.randint(0, 9)},\n')
  return lines


@pytest.mark.parametrize("seed", range(150))
def test_random_combinations_are_blamed_exactly_when_they_break_what_both_passed(seed):
  rng = random.Random(seed)
  kind = rng.choice(["json", "py"])
  if kind == "json":
    base_lines = json.dumps(_random_json(rng), indent=2).splitlines(True)
    base_lines[-1] += "\n" if not base_lines[-1].endswith("\n") else ""
    path = "data.json"
  else:
    base_lines = [f"def f{n}():\n  return {n}\n" for n in range(rng.randint(1, 5))]
    path = "mod.py"
  base = "".join(base_lines).encode()
  ours = "".join(_edit_lines(rng, base_lines)).encode()
  theirs = "".join(_edit_lines(rng, base_lines)).encode()
  combined = line_merge.merge_lines(base, ours, theirs)
  if combined is None:
    return  # a clash already
  kept = file_checks.combine(path, base, ours, theirs)
  if combined in (ours, theirs):
    assert kept == combined
    return
  ours_ok, theirs_ok, combined_ok = (file_checks.reads(path, c) for c in (ours, theirs, combined))
  assert (kept is None) == (ours_ok and theirs_ok and not combined_ok)
