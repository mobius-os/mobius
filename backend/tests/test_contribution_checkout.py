"""A published PR's review files are released and rebuilt from its branch.

Real Git throughout: the source repository owns the branch, the review
checkout is a locked linked worktree under the staging root, and release or
restore must never lose work GitHub does not have.
"""

import shutil
import subprocess
from pathlib import Path

import pytest

from app import contribution_checkout as checkout
from app.config import get_settings
from app.contribution_errors import ContributionSubmitError


def _git(repo: Path, *args: str) -> str:
  return subprocess.run(
    ["git", "-c", "user.name=T", "-c", "user.email=t@example.com",
     "-C", str(repo), *args],
    check=True, capture_output=True, text=True,
  ).stdout.strip()


@pytest.fixture
def published(tmp_path):
  """An open PR whose review worktree holds exactly the pushed head."""
  data = Path(get_settings().data_dir)
  source = data / "worktrees" / "project"
  worktree = data / "contrib" / "rec-1" / "worktree"
  shutil.rmtree(source, ignore_errors=True)
  shutil.rmtree(worktree.parent, ignore_errors=True)
  source.mkdir(parents=True)
  _git(source, "init", "-q", "-b", "main")
  (source / "a.txt").write_text("one\n")
  _git(source, "add", "a.txt")
  _git(source, "commit", "-q", "-m", "base")
  _git(source, "worktree", "add", "-q", "-b", "fix/topic", str(worktree))
  _git(source, "worktree", "lock", "--reason", "Contribute review rec-1", str(worktree))
  (worktree / "a.txt").write_text("two\n")
  _git(worktree, "commit", "-q", "-am", "change")
  head = _git(worktree, "rev-parse", "HEAD")
  record = {
    "id": "rec-1", "type": "pr", "status": "open", "number": 7,
    "plan": {
      "repo": "owner/project", "branch": "fix/topic", "head_sha": head,
      "repo_path": str(worktree), "source_repo_path": str(source),
    },
  }
  yield record, source, worktree, head
  shutil.rmtree(source, ignore_errors=True)
  shutil.rmtree(worktree.parent, ignore_errors=True)


def _registered(source: Path) -> str:
  return _git(source, "worktree", "list", "--porcelain")


def test_release_drops_the_files_and_restore_rebuilds_the_locked_checkout(published):
  record, source, worktree, head = published

  assert checkout.release_checkout(record).released
  assert not worktree.parent.exists()
  assert str(worktree) not in _registered(source)
  assert _git(source, "rev-parse", "fix/topic") == head

  result = checkout.restore_checkout(record, record_id="rec-1")

  assert result == {"restored": True, "repo_path": str(worktree), "fetched": False}
  assert (worktree / "a.txt").read_text() == "two\n"
  assert _git(worktree, "rev-parse", "HEAD") == head
  assert "locked Contribute review rec-1" in _registered(source)
  assert checkout.restore_checkout(record, record_id="rec-1")["restored"] is False


@pytest.mark.parametrize("dirty, reason", [
  (lambda wt: (wt / "new.txt").write_text("x"), "working_changes"),
  (lambda wt: (wt / "a.txt").write_text("edited\n"), "working_changes"),
  (lambda wt: (
    (wt / "a.txt").write_text("three\n"),
    _git(wt, "commit", "-q", "-am", "local only"),
  ), "unpublished_commits"),
])
def test_release_keeps_work_github_does_not_have(published, dirty, reason):
  record, _source, worktree, _head = published
  dirty(worktree)

  assert checkout.release_checkout(record) == checkout.Release(False, reason)
  assert worktree.exists()


@pytest.mark.parametrize("change, reason", [
  ({"status": "prepared"}, "not_published"),
  ({"status": "merged"}, "not_published"),
  ({"plan_stack": {"id": "s"}}, "stack"),
])
def test_release_keeps_unpublished_and_stacked_records(published, change, reason):
  record, _source, worktree, _head = published
  if "plan_stack" in change:
    record["plan"]["stack"] = change["plan_stack"]
  else:
    record.update(change)

  assert checkout.release_checkout(record) == checkout.Release(False, reason)
  assert worktree.exists()


def test_release_keeps_a_checkout_another_record_shares(published):
  record, _source, worktree, _head = published

  outcome = checkout.release_checkout(record, kept_for="rec-2")

  assert outcome.as_dict() == {"released": False, "kept": "shared:rec-2"}
  assert worktree.exists()


def test_restore_repairs_a_hand_deleted_locked_checkout(published):
  record, source, worktree, head = published
  shutil.rmtree(worktree.parent)

  checkout.restore_checkout(record, record_id="rec-1")

  assert _git(worktree, "rev-parse", "HEAD") == head
  assert _registered(source).count(str(worktree)) == 1


def test_restore_refuses_a_branch_that_moved(published):
  record, source, worktree, _head = published
  checkout.release_checkout(record)
  _git(source, "branch", "-f", "fix/topic", "main")

  with pytest.raises(ContributionSubmitError) as raised:
    checkout.restore_checkout(record, record_id="rec-1")

  assert raised.value.code == "branch_moved"
  assert not worktree.exists()


def _serve_pr_from(monkeypatch, upstream: Path):
  """Answer the GitHub fetch from a local repository holding refs/pull/N."""
  from app import github_contribution_git as git_ops

  def fake_network_git(repo, *args, check=True):
    args = tuple(str(upstream) if a.startswith("https://") else a for a in args)
    return subprocess.run(
      ["git", "-C", str(repo), *args], check=check, capture_output=True, text=True,
    )

  monkeypatch.setattr(git_ops, "_git", fake_network_git)


def test_restore_fetches_the_pr_when_the_branch_is_gone(published, monkeypatch, tmp_path):
  record, source, worktree, head = published
  upstream = tmp_path / "upstream.git"
  _git(source, "clone", "-q", "--bare", str(source), str(upstream))
  _git(upstream, "update-ref", "refs/pull/7/head", head)
  checkout.release_checkout(record)
  _git(source, "branch", "-D", "fix/topic")
  _serve_pr_from(monkeypatch, upstream)

  result = checkout.restore_checkout(record, record_id="rec-1")

  assert result["fetched"] is True
  assert _git(worktree, "rev-parse", "HEAD") == head
  assert not _git(source, "for-each-ref", "refs/mobius-restore")


def test_restore_refuses_a_pr_that_no_longer_holds_the_published_head(
  published, monkeypatch, tmp_path,
):
  record, source, worktree, _head = published
  upstream = tmp_path / "upstream.git"
  _git(source, "clone", "-q", "--bare", str(source), str(upstream))
  _git(upstream, "update-ref", "refs/pull/7/head", _git(source, "rev-parse", "main"))
  checkout.release_checkout(record)
  _git(source, "branch", "-D", "fix/topic")
  _serve_pr_from(monkeypatch, upstream)

  with pytest.raises(ContributionSubmitError) as raised:
    checkout.restore_checkout(record, record_id="rec-1")

  assert raised.value.code == "restore_mismatch"
  assert not worktree.exists()
  assert not _git(source, "for-each-ref", "refs/mobius-restore")


def test_release_and_restore_routes_round_trip_an_app_contribution(client, auth):
  import json

  from app.storage_io import atomic_write
  from test_app_fixtures import create_local_app

  app = create_local_app(client, auth, name="Release checkout route")
  source = Path(app["source_dir"])
  worktree = Path(get_settings().data_dir) / "contrib" / "route-rec" / "worktree"
  _git(source, "worktree", "add", "-q", "-b", "fix/route", str(worktree))
  _git(source, "worktree", "lock", str(worktree))
  head = _git(worktree, "rev-parse", "HEAD")
  records = Path(get_settings().data_dir) / "apps" / str(app["id"]) / "contributions"
  records.mkdir(parents=True, exist_ok=True)
  atomic_write(records / "route-rec.json", json.dumps({
    "id": "route-rec", "type": "pr", "status": "open", "number": 3,
    "plan": {
      "repo": "owner/app", "branch": "fix/route", "head_sha": head,
      "repo_path": str(worktree), "source_repo_path": str(source),
    },
  }))
  base = f"/api/github/contributions/{app['id']}/route-rec"

  released = client.post(f"{base}/release-checkout", headers=auth)
  assert released.status_code == 200, released.text
  assert released.json() == {"released": True}
  assert not worktree.exists()

  restored = client.post(f"{base}/restore-checkout", headers=auth)
  assert restored.status_code == 200, restored.text
  assert restored.json()["restored"] is True
  assert _git(worktree, "rev-parse", "HEAD") == head

  (worktree / "scratch.txt").write_text("unpublished")
  kept = client.post(f"{base}/release-checkout", headers=auth)
  assert kept.json() == {"released": False, "kept": "working_changes"}
  assert worktree.exists()


def test_release_keeps_a_clean_checkout_a_running_program_is_using(published):
  record, _source, worktree, _head = published
  busy = subprocess.Popen(["sleep", "30"], cwd=worktree / ".")
  try:
    assert checkout.release_checkout(record) == checkout.Release(False, "in_use")
    assert worktree.exists()
  finally:
    busy.kill()
    busy.wait()

  assert checkout.release_checkout(record).released


def test_release_removes_ignored_build_output_with_the_files(published):
  record, source, worktree, _head = published
  (source / ".git" / "info" / "exclude").write_text("build/\n")
  (worktree / "build").mkdir()
  (worktree / "build" / "out.js").write_text("generated")

  assert checkout.release_checkout(record).released
  assert not worktree.parent.exists()


def test_release_keeps_and_relocks_a_checkout_edited_after_its_check(
  published, monkeypatch,
):
  """An edit landing between the status check and removal is never deleted."""
  record, source, worktree, _head = published

  def edit_then_report_idle(repo):
    (repo / "late.txt").write_text("written after the status check")
    return False

  monkeypatch.setattr(checkout, "checkout_in_use", edit_then_report_idle)

  assert checkout.release_checkout(record) == checkout.Release(False, "remove_refused")
  assert (worktree / "late.txt").read_text() == "written after the status check"
  assert "locked Contribute review rec-1" in _registered(source)


def _race_release_with_a_text_only_stage(published, monkeypatch, *, stage_first):
  """Run route release and a staging-shaped text-only update against one record.

  The stand-in stage takes staging's locks in staging's order (storage, then
  the checkout and source locks sorted) and refuses a missing checkout as
  staging does, then marks the record ``prepared`` at the same head. With
  ``stage_first`` it holds its locks when release starts; otherwise it starts
  exactly when release reaches its source lock, the gap a stale read opened.
  """
  import asyncio
  import json
  from contextlib import asynccontextmanager

  from app import fs_locks
  from app.routes import github as routes
  from app.storage_io import atomic_write

  record, source, worktree, _head = published
  app_id = 2413
  record_path = routes._record_paths(app_id, "rec-1")[0]
  record_path.parent.mkdir(parents=True, exist_ok=True)
  atomic_write(record_path, json.dumps(record))
  source_lock = fs_locks.source_dir_lock

  first, second = sorted([str(worktree), str(source)])

  async def text_only_stage(locked=None, go=None):
    async with fs_locks.app_storage_lock(app_id):
      async with source_lock(first):
        async with source_lock(second):
          if locked is not None:
            locked.set()
            await go.wait()
          if not (worktree / ".git").exists():
            return "missing_checkout"
          atomic_write(record_path, json.dumps({**record, "status": "prepared"}))
          return "prepared"

  async def race():
    if stage_first:
      locked, go = asyncio.Event(), asyncio.Event()
      stage = asyncio.create_task(text_only_stage(locked, go))
      await locked.wait()
      release = asyncio.create_task(routes._release_published_checkout(app_id, "rec-1"))
      await asyncio.sleep(0)
      go.set()
      return await release, await stage

    stage = None

    @asynccontextmanager
    async def stage_then_source_lock(path):
      nonlocal stage
      if stage is None:
        stage = asyncio.create_task(text_only_stage())
        for _ in range(50):  # as far as the locks let it, without wall-clock waits
          if stage.done():
            break
          await asyncio.sleep(0)
      async with source_lock(path):
        yield

    monkeypatch.setattr(fs_locks, "source_dir_lock", stage_then_source_lock)
    outcome = await routes._release_published_checkout(app_id, "rec-1")
    return outcome, await stage

  try:
    outcome, staged = asyncio.run(race())
    return outcome, staged, json.loads(record_path.read_text())
  finally:
    shutil.rmtree(record_path.parent, ignore_errors=True)


def test_release_never_strands_a_text_only_stage_landing_mid_release(
  published, monkeypatch,
):
  """A stage arriving after release read the record waits for it to finish.

  Release used to drop the storage lock between its read and its removal, so
  the stage marked the record ``prepared`` and release then removed the
  checkout from its stale ``open`` copy: Send, restore and re-stage all
  refused. Now the stage finds the checkout gone and refuses, and the still
  ``open`` record can be restored.
  """
  record, _source, worktree, head = published

  outcome, staged, saved = _race_release_with_a_text_only_stage(
    published, monkeypatch, stage_first=False,
  )

  assert outcome == {"released": True}
  assert staged == "missing_checkout"
  assert saved["status"] == "open"
  assert not worktree.exists()
  assert checkout.restore_checkout(saved, record_id="rec-1")["restored"] is True
  assert _git(worktree, "rev-parse", "HEAD") == head


def test_release_keeps_the_checkout_of_a_stage_it_waited_for(published, monkeypatch):
  """A stage holding the locks first leaves ``prepared``, and release keeps its files."""
  _record, _source, worktree, _head = published

  outcome, staged, saved = _race_release_with_a_text_only_stage(
    published, monkeypatch, stage_first=True,
  )

  assert staged == "prepared"
  assert saved["status"] == "prepared"
  assert outcome == {"released": False, "kept": "not_published"}
  assert (worktree / ".git").exists()


@pytest.mark.parametrize("field, value", [
  ("branch", "-m"),
  ("branch", "--force"),
  ("repo", "--upload-pack=touch /tmp/x"),
  ("repo", "owner/project.git/../../evil"),
])
def test_restore_refuses_unsafe_record_fields_before_any_git_call(
  published, monkeypatch, tmp_path, field, value,
):
  record, source, worktree, head = published
  upstream = tmp_path / "upstream.git"
  _git(source, "clone", "-q", "--bare", str(source), str(upstream))
  _git(upstream, "update-ref", "refs/pull/7/head", head)
  assert checkout.release_checkout(record).released
  _git(source, "branch", "-D", "fix/topic")
  _serve_pr_from(monkeypatch, upstream)
  branches = _git(source, "for-each-ref", "--format=%(refname) %(objectname)")
  record["plan"][field] = value
  git_calls = []
  real_run = checkout.app_git._run
  monkeypatch.setattr(
    checkout.app_git, "_run",
    lambda *args, **kwargs: git_calls.append(args) or real_run(*args, **kwargs),
  )

  with pytest.raises(ContributionSubmitError) as raised:
    checkout.restore_checkout(record, record_id="rec-1")

  assert raised.value.code == "invalid_record"
  assert git_calls == []
  assert _git(source, "for-each-ref", "--format=%(refname) %(objectname)") == branches
  assert _git(source, "symbolic-ref", "--short", "HEAD") == "main"
  assert not worktree.exists()
