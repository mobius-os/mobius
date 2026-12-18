"""Return to clean Main or Stable, and restore the saved changes.

Return saves the local changes (commits, plus the uncommitted and untracked
files as one labelled commit) under one saved ref, then installs the official
commit they were made on through the updater's own gates. Nothing is removed
before the saved ref holds exactly the working tree the owner read, and every
refusal or failure leaves the checkout as it was. Restore merges a saved set
back onto whatever runs then, retiring copies of pull requests that merged
since, and parks a conflict for the update resolver without moving the
upstream marker. Saved sets stay until the owner deletes them; ten at most.
"""

import pytest

from app import app_git, platform_channel, platform_update as pu, platform_version
from app.platform_channel import FinishedRelease
from .test_platform_channel import (  # noqa: F401 (fixtures)
  DIGEST, _follow_stable, _release_on_stable, published,
)
from .test_platform_update import (  # noqa: F401 (fixtures)
  _MAIN_PY, _advance_origin, _checkout_state, _git, _local_commit, clone_env,
)


def _head(platform) -> str:
  return _git(platform, "rev-parse", "HEAD").stdout.strip()


def _return(platform, view=None):
  local = (view or platform_version.version_view(platform))["local"]
  return pu.return_to_release(
    platform, head=local["head_sha"], comparison=local["comparison_sha"], tree=local["tree_sha"],
  )


def _saved_ref(name: str) -> str:
  return f"{pu._SET_ASIDE_PREFIX}/{name}"


def _status(platform) -> str:
  return _git(platform, "status", "--porcelain", "--untracked-files=all").stdout


def _subjects(platform, base: str) -> list[str]:
  return _git(platform, "log", "--reverse", "--format=%s", f"{base}..HEAD").stdout.splitlines()


def _trailers(platform, commit: str) -> str:
  return _git(platform, "show", "-s", "--format=%(trailers:only,unfold)", commit).stdout


# ── Return ────────────────────────────────────────────────────────────────

def test_return_saves_local_commits_and_runs_the_installed_commit(clone_env, published):
  _origin, platform = clone_env
  installed = _head(platform)
  local = _local_commit(platform, edits={"backend/app/local.py": "LOCAL = 1\n"})

  result = _return(platform)

  assert _head(platform) == installed
  assert not (platform / "backend/app/local.py").exists()
  assert _status(platform) == ""
  # The commits are the saved set as they are: no extra commit was needed.
  assert result["saved"].startswith("saved-") and f"-main-{installed[:8]}" in result["saved"]
  assert _git(platform, "rev-parse", _saved_ref(result["saved"])).stdout.strip() == local
  assert not pu.RECONCILE_PRE_FLAG.exists() and not pu.ROLLED_BACK_FLAG.exists()
  view = platform_version.version_view(platform)
  assert view["local"]["files"] == 0 and view["local"]["uncommitted"] is False
  assert view["saved"] == 1
  [saved] = pu.saved_change_sets(platform)
  assert saved["name"] == result["saved"] and saved["base_sha"] == installed
  assert saved["channel"] == "main" and saved["files"] == 1 and saved["insertions"] == 1
  assert saved["status"] == "ready" and saved["included"] == 0
  assert [unit["state"] for unit in saved["units"]] == ["restore"]


def test_return_saves_uncommitted_and_untracked_files_as_one_change(clone_env, published):
  _origin, platform = clone_env
  installed = _head(platform)
  local = _local_commit(platform, edits={"backend/app/local.py": "LOCAL = 1\n"})
  (platform / "backend/app/foo.py").write_text("VALUE = 'edited'\n")
  (platform / "notes.txt").write_text("draft\n")
  # Ignored files are not local changes: they stay on disk untouched.
  (platform / "frontend/dist/kept.txt").write_text("ignored\n")
  view = platform_version.version_view(platform)
  assert view["local"]["uncommitted"] is True and view["local"]["commits"] == 1

  result = _return(platform, view)

  assert _head(platform) == installed and _status(platform) == ""
  assert not (platform / "notes.txt").exists()
  assert (platform / "frontend/dist/kept.txt").read_text() == "ignored\n"
  saved = _git(platform, "rev-parse", _saved_ref(result["saved"])).stdout.strip()
  assert _git(platform, "rev-parse", f"{saved}^").stdout.strip() == local
  assert _git(platform, "rev-parse", f"{saved}^{{tree}}").stdout.strip() == view["local"]["tree_sha"]
  assert _git(platform, "show", "-s", "--format=%s", saved).stdout.strip() == "Saved uncommitted changes"
  assert f"{app_git.OVERLAY_UNIT_TRAILER}: set-aside-uncommitted" in _trailers(platform, saved)
  assert _git(platform, "show", f"{saved}:notes.txt").stdout == "draft\n"
  assert _git(platform, "show", f"{saved}:backend/app/foo.py").stdout == "VALUE = 'edited'\n"
  [listed] = pu.saved_change_sets(platform)
  assert [unit["subject"] for unit in listed["units"]] == ["local edit", "Saved uncommitted changes"]


def test_a_failed_startup_check_puts_every_change_back(clone_env, published, monkeypatch):
  _origin, platform = clone_env
  local = _local_commit(platform, edits={"backend/app/local.py": "LOCAL = 1\n"})
  (platform / "notes.txt").write_text("draft\n")
  view = platform_version.version_view(platform)
  monkeypatch.setattr(pu, "_import_probe", lambda repo: (False, "boom"))

  with pytest.raises(pu.PlatformUpdateError, match="^return_rolled_back$"):
    _return(platform, view)

  assert _head(platform) == local
  assert (platform / "backend/app/local.py").read_text() == "LOCAL = 1\n"
  assert _status(platform) == "?? notes.txt\n"
  assert (platform / "notes.txt").read_text() == "draft\n"
  assert pu._saved_refs(platform) == []
  assert not pu.RECONCILE_PRE_FLAG.exists() and not pu.ROLLED_BACK_FLAG.exists()
  assert platform_version.version_view(platform)["local"]["tree_sha"] == view["local"]["tree_sha"]


def test_a_write_during_the_checkout_stops_return_and_keeps_it(clone_env, published, monkeypatch):
  """A chat writing a file the checkout would remove: the transition refuses,
  so the write, the commits and the uncommitted files all stay."""
  _origin, platform = clone_env
  local = _local_commit(platform, edits={"backend/app/local.py": "LOCAL = 1\n"})
  (platform / "notes.txt").write_text("draft\n")
  view = platform_version.version_view(platform)
  transition = pu._checkout_transition

  def chat_writes_first(repo, before, target, *, dry_run=False):
    (platform / "backend/app/local.py").write_text("WRITTEN BY A CHAT\n")
    return transition(repo, before, target, dry_run=dry_run)

  monkeypatch.setattr(pu, "_checkout_transition", chat_writes_first)

  with pytest.raises(pu.PlatformUpdateError, match="^local_changes_checkout_refused$"):
    _return(platform, view)

  assert _head(platform) == local
  assert (platform / "backend/app/local.py").read_text() == "WRITTEN BY A CHAT\n"
  assert (platform / "notes.txt").read_text() == "draft\n"
  assert pu._saved_refs(platform) == []
  assert not pu.RECONCILE_PRE_FLAG.exists()


def test_return_keeps_a_staged_only_version_reachable(clone_env, published):
  _origin, platform = clone_env
  (platform / "notes.txt").write_text("staged\n")
  _git(platform, "add", "notes.txt")
  staged = _git(platform, "rev-parse", ":notes.txt").stdout.strip()
  (platform / "notes.txt").write_text("working\n")

  result = _return(platform)

  saved = _saved_ref(result["saved"])
  assert _git(platform, "show", f"{saved}:notes.txt").stdout == "working\n"
  # The staged version is in no saved tree; the index recovery ref keeps it.
  recovery = [
    ref for ref in _git(
      platform, "for-each-ref", "--format=%(refname)", pu._SET_ASIDE_PREFIX,
    ).stdout.split() if ref != saved
  ]
  assert any(
    _git(platform, "rev-parse", f"{ref}:stage-0/notes.txt", check=False).stdout.strip() == staged
    for ref in recovery
  )


def _parked_conflict(platform, monkeypatch):
  pu.CONFLICT_FLAG.write_text("a" * 40 + "\n")


def _replacement_open(platform, monkeypatch):
  from app import deployment_control

  monkeypatch.setattr(deployment_control, "host_replacement_open", lambda: True)


def _off_main(platform, monkeypatch):
  _git(platform, "checkout", "-q", "-b", "work")


def _unfinished_merge(platform, monkeypatch):
  base = _head(platform)
  _local_commit(platform, edits={"notes.txt": "ours\n"})
  _git(platform, "checkout", "-q", "-b", "other", base)
  _local_commit(platform, edits={"notes.txt": "theirs\n"})
  _git(platform, "checkout", "-q", "main")
  _git(platform, "merge", "-q", "other", check=False)
  # Unmerged files with no merge under way, as a conflicting stash pop leaves.
  for name in ("MERGE_HEAD", "MERGE_MSG", "MERGE_MODE"):
    (platform / ".git" / name).unlink(missing_ok=True)
  assert pu._unmerged_paths(platform) and not pu._reconcile_in_progress(platform)


def _ten_saved(platform, monkeypatch):
  for minute in range(10):
    _git(platform, "update-ref", _saved_ref(f"saved-20261218T09{minute:02d}00000000Z-main-{'a' * 8}"), "HEAD")


@pytest.mark.parametrize(("arrange", "code"), [
  (_parked_conflict, "local_changes_update_in_progress"),
  (_replacement_open, "local_changes_replacement_in_progress"),
  (_off_main, "platform_source_off_main"),
  (_unfinished_merge, "local_changes_unfinished_merge"),
  (_ten_saved, "saved_changes_full"),
])
def test_return_refuses_and_changes_nothing(clone_env, published, monkeypatch, arrange, code):
  _origin, platform = clone_env
  _local_commit(platform, edits={"backend/app/local.py": "LOCAL = 1\n"})
  (platform / "draft.txt").write_text("draft\n")
  view = platform_version.version_view(platform)
  arrange(platform, monkeypatch)
  before = _checkout_state(platform)

  with pytest.raises(pu.PlatformUpdateError, match=f"^{code}$"):
    _return(platform, view)

  assert _checkout_state(platform) == before


def test_return_refuses_while_the_updater_is_at_work(clone_env, published):
  _origin, platform = clone_env
  _local_commit(platform, edits={"backend/app/local.py": "LOCAL = 1\n"})
  view = platform_version.version_view(platform)

  with pu._reconcile_flock():
    with pytest.raises(pu.PlatformUpdateError, match="^local_changes_busy$"):
      _return(platform, view)

  assert pu._saved_refs(platform) == []


def test_return_refuses_changes_that_moved_since_they_were_read(clone_env, published):
  _origin, platform = clone_env
  local = _local_commit(platform, edits={"backend/app/local.py": "LOCAL = 1\n"})
  view = platform_version.version_view(platform)
  (platform / "late.txt").write_text("written after the owner looked\n")
  before = _checkout_state(platform)

  with pytest.raises(pu.PlatformUpdateError, match="^version_changed$"):
    _return(platform, view)

  assert _checkout_state(platform) == before
  _local_commit(platform, edits={"late.txt": "committed\n"})
  with pytest.raises(pu.PlatformUpdateError, match="^version_changed$"):
    _return(platform, view)
  assert _head(platform) != local and pu._saved_refs(platform) == []


def test_return_with_nothing_to_save_is_refused(clone_env, published):
  _origin, platform = clone_env

  with pytest.raises(pu.PlatformUpdateError, match="^return_nothing_to_save$"):
    _return(platform)


def test_return_to_stable_is_refused_while_main_is_newer(clone_env, published):
  origin, platform = clone_env
  _advance_origin(origin, edits={"release.txt": "shipped\n"})
  older = _release_on_stable(origin, "v1.0.0")
  published["release"] = FinishedRelease("v1.0.0", older, DIGEST)
  _advance_origin(origin, edits={"release.txt": "ahead of stable\n"})
  assert pu.reconcile_clone(platform).status == "updated"
  _follow_stable()
  pu.check_for_updates(platform)
  _local_commit(platform, edits={"backend/app/local.py": "LOCAL = 1\n"})
  view = platform_version.version_view(platform)
  assert view["waiting"] == "installed_not_in_release"
  before = _checkout_state(platform)

  with pytest.raises(pu.PlatformUpdateError, match="^return_stable_newer$"):
    _return(platform, view)

  assert _checkout_state(platform) == before


def test_return_to_stable_runs_the_release(clone_env, published):
  origin, platform = clone_env
  _advance_origin(origin, edits={"release.txt": "shipped\n"})
  release = _release_on_stable(origin, "v1.0.0")
  published["release"] = FinishedRelease("v1.0.0", release, DIGEST)
  _follow_stable()
  pu.check_for_updates(platform)
  assert pu.reconcile_clone(platform, target_ref=release, fetch_remote=False).status == "updated"
  _local_commit(platform, edits={"backend/app/local.py": "LOCAL = 1\n"})

  result = _return(platform)

  assert _head(platform) == release
  assert f"-stable-{release[:8]}" in result["saved"]
  assert pu.recorded_upstream_sha(platform) == release


def test_a_hosted_instance_returns_to_main_whatever_its_record_says(
  clone_env, published, monkeypatch,
):
  _origin, platform = clone_env
  installed = _head(platform)
  _follow_stable()  # recorded while the data was self-hosted
  monkeypatch.setattr(pu.platform_activation, "deployment_kind", lambda: "railway")
  _local_commit(platform, edits={"backend/app/local.py": "LOCAL = 1\n"})
  view = platform_version.version_view(platform)
  assert view["channel"] == "main" and view["stable_available"] is False

  result = _return(platform, view)

  assert _head(platform) == installed and "-main-" in result["saved"]


# ── Restore ───────────────────────────────────────────────────────────────

def test_restore_puts_the_saved_changes_back_as_labelled_commits(clone_env, published):
  _origin, platform = clone_env
  installed = _head(platform)
  _local_commit(platform, edits={"backend/app/local.py": "LOCAL = 1\n"})
  (platform / "notes.txt").write_text("draft\n")
  name = _return(platform)["saved"]
  upstream = pu.recorded_upstream_sha(platform)

  result = pu.restore_saved_changes(name, platform)

  assert result["state"] == "restored" and result["restored"] == 2 and result["included"] == 0
  assert result["activation"] is not None
  assert (platform / "backend/app/local.py").read_text() == "LOCAL = 1\n"
  assert (platform / "notes.txt").read_text() == "draft\n"
  # Uncommitted files come back committed, as their own labelled change.
  assert _subjects(platform, installed) == ["local edit", "Saved uncommitted changes"]
  assert _status(platform) == ""
  assert pu.recorded_upstream_sha(platform) == upstream
  # The set is kept, and now reads as already included.
  [saved] = pu.saved_change_sets(platform)
  assert saved["name"] == name and saved["status"] == "included" and saved["included"] == 2
  again = pu.restore_saved_changes(name, platform)
  assert again["state"] == "included" and again["restored"] == 0
  assert _subjects(platform, installed) == ["local edit", "Saved uncommitted changes"]


def test_live_edits_stay_uncommitted_across_a_restore(clone_env, published):
  _origin, platform = clone_env
  _local_commit(platform, edits={"backend/app/local.py": "LOCAL = 1\n"})
  name = _return(platform)["saved"]
  _local_commit(platform, edits={"backend/app/after.py": "AFTER = 1\n"}, msg="made after Return")
  after = _head(platform)
  (platform / "live.txt").write_text("made after Return\n")

  assert pu.restore_saved_changes(name, platform)["state"] == "restored"

  assert _subjects(platform, after) == ["local edit"]
  assert (platform / "backend/app/after.py").read_text() == "AFTER = 1\n"
  assert _status(platform) == "?? live.txt\n"
  assert (platform / "live.txt").read_text() == "made after Return\n"


def test_a_write_during_the_checkout_stops_restore_and_keeps_it(clone_env, published, monkeypatch):
  _origin, platform = clone_env
  _local_commit(platform, edits={"backend/app/local.py": "LOCAL = 1\n"})
  name = _return(platform)["saved"]
  served = _head(platform)
  transition = pu._checkout_transition

  def chat_writes_first(repo, before, target, *, dry_run=False):
    (platform / "backend/app/local.py").write_text("WRITTEN BY A CHAT\n")
    return transition(repo, before, target, dry_run=dry_run)

  monkeypatch.setattr(pu, "_checkout_transition", chat_writes_first)

  with pytest.raises(pu.PlatformUpdateError, match="^local_changes_checkout_refused$"):
    pu.restore_saved_changes(name, platform)

  assert _head(platform) == served
  assert (platform / "backend/app/local.py").read_text() == "WRITTEN BY A CHAT\n"
  assert not pu.RECONCILE_PRE_FLAG.exists() and not pu.CONFLICT_FLAG.exists()
  assert [saved for saved, _commit in pu._saved_refs(platform)] == [name]


def test_restore_keeps_a_staged_only_version_reachable(clone_env, published):
  _origin, platform = clone_env
  _local_commit(platform, edits={"backend/app/local.py": "LOCAL = 1\n"})
  name = _return(platform)["saved"]
  (platform / "notes.txt").write_text("staged\n")
  _git(platform, "add", "notes.txt")
  staged = _git(platform, "rev-parse", ":notes.txt").stdout.strip()
  (platform / "notes.txt").write_text("working\n")

  assert pu.restore_saved_changes(name, platform)["state"] == "restored"

  assert (platform / "notes.txt").read_text() == "working\n"
  recovery = _git(platform, "for-each-ref", "--format=%(refname)", pu._SET_ASIDE_PREFIX).stdout.split()
  assert any(
    _git(platform, "rev-parse", f"{ref}:stage-0/notes.txt", check=False).stdout.strip() == staged
    for ref in recovery
  )


def test_restore_skips_a_pull_request_that_merged_and_keeps_the_owners_choice(
  clone_env, published,
):
  origin, platform = clone_env
  installed = _head(platform)
  _local_commit(platform, edits={
    "backend/app/main.py": _MAIN_PY.replace("LINE_A = 1", "LINE_A = 'DRAFT'"),
  }, msg=app_git.overlay_message("Feature draft", unit="feature", disposition="pending-pr:#11"))
  _local_commit(platform, edits={"backend/app/mine.py": "MINE = 1\n"}, msg=app_git.overlay_message(
    "Keep my tweak", unit="mine", disposition="owner-choice:local",
  ))
  name = _return(platform)["saved"]
  # The pull request merged upstream in a revised form, then Möbius updated.
  merged = _advance_origin(origin, edits={
    "backend/app/main.py": _MAIN_PY.replace("LINE_A = 1", "LINE_A = 'FINAL'"),
  }, msg="Feature (#11)")
  assert pu.reconcile_clone(platform).status == "updated"
  assert _head(platform) == merged != installed

  [saved] = pu.saved_change_sets(platform)
  assert saved["status"] == "partly" and saved["included"] == 1 and len(saved["units"]) == 2
  assert {unit["subject"]: unit["state"] for unit in saved["units"]} == {
    "Feature draft": "included", "Keep my tweak": "restore",
  }

  result = pu.restore_saved_changes(name, platform)

  assert result["state"] == "restored" and result["restored"] == 1 and result["included"] == 1
  assert "LINE_A = 'FINAL'" in (platform / "backend/app/main.py").read_text()
  assert (platform / "backend/app/mine.py").read_text() == "MINE = 1\n"
  assert _subjects(platform, merged) == ["Keep my tweak"]
  assert "Mobius-Disposition: owner-choice:local" in _trailers(platform, "HEAD")
  assert pu.recorded_upstream_sha(platform) == merged


def _conflicting_restore(origin, platform) -> tuple[str, str, str]:
  _local_commit(platform, edits={
    "backend/app/main.py": _MAIN_PY.replace("LINE_A = 1", "LINE_A = 'LOCAL'"),
  })
  name = _return(platform)["saved"]
  saved = _git(platform, "rev-parse", _saved_ref(name)).stdout.strip()
  _advance_origin(origin, edits={
    "backend/app/main.py": _MAIN_PY.replace("LINE_A = 1", "LINE_A = 'UPSTREAM'"),
  })
  assert pu.reconcile_clone(platform).status == "updated"
  return name, saved, _head(platform)


def test_a_conflicting_restore_parks_for_the_resolver_and_finishes_in_place(
  clone_env, published,
):
  origin, platform = clone_env
  name, saved, served = _conflicting_restore(origin, platform)
  upstream = pu.recorded_upstream_sha(platform)
  [listed] = pu.saved_change_sets(platform)
  assert listed["conflict_paths"] == ["backend/app/main.py"]
  assert [unit["state"] for unit in listed["units"]] == ["conflict"]

  result = pu.restore_saved_changes(name, platform)

  assert result["state"] == "conflict" and result["conflict_paths"] == ["backend/app/main.py"]
  # Nothing moved, and the saved set is as it was.
  assert _head(platform) == served and _status(platform) == ""
  assert "LINE_A = 'UPSTREAM'" in (platform / "backend/app/main.py").read_text()
  assert _git(platform, "rev-parse", _saved_ref(name)).stdout.strip() == saved
  status = pu.platform_status(platform)
  assert status["state"] == "conflict" and status["restoring"] == name
  assert status["unfinished_update"]["stage"] == "resolve"
  assert status["newer_updates_available"] is False
  flag = pu._read_conflict_flag()
  message = pu._platform_conflict_resolver_message(flag["upstream"], flag["paths"], flag["overlay"])
  assert "restoring saved changes" in message and "no update is installed" in message
  # Delete waits for the restore; Return waits as for any unfinished update.
  with pytest.raises(pu.PlatformUpdateError, match="^saved_changes_in_use$"):
    pu.delete_saved_changes(name, platform)

  worktree = pu._parked_worktree(platform, flag["overlay"])
  (worktree / "backend/app/main.py").write_text(_MAIN_PY.replace("LINE_A = 1", "LINE_A = 'RESOLVED'"))
  _git(worktree, "add", "backend/app/main.py")
  (platform / "live.txt").write_text("a chat kept working\n")

  assert pu.continue_platform_overlay_update(platform) == "updated"

  assert "LINE_A = 'RESOLVED'" in (platform / "backend/app/main.py").read_text()
  assert _subjects(platform, served) == ["local edit"]
  assert pu.recorded_upstream_sha(platform) == upstream
  assert not pu.CONFLICT_FLAG.exists()
  assert _status(platform) == "?? live.txt\n"
  assert pu.platform_status(platform)["state"] != "conflict"
  assert [saved_name for saved_name, _commit in pu._saved_refs(platform)] == [name]


def test_a_parked_restore_can_be_cancelled(clone_env, published):
  origin, platform = clone_env
  name, saved, served = _conflicting_restore(origin, platform)
  assert pu.restore_saved_changes(name, platform)["state"] == "conflict"

  pu.cancel_unfinished_update(platform)

  assert _head(platform) == served and not pu.CONFLICT_FLAG.exists()
  assert _git(platform, "rev-parse", _saved_ref(name)).stdout.strip() == saved


def test_restore_refuses_while_an_update_is_in_progress(clone_env, published):
  _origin, platform = clone_env
  _local_commit(platform, edits={"backend/app/local.py": "LOCAL = 1\n"})
  name = _return(platform)["saved"]
  pu.CONFLICT_FLAG.write_text("a" * 40 + "\n")
  before = _checkout_state(platform)

  with pytest.raises(pu.PlatformUpdateError, match="^local_changes_update_in_progress$"):
    pu.restore_saved_changes(name, platform)

  assert _checkout_state(platform) == before


# ── Saved sets ────────────────────────────────────────────────────────────

def test_delete_removes_one_saved_set(clone_env, published):
  _origin, platform = clone_env
  _local_commit(platform, edits={"backend/app/local.py": "LOCAL = 1\n"})
  name = _return(platform)["saved"]

  pu.delete_saved_changes(name, platform)

  assert pu._saved_refs(platform) == [] and pu.saved_change_sets(platform) == []
  assert platform_version.version_view(platform)["saved"] == 0
  with pytest.raises(pu.PlatformUpdateError, match="^saved_changes_missing$"):
    pu.delete_saved_changes(name, platform)
  with pytest.raises(pu.PlatformUpdateError, match="^saved_changes_missing$"):
    pu.restore_saved_changes("retired-20261218T000000Z-abcdef12", platform)


def test_only_saved_sets_are_listed_and_ten_are_kept(clone_env, published):
  _origin, platform = clone_env
  head = _head(platform)
  # Other set-aside refs (recovery snapshots, retired pins, hand-made ones)
  # are not saved sets, and never count toward the limit.
  for other in ("retired-20261218T000000000000Z-abcdef12", "projects-leftovers-1", "20261218T000000000000Z"):
    _git(platform, "update-ref", _saved_ref(other), head)
  for minute in range(9):
    _local_commit(platform, edits={"backend/app/local.py": f"LOCAL = {minute}\n"})
    _return(platform)
  assert len(pu.saved_change_sets(platform)) == 9

  _local_commit(platform, edits={"backend/app/local.py": "LOCAL = 'tenth'\n"})
  _return(platform)
  _local_commit(platform, edits={"backend/app/local.py": "LOCAL = 'eleventh'\n"})

  with pytest.raises(pu.PlatformUpdateError, match="^saved_changes_full$"):
    _return(platform)

  names = [saved["name"] for saved in pu.saved_change_sets(platform)]
  assert len(names) == 10 and names == sorted(names, reverse=True)
  # Nothing pruned them: an update that retires copies drops only retired pins.
  assert pu._rev(platform, _saved_ref("projects-leftovers-1")) == head
  assert platform_version.version_view(platform)["saved"] == 10
  # Deleting one makes room again.
  pu.delete_saved_changes(names[-1], platform)
  assert _return(platform)["saved"] not in names


def test_a_saved_set_shows_its_diff_from_where_it_was_made(clone_env, published):
  _origin, platform = clone_env
  installed = _head(platform)
  _local_commit(platform, edits={"backend/app/local.py": "LOCAL = 1\n"})
  (platform / "notes.txt").write_text("draft\n")
  name = _return(platform)["saved"]

  shown = pu.saved_change_diff(name, platform)

  assert shown["base_sha"] == installed
  assert [item["path"] for item in shown["files"]] == ["backend/app/local.py", "notes.txt"]
  assert "+LOCAL = 1" in shown["diff"] and "+draft" in shown["diff"]
  assert shown["diff_truncated"] is False
