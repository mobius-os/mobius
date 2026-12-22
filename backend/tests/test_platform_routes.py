"""Route-level wiring for the platform updater endpoints.

The reconcile plumbing is covered exhaustively in ``test_platform_update.py``
against throwaway clones; these assert owner-gating, immutable plan forwarding,
and truthful failures at the HTTP boundary. A failed read must never become
an apparently successful empty review or up-to-date status.
"""

from pathlib import Path

from app import deployment_control, platform_update, platform_version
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


FILE_DIFF = "/api/platform/update-preview/file-diff"
FILE_DIFF_QUERY = {"base": "1" * 40, "target": "2" * 40, "path": "backend/app/main.py"}


def test_update_file_diff_requires_owner(client):
  assert client.get(FILE_DIFF, params=FILE_DIFF_QUERY).status_code == 401


def test_update_file_diff_refuses_an_app_scoped_token(client, auth, monkeypatch):
  from test_app_fixtures import create_local_app

  def unreachable(**_kwargs):
    raise AssertionError("an app token must not read platform source")

  monkeypatch.setattr(
    "app.routes.platform.platform_update.preview_file_diff", unreachable,
  )
  app_id = create_local_app(client, auth, name="file-diff-test", description="t")["id"]
  minted = client.post("/api/auth/app-token", json={"app_id": app_id}, headers=auth)
  assert minted.status_code == 200, minted.text
  app_auth = {"Authorization": f"Bearer {minted.json()['token']}"}

  assert client.get(FILE_DIFF, params=FILE_DIFF_QUERY, headers=app_auth).status_code == 403


def test_update_file_diff_accepts_only_full_revision_ids(client, auth, monkeypatch):
  def unreachable(**_kwargs):
    raise AssertionError("an invalid revision must not reach git")

  monkeypatch.setattr(
    "app.routes.platform.platform_update.preview_file_diff", unreachable,
  )
  for bad in ("HEAD", "1" * 39, "--output=/tmp/x"):
    response = client.get(
      FILE_DIFF, params={**FILE_DIFF_QUERY, "base": bad}, headers=auth,
    )
    assert response.status_code == 422, bad


def test_update_file_diff_reports_unknown_revisions_as_a_stale_review(
  client, auth, monkeypatch,
):
  def stale(**_kwargs):
    raise platform_update.PlatformUpdateError("update_plan_stale")

  monkeypatch.setattr("app.routes.platform.platform_update.preview_file_diff", stale)
  response = client.get(FILE_DIFF, params=FILE_DIFF_QUERY, headers=auth)

  assert response.status_code == 409
  assert response.json()["detail"]["code"] == "update_plan_stale"


def test_update_file_diff_failure_is_not_an_empty_diff(client, auth, monkeypatch):
  def fail(**_kwargs):
    raise RuntimeError("git could not produce this file's diff")

  monkeypatch.setattr("app.routes.platform.platform_update.preview_file_diff", fail)
  response = client.get(FILE_DIFF, params=FILE_DIFF_QUERY, headers=auth)

  assert response.status_code == 503
  assert response.json()["detail"]["code"] == "platform_preview_unavailable"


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
  assert captured == {**body, "image_digest": None}
  assert res.json()["upstream_commit"] == body["target_sha"]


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


def test_railway_passive_status_reuses_the_release_but_check_asks_live(
  client, auth, monkeypatch,
):
  """Settings visits reuse a just-verified release; the owner's explicit
  "Check for updates" always asks the account service, and the status read
  after it shows what that check found."""
  lookups = []
  releases = iter(["4" * 40, "5" * 40])

  def managed_request(method, suffix, *_args):
    lookups.append(suffix)
    sha = next(releases)
    return {
      "build_sha": sha, "image_digest": "sha256:" + "e" * 64,
      "image_ref": "immutable",
    }

  targets = []

  def status(*, target_sha):
    targets.append(target_sha)
    return {
      "state": "available", "available": True, "needs_restart": False,
      "activation": classify_activation([]),
      "current_build_sha": None, "served_sha": None, "image_build_applied": None,
      "update_contains_image_release": False, "checked_target_sha": target_sha,
      "installed_release_sha": None, "recorded_upstream_sha": None,
      "contained_upstream_sha": None, "contained_upstream_committed_at": None,
      "current_build_committed_at": None, "upstream_checked_at": None,
      "seed_required": False, "conflict_paths": [], "conflict_chat_id": None,
      "newer_updates_available": False,
      "rollback_target_sha": None, "rollback_error": None,
      "unfinished_update": None,
    }

  monkeypatch.setattr(
    "app.routes.platform.platform_activation.deployment_kind", lambda: "railway",
  )
  monkeypatch.setattr(deployment_control, "_managed_request", managed_request)
  monkeypatch.setattr("app.routes.platform.platform_update.platform_status", status)
  monkeypatch.setattr(
    "app.routes.platform.platform_update.check_for_updates", status,
  )
  monkeypatch.setattr(
    "app.routes.platform.platform_update.with_update_stall",
    lambda _db, body: body,
  )

  assert client.get("/api/platform/status", headers=auth).status_code == 200
  assert client.get("/api/platform/status", headers=auth).status_code == 200
  assert client.post("/api/platform/check", headers=auth).status_code == 200
  assert client.get("/api/platform/status", headers=auth).status_code == 200

  assert lookups == ["release", "release"]
  assert targets == ["4" * 40, "4" * 40, "5" * 40, "5" * 40]


def test_platform_status_requires_owner(client):
  assert client.get("/api/platform/status").status_code == 401
  assert client.post("/api/platform/check").status_code in {401, 403}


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


def test_status_offers_cancel_only_when_no_bound_replacement_may_run(
  client, auth, monkeypatch,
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

  async def bound_replacement_may_run():
    return may_run[0]

  monkeypatch.setattr(
    "app.routes.platform.platform_activation.deployment_kind", lambda: "self_hosted",
  )
  monkeypatch.setattr("app.routes.platform.platform_update.platform_status", status)
  monkeypatch.setattr("app.routes.platform.platform_update.check_for_updates", status)
  monkeypatch.setattr(
    "app.routes.platform.deployment_control.bound_replacement_may_run",
    bound_replacement_may_run,
  )
  for request in (
    lambda: client.get("/api/platform/status", headers=auth),
    lambda: client.post("/api/platform/check", headers=auth),
  ):
    may_run[0] = True
    assert request().json()["unfinished_update"]["cancellable"] is False
    may_run[0] = False
    assert request().json()["unfinished_update"]["cancellable"] is True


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


def test_conflict_resolver_chat_resume_restarts_the_stalled_resolver(client, auth, monkeypatch):
  calls = []

  async def resume(db):
    calls.append("resume")
    return {"chat_id": "resolver", "created": False, "started": True}

  async def create(db):
    calls.append("create")
    return {"chat_id": "resolver", "created": False, "started": False}

  monkeypatch.setattr("app.routes.platform.platform_update.resume_platform_conflict_resolver", resume)
  monkeypatch.setattr("app.routes.platform.platform_update.create_platform_conflict_resolver_chat", create)

  resumed = client.post("/api/platform/conflict-resolver-chat", headers=auth, json={"resume": True})
  opened = client.post("/api/platform/conflict-resolver-chat", headers=auth)

  assert resumed.status_code == 200 and resumed.json()["started"] is True
  assert opened.status_code == 200
  assert calls == ["resume", "create"]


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
  assert captured == {"target_sha": "a" * 40, "retry_operation_id": "b" * 64}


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


def test_automatic_updates_are_off_until_the_owner_saves_a_schedule(
  client, auth, tmp_path, monkeypatch,
):
  monkeypatch.setattr(
    "app.platform_auto_update.STATE_PATH", tmp_path / "auto-update.json",
  )
  assert client.get("/api/platform/auto-update").status_code == 401

  first = client.get("/api/platform/auto-update", headers=auth).json()
  assert first["schedule"]["enabled"] is False
  assert first["next_run"] is None
  assert "activity_by_hour" not in first

  saved = client.put("/api/platform/auto-update", headers=auth, json={
    **first["schedule"], "enabled": True, "timezone": "Europe/Berlin",
  })
  assert saved.status_code == 200
  assert saved.json()["schedule"]["enabled"] is True
  assert saved.json()["next_run"] is not None


def test_a_form_that_still_declines_a_choice_cannot_turn_the_schedule_on(
  client, auth, tmp_path, monkeypatch,
):
  # A tab still running the old Settings sends the choices it offered; an
  # owner's "wait for me" never saves a schedule that now does both.
  monkeypatch.setattr(
    "app.platform_auto_update.STATE_PATH", tmp_path / "auto-update.json",
  )
  response = client.put("/api/platform/auto-update", headers=auth, json={
    "enabled": True, "frequency": "daily", "timezone": "Europe/Berlin",
    "container": "ask", "on_conflict": "stop",
  })

  assert response.status_code == 200
  assert response.json()["schedule"]["enabled"] is False
  assert response.json()["next_run"] is None


def test_automatic_update_schedule_rejects_unknown_choices(client, auth, tmp_path, monkeypatch):
  monkeypatch.setattr(
    "app.platform_auto_update.STATE_PATH", tmp_path / "auto-update.json",
  )
  response = client.put("/api/platform/auto-update", headers=auth, json={
    "enabled": True, "timezone": "Mars/Olympus",
  })
  assert response.status_code == 422


def test_release_channel_is_main_until_the_owner_chooses(client, auth, tmp_path, monkeypatch):
  monkeypatch.setattr("app.platform_channel.STATE_PATH", tmp_path / "channel.json")
  chosen = []
  monkeypatch.setattr(
    "app.routes.platform.platform_update.set_release_channel", chosen.append,
  )
  assert client.get("/api/platform/channel").status_code == 401
  assert client.put("/api/platform/channel", json={"channel": "stable"}).status_code == 401

  assert client.get("/api/platform/channel", headers=auth).json() == {"channel": "main"}

  saved = client.put("/api/platform/channel", headers=auth, json={"channel": "stable"})

  assert saved.status_code == 200
  assert saved.json() == {"channel": "stable"}
  assert chosen == ["stable"]
  unknown = client.put("/api/platform/channel", headers=auth, json={"channel": "beta"})
  assert unknown.status_code == 422
  assert chosen == ["stable"]

  # A record that cannot be read names no channel; choosing again repairs it.
  (tmp_path / "channel.json").write_text("not json")
  assert client.get("/api/platform/channel", headers=auth).json() == {"channel": None}


def test_a_refused_channel_switch_says_why(client, auth, monkeypatch):
  def refuse(_channel):
    raise platform_update.PlatformUpdateError("channel_switch_update_in_progress")

  monkeypatch.setattr("app.routes.platform.platform_update.set_release_channel", refuse)

  response = client.put("/api/platform/channel", headers=auth, json={"channel": "stable"})

  assert response.status_code == 409
  assert response.json()["detail"] == {
    "code": "channel_switch_update_in_progress",
    "message": (
      "An update is in progress. Finish or cancel it before changing the release channel."
    ),
  }



_SHA = "a" * 40


def test_version_requires_owner_and_returns_the_view(client, auth, monkeypatch):
  view = {
    "channel": "stable", "stable_available": True, "waiting": None,
    "stable_release": {"sha": _SHA, "version": "v1.0.0"},
    "running": {"sha": _SHA, "committed_at": None, "version": "v1.0.0", "behind": 0},
    "local": {"head_sha": "b" * 40, "comparison_sha": _SHA, "tree_sha": "c" * 40,
              "commits": 2, "uncommitted": True, "files": 3, "insertions": 4, "deletions": 1,
              "left_out": ["child/"]},
    "local_unavailable": None,
    "saved": 2,
  }
  monkeypatch.setattr("app.routes.platform.platform_version.version_view", lambda: view)

  assert client.get("/api/platform/version").status_code == 401
  response = client.get("/api/platform/version", headers=auth)

  assert response.status_code == 200
  assert response.json() == view


def test_an_unreadable_version_is_an_explicit_failure(client, auth, monkeypatch):
  def fail():
    raise RuntimeError("git is unavailable")

  monkeypatch.setattr("app.routes.platform.platform_version.version_view", fail)

  response = client.get("/api/platform/version", headers=auth)

  assert response.status_code == 503
  assert response.json()["detail"]["code"] == "platform_version_unavailable"


def test_version_diff_is_bound_to_the_summary_it_shows(client, auth, monkeypatch):
  asked = []

  def diff(*, head, comparison, tree):
    asked.append((head, comparison, tree))
    if head != _SHA or tree != _TREE:
      raise platform_version.VersionSnapshotChanged
    return {"head_sha": head, "comparison_sha": comparison, "tree_sha": tree, "files": [],
            "files_truncated": False, "left_out": [], "diff": "", "diff_truncated": False}

  monkeypatch.setattr("app.routes.platform.platform_version.version_diff", diff)
  url = "/api/platform/version/diff"
  _TREE = "c" * 40
  summary = {"head": _SHA, "comparison": _SHA, "tree": _TREE}

  assert client.get(url, params=summary).status_code == 401
  assert client.get(url, headers=auth, params={**summary, "head": "main"}).status_code == 422
  assert client.get(url, headers=auth, params={"head": _SHA, "comparison": _SHA}).status_code == 422
  assert asked == []
  shown = client.get(url, headers=auth, params=summary)
  assert shown.status_code == 200 and shown.json()["tree_sha"] == _TREE

  moved = client.get(url, headers=auth, params={**summary, "tree": "d" * 40})

  assert moved.status_code == 409
  # Settings reads the summary again itself, so the sentence asks nothing of
  # the owner.
  assert moved.json()["detail"] == {
    "code": "version_changed", "message": "Möbius changed since these changes were read.",
  }


_SAVED = "saved-20261218T093000000000Z-main-" + "a" * 8


def test_return_is_bound_to_the_summary_and_says_why_it_refuses(client, auth, monkeypatch):
  asked = []

  def return_to_release(*, head, comparison, tree):
    asked.append((head, comparison, tree))
    if tree != "c" * 40:
      raise platform_update.PlatformUpdateError("version_changed")
    return {"saved": _SAVED, "activation": {
      "level": "live", "required_actions": [], "deployment": "self_hosted", "reasons": [], "guidance": [],
    }}

  monkeypatch.setattr("app.routes.platform.platform_update.return_to_release", return_to_release)
  url = "/api/platform/version/return"
  summary = {"head": _SHA, "comparison": _SHA, "tree": "c" * 40}

  assert client.post(url, json=summary).status_code == 401
  assert client.post(url, headers=auth, json={**summary, "tree": "main"}).status_code == 422
  assert asked == []
  done = client.post(url, headers=auth, json=summary)
  assert done.status_code == 200 and done.json()["saved"] == _SAVED

  moved = client.post(url, headers=auth, json={**summary, "tree": "d" * 40})

  assert moved.status_code == 409
  assert moved.json()["detail"] == {
    "code": "version_changed",
    "message": "Your changes moved since you opened this. Review them again; nothing was changed.",
  }


def test_saved_changes_routes_name_only_saved_sets(client, auth, monkeypatch):
  calls = []

  def restore(name):
    calls.append(("restore", name))
    return {"state": "conflict", "restored": 1, "included": 0,
            "conflict_paths": ["backend/app/main.py"], "activation": None}

  def delete(name):
    calls.append(("delete", name))
    raise platform_update.PlatformUpdateError("saved_changes_missing")

  monkeypatch.setattr("app.routes.platform.platform_update.saved_change_sets", lambda: [])
  monkeypatch.setattr("app.routes.platform.platform_update.restore_saved_changes", restore)
  monkeypatch.setattr("app.routes.platform.platform_update.delete_saved_changes", delete)

  assert client.get("/api/platform/version/saved").status_code == 401
  assert client.get("/api/platform/version/saved", headers=auth).json() == []
  # Other set-aside refs are never addressable here.
  for other in ("retired-20261218T000000Z-abcdef12", "projects-leftovers-1"):
    assert client.post(f"/api/platform/version/saved/{other}/restore", headers=auth).status_code == 422
    assert client.delete(f"/api/platform/version/saved/{other}", headers=auth).status_code == 422
  assert calls == []

  restored = client.post(f"/api/platform/version/saved/{_SAVED}/restore", headers=auth)
  assert restored.status_code == 200 and restored.json()["state"] == "conflict"
  missing = client.delete(f"/api/platform/version/saved/{_SAVED}", headers=auth)
  assert missing.status_code == 404
  assert missing.json()["detail"]["code"] == "saved_changes_missing"
  assert calls == [("restore", _SAVED), ("delete", _SAVED)]
