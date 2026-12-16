"""Settings' Version rows: what an instance follows, what it runs, and what it
adds locally.

Local changes are measured from the newest official commit the checkout
contains, so an update that is only available never reads as a local change,
and a Stable instance at a release is named by that release. Nothing here
fetches: each view reads what the last check recorded.
"""

import pytest

from app import platform_update as pu, platform_version
from app.platform_channel import FinishedRelease
from .test_platform_channel import (  # noqa: F401 (fixtures)
  DIGEST, _follow_stable, _release_on_stable, published,
)
from .test_platform_update import (  # noqa: F401 (fixtures)
  _advance_origin, _git, _local_commit, clone_env,
)


def _head(platform) -> str:
  return _git(platform, "rev-parse", "HEAD").stdout.strip()


def _local(head, comparison, commits=0, files=0, insertions=0, deletions=0) -> dict:
  return {
    "head_sha": head, "comparison_sha": comparison, "commits": commits,
    "files": files, "insertions": insertions, "deletions": deletions,
  }


def _install_stable_release(origin, platform, published) -> str:
  _advance_origin(origin, edits={"release.txt": "shipped\n"})
  release = _release_on_stable(origin, "v1.0.0")
  published["release"] = FinishedRelease("v1.0.0", release, DIGEST)
  _follow_stable()
  pu.check_for_updates(platform)
  assert pu.reconcile_clone(platform, target_ref=release, fetch_remote=False).status == "updated"
  return release


def test_main_names_the_commit_it_runs_and_no_local_changes(clone_env, published):
  _origin, platform = clone_env
  head = _head(platform)

  view = platform_version.version_view(platform)

  assert view["channel"] == "main"
  assert view["stable_available"] is True
  assert view["waiting"] is None and view["stable_release"] is None
  running = view["running"]
  assert running["sha"] == head and running["version"] is None and running["behind"] == 0
  assert running["committed_at"] == _git(platform, "show", "-s", "--format=%cI", head).stdout.strip()
  assert view["local"] == _local(head, head)


def test_an_available_update_is_behind_not_a_local_change(clone_env, published):
  origin, platform = clone_env
  installed = _head(platform)
  local = _local_commit(platform, edits={"backend/app/local.py": "LOCAL = 1\n"})
  (platform / "notes.txt").write_text("draft\n")
  _advance_origin(origin, edits={"release.txt": "newer\n"})
  pu.check_for_updates(platform)

  view = platform_version.version_view(platform)

  assert view["running"]["sha"] == installed
  assert view["running"]["behind"] == 1
  # The uncommitted file counts as a changed file, not as a change.
  assert view["local"] == _local(local, installed, commits=1, files=2, insertions=1)

  shown = platform_version.version_diff(platform, head=local, comparison=installed)

  assert [item["path"] for item in shown["files"]] == ["backend/app/local.py", "notes.txt"]
  assert shown["files_truncated"] is False and shown["diff_truncated"] is False
  assert "+LOCAL = 1" in shown["diff"] and "+draft" in shown["diff"]
  assert "release.txt" not in shown["diff"]


def test_stable_at_a_release_is_named_by_its_version(clone_env, published):
  origin, platform = clone_env
  release = _install_stable_release(origin, platform, published)
  _advance_origin(origin, edits={"release.txt": "not released yet\n"})
  pu.check_for_updates(platform)

  view = platform_version.version_view(platform)

  assert view["channel"] == "stable" and view["waiting"] is None
  assert view["stable_release"] == {"sha": release, "version": "v1.0.0"}
  assert view["running"]["sha"] == release
  assert view["running"]["version"] == "v1.0.0"
  # Main moved on, but Stable has nothing newer.
  assert view["running"]["behind"] == 0
  assert view["local"] == _local(release, release)


def test_stable_with_local_commits_keeps_its_version_and_counts_them(clone_env, published):
  origin, platform = clone_env
  release = _install_stable_release(origin, platform, published)
  local = _local_commit(platform, edits={"backend/app/local.py": "LOCAL = 1\n"})
  _local_commit(platform, edits={"backend/app/local.py": "LOCAL = 2\nMORE = 1\n"})
  head = _head(platform)
  assert head != local

  view = platform_version.version_view(platform)

  assert view["running"]["version"] == "v1.0.0"
  assert view["local"] == _local(head, release, commits=2, files=1, insertions=2)
  shown = platform_version.version_diff(platform, head=head, comparison=release)
  assert [item["path"] for item in shown["files"]] == ["backend/app/local.py"]
  assert "+MORE = 1" in shown["diff"]


def test_stable_newer_than_its_release_waits_and_is_not_behind(clone_env, published):
  origin, platform = clone_env
  _advance_origin(origin, edits={"release.txt": "shipped\n"})
  older = _release_on_stable(origin, "v1.0.0")
  published["release"] = FinishedRelease("v1.0.0", older, DIGEST)
  ahead = _advance_origin(origin, edits={"release.txt": "ahead of stable\n"})
  assert pu.reconcile_clone(platform).status == "updated"  # installed from main
  _follow_stable()
  pu.check_for_updates(platform)

  view = platform_version.version_view(platform)

  assert view["waiting"] == "installed_not_in_release"
  assert view["stable_release"] == {"sha": older, "version": "v1.0.0"}
  assert view["running"]["sha"] == ahead
  assert view["running"]["version"] is None and view["running"]["behind"] is None
  assert view["local"] == _local(ahead, ahead)


def test_a_hosted_instance_cannot_offer_stable(clone_env, published, monkeypatch):
  _origin, platform = clone_env
  monkeypatch.setattr(pu.platform_activation, "deployment_kind", lambda: "railway")

  view = platform_version.version_view(platform)

  assert view["channel"] == "main" and view["stable_available"] is False


def test_no_recorded_upstream_names_no_version_and_no_local_changes(tmp_path, published):
  platform = tmp_path / "platform"
  platform.mkdir()
  _git(platform, "init", "-q", "-b", "main")
  (platform / "README.md").write_text("local only\n")
  _git(platform, "add", "-A")
  _git(platform, "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-q", "-m", "init")

  view = platform_version.version_view(platform)

  assert view["channel"] == "main"
  assert view["running"] is None and view["local"] is None
  missing = platform_version.version_view(tmp_path / "absent")
  assert missing["running"] is None and missing["local"] is None


def test_a_diff_for_code_that_moved_since_the_summary_is_refused(clone_env, published):
  _origin, platform = clone_env
  installed = _head(platform)
  _local_commit(platform, edits={"backend/app/local.py": "LOCAL = 1\n"})

  with pytest.raises(platform_version.VersionSnapshotChanged):
    platform_version.version_diff(platform, head=installed, comparison=installed)
  with pytest.raises(platform_version.VersionSnapshotChanged):
    platform_version.version_diff(platform, head=_head(platform), comparison="0" * 40)
