"""Settings' Version rows: what an instance follows, what it runs, and what it
adds locally.

Local changes are measured from the newest official commit the checkout
contains, so an update that is only available never reads as a local change,
and a Stable instance at a release is named by that release. Nothing here
fetches: each view reads what the last check recorded.
"""

import os
import subprocess
import tempfile
import time
from contextlib import contextmanager

import pytest

from app import platform_update as pu, platform_version, source_status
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
    "files": files, "insertions": insertions, "deletions": deletions, "left_out": [],
  }


def _counts(view) -> dict:
  """The local summary without its working-tree id, which tests check apart."""
  return {key: value for key, value in view["local"].items() if key != "tree_sha"}


def _diff(platform, view):
  local = view["local"]
  return platform_version.version_diff(
    platform, head=local["head_sha"], comparison=local["comparison_sha"], tree=local["tree_sha"],
  )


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
  assert _counts(view) == _local(head, head)
  assert view["local_unavailable"] is None
  # A clean checkout's snapshot is its commit's own tree.
  assert view["local"]["tree_sha"] == _git(platform, "rev-parse", "HEAD^{tree}").stdout.strip()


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
  assert _counts(view) == _local(local, installed, commits=1, files=2, insertions=2)

  shown = _diff(platform, view)

  assert shown["tree_sha"] == view["local"]["tree_sha"]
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
  assert _counts(view) == _local(release, release)


def test_stable_with_local_commits_keeps_its_version_and_counts_them(clone_env, published):
  origin, platform = clone_env
  release = _install_stable_release(origin, platform, published)
  local = _local_commit(platform, edits={"backend/app/local.py": "LOCAL = 1\n"})
  _local_commit(platform, edits={"backend/app/local.py": "LOCAL = 2\nMORE = 1\n"})
  head = _head(platform)
  assert head != local

  view = platform_version.version_view(platform)

  assert view["running"]["version"] == "v1.0.0"
  assert _counts(view) == _local(head, release, commits=2, files=1, insertions=2)
  shown = _diff(platform, view)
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
  assert _counts(view) == _local(ahead, ahead)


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
  assert view["local_unavailable"] == "no_comparison"
  missing = platform_version.version_view(tmp_path / "absent")
  assert missing["running"] is None and missing["local"] is None
  assert missing["local_unavailable"] == "no_comparison"


def test_an_unreadable_working_tree_is_not_a_missing_comparison(clone_env, published, monkeypatch):
  # Settings tells "could not read the files" apart from "nothing to compare
  # with yet", and still names the running version.
  _origin, platform = clone_env

  @contextmanager
  def unreadable(_repo):
    yield None

  monkeypatch.setattr(source_status, "working_tree_snapshot", unreadable)

  view = platform_version.version_view(platform)

  assert view["running"]["sha"] == _head(platform)
  assert view["local"] is None and view["local_unavailable"] == "unreadable"


def test_a_diff_for_code_that_moved_since_the_summary_is_refused(clone_env, published):
  _origin, platform = clone_env
  installed = _head(platform)
  before = platform_version.version_view(platform)
  _local_commit(platform, edits={"backend/app/local.py": "LOCAL = 1\n"})

  with pytest.raises(platform_version.VersionSnapshotChanged):
    _diff(platform, before)
  moved = platform_version.version_view(platform)["local"]
  with pytest.raises(platform_version.VersionSnapshotChanged):
    platform_version.version_diff(
      platform, head=moved["head_sha"], comparison="0" * 40, tree=moved["tree_sha"],
    )
  assert installed == before["local"]["head_sha"]


@pytest.mark.parametrize("edit", ["add untracked", "edit unstaged", "stage", "delete"])
def test_a_diff_after_an_uncommitted_edit_is_refused(clone_env, published, edit):
  # The commits stay the same, so only the working tree tells the summary apart.
  _origin, platform = clone_env
  (platform / "notes.txt").write_text("draft\n")
  summary = platform_version.version_view(platform)
  assert summary["local"]["files"] == 1

  if edit == "add untracked":
    (platform / "more.txt").write_text("more\n")
  elif edit == "edit unstaged":
    (platform / "notes.txt").write_text("draft\nsecond line\n")
  elif edit == "stage":
    (platform / "staged.txt").write_text("staged\n")
    _git(platform, "add", "staged.txt")
  else:
    (platform / "notes.txt").unlink()

  with pytest.raises(platform_version.VersionSnapshotChanged):
    _diff(platform, summary)
  fresh = platform_version.version_view(platform)
  assert fresh["local"]["tree_sha"] != summary["local"]["tree_sha"]
  shown = _diff(platform, fresh)
  assert len(shown["files"]) == fresh["local"]["files"]


def test_staging_without_editing_keeps_the_summary(clone_env, published):
  _origin, platform = clone_env
  (platform / "notes.txt").write_text("draft\n")
  summary = platform_version.version_view(platform)
  _git(platform, "add", "notes.txt")

  assert [item["path"] for item in _diff(platform, summary)["files"]] == ["notes.txt"]


def _git_dir_files(platform) -> dict[str, bytes]:
  # Every file Git keeps, but not the objects (count-objects covers them)
  # or the logs.
  git_dir = platform / ".git"
  return {
    str(path.relative_to(git_dir)): path.read_bytes()
    for path in sorted(git_dir.rglob("*"))
    if path.is_file() and path.relative_to(git_dir).parts[0] not in ("objects", "logs")
  }


@pytest.mark.parametrize("split_index", [False, True])
def test_one_snapshot_gives_the_same_files_to_the_list_and_the_patch(
  clone_env, published, split_index,
):
  # Files that change after the snapshot cannot make its file list and patch
  # disagree, and taking it writes nothing into the repository: not the
  # index, not an object, and not a shared index file in a split-index
  # repository, which Git would otherwise write on every index write.
  _origin, platform = clone_env
  installed = _head(platform)
  if split_index:
    _git(platform, "config", "core.splitIndex", "true")
    _git(platform, "config", "splitIndex.maxPercentChange", "0")
    _git(platform, "update-index", "--split-index")
    assert any(name.startswith("sharedindex.") for name in _git_dir_files(platform))
  (platform / "notes.txt").write_text("draft\n")
  objects = _git(platform, "count-objects", "-v").stdout
  git_files = _git_dir_files(platform)

  with source_status.working_tree_snapshot(platform) as snapshot:
    (platform / "notes.txt").unlink()
    (platform / "late.txt").write_text("late\n")
    listed = [item["path"] for item in snapshot.inventory(installed)["paths"]]
    patch, truncated = snapshot.diff(installed)

  assert listed == ["notes.txt"]
  assert "+draft" in patch and "late.txt" not in patch and not truncated
  assert _git(platform, "count-objects", "-v").stdout == objects
  assert _git_dir_files(platform) == git_files


def test_a_nested_checkout_without_a_commit_is_left_out_and_named(clone_env, published):
  # Git stages a nested checkout only as a link to its commit, so one with no
  # commit yet cannot be read; the rest of the working tree still is.
  _origin, platform = clone_env
  installed = _head(platform)
  (platform / "notes.txt").write_text("draft\n")
  for path in ("child", "drafts/inner"):
    (platform / path).mkdir(parents=True)
    _git(platform / path, "init", "-q")
    (platform / path / "scratch.txt").write_text("not read\n")

  view = platform_version.version_view(platform)

  assert view["local_unavailable"] is None
  assert _counts(view) == {
    **_local(installed, installed, files=1, insertions=1), "left_out": ["child/", "drafts/inner/"],
  }
  shown = _diff(platform, view)
  assert [item["path"] for item in shown["files"]] == ["notes.txt"]
  assert shown["left_out"] == ["child/", "drafts/inner/"]
  assert "+draft" in shown["diff"] and "not read" not in shown["diff"]

  # Its first commit makes it readable, as a link to that commit, and moves
  # the snapshot on.
  _git(platform / "child", "add", "scratch.txt")
  _git(platform / "child", "-c", "user.name=t", "-c", "user.email=t@example.invalid",
       "commit", "-q", "-m", "first")
  with pytest.raises(platform_version.VersionSnapshotChanged):
    _diff(platform, view)
  committed = platform_version.version_view(platform)["local"]
  assert committed["files"] == 2 and committed["left_out"] == ["drafts/inner/"]


def test_a_rewrite_in_the_index_tick_is_read_from_disk(clone_env, published):
  """A tracked file rewritten at the same size, in the very tick the index was
  written, has a timestamp Git cannot trust ("racily clean"), so it must read
  the file. Both timestamps are pinned to one past second, so no real clock
  decides it; ``checkStat minimal`` stands in for a file system too coarse to
  tell the two writes apart."""
  _origin, platform = clone_env
  _git(platform, "config", "core.checkStat", "minimal")
  path = platform / "backend/app/foo.py"
  tick = (time.time_ns() // 10**9 - 60) * 10**9
  path.write_text("VALUE = 'OLD'\n")
  os.utime(path, ns=(tick, tick))
  _git(platform, "add", "backend/app/foo.py")
  _git(platform, "commit", "-q", "-m", "the version the index records")
  path.write_text("VALUE = 'NEW'\n")
  os.utime(path, ns=(tick, tick))
  os.utime(platform / ".git/index", ns=(tick, tick))

  shown = platform_version.version_view(platform)["local"]["tree_sha"]

  with tempfile.TemporaryDirectory() as tmp:  # hashed trusting no stat cache
    env = {**os.environ, "GIT_INDEX_FILE": f"{tmp}/index"}
    for args in (("add", "-A", "."), ("write-tree",)):
      done = subprocess.run(["git", "-C", str(platform), *args], env=env, capture_output=True, text=True, check=True)
  assert shown == done.stdout.strip()
