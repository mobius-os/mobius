"""scripts/upstream-prep.sh prepares one local change on the upstream tip, privately.

Each test builds a throwaway upstream and local clone, with a fake `gh` that
only answers `pr list`, so nothing touches the network or this checkout.
"""

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[2]
SECRET = "ghp_" + "A1b2C3d4" * 5


def git(cwd, *args):
  return subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True).stdout.strip()


def commit(repo, files, message):
  for name, body in files.items():
    path = repo / name
    if body is None:
      git(repo, "rm", "-q", name)
      continue
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body)
    git(repo, "add", name)
  git(repo, "commit", "-q", "-m", message)
  return git(repo, "rev-parse", "HEAD")


@pytest.fixture
def repos(tmp_path, monkeypatch):
  for key, value in {"GIT_AUTHOR_NAME": "Prep", "GIT_AUTHOR_EMAIL": "prep@invalid",
                     "GIT_COMMITTER_NAME": "Prep", "GIT_COMMITTER_EMAIL": "prep@invalid",
                     "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1"}.items():
    monkeypatch.setenv(key, value)
  upstream = tmp_path / "upstream"
  upstream.mkdir()
  git(upstream, "init", "-q", "-b", "main")
  commit(upstream, {"feature.py": "one\n", "shared.py": "base\n", "gone.py": "old\n"}, "Initial")
  local = tmp_path / "local"
  subprocess.run(["git", "clone", "-q", str(upstream), str(local)], check=True)
  # A GitHub-looking remote whose fetches reach the throwaway upstream.
  git(local, "remote", "set-url", "origin", "https://github.com/up/repo.git")
  git(local, "config", f"url.{upstream}.insteadOf", "https://github.com/up/repo.git")
  (local / "scripts").mkdir()
  for name in ("upstream-prep.sh", "check-private-paths.sh"):
    shutil.copy2(ROOT / "scripts" / name, local / "scripts" / name)
  (local / ".git" / "info" / "exclude").write_text("scripts/\n")
  bin_dir = tmp_path / "bin"
  bin_dir.mkdir()
  calls = tmp_path / "gh-calls"
  pulls = tmp_path / "pulls.json"
  pulls.write_text(json.dumps([
    {"number": 12, "title": "Rework the feature", "url": "https://github.com/up/repo/pull/12",
     "files": [{"path": "feature.py"}, {"path": "elsewhere.py"}]},
    {"number": 13, "title": "Unrelated", "url": "https://github.com/up/repo/pull/13",
     "files": [{"path": "readme.md"}]},
  ]))
  (bin_dir / "gh").write_text(f'#!/bin/sh\necho "$*" >> {calls}\n[ "$1 $2" = "pr list" ] || exit 9\ncat {pulls}\n')
  (bin_dir / "gh").chmod(0o755)
  monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
  return {"upstream": upstream, "local": local, "calls": calls, "dest": tmp_path / "prep" / "checkout"}


def prep(repos, *args, env=None, dest=None, cwd=None):
  return subprocess.run([str(repos["local"] / "scripts" / "upstream-prep.sh"), "--dest", str(dest or repos["dest"]), *args],
                        capture_output=True, text=True, env={**os.environ, **(env or {})}, cwd=cwd)


def test_only_the_named_commit_lands_on_the_fresh_upstream_tip(repos):
  local, upstream = repos["local"], repos["upstream"]
  commit(local, {"shared.py": "local-only history\n"}, "Local-only change")
  wanted = commit(local, {"feature.py": "two\n"}, "Improve the feature")
  tip = commit(upstream, {"other.py": "new upstream work\n"}, "Upstream moves on")
  local_head, upstream_refs = git(local, "rev-parse", "HEAD"), git(upstream, "show-ref")
  result = prep(repos, wanted)
  assert result.returncode == 0, result.stderr
  dest = repos["dest"]
  assert git(dest, "rev-parse", "HEAD~1") == tip
  assert git(dest, "diff", "--name-only", tip, "HEAD") == "feature.py"
  assert (dest / "shared.py").read_text() == "base\n" and (dest / "other.py").exists()
  # Overlapping open PRs are listed; unrelated ones are not.
  assert "#12 Rework the feature" in result.stdout and "shares: feature.py" in result.stdout
  assert "#13" not in result.stdout
  assert "Privacy:\n  OK" in result.stdout and "Nothing was pushed" in result.stdout
  # Strictly private: this checkout, its index and the upstream are untouched; gh only listed.
  assert git(local, "rev-parse", "HEAD") == local_head and git(local, "status", "--porcelain") == ""
  assert git(upstream, "show-ref") == upstream_refs
  assert all(line.split()[0:2] == ["pr", "list"] for line in repos["calls"].read_text().splitlines())


def test_low_free_space_refuses_before_creating_a_checkout(repos):
  wanted = commit(repos["local"], {"feature.py": "two\n"}, "Improve the feature")
  result = prep(repos, wanted, env={"UPSTREAM_PREP_RESERVE_MB": str(10 ** 9)})
  assert result.returncode == 75
  assert "refusing" in result.stderr and "Free space first" in result.stderr
  assert not repos["dest"].exists()
  assert "checkout" not in git(repos["local"], "worktree", "list")


def test_privacy_failures_are_reported_without_echoing_the_credential(repos):
  wanted = commit(repos["local"], {"feature.py": f"TOKEN = '{SECRET}'\n", ".claude/notes.md": "private\n"},
                  "Leak")
  result = prep(repos, wanted)
  assert result.returncode == 1
  assert "credential-like text added in feature.py" in result.stdout
  assert "private workspace path: .claude/notes.md" in result.stdout
  assert SECRET[:8] not in result.stdout + result.stderr


def test_paths_carry_working_tree_edits_and_deletions(repos):
  local = repos["local"]
  (local / "feature.py").write_text("uncommitted edit\n")
  (local / "gone.py").unlink()
  (local / "shared.py").write_text("not named, so not carried\n")
  result = prep(repos, "--paths", "feature.py", "gone.py")
  assert result.returncode == 0, result.stderr
  dest = repos["dest"]
  changed = git(dest, "diff", "--name-status", "HEAD~1", "HEAD").splitlines()
  assert sorted(changed) == ["D\tgone.py", "M\tfeature.py"]
  assert (dest / "feature.py").read_text() == "uncommitted edit\n"
  # The live checkout keeps its own unstaged edits.
  assert git(local, "diff", "--cached", "--name-only") == ""


@pytest.mark.parametrize("source", [[], ["--from", "HEAD"]])
def test_paths_carry_non_ascii_file_names(repos, source):
  local = repos["local"]
  commit(repos["upstream"], {"notes/café.md": "base\n"}, "Add a non-ASCII name")
  git(local, "pull", "-q")
  (local / "notes" / "café.md").write_text("edited\n")
  (local / "notes" / "naïve.md").write_text("new\n")
  if source:
    git(local, "add", "notes")
    git(local, "commit", "-q", "-m", "Edit the notes")
  result = prep(repos, *source, "--paths", "notes")
  assert result.returncode == 0, result.stderr
  dest = repos["dest"]
  changed = git(dest, "-c", "core.quotePath=false", "diff", "--name-status", "HEAD~1", "HEAD").splitlines()
  assert sorted(changed) == ["A\tnotes/naïve.md", "M\tnotes/café.md"]
  assert (dest / "notes" / "café.md").read_text() == "edited\n"


def test_a_change_that_conflicts_with_newer_upstream_work_keeps_nothing(repos):
  wanted = commit(repos["local"], {"feature.py": "local version\n"}, "Local feature")
  commit(repos["upstream"], {"feature.py": "upstream version\n"}, "Upstream feature")
  result = prep(repos, wanted)
  assert result.returncode == 1
  assert "conflicts: feature.py" in result.stderr
  assert not repos["dest"].exists()


def test_a_cherry_pick_failure_that_is_not_a_conflict_shows_gits_reason(repos):
  wanted = commit(repos["local"], {"feature.py": "two\n"}, "Improve the feature")
  result = prep(repos, wanted, env={"GIT_COMMITTER_NAME": "", "GIT_COMMITTER_EMAIL": ""})
  assert result.returncode == 1
  assert "could not cherry-pick" in result.stderr and "conflicts:" not in result.stderr
  assert "overlaps newer upstream work" not in result.stderr
  assert not repos["dest"].exists()


def test_paths_carry_a_symlink_as_a_link_not_its_target(repos):
  local = repos["local"]
  outside = local.parent / "outside-secret.txt"
  outside.write_text("not for upstream\n")
  (local / "link").symlink_to(outside)
  (local / "dangling").symlink_to("missing-target")
  result = prep(repos, "--paths", "link", "dangling")
  assert result.returncode == 0, result.stderr
  dest = repos["dest"]
  assert sorted(git(dest, "diff", "--name-status", "HEAD~1", "HEAD").splitlines()) == ["A\tdangling", "A\tlink"]
  assert os.readlink(dest / "link") == str(outside) and os.readlink(dest / "dangling") == "missing-target"
  assert "not for upstream" not in git(dest, "show", "HEAD")


def test_a_change_already_upstream_is_nothing_to_prepare(repos):
  result = prep(repos, "--paths", "feature.py")
  assert result.returncode == 3 and "nothing to prepare" in result.stdout
  assert not repos["dest"].exists()


def test_a_commit_already_upstream_is_nothing_to_prepare(repos):
  wanted = commit(repos["local"], {"feature.py": "two\n"}, "Improve the feature")
  commit(repos["upstream"], {"feature.py": "two\n"}, "Same change upstream")
  result = prep(repos, wanted)
  assert result.returncode == 3, result.stderr
  assert "nothing to prepare" in result.stdout
  assert not repos["dest"].exists()


def test_from_ref_carries_its_file_modes(repos):
  upstream, local = repos["upstream"], repos["local"]
  (upstream / "run.sh").write_text("echo hi\n")
  (upstream / "run.sh").chmod(0o755)
  git(upstream, "add", "run.sh")
  git(upstream, "commit", "-q", "-m", "Add run.sh")
  git(local, "pull", "-q")
  (local / "run.sh").chmod(0o644)
  git(local, "commit", "-q", "-am", "Drop the executable bit")
  result = prep(repos, "--from", "HEAD", "--paths", "run.sh")
  assert result.returncode == 0, result.stderr
  assert git(repos["dest"], "diff", "--summary", "HEAD~1", "HEAD") == "mode change 100755 => 100644 run.sh"


def test_a_relative_dest_is_taken_from_the_callers_directory(repos):
  local = repos["local"]
  (local / "sub").mkdir()
  (local / "feature.py").write_text("uncommitted edit\n")
  head, branch = git(local, "rev-parse", "HEAD"), git(local, "branch", "--show-current")
  result = prep(repos, "--paths", "feature.py", dest="prepared", cwd=local / "sub")
  assert result.returncode == 0, result.stderr
  dest = local / "sub" / "prepared"
  assert (dest / "feature.py").read_text() == "uncommitted edit\n"
  assert git(dest, "diff", "--name-only", "HEAD~1", "HEAD") == "feature.py"
  # The invoking checkout keeps its HEAD, branch, index and edit.
  assert git(local, "rev-parse", "HEAD") == head and git(local, "branch", "--show-current") == branch
  assert git(local, "diff", "--cached", "--name-only") == ""
  assert git(local, "status", "--porcelain", "--untracked-files=no") == "M feature.py"
  git(local, "worktree", "remove", "--force", str(dest))


def test_a_non_github_remote_is_not_listed_or_printed(repos):
  local, token = repos["local"], "FAKE-URL-TOKEN"
  git(local, "remote", "set-url", "origin", f"https://user:{token}@git.example/up/repo.git")
  git(local, "config", f"url.{repos['upstream']}.insteadOf", "https://user:" + token + "@git.example/up/repo.git")
  wanted = commit(local, {"feature.py": "two\n"}, "Improve the feature")
  result = prep(repos, wanted)
  assert result.returncode == 0, result.stderr
  assert "not a GitHub remote" in result.stdout
  assert token not in result.stdout + result.stderr
  assert not repos["calls"].exists()

