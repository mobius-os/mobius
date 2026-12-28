"""Unexpected Send failures are mapped by signed phase, with one outcome event."""
import json

import pytest
from fastapi import HTTPException

from app.routes import github as routes
from tests.publication_confirmation import post_confirmed
from tests.test_github_routes import (
  _app_token,
  _prepared_new_stack,
  _prepared_real_review,
  _write_contribution,
  _write_token,
)


@pytest.fixture
def events(monkeypatch):
  seen = []
  monkeypatch.setattr(routes.activity, "log_event", lambda ev, **fields: seen.append({"ev": ev, **fields}))
  return seen


def _quiet_source(monkeypatch):
  monkeypatch.setattr(routes, "_assert_personal_publication_source", lambda *_a, **_k: "exact")
  monkeypatch.setattr(routes, "_equivalence_source_repo", lambda _r: None)
  async def no_witness(*_a, **_k): return None
  monkeypatch.setattr(routes, "_record_pending_equivalence_locked", no_witness)


def _crash_after(phase):
  def publish(record, _diff, *, attempt_event, **_kwargs):
    if phase:
      attempt_event(phase, {"action": "create_pr", "head_sha": record["plan"]["head_sha"]}, {})
    raise RuntimeError("connection reset after GitHub accepted the request")
  return publish


def _assert_event(event, *, action, phase, status, code, certainty):
  assert event["ev"] == "contribution_publication_outcome"
  assert {k: event[k] for k in ("action", "phase", "status", "code", "certainty")} == {
    "action": action, "phase": phase, "status": status, "code": code, "certainty": certainty,
  }
  assert len(event["attempt_id"]) == 16
  # Content-free: no public text, patch, path, credential or Git output.
  assert set(event) == {"ev", "app_id", "attempt_id", "action", "phase", "code", "status", "certainty"}


@pytest.mark.parametrize("phase,status,code,certainty,retained", [
  (None, 500, "publication_failed", "none", False),
  ("branch_published", 503, "publication_unconfirmed", "unknown", True),
  ("pr_ambiguous", 503, "publication_unconfirmed", "unknown", True),
])
def test_submit_unexpected_failure_is_definite_only_before_a_public_effect(
  client, owner_token, monkeypatch, events, phase, status, code, certainty, retained,
):
  _write_token(login="octocat", user_id=42)
  app_id, _ = _app_token(client, owner_token, github_access=True)
  _repo, record, _diff = _prepared_real_review(app_id, f"generic-{phase}")
  _quiet_source(monkeypatch)
  monkeypatch.setattr(routes, "_submit_prepared_pr", _crash_after(phase))
  response = post_confirmed(client,
    f"/api/github/contributions/{app_id}/{record['id']}/submit",
    headers={"Authorization": f"Bearer {owner_token}"},
  )
  assert response.status_code == status, response.text
  detail = response.json()["detail"]
  assert detail["code"] == code and detail["record"]["last_submit_error_code"] == code
  if retained:
    assert detail["message"] == routes._PUBLICATION_UNCONFIRMED
  path, _ = routes._record_paths(app_id, record["id"])
  receipt = routes._read_personal_attempt(path, app_id=app_id, record_id=record["id"])
  assert (receipt is not None) is retained
  [event] = events
  _assert_event(event, action="submit", phase=phase or "armed", status=status, code=code,
                certainty=certainty)


def test_successful_submit_logs_one_settled_effect(client, owner_token, monkeypatch, events):
  _write_token(login="octocat", user_id=42)
  app_id, _ = _app_token(client, owner_token, github_access=True)
  _repo, record, _diff = _prepared_real_review(app_id, "generic-success")
  _quiet_source(monkeypatch)
  url = "https://github.com/mobius-os/app-demo/pull/5"
  monkeypatch.setattr(routes, "_submit_prepared_pr", lambda *_a, **_k: (url, 5, {}))
  response = post_confirmed(client,
    f"/api/github/contributions/{app_id}/{record['id']}/submit",
    headers={"Authorization": f"Bearer {owner_token}"},
  )
  assert response.status_code == 200, response.text
  [event] = events
  _assert_event(event, action="submit", phase="complete", status=200, code="", certainty="effect")


@pytest.mark.parametrize("phase,status,code", [
  (None, 500, "publication_failed"),
  ("push_pending", 503, "publication_unconfirmed"),
])
def test_update_existing_has_submits_uncertainty_branch(
  client, owner_token, monkeypatch, events, phase, status, code,
):
  _write_token(login="octocat", user_id=42)
  app_id, _ = _app_token(client, owner_token, github_access=True)
  _repo, record, diff = _prepared_real_review(app_id, f"update-{phase}")
  record.update(number=9, url="https://github.com/mobius-os/app-demo/pull/9",
                head_repository="octocat/app-demo")
  record["plan"].update(action="pr_update",
                        pr_metadata={"old_title": record["plan"]["title"],
                                     "old_body": record["plan"]["body_draft"]})
  _write_contribution(app_id, record["id"], record, diff)
  _quiet_source(monkeypatch)
  monkeypatch.setattr(routes, "_autopilot_live_target", lambda *_a: {
    "error": None, "head_sha": record["plan"]["base_sha"], "base_branch": "main",
    "title": record["plan"]["title"], "body": record["plan"]["body_draft"],
  })
  monkeypatch.setattr(routes, "_assert_reviewed_update_contains_live_head", lambda *_a: None)
  monkeypatch.setattr(routes, "_submit_prepared_pr", _crash_after(phase))
  response = post_confirmed(client,
    f"/api/github/contributions/{app_id}/{record['id']}/update-existing",
    headers={"Authorization": f"Bearer {owner_token}"}, json={},
  )
  assert response.status_code == status, response.text
  assert response.json()["detail"]["code"] == code
  if status == 503:
    assert response.json()["detail"]["message"] == routes._PUBLICATION_UNCONFIRMED
  [event] = events
  assert event["action"] == "update_existing" and event["code"] == code


def test_partial_stack_success_is_kept_and_only_the_unsent_layer_is_uncertain(
  client, owner_token, monkeypatch, events,
):
  _write_token(login="octocat", user_id=42)
  app_id, _ = _app_token(client, owner_token, github_access=True)
  record_ids, _records = _prepared_new_stack(app_id, "partial-generic")
  _quiet_source(monkeypatch)
  monkeypatch.setattr(routes, "_preflight_prepared_stack", lambda *_a, **_k: None)
  calls = []
  def publish(record, _diff, *, attempt_event, **_kwargs):
    calls.append(record["id"])
    if record["id"] == record_ids[0]:
      return "https://github.com/mobius-os/mobius/pull/31", 31, {}
    return _crash_after("branch_published")(record, _diff, attempt_event=attempt_event)
  monkeypatch.setattr(routes, "_submit_prepared_pr", publish)
  response = post_confirmed(client,
    f"/api/github/contributions/{app_id}/submit-stack",
    headers={"Authorization": f"Bearer {owner_token}"},
    json={"record_ids": record_ids, "publication_stage": "draft"},
  )
  assert response.status_code == 503, response.text
  detail = response.json()["detail"]
  assert detail["code"] == "publication_unconfirmed"
  statuses = {row["id"]: row["status"] for row in detail["records"]}
  assert statuses[record_ids[0]] in {"draft", "open"}
  assert calls == record_ids
  assert [(e["action"], e["certainty"]) for e in events] == [
    ("submit_stack", "effect"), ("submit_stack", "unknown"),
  ]
  # The settled parent's receipt is gone; only the uncertain child keeps one.
  kept = [routes._read_personal_attempt(routes._record_paths(app_id, rid)[0], app_id=app_id, record_id=rid)
          for rid in record_ids]
  assert kept[0] is None and kept[1]["phase"] == "branch_published"


def test_armed_screenshot_send_failure_is_unconfirmed_and_keeps_its_receipt(
  client, owner_token, monkeypatch, events,
):
  """Approved images may already be public before the first code-push phase."""
  _write_token(login="octocat", user_id=42)
  app_id, _ = _app_token(client, owner_token, github_access=True)
  _repo, record, diff = _prepared_real_review(app_id, "armed-screenshots")
  record["plan"]["screenshots"] = [{"name": "after.png", "sha256": "f" * 64, "alt": "After"}]
  record["plan"]["body_draft"] += "\n\n![After](screenshot:after.png)"
  _write_contribution(app_id, record["id"], record, diff)
  _quiet_source(monkeypatch)
  monkeypatch.setattr(routes, "_submit_prepared_pr", _crash_after(None))
  response = post_confirmed(client,
    f"/api/github/contributions/{app_id}/{record['id']}/submit",
    headers={"Authorization": f"Bearer {owner_token}"},
  )
  assert response.status_code == 503, response.text
  assert response.json()["detail"]["code"] == "publication_unconfirmed"
  path, _ = routes._record_paths(app_id, record["id"])
  receipt = routes._read_personal_attempt(path, app_id=app_id, record_id=record["id"])
  assert receipt is not None and receipt["phase"] == "armed"
  [event] = events
  assert event["certainty"] == "unknown"


def _accepted(phase="complete"):
  url = "https://github.com/mobius-os/app-demo/pull/5"
  def publish(record, _diff, *, attempt_event, **_kwargs):
    attempt_event(phase, {"action": "create_pr", "url": url, "number": 5,
                          "head_sha": record["plan"]["head_sha"]}, {})
    return url, 5, {}
  return publish


@pytest.mark.parametrize("route,writer", [
  ("submit", "_mark_submit_success"), ("update-existing", "_mark_existing_pr_update_success"),
])
def test_failed_final_ledger_write_is_unconfirmed_and_keeps_the_receipt(
  client, owner_token, monkeypatch, events, route, writer,
):
  _write_token(login="octocat", user_id=42)
  app_id, _ = _app_token(client, owner_token, github_access=True)
  record_id = f"ledger-fail-{route}"
  _repo, record, diff = _prepared_real_review(app_id, record_id)
  if route == "update-existing":
    _as_update(app_id, record, diff, monkeypatch)
  _quiet_source(monkeypatch)
  monkeypatch.setattr(routes, "_submit_prepared_pr", _accepted())
  def full_disk(**_kwargs): raise OSError("no space left on device")
  monkeypatch.setattr(routes, writer, full_disk)
  response = post_confirmed(
    client, f"/api/github/contributions/{app_id}/{record_id}/{route}",
    headers={"Authorization": f"Bearer {owner_token}"}, json={},
  )
  assert response.status_code == 503, response.text
  detail = response.json()["detail"]
  assert detail["code"] == "publication_unconfirmed" and detail["number"] == 5
  path, _ = routes._record_paths(app_id, record_id)
  receipt = routes._read_personal_attempt(path, app_id=app_id, record_id=record_id)
  assert receipt is not None and receipt["phase"] == "complete"
  assert json.loads(path.read_text())["status"] == "submitting"  # nothing rolled back
  [event] = events
  assert event["certainty"] == "unknown" and event["status"] == 503


@pytest.mark.parametrize("route", ["submit", "update-existing"])
def test_failed_receipt_retirement_never_reports_a_durable_success_as_failed(
  client, owner_token, monkeypatch, events, route,
):
  _write_token(login="octocat", user_id=42)
  app_id, _ = _app_token(client, owner_token, github_access=True)
  record_id = f"retire-fail-{route}"
  _repo, record, diff = _prepared_real_review(app_id, record_id)
  if route == "update-existing":
    _as_update(app_id, record, diff, monkeypatch)
  _quiet_source(monkeypatch)
  monkeypatch.setattr(routes, "_submit_prepared_pr", _accepted())
  def stuck(_self): raise OSError("read-only file system")
  monkeypatch.setattr(routes._PersonalAttemptOwner, "settle", stuck)
  response = post_confirmed(
    client, f"/api/github/contributions/{app_id}/{record_id}/{route}",
    headers={"Authorization": f"Bearer {owner_token}"}, json={},
  )
  assert response.status_code == 200, response.text
  assert response.json()["number"] == 5
  [event] = events
  assert event["certainty"] == "effect"


def _as_update(app_id, record, diff, monkeypatch):
  record.update(number=5, url="https://github.com/mobius-os/app-demo/pull/5",
                head_repository="octocat/app-demo")
  record["plan"].update(action="pr_update",
                        pr_metadata={"old_title": record["plan"]["title"],
                                     "old_body": record["plan"]["body_draft"]})
  _write_contribution(app_id, record["id"], record, diff)
  monkeypatch.setattr(routes, "_autopilot_live_target", lambda *_a: {
    "error": None, "head_sha": record["plan"]["base_sha"], "base_branch": "main",
    "title": record["plan"]["title"], "body": record["plan"]["body_draft"],
  })
  monkeypatch.setattr(routes, "_assert_reviewed_update_contains_live_head", lambda *_a: None)


def _screenshot_review(app_id, record_id):
  _repo, record, diff = _prepared_real_review(app_id, record_id)
  record["plan"]["screenshots"] = [{"name": "after.png", "sha256": "f" * 64, "alt": "After"}]
  record["plan"]["body_draft"] += "\n\n![After](screenshot:after.png)"
  _write_contribution(app_id, record["id"], record, diff)
  return record


def _known_after_upload(record, _diff, **_kwargs):
  # The real sender raises this after the image push, while still armed
  # (see test_a_failed_public_readback_follows_a_real_image_push).
  from app.contribution_errors import ContributionSubmitError
  raise ContributionSubmitError(
    "The screenshots were uploaded, but GitHub does not serve them publicly. The code was not sent.",
    code="screenshot_not_public",
    record_patch={"last_submit_screenshots": {"repo": "octocat/app-demo", "commit": "c" * 40}},
  )


def test_known_screenshot_error_after_upload_is_unconfirmed_and_keeps_its_receipt(
  client, owner_token, monkeypatch, events,
):
  _write_token(login="octocat", user_id=42)
  app_id, _ = _app_token(client, owner_token, github_access=True)
  record = _screenshot_review(app_id, "known-screenshot")
  _quiet_source(monkeypatch)
  monkeypatch.setattr(routes, "_submit_prepared_pr", _known_after_upload)
  response = post_confirmed(client,
    f"/api/github/contributions/{app_id}/{record['id']}/submit",
    headers={"Authorization": f"Bearer {owner_token}"},
  )
  assert response.status_code == 503, response.text
  detail = response.json()["detail"]
  assert detail["code"] == "publication_unconfirmed"
  assert detail["cause_code"] == "screenshot_not_public"
  assert detail["message"] == routes._PUBLICATION_UNCONFIRMED  # never "not sent"
  saved = detail["record"]
  assert saved["last_submit_error_code"] == "publication_unconfirmed"
  assert "screenshot_not_public" in saved["last_submit_error_detail"]
  # The upload witness is kept so a later Send reuses the same images.
  assert saved["last_submit_screenshots"]["commit"] == "c" * 40
  path, _ = routes._record_paths(app_id, record["id"])
  receipt = routes._read_personal_attempt(path, app_id=app_id, record_id=record["id"])
  assert receipt is not None and receipt["phase"] == "armed"
  [event] = events
  assert event["certainty"] == "unknown" and event["code"] == "publication_unconfirmed"


def test_known_error_without_any_possible_effect_keeps_its_precise_answer(
  client, owner_token, monkeypatch, events,
):
  from app.contribution_errors import ContributionSubmitError
  _write_token(login="octocat", user_id=42)
  app_id, _ = _app_token(client, owner_token, github_access=True)
  _repo, record, _diff = _prepared_real_review(app_id, "known-plain")
  _quiet_source(monkeypatch)
  def refuse(*_a, **_k):
    raise ContributionSubmitError("Upstream moved. Nothing was sent.", code="upstream_conflict")
  monkeypatch.setattr(routes, "_submit_prepared_pr", refuse)
  response = post_confirmed(client,
    f"/api/github/contributions/{app_id}/{record['id']}/submit",
    headers={"Authorization": f"Bearer {owner_token}"},
  )
  assert response.status_code == 409 and response.json()["detail"]["code"] == "upstream_conflict"
  assert "cause_code" not in response.json()["detail"]
  path, _ = routes._record_paths(app_id, record["id"])
  assert routes._read_personal_attempt(path, app_id=app_id, record_id=record["id"]) is None
  [event] = events
  assert event["certainty"] == "none"


def test_fresh_signed_preupload_refusal_releases_without_dispatch(
  client, owner_token, monkeypatch, events,
):
  from app.contribution_errors import ContributionSubmitError
  _write_token(login="octocat", user_id=42)
  app_id, _ = _app_token(client, owner_token, github_access=True)
  _repo, record, _diff = _prepared_real_review(app_id, "preupload-proof")
  record["plan"]["screenshots"] = [{"name": "header"}]
  _write_contribution(app_id, record["id"], record, _diff)
  _quiet_source(monkeypatch)
  calls = []
  def refuse(_record, _diff, *, attempt_event, **_kwargs):
    calls.append("preflight")
    attempt_event("preupload_refused", {"action": "screenshot_private_fork",
      "repo": _record["plan"]["repo"], "branch": _record["plan"]["branch"]}, {})
    raise ContributionSubmitError("Private fork refused.", code="screenshot_private_fork")
  monkeypatch.setattr(routes, "_submit_prepared_pr", refuse)
  response = post_confirmed(client,
    f"/api/github/contributions/{app_id}/{record['id']}/submit",
    headers={"Authorization": f"Bearer {owner_token}"},
  )
  assert response.status_code == 409, response.text
  assert response.json()["detail"]["code"] == "screenshot_private_fork"
  assert calls == ["preflight"]
  path, _ = routes._record_paths(app_id, record["id"])
  assert routes._read_personal_attempt(path, app_id=app_id, record_id=record["id"]) is None
  assert events[0]["certainty"] == "none"


def test_a_normalized_execution_cannot_sign_a_preupload_refusal(
  client, owner_token, monkeypatch,
):
  _write_token(login="octocat", user_id=42)
  app_id, _ = _app_token(client, owner_token, github_access=True)
  _repo, record, _diff = _prepared_real_review(app_id, "preupload-partial")
  # The same screenshot plan the accepted proof has: only the execution differs.
  record["plan"]["screenshots"] = [{"name": "header"}]
  _write_contribution(app_id, record["id"], record, _diff)
  _quiet_source(monkeypatch)
  calls = []
  def refuse(_record, _diff, *, attempt_event, **_kwargs):
    calls.append("preflight")
    attempt_event("normalizing", {"action": "normalize"}, {})
    attempt_event("preupload_refused", {"action": "screenshot_private_fork",
      "repo": _record["plan"]["repo"], "branch": _record["plan"]["branch"]}, {})
    raise AssertionError("an unprovable refusal must not be signed")
  monkeypatch.setattr(routes, "_submit_prepared_pr", refuse)
  response = post_confirmed(client,
    f"/api/github/contributions/{app_id}/{record['id']}/submit",
    headers={"Authorization": f"Bearer {owner_token}"},
  )
  assert calls == ["preflight"]
  assert response.status_code == 503 and "publication_unconfirmed" in response.text, response.text
  path, _ = routes._record_paths(app_id, record["id"])
  assert routes._read_personal_attempt(path, app_id=app_id, record_id=record["id"])["phase"] == "normalizing"


def test_only_the_arming_execution_can_sign_a_preupload_refusal(client, owner_token):
  from app.contribution_errors import ContributionSubmitError
  _write_token(login="octocat", user_id=42)
  app_id, _ = _app_token(client, owner_token, github_access=True)
  _repo, record, _diff = _prepared_real_review(app_id, "preupload-replay")
  record["plan"]["screenshots"] = [{"name": "header"}]
  path, _ = routes._record_paths(app_id, record["id"])
  claimed = {**record, "status": "submitting", "submitter": "test-submit"}
  claimed["personal_submit_input_sha256"] = routes._personal_publication_input_sha256(claimed)
  routes._write_record(path, claimed)
  owner = lambda: routes._PersonalAttemptOwner(app_id=app_id, record_id=record["id"],
    record_path=path, claimed=claimed, action_input={"action": "test-submit"})
  refusal = {"action": "screenshot_private_fork",
             "repo": claimed["plan"]["repo"], "branch": claimed["plan"]["branch"]}
  armed = owner()
  armed.arm_claim()
  # A later execution replaying the same armed receipt does not know its history.
  with pytest.raises(ContributionSubmitError) as raised:
    owner().event("preupload_refused", refusal, {})
  assert raised.value.code == "publication_unconfirmed"
  assert routes._read_personal_attempt(path, app_id=app_id, record_id=record["id"])["phase"] == "armed"
  armed.event("preupload_refused", refusal, {})
  assert routes._read_personal_attempt(path, app_id=app_id, record_id=record["id"])["phase"] == "preupload_refused"


@pytest.mark.parametrize("damage", [None, "missing", "wrong", "stale", "partial"])
def test_crash_recovery_requires_exact_signed_preupload_proof_and_fresh_send(
  client, owner_token, monkeypatch, damage,
):
  _write_token(login="octocat", user_id=42)
  app_id, _ = _app_token(client, owner_token, github_access=True)
  _repo, record, _diff = _prepared_real_review(app_id, f"crash-proof-{damage}")
  record["plan"]["screenshots"] = [{"name": "header"}]
  path, _ = routes._record_paths(app_id, record["id"])
  claimed = {**record, "status": "submitting", "submitter": "test-submit"}
  claimed["personal_submit_input_sha256"] = routes._personal_publication_input_sha256(claimed)
  routes._write_record(path, claimed)
  action = {"action": "test-submit"}
  owner = routes._PersonalAttemptOwner(app_id=app_id, record_id=record["id"],
    record_path=path, claimed=claimed, action_input=action)
  owner.arm_claim()
  owner.event("preupload_refused", {"action": "screenshot_private_fork",
    "repo": claimed["plan"]["repo"], "branch": claimed["plan"]["branch"]}, {})
  receipt_path = routes.contribution_runtime.personal_attempt_path(app_id, record["id"])
  if damage in {"missing", "wrong", "partial"}:
    raw = json.loads(receipt_path.read_text())
    if damage == "missing":
      raw.pop("hmac_sha256")
    else:
      raw["effective_request"]["action"] = "other" if damage == "wrong" else "screenshot_private_fork"
      if damage == "partial":
        raw["record_patch"] = {"last_submit_screenshots": {"commit": "a" * 40}}
      raw = routes._signed_personal_attempt(raw)
    receipt_path.write_text(json.dumps(raw))
  if damage == "stale":
    routes._write_record(path, {**claimed, "submitter": "another-attempt"})
  with pytest.raises(HTTPException) as raised:
    routes._personal_resume_allowed(app_id=app_id, record_id=record["id"],
      record_path=path, action_input=action)
  assert raised.value.status_code == 409
  if damage is None:
    assert routes._read_personal_attempt(path, app_id=app_id, record_id=record["id"]) is None
    assert routes._read_record(path)["status"] == "prepared"
  else:
    assert routes._read_record(path)["status"] == "submitting"


@pytest.mark.parametrize("where", ["layer", "preflight"])
def test_partial_stack_known_screenshot_error_keeps_every_possibly_public_layer(
  client, owner_token, monkeypatch, events, where,
):
  """Stack Send hosts every layer's images before any push."""
  _write_token(login="octocat", user_id=42)
  app_id, _ = _app_token(client, owner_token, github_access=True)
  record_ids, records = _prepared_new_stack(app_id, f"known-{where}")
  shot = [{"name": "after.png", "sha256": "f" * 64, "alt": "After"}]
  for record in records:
    record["plan"]["screenshots"] = shot
    record["plan"]["body_draft"] += "\n\n![After](screenshot:after.png)"
    _write_contribution(app_id, record["id"], record, f"diff --git a/{record['id']} b/{record['id']}\n+reviewed\n")
  _quiet_source(monkeypatch)
  if where == "preflight":
    monkeypatch.setattr(routes, "_preflight_prepared_stack", lambda *_a, **_k: _known_after_upload(None, None))
    monkeypatch.setattr(routes, "_submit_prepared_pr", lambda *_a, **_k: pytest.fail("no layer is published"))
  else:
    monkeypatch.setattr(routes, "_preflight_prepared_stack", lambda *_a, **_k: None)
    def publish(record, diff, **kwargs):
      if record["id"] == record_ids[0]:
        return "https://github.com/mobius-os/mobius/pull/41", 41, {}
      return _known_after_upload(record, diff)
    monkeypatch.setattr(routes, "_submit_prepared_pr", publish)
  response = post_confirmed(client,
    f"/api/github/contributions/{app_id}/submit-stack",
    headers={"Authorization": f"Bearer {owner_token}"},
    json={"record_ids": record_ids, "publication_stage": "draft"},
  )
  assert response.status_code == 503, response.text
  detail = response.json()["detail"]
  assert detail["code"] == "publication_unconfirmed"
  assert detail["cause_code"] == "screenshot_not_public"
  kept = [routes._read_personal_attempt(routes._record_paths(app_id, rid)[0], app_id=app_id, record_id=rid)
          for rid in record_ids]
  if where == "layer":
    assert kept[0] is None  # the settled parent is never reopened or replayed
    assert kept[1]["phase"] == "armed"
    assert [(e["certainty"]) for e in events] == ["effect", "unknown"]
  else:
    assert all(receipt["phase"] == "armed" for receipt in kept)
    assert [(e["certainty"]) for e in events] == ["unknown", "unknown"]
