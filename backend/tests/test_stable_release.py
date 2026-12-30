"""The decisions of one Stable release (scripts/stable-release.py)."""

from __future__ import annotations

import importlib.util
import json
import subprocess
from pathlib import Path

import pytest
import yaml

from app import platform_channel

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "stable-release.py"
SPEC = importlib.util.spec_from_file_location("stable_release", SCRIPT)
release = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(release)

SHA = "a" * 40
OTHER = "b" * 40
DIGEST = "sha256:" + "1" * 64
RECORD = {"version": "v1.0.0", "commit": SHA, "image": f"{release.IMAGE}@{DIGEST}"}
# The author GitHub gives a release that a workflow's own token creates.
ACTIONS_BOT = {"login": "github-actions[bot]", "type": "Bot"}


def _draft(body: str = "", **fields) -> dict:
  """A draft of v1.0.0 that the workflow's token created, unless told otherwise."""
  return {"tag_name": "v1.0.0", "draft": True, "body": body, "assets": [], "author": ACTIONS_BOT, **fields}


def _git(repo: Path, *args: str) -> str:
  done = subprocess.run(
    ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
    check=True, capture_output=True, text=True,
  )
  return done.stdout.strip()


def _clone_of_stable(tmp_path, monkeypatch, merges: int):
  """A clone whose origin has stable = that many release merges of main."""
  origin = tmp_path / "origin"
  origin.mkdir()
  _git(origin, "init", "-q", "-b", "main")
  _git(origin, "commit", "-q", "--allow-empty", "-m", "base")
  _git(origin, "branch", "stable")
  merge_commits = []
  for number in range(merges):
    _git(origin, "checkout", "-q", "main")
    _git(origin, "commit", "-q", "--allow-empty", "-m", f"change {number} on main")
    main_commit = _git(origin, "rev-parse", "HEAD")
    _git(origin, "checkout", "-q", "stable")
    _git(origin, "merge", "-q", "--no-ff", "-m", f"release {number}", "main")
    merge_commits.append(_git(origin, "rev-parse", "HEAD"))
  clone = tmp_path / "clone"
  subprocess.run(["git", "clone", "-q", str(origin), str(clone)], check=True)
  monkeypatch.chdir(clone)
  return origin, merge_commits, main_commit


@pytest.fixture
def stable_clone(tmp_path, monkeypatch):
  """A clone whose origin has stable = one release merge of a main commit."""
  origin, (merge_commit,), main_commit = _clone_of_stable(tmp_path, monkeypatch, 1)
  return origin, merge_commit, main_commit


@pytest.fixture
def three_merges(tmp_path, monkeypatch):
  """Stable's three merge commits, oldest first, in a clone of their origin."""
  origin, merge_commits, _ = _clone_of_stable(tmp_path, monkeypatch, 3)
  return origin, merge_commits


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
  monkeypatch.setattr(release, "passed_jobs", lambda repo, run_id: set())
  monkeypatch.setattr(release, "proven_digest", lambda repo, run_id, sha: f"{DIGEST}:{run_id}")
  waits = []
  assert release.wait_for_proof("o/r", SHA, sleep=waits.append) == f"{DIGEST}:7"
  assert len(waits) == 2


def test_a_failed_image_publication_ends_the_wait(monkeypatch):
  monkeypatch.setattr(release, "image_runs", lambda repo, sha: [{"id": 1, "conclusion": "failure"}])
  monkeypatch.setattr(release, "passed_jobs", lambda repo, run_id: {"publish"})
  with pytest.raises(release.Refused, match="failed"):
    release.wait_for_proof("o/r", SHA, sleep=lambda seconds: None)


@pytest.mark.parametrize("conclusion", ["failure", "cancelled", None])
def test_what_runs_after_the_proof_cannot_take_it_back(monkeypatch, conclusion):
  # The run goes on to tag the merge. That job failing, or still running, must
  # not stop the proven commit from being released.
  monkeypatch.setattr(release, "image_runs", lambda repo, sha: [{"id": 1, "conclusion": conclusion}])
  monkeypatch.setattr(release, "passed_jobs", lambda repo, run_id: {"publish", release.PROOF_JOB})
  monkeypatch.setattr(release, "proven_digest", lambda repo, run_id, sha: DIGEST)
  assert release.wait_for_proof("o/r", SHA, sleep=lambda seconds: pytest.fail("waited")) == DIGEST


def test_the_proof_job_is_the_one_the_image_workflow_names():
  # A job reports under its `name`, or under its id when it has none.
  workflow = SCRIPT.parents[1] / ".github" / "workflows" / "main-image.yml"
  job = yaml.safe_load(workflow.read_text(encoding="utf-8"))["jobs"][release.PROOF_JOB]
  assert "name" not in job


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
  monkeypatch.setattr(release, "releases", lambda repo: [_draft(release.intent_note(recorded))])
  monkeypatch.setattr(release, "read_record", lambda found: recorded)
  release.record("o/r", "v1.0.0", SHA, DIGEST, "resume")
  with pytest.raises(release.Refused, match="another image"):
    release.record("o/r", "v1.0.0", SHA, "sha256:" + "2" * 64, "resume")


def test_a_resumed_release_takes_its_image_from_the_draft_not_from_a_new_build(monkeypatch):
  # The proof step is skipped on resume, so no digest arrives: a rebuild of the
  # same commit or an expired proof artifact must not change or stop a release
  # whose image tags may already have moved.
  def no_build_is_chosen(*args):
    raise AssertionError("a resumed release consulted the image publications")
  monkeypatch.setattr(release, "image_runs", no_build_is_chosen)
  monkeypatch.setattr(release, "download_proof", no_build_is_chosen)
  monkeypatch.setattr(release, "remote_tag_commit", lambda tag: SHA)
  monkeypatch.setattr(release, "releases", lambda repo: [_draft(release.intent_note(RECORD))])
  monkeypatch.setattr(release, "read_record", lambda found: RECORD)
  assert release.record("o/r", "v1.0.0", SHA, "", "resume") == DIGEST


def _created_drafts(monkeypatch) -> list[tuple[tuple, str]]:
  """Each gh release create the record step makes, with the notes file it was given.

  Git still runs, so the predecessor is placed in the test's clone.
  """
  git, creates = release.run, []

  def run(*args, **kwargs):
    if args[0] == "git":
      return git(*args, **kwargs)
    assert args[:3] == ("gh", "release", "create")
    creates.append((args, Path(args[args.index("--notes-file") + 1]).read_text(encoding="utf-8")))

  monkeypatch.setattr(release, "remote_tag_commit", lambda tag: SHA)
  monkeypatch.setattr(release, "run", run)
  return creates


def test_a_new_release_states_its_intent_in_the_request_that_creates_the_draft(monkeypatch):
  monkeypatch.setattr(release, "merged_pull", lambda repo, sha: None)
  creates = _created_drafts(monkeypatch)
  monkeypatch.setattr(release, "predecessor", lambda repo, sha: None)
  assert release.record("o/r", "v1.0.0", SHA, DIGEST, "new") == DIGEST
  ((create, notes),) = creates
  assert create[:4] == ("gh", "release", "create", "v1.0.0")
  assert {"--draft", "--verify-tag"} <= set(create)
  # GitHub's own range is never used: with no earlier GitHub release it lists
  # the whole history, which passed the body limit once.
  assert "--generate-notes" not in create and "--notes" not in create
  assert release.read_intent({"body": notes}) == RECORD


def test_the_first_stable_release_names_its_commit_instead_of_listing_all_history(monkeypatch):
  monkeypatch.setattr(release, "merged_pull", lambda repo, sha: None)
  creates = _created_drafts(monkeypatch)
  monkeypatch.setattr(release, "predecessor", lambda repo, sha: None)
  monkeypatch.setattr(release, "gh_api", lambda *args: pytest.fail("asked GitHub to list changes"))
  release.record("o/r", "v1.0.0", SHA, DIGEST, "new")
  ((_, notes),) = creates
  assert notes == (
    f"{release.intent_note(RECORD)}\n\n"
    f"The first Stable release of Möbius, built from https://github.com/o/r/commit/{SHA}."
  )


def test_a_later_release_lists_the_changes_since_the_last_published_stable_release(three_merges, monkeypatch):
  monkeypatch.setattr(release, "merged_pull", lambda repo, sha: None)
  # v1.1.0 is a tag whose release never finished, as v0.0.1 was: GitHub's own
  # previous release would be wrong, the last published Stable release is not.
  origin, (first, middle, tip) = three_merges
  _tagged(origin, {"v1.0.0": first, "v1.1.0": middle})
  listed = [
    _published("v1.0.0", _record_of("v1.0.0", first, "1")),
    {"tag_name": "v1.1.0", "draft": True, "assets": []},
  ]
  monkeypatch.setattr(release, "releases", lambda repo: listed)
  monkeypatch.setattr(release, "read_record", lambda found: found.get("attached"))
  asked = []
  monkeypatch.setattr(release, "gh_api", lambda path, *args: asked.append((path, args)) or json.dumps({
    "name": "v1.2.0", "body": "## What's Changed\n* A change\n",
  }))
  creates = _created_drafts(monkeypatch)
  wanted = {**RECORD, "version": "v1.2.0", "commit": tip}
  monkeypatch.setattr(release, "remote_tag_commit", lambda tag: tip)
  release.record("o/r", "v1.2.0", tip, DIGEST, "new")
  ((path, args),) = asked
  assert path == "repos/o/r/releases/generate-notes"
  fields = {args[i + 1] for i, arg in enumerate(args) if arg == "-f"}
  assert fields == {"tag_name=v1.2.0", f"target_commitish={tip}", "previous_tag_name=v1.0.0"}
  ((_, notes),) = creates
  assert notes == f"{release.intent_note(wanted)}\n\n## What's Changed\n* A change\n"


def test_overlong_generated_notes_are_cut_at_a_line_and_keep_the_intent_whole(monkeypatch):
  monkeypatch.setattr(release, "merged_pull", lambda repo, sha: None)
  monkeypatch.setattr(release, "predecessor", lambda repo, sha: _record_of("v0.9.0", OTHER, "1"))
  # Multibyte lines: the limit holds in bytes, never fewer than characters.
  lines = [f"* Änderung {number} in https://github.com/o/r/pull/{number}\n" for number in range(5000)]
  monkeypatch.setattr(release, "generated_notes", lambda *args: "## What's Changed\n" + "".join(lines))
  notes = release.release_notes("o/r", "v1.0.0", SHA, RECORD)
  assert len(notes.encode("utf-8")) <= release.NOTES_LIMIT < 125000
  assert notes.startswith(f"{release.intent_note(RECORD)}\n\n## What's Changed\n")
  assert release.read_intent({"body": notes}) == RECORD
  kept, more = notes.rsplit("\n\n", 1)
  assert more == "The list is cut to fit GitHub's limit. All changes: https://github.com/o/r/compare/v0.9.0...v1.0.0"
  listed = kept.split("\n\n", 1)[1].splitlines(keepends=True)[1:]
  assert 0 < len(listed) < len(lines)
  assert "".join(listed).rstrip("\n") == "".join(lines[:len(listed)]).rstrip("\n")


def test_a_new_release_without_a_proven_digest_writes_nothing(monkeypatch):
  calls = []
  monkeypatch.setattr(release, "remote_tag_commit", lambda tag: SHA)
  monkeypatch.setattr(release, "run", lambda *args, **kwargs: calls.append(args))
  for digest in ("", "sha256:short", f"{DIGEST} --tag evil"):
    with pytest.raises(release.Refused, match="does not name one image"):
      release.record("o/r", "v1.0.0", SHA, digest, "new")
  assert calls == []


def test_the_actions_bots_draft_whose_release_file_upload_was_interrupted_is_resumed():
  # gh creates the draft, then uploads release.json; a failed upload leaves the
  # draft without assets. No image tag has moved, so the rerun must continue.
  interrupted = _draft(f"{release.intent_note(RECORD)}\n## What's Changed\n", author=ACTIONS_BOT)
  assert release.recorded(interrupted) == RECORD
  assert release.own_state(interrupted, release.recorded(interrupted), "v1.0.0", SHA) == "resume"


@pytest.mark.parametrize("author, creator", [
  ({"login": "octocat", "type": "User"}, "octocat"),
  ({"login": "some-app[bot]", "type": "Bot"}, r"some-app\[bot\]"),
  ({"login": "github-actions[bot]", "type": "User"}, r"github-actions\[bot\]"),
  (None, "an unknown author"),
])
def test_a_draft_with_this_workflows_notes_from_anyone_else_is_never_resumed_or_promoted(
  three_merges, monkeypatch, author, creator,
):
  # A resume promotes the draft's image without a new proof. Anyone who can
  # create a release can copy the notes and attach a release.json, so only the
  # author GitHub records for the workflow's own token makes a draft resumable.
  _, (_, _, tip) = three_merges
  wanted = {**RECORD, "commit": tip}
  attached = {"name": "release.json", "state": "uploaded", "url": "assets/1"}
  forged = _draft(release.intent_note(wanted), author=author, assets=[attached])
  git, writes = release.run, []
  monkeypatch.setattr(release, "run", lambda *args, **kwargs: (
    git(*args, **kwargs) if args[0] == "git" else writes.append(args)
  ))
  monkeypatch.setattr(release, "releases", lambda repo: [forged])
  monkeypatch.setattr(release, "read_record", lambda found: wanted)
  monkeypatch.setattr(release, "remote_tag_commit", lambda tag: tip)
  refusal = f"this workflow did not create; {creator} created it"
  assert release.recorded(forged) is None
  with pytest.raises(release.Refused, match=refusal):
    release.gate("o/r", "v1.0.0", tip)
  # Even when a run reaches the record step with that draft in place.
  for digest in ("", DIGEST):
    with pytest.raises(release.Refused, match=refusal):
      release.record("o/r", "v1.0.0", tip, digest, "resume")
  # The same draft from the workflow's own token is resumed.
  forged["author"] = ACTIONS_BOT
  assert release.gate("o/r", "v1.0.0", tip) == "resume"
  assert release.record("o/r", "v1.0.0", tip, "", "resume") == DIGEST
  assert writes == []


@pytest.mark.parametrize("body", [
  "", "Notes written by hand.", "<!-- mobius-stable-release {not json} -->",
])
def test_a_draft_without_this_workflows_intent_stays_a_conflict(body):
  # Even with a release.json attached by hand: the intent is what the creating
  # request wrote, and a draft made elsewhere has none.
  attached = {"name": "release.json", "state": "uploaded", "url": "assets/1"}
  foreign = _draft(body, assets=[attached])
  assert release.recorded(foreign) is None
  with pytest.raises(release.Refused, match="this workflow did not create"):
    release.own_state(foreign, release.recorded(foreign), "v1.0.0", SHA)


def _resumed_draft(monkeypatch, draft: dict) -> list:
  """Run a resume against one draft; gh's upload attaches the file it is given."""
  uploads = []

  def gh(*args, **kwargs):
    assert args[:4] == ("gh", "release", "upload", "v1.0.0") and "--clobber" in args
    draft["attached"] = json.loads(Path(args[4]).read_text(encoding="utf-8"))
    uploads.append(args)

  monkeypatch.setattr(release, "remote_tag_commit", lambda tag: SHA)
  monkeypatch.setattr(release, "releases", lambda repo: [draft])
  monkeypatch.setattr(release, "read_record", lambda found: found.get("attached"))
  monkeypatch.setattr(release, "run", gh)
  return uploads


def test_a_resumed_release_finishes_its_release_file_before_promotion(monkeypatch):
  draft = _draft(release.intent_note(RECORD))
  uploads = _resumed_draft(monkeypatch, draft)
  assert release.record("o/r", "v1.0.0", SHA, "", "resume") == DIGEST
  assert draft["attached"] == RECORD
  # A later rerun finds the file and only verifies it.
  assert release.record("o/r", "v1.0.0", SHA, "", "resume") == DIGEST
  assert len(uploads) == 1


def test_a_release_file_that_differs_from_the_drafts_intent_is_refused(monkeypatch):
  draft = _draft(release.intent_note(RECORD), attached={**RECORD, "image": f"{release.IMAGE}@sha256:{'2' * 64}"})
  uploads = _resumed_draft(monkeypatch, draft)
  with pytest.raises(release.Refused, match="not the release its notes name"):
    release.record("o/r", "v1.0.0", SHA, "", "resume")
  assert uploads == []


@pytest.mark.parametrize("intent, refusal", [
  ({**RECORD, "version": "v9.9.9"}, "does not name one image"),
  ({**RECORD, "commit": OTHER}, f"records commit {OTHER}"),
  ({**RECORD, "image": f"ghcr.io/elsewhere/mobius@{DIGEST}"}, "does not name one image"),
  ({**RECORD, "image": f"{release.IMAGE}:stable"}, "does not name one image"),
  ({**RECORD, "extra": "field"}, "does not name one image"),
])
def test_a_draft_that_names_another_release_is_never_promoted(monkeypatch, intent, refusal):
  uploads = _resumed_draft(monkeypatch, _draft(release.intent_note(intent)))
  with pytest.raises(release.Refused, match=refusal):
    release.record("o/r", "v1.0.0", SHA, "", "resume")
  assert uploads == []


def test_an_unfinished_release_file_upload_is_not_a_record():
  unfinished = {"name": "release.json", "state": "starter", "url": "assets/1"}
  finished = {**unfinished, "state": "uploaded"}
  assert release.record_asset({"assets": [unfinished]}) is None
  assert release.record_asset({"assets": [{**finished, "name": "notes.txt"}]}) is None
  assert release.record_asset({"assets": [unfinished, finished]}) == finished


def _only_built(*built: str):
  return lambda repo, sha: [{"id": 1, "conclusion": "success"}] if sha in built else []


def test_a_commit_that_landed_inside_a_batch_is_refused_before_the_proof_wait(three_merges, monkeypatch):
  # The merge queue added all three merges in one update of stable, so only
  # the last one started an image publication.
  _, (first, middle, tip) = three_merges
  monkeypatch.setattr(release, "image_runs", _only_built(tip))
  monkeypatch.setattr(release, "remote_tag_commit", lambda tag: first)
  monkeypatch.setattr(release, "releases", lambda repo: [])
  with pytest.raises(release.Refused, match=f"gets an image: {tip}"):
    release.gate("o/r", "v1.0.0", first)
  with pytest.raises(release.Refused, match="Tag the commit that was built"):
    release.require_built_commit("o/r", "v1.0.0", middle)
  monkeypatch.setattr(release, "remote_tag_commit", lambda tag: tip)
  assert release.gate("o/r", "v1.0.0", tip) == "new"


def test_a_commit_of_an_earlier_update_with_its_own_image_stays_releasable(three_merges, monkeypatch):
  _, (first, middle, tip) = three_merges
  monkeypatch.setattr(release, "image_runs", _only_built(first, tip))
  release.require_built_commit("o/r", "v1.0.0", first)
  with pytest.raises(release.Refused, match=f"gets an image: {tip}"):
    release.require_built_commit("o/r", "v1.0.0", middle)


def test_the_newest_stable_commit_may_still_wait_for_its_image_run(three_merges, monkeypatch):
  # The tag can arrive before GitHub lists the run its merge started.
  _, (_, _, tip) = three_merges
  monkeypatch.setattr(release, "image_runs", _only_built())
  release.require_built_commit("o/r", "v1.0.0", tip)


def test_a_started_release_is_not_asked_for_an_image_run_again(three_merges, monkeypatch):
  _, (first, _, _) = three_merges
  monkeypatch.setattr(release, "image_runs", _only_built())
  monkeypatch.setattr(release, "remote_tag_commit", lambda tag: first)
  draft = _draft(release.intent_note({**RECORD, "commit": first}))
  monkeypatch.setattr(release, "releases", lambda repo: [draft])
  assert release.gate("o/r", "v1.0.0", first) == "resume"


def test_only_image_publications_for_stable_prove_a_release(monkeypatch):
  paths = []
  monkeypatch.setattr(release, "gh_api", lambda path, *args: paths.append(path) or '{"workflow_runs": []}')
  assert release.image_runs("o/r", SHA) == []
  assert paths == [f"repos/o/r/actions/workflows/main-image.yml/runs?head_sha={SHA}&branch=stable"]


STABLE_RULES = [
  {"type": "pull_request", "parameters": {}},
  {"type": "required_status_checks", "parameters": {"required_status_checks": [
    {"context": name, "integration_id": 15368}
    for name in ("backend", "frontend-unit", "privacy", "upgrade-path")
  ]}},
]
REQUIRED_PASSED = [
  {"name": name, "conclusion": "success"}
  for name in ("backend", "frontend-unit", "privacy", "upgrade-path")
]


def _queue_api(monkeypatch, runs: list[dict], jobs: dict[int, list[dict]], rules=STABLE_RULES) -> list[str]:
  """Answer the rules, runs and jobs requests of the tested step; return the paths asked."""
  paths = []

  def gh_api(path, *args):
    paths.append(path)
    if path == "repos/o/r/rules/branches/stable":
      return json.dumps([rules])
    if path.startswith("repos/o/r/actions/workflows/test.yml/runs?"):
      return json.dumps({"workflow_runs": runs})
    run_id = int(path.split("/runs/", 1)[1].split("/", 1)[0])
    return json.dumps([{"jobs": jobs[run_id]}])

  monkeypatch.setattr(release, "gh_api", gh_api)
  return paths


def _queue_run(
  run_id: int, sha: str = SHA, event: str = "merge_group",
  branch: str = "gh-readonly-queue/stable/pr-1-" + "0" * 40, **fields,
) -> dict:
  return {
    "id": run_id, "event": event, "head_sha": sha, "head_branch": branch,
    "status": "completed", "conclusion": "success", **fields,
  }


@pytest.mark.parametrize("extra", [None, "failure"])
def test_a_merge_whose_required_checks_passed_is_published_while_another_job_runs_or_after_it_failed(monkeypatch, extra):
  # The queue merges once the required checks pass; a job that is not required
  # may still run or fail without holding the merge back.
  unfinished = _queue_run(7, status="in_progress" if extra is None else "completed", conclusion=extra)
  not_required = [{"name": "extra", "conclusion": extra}]
  paths = _queue_api(monkeypatch, [unfinished], {7: REQUIRED_PASSED + not_required})
  release.require_queue_tested("o/r", SHA)
  assert f"repos/o/r/actions/workflows/test.yml/runs?head_sha={SHA}&event=merge_group" in paths


@pytest.mark.parametrize("required, refusal", [
  ([job for job in REQUIRED_PASSED if job["name"] != "upgrade-path"], "passed upgrade-path"),
  ([*REQUIRED_PASSED[:3], {"name": "upgrade-path", "conclusion": "failure"}], "passed upgrade-path"),
  ([{**job, "conclusion": "skipped"} for job in REQUIRED_PASSED], "passed backend, frontend-unit, privacy, upgrade-path"),
])
def test_a_commit_with_a_required_check_missing_or_failed_is_not_published(monkeypatch, required, refusal):
  _queue_api(monkeypatch, [_queue_run(7)], {7: required})
  with pytest.raises(release.Refused, match=f"Nothing was published: no merge queue test run of {SHA} {refusal}"):
    release.require_queue_tested("o/r", SHA)


def test_a_commit_the_merge_queue_never_tested_is_not_published(monkeypatch):
  _queue_api(monkeypatch, [], {})
  with pytest.raises(release.Refused, match="Stable must merge through its merge queue"):
    release.require_queue_tested("o/r", SHA)


def test_pull_request_runs_and_runs_of_other_commits_do_not_count(monkeypatch):
  # A green pull request tested its head on an older base, not the merge
  # commit stable received; a queue run of another commit tested another tree.
  runs = [_queue_run(1, event="pull_request"), _queue_run(2, sha=OTHER)]
  _queue_api(monkeypatch, runs, {1: REQUIRED_PASSED, 2: REQUIRED_PASSED})
  with pytest.raises(release.Refused, match="passed backend, frontend-unit, privacy, upgrade-path"):
    release.require_queue_tested("o/r", SHA)


def test_a_commit_only_mains_merge_queue_tested_does_not_count(monkeypatch):
  # Main's queue tested the commit as merged into main; stable's tip is a merge
  # commit its own queue made, so only that queue's run proves it.
  runs = [_queue_run(1, branch="gh-readonly-queue/main/pr-1-" + "0" * 40)]
  _queue_api(monkeypatch, runs, {1: REQUIRED_PASSED})
  with pytest.raises(release.Refused, match="passed backend, frontend-unit, privacy, upgrade-path"):
    release.require_queue_tested("o/r", SHA)


def test_required_checks_may_pass_across_queue_runs_of_the_same_commit(monkeypatch):
  _queue_api(monkeypatch, [_queue_run(1), _queue_run(2)], {1: REQUIRED_PASSED[:2], 2: REQUIRED_PASSED[2:]})
  release.require_queue_tested("o/r", SHA)


def test_without_required_checks_on_stable_nothing_proves_a_tested_merge(monkeypatch):
  # Rules that require no check would let any merge through; publish nothing.
  _queue_api(monkeypatch, [_queue_run(7)], {7: REQUIRED_PASSED}, rules=STABLE_RULES[:1])
  with pytest.raises(release.Refused, match="stable requires no checks"):
    release.require_queue_tested("o/r", SHA)


@pytest.mark.parametrize("integration_id", [None, 15368])
def test_a_required_check_from_github_actions_or_any_source_is_met_by_the_queue_job(monkeypatch, integration_id):
  checks = [{"context": name, "integration_id": integration_id} for name in ("backend", "frontend-unit", "privacy", "upgrade-path")]
  rules = [{"type": "required_status_checks", "parameters": {"required_status_checks": checks}}]
  _queue_api(monkeypatch, [_queue_run(7)], {7: REQUIRED_PASSED}, rules=rules)
  release.require_queue_tested("o/r", SHA)


def test_a_required_check_another_app_must_report_is_not_met_by_a_job_of_the_same_name(monkeypatch):
  # The rule names the app as part of the requirement; a GitHub Actions job
  # called "privacy" is not the check another app was asked to report.
  rules = [dict(STABLE_RULES[1], parameters={"required_status_checks": [
    dict(check, integration_id=99999) if check["context"] == "privacy" else check
    for check in STABLE_RULES[1]["parameters"]["required_status_checks"]
  ]})]
  _queue_api(monkeypatch, [_queue_run(7)], {7: REQUIRED_PASSED}, rules=rules)
  with pytest.raises(release.Refused, match="requires privacy from an app other than GitHub Actions"):
    release.require_queue_tested("o/r", SHA)


def test_the_required_checks_are_the_ones_stables_rules_name(monkeypatch):
  rules = [{"type": "required_status_checks", "parameters": {"required_status_checks": [{"context": "lint"}]}}]
  _queue_api(monkeypatch, [_queue_run(7)], {7: REQUIRED_PASSED}, rules=rules)
  with pytest.raises(release.Refused, match="passed lint"):
    release.require_queue_tested("o/r", SHA)


def _published(tag: str, record: dict) -> dict:
  asset = {"name": "release.json", "state": "uploaded", "url": f"assets/{tag}"}
  return {"tag_name": tag, "draft": False, "assets": [asset], "attached": record}


def _tagged(origin: Path, tags: dict[str, str]) -> None:
  for tag, commit in tags.items():
    _git(origin, "tag", tag, commit)
  _git(Path.cwd(), "fetch", "-q", "--tags", "origin")


def _record_of(tag: str, commit: str, digit: str) -> dict:
  return {"version": tag, "commit": commit, "image": f"{release.IMAGE}@sha256:{digit * 64}"}


def test_the_upgrade_seed_is_the_last_published_release_not_the_last_merge(three_merges, monkeypatch):
  # v1.0.0 is published at the first merge. The second merge has an image but
  # no release, so no owner on Stable runs it: the third upgrades from v1.0.0.
  origin, (first, middle, tip) = three_merges
  _tagged(origin, {"v1.0.0": first, "v1.1.0": middle})
  v1 = _record_of("v1.0.0", first, "1")
  listed = [
    _published("v1.0.0", v1),
    {"tag_name": "v1.1.0", "draft": True, "assets": [], "body": ""},
  ]
  monkeypatch.setattr(release, "releases", lambda repo: listed)
  monkeypatch.setattr(release, "read_record", lambda found: found.get("attached"))
  assert release.predecessor("o/r", tip) == v1
  assert release.seed_outputs("o/r", tip) == {
    "seed": json.dumps(v1), "commit": first, "digest": "sha256:" + "1" * 64,
  }
  # Once v1.1.0 is published, it is what owners run.
  v2 = _record_of("v1.1.0", middle, "2")
  listed[1] = _published("v1.1.0", v2)
  assert release.predecessor("o/r", tip) == v2
  # A release is never its own predecessor, and a newer one is not either.
  assert release.predecessor("o/r", middle) == v1
  assert release.predecessor("o/r", first) is None


def test_before_the_first_stable_release_the_seed_is_the_named_baseline(three_merges, monkeypatch):
  # A release without release.json is not a Stable release of this workflow.
  origin, (first, _, tip) = three_merges
  _tagged(origin, {"v0.1.0": first})
  monkeypatch.setattr(release, "releases", lambda repo: [{"tag_name": "v0.1.0", "draft": False, "assets": []}])
  assert release.predecessor("o/r", tip) is None
  assert release.seed_outputs("o/r", tip) == {"seed": "null", "commit": "", "digest": ""}


def test_a_published_release_that_cannot_be_placed_is_never_skipped_as_seed(three_merges, monkeypatch):
  origin, (first, _, tip) = three_merges
  monkeypatch.setattr(release, "read_record", lambda found: found.get("attached"))
  # Its tag was not fetched: an older release must not be chosen instead.
  listed = [_published("v1.0.0", _record_of("v1.0.0", first, "1"))]
  monkeypatch.setattr(release, "releases", lambda repo: listed)
  with pytest.raises(release.Refused, match="no fetched tag: v1.0.0"):
    release.predecessor("o/r", tip)
  # Its release.json names another commit than its tag.
  _tagged(origin, {"v1.0.0": first})
  listed[0] = _published("v1.0.0", _record_of("v1.0.0", tip, "1"))
  with pytest.raises(release.Refused, match="does not name one image"):
    release.predecessor("o/r", tip)


@pytest.mark.parametrize("seed, current, refusal", [
  (None, None, None),
  (_record_of("v1.0.0", OTHER, "3"), _record_of("v1.0.0", OTHER, "3"), None),
  # v1.1.0 was published after this image was built and proven.
  (_record_of("v1.0.0", OTHER, "3"), _record_of("v1.1.0", OTHER, "4"),
   "upgrade-tested from v1.0.0, but owners now run v1.1.0"),
  (None, _record_of("v1.0.0", OTHER, "3"),
   "upgrade-tested from no Stable release, but owners now run v1.0.0"),
])
def test_the_proven_upgrade_must_start_from_the_release_owners_run_at_promotion(
  monkeypatch, seed, current, refusal,
):
  monkeypatch.setattr(release, "download_proof", lambda repo, run_id: {"commit": SHA, "digest": DIGEST, "seed": seed})
  monkeypatch.setattr(release, "predecessor", lambda repo, sha: current)
  if refusal is None:
    assert release.proven_digest("o/r", 7, SHA) == DIGEST
    return
  with pytest.raises(release.Refused, match=refusal):
    release.proven_digest("o/r", 7, SHA)


def test_a_proof_of_another_commit_is_refused(monkeypatch):
  monkeypatch.setattr(release, "download_proof", lambda repo, run_id: {"commit": OTHER, "digest": DIGEST})
  with pytest.raises(release.Refused, match=f"is for {OTHER}"):
    release.proven_digest("o/r", 7, SHA)


@pytest.mark.parametrize("tag, followable", [
  ("v1.0.0", True),
  ("v2", True),
  ("v1.2.3-rc1", True),
  ("v1.2.3_hotfix", False),  # a valid Git and container tag that followers cannot read
  ("v1.2.3+build", False),
  ("v", False),
  ("vNext", False),
  ("1.2.3", False),
])
def test_the_workflow_publishes_only_versions_that_followers_can_read(tag, followable):
  # Producer to consumer: the release file the workflow writes for a tag the
  # gate lets through must be one the instance reader accepts, and a tag the
  # reader rejects must never get that far.
  if followable:
    release.require_version_tag(tag)
    record = json.dumps(release.release_record(tag, SHA, DIGEST)).encode()
    assert platform_channel._parse_release_file(record) == platform_channel.FinishedRelease(tag, SHA, DIGEST)
  else:
    with pytest.raises(release.Refused):
      release.require_version_tag(tag)
    record = json.dumps(release.release_record(tag, SHA, DIGEST)).encode()
    assert platform_channel._parse_release_file(record) is None


def test_the_gate_refuses_a_tag_followers_cannot_read_before_asking_github(monkeypatch):
  monkeypatch.setattr(release, "require_on_stable", lambda *args: pytest.fail("looked past the tag name"))

  with pytest.raises(release.Refused, match="not a version Stable instances can follow"):
    release.gate("o/r", "v1.2.3_hotfix", SHA)


# ── Release to Stable ─────────────────────────────────────────────────────

REPO = "mobius-os/mobius"


class FakeGitHub:
  """GitHub's API over a real origin repository: what the script asks for and
  changes, with every write recorded."""

  def __init__(self, origin: Path, monkeypatch):
    self.origin, self.pulls, self.images, self.released = origin, [], {}, []
    self.built = set()  # commits of stable that have an image publication
    self.started, self.refused_starts, self.writes = [], 0, []
    real = release.run
    monkeypatch.setattr(release, "gh_api", self.api)

    def run(*args, check=True):
      if args[:3] != ("gh", "workflow", "run"):
        return real(*args, check=check)
      if self.refused_starts:
        self.refused_starts -= 1
        return subprocess.CompletedProcess(args, 1, "", "No ref found")
      self.started.append((args[3], args[-1]))
      return subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(release, "run", run)

  def publish(self, tag: str, sha: str) -> None:
    _git(self.origin, "tag", tag, sha)
    self.released.append({
      "tag_name": tag, "draft": False, "author": ACTIONS_BOT, "body": "",
      "assets": [{"name": "release.json", "state": "uploaded", "url": tag}],
    })

  def open_by_hand(self, ref: str) -> None:
    self.pulls.append(self._pull(ref, _git(self.origin, "rev-parse", "stable"), "by hand"))

  def _pull(self, ref, sha, body):
    number = 100 + len(self.pulls)
    return {
      "number": number, "body": body, "state": "open", "merged_at": None, "merge_commit_sha": None,
      "html_url": f"https://github.com/{REPO}/pull/{number}", "base": {"ref": "stable"},
      "head": {"ref": ref, "sha": sha, "repo": {"full_name": REPO}},
    }

  def merge(self, number: int) -> str:
    """What the merge queue does."""
    pull = next(p for p in self.pulls if p["number"] == number)
    _git(self.origin, "checkout", "-q", "stable")
    _git(self.origin, "merge", "-q", "--no-ff", "-m", "release", pull["head"]["sha"])
    sha = _git(self.origin, "rev-parse", "HEAD")
    pull.update(state="closed", merged_at="now", merge_commit_sha=sha)
    return sha

  def api(self, path: str, *args: str) -> str:
    path = path.removeprefix(f"repos/{REPO}/")
    fields = [part.partition("=")[::2] for flag, part in zip(args, args[1:]) if flag in ("-f", "-F")]
    sent = dict(fields)
    method = args[args.index("--method") + 1] if "--method" in args else "GET"
    if method != "GET" and "generate-notes" not in path:
      self.writes.append((method, path))
    if path.startswith("actions/workflows/main-image.yml/runs?branch=main"):
      return json.dumps({"workflow_runs": [{"head_sha": s, "conclusion": c} for s, c in self.images.items()]})
    if path.startswith("actions/workflows/main-image.yml/runs?head_sha="):
      sha = path.partition("head_sha=")[2].partition("&")[0]
      return json.dumps({"workflow_runs": [{"id": 1, "conclusion": "success"}] if sha in self.built else []})
    if path == "releases":
      return json.dumps([self.released])
    if path == "releases/generate-notes":
      return json.dumps({"body": (
        "## What's Changed\n"
        f"* changes since {sent['previous_tag_name']} by @someone in https://github.com/{REPO}/pull/7\n"
        "* a title by @ hand in words by @other-one in https://github.com/x/y/pull/8\n"
        "\n## New Contributors\n"
        f"* @newcomer made their first contribution in https://github.com/{REPO}/pull/7\n"
        f"\n**Full Changelog**: https://github.com/{REPO}/compare/v0.0.5...v0.0.6"
      )})
    if path.startswith("pulls?base=stable&state=open"):
      return json.dumps([p for p in self.pulls if p["state"] == "open"])
    if path == "pulls":
      pull = self._pull(sent["head"], _git(self.origin, "rev-parse", sent["head"]), sent["body"])
      self.pulls.append(pull)
      return json.dumps(pull)
    if path.startswith("pulls/"):
      pull = next(p for p in self.pulls if p["number"] == int(path.removeprefix("pulls/")))
      pull["body"] = sent["body"]
      return json.dumps(pull)
    if path == "git/commits":
      parents = [value for name, value in fields if name == "parents[]"]
      sha = _git(
        self.origin, "commit-tree", sent["tree"], "-m", sent["message"],
        *(part for parent in parents for part in ("-p", parent)),
      )
      return json.dumps({"sha": sha})
    if path == "git/refs":
      _git(self.origin, "update-ref", sent["ref"], sent["sha"], "")
      return "{}"
    if path.startswith("git/refs/heads/"):
      ref = path.removeprefix("git/")
      assert sent["force"] == "false"
      _git(self.origin, "merge-base", "--is-ancestor", ref, sent["sha"])
      _git(self.origin, "update-ref", ref, sent["sha"])
      for pull in self.pulls:
        if ref == f"refs/heads/{pull['head']['ref']}":
          pull["head"]["sha"] = sent["sha"]
      return "{}"
    if path.startswith("commits/") and path.endswith("/pulls"):
      return json.dumps(self.pulls)
    raise AssertionError(f"unexpected request: {method} {path}")


def _change(origin: Path, name: str, branch: str = "main") -> str:
  _git(origin, "checkout", "-q", branch)
  (origin / f"{name}.txt").write_text(f"{name}\n")
  _git(origin, "add", "-A")
  _git(origin, "commit", "-q", "-m", f"Add {name}")
  return _git(origin, "rev-parse", "HEAD")


@pytest.fixture
def github(tmp_path, monkeypatch):
  """Stable at the published v0.0.5, and one newer change on main with a tested image."""
  origin = tmp_path / "origin"
  origin.mkdir()
  _git(origin, "init", "-q", "-b", "main")
  _git(origin, "commit", "-q", "--allow-empty", "-m", "base")
  _git(origin, "branch", "stable")
  _change(origin, "first")
  _git(origin, "checkout", "-q", "stable")
  _git(origin, "merge", "-q", "--no-ff", "-m", "release", "main")
  released = _git(origin, "rev-parse", "HEAD")
  clone = tmp_path / "clone"
  subprocess.run(["git", "clone", "-q", str(origin), str(clone)], check=True)
  monkeypatch.chdir(clone)
  fake = FakeGitHub(origin, monkeypatch)
  fake.publish("v0.0.5", released)
  fake.images[_change(origin, "second")] = "success"
  return fake


def _run_release_to_stable(typed: str = "") -> dict:
  chosen = release.choose(REPO, typed)
  release.propose(REPO, chosen["version"], chosen["commit"])
  return chosen


def test_a_run_makes_the_next_version_as_a_branch_and_merging_it_releases_it(github):
  chosen = _run_release_to_stable()

  assert chosen == {"commit": _git(github.origin, "rev-parse", "main"), "version": "v0.0.6"}
  (pull,) = github.pulls
  assert pull["head"]["ref"] == "release/v0.0.6"
  # Exactly the tested commit's files, on top of stable, so it merges cleanly.
  assert _git(github.origin, "rev-parse", "release/v0.0.6^{tree}") == _git(github.origin, "rev-parse", "main^{tree}")
  _git(github.origin, "merge-base", "--is-ancestor", "stable", "release/v0.0.6")
  assert "releases v0.0.6 to everyone on Stable" in pull["body"]
  assert "* changes since v0.0.5\n* a title by @ hand in words\n" in pull["body"]
  # It notifies nobody and marks no other pull request.
  assert "@someone" not in pull["body"] and "/pull/" not in pull["body"]
  assert "@newcomer" not in pull["body"] and "New Contributors" not in pull["body"]
  assert "**Full Changelog**" in pull["body"]
  assert "Not in this release" not in pull["body"]
  assert github.started == [("test.yml", "release/v0.0.6")]

  merged = github.merge(pull["number"])
  release.tag(REPO, merged)

  assert _git(github.origin, "rev-parse", "v0.0.6") == merged
  assert github.started[-1] == ("stable-release.yml", "v0.0.6")


def test_repeating_the_tag_step_continues_the_same_release(github):
  _run_release_to_stable()
  merged = github.merge(100)
  release.tag(REPO, merged)
  github.writes.clear()

  release.tag(REPO, merged)

  assert github.writes == [] and github.started[-1] == ("stable-release.yml", "v0.0.6")


@pytest.mark.parametrize("ref", ["release/stable-1a2b3c4d", "main", "release/v0.0.6-fix"])
def test_merging_any_other_branch_releases_nothing(github, ref):
  github.open_by_hand(ref)
  merged = github.merge(100)
  github.writes.clear()

  release.tag(REPO, merged)

  assert github.writes == [] and github.started == []


def test_a_branch_of_another_repository_never_names_a_version(github):
  _run_release_to_stable()
  github.pulls[0]["head"]["repo"] = {"full_name": "someone/mobius"}
  merged = github.merge(100)
  github.started.clear()

  release.tag(REPO, merged)

  assert github.started == [] and not _git(github.origin, "tag", "--list", "v0.0.6")


def test_a_version_tag_on_another_commit_is_never_moved(github):
  _run_release_to_stable()
  _git(github.origin, "tag", "v0.0.6", "main")
  with pytest.raises(release.Refused, match="already names"):
    release.tag(REPO, github.merge(100))


def test_newer_changes_without_a_tested_image_are_left_out_and_named(github):
  tested = _git(github.origin, "rev-parse", "main")
  github.images[_change(github.origin, "third")] = "failure"
  github.images[_change(github.origin, "fourth")] = None

  assert _run_release_to_stable()["commit"] == tested

  body = github.pulls[0]["body"]
  assert "## Not in this release" in body and "- Add third" in body and "- Add fourth" in body
  assert "Add second" not in body


def test_another_run_updates_the_open_release_and_keeps_what_people_wrote(github):
  _run_release_to_stable()
  start, end = release.OWNER_TEXT
  assert release.owner_text(github.pulls[0]["body"]) == ""
  github.pulls[0]["body"] = f"old\n{start}\n> **Before you update:** back up.\n{end}\nold list"
  before = _git(github.origin, "rev-parse", "release/v0.0.6")
  newest = _change(github.origin, "third")
  github.images[newest] = "success"

  assert _run_release_to_stable() == {"commit": newest, "version": "v0.0.6"}

  (pull,) = github.pulls
  assert pull["head"]["sha"] == _git(github.origin, "rev-parse", "release/v0.0.6")
  _git(github.origin, "merge-base", "--is-ancestor", before, "release/v0.0.6")
  assert _git(github.origin, "rev-parse", "release/v0.0.6^{tree}") == _git(github.origin, "rev-parse", f"{newest}^{{tree}}")
  assert release.owner_text(pull["body"]) == "> **Before you update:** back up."
  assert "old list" not in pull["body"] and newest in pull["body"]
  assert github.started == [("test.yml", "release/v0.0.6")] * 2


def test_an_open_release_with_changes_of_its_own_is_not_overwritten(github):
  _run_release_to_stable()
  own = _change(github.origin, "own", branch="release/v0.0.6")
  github.pulls[0]["head"]["sha"] = own
  github.images[_change(github.origin, "third")] = "success"
  github.writes.clear()

  with pytest.raises(release.Refused, match="changes of its own"):
    _run_release_to_stable()
  assert github.writes == []


def test_names_and_numbers_in_a_title_are_neither_notified_nor_linked(github):
  # Squash subjects of main end in the pull request's number, and some titles
  # carry a handle, a package name or another reference.
  tested = _git(github.origin, "rev-parse", "main")
  _git(github.origin, "checkout", "-q", "main")
  _git(github.origin, "commit", "-q", "--allow-empty", "-m",
       "Share a chat by @handle, see #12 and o/r#13; keep `@codemirror/view #4` (a@b.c) (#3177)")

  assert _run_release_to_stable()["commit"] == tested

  assert (
    "- Share a chat by `@handle`, see `#12` and `o/r#13`; keep `@codemirror/view #4` (a@b.c)\n"
  ) in github.pulls[0]["body"]


def test_a_number_whose_branch_is_left_over_is_skipped_before_the_tests(github):
  # Closed without a merge, or merged with an image that failed: no tag, but the
  # branch stays and cannot be made again.
  _run_release_to_stable()
  github.pulls[0]["state"] = "closed"
  github.images[_change(github.origin, "third")] = "success"

  assert release.choose(REPO, "")["version"] == "v0.0.7"
  with pytest.raises(release.Refused, match="v0.0.6 is taken"):
    release.choose(REPO, "v0.0.6")


@pytest.mark.parametrize("take", [
  lambda g: _git(g.origin, "tag", "v0.0.6", "main"),
  lambda g: g.publish("v0.1.0", _git(g.origin, "rev-parse", "stable")),
])
def test_an_open_release_whose_number_was_used_meanwhile_is_refused(github, take):
  # An urgent fix took the next number by hand while the release was open.
  chosen = _run_release_to_stable()
  take(github)
  github.images[_change(github.origin, "third")] = "success"
  github.writes.clear()

  with pytest.raises(release.Refused, match="#100 is open for v0.0.6.*Close it"):
    release.choose(REPO, "")
  # Also when the number is taken while the browser tests run.
  with pytest.raises(release.Refused, match="Close it"):
    release.propose(REPO, chosen["version"], _git(github.origin, "rev-parse", "main"))
  assert github.writes == []


def _merge_in_one_update(github) -> tuple[str, str]:
  """A release, then another pull request, added to stable by one queue update."""
  _run_release_to_stable()
  approved = github.merge(100)
  github.open_by_hand("later-fix")
  _git(github.origin, "branch", "later-fix", "stable")
  github.pulls[1]["head"]["sha"] = _change(github.origin, "later", branch="later-fix")
  tip = github.merge(101)
  github.built.add(tip)
  github.started.clear()
  github.writes.clear()
  return approved, tip


def test_an_approved_version_that_got_no_image_fails_the_step_and_names_the_tag_to_push(github):
  _, tip = _merge_in_one_update(github)

  with pytest.raises(release.Refused, match=f"git tag v0.0.6 {tip} && git push origin v0.0.6"):
    release.tag(REPO, tip)
  assert github.writes == [] and github.started == []


def test_a_buried_version_that_was_tagged_since_no_longer_fails(github):
  _, tip = _merge_in_one_update(github)
  _git(github.origin, "tag", "v0.0.6", tip)

  release.tag(REPO, tip)
  assert github.writes == []


def test_a_release_of_an_earlier_update_is_not_reported_again(github):
  # It had its own image, so its own run tagged it or failed.
  approved, tip = _merge_in_one_update(github)
  github.built.add(approved)

  release.tag(REPO, tip)
  assert github.writes == []


@pytest.mark.parametrize("prepare, typed, reason", [
  (lambda g: g.images.clear(), "", "No recent commit of main"),
  (lambda g: g.open_by_hand("release/stable-1a2b3c4d"), "", "Another release is open: #100"),
  (lambda g: _change(g.origin, "hotfix", branch="stable"), "", "Stable has changes that main lacks"),
  (lambda g: None, "1.2", "not a version"),
  (lambda g: None, "v0.0.5", "taken or not newer"),
  (lambda g: _git(g.origin, "tag", "v0.1.0", "main"), "v0.1.0", "taken or not newer"),
])
def test_a_run_that_cannot_release_refuses_before_the_tests(github, prepare, typed, reason):
  prepare(github)
  with pytest.raises(release.Refused, match=reason):
    release.choose(REPO, typed)
  assert github.writes == []


def test_with_nothing_new_on_main_there_is_no_release(github):
  _run_release_to_stable()
  github.merge(100)
  with pytest.raises(release.Refused, match="Stable already has everything"):
    release.choose(REPO, "")


def test_an_old_pull_request_from_main_does_not_hold_a_release_up(github):
  github.open_by_hand("main")
  assert _run_release_to_stable()["version"] == "v0.0.6"


def test_a_typed_version_is_used_and_an_open_one_is_not_renamed(github):
  assert _run_release_to_stable("0.1.0")["version"] == "v0.1.0"
  github.images[_change(github.origin, "third")] = "success"
  with pytest.raises(release.Refused, match="v0.1.0 is open as #100"):
    release.choose(REPO, "v0.2.0")


def test_a_number_whose_release_failed_is_skipped():
  taken = {"v0.0.4", "v0.0.5", "v0.0.6", "v0.1.0", "nightly"}
  assert release.next_version(["v0.0.4", "v0.0.5"], taken, "") == "v0.0.7"
  assert release.next_version([], set(), "") == "v0.0.1"
  # Numbers are compared, not text.
  assert release.next_version(["v0.0.9", "v0.0.10"], {"v0.0.9", "v0.0.10"}, "") == "v0.0.11"


def test_a_change_made_only_on_stable_during_the_tests_stops_the_proposal(github):
  chosen = release.choose(REPO, "")
  _change(github.origin, "hotfix", branch="stable")
  with pytest.raises(release.Refused, match="Stable has changes that main lacks"):
    release.propose(REPO, chosen["version"], chosen["commit"])
  assert github.writes == []


def _write(origin: Path, branch: str, text: str) -> str:
  """Replace the same line of the same file, as a fix and its follow-up do."""
  _git(origin, "checkout", "-q", branch)
  (origin / "app.txt").write_text(text)
  _git(origin, "add", "-A")
  _git(origin, "commit", "-q", "-m", text.strip())
  return _git(origin, "rev-parse", "HEAD")


@pytest.mark.parametrize("only_on_stable", [False, True])
def test_a_picked_fix_that_main_changed_again_is_cleared_by_merging_mains_fix(github, only_on_stable):
  origin = github.origin
  fix = _write(origin, "main", "fix\n")
  _write(origin, "stable", "fix\n")
  github.images[fix] = "success"
  assert release.choose(REPO, "")["commit"] == fix
  newest = _write(origin, "main", "fix, changed again\n")
  github.images[newest] = "success"
  with pytest.raises(release.Refused, match="changed the same lines") as refusal:
    release.choose(REPO, "")
  assert "git merge -X theirs <commit>" in str(refusal.value)
  assert newest in str(refusal.value)

  if only_on_stable:
    _change(origin, "hotfix", branch="stable")
  _git(origin, "checkout", "-q", "stable")
  _git(origin, "merge", "-q", "--no-ff", "-X", "theirs", "-m", "main's fix", fix)

  if only_on_stable:
    # The way out never drops a change that main does not have.
    with pytest.raises(release.Refused, match="Stable has changes that main lacks"):
      release.choose(REPO, "")
  else:
    assert _run_release_to_stable() == {"commit": newest, "version": "v0.0.6"}


def _release_by_hand(github, version: str) -> None:
  """An urgent fix, brought to main as well, released while a run is under way."""
  _write(github.origin, "main", "urgent\n")
  github.publish(version, _write(github.origin, "stable", "urgent\n"))


def test_a_merged_version_older_than_a_release_made_meanwhile_is_not_tagged(github):
  _run_release_to_stable()
  _release_by_hand(github, "v0.1.0")
  merged = github.merge(github.pulls[0]["number"])
  github.started.clear()

  with pytest.raises(release.Refused, match="v0.0.6 was merged, but it is not newer than the last release"):
    release.tag(REPO, merged)

  assert _git(github.origin, "tag", "--list", "v0.0.6") == "" and github.started == []


def test_a_started_release_continues_after_a_newer_one(github):
  _run_release_to_stable()
  merged = github.merge(github.pulls[0]["number"])
  release.tag(REPO, merged)
  github.publish("v0.1.0", merged)

  release.tag(REPO, merged)

  assert github.started[-1] == ("stable-release.yml", "v0.0.6")


def test_a_version_overtaken_during_the_tests_is_not_proposed(github):
  _write(github.origin, "main", "urgent\n")
  github.images[_git(github.origin, "rev-parse", "main")] = "success"
  chosen = release.choose(REPO, "")
  github.publish("v0.1.0", _write(github.origin, "stable", "urgent\n"))

  with pytest.raises(release.Refused, match="A release as new as v0.0.6 was made meanwhile"):
    release.propose(REPO, chosen["version"], chosen["commit"])
  assert github.writes == []


def test_starting_a_workflow_waits_for_a_ref_made_a_moment_ago(github):
  waits = []
  github.refused_starts = 2
  release.dispatch(REPO, "stable-release.yml", "v0.0.6", sleep=waits.append)
  assert len(waits) == 2 and github.started == [("stable-release.yml", "v0.0.6")]
  github.refused_starts = release.DISPATCH_TRIES
  with pytest.raises(release.Refused, match="could not be started on v0.0.6: No ref found"):
    release.dispatch(REPO, "stable-release.yml", "v0.0.6", sleep=waits.append)


def test_what_people_wrote_for_owners_opens_the_published_notes(monkeypatch):
  start, end = release.OWNER_TEXT
  pull = {
    "base": {"ref": "stable"}, "merged_at": "now", "merge_commit_sha": SHA,
    "body": f"internal\n{start}\n<!-- a comment -->\nBack up first.\n{end}\nmore",
  }
  monkeypatch.setattr(release, "gh_api", lambda path, *a: json.dumps([pull]))
  monkeypatch.setattr(release, "predecessor", lambda repo, sha: {"version": "v0.9.0"})
  monkeypatch.setattr(release, "generated_notes", lambda *a: "* a change")

  notes = release.release_notes("o/r", "v1.0.0", SHA, RECORD)

  assert notes == f"{release.intent_note(RECORD)}\n\nBack up first.\n\n* a change"
  assert release.read_intent({"body": notes}) == RECORD


@pytest.mark.parametrize("body", [None, "", "no markers", release.OWNER_TEXT[0] + " never closed"])
def test_a_pull_request_without_text_for_owners_adds_nothing(body):
  assert release.owner_text(body) == ""
