"""Which files take part in a project scan (``project_scan``).

A scan remembers which paths take part between scans; these hold that it
still takes part exactly the files the path rules (``project_scan.included``)
name, and judges again when the rules change.
"""

from __future__ import annotations

import os
from pathlib import Path

from app import project_scan

GITIGNORE = "\n".join([
  "*.log", "!keep.log", "logs/", "/top.txt", "docs/**/draft.md", "cache", "!src/cache", "notes/*.tmp",
])

FILES = [
  "README.md", "top.txt", "sub/top.txt", "app.log", "keep.log", "sub/deep/keep.log", "logs/today.txt",
  "src/logs", "src/main.py", "src/cache", "lib/cache/x.js", "docs/a/b/draft.md", "docs/draft.md.bak",
  "notes/a.tmp", "notes/deeper/a.tmp", ".env", ".env.local", "src/.env.production", "certs/server.pem",
  "app.db", "store/app.sqlite3", "credentials.json", "src/id_rsa", "node_modules/pkg/index.js",
  ".git/HEAD", "build/out.js", "data/rows.json", "a/__pycache__/m.pyc", ".mobius/memory.md",
  "tools/Run Me.sh", "deep/" + "/".join(["d"] * 40) + "/leaf.txt",
  # A folder the walk follows, holding one file whose whole path is too long.
  "/".join(["f" * 250] * 8) + "/short.md", "/".join(["f" * 250] * 8) + "/" + "n" * 60,
]


def _tree(root: Path) -> None:
  (root / ".gitignore").write_text(GITIGNORE + "\n")
  for path in FILES:
    target = root / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(path + "\n")
  (root / "linked.md").symlink_to(root / "README.md")
  (root / "linked-folder").symlink_to(root / "src", target_is_directory=True)


def _by_the_rules(root: Path, rules: project_scan.IgnoreRules) -> set[str]:
  """Every plain file whose path the rules include, found the slow way."""
  found = set()
  for folder, _folders, files in os.walk(root):
    for name in files:
      target = Path(folder) / name
      path = target.relative_to(root).as_posix()
      if not target.is_symlink() and project_scan.included(path, rules):
        found.add(path)
  return found


def test_a_scan_takes_part_exactly_the_files_the_rules_include(tmp_path):
  _tree(tmp_path)
  rules = project_scan.IgnoreRules.for_root(tmp_path)
  expected = _by_the_rules(tmp_path, rules)
  assert {"README.md", "keep.log", "src/main.py", "src/cache", ".mobius/memory.md", ".gitignore"} <= expected
  assert sum(path.startswith("ffff") for path in expected) == 1
  assert project_scan.scan(tmp_path, rules).files.keys() == expected
  cache = project_scan.RevisionCache()
  assert project_scan.scan(tmp_path, rules, cache).files.keys() == expected
  assert project_scan.scan(tmp_path, rules, cache).files.keys() == expected  # from its judgements


def test_remembered_judgements_follow_a_changed_gitignore(tmp_path):
  _tree(tmp_path)
  cache = project_scan.RevisionCache()
  assert "src/main.py" in project_scan.scan(tmp_path, project_scan.IgnoreRules.for_root(tmp_path), cache).files

  (tmp_path / ".gitignore").write_text(GITIGNORE + "\n*.py\n")
  rules = project_scan.IgnoreRules.for_root(tmp_path)
  assert project_scan.scan(tmp_path, rules, cache).files.keys() == _by_the_rules(tmp_path, rules)
  assert "src/main.py" not in project_scan.scan(tmp_path, rules, cache).files



def test_remembered_judgements_follow_files_that_come_go_and_change_kind(tmp_path):
  _tree(tmp_path)
  rules = project_scan.IgnoreRules.for_root(tmp_path)
  cache = project_scan.RevisionCache()
  project_scan.scan(tmp_path, rules, cache)

  (tmp_path / "src" / "new.py").write_text("new\n")  # a new file takes part
  (tmp_path / "src" / "secrets.json").write_text("{}\n")  # a new credential file never does
  (tmp_path / "src" / "main.py").rename(tmp_path / "src" / "main.py.log")  # renamed out
  (tmp_path / "README.md").unlink()
  (tmp_path / "keep.log").unlink()
  (tmp_path / "keep.log").mkdir()  # a file that becomes a folder
  (tmp_path / "keep.log" / "inside.md").write_text("inside\n")
  (tmp_path / "top.txt").unlink()
  (tmp_path / "top.txt").mkdir()  # an ignored file's name, now a folder: still ignored
  (tmp_path / "top.txt" / "inside.md").write_text("inside\n")
  assert project_scan.scan(tmp_path, rules, cache).files.keys() == _by_the_rules(tmp_path, rules)
  assert {"src/new.py", "keep.log/inside.md"} <= project_scan.scan(tmp_path, rules, cache).files.keys()


def test_a_bounded_scan_is_partial_past_the_files_and_folders_it_may_walk(tmp_path):
  (tmp_path / ".gitignore").write_text("*.log\n")
  for index in range(5):
    (tmp_path / f"{index}.log").write_text("x\n")
  rules = project_scan.IgnoreRules.for_root(tmp_path)
  assert project_scan.scan(tmp_path, rules).complete
  assert not project_scan.scan(tmp_path, rules, max_entries=5).complete
  assert project_scan.scan(tmp_path, rules, max_entries=6).complete
