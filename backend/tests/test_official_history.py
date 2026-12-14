"""Official history is main, plus the stable release branch once it is fetched."""
from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from app import app_git

_MAIN = "refs/remotes/origin/main"
_STABLE = "refs/remotes/origin/stable"


def _git(repo: Path, *args: str) -> str:
  return subprocess.run(
    ["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
     "-C", str(repo), *args],
    capture_output=True, text=True, check=True, env=app_git._git_env(repo),
  ).stdout.strip()


def _commit(repo: Path, name: str) -> str:
  (repo / name).write_text(name + "\n")
  _git(repo, "add", "-A")
  _git(repo, "commit", "-q", "-m", name)
  return _git(repo, "rev-parse", "HEAD")


@pytest.fixture
def clone(tmp_path):
  """A platform clone with main ``shipped -> newest`` fetched, and a stable
  release that merges ``shipped`` over the previous release but is not yet
  fetched as ``origin/stable``."""
  repo = tmp_path / "platform"
  repo.mkdir()
  _git(repo, "init", "-q", "-b", "main")
  previous = _commit(repo, "previous-release")
  shipped = _commit(repo, "shipped-main-commit")
  newest = _commit(repo, "newest-main-commit")
  _git(repo, "update-ref", _MAIN, newest)
  _git(repo, "checkout", "-q", "-b", "stable", previous)
  _git(repo, "merge", "-q", "--no-ff", "-m", "stable release", shipped)
  release = _git(repo, "rev-parse", "HEAD")
  assert _git(repo, "rev-list", "--parents", "-1", release).split() == [
    release, previous, shipped,
  ]
  return {
    "repo": repo, "previous": previous, "shipped": shipped, "newest": newest,
    "release": release,
  }


def test_a_stable_release_is_official_only_once_stable_is_fetched(clone):
  repo, release = clone["repo"], clone["release"]

  assert app_git.official_history(repo) == [clone["newest"]]

  _git(repo, "update-ref", _STABLE, release)

  assert app_git.official_history(repo) == [clone["newest"], release]


def test_no_fetched_official_branch_makes_nothing_official(clone):
  repo = clone["repo"]
  _git(repo, "update-ref", "-d", _MAIN)

  assert app_git.official_history(repo) == []


def test_a_stable_release_under_local_work_is_not_a_local_unit(clone):
  """An instance following stable can hold a release whose main commit its
  main ref has not reached; only the stable ref shows that commit is not
  local work."""
  repo = clone["repo"]
  _git(repo, "update-ref", _MAIN, clone["previous"])
  _git(repo, "branch", "upstream", clone["previous"])
  local = _commit(repo, "local-work")

  def subjects() -> list[str]:
    return [unit.subject for unit in app_git.overlay_units(repo, local, "upstream")]

  assert subjects() == ["shipped-main-commit", "local-work"]

  _git(repo, "update-ref", _STABLE, clone["release"])

  assert subjects() == ["local-work"]


def test_the_stable_tip_is_overlay_evidence_and_main_s_is_not(clone):
  """A reviewed update plan and the status summary key on the evidence. The
  stable tip changes which commits are local without moving the local tip or
  the release; a plan names its exact release, so main may advance under it."""
  repo = clone["repo"]
  assert app_git.overlay_evidence_fingerprint(repo) == ""

  _git(repo, "update-ref", _MAIN, clone["shipped"])
  assert app_git.overlay_evidence_fingerprint(repo) == ""

  _git(repo, "update-ref", _STABLE, clone["previous"])
  first = app_git.overlay_evidence_fingerprint(repo)
  _git(repo, "update-ref", _STABLE, clone["release"])
  assert first and app_git.overlay_evidence_fingerprint(repo) not in ("", first)


def test_a_shallow_boundary_is_overlay_evidence_only_while_stable_is_known(clone, tmp_path):
  """Deepening moves no ref, but shows more of stable's history, so it can
  change which commits are local. Without a stable ref it adds nothing: a
  shallow clone that follows only main keeps the plan ids it always had."""
  shallow = tmp_path / "shallow"
  _git(tmp_path, "clone", "-q", "--depth", "1", "--branch", "main",
       f"file://{clone['repo']}", str(shallow))
  assert _git(shallow, "rev-parse", "--is-shallow-repository") == "true"
  assert app_git.overlay_evidence_fingerprint(shallow) == ""

  _git(shallow, "update-ref", _STABLE, "HEAD")
  bounded = app_git.overlay_evidence_fingerprint(shallow)
  linked = tmp_path / "linked"
  _git(shallow, "worktree", "add", "-q", "--detach", str(linked), "HEAD")
  assert bounded and app_git.overlay_evidence_fingerprint(linked) == bounded

  _git(shallow, "fetch", "-q", "--unshallow", "origin")
  assert _git(shallow, "rev-parse", _STABLE) == clone["newest"]
  assert app_git.overlay_evidence_fingerprint(shallow) not in ("", bounded)

  _git(shallow, "update-ref", "-d", _STABLE)
  assert app_git.overlay_evidence_fingerprint(shallow) == ""
