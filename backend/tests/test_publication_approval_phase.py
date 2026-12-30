"""Refusal certification is scoped to the confirmed operation's write phase.

A changed confirmation is always refused before any cleanup, resume, claim or
write. ``not_attempted`` then says whether this operation's write phase was
never attempted. It is derived from the ledger, server-owned attempt artifacts
and the confirmation's digest-bound fields; the confirmation's own lifecycle
fields may withhold that certificate but never grant it.
"""

import json

import pytest

from app import github_contributions
from tests.publication_confirmation import post_confirmed
from tests.test_github_routes import (
  _app_token,
  _assert_approval_changed,
  _attempt_paths_exist,
  _forbid_publication_work,
  _frozen,
  _github_state,  # noqa: F401 - autouse credential isolation
  _prepared_existing_pr_update,
  _prepared_standalone_pr,
  _record_bytes,
  _record_file,
  _rewrite_record,
  _write_token,
  github_routes,
)


_CREATE_SUBMITTER = "contribute-button"
_UPDATE_SUBMITTER = "contribute-update-button"


def _ledger(app_id: int, record_id: str) -> dict:
  return json.loads(_record_file(app_id, record_id).read_text())


def _confirm(app_id: int, record_ids: list[str]) -> list[dict]:
  """Freeze exactly what the ledger shows now, as an honest app displays it."""
  return [_frozen(_ledger(app_id, record_id)) for record_id in record_ids]


def _publish_create(record: dict, number: int) -> None:
  """A settled create publication of this record's reviewed head."""
  record.update({
    "status": "open",
    "publication_stage": "ready",
    "url": f"https://github.com/{record['repo']}/pull/{number}",
    "number": number,
    "head_repository": record["repo"],
    "last_submit_stage": "pushed",
    "last_submit_push_sha": record["plan"]["head_sha"],
  })


def _claimed_by(record: dict, submitter: str) -> None:
  """Leave the exact claim digest one operation writes at its claim."""
  record["submitter"] = submitter
  record["submit_started_at"] = "2026-10-02T00:00:00Z"
  record["personal_submit_input_sha256"] = (
    github_contributions._personal_publication_input_sha256({
      **record, "status": "submitting", "submitter": submitter,
    })
  )


def _post_one(client, app_token, app_id, record_id, route, expected):
  suffix = "submit" if route == "submit" else "update-existing"
  return post_confirmed(client,
    f"/api/github/contributions/{app_id}/{record_id}/{suffix}",
    headers={"Authorization": f"Bearer {app_token}"},
    json={"expected_record": expected},
  )


def _assert_refused_without_effect(
  response, app_id, record_ids, before, calls, *, changed, not_attempted,
  attempts=None,
):
  detail = _assert_approval_changed(
    response, changed=changed, not_attempted=not_attempted,
  )
  assert calls == []
  assert _record_bytes(app_id, record_ids) == before
  assert _attempt_paths_exist(app_id, record_ids) == (
    attempts if attempts is not None else [False] * len(record_ids)
  )
  return detail


@pytest.fixture
def github_app(client, owner_token):
  _write_token(login="octocat")
  return _app_token(client, owner_token, github_access=True)


# --- the current phase is still unsent -----------------------------------


def test_update_existing_refusal_is_unsent_when_its_head_was_already_public(
  client, github_app, monkeypatch,
):
  app_id, app_token = github_app
  record_id = "phase-update-public-head"
  _prepared_existing_pr_update(app_id, record_id)
  _rewrite_record(app_id, record_id, lambda r: r.update({
    "last_submit_stage": "pushed",
    "last_submit_push_sha": r["plan"]["head_sha"],
  }))
  [confirmed] = _confirm(app_id, [record_id])
  _rewrite_record(
    app_id, record_id, lambda r: r["plan"].update({"title": "Changed"}),
  )
  before = _record_bytes(app_id, [record_id])
  calls = _forbid_publication_work(monkeypatch)

  response = _post_one(
    client, app_token, app_id, record_id, "update", confirmed,
  )

  _assert_refused_without_effect(
    response, app_id, [record_id], before, calls,
    changed=[record_id], not_attempted=True,
  )


# --- a record that moved, or may have, since it was confirmed -------------


@pytest.mark.parametrize("forged_status", [None, "open", "draft", "merged"])
def test_a_record_published_after_confirmation_is_never_unsent(
  client, github_app, monkeypatch, forged_status,
):
  """Neither the honest nor a forged confirmation lifecycle grants certainty."""
  app_id, app_token = github_app
  record_id = f"phase-late-publish-{forged_status or 'honest'}"
  _prepared_standalone_pr(app_id, record_id)
  [confirmed] = _confirm(app_id, [record_id])
  if forged_status is not None:
    confirmed["status"] = forged_status
  _rewrite_record(app_id, record_id, lambda r: _publish_create(r, 83))
  before = _record_bytes(app_id, [record_id])
  calls = _forbid_publication_work(monkeypatch)

  response = _post_one(
    client, app_token, app_id, record_id, "submit", confirmed,
  )

  # Its public identity is bound, so the late publication is a change.
  _assert_refused_without_effect(
    response, app_id, [record_id], before, calls,
    changed=[record_id], not_attempted=False,
  )


def test_honest_prepared_confirmation_withholds_without_a_claim_digest(
  client, github_app, monkeypatch,
):
  """A record confirmed private but now public withholds even with no claim."""
  app_id, app_token = github_app
  record_id = "phase-now-public"
  _prepared_existing_pr_update(app_id, record_id)
  [confirmed] = _confirm(app_id, [record_id])
  _rewrite_record(app_id, record_id, lambda r: (
    r.update({"status": "open"}), r["plan"].update({"title": "Changed"}),
  ))
  before = _record_bytes(app_id, [record_id])
  calls = _forbid_publication_work(monkeypatch)

  response = _post_one(
    client, app_token, app_id, record_id, "update", confirmed,
  )

  _assert_refused_without_effect(
    response, app_id, [record_id], before, calls,
    changed=[record_id], not_attempted=False,
  )


@pytest.mark.parametrize("uncertainty", [
  "personal_receipt", "relay_claim", "relay_request",
])
def test_an_attempt_artifact_withholds_certification(
  client, github_app, monkeypatch, uncertainty,
):
  app_id, app_token = github_app
  record_id = f"phase-artifact-{uncertainty}"
  _prepared_standalone_pr(app_id, record_id)
  [confirmed] = _confirm(app_id, [record_id])
  runtime = github_routes.contribution_runtime
  path_for = {
    "personal_receipt": runtime.personal_attempt_path,
    "relay_claim": runtime.relay_claim_path,
    "relay_request": runtime.relay_request_path,
  }[uncertainty]
  path_for(app_id, record_id, create_parent=True).write_text("{}")
  _rewrite_record(
    app_id, record_id, lambda r: r["plan"].update({"title": "Changed"}),
  )
  before = _record_bytes(app_id, [record_id])
  calls = _forbid_publication_work(monkeypatch)

  response = _post_one(
    client, app_token, app_id, record_id, "submit", confirmed,
  )

  _assert_refused_without_effect(
    response, app_id, [record_id], before, calls,
    changed=[record_id], not_attempted=False,
    attempts=[uncertainty == "personal_receipt"],
  )


# --- possibly written current-phase attempts -----------------------------


def test_bound_action_keeps_a_reprepared_row_in_the_confirmed_phase(
  client, github_app, monkeypatch,
):
  """A row re-prepared for another action still answers for the confirmed one."""
  app_id, app_token = github_app
  record_id = "phase-reprepared-action"
  _prepared_standalone_pr(app_id, record_id)
  [confirmed] = _confirm(app_id, [record_id])

  def reprepared_after_push(record):
    record["plan"]["action"] = "pr_update"
    record["last_submit_stage"] = "pushed"
    record["last_submit_push_sha"] = record["plan"]["head_sha"]

  _rewrite_record(app_id, record_id, reprepared_after_push)
  before = _record_bytes(app_id, [record_id])
  calls = _forbid_publication_work(monkeypatch)

  response = _post_one(
    client, app_token, app_id, record_id, "submit", confirmed,
  )

  _assert_refused_without_effect(
    response, app_id, [record_id], before, calls,
    changed=[record_id], not_attempted=False,
  )


@pytest.mark.parametrize("forged_status", [None, "open", "submitting"])
def test_pushed_create_branch_is_never_unsent(
  client, github_app, monkeypatch, forged_status,
):
  """A new PR's head on GitHub can only be this proposal's write."""
  app_id, app_token = github_app
  record_id = f"phase-pushed-create-{forged_status or 'honest'}"
  _prepared_standalone_pr(app_id, record_id)
  [confirmed] = _confirm(app_id, [record_id])
  _rewrite_record(app_id, record_id, lambda r: r.update({
    "last_submit_stage": "pushed",
    "last_submit_push_sha": r["plan"]["head_sha"],
    "last_submit_error": "GitHub could not open the pull request.",
    "plan": {**r["plan"], "title": "Changed title"},
  }))
  if forged_status is not None:
    # Forge the whole lifecycle to look untouched; bound fields stay honest.
    confirmed = {
      **confirmed, "status": forged_status,
      "last_submit_stage": None, "last_submit_push_sha": None,
    }
  before = _record_bytes(app_id, [record_id])
  calls = _forbid_publication_work(monkeypatch)

  response = _post_one(
    client, app_token, app_id, record_id, "submit", confirmed,
  )

  _assert_refused_without_effect(
    response, app_id, [record_id], before, calls,
    changed=[record_id], not_attempted=False,
  )


@pytest.mark.parametrize("forged_status", [None, "open"])
def test_update_pushed_after_its_own_claim_is_never_unsent(
  client, github_app, monkeypatch, forged_status,
):
  """A failed update that pushed keeps its claim digest even without a receipt."""
  app_id, app_token = github_app
  record_id = f"phase-pushed-update-{forged_status or 'honest'}"
  _prepared_existing_pr_update(app_id, record_id)
  [confirmed] = _confirm(app_id, [record_id])
  if forged_status is not None:
    confirmed["status"] = forged_status

  def pushed_then_failed(record):
    _claimed_by(record, _UPDATE_SUBMITTER)
    record.update({
      "status": "prepared",
      "last_submit_stage": "pushed",
      "last_submit_push_sha": record["plan"]["head_sha"],
      "last_submit_error": "GitHub refused the title edit.",
    })
    record["plan"]["body_draft"] += "\n\nA later edit."

  _rewrite_record(app_id, record_id, pushed_then_failed)
  before = _record_bytes(app_id, [record_id])
  calls = _forbid_publication_work(monkeypatch)

  response = _post_one(
    client, app_token, app_id, record_id, "update", confirmed,
  )

  _assert_refused_without_effect(
    response, app_id, [record_id], before, calls,
    changed=[record_id], not_attempted=False,
  )


@pytest.mark.parametrize("stage", ["push_pending", "push_ambiguous"])
def test_update_with_an_unsettled_push_is_never_unsent(
  client, github_app, monkeypatch, stage,
):
  app_id, app_token = github_app
  record_id = f"phase-unsettled-{stage}"
  _prepared_existing_pr_update(app_id, record_id)
  _rewrite_record(app_id, record_id, lambda r: r.update({
    "last_submit_stage": stage,
    "last_submit_push_sha": r["plan"]["head_sha"],
  }))
  [confirmed] = _confirm(app_id, [record_id])
  _rewrite_record(
    app_id, record_id, lambda r: r["plan"].update({"title": "Changed"}),
  )
  before = _record_bytes(app_id, [record_id])
  calls = _forbid_publication_work(monkeypatch)

  response = _post_one(
    client, app_token, app_id, record_id, "update", confirmed,
  )

  _assert_refused_without_effect(
    response, app_id, [record_id], before, calls,
    changed=[record_id], not_attempted=False,
  )


@pytest.mark.parametrize("pushed", ["confirmed_head", "normalized_head"])
def test_normalized_head_is_refused_and_never_folded_into_unsent(
  client, github_app, monkeypatch, pushed,
):
  """Attribution normalization moves the head; it is a change, never a match."""
  app_id, app_token = github_app
  record_id = f"phase-normalized-{pushed}"
  _prepared_standalone_pr(app_id, record_id)
  [confirmed] = _confirm(app_id, [record_id])
  confirmed_head = confirmed["plan"]["head_sha"]
  normalized_head = "9" * 40

  def normalized_then_failed(record):
    _claimed_by(record, _CREATE_SUBMITTER)
    record["status"] = "prepared"
    record["plan"] = {**record["plan"], "head_sha": normalized_head}
    record["head_sha"] = normalized_head
    record["last_submit_stage"] = "pushed"
    record["last_submit_push_sha"] = (
      normalized_head if pushed == "normalized_head" else confirmed_head
    )

  _rewrite_record(app_id, record_id, normalized_then_failed)
  before = _record_bytes(app_id, [record_id])
  calls = _forbid_publication_work(monkeypatch)

  response = _post_one(
    client, app_token, app_id, record_id, "submit", confirmed,
  )

  detail = _assert_refused_without_effect(
    response, app_id, [record_id], before, calls,
    changed=[record_id], not_attempted=False,
  )
  assert detail["record"]["plan"]["head_sha"] == normalized_head


def test_settled_prepush_failure_of_this_operation_stays_unsent(
  client, github_app, monkeypatch,
):
  """A claim alone, settled before any push, is not a possible public write."""
  app_id, app_token = github_app
  record_id = "phase-prepush-failure"
  _prepared_standalone_pr(app_id, record_id)
  [confirmed] = _confirm(app_id, [record_id])

  def failed_before_push(record):
    _claimed_by(record, _CREATE_SUBMITTER)
    record["last_submit_error"] = "Nothing was pushed."
    record["plan"]["title"] = "Changed title"

  _rewrite_record(app_id, record_id, failed_before_push)
  before = _record_bytes(app_id, [record_id])
  calls = _forbid_publication_work(monkeypatch)

  response = _post_one(
    client, app_token, app_id, record_id, "submit", confirmed,
  )

  _assert_refused_without_effect(
    response, app_id, [record_id], before, calls,
    changed=[record_id], not_attempted=True,
  )


# --- wire contract ------------------------------------------------------


def test_status_capability_still_advertises_the_shared_field_constant(
  client, auth,
):
  response = client.get("/api/github/status", headers=auth)
  assert response.status_code == 200, response.text
  assert response.json()["frozen_publication_binding"] == {
    "record_fields": list(github_contributions.PUBLICATION_APPROVAL_FIELDS),
  }
  assert "status" not in github_contributions.PUBLICATION_APPROVAL_FIELDS
  assert "submitter" not in github_contributions.PUBLICATION_APPROVAL_FIELDS


def test_a_matching_confirmed_send_is_unaffected_by_certification():
  """Certification runs only on a refusal; a matching confirmation passes."""
  record = {"id": "matching", "plan": {"action": "pr"}}
  assert github_contributions._assert_publication_approval(
    app_id=1, records=[record], expected={"matching": _frozen(record)},
    phase_actions=frozenset({"pr"}), submitter=_CREATE_SUBMITTER,
  ) is None


# --- every publication route requires the confirmation --------------------


def _staged_for(route: str, app_id: int) -> list[str]:
  record_id = f"unconfirmed-{route}"
  stage = _prepared_standalone_pr if route == "submit" else _prepared_existing_pr_update
  stage(app_id, record_id)
  return [record_id]


def _post_without_confirmation(client, app_token, app_id, route, record_ids):
  """Exactly what an older caller sends: the request, no confirmation."""
  return client.post(
    f"/api/github/contributions/{app_id}/{record_ids[0]}/{route}",
    headers={"Authorization": f"Bearer {app_token}"},
    json={},
  )


@pytest.mark.parametrize("route", ["submit", "update-existing"])
def test_a_send_without_the_confirmed_record_is_refused_before_any_write(
  client, github_app, monkeypatch, route,
):
  app_id, app_token = github_app
  record_ids = _staged_for(route, app_id)
  before = _record_bytes(app_id, record_ids)
  calls = _forbid_publication_work(monkeypatch)

  response = _post_without_confirmation(
    client, app_token, app_id, route, record_ids,
  )

  assert response.status_code == 400, response.text
  detail = response.json()["detail"]
  assert detail["code"] == "confirmation_required"
  assert "Update Contribute" in detail["message"]
  assert calls == []
  assert _record_bytes(app_id, record_ids) == before
  assert _attempt_paths_exist(app_id, record_ids) == [False] * len(record_ids)


def test_an_open_pull_request_this_send_updated_is_never_unsent(monkeypatch):
  """The confirmed record names the public pull request, so only this send's own claim says it reached GitHub."""
  monkeypatch.setattr(github_contributions, "_attempt_artifacts_exist", lambda *_args: False)
  confirmed = {"id": "r1", "type": "pr", "repo": "o/r", "status": "open", "url": "https://github.com/o/r/pull/5",
               "number": 5, "plan": {"action": "pr_update", "head_sha": "a" * 40, "title": "T"}}

  def never_attempted(record):
    return github_contributions._row_never_attempted(
      1, record, confirmed, phase_actions=frozenset({"pr_update"}), submitter="contribute-update-button")

  claimed = dict(confirmed)
  _claimed_by(claimed, "contribute-update-button")
  assert never_attempted(claimed) is False
  assert never_attempted(confirmed) is True
