"""The decisions of one Stable release (scripts/stable-release.py)."""

from __future__ import annotations

import importlib.util
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "stable-release.py"
SPEC = importlib.util.spec_from_file_location("stable_release", SCRIPT)
release = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(release)

SHA = "a" * 40
OTHER = "b" * 40
DIGEST = "sha256:" + "1" * 64


def _git(repo: Path, *args: str) -> str:
  done = subprocess.run(
    ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
    check=True, capture_output=True, text=True,
  )
  return done.stdout.strip()


@pytest.fixture
def stable_clone(tmp_path, monkeypatch):
  """A clone whose origin has stable = one release merge of a main commit."""
  origin = tmp_path / "origin"
  origin.mkdir()
  _git(origin, "init", "-q", "-b", "main")
  _git(origin, "commit", "-q", "--allow-empty", "-m", "base")
  _git(origin, "branch", "stable")
  _git(origin, "commit", "-q", "--allow-empty", "-m", "change on main")
  main_commit = _git(origin, "rev-parse", "HEAD")
  _git(origin, "checkout", "-q", "stable")
  _git(origin, "merge", "-q", "--no-ff", "-m", "release", "main")
  merge_commit = _git(origin, "rev-parse", "HEAD")
  clone = tmp_path / "clone"
  subprocess.run(["git", "clone", "-q", str(origin), str(clone)], check=True)
  monkeypatch.chdir(clone)
  return origin, merge_commit, main_commit


def test_a_tag_is_released_only_from_a_commit_merged_into_stable(stable_clone):
  _, merge_commit, main_commit = stable_clone
  release.require_on_stable("v1.0.0", merge_commit)
  # The merged main commit is in stable's history but was never its tip.
  with pytest.raises(release.Refused, match="not on stable"):
    release.require_on_stable("v1.0.0", main_commit)


def test_a_tag_moved_during_the_release_is_refused(stable_clone):
  origin, merge_commit, main_commit = stable_clone
  _git(origin, "tag", "-a", "v1.0.0", "-m", "release", merge_commit)
  release.require_tag_names("v1.0.0", merge_commit)
  _git(origin, "tag", "-f", "-a", "v1.0.0", "-m", "moved", main_commit)
  with pytest.raises(release.Refused, match="not the checked commit"):
    release.require_tag_names("v1.0.0", merge_commit)
  with pytest.raises(release.Refused, match="names nothing"):
    release.require_tag_names("v9.9.9", merge_commit)


@pytest.mark.parametrize("found, record, state", [
  (None, None, "new"),
  ({"draft": True}, {"commit": SHA}, "resume"),
  ({"draft": False}, {"commit": SHA}, "done"),
])
def test_a_rerun_continues_the_release_it_recorded(found, record, state):
  assert release.own_state(found, record, "v1.0.0", SHA) == state


@pytest.mark.parametrize("found, record, reason", [
  # A draft made by hand must not pass for this workflow's published release.
  ({"draft": True}, None, "draft release named v1.0.0 exists"),
  ({"draft": False}, None, "release named v1.0.0 exists"),
  ({"draft": True}, {"commit": OTHER}, "records commit"),
])
def test_a_release_this_workflow_did_not_record_is_a_conflict(found, record, reason):
  with pytest.raises(release.Refused, match=reason):
    release.own_state(found, record, "v1.0.0", SHA)


def test_only_recorded_releases_hold_stable_forward():
  older, unrelated = "c" * 40, "d" * 40
  others = {"v0.9.0": older, "v1.1.0": unrelated, "v1.0.1": SHA}
  ancestor = lambda commit, sha: commit == older
  # A tag with no release never appears here, so a failed attempt blocks
  # nothing; a draft does, because its image tags may already have moved.
  assert release.blocking_releases(others, SHA, ancestor) == ["v1.0.1", "v1.1.0"]
  assert release.blocking_releases({"v0.9.0": older}, SHA, ancestor) == []


@pytest.mark.parametrize("conclusions, state", [
  ([], "pending"),
  (["running"], "pending"),
  (["failure", "running"], "pending"),
  (["skipped", "success"], "success"),
  (["failure", "cancelled"], "failed"),
])
def test_image_publication_standing(conclusions, state):
  assert release.proof_state(conclusions) == state


def test_a_tag_that_arrives_before_its_image_run_waits(monkeypatch):
  seen = iter([[], [{"id": 1, "conclusion": None}], [{"id": 7, "conclusion": "success"}]])
  monkeypatch.setattr(release, "image_runs", lambda repo, sha: next(seen))
  monkeypatch.setattr(release, "proven_digest", lambda repo, run_id, sha: f"{DIGEST}:{run_id}")
  waits = []
  assert release.wait_for_proof("o/r", SHA, sleep=waits.append) == f"{DIGEST}:7"
  assert len(waits) == 2


def test_a_failed_image_publication_ends_the_wait(monkeypatch):
  monkeypatch.setattr(release, "image_runs", lambda repo, sha: [{"id": 1, "conclusion": "failure"}])
  with pytest.raises(release.Refused, match="failed"):
    release.wait_for_proof("o/r", SHA, sleep=lambda seconds: None)


def test_the_tag_is_checked_again_before_the_image_tags_move(monkeypatch):
  # record is the last step before the image tags move: a tag corrected during
  # the proof wait must stop the run there, before any draft or image change.
  calls = []
  monkeypatch.setattr(release, "remote_tag_commit", lambda tag: OTHER)
  monkeypatch.setattr(release, "run", lambda *args, **kwargs: calls.append(args))
  for state in ("new", "resume"):
    with pytest.raises(release.Refused, match="not the checked commit"):
      release.record("o/r", "v1.0.0", SHA, DIGEST, state)
  assert calls == []


def test_a_resumed_release_keeps_the_image_it_recorded(monkeypatch):
  monkeypatch.setattr(release, "remote_tag_commit", lambda tag: SHA)
  recorded = {"version": "v1.0.0", "commit": SHA, "image": f"{release.IMAGE}@{DIGEST}"}
  monkeypatch.setattr(release, "releases", lambda repo: [{"tag_name": "v1.0.0", "draft": True}])
  monkeypatch.setattr(release, "read_record", lambda found: recorded)
  release.record("o/r", "v1.0.0", SHA, DIGEST, "resume")
  with pytest.raises(release.Refused, match="another image"):
    release.record("o/r", "v1.0.0", SHA, "sha256:" + "2" * 64, "resume")
