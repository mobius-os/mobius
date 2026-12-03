"""Route-level wiring for the platform updater endpoints.

The reconcile plumbing is covered exhaustively in ``test_platform_update.py``
against throwaway clones; these assert owner-gating, immutable plan forwarding,
and truthful failures at the HTTP boundary. A failed read must never become
an apparently successful empty review or up-to-date status.
"""

from pathlib import Path

import pytest

from app import deployment_control, platform_update
from app.config import get_settings
from app.platform_activation import classify_activation


def test_update_preview_requires_owner(client):
  assert client.get("/api/platform/update-preview").status_code == 401


def test_update_preview_failure_is_not_an_empty_success(client, auth, monkeypatch):
  def fail_preview():
    raise RuntimeError("platform clone unavailable")

  monkeypatch.setattr(
    "app.routes.platform.platform_update.platform_update_preview", fail_preview,
  )
  response = client.get("/api/platform/update-preview", headers=auth)

  assert response.status_code == 503
  assert response.json()["detail"] == {
    "code": "platform_preview_unavailable",
    "message": "Could not prepare the update review. Try again.",
  }


def test_update_progress_requires_owner(client):
  assert client.get("/api/platform/update-progress").status_code == 401


def test_update_progress_returns_observable_phase(client, auth, monkeypatch):
  monkeypatch.setattr(
    "app.routes.platform.platform_update.current_update_progress",
    lambda: {
      "plan_id": "a" * 64,
      "target_sha": "2" * 40,
      "image_digest": None,
      "phase": "building",
      "active": True,
      "error": None,
      "updated_at": 123.0,
    },
  )

  res = client.get("/api/platform/update-progress", headers=auth)

  assert res.status_code == 200
  assert res.json()["phase"] == "building"
  assert res.json()["active"] is True


def test_apply_forwards_exact_reviewed_plan(client, auth, monkeypatch):
  captured = {}

  async def fake_apply(db, **plan):
    captured.update(plan)
    return {
      "state": "restart_needed",
      "needs_restart": True,
      "activation": classify_activation(
        ["backend/app/main.py"], deployment="self_hosted"
      ),
      "upstream_commit": plan["target_sha"],
      "merge_commit": "3" * 40,
      "conflict_paths": [],
      "chat_id": None,
      "phase": "complete",
      "error": None,
      "reconciliation": {
        "proven_present": [],
        "local_only_paths": [],
        "new_upstream_paths": [],
        "compatible_paths": [],
        "unresolved_conflict_paths": [],
        "provenance_refs_used": [],
      },
    }

  monkeypatch.setattr(
    "app.routes.platform.platform_update.apply_platform_update",
    fake_apply,
  )
  body = {
    "plan_id": "a" * 64,
    "current_sha": "1" * 40,
    "target_sha": "2" * 40,
  }

  res = client.post("/api/platform/apply", headers=auth, json=body)

  assert res.status_code == 200
  assert captured.pop("verify_admission") is deployment_control.ensure_source_apply_allowed
  assert captured.pop("verify_local_admission") is deployment_control.ensure_local_source_apply_allowed
  assert captured == {**body, "image_digest": None}
  assert res.json()["upstream_commit"] == body["target_sha"]


@pytest.mark.parametrize(("state", "expected"), [
  ("needs_recovery", "recovery_required"), ("replacing", "already_running"),
])
def test_apply_refuses_to_mutate_while_replacement_owns_the_update(
  client, auth, monkeypatch, state, expected,
):
  async def status():
    return {"supported": True, "state": state}

  monkeypatch.setattr(deployment_control, "read_rebuild_status", status)
  executions = []
  monkeypatch.setattr(
    platform_update, "_apply_platform_update_sync",
    lambda **kwargs: executions.append(kwargs),
  )
  response = client.post("/api/platform/apply", headers=auth, json={
    "plan_id": "a" * 64, "current_sha": "1" * 40, "target_sha": "2" * 40,
  })

  assert response.status_code == 409
  assert response.json()["detail"]["code"] == expected
  assert executions == []


def test_apply_reports_controller_outage_as_not_admitted(client, auth, monkeypatch):
  async def status():
    raise deployment_control.DeploymentControlError("controller_unavailable", "Try after recovery.")

  monkeypatch.setattr(deployment_control, "read_rebuild_status", status)
  executions = []
  monkeypatch.setattr(platform_update, "_apply_platform_update_sync", lambda **kw: executions.append(kw))
  response = client.post("/api/platform/apply", headers=auth, json={
    "plan_id": "a" * 64, "current_sha": "1" * 40, "target_sha": "2" * 40,
  })

  assert response.status_code == 503
  assert response.json()["detail"] == {
    "code": "controller_unavailable", "message": "Try after recovery.", "apply_not_started": True,
  }
  assert executions == []


def test_unpinned_cancel_never_consults_or_mutates_the_pending_update(
  client, auth, monkeypatch,
):
  async def unexpected():
    pytest.fail("An unpinned Cancel must not consult the replacement controller.")

  monkeypatch.setattr(deployment_control, "ended_operation_for_cancel", unexpected)
  response = client.delete("/api/platform/unfinished-update", headers=auth)

  assert response.status_code == 409
  assert response.json()["detail"]["code"] == "update_candidate_changed"


def test_reviewed_rebuild_forwards_exact_sha_and_digest(
  client, auth, monkeypatch,
):
  captured = {}

  async def fake_rebuild(**plan):
    # The route also threads a DB session for the self-hosted apply step; the
    # forwarded update-plan identity is what this test asserts.
    captured.update({k: v for k, v in plan.items() if k != "db"})
    return {
      "supported": True,
      "deployment": "railway",
      "operation_id": "replace_123",
      "state": "queued",
      "expected_sha": plan["target_sha"],
      "code": None,
      "message": "Replacement queued.",
      "error": None,
      "image_digest": plan["image_digest"],
      "release_source": "latest_ghcr",
      "updated_at": None,
    }

  monkeypatch.setattr(
    "app.routes.platform.deployment_control.request_reviewed_rebuild",
    fake_rebuild,
  )
  body = {
    "plan_id": "a" * 64,
    "current_sha": "1" * 40,
    "target_sha": "2" * 40,
    "image_digest": "sha256:" + "d" * 64,
  }

  response = client.post("/api/platform/rebuild", headers=auth, json=body)

  assert response.status_code == 202
  assert captured == body
  assert response.json()["release_source"] == "latest_ghcr"



_REVIEWED_REBUILD = {
  "plan_id": "a" * 64,
  "current_sha": "1" * 40,
  "target_sha": "2" * 40,
}


def test_reviewed_rebuild_remints_signed_out_host_controller_token(
  client, auth, monkeypatch,
):
  token_file = Path(get_settings().data_dir, "service-token.txt")
  client.post("/api/admin/sign-out-everywhere", headers=auth)
  login = client.post("/api/auth/token", data={
    "username": "test", "password": "testpassword123",
  })
  owner = {"Authorization": f"Bearer {login.json()['access_token']}"}
  revoked = token_file.read_text()
  seen_by_host = []

  async def fake_rebuild(**_plan):
    seen_by_host.append(token_file.read_text())
    return {"state": "queued"}

  monkeypatch.setattr(deployment_control, "request_reviewed_rebuild", fake_rebuild)
  response = client.post(
    "/api/platform/rebuild", headers=owner, json=_REVIEWED_REBUILD,
  )

  assert response.status_code == 202
  [fresh] = seen_by_host
  for token, status in ((revoked, 401), (fresh, 200)):
    probe = client.get("/api/apps/", headers={"Authorization": f"Bearer {token}"})
    assert probe.status_code == status
  assert token_file.stat().st_mode & 0o777 == 0o600
  assert not list(token_file.parent.glob(".service-token-*"))


def test_reviewed_rebuild_stops_before_dispatch_without_controller_token(
  client, auth, monkeypatch,
):
  def unwritable(*_args):
    raise OSError("read-only data volume")

  async def dispatch(**_plan):
    raise AssertionError("a cutover must not start without its credential")

  monkeypatch.setattr("app.routes.platform.auth.write_service_token", unwritable)
  monkeypatch.setattr(deployment_control, "request_reviewed_rebuild", dispatch)
  response = client.post(
    "/api/platform/rebuild", headers=auth, json=_REVIEWED_REBUILD,
  )

  assert response.status_code == 503
  assert response.json()["detail"]["code"] == "controller_auth_unavailable"

def test_reviewed_rebuild_railway_requires_digest(client, auth, monkeypatch):
  # On Railway the image is pinned by GHCR digest, so a review with no digest is
  # invalid. (Self-hosted has no GHCR digest and anchors on the sha-<target>
  # tag, so it does not require one — see the deployment_control tests.)
  monkeypatch.setattr(
    "app.platform_activation.deployment_kind",
    lambda *a, **k: "railway",
  )
  response = client.post("/api/platform/rebuild", headers=auth, json={
    "plan_id": "a" * 64,
    "current_sha": "1" * 40,
    "target_sha": "2" * 40,
  })

  assert response.status_code == 409
  assert response.json()["detail"] == {
    "code": "update_plan_invalid",
    "message": "This update review is no longer valid. Refresh it and try again.",
  }


def test_railway_preview_uses_latest_verified_ghcr_release(
  client, auth, monkeypatch,
):
  digest = "sha256:" + "e" * 64
  target = "2" * 40
  captured = {}

  async def latest():
    return {
      "build_sha": target,
      "image_digest": digest,
      "image_ref": "immutable",
    }

  def preview(**kwargs):
    captured.update(kwargs)
    return {
      "state": "available", "available": True,
      "actionable": True, "operation": "update",
      "current_sha": "1" * 40, "target_sha": target,
      "plan_id": "a" * 64, "image_digest": digest,
      "activation": classify_activation(
        ["Dockerfile"], deployment="railway",
      ),
      "incoming_activation": classify_activation(
        ["Dockerfile"], deployment="railway",
      ),
      "total_commits": 1, "commits_truncated": False,
      "commits": [], "files": [], "diff": None,
      "diff_truncated": False, "conflict_paths": [], "local_image_paths": [],
    }

  monkeypatch.setattr(
    "app.routes.platform.platform_activation.deployment_kind",
    lambda: "railway",
  )
  monkeypatch.setattr(
    "app.routes.platform.deployment_control.latest_official_release",
    latest,
  )
  monkeypatch.setattr(
    "app.routes.platform.platform_update.platform_update_preview",
    preview,
  )

  response = client.get("/api/platform/update-preview", headers=auth)

  assert response.status_code == 200
  assert captured == {"target_sha": target, "image_digest": digest}
  assert response.json()["image_digest"] == digest


def test_railway_status_and_check_use_latest_verified_ghcr_target(
  client, auth, monkeypatch,
):
  target = "2" * 40
  calls = []

  async def latest():
    return {
      "build_sha": target,
      "image_digest": "sha256:" + "e" * 64,
      "image_ref": "immutable",
    }

  def status(*, target_sha):
    calls.append(("status", target_sha))
    return {
      "state": "available", "available": True,
      "needs_restart": False,
      "activation": classify_activation([]),
      "current_build_sha": None,
      "served_sha": "3" * 40,
      "image_build_applied": None,
      "update_contains_image_release": False,
      "checked_target_sha": target,
      "installed_release_sha": "1" * 40,
      "recorded_upstream_sha": "1" * 40,
      "contained_upstream_sha": None,
      "contained_upstream_committed_at": None,
      "current_build_committed_at": None,
      "upstream_checked_at": None,
      "seed_required": False,
      "conflict_paths": [], "conflict_chat_id": None,
      "newer_updates_available": False,
      "rollback_target_sha": None, "rollback_error": None,
      "unfinished_update": None,
      "overlay": None,
    }

  def check(*, target_sha):
    calls.append(("check", target_sha))
    return status(target_sha=target_sha)

  monkeypatch.setattr(
    "app.routes.platform.platform_activation.deployment_kind",
    lambda: "railway",
  )
  monkeypatch.setattr(
    "app.routes.platform.deployment_control.latest_official_release",
    latest,
  )
  monkeypatch.setattr(
    "app.routes.platform.platform_update.platform_status",
    status,
  )
  monkeypatch.setattr(
    "app.routes.platform.platform_update.check_for_updates",
    check,
  )

  status_response = client.get("/api/platform/status", headers=auth)
  check_response = client.post("/api/platform/check", headers=auth)

  assert status_response.status_code == 200
  assert status_response.json()["served_sha"] == "3" * 40
  assert check_response.status_code == 200
  assert check_response.json()["available"] is True
  assert check_response.json()["checked_target_sha"] == target
  assert check_response.json()["installed_release_sha"] == "1" * 40
  assert check_response.json()["newer_updates_available"] is False
  assert calls == [
    ("status", target),
    ("check", target),
    ("status", target),
  ]


def test_railway_status_does_not_call_unknown_release_current(
  client, auth, monkeypatch,
):
  monkeypatch.setattr(
    "app.routes.platform.platform_activation.deployment_kind",
    lambda: "railway",
  )

  async def unavailable():
    raise deployment_control.DeploymentControlError(
      "controller_unavailable",
      "The official image could not be checked.",
    )

  monkeypatch.setattr(
    "app.routes.platform.deployment_control.latest_official_release",
    unavailable,
  )

  monkeypatch.setattr(platform_update, "platform_status",
                      lambda **_kwargs: {"unfinished_update": None})

  response = client.get("/api/platform/status", headers=auth)

  assert response.status_code == 503
  assert response.json()["detail"] == {
    "code": "controller_unavailable",
    "message": "The official image could not be checked.",
  }


def test_update_check_reports_fetch_failure(client, auth, monkeypatch):
  """Settings must not translate an unreachable origin into "up to date"."""
  def fail_check():
    from app.platform_update import PlatformUpdateError
    raise PlatformUpdateError("platform_fetch_failed")

  monkeypatch.setattr("app.routes.platform.platform_update.check_for_updates",
                      fail_check)
  res = client.post("/api/platform/check", headers=auth)
  assert res.status_code == 503
  assert res.json()["detail"] == {
    "code": "platform_fetch_failed",
    "message": "This update could not be verified. Refresh it and try again.",
  }


def test_status_offers_cancel_only_when_no_cancel_blocked_by_replacement(
  client, auth, db, monkeypatch,
):
  """Cancel refuses while a bound replacement may still run, so status must
  not offer it then; once the replacement provably ended, cancel releases the
  binding and succeeds, so status offers it again."""
  pending = {"target_sha": "2" * 40, "stage": "finish", "action": "replace",
             "cancellable": True}

  def status(**_kwargs):
    return {
      "state": "activation_needed", "available": False, "needs_restart": False,
      "activation": classify_activation([]),
      "current_build_sha": None, "served_sha": None, "image_build_applied": None,
      "update_contains_image_release": False, "checked_target_sha": None,
      "installed_release_sha": None, "recorded_upstream_sha": None,
      "contained_upstream_sha": None, "contained_upstream_committed_at": None,
      "current_build_committed_at": None, "upstream_checked_at": None,
      "seed_required": False, "conflict_paths": [], "conflict_chat_id": None,
      "newer_updates_available": False,
      "rollback_target_sha": None, "rollback_error": None,
      "unfinished_update": dict(pending),
    }

  may_run = [True]

  can_cancel_remotely = []
  async def cancel_blocked_by_replacement(_episode, *, allow_railway_cancel):
    can_cancel_remotely.append(allow_railway_cancel)
    return may_run[0] or not allow_railway_cancel

  monkeypatch.setattr(
    "app.routes.platform.platform_activation.deployment_kind", lambda: "self_hosted",
  )
  monkeypatch.setattr("app.routes.platform.platform_update.platform_status", status)
  monkeypatch.setattr("app.routes.platform.platform_update.check_for_updates", status)
  monkeypatch.setattr(
    "app.routes.platform.deployment_control.cancel_blocked_by_replacement",
    cancel_blocked_by_replacement,
  )
  agent = _resolver_agent_headers(db, "status-agent", {"content": "Check the update."})
  for method, route in (("GET", "status"), ("POST", "check")):
    def request(headers):
      return client.request(method, f"/api/platform/{route}", headers=headers)
    may_run[0] = True
    assert request(auth).json()["unfinished_update"]["cancellable"] is False
    may_run[0] = False
    assert request(auth).json()["unfinished_update"]["cancellable"] is True
    assert request(agent).json()["unfinished_update"]["cancellable"] is False
  assert can_cancel_remotely == [True, True, False, True, True, False]


def test_status_failure_does_not_claim_up_to_date(
  client, auth, monkeypatch,
):
  def fail_status():
    raise RuntimeError("platform clone unavailable")

  monkeypatch.setattr(
    "app.routes.platform.platform_update.platform_status", fail_status,
  )

  response = client.get("/api/platform/status", headers=auth)

  assert response.status_code == 503
  assert response.json()["detail"] == {
    "code": "platform_status_unavailable",
    "message": "Could not check update status. Try again.",
  }


def test_finish_preview_selects_applied_target_not_latest(client, auth, monkeypatch):
  from app import platform_update
  captured = {}
  target = "1" * 40
  monkeypatch.setattr(deployment_control, "applied_release_sha", lambda: target)
  monkeypatch.setattr("app.platform_activation.deployment_kind", lambda: "self_hosted")

  def preview(**kwargs):
    captured.update(kwargs)
    return platform_update.empty_platform_update_preview()

  monkeypatch.setattr(platform_update, "platform_update_preview", preview)
  response = client.get("/api/platform/update-preview?intent=finish", headers=auth)
  assert response.status_code == 200
  assert captured == {"target_sha": target, "image_digest": None}


def test_finish_preview_verifies_exact_managed_image(client, auth, monkeypatch):
  from app import platform_update
  target = "1" * 40
  digest = "sha256:" + "2" * 64
  captured = {}
  monkeypatch.setattr(deployment_control, "applied_release_sha", lambda: target)
  monkeypatch.setattr("app.platform_activation.deployment_kind", lambda: "railway")

  async def applied_digest(sha):
    assert sha == target
    return digest

  def preview(**kwargs):
    captured.update(kwargs)
    return platform_update.empty_platform_update_preview()

  monkeypatch.setattr(deployment_control, "applied_release_digest", applied_digest)
  monkeypatch.setattr(platform_update, "platform_update_preview", preview)
  response = client.get("/api/platform/update-preview?intent=finish", headers=auth)
  assert response.status_code == 200
  assert captured == {"target_sha": target, "image_digest": digest}


def test_finish_rejects_source_that_moved_behind_selected_release(client, auth, monkeypatch):
  from app import platform_update
  target = "1" * 40
  monkeypatch.setattr(deployment_control, "applied_release_sha", lambda: target)
  monkeypatch.setattr("app.platform_activation.deployment_kind", lambda: "self_hosted")
  monkeypatch.setattr(platform_update, "platform_update_preview", lambda **kwargs: {
    # A reset between target selection and snapshot means this is now an
    # incoming update, not a legitimate Finish operation.
    "available": True, "operation": "update", "target_sha": target,
  })
  response = client.get("/api/platform/update-preview?intent=finish", headers=auth)
  assert response.status_code == 503
  assert response.json()["detail"]["code"] == "update_plan_stale"


def test_restart_refusal_names_the_package_gap(client, auth, monkeypatch):
  from app.restart_util import RestartSourceInvalid

  gap = {"packages": [{"name": "pkg", "declared": "==2", "installed": None,
                       "kind": "missing"}], "blocking": True}

  def refuse():
    raise RestartSourceInvalid(
      "Restart stopped: pkg is missing",
      {"reason": "image_packages_behind_source", "gap": gap},
    )

  expected = {
    "code": "platform_source_invalid", "reason": "image_packages_behind_source",
    "gap": gap, "message": "Restart stopped: pkg is missing",
  }
  monkeypatch.setattr("app.routes.platform.validate_restart_source", refuse)
  response = client.post("/api/platform/restart", headers=auth)
  assert response.status_code == 409
  assert response.json()["detail"] == expected

  # The admin restart keeps the same stable code beside the reason.
  monkeypatch.setattr("app.routes.admin.validate_restart_source", refuse)
  response = client.post("/api/admin/restart", headers=auth)
  assert response.status_code == 409
  assert response.json()["detail"] == expected


def test_finish_restart_returns_refusal_if_cancel_wins_before_admission(client, auth, monkeypatch):
  from app import platform_update, restart_util

  calls = []
  episode = "b" * 64
  pending = episode

  def preflight():
    nonlocal pending
    pending = None  # Cancel wins while the startup preflight is in flight.

  def admit(selected):
    calls.append(("admit", selected))
    if selected != pending:
      raise platform_update.PlatformUpdateError("update_plan_stale")

  async def restart(*, restart_episode):
    calls.append(("restart", restart_episode))

  monkeypatch.setattr(restart_util, "validate_restart_source", preflight)
  monkeypatch.setattr(platform_update, "admit_reviewed_restart", admit)
  monkeypatch.setattr(restart_util, "_restart_admitted_worker", restart)
  monkeypatch.setattr(restart_util, "_reviewed_restart_task", None)
  stale = client.post(f"/api/platform/restart?restart_episode={episode}", headers=auth)
  assert stale.status_code == 409
  assert stale.json()["detail"]["code"] == "update_plan_stale"
  assert calls == [("admit", episode)]
  assert restart_util._reviewed_restart_task is None

  pending = episode
  monkeypatch.setattr(restart_util, "validate_restart_source", lambda: None)
  response = client.post(f"/api/platform/restart?restart_episode={episode}", headers=auth)
  assert response.status_code == 200
  assert response.json() == {"status": "restarting"}
  assert restart_util._reviewed_restart_task is not None
  assert calls[:2] == [("admit", episode), ("admit", episode)]


def test_conflict_resolver_route_requires_and_passes_the_expected_episode(client, auth, monkeypatch):
  calls = []
  expectation = {"target_sha": "a" * 40, "resolver_episode": "b" * 64}

  async def resume(db, *, agent, expected):
    calls.append(("resume", expected))
    return {"chat_id": "resolver", "created": False, "started": True}

  async def create(db, *, agent, expected):
    calls.append(("create", expected))
    return {"chat_id": "resolver", "created": False, "started": False}

  monkeypatch.setattr("app.routes.platform.platform_update.resume_platform_conflict_resolver", resume)
  monkeypatch.setattr("app.routes.platform.platform_update.create_platform_conflict_resolver_chat", create)

  path = "/api/platform/conflict-resolver-chat"
  assert client.post(path, headers=auth, json={"resume": True}).status_code == 422
  resumed = client.post(path, headers=auth, json={**expectation, "resume": True})
  opened = client.post(path, headers=auth, json=expectation)

  assert resumed.status_code == 200 and resumed.json()["started"] is True
  assert opened.status_code == 200
  expected = (expectation["target_sha"], expectation["resolver_episode"])
  assert calls == [("resume", expected), ("create", expected)]

def test_overlay_finish_requires_owner(client):
  response = client.post(
    "/api/platform/overlay-finish", json={"target_sha": "a" * 40},
  )
  assert response.status_code == 401


def test_overlay_finish_answers_admission_with_its_operation(client, auth, monkeypatch):
  captured = {}

  async def fake_finish(**request):
    captured.update(request)
    return {
      "plan_id": "b" * 64, "target_sha": request["target_sha"],
      "image_digest": None, "phase": "preparing", "active": True,
      "error": None, "updated_at": 1.0, "operation": "overlay_finish",
      "result": None,
    }

  monkeypatch.setattr(
    "app.routes.platform.platform_update.finish_platform_overlay_update", fake_finish,
  )
  response = client.post(
    "/api/platform/overlay-finish", headers=auth,
    json={"target_sha": "a" * 40, "retry_operation_id": "b" * 64},
  )

  assert response.status_code == 202
  assert response.json()["plan_id"] == "b" * 64
  assert response.json()["operation"] == "overlay_finish"
  assert captured == {"target_sha": "a" * 40, "retry_operation_id": "b" * 64, "resolver_chat_id": None}


def _resolver_agent_headers(db, chat_id: str, opening: dict) -> dict[str, str]:
  from app import auth, models
  from app.chat_writer import create_chat

  db.add(create_chat(id=chat_id, title="Renamed repair chat", messages=[{"role": "user", **opening}]))
  owner = db.query(models.Owner).filter_by(username="test").one()
  db.commit()
  token = auth.create_access_token({"sub": "test", "agent_chat": chat_id}, token_epoch=owner.token_epoch)
  return {"Authorization": f"Bearer {token}"}


@pytest.mark.parametrize("legacy", [False, True])
def test_generic_settings_repair_can_read_status_but_cannot_dispatch_update(
  client, auth, db, monkeypatch, legacy,
):
  from app import auth as tokens, models

  if legacy:
    headers = _resolver_agent_headers(db, "legacy-repair", {
      "content": "/goal Help me resolve this Möbius update blocker while preserving my local work.\n"
                 "An older chat instruction might offer to finish this release.",
    })
  else:
    created = client.post("/api/chats", headers=auth, json={
      "recovery_request_id": "settings-repair-attempt",
      "settings_update_repair": True,
    })
    assert created.is_success, created.text
    chat_id = created.json()["id"]
    cleared = client.patch(f"/api/chats/{chat_id}", headers=auth, json={"clear_agent_settings": True})
    assert cleared.is_success, cleared.text
    owner = db.query(models.Owner).filter_by(username="test").one()
    token = tokens.create_access_token({"sub": "test", "agent_chat": chat_id}, token_epoch=owner.token_epoch)
    headers = {"Authorization": f"Bearer {token}"}

  def must_not_dispatch(*_args, **_kwargs):
    pytest.fail("A generic repair must hand update dispatch back to Settings.")

  for owner, name in [
    (platform_update, "apply_platform_update"),
    (platform_update, "finish_platform_overlay_update"),
    (deployment_control, "request_reviewed_rebuild"),
  ]:
    monkeypatch.setattr(owner, name, must_not_dispatch)
  monkeypatch.setattr("app.routes.platform.restart_this_worker", must_not_dispatch)
  monkeypatch.setattr("app.routes.admin.restart_this_worker", must_not_dispatch)

  assert client.get("/api/platform/update-progress", headers=headers).is_success
  for path, body in [
    ("/api/platform/apply", _REVIEWED_REBUILD),
    ("/api/platform/rebuild", _REVIEWED_REBUILD),
    ("/api/platform/overlay-finish", {"target_sha": "a" * 40}),
    (f"/api/platform/restart?restart_episode={'a' * 64}", None),
    ("/api/admin/restart", None),
  ]:
    response = client.post(path, headers=headers, json=body)
    assert response.status_code == 409, (path, response.text)
    assert response.json()["detail"]["code"] == "confirm_update_in_settings"


def test_resolver_cannot_dispatch_ordinary_update_actions(
  client, auth, db, monkeypatch,
):
  headers = _resolver_agent_headers(db, "superseded-resolver", {
    "kind": "platform_update_resolver", "content": "Finish the bound update.",
  })

  def must_not_dispatch(*_args, **_kwargs):
    pytest.fail("A resolver may not bypass its exact Finish admission.")

  monkeypatch.setattr(platform_update, "apply_platform_update", must_not_dispatch)
  monkeypatch.setattr("app.routes.platform.schedule_reviewed_restart", must_not_dispatch)
  monkeypatch.setattr("app.routes.platform._restarting_response", must_not_dispatch)
  monkeypatch.setattr("app.routes.admin.restart_this_worker", must_not_dispatch)

  for path, body in [
    ("/api/platform/apply", _REVIEWED_REBUILD),
    ("/api/platform/restart", None),
    (f"/api/platform/restart?restart_episode={'a' * 64}", None),
    ("/api/admin/restart", None),
  ]:
    response = client.post(path, headers=headers, json=body)
    assert response.status_code == 409, (path, response.text)
    assert response.json()["detail"]["code"] == "confirm_update_in_settings"


@pytest.mark.parametrize("opening", [
  {"content": "Help me resolve this Möbius update blocker while preserving my local work.\n"
              "Diagnose the current blocker."},
  {"kind": "platform_update_resolver", "content": "Finish the bound update."},
])
def test_repair_chat_cannot_hand_off_a_different_update(
  client, auth, db, monkeypatch, opening,
):
  headers = _resolver_agent_headers(db, "previous-repair", opening)

  def must_not_prepare(*_args, **_kwargs):
    pytest.fail("A repair chat may not authorize a new update attempt.")

  for name in (
    "park_update_for_agent", "create_platform_conflict_resolver_chat",
    "resume_platform_conflict_resolver",
  ):
    monkeypatch.setattr(platform_update, name, must_not_prepare)

  expected = {"target_sha": "b" * 40, "resolver_episode": "c" * 64}
  for path, body in [
    ("/api/platform/park-for-agent", _REVIEWED_REBUILD),
    ("/api/platform/conflict-resolver-chat", expected),
    ("/api/platform/conflict-resolver-chat", {**expected, "resume": True}),
  ]:
    response = client.post(path, headers=headers, json=body)
    assert response.status_code == 409, (path, response.text)
    assert response.json()["detail"]["code"] == "confirm_update_in_settings"


def test_overlay_finish_admission_uses_the_authenticated_resolver_chat(client, auth, db, monkeypatch):
  headers = _resolver_agent_headers(db, "resolver-agent", {"content": "Finish the bound update."})

  async def finish(**request):
    assert request["resolver_chat_id"] == "resolver-agent"
    raise platform_update.PlatformUpdateError("resolver_attempt_changed")

  monkeypatch.setattr(platform_update, "finish_platform_overlay_update", finish)
  response = client.post("/api/platform/overlay-finish", headers=headers, json={"target_sha": "a" * 40})
  assert response.status_code == 409
  assert response.json()["detail"]["code"] == "resolver_attempt_changed"


@pytest.mark.parametrize(("opening", "restricted"), [
  ({"kind": "platform_update_resolver", "content": "Resolve the update."}, True),
  ({"content": "The platform update compared the final local source with the reviewed upstream source once."
                " Stage your changes and POST /api/platform/overlay-finish."}, True),
  ({"content": "Please review this update."}, False),
])
def test_reviewed_rebuild_preserves_the_resolver_lane_after_its_chat_was_renamed(
  client, auth, db, monkeypatch, opening, restricted,
):
  headers = _resolver_agent_headers(db, "repair-agent", opening)
  seen = []

  async def rebuild(**request):
    seen.append(request.get("resolver_chat_id"))
    return {"state": "queued"}

  monkeypatch.setattr(deployment_control, "request_reviewed_rebuild", rebuild)
  response = client.post("/api/platform/rebuild", headers=headers, json=_REVIEWED_REBUILD)
  assert response.status_code == 202
  assert seen == ["repair-agent" if restricted else None]


def test_overlay_finish_refusal_names_its_reason(client, auth, monkeypatch):
  from app.platform_update import PlatformUpdateError

  reasons = iter([
    "Stage every intended resolution before continuing the update.",
    "platform_update_in_progress",
  ])

  async def refuse(**_request):
    raise PlatformUpdateError(next(reasons))

  monkeypatch.setattr(
    "app.routes.platform.platform_update.finish_platform_overlay_update", refuse,
  )
  unstaged = client.post(
    "/api/platform/overlay-finish", headers=auth, json={"target_sha": "a" * 40},
  )
  busy = client.post(
    "/api/platform/overlay-finish", headers=auth, json={"target_sha": "a" * 40},
  )

  assert unstaged.status_code == 409
  assert unstaged.json()["detail"] == {
    "code": "overlay_finish_refused",
    "message": "Stage every intended resolution before continuing the update.",
  }
  assert busy.status_code == 409
  assert busy.json()["detail"]["code"] == "platform_update_in_progress"
  assert "repeat this same request shortly" in busy.json()["detail"]["message"]


def test_overlay_finish_rejects_a_malformed_operation(client, auth):
  response = client.post(
    "/api/platform/overlay-finish", headers=auth,
    json={"target_sha": "a" * 40, "retry_operation_id": "not-an-operation"},
  )
  assert response.status_code == 422
