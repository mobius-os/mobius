"""A ready boot that serves a tree lacking the requester's commits is flagged.

An Update restart once reset the served checkout to an earlier reconcile tip,
dropping local commits made after it, and the resumed agent was told only that
the restart was "met". The resume payload now carries an advisory comparing
the served sha with the commit the restart was requested from.
"""

import json
import subprocess
from datetime import timedelta
from types import SimpleNamespace

import pytest

from app import models, platform_restart, platform_update
from app.chat_writer import create_chat
from app.database import SessionLocal
from app.platform_restart import (
  READY_BOOT_OBSERVED,
  activation_notice,
  activation_wait_verdict,
  served_tree_divergence,
)
from app.timeutil import now_naive_utc

REQUIRED = "backend/app/example.py"


def _git(repo, *args):
  return subprocess.run(
    ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True,
  ).stdout.strip()


def _commit(repo, path, text, message):
  target = repo / path
  target.parent.mkdir(parents=True, exist_ok=True)
  target.write_text(text)
  _git(repo, "add", "-A")
  _git(repo, "commit", "-qm", message)
  return _git(repo, "rev-parse", "HEAD")


@pytest.fixture
def repo(tmp_path, monkeypatch):
  root = tmp_path / "platform"
  root.mkdir()
  _git(root, "init", "-q")
  _git(root, "config", "user.email", "t@example.com")
  _git(root, "config", "user.name", "t")
  monkeypatch.setattr(platform_update, "PLATFORM_REPO", root)
  return root


def _requirement(head, paths=(REQUIRED,)):
  return {"version": 1, "source_boot_id": "boot-old",
          "action_id": "platform-restart:x", "paths": list(paths),
          "committed_head": head}


def test_served_tree_reset_to_earlier_tip_names_the_dropped_commits(repo):
  tip = _commit(repo, REQUIRED, "v1\n", "reconcile tip")
  head = _commit(repo, REQUIRED, "v2\n", "local fix after the tip")

  divergence = served_tree_divergence(_requirement(head), "platform", tip)

  assert divergence["status"] == "served_tree_lacks_changes"
  assert divergence["lacking_paths"] == [REQUIRED]
  assert divergence["commits_touching_them"] == [f"{head} local fix after the tip"]
  assert "NOT active" in divergence["advisory"]


def test_served_tree_containing_the_head_is_not_flagged(repo):
  head = _commit(repo, REQUIRED, "v1\n", "fix")
  later = _commit(repo, REQUIRED, "v2\n", "upstream edits the same file later")

  assert served_tree_divergence(_requirement(head), "platform", head) is None
  assert served_tree_divergence(_requirement(head), "platform", later) is None


def test_rebased_copy_of_the_fix_counts_as_present(repo):
  base = _commit(repo, "README", "base\n", "base")
  head = _commit(repo, REQUIRED, "fix\n", "local fix")
  _git(repo, "checkout", "-q", "-b", "release", base)
  _commit(repo, "OTHER", "release\n", "release work")
  _git(repo, "cherry-pick", head)
  served = _git(repo, "rev-parse", "HEAD")

  assert served_tree_divergence(_requirement(head), "platform", served) is None


def test_an_update_that_squashed_the_fix_onto_a_new_base_is_not_flagged(repo):
  """An update records local work as one new commit on upstream; the served
  tree holds every change even though no original commit is in it."""
  def text(edits=None):
    return "".join(f"{(edits or {}).get(n, n)}\n" for n in range(40))

  base = _commit(repo, REQUIRED, text(), "base")
  _commit(repo, REQUIRED, text({5: "fix"}), "local fix one")
  head = _commit(repo, REQUIRED, text({5: "fix", 20: "fix"}), "local fix two")
  _git(repo, "checkout", "-q", "-b", "update", base)
  _commit(repo, REQUIRED, text({35: "upstream"}), "upstream edits the same file")
  served = _commit(
    repo, REQUIRED, text({5: "fix", 20: "fix", 35: "upstream"}),
    "local changes, combined",
  )

  assert served_tree_divergence(_requirement(head), "platform", served) is None


def test_a_served_tree_that_conflicts_is_unverified_not_missing(repo):
  base = _commit(repo, REQUIRED, "v0\n", "base")
  head = _commit(repo, REQUIRED, "local\n", "local fix")
  _git(repo, "checkout", "-q", "-b", "other", base)
  served = _commit(repo, REQUIRED, "other\n", "different edit")

  divergence = served_tree_divergence(_requirement(head), "platform", served)
  assert divergence["status"] == "unverified"
  assert "conflicts" in divergence["advisory"]


def test_a_conflict_inside_a_required_directory_is_unverified(repo):
  base = _commit(repo, REQUIRED, "v0\n", "base")
  head = _commit(repo, REQUIRED, "local\n", "local fix")
  _git(repo, "checkout", "-q", "-b", "other", base)
  served = _commit(repo, REQUIRED, "other\n", "different edit")

  divergence = served_tree_divergence(
    _requirement(head, paths=("backend/app",)), "platform", served,
  )
  assert divergence["status"] == "unverified"


def test_a_requested_deletion_the_served_tree_modified_is_unverified(repo):
  # merge-ort keeps the served version of a modify/delete conflict, so the
  # merged tree matches what is served; the conflict alone must decide.
  base = _commit(repo, REQUIRED, "v0\n", "base")
  _git(repo, "rm", "-q", REQUIRED)
  _git(repo, "commit", "-qm", "local removal")
  head = _git(repo, "rev-parse", "HEAD")
  _git(repo, "checkout", "-q", "-b", "other", base)
  served = _commit(repo, REQUIRED, "other\n", "different edit")

  divergence = served_tree_divergence(_requirement(head), "platform", served)
  assert divergence["status"] == "unverified"
  assert "conflicts" in divergence["advisory"]


def test_commits_outside_the_required_paths_are_not_flagged(repo):
  tip = _commit(repo, REQUIRED, "v1\n", "tip")
  head = _commit(repo, "docs/notes.md", "n\n", "unrelated")

  assert served_tree_divergence(_requirement(head), "platform", tip) is None


def test_baked_fallback_boot_is_flagged_without_git(repo):
  divergence = served_tree_divergence(_requirement("a" * 40), "baked", None)

  assert divergence["status"] == "not_served_from_checkout"
  assert "baked fallback" in divergence["advisory"]


@pytest.mark.parametrize("source_kind, served_sha", [
  ("unknown", None), ("platform", None), (None, "a" * 40),
])
def test_an_unknown_served_source_is_unverified_not_missing(source_kind, served_sha):
  divergence = served_tree_divergence(_requirement("b" * 40), source_kind, served_sha)

  assert divergence["status"] == "unverified"


def test_unknown_served_sha_is_reported_unverified_not_raised(repo):
  head = _commit(repo, REQUIRED, "v1\n", "fix")

  divergence = served_tree_divergence(_requirement(head), "platform", "f" * 40)

  assert divergence["status"] == "unverified"
  assert "served commit is not in the checkout" in divergence["advisory"]


def test_a_conflict_outside_the_required_paths_still_compares_them(repo):
  base = _commit(repo, "OTHER", "v0\n", "base")
  _commit(repo, "OTHER", "local\n", "local edit elsewhere")
  head = _commit(repo, REQUIRED, "fix\n", "local fix")
  _git(repo, "checkout", "-q", "-b", "update", base)
  _commit(repo, "OTHER", "upstream\n", "upstream edit elsewhere")
  served = _commit(repo, REQUIRED, "fix\n", "fix recorded on the new base")

  assert served_tree_divergence(_requirement(head), "platform", served) is None
  reset = _git(repo, "rev-parse", "HEAD~1")
  assert served_tree_divergence(
    _requirement(head), "platform", reset,
  )["lacking_paths"] == [REQUIRED]


def test_legacy_requirement_without_head_skips_the_check():
  assert served_tree_divergence(
    {"paths": [REQUIRED]}, "platform", "a" * 40,
  ) is None


def test_a_restart_request_records_the_committed_head(repo, monkeypatch):
  """The requirement its activation wait keeps names the commit requested from."""
  from app import owner_input_cards

  head = _commit(repo, REQUIRED, "v1\n", "fix")
  monkeypatch.setattr(platform_restart, "pending_restart_paths", lambda: [REQUIRED])
  monkeypatch.setattr(platform_restart, "uncommitted_restart_paths", lambda: [])

  requirement = owner_input_cards.restart_requirement("run-1", "boot-1")

  assert requirement["committed_head"] == head
  assert requirement["paths"] == [REQUIRED]
  assert requirement["action_id"] == platform_restart.restart_condition_id(
    "boot-1", "run-1",
  )


def _wait_row(db, requirement):
  now = now_naive_utc()
  chat = create_chat(id="served-tree-chat", title="t")
  db.add(chat)
  wait = models.ChatWait(
    id="served-tree-wait", chat_id=chat.id, created_by_run_id="run",
    root_run_id="run", description="Load source", kind="platform_activation",
    condition_json=requirement, interval_secs=60,
    deadline_at=now + timedelta(days=1), next_check_at=now, status="armed",
    created_at=now - timedelta(seconds=5),
  )
  db.add(wait)
  return wait


def test_met_verdict_persists_the_advisory_and_the_notice_says_it_plainly(repo):
  tip = _commit(repo, REQUIRED, "v1\n", "reconcile tip")
  head = _commit(repo, REQUIRED, "v2\n", "local fix")
  with SessionLocal() as db:
    wait = _wait_row(db, _requirement(head))
    db.add(models.PlatformBootSnapshot(
      boot_id="boot-new", source_kind="platform", source_sha=tip,
      loaded_files_json={}, service_ready=True, captured_at=now_naive_utc(),
    ))
    db.commit()

    outcome, output = activation_wait_verdict(db, wait)

  assert outcome == "met"
  assert json.loads(output)["served_tree"]["lacking_paths"] == [REQUIRED]
  row = SimpleNamespace(
    id="w", condition_json=_requirement(head), created_by_run_id="run",
    root_run_id="run", goal_id=None, last_output=output,
  )
  notice = activation_notice(row, "met")
  lead, carried = notice.split("<platform_activation>")
  assert "Warning: The served tree" in lead and "NOT active" in lead
  body = json.loads(carried.removesuffix("</platform_activation>"))
  assert body["outcome"] == "met"
  assert body["served_tree"]["status"] == "served_tree_lacks_changes"
  # Rebuilt from the row alone, so delivery and its later re-checks agree.
  assert activation_notice(row, "met") == notice


def test_matching_served_tree_keeps_the_plain_met_notice(repo):
  head = _commit(repo, REQUIRED, "v1\n", "fix")
  with SessionLocal() as db:
    wait = _wait_row(db, _requirement(head))
    db.add(models.PlatformBootSnapshot(
      boot_id="boot-new", source_kind="platform", source_sha=head,
      loaded_files_json={}, service_ready=True, captured_at=now_naive_utc(),
    ))
    db.commit()
    outcome, output = activation_wait_verdict(db, wait)

  assert (outcome, output) == ("met", READY_BOOT_OBSERVED)
  row = SimpleNamespace(
    id="w", condition_json=_requirement(head), created_by_run_id="run",
    root_run_id="run", goal_id=None, last_output=output,
  )
  assert "Warning" not in activation_notice(row, "met")
  assert "served_tree" not in activation_notice(row, "met")
