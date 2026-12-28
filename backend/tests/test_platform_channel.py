"""An instance follows one release channel: Main, or finished Stable releases.

No saved choice means Main, exactly as before channels existed. Stable offers
only a published release whose tag is a commit of ``stable`` and that carries
what is installed; otherwise the instance waits on the release it has.
Choosing a channel writes the record and nothing else, and a plan reviewed
before the channel or its release changed cannot be applied.

What these tests assume about Git. Every origin is a local bare repository,
and releases are built and published from its own working clone
(``origin-work``): the install under test only clones, fetches and reads, so
no push ever runs in it and nothing depends on how a Git version records a
push. The shallow installs assume that ``git clone --depth 1`` of a
``file://`` origin leaves the cloned tip as the shallow boundary, which each
asserts before it relies on it.
"""

import asyncio
import contextlib
import io
import json
from pathlib import Path
from types import SimpleNamespace
import urllib.error

import pytest

from app import app_git, platform_auto_runner as runner
from app import platform_auto_update, platform_channel, platform_update as pu
from app.platform_auto_schedule import AutoUpdateSchedule
from app.platform_channel import FinishedRelease
from .test_platform_update import (
  _advance_origin, _checkout_state, _git, _local_commit, _reviewed_plan,
  _served_sha, _write_frontend_build, clone_env,
)


# The image digest the launcher proof recorded for a release.
DIGEST = "sha256:" + "1" * 64


@pytest.fixture
def published(tmp_path, monkeypatch):
  """Isolated records, and the release GitHub publishes: ``published["release"]``.

  Looking it up without a release set is a failure, so a test on Main proves
  it never asks.
  """
  monkeypatch.setattr(platform_channel, "STATE_PATH", tmp_path / "channel.json")
  monkeypatch.setattr(platform_auto_update, "STATE_PATH", tmp_path / "auto-update.json")
  monkeypatch.setattr(pu.platform_activation, "deployment_kind", lambda: "self_hosted")
  state = {}

  def lookup():
    return state["release"]

  monkeypatch.setattr(platform_channel, "latest_finished_release", lookup)
  return state


def _release_on_stable(origin, version: str | None, *, annotated: bool = False) -> str:
  """Merge origin's main into ``stable`` as one release commit, tagged
  ``version`` when given. Returns the release commit.

  Built in origin's working clone and pushed from there by branch and tag
  name, never from the install under test."""
  work = origin.parent / "origin-work"
  _git(work, "pull", "-q", "origin", "main")
  if _git(work, "rev-parse", "--verify", "--quiet", "stable", check=False).returncode:
    root = _git(work, "rev-list", "--max-parents=0", "main").stdout.strip()
    _git(work, "checkout", "-q", "-b", "stable", root)
  else:
    _git(work, "checkout", "-q", "stable")
  _git(work, "merge", "-q", "--no-ff", "-m", f"release {version}", "main")
  release = _git(work, "rev-parse", "HEAD").stdout.strip()
  if version:
    _git(work, "tag", *(["-a", "-m", f"release {version}"] if annotated else []), version)
  _git(work, "push", "-q", "origin", "stable", *([version] if version else []))
  _git(work, "checkout", "-q", "main")
  return release


def _refs(platform) -> str:
  return _git(platform, "for-each-ref", "--format=%(refname) %(objectname)").stdout


def _follow_stable():
  platform_channel.write_channel(platform_channel.STABLE)


def _channel(channel, version=None, waiting=None) -> dict:
  return {"channel": channel, "version": version, "waiting": waiting}


# ── Main ──────────────────────────────────────────────────────────────────

def test_no_channel_record_follows_main_exactly_as_before(clone_env, published):
  origin, platform = clone_env
  _advance_origin(origin, edits={"release.txt": "shipped\n"})
  _release_on_stable(origin, "v1.0.0")
  newest = _advance_origin(origin, edits={"release.txt": "newest main\n"})

  status = pu.check_for_updates(platform)  # a release lookup would raise

  assert not platform_channel.STATE_PATH.exists()
  assert status["release_channel"] == _channel("main")
  assert status["state"] == "available"
  assert status["checked_target_sha"] == newest == pu._rev(platform, "origin/main")
  assert pu.platform_update_preview(platform)["target_sha"] == newest
  # The check fetched main alone: no stable branch, no release, no tag.
  assert not pu._rev(platform, pu._STABLE_BRANCH_REF)
  assert not pu._rev(platform, pu._STABLE_RELEASE_REF)
  assert _git(platform, "tag", "--list").stdout == ""


def test_choosing_main_again_offers_the_newest_main_commit(clone_env, published):
  origin, platform = clone_env
  _advance_origin(origin, edits={"release.txt": "shipped\n"})
  published["release"] = FinishedRelease("v1.0.0", _release_on_stable(origin, "v1.0.0"), DIGEST)
  newest = _advance_origin(origin, edits={"release.txt": "newest main\n"})
  _follow_stable()
  assert pu.check_for_updates(platform)["checked_target_sha"] == published["release"].commit

  pu.set_release_channel(platform_channel.MAIN, platform)

  assert pu.platform_status(platform)["checked_target_sha"] == newest


# ── Stable ────────────────────────────────────────────────────────────────

def test_stable_offers_the_finished_release_not_the_newest_main_commit(
  clone_env, published,
):
  origin, platform = clone_env
  _advance_origin(origin, edits={"release.txt": "shipped\n"})
  release = _release_on_stable(origin, "v1.0.0")
  published["release"] = FinishedRelease("v1.0.0", release, DIGEST)
  _advance_origin(origin, edits={"release.txt": "not released yet\n"})
  _follow_stable()

  status = pu.check_for_updates(platform)
  preview = pu.platform_update_preview(platform)

  assert status["release_channel"] == _channel("stable", "v1.0.0")
  assert status["state"] == "available"
  assert status["checked_target_sha"] == preview["target_sha"] == release

  assert pu.reconcile_clone(platform, target_ref=release, fetch_remote=False).status == "updated"
  installed = pu.check_for_updates(platform)

  assert _served_sha(platform) == pu.recorded_upstream_sha(platform) == release
  assert installed["state"] == "up_to_date"
  assert installed["release_channel"]["waiting"] is None

  _advance_origin(origin, edits={"release.txt": "the next release\n"})
  following = _release_on_stable(origin, "v1.1.0")
  published["release"] = FinishedRelease("v1.1.0", following, DIGEST)

  followed = pu.check_for_updates(platform)

  assert followed["checked_target_sha"] == following
  assert followed["release_channel"] == _channel("stable", "v1.1.0")
  # One release is known at a time: the older one's name is gone.
  assert _git(
    platform, "for-each-ref", "--format=%(refname)", pu._STABLE_VERSION_PREFIX,
  ).stdout.split() == [pu._STABLE_VERSION_PREFIX + "v1.1.0"]


def test_stable_with_no_finished_release_waits(clone_env, published):
  origin, platform = clone_env
  installed = _served_sha(platform)
  _advance_origin(origin, edits={"release.txt": "shipped\n"})
  _release_on_stable(origin, "v1.0.0")  # tagged, but never published
  published["release"] = None
  _follow_stable()

  status = pu.check_for_updates(platform)
  preview = pu.platform_update_preview(platform)

  assert status["release_channel"] == _channel("stable", waiting="no_finished_release")
  assert status["available"] is preview["available"] is False
  assert status["state"] == "up_to_date"
  assert status["checked_target_sha"] == installed
  assert _served_sha(platform) == pu.recorded_upstream_sha(platform) == installed


def test_a_draft_or_unpublished_release_is_ignored(clone_env, published):
  origin, platform = clone_env
  _advance_origin(origin, edits={"release.txt": "shipped\n"})
  finished = _release_on_stable(origin, "v1.0.0")
  _advance_origin(origin, edits={"release.txt": "still a draft\n"})
  draft = _release_on_stable(origin, "v1.1.0")  # on stable and tagged, not published
  published["release"] = FinishedRelease("v1.0.0", finished, DIGEST)
  _follow_stable()

  status = pu.check_for_updates(platform)

  assert pu._rev(platform, pu._STABLE_BRANCH_REF) == draft
  assert status["checked_target_sha"] == finished

  published["release"] = None  # withdrawn after the instance saw it

  withdrawn = pu.check_for_updates(platform)

  assert withdrawn["available"] is False
  assert withdrawn["release_channel"]["waiting"] == "no_finished_release"


def test_a_release_off_stables_first_parent_chain_is_refused(clone_env, published):
  """The main commit a release merges is in stable's history, but only the
  merge commit on stable itself is a release."""
  origin, platform = clone_env
  shipped = _advance_origin(origin, edits={"release.txt": "shipped\n"})
  _release_on_stable(origin, None)
  work = origin.parent / "origin-work"
  _git(work, "tag", "v1.0.0", shipped)
  _git(work, "push", "-q", "origin", "v1.0.0")
  published["release"] = FinishedRelease("v1.0.0", shipped, DIGEST)
  _follow_stable()

  status = pu.check_for_updates(platform)

  assert pu._is_ancestor(platform, shipped, pu._rev(platform, pu._STABLE_BRANCH_REF))
  assert status["release_channel"] == _channel("stable", "v1.0.0", "release_not_on_stable")
  assert status["available"] is False
  assert pu.platform_update_preview(platform)["available"] is False


def test_a_release_file_naming_another_commit_than_its_tag_is_ignored(
  clone_env, published,
):
  origin, platform = clone_env
  shipped = _advance_origin(origin, edits={"release.txt": "shipped\n"})
  _release_on_stable(origin, "v1.0.0")
  published["release"] = FinishedRelease("v1.0.0", shipped, DIGEST)
  _follow_stable()

  status = pu.check_for_updates(platform)

  assert status["release_channel"] == _channel("stable", waiting="no_finished_release")
  assert status["available"] is False
  # Origin was asked before anything of the release was fetched.
  assert not pu._rev(platform, pu._STABLE_BRANCH_REF)
  assert "stable" not in _refs(platform)


@pytest.mark.parametrize("lacking", ["the stable branch", "the tag"])
def test_an_origin_that_lacks_the_release_waits_instead_of_failing_every_check(
  clone_env, published, lacking,
):
  """A mirror that has not caught up, or a fork without releases: the release
  GitHub published cannot be delivered by this origin yet."""
  origin, platform = clone_env
  shipped = _advance_origin(origin, edits={"release.txt": "shipped\n"})
  if lacking == "the tag":
    commit = _release_on_stable(origin, None)
  else:
    commit = shipped
    _git(origin, "update-ref", "refs/tags/v1.0.0", shipped)
  published["release"] = FinishedRelease("v1.0.0", commit, DIGEST)
  _follow_stable()

  status = pu.check_for_updates(platform)

  assert status["release_channel"] == _channel("stable", waiting="no_finished_release")
  assert status["available"] is False
  assert "stable" not in _refs(platform)

  # Once origin carries the release, the next check follows it.
  _git(origin, "update-ref", "-d", "refs/tags/v1.0.0", check=False)
  release = _release_on_stable(origin, "v1.0.0")
  published["release"] = FinishedRelease("v1.0.0", release, DIGEST)

  assert pu.check_for_updates(platform)["checked_target_sha"] == release


def test_an_annotated_release_tag_is_followed_by_its_commit(clone_env, published):
  origin, platform = clone_env
  _advance_origin(origin, edits={"release.txt": "shipped\n"})
  release = _release_on_stable(origin, "v1.0.0", annotated=True)
  published["release"] = FinishedRelease("v1.0.0", release, DIGEST)
  _follow_stable()

  status = pu.check_for_updates(platform)

  assert status["checked_target_sha"] == release
  assert status["release_channel"] == _channel("stable", "v1.0.0")


def test_installed_code_the_stable_release_lacks_waits_instead_of_downgrading(
  clone_env, published,
):
  origin, platform = clone_env
  _advance_origin(origin, edits={"release.txt": "shipped\n"})
  older = _release_on_stable(origin, "v1.0.0")
  published["release"] = FinishedRelease("v1.0.0", older, DIGEST)
  ahead = _advance_origin(origin, edits={"release.txt": "ahead of stable\n"})
  assert pu.reconcile_clone(platform).status == "updated"  # installed from main
  _follow_stable()

  status = pu.check_for_updates(platform)
  preview = pu.platform_update_preview(platform)

  # The newest release is named even though it is not followed.
  assert status["release_channel"] == _channel(
    "stable", "v1.0.0", "installed_not_in_release",
  )
  assert status["available"] is preview["available"] is False
  assert status["checked_target_sha"] == ahead
  assert _served_sha(platform) == pu.recorded_upstream_sha(platform) == ahead
  assert pu.applied_release_sha(platform) == ahead

  carrying = _release_on_stable(origin, "v1.1.0")  # merges the installed commit
  published["release"] = FinishedRelease("v1.1.0", carrying, DIGEST)

  offered = pu.check_for_updates(platform)

  assert offered["state"] == "available"
  assert offered["checked_target_sha"] == carrying
  assert offered["release_channel"]["waiting"] is None


def test_a_failed_release_lookup_is_a_failed_check_not_no_update(
  clone_env, published, monkeypatch,
):
  origin, platform = clone_env
  _follow_stable()
  _advance_origin(origin, edits={"release.txt": "newer main\n"})
  refs = _refs(platform)

  def unreachable():
    raise platform_channel.ReleaseLookupError("offline")

  monkeypatch.setattr(platform_channel, "latest_finished_release", unreachable)

  with pytest.raises(pu.PlatformUpdateError, match="platform_fetch_failed"):
    pu.check_for_updates(platform)

  assert _refs(platform) == refs  # asked first: not even main was fetched


def test_an_origin_that_cannot_be_asked_fails_the_check_and_keeps_the_followed_release(
  clone_env, published, tmp_path,
):
  origin, platform = clone_env
  _advance_origin(origin, edits={"release.txt": "shipped\n"})
  release = _release_on_stable(origin, "v1.0.0")
  published["release"] = FinishedRelease("v1.0.0", release, DIGEST)
  _follow_stable()
  assert pu.check_for_updates(platform)["checked_target_sha"] == release
  refs = _refs(platform)
  _git(platform, "remote", "set-url", "origin", str(tmp_path / "unreachable.git"))

  with pytest.raises(pu.PlatformUpdateError, match="platform_fetch_failed"):
    pu.check_for_updates(platform)

  assert _refs(platform) == refs
  assert pu.platform_status(platform)["checked_target_sha"] == release


def test_a_withdrawal_that_cannot_be_recorded_fails_the_check_and_changes_nothing(
  clone_env, published,
):
  origin, platform = clone_env
  _advance_origin(origin, edits={"release.txt": "shipped\n"})
  release = _release_on_stable(origin, "v1.0.0")
  published["release"] = FinishedRelease("v1.0.0", release, DIGEST)
  _follow_stable()
  assert pu.check_for_updates(platform)["release_channel"] == _channel("stable", "v1.0.0")
  refs = _refs(platform)
  published["release"] = None  # withdrawn
  lock = platform / ".git" / "refs" / "mobius" / "stable-release.lock"
  lock.write_text("")  # what a concurrent writer of that ref leaves while it works

  with pytest.raises(pu.PlatformUpdateError, match="release_record_failed"):
    pu.check_for_updates(platform)

  # One decision: the release and its version are both still the old ones, so
  # status and a plan validated now agree with each other.
  assert _refs(platform) == refs
  assert pu.platform_status(platform)["release_channel"] == _channel("stable", "v1.0.0")

  lock.unlink()
  withdrawn = pu.check_for_updates(platform)

  assert withdrawn["release_channel"] == _channel("stable", waiting="no_finished_release")
  assert withdrawn["available"] is False


def test_a_digest_refresh_that_cannot_be_recorded_keeps_the_earlier_usable_record(
  clone_env, published,
):
  origin, platform = clone_env
  _advance_origin(origin, edits={"release.txt": "shipped\n"})
  release = _release_on_stable(origin, "v1.0.0")
  published["release"] = FinishedRelease("v1.0.0", release, DIGEST)
  _follow_stable()
  pu.check_for_updates(platform)
  refs = _refs(platform)
  # The same commit published again as another image, while its ref is locked.
  published["release"] = FinishedRelease("v1.0.0", release, "sha256:" + "3" * 64)
  lock = platform / ".git" / "refs" / "mobius" / "stable-release.lock"
  lock.write_text("")

  with pytest.raises(pu.PlatformUpdateError, match="release_record_failed"):
    pu.check_for_updates(platform)

  assert _refs(platform) == refs  # one decision: nothing half-written
  assert pu.release_image_digest(release, platform) == DIGEST
  assert pu.platform_status(platform)["release_channel"]["waiting"] is None


def test_a_stable_fetch_that_cannot_complete_moves_no_ref(clone_env, published):
  origin, platform = clone_env
  _advance_origin(origin, edits={"release.txt": "shipped\n"})
  first = _release_on_stable(origin, "v1.0.0")
  published["release"] = FinishedRelease("v1.0.0", first, DIGEST)
  _follow_stable()
  pu.check_for_updates(platform)
  refs = _refs(platform)
  _advance_origin(origin, edits={"release.txt": "the next release\n"})
  following = _release_on_stable(origin, "v1.1.0")
  published["release"] = FinishedRelease("v1.1.0", following, DIGEST)
  # The new version's destination is locked; origin/main and origin/stable
  # would otherwise advance before that ref fails.
  (platform / ".git" / "refs" / "mobius" / "stable-version" / "v1.1.0.lock").write_text("")

  with pytest.raises(pu.PlatformUpdateError, match="platform_fetch_failed"):
    pu.check_for_updates(platform)

  assert _refs(platform) == refs


@pytest.fixture
def host_helper(tmp_path, monkeypatch):
  """A host replacement helper's control folder, idle, as install-rebuild-helper
  leaves it. ``deployment_control`` reads it under the data directory."""
  from app import deployment_control

  control = tmp_path / "mobius-rebuild"
  (control / "inbox").mkdir(parents=True)
  monkeypatch.setattr(deployment_control, "_control_dir", lambda: control)

  def status(state: str) -> None:
    (control / "status.json").write_text(json.dumps({"state": state}))

  status("idle")
  return SimpleNamespace(inbox=control / "inbox", status=status, control=control)


def test_a_channel_switch_is_allowed_while_the_host_helper_is_idle(
  clone_env, published, host_helper,
):
  _origin, platform = clone_env

  pu.set_release_channel(platform_channel.STABLE, platform)

  assert platform_channel.read_channel() == platform_channel.STABLE


@pytest.mark.parametrize("held", ["queued_request", "running", "needs_recovery", "unreadable"])
def test_a_channel_switch_is_refused_while_a_container_replacement_is_open(
  clone_env, published, host_helper, held,
):
  """The container-only bridge writes a Main request and no update record,
  so only the host helper's inbox and status show it."""
  _origin, platform = clone_env
  if held == "queued_request":
    (host_helper.inbox / "request.json").write_text(
      json.dumps({"version": 1, "expected_sha": "a" * 40}),
    )
  elif held == "unreadable":
    (host_helper.control / "status.json").write_text("{")
  else:
    host_helper.status("replacing" if held == "running" else "needs_recovery")

  with pytest.raises(pu.PlatformUpdateError, match="channel_switch_replacement_in_progress"):
    pu.set_release_channel(platform_channel.STABLE, platform)

  assert not platform_channel.STATE_PATH.exists()


def _rolled_back_on_main(origin, platform):
  """Main's Apply rolled back: the flag names a main commit that never landed."""
  failed = _advance_origin(origin, edits={"release.txt": "a release that failed\n"})
  pu._write_rolled_back_flag(failed, "import probe failed")
  return failed


def test_an_old_rollback_is_not_repair_for_a_channel_with_no_finished_release(
  clone_env, published,
):
  origin, platform = clone_env
  _rolled_back_on_main(origin, platform)
  published["release"] = None
  assert pu.check_for_updates(platform)["state"] == "rolled_back"  # Main: as before

  pu.platform_channel.write_channel(platform_channel.STABLE)
  status = pu.check_for_updates(platform)
  preview = pu.platform_update_preview(platform)

  assert status["release_channel"] == _channel("stable", waiting="no_finished_release")
  assert status["state"] == "up_to_date"
  assert status["available"] is preview["available"] is False
  # The history stays for the owner and for a return to Main.
  assert status["rollback_target_sha"] is None
  assert pu.ROLLED_BACK_FLAG.exists()


def test_an_old_rollback_is_repair_only_when_the_followed_release_carries_it(
  clone_env, published,
):
  origin, platform = clone_env
  _advance_origin(origin, edits={"release.txt": "shipped\n"})
  older = _release_on_stable(origin, "v1.0.0")
  published["release"] = FinishedRelease("v1.0.0", older, DIGEST)
  failed = _rolled_back_on_main(origin, platform)
  _follow_stable()

  assert pu.check_for_updates(platform)["state"] == "available"  # v1.0.0 lacks it

  published["release"] = FinishedRelease("v1.1.0", _release_on_stable(origin, "v1.1.0"), DIGEST)
  carried = pu.check_for_updates(platform)

  assert carried["state"] == "rolled_back"
  assert carried["available"] is True
  assert carried["rollback_target_sha"] == failed


def test_stable_carries_the_digest_its_release_proved_into_status_and_the_plan(
  clone_env, published,
):
  origin, platform = clone_env
  _advance_origin(origin, edits={"release.txt": "shipped\n"})
  release = _release_on_stable(origin, "v1.0.0")
  published["release"] = FinishedRelease("v1.0.0", release, DIGEST)
  _follow_stable()

  pu.check_for_updates(platform)
  preview = pu.platform_update_preview(platform)

  assert pu.release_image_digest(release, platform) == DIGEST
  assert preview["image_digest"] == DIGEST
  assert preview["plan_id"] == pu._update_plan_id(
    preview["current_sha"], release, DIGEST, evidence=pu._plan_evidence(platform),
  )
  # The plan is for that image: without it, or with another, nothing applies.
  for wrong in (None, "sha256:" + "2" * 64):
    with pytest.raises(pu.PlatformUpdateError, match="update_plan_invalid"):
      pu.reviewed_container_rebuild_plan(
        plan_id=pu._update_plan_id(
          preview["current_sha"], release, wrong, evidence=pu._plan_evidence(platform),
        ),
        current_sha=preview["current_sha"], target_sha=release, image_digest=wrong,
      )
  # Main has no proven image.
  pu.set_release_channel(platform_channel.MAIN, platform)
  assert pu.release_image_digest(release, platform) is None
  assert pu.platform_update_preview(platform)["image_digest"] is None


def test_finishing_a_release_by_its_commit_names_the_same_image_as_review(
  clone_env, published,
):
  """The scheduled run and Finish rebuild their preview from the prepared
  release's commit alone; they must still get the image Review offered."""
  origin, platform = clone_env
  _advance_origin(origin, edits={"release.txt": "shipped\n"})
  release = _release_on_stable(origin, "v1.0.0")
  published["release"] = FinishedRelease("v1.0.0", release, DIGEST)
  _follow_stable()
  pu.check_for_updates(platform)

  by_commit = pu.platform_update_preview(platform, target_sha=release)

  assert by_commit["image_digest"] == pu.platform_update_preview(platform)["image_digest"] == DIGEST
  record = pu.prepare_reviewed_update(**_reviewed_plan(by_commit), repo=platform)
  assert record["image_digest"] == DIGEST


def _prepared_stable_image_update(origin, platform, published):
  """A Stable release that needs a new image, reviewed and prepared."""
  _advance_origin(origin, edits={
    "backend/requirements.lock": "new-package==1\n",
    "backend/app/uses_new_package.py": "import new_package\n",
  })
  release = _release_on_stable(origin, "v1.0.0")
  published["release"] = FinishedRelease("v1.0.0", release, DIGEST)
  _follow_stable()
  pu.check_for_updates(platform)
  record = pu.prepare_reviewed_update(
    **_reviewed_plan(pu.platform_update_preview(platform)), repo=platform,
  )
  assert record["requires_image"] and record["image_digest"] == DIGEST
  return release, record


def test_a_host_replacement_is_published_under_the_lock_a_check_holds(
  clone_env, published,
):
  origin, platform = clone_env
  release, _record = _prepared_stable_image_update(origin, platform, published)
  operation = {"controller": "host", "id": "a" * 32}
  published_under_lock = []

  def publish():
    with pytest.raises(pu.PlatformUpdateError, match="platform_update_in_progress"):
      with pu._reconcile_flock(blocking=False):  # a check could not run here
        pass
    published_under_lock.append(pu.read_prepared_update()["operation"])

  pu.bind_update_operation(
    release, operation, repo=platform, require_followed_release=True,
    image_digest=DIGEST, publish=publish,
  )

  assert published_under_lock == [operation]
  assert pu.read_prepared_update()["operation"] == operation


def test_a_release_a_check_withdrew_is_never_published_to_the_host(
  clone_env, published,
):
  origin, platform = clone_env
  release, _record = _prepared_stable_image_update(origin, platform, published)
  published["release"] = None  # withdrawn
  assert pu.check_for_updates(platform)["release_channel"]["waiting"] == "no_finished_release"
  requested = []

  with pytest.raises(pu.PlatformUpdateError, match="update_plan_stale"):
    pu.bind_update_operation(
      release, {"controller": "host", "id": "a" * 32}, repo=platform,
      require_followed_release=True, image_digest=DIGEST,
      publish=lambda: requested.append("request"),
    )

  assert requested == []
  assert pu.read_prepared_update()["operation"] is None


def test_a_release_whose_image_was_replaced_is_never_published_to_the_host(
  clone_env, published,
):
  origin, platform = clone_env
  release, _record = _prepared_stable_image_update(origin, platform, published)
  published["release"] = FinishedRelease("v1.0.0", release, "sha256:" + "3" * 64)
  pu.check_for_updates(platform)

  with pytest.raises(pu.PlatformUpdateError, match="update_plan_stale"):
    pu.bind_update_operation(
      release, {"controller": "host", "id": "a" * 32}, repo=platform,
      require_followed_release=True, image_digest=DIGEST,
      publish=lambda: pytest.fail("published"),
    )


def test_a_preparation_made_again_is_never_admitted_with_the_digest_read_before_it(
  clone_env, published,
):
  """Finish reads its digest, waits for the host, and meanwhile the owner cancels
  and the same commit is prepared again after a check recorded another image.
  The request must carry the image the current preparation and the followed
  release name, never the one read earlier."""
  origin, platform = clone_env
  release, _record = _prepared_stable_image_update(origin, platform, published)
  read_earlier = DIGEST
  pu.cancel_unfinished_update(platform)
  rebuilt = "sha256:" + "3" * 64
  published["release"] = FinishedRelease("v1.0.0", release, rebuilt)
  pu.check_for_updates(platform)
  prepared_again = pu.prepare_reviewed_update(
    **_reviewed_plan(pu.platform_update_preview(platform)), repo=platform,
  )
  assert prepared_again["image_digest"] == rebuilt
  operation = {"controller": "host", "id": "a" * 32}

  with pytest.raises(pu.PlatformUpdateError, match="update_plan_stale"):
    pu.bind_update_operation(
      release, operation, repo=platform, require_followed_release=True,
      image_digest=read_earlier, publish=lambda: pytest.fail("published"),
    )
  assert pu.read_prepared_update()["operation"] is None

  requested = []
  pu.bind_update_operation(  # the digest it was prepared and is followed with
    release, operation, repo=platform, require_followed_release=True,
    image_digest=rebuilt, publish=lambda: requested.append(rebuilt),
  )
  assert requested == [rebuilt]


def test_a_request_that_cannot_be_published_leaves_the_update_unbound(
  clone_env, published,
):
  origin, platform = clone_env
  release, record = _prepared_stable_image_update(origin, platform, published)

  def refused():
    raise OSError("the inbox is gone")

  with pytest.raises(OSError):
    pu.bind_update_operation(
      release, {"controller": "host", "id": "a" * 32}, repo=platform,
      require_followed_release=True, image_digest=DIGEST, publish=refused,
    )

  assert pu.read_prepared_update() == record


def test_a_release_whose_image_is_not_recorded_is_not_offered(clone_env, published):
  origin, platform = clone_env
  _advance_origin(origin, edits={"release.txt": "shipped\n"})
  release = _release_on_stable(origin, "v1.0.0")
  published["release"] = FinishedRelease("v1.0.0", release, DIGEST)
  _follow_stable()
  pu.check_for_updates(platform)
  _git(platform, "update-ref", "-d", pu._STABLE_IMAGE_PREFIX + DIGEST.removeprefix("sha256:"))

  status = pu.platform_status(platform)

  assert status["release_channel"]["waiting"] == "release_image_unknown"
  assert status["available"] is False


def test_a_new_digest_for_the_followed_release_replaces_the_old_one(clone_env, published):
  origin, platform = clone_env
  _advance_origin(origin, edits={"release.txt": "shipped\n"})
  release = _release_on_stable(origin, "v1.0.0")
  _follow_stable()
  rebuilt = "sha256:" + "3" * 64
  for digest in (DIGEST, rebuilt):
    published["release"] = FinishedRelease("v1.0.0", release, digest)
    pu.check_for_updates(platform)

    assert pu.release_image_digest(release, platform) == digest
    assert _git(
      platform, "for-each-ref", "--format=%(refname)", pu._STABLE_IMAGE_PREFIX,
    ).stdout.split() == [pu._STABLE_IMAGE_PREFIX + digest.removeprefix("sha256:")]


def test_a_waiting_check_leaves_the_installed_release_marker_where_it_was(
  clone_env, published,
):
  """While it waits, the channel compares the checkout with what is installed.
  That is no release the check reconciled, so it records none."""
  origin, platform = clone_env
  marker = pu.recorded_upstream_sha(platform)
  newer = _advance_origin(origin, edits={"release.txt": "merged by hand\n"})
  assert pu._fetch(platform)
  _git(platform, "merge", "-q", "--ff-only", newer)
  published["release"] = None
  _follow_stable()

  status = pu.check_for_updates(platform)

  assert status["release_channel"]["waiting"] == "no_finished_release"
  assert status["checked_target_sha"] == newer
  assert pu.recorded_upstream_sha(platform) == marker


def test_a_scheduled_run_on_a_waiting_stable_channel_finds_no_update(
  clone_env, published, monkeypatch,
):
  origin, platform = clone_env
  _advance_origin(origin, edits={"release.txt": "main only\n"})
  published["release"] = None
  _follow_stable()
  # The runner's own calls, pointed at this test's clone.
  check, preview = pu.check_for_updates, pu.platform_update_preview
  monkeypatch.setattr(
    runner.platform_update, "check_for_updates",
    lambda **kwargs: check(platform, **kwargs),
  )
  monkeypatch.setattr(
    runner.platform_update, "platform_update_preview",
    lambda **kwargs: preview(platform, **kwargs),
  )

  result = asyncio.run(runner.run_update(None, AutoUpdateSchedule()))

  assert result.outcome == "no_update"
  assert result.pending is None


# ── what was reviewed is what is applied ──────────────────────────────────

async def _refused_with_the_checkout_untouched(platform, plan: dict) -> None:
  """Prepare and Apply both refuse ``plan``, and nothing of the owner's moved."""
  before = _checkout_state(platform)
  record = platform_channel.STATE_PATH.read_text()

  with pytest.raises(pu.PlatformUpdateError, match="^update_plan_invalid$"):
    pu.prepare_reviewed_update(**plan, repo=platform)
  with pytest.raises(pu.PlatformUpdateError, match="^update_plan_invalid$"):
    await pu.apply_platform_update(SimpleNamespace(), **plan, repo=platform)

  assert _checkout_state(platform) == before
  assert before["flags"] == [False, False, False]
  assert platform_channel.STATE_PATH.read_text() == record
  assert pu.read_prepared_update() is None


@pytest.mark.asyncio
@pytest.mark.parametrize("reviewed_on, switched_to", [
  (platform_channel.STABLE, platform_channel.MAIN),
  (platform_channel.MAIN, platform_channel.STABLE),
])
async def test_a_plan_reviewed_on_one_channel_cannot_be_applied_on_the_other(
  clone_env, published, reviewed_on, switched_to,
):
  origin, platform = clone_env
  _advance_origin(origin, edits={"release.txt": "shipped\n"})
  published["release"] = FinishedRelease("v1.0.0", _release_on_stable(origin, "v1.0.0"), DIGEST)
  _advance_origin(origin, edits={"release.txt": "not released yet\n"})
  platform_channel.write_channel(reviewed_on)
  pu.check_for_updates(platform)
  reviewed = pu.platform_update_preview(platform)
  assert reviewed["available"] and reviewed["plan_id"]

  pu.set_release_channel(switched_to, platform)  # a reviewed plan is no update in progress

  await _refused_with_the_checkout_untouched(platform, _reviewed_plan(reviewed))
  assert pu.platform_update_preview(platform)["plan_id"] != reviewed["plan_id"]


@pytest.mark.asyncio
@pytest.mark.parametrize("moved", ["a newer release", "withdrawn"])
async def test_a_followed_release_that_moves_after_review_makes_the_plan_stale(
  clone_env, published, moved,
):
  """The stable branch does not move here, only which release is finished:
  the next one was already merged and tagged when the plan was reviewed."""
  origin, platform = clone_env
  _advance_origin(origin, edits={"release.txt": "shipped\n"})
  finished = _release_on_stable(origin, "v1.0.0")
  _advance_origin(origin, edits={"release.txt": "the next release\n"})
  following = _release_on_stable(origin, "v1.1.0")  # still a draft
  published["release"] = FinishedRelease("v1.0.0", finished, DIGEST)
  _follow_stable()
  pu.check_for_updates(platform)
  reviewed = pu.platform_update_preview(platform)
  assert reviewed["target_sha"] == finished
  stable = pu._rev(platform, pu._STABLE_BRANCH_REF)

  published["release"] = (
    None if moved == "withdrawn" else FinishedRelease("v1.1.0", following, DIGEST)
  )
  pu.check_for_updates(platform)  # a scheduled check between Review and Apply

  assert pu._rev(platform, pu._STABLE_BRANCH_REF) == stable == following
  await _refused_with_the_checkout_untouched(platform, _reviewed_plan(reviewed))
  fresh = pu.platform_update_preview(platform)
  if moved == "withdrawn":
    assert fresh["available"] is False
    return
  assert fresh["target_sha"] == following
  record = pu.prepare_reviewed_update(**_reviewed_plan(fresh), repo=platform)
  assert record["state"] == "prepared" and record["target"] == following


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["prepare", "apply"])
async def test_a_reviewed_stable_update_reaches_no_network(
  clone_env, published, monkeypatch, operation,
):
  """A check and a review do all the fetching; what follows a validated plan
  only reads the clone."""
  origin, platform = clone_env
  _advance_origin(origin, edits={"release.txt": "shipped\n"})
  release = _release_on_stable(origin, "v1.0.0")
  published["release"] = FinishedRelease("v1.0.0", release, DIGEST)
  _follow_stable()
  pu.check_for_updates(platform)
  plan = _reviewed_plan(pu.platform_update_preview(platform))
  network, run_git = [], pu._git

  def git(*args, **kwargs):
    if args[0] in {"fetch", "ls-remote", "pull", "clone"}:
      network.append(args)
    return run_git(*args, **kwargs)

  monkeypatch.setattr(pu, "_git", git)
  monkeypatch.setattr(
    platform_channel, "latest_finished_release", lambda: network.append("release file"),
  )

  if operation == "prepare":
    assert pu.prepare_reviewed_update(**plan, repo=platform)["state"] == "prepared"
  else:
    await pu.apply_platform_update(SimpleNamespace(), **plan, repo=platform)
    assert _served_sha(platform) == release

  assert network == []


def test_main_binds_a_plan_to_exactly_what_it_did_before_channels(
  clone_env, published,
):
  _origin, platform = clone_env
  overlay = app_git.overlay_evidence_fingerprint(platform)

  assert pu._plan_evidence(platform) == overlay  # no record
  platform_channel.write_channel(platform_channel.MAIN)
  assert pu._plan_evidence(platform) == overlay
  _follow_stable()
  assert pu._plan_evidence(platform) not in ("", overlay)


def test_the_status_summary_is_recomputed_when_the_channel_changes(
  clone_env, published, monkeypatch,
):
  _origin, platform = clone_env
  computed, compute = [], pu._compute_overlay_summary

  def counting(*args):
    computed.append(args)
    return compute(*args)

  monkeypatch.setattr(pu, "_compute_overlay_summary", counting)
  pu._overlay_summary_cache.clear()
  pu.platform_status(platform)
  pu.platform_status(platform)
  assert len(computed) == 1

  # Nothing in the clone moved: the same tip, release and target.
  pu.set_release_channel(platform_channel.STABLE, platform)
  pu.platform_status(platform)

  assert len(computed) == 2 and computed[0] == computed[1]


# ── a shallow install, as an image seeds one ──────────────────────────────

def _shallow_install_following_stable(tmp_path: Path, origin: Path, published) -> tuple[Path, str]:
  """A one-commit-deep install on the Stable channel, one release behind.
  Returns the install and the release origin published."""
  installed = _advance_origin(origin, edits={"backend/app/installed.py": "INSTALLED = 1\n"})
  platform = tmp_path / "shallow"
  _git(tmp_path, "clone", "-q", "--depth", "1", f"file://{origin}", str(platform))
  _git(platform, "branch", "-f", "upstream", "HEAD")
  _write_frontend_build(platform)
  _advance_origin(origin, edits={"release.txt": "shipped\n"})
  release = _release_on_stable(origin, "v1.0.0")
  published["release"] = FinishedRelease("v1.0.0", release, DIGEST)
  _follow_stable()
  assert pu._is_shallow(platform)
  assert app_git._shallow_boundary_commits(platform) == [installed]
  return platform, release


@pytest.mark.asyncio
async def test_a_stable_review_completes_shallow_history_so_apply_is_not_refused(
  clone_env, published, tmp_path,
):
  """With local work the update is a merge, which Apply deepens for. On this
  channel the clone knows stable, so that deepening would make the plan stale:
  the review does it first and binds the plan to the completed history."""
  origin, _platform = clone_env
  platform, release = _shallow_install_following_stable(tmp_path, origin, published)
  _local_commit(platform, edits={"backend/app/local.py": "LOCAL = 1\n"})
  pu.check_for_updates(platform)
  assert pu._is_shallow(platform)  # a check learns the release; it does not deepen

  reviewed = pu.platform_update_preview(platform)

  assert reviewed["target_sha"] == release and not pu._is_shallow(platform)
  await pu.apply_platform_update(
    SimpleNamespace(), **_reviewed_plan(reviewed), repo=platform,
  )
  assert pu._is_ancestor(platform, release, "main")
  assert (platform / "backend/app/local.py").read_text() == "LOCAL = 1\n"


@pytest.mark.asyncio
async def test_a_clean_stable_fast_forward_on_a_shallow_install_is_not_deepened(
  clone_env, published, tmp_path, monkeypatch,
):
  origin, _platform = clone_env
  platform, release = _shallow_install_following_stable(tmp_path, origin, published)

  def fail_unshallow(_repo):
    raise AssertionError("a provable fast-forward must not fetch full history")

  monkeypatch.setattr(pu, "_fetch_unshallow", fail_unshallow)
  pu.check_for_updates(platform)
  reviewed = pu.platform_update_preview(platform)

  await pu.apply_platform_update(
    SimpleNamespace(), **_reviewed_plan(reviewed), repo=platform,
  )

  assert _served_sha(platform) == release and pu._is_shallow(platform)


def test_a_stable_review_whose_deepening_fails_shows_the_history_it_has(
  clone_env, published, tmp_path, monkeypatch,
):
  origin, _platform = clone_env
  platform, release = _shallow_install_following_stable(tmp_path, origin, published)
  _local_commit(platform, edits={"backend/app/local.py": "LOCAL = 1\n"})
  pu.check_for_updates(platform)
  attempts = []
  monkeypatch.setattr(pu, "_fetch_unshallow", attempts.append)  # offline

  reviewed = pu.platform_update_preview(platform)

  assert attempts == [platform] and pu._is_shallow(platform)
  assert reviewed["target_sha"] == release and reviewed["plan_id"]


@pytest.mark.asyncio
@pytest.mark.parametrize("hosted", [False, True])
async def test_an_install_made_from_a_stable_release_can_switch_to_latest_and_back(
  clone_env, published, tmp_path, monkeypatch, hosted,
):
  """The release is a merge commit that main does not contain, so a one-commit
  clone of it shares no visible history with main."""
  origin, _platform = clone_env
  _advance_origin(origin, edits={"release.txt": "v1\n"})
  release = _release_on_stable(origin, "v1.0.0")
  published["release"] = FinishedRelease("v1.0.0", release, DIGEST)
  platform = tmp_path / "from-stable"
  _git(tmp_path, "clone", "-q", "--depth", "1", "--branch", "v1.0.0", f"file://{origin}", str(platform))
  _git(platform, "checkout", "-q", "-B", "main")
  _git(platform, "branch", "-f", "upstream", "HEAD")
  _write_frontend_build(platform)
  newest = _advance_origin(origin, edits={"release.txt": "v1\nand newer\n"})
  if hosted:
    monkeypatch.setattr(pu.platform_activation, "deployment_kind", lambda: "railway")
  _follow_stable()
  assert pu.check_for_updates(platform)["available"] is False

  pu.set_release_channel(platform_channel.MAIN, platform)
  # The account service names the exact commit on a hosted instance.
  target = {"target_sha": newest} if hosted else {}
  assert pu.check_for_updates(platform, **target)["available"] is True
  assert pu._is_shallow(platform)
  reviewed = pu.platform_update_preview(platform, **target)

  assert (reviewed["target_sha"], reviewed["conflict_paths"]) == (newest, [])
  assert [entry["path"] for entry in reviewed["files"]] == ["release.txt"]
  await pu.apply_platform_update(SimpleNamespace(), **_reviewed_plan(reviewed), repo=platform)
  assert pu._is_ancestor(platform, newest, "main")

  # Back on Stable it is newer than the release, so it waits and never moves back.
  pu.set_release_channel(platform_channel.STABLE, platform)
  assert pu.check_for_updates(platform)["available"] is False
  assert pu.release_baseline(platform).waiting == "installed_not_in_release"


def test_a_main_review_that_sees_the_common_history_never_deepens(
  clone_env, published, tmp_path, monkeypatch,
):
  """On Main a review reads the clone as it is, as before channels."""
  origin, _platform = clone_env
  platform, _release = _shallow_install_following_stable(tmp_path, origin, published)
  _local_commit(platform, edits={"backend/app/local.py": "LOCAL = 1\n"})
  pu.check_for_updates(platform)
  pu.set_release_channel(platform_channel.MAIN, platform)
  monkeypatch.setattr(pu, "_fetch_unshallow", lambda repo: pytest.fail("a Main review fetched"))

  assert pu.platform_update_preview(platform)["available"]


# ── choosing a channel ────────────────────────────────────────────────────

def test_choosing_a_channel_writes_only_the_record(clone_env, published, monkeypatch):
  origin, platform = clone_env
  _advance_origin(origin, edits={"release.txt": "newer\n"})
  refs, served = _refs(platform), _served_sha(platform)
  monkeypatch.setattr(pu, "_fetch", lambda *_args: pytest.fail("a switch fetched"))

  pu.set_release_channel(platform_channel.STABLE, platform)

  assert json.loads(platform_channel.STATE_PATH.read_text()) == {"channel": "stable"}
  assert _refs(platform) == refs
  assert _served_sha(platform) == served
  assert _git(platform, "status", "--porcelain").stdout == ""
  # Nothing was looked up either: the new channel waits for its first check.
  status = pu.platform_status(platform)
  assert status["available"] is False
  assert status["release_channel"] == _channel("stable", waiting="no_finished_release")


def _parked_conflict(platform, monkeypatch):
  pu.CONFLICT_FLAG.write_text("a" * 40 + "\n")


def _prepared_update(platform, monkeypatch):
  monkeypatch.setattr(pu, "unfinished_update", lambda repo: {
    "target_sha": "a" * 40, "stage": "finish", "action": "restart", "cancellable": True,
  })


def _scheduled_run_waiting(platform, monkeypatch):
  def wait_for_restart(state: dict) -> None:
    state["pending"] = platform_auto_update.pending_step("restart", "a" * 40)

  platform_auto_update.update_state(wait_for_restart)


@pytest.mark.parametrize("in_progress", [
  _parked_conflict, _prepared_update, _scheduled_run_waiting,
])
def test_a_channel_switch_is_refused_while_an_update_is_in_progress(
  clone_env, published, monkeypatch, in_progress,
):
  _origin, platform = clone_env
  in_progress(platform, monkeypatch)

  with pytest.raises(pu.PlatformUpdateError, match="channel_switch_update_in_progress"):
    pu.set_release_channel(platform_channel.STABLE, platform)

  assert not platform_channel.STATE_PATH.exists()
  assert platform_channel.read_channel() == platform_channel.MAIN

  # A choice already recorded is kept as it is, too.
  _follow_stable()
  with pytest.raises(pu.PlatformUpdateError, match="channel_switch_update_in_progress"):
    pu.set_release_channel(platform_channel.MAIN, platform)
  assert json.loads(platform_channel.STATE_PATH.read_text()) == {"channel": "stable"}


def test_a_channel_switch_is_refused_while_the_updater_is_at_work(
  clone_env, published,
):
  _origin, platform = clone_env

  with pu._reconcile_flock():  # what a check, a review and an Apply hold
    with pytest.raises(pu.PlatformUpdateError, match="^channel_switch_busy$"):
      pu.set_release_channel(platform_channel.STABLE, platform)

  assert not platform_channel.STATE_PATH.exists()


def test_a_hosted_owner_can_choose_stable_and_is_offered_its_proven_image(
  clone_env, published, monkeypatch,
):
  """The account service names main's newest image only. A hosted instance on
  Stable reads the published release file, like every other install."""
  origin, platform = clone_env
  monkeypatch.setattr(pu.platform_activation, "deployment_kind", lambda: "railway")
  assert pu.account_service_names_release()
  _advance_origin(origin, edits={"release.txt": "new in v1.0.0\n"})
  release = _release_on_stable(origin, "v1.0.0")
  published["release"] = FinishedRelease("v1.0.0", release, DIGEST)

  pu.set_release_channel(platform_channel.STABLE, platform)

  assert not pu.account_service_names_release()
  assert pu.check_for_updates(platform)["checked_target_sha"] == release
  preview = pu.platform_update_preview(platform)
  assert (preview["available"], preview["target_sha"], preview["image_digest"]) == (
    True, release, DIGEST,
  )
  pu.set_release_channel(platform_channel.MAIN, platform)
  assert pu.account_service_names_release()


@pytest.mark.parametrize("switch_during", ["lookup", "check", None])
def test_switching_to_stable_during_a_hosted_scheduled_update_installs_nothing(
  clone_env, published, monkeypatch, switch_during,
):
  """The account service named main's image for a channel the owner has left."""
  origin, platform = clone_env
  monkeypatch.setattr(pu.platform_activation, "deployment_kind", lambda: "railway")
  _advance_origin(origin, edits={"release.txt": "v1\n"})
  release = _release_on_stable(origin, "v1.0.0")
  published["release"] = FinishedRelease("v1.0.0", release, DIGEST)
  newest = _advance_origin(origin, edits={"release.txt": "unreleased\n"})
  served = _served_sha(platform)

  def switch(moment):
    if moment == switch_during:
      pu.set_release_channel(platform_channel.STABLE, platform)

  async def newest_main_image():
    switch("lookup")
    return {"build_sha": newest, "image_digest": "sha256:" + "9" * 64}

  check, preview, apply = pu.check_for_updates, pu.platform_update_preview, pu.apply_platform_update

  def checked(**kwargs):
    status = check(platform, **kwargs)
    switch("check")
    return status

  monkeypatch.setattr(runner.deployment_control, "latest_official_release", newest_main_image)
  monkeypatch.setattr(pu, "check_for_updates", checked)
  monkeypatch.setattr(pu, "platform_update_preview", lambda **kwargs: preview(platform, **kwargs))
  monkeypatch.setattr(pu, "apply_platform_update", lambda db, **plan: apply(db, repo=platform, **plan))

  result = asyncio.run(runner.run_update(
    lambda: contextlib.nullcontext(SimpleNamespace()), AutoUpdateSchedule(enabled=True),
  ))

  if switch_during:
    assert (result.outcome, result.detail) == ("failed", "update_plan_invalid")
    assert _served_sha(platform) == served
  else:
    assert result.outcome != "failed"
    assert _served_sha(platform) == newest


def test_a_hosted_choice_that_cannot_be_read_is_not_taken_for_main(
  clone_env, published, monkeypatch,
):
  _origin, platform = clone_env
  monkeypatch.setattr(pu.platform_activation, "deployment_kind", lambda: "railway")
  platform_channel.STATE_PATH.write_text("not json")

  assert not pu.account_service_names_release()
  assert pu.check_for_updates(platform)["available"] is False


# ── the record ────────────────────────────────────────────────────────────

_UNREADABLE_RECORDS = ("not json", "[]", '{"channel": "beta"}', "{}")


def test_no_channel_record_is_main_and_an_unreadable_one_names_no_channel(tmp_path):
  path = tmp_path / "channel.json"
  assert platform_channel.read_channel(path) == "main"

  for unreadable in _UNREADABLE_RECORDS:
    path.write_text(unreadable)
    assert platform_channel.read_channel(path) is None


@pytest.mark.parametrize("unreadable", _UNREADABLE_RECORDS)
def test_an_unreadable_channel_record_waits_until_the_owner_chooses_again(
  clone_env, published, unreadable,
):
  """The owner may have chosen Stable: following main on a guess could move
  the instance onto code no release carries yet."""
  origin, platform = clone_env
  installed = _served_sha(platform)
  newest = _advance_origin(origin, edits={"release.txt": "newest main\n"})
  platform_channel.STATE_PATH.write_text(unreadable)

  status = pu.check_for_updates(platform)  # a release lookup would raise
  preview = pu.platform_update_preview(platform)

  assert status["release_channel"] == _channel(None, waiting="channel_record_unreadable")
  assert status["available"] is preview["available"] is False
  assert status["checked_target_sha"] == installed == _served_sha(platform)
  assert "stable" not in _refs(platform)

  pu.set_release_channel(platform_channel.MAIN, platform)

  repaired = pu.platform_status(platform)
  assert repaired["release_channel"] == _channel("main")
  assert repaired["state"] == "available" and repaired["checked_target_sha"] == newest


def test_the_channel_record_keeps_only_a_known_channel(tmp_path):
  path = tmp_path / "channel.json"

  platform_channel.write_channel("stable", path)

  assert platform_channel.read_channel(path) == "stable"
  assert json.loads(path.read_text()) == {"channel": "stable"}
  with pytest.raises(ValueError):
    platform_channel.write_channel("beta", path)
  assert platform_channel.read_channel(path) == "stable"


# ── the published release file ────────────────────────────────────────────

_RELEASE_FILE = {
  "version": "v1.2.3", "commit": "a" * 40,
  "image": "ghcr.io/mobius-os/mobius@sha256:" + "1" * 64,
}


def _github_answers(monkeypatch, status: int, body: bytes = b"") -> None:
  def urlopen(request, timeout):
    assert request.full_url == platform_channel.RELEASE_FILE_URL
    if status != 200:
      raise urllib.error.HTTPError(request.full_url, status, "", {}, io.BytesIO(body))
    return io.BytesIO(body)

  monkeypatch.setattr(platform_channel.urllib.request, "urlopen", urlopen)


def test_the_published_release_file_names_the_finished_release(monkeypatch):
  _github_answers(monkeypatch, 200, json.dumps(_RELEASE_FILE).encode())

  assert platform_channel.latest_finished_release() == FinishedRelease("v1.2.3", "a" * 40, DIGEST)


def test_no_published_release_is_no_finished_release(monkeypatch):
  _github_answers(monkeypatch, 404)

  assert platform_channel.latest_finished_release() is None


@pytest.mark.parametrize("record", [
  b"<html>not a release file</html>",
  b"[]",
  json.dumps({**_RELEASE_FILE, "notes": "x" * 20_000}).encode(),
  json.dumps({**_RELEASE_FILE, "version": "../heads/main"}).encode(),
  json.dumps({**_RELEASE_FILE, "version": "main"}).encode(),
  json.dumps({**_RELEASE_FILE, "commit": "main"}).encode(),
  json.dumps({"version": "v1.2.3"}).encode(),
  json.dumps({k: v for k, v in _RELEASE_FILE.items() if k != "image"}).encode(),
  json.dumps({**_RELEASE_FILE, "image": "ghcr.io/mobius-os/mobius:sha-" + "a" * 40}).encode(),
  json.dumps({**_RELEASE_FILE, "image": "ghcr.io/elsewhere/mobius@" + DIGEST}).encode(),
  json.dumps({**_RELEASE_FILE, "image": "ghcr.io/mobius-os/mobius@sha256:abc"}).encode(),
])
def test_a_published_release_without_a_readable_release_file_is_not_finished(
  monkeypatch, record,
):
  _github_answers(monkeypatch, 200, record)

  assert platform_channel.latest_finished_release() is None


def test_an_unreachable_release_file_is_an_error_not_an_absent_release(monkeypatch):
  _github_answers(monkeypatch, 503)
  with pytest.raises(platform_channel.ReleaseLookupError):
    platform_channel.latest_finished_release()

  def offline(request, timeout):
    raise urllib.error.URLError("offline")

  monkeypatch.setattr(platform_channel.urllib.request, "urlopen", offline)
  with pytest.raises(platform_channel.ReleaseLookupError):
    platform_channel.latest_finished_release()
