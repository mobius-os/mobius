"""Delegated agents cannot exercise controls that require owner confirmation."""

from __future__ import annotations

import hashlib
import json
from types import SimpleNamespace

from fastapi.responses import JSONResponse

from app import auth as auth_mod, models, self_reminders
from app.delegations import RunPolicy, delegation_execution_token


def _create_chat(client, owner_auth, title: str) -> str:
  response = client.post("/api/chats", json={"title": title}, headers=owner_auth)
  assert response.status_code == 200, response.text
  return response.json()["id"]


def _authorization_context(client, owner_token, db, tmp_path):
  owner_auth = {"Authorization": f"Bearer {owner_token}"}
  chat_ids = {
    name: _create_chat(client, owner_auth, f"Control boundary {name}")
    for name in ("child", "parent", "foreign", "top-level")
  }
  app = models.App(
    name="Common",
    description="",
    slug="common",
    source_dir=str(tmp_path / "common"),
    jsx_source="export default () => null",
    token_nonce="destructive-control-app-nonce",
    manage_apps=True,
    github_access=True,
  )
  db.add(app)
  db.flush()
  policy = RunPolicy(
    delegation_id="destructive-control-delegation",
    app_id=app.id,
    provider="codex",
    model=None,
    effort=None,
    cwd="/data",
  )
  db.add(models.Delegation(
    id=policy.delegation_id,
    app_id=app.id,
    parent_chat_id=chat_ids["parent"],
    parent_root_run_id="destructive-control-parent-root",
    task_key="destructive-control",
    child_chat_id=chat_ids["child"],
    provider=policy.provider,
    model=policy.model,
    effort=policy.effort,
    scope="write",
    cwd=policy.cwd,
    prompt_sha256=hashlib.sha256(b"destructive control boundary").hexdigest(),
  ))
  db.add(models.ChatRun(
    id="destructive-control-child-run",
    root_run_id="destructive-control-child-run",
    chat_id=chat_ids["child"],
    status="running",
    provider="codex",
  ))
  db.add(models.ChatRun(
    id="destructive-control-top-run",
    root_run_id="destructive-control-top-run",
    chat_id=chat_ids["top-level"],
    status="running",
    provider="codex",
  ))
  db.commit()

  owner = db.query(models.Owner).one()
  delegated_token = delegation_execution_token(
    db, policy, run_id="destructive-control-child-run",
  )
  top_level_token = auth_mod.create_agent_token(
    chat_ids["top-level"],
    owner.username,
    owner.token_epoch,
    run_id="destructive-control-top-run",
  )
  app_token = auth_mod.create_access_token({
    "sub": owner.username,
    "scope": "app",
    "app_id": app.id,
    "app_nonce": app.token_nonce,
  }, token_epoch=owner.token_epoch)
  return {
    "owner": owner_auth,
    "delegated": {"Authorization": f"Bearer {delegated_token}"},
    "top_level": {"Authorization": f"Bearer {top_level_token}"},
    "app": {"Authorization": f"Bearer {app_token}"},
    "chat_ids": chat_ids,
    "app_row": app,
  }


def _request(client, auth, method, path, body=None, extra_headers=None):
  return client.request(
    method,
    path,
    json=body,
    headers={**auth, **(extra_headers or {})},
  )


def test_real_delegated_bearer_is_rejected_across_owner_control_surface(
  client, owner_token, db, tmp_path, monkeypatch,
):
  from app.routes import community as community_routes

  context = _authorization_context(client, owner_token, db, tmp_path)

  async def fake_request(*_args, **_kwargs):
    return JSONResponse({"ok": True})

  async def fake_existing_publication(*_args, **_kwargs):
    return JSONResponse({"ok": True})

  monkeypatch.setattr(community_routes, "_request", fake_request)
  monkeypatch.setattr(
    community_routes,
    "_publish_existing_github_revision",
    fake_existing_publication,
  )
  idempotency = {"Idempotency-Key": "owner-control-0001"}
  cases = [
    ("POST", "/api/projects/missing/invites", {}, None),
    ("DELETE", "/api/projects/missing/invites/missing", None, None),
    ("DELETE", "/api/projects/missing/members/missing", None, None),
    ("POST", "/api/shared-apps/missing/invites", {"role": "viewer"}, None),
    ("DELETE", "/api/shared-apps/missing/invites/missing", None, None),
    ("PATCH", "/api/shared-apps/missing/members/missing", {"role": "viewer"}, None),
    ("DELETE", "/api/shared-apps/missing/members/missing", None, None),
    ("DELETE", "/api/shared-apps/missing", None, None),
    ("DELETE", "/api/projects/missing", None, None),
    ("POST", "/api/projects/missing/git/push", {"confirmed": True}, None),
    ("POST", "/api/apps/999/publish", {}, None),
    ("DELETE", "/api/apps/999/publish", None, None),
    ("POST", "/api/apps/999/runtime-capabilities/accept", {"accept_digest": "0" * 64}, None),
    ("PATCH", "/api/apps/999", {"cross_app_access": "read"}, None),
    ("PUT", "/api/apps/999/hosted-publication", None, None),
    ("DELETE", "/api/apps/999/hosted-publication", None, None),
    ("DELETE", "/api/apps/999", None, None),
    ("DELETE", "/api/apps/999/data", None, None),
    (
      "POST",
      "/api/community/publications/github",
      {
        "app_id": 999,
        "repository_name": "control-test",
        "confirm_source_public": True,
      },
      idempotency,
    ),
    (
      "POST",
      "/api/community/publications/github/find",
      {"app_id": 999, "repository_name": "control-test"},
      None,
    ),
    (
      "POST",
      "/api/community/apps",
      {"repository": "owner/repo", "commit_sha": "0" * 40},
      idempotency,
    ),
    (
      "PUT",
      "/api/community/apps/app:1234/review",
      {"stars": 5, "review_text": "Reviewed comment"},
      idempotency,
    ),
    ("POST", "/api/community/submissions/next", None, idempotency),
    (
      "POST",
      f"/api/community/submissions/rev_{'0' * 64}/decision",
      {"commit_sha": "0" * 40, "decision": "approved"},
      idempotency,
    ),
    (
      "POST",
      "/api/community/official-apps",
      {"repository": "mobius-os/app-notes"},
      idempotency,
    ),
    (
      "POST",
      "/api/community/editorial/assets",
      {"mime_type": "image/png", "data_base64": "AAAA"},
      idempotency,
    ),
    (
      "PUT",
      "/api/community/editorial/spotlight",
      {"items": [{"app_id": "control-app"}]},
      idempotency,
    ),
    (
      "POST",
      "/api/notifications/send",
      {"title": "Delegated notification", "body": "Must not send"},
      None,
    ),
    ("POST", "/api/notifications/read-all", None, None),
    ("DELETE", "/api/notifications", None, None),
    (
      "POST",
      "/api/self-reminders",
      {"chat_id": "missing", "note": "Later", "due_in_seconds": 60},
      None,
    ),
    ("DELETE", "/api/self-reminders/missing", None, None),
  ]

  failures = []
  for method, path, body, extra_headers in cases:
    response = _request(
      client,
      context["delegated"],
      method,
      path,
      body,
      extra_headers,
    )
    if response.status_code != 403 or response.json().get("detail") not in {
      "Delegated agents cannot perform owner-confirmed controls.",
      "Only an owner token can access this endpoint.",
    }:
      failures.append((method, path, response.status_code, response.text))
  assert failures == []


def test_delegated_app_bearer_cannot_patch_owner_managed_app_metadata(
  client, owner_token, db, tmp_path,
):
  context = _authorization_context(client, owner_token, db, tmp_path)
  app_id = context["app_row"].id

  renamed = client.patch(
    f"/api/apps/{app_id}",
    json={"name": "Delegated rename", "pinned": True},
    headers=context["delegated"],
  )
  assert renamed.status_code == 403, renamed.text

  for trust_change in (
    {"cross_app_access": "read"},
    {"share_with_apps": "read"},
    {"chat_log_access": "summary"},
    {"published_manifest_url": ""},
    {"manage_skills": False},
  ):
    blocked = client.patch(
      f"/api/apps/{app_id}",
      json=trust_change,
      headers=context["delegated"],
    )
    assert blocked.status_code == 403, (trust_change, blocked.text)

  db.expire_all()
  row = db.get(models.App, app_id)
  assert row.name == "Common"
  assert row.pinned_at is None
  assert row.cross_app_access == "none"
  assert row.share_with_apps == "none"
  assert row.chat_log_access == "none"
  assert row.published_manifest_url is None
  assert row.manage_skills is False

  top_level = client.patch(
    f"/api/apps/{app_id}",
    json={"cross_app_access": "read"},
    headers=context["top_level"],
  )
  assert top_level.status_code == 200, top_level.text
  owner = client.patch(
    f"/api/apps/{app_id}",
    json={"share_with_apps": "read"},
    headers=context["owner"],
  )
  assert owner.status_code == 200, owner.text


def test_intended_app_principals_keep_their_existing_control_paths(
  client, owner_token, db, tmp_path, monkeypatch,
):
  from app.routes import community as community_routes

  context = _authorization_context(client, owner_token, db, tmp_path)
  app_id = context["app_row"].id

  community_calls = []

  async def fake_request(method, path, **kwargs):
    community_calls.append((method, path, kwargs))
    return JSONResponse({"ok": True})

  async def fake_existing_publication(*_args, **_kwargs):
    community_calls.append(("POST", "existing-publication", {}))
    return JSONResponse({"ok": True})

  monkeypatch.setattr(community_routes, "_request", fake_request)
  monkeypatch.setattr(
    community_routes,
    "_publish_existing_github_revision",
    fake_existing_publication,
  )

  no_site = client.post(
    f"/api/apps/{app_id}/publish",
    json={},
    headers=context["app"],
  )
  assert no_site.status_code == 400, no_site.text

  missing_managed_app = client.delete(
    "/api/apps/999/data",
    headers=context["app"],
  )
  assert missing_managed_app.status_code == 404, missing_managed_app.text

  rated = client.put(
    "/api/community/apps/app:1234/review",
    json={"stars": 5, "review_text": None},
    headers={**context["app"], "Idempotency-Key": "owner-control-0002"},
  )
  assert rated.status_code == 200, rated.text

  # Listing in the Store spends the owner's tap on Möbius's own sheet (store_owner_grants).
  monkeypatch.setattr(community_routes.github_auth, "read_state",
                      lambda: {"token": "owner-token", "login": "owner", "user_id": 5})
  listing = {"repository": "owner/repo", "commit_sha": "0" * 40}
  ask = {"app_id": app_id, "action": "store", "scope": {}, "body": {"operation": "list", "revision": listing}}
  sheet = client.post("/api/owner-grants/preview", json=ask, headers=context["owner"])
  assert sheet.status_code == 200, sheet.text
  minted = client.post("/api/owner-grants", json={**ask, "digest": sheet.json()["digest"]}, headers=context["owner"])
  assert minted.status_code == 200, minted.text
  published = client.post(
    "/api/community/apps",
    json=listing,
    headers={**context["app"], "Idempotency-Key": "owner-control-0003"},
  )
  assert published.status_code == 200, published.text
  assert [call[:2] for call in community_calls] == [
    ("PUT", "/v1/community/apps/app:1234/review"),
    ("POST", "existing-publication"),
  ]


def test_owner_top_level_and_app_principals_keep_notification_controls(
  client, owner_token, db, tmp_path,
):
  context = _authorization_context(client, owner_token, db, tmp_path)

  app_sent = client.post(
    "/api/notifications/send",
    json={"title": "App update", "body": "Ready"},
    headers=context["app"],
  )
  assert app_sent.status_code == 200, app_sent.text

  top_level_sent = client.post(
    "/api/notifications/send",
    json={"title": "Agent update", "body": "Ready"},
    headers=context["top_level"],
  )
  assert top_level_sent.status_code == 200, top_level_sent.text

  read_all = client.post(
    "/api/notifications/read-all",
    headers=context["owner"],
  )
  assert read_all.status_code == 200, read_all.text
  assert read_all.json() == {"updated": 2}

  cleared = client.delete(
    "/api/notifications",
    headers=context["owner"],
  )
  assert cleared.status_code == 200, cleared.text
  assert cleared.json() == {"deleted": 2}


def test_project_push_does_not_reach_git_for_delegated_bearer(
  client, owner_token, db, tmp_path, monkeypatch,
):
  from app.routes import projects as project_routes

  context = _authorization_context(client, owner_token, db, tmp_path)
  pushed = []
  monkeypatch.setattr(
    project_routes,
    "_live_project",
    lambda _db, project_id: SimpleNamespace(id=project_id, trusted_at=None, github_repository=None),
  )
  monkeypatch.setattr(project_routes, "_project_root", lambda _project: tmp_path)
  monkeypatch.setattr(
    project_routes,
    "_require_project_github_connection",
    lambda: None,
  )
  monkeypatch.setattr(
    project_routes.project_git,
    "push_project",
    lambda _root, expected, _push_branch, _repository: pushed.append(expected) or {"head": "pushed"},
  )

  delegated = client.post(
    "/api/projects/project-1/git/push",
    json={"confirmed": True, "expected_head": "expected"},
    headers=context["delegated"],
  )
  assert delegated.status_code == 403, delegated.text
  assert pushed == []

  top_level = client.post(
    "/api/projects/project-1/git/push",
    json={"confirmed": True, "expected_head": "expected"},
    headers=context["top_level"],
  )
  assert top_level.status_code == 200, top_level.text
  assert pushed == ["expected"]


def test_self_reminder_create_and_cancel_require_nondelegated_control(
  client, owner_token, db, tmp_path,
):
  context = _authorization_context(client, owner_token, db, tmp_path)
  parent_chat_id = context["chat_ids"]["parent"]

  delegated_create = client.post(
    "/api/self-reminders",
    json={
      "chat_id": parent_chat_id,
      "note": "Injected child reminder",
      "due_in_seconds": 3600,
    },
    headers=context["delegated"],
  )
  assert delegated_create.status_code == 403, delegated_create.text
  assert all(
    record["note"] != "Injected child reminder"
    for record in self_reminders.list_pending(parent_chat_id)
  )

  created = client.post(
    "/api/self-reminders",
    json={
      "chat_id": parent_chat_id,
      "note": "Top-level reminder",
      "due_in_seconds": 3600,
    },
    headers=context["top_level"],
  )
  assert created.status_code == 201, created.text
  reminder_id = created.json()["id"]

  delegated_cancel = client.delete(
    f"/api/self-reminders/{reminder_id}",
    headers=context["delegated"],
  )
  assert delegated_cancel.status_code == 403, delegated_cancel.text
  assert any(
    record["id"] == reminder_id and record["status"] == "pending"
    for record in self_reminders.list_pending(parent_chat_id)
  )

  owner_cancel = client.delete(
    f"/api/self-reminders/{reminder_id}",
    headers=context["owner"],
  )
  assert owner_cancel.status_code == 200, owner_cancel.text
  assert owner_cancel.json()["status"] == "cancelled"
