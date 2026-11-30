"""Fast checks per file type, and blaming a combination only when both of
its versions pass (6.1)."""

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
  ("a.js", "export const a = 1\n", True), ("a.js", "export const = 1\n", False),
  ("a.jsx", "export default () => <p>hi</p>\n", True), ("a.jsx", "export default () => <p>hi</div>\n", False),
  ("a.ts", "const a: number = 1\n", True), ("a.ts", "const a: = 1\n", False),
  ("a.tsx", "const a = (x: number) => <b>{x}</b>\n", True),
  ("a.md", "# Intro\nsee [x](#intro)\n", True), ("a.md", "# Intro\nsee [x](#outro)\n", False),
  ("a.md", "```\n[not a link](#nowhere)\n```\n", True),
  ("a.md", "[web](https://example.com/x) [mail](mailto:a@b.c)\n", True),
  ("a.txt", "<<<<<<< ours\nx\n=======\ny\n>>>>>>> theirs\n", False),
  ("a.txt", "anything at all\n", True),
])
def test_each_kind_is_checked(path, text, ok):
  result = file_checks.check(path, text.encode())
  assert result.ok is ok, result
  if not ok:
    assert result.error


def test_links_to_project_files_are_checked_when_the_files_are_known():
  files = {"README.md", "docs/guide.md", "img/logo.png"}
  good = b"[up](../README.md) [logo](../img/logo.png) [here](guide.md#setup) [folder](../img)\n"
  assert file_checks.check("docs/guide.md", good, project_files=files).ok
  bad = file_checks.check("docs/guide.md", b"[gone](old.md)\n", project_files=files)
  assert not bad.ok and "old.md" in bad.error


def test_a_combination_is_blamed_only_when_both_versions_pass():
  heading_renamed = b"# Getting started\nText.\n\n# Other\n"
  link_added = b"# Setup\nText.\n\n# Other\nSee [setup](#setup).\n"
  combined = line_merge.merge_lines(b"# Setup\nText.\n\n# Other\n", heading_renamed, link_added)
  assert combined == b"# Getting started\nText.\n\n# Other\nSee [setup](#setup).\n"  # the lines combine...
  assert "#setup" in file_checks.breaks("README.md", heading_renamed, link_added, combined)  # ...the link breaks
  # A side already broken: not the combination's doing.
  assert file_checks.breaks("a.json", b'{"a": 1,}\n', b'{"a": 1}\n', b'{"a": 1,,}\n') is None
  assert file_checks.breaks("a.json", b'{"a": 1}\n', b'{"a": 2}\n', b'{"a": 3}\n') is None  # it passes


def test_big_files_and_files_that_are_not_text_are_not_checked(monkeypatch):
  monkeypatch.setattr(file_checks, "MAX_CHECK_BYTES", 10)
  assert file_checks.check("a.json", b'{"a": [1, 2, 3, 4, 5]') .ok
  assert file_checks.check("a.json", b"\xff\xfe").ok


def test_a_check_that_cannot_run_counts_as_passed(monkeypatch):
  monkeypatch.setattr(file_checks, "_babel_parser", lambda: None)
  assert file_checks.check("a.ts", b"const = \n").ok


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
  blamed = file_checks.breaks(path, ours, theirs, combined)
  ours_ok, theirs_ok, combined_ok = (file_checks.check(path, c).ok for c in (ours, theirs, combined))
  assert (blamed is not None) == (ours_ok and theirs_ok and not combined_ok)
