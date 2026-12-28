"""Tests for app-scoped token creation and enforcement."""
from app.chat_writer import create_chat

import io

import pytest

from app import auth as token_auth
from test_app_fixtures import create_local_app


def test_app_token_rejects_cross_site_request(client, auth):
  """An owner Bearer is not the opaque app-frame exception."""
  cross = client.post(
    "/api/auth/app-token",
    json={"app_id": 1},
    headers={
      **auth,
      "Origin": "null",
      "Sec-Fetch-Site": "cross-site",
    },
  )
  assert cross.status_code == 403


def test_create_app_token(client, owner_token):
  app_id = create_local_app(
    client, {"Authorization": f"Bearer {owner_token}"}, name="test-app",
  )["id"]

  # Request scoped token.
  r = client.post("/api/auth/app-token", json={
    "app_id": app_id,
  }, headers={"Authorization": f"Bearer {owner_token}"})
  assert r.status_code == 200
  assert "token" in r.json()
  claims = token_auth.decode_access_token(r.json()["token"])
  assert claims["app_nonce"]


def test_delegated_helper_mints_app_token_but_keeps_delegation_boundary(
  client, owner_token, db,
):
  """A delegated helper's owner-scoped bearer can mint the app-frame token its
  shell needs to MOUNT an owner app it can already read.

  Regression: this endpoint used to refuse any bearer carrying a delegation id
  (get_current_owner_for_lifecycle_control), so a delegated helper's AppCanvas
  never obtained a token and the app iframe never mounted — while '/' and the
  same app under the top-level chat's token worked. The mint is admitted now,
  but the delegation lineage is FORWARDED into the down-scoped token so it stays
  a delegated bearer and is still refused at delegated-blocked app controls.
  """
  from app import models

  owner = db.query(models.Owner).one()
  app_id = create_local_app(
    client, {"Authorization": f"Bearer {owner_token}"}, name="delegated-mount",
  )["id"]

  child_chat = "delegated-mount-child"
  delegated = token_auth.create_agent_token(
    child_chat, owner.username, owner.token_epoch,
    delegation_id="delegated-mount-delegation", delegation_chat=child_chat,
  )
  delegated_auth = {"Authorization": f"Bearer {delegated}"}

  r = client.post(
    "/api/auth/app-token", json={"app_id": app_id}, headers=delegated_auth,
  )
  assert r.status_code == 200, r.text
  app_token = r.json()["token"]
  claims = token_auth.decode_access_token(app_token)
  assert claims["scope"] == "app"
  assert claims["app_id"] == app_id
  # Lineage preserved: the narrower token is still a delegated bearer.
  assert claims["delegation_id"] == "delegated-mount-delegation"
  assert claims["delegation_chat"] == child_chat

  app_token_auth = {"Authorization": f"Bearer {app_token}"}
  # It mounts: the frame's own-app storage reads/writes work with this token.
  assert client.put(
    f"/api/storage/apps/{app_id}/state.json", json={"content": "{}"},
    headers=app_token_auth,
  ).status_code == 204
  assert client.get(
    f"/api/storage/apps/{app_id}/state.json", headers=app_token_auth,
  ).status_code == 200

  # Boundary preserved: a delegated app token never manages keys.
  assert client.put(
    "/api/keys/API_KEY", json={"value": "s3cr3t-value"}, headers=app_token_auth,
  ).status_code in (401, 403)


def test_app_frame_mint_preserves_delegation_provenance_not_agent_identity(
  client, owner_token, db,
):
  from app import models
  from app.deps import get_principal

  owner = db.query(models.Owner).one()
  app_id = create_local_app(
    client, {"Authorization": f"Bearer {owner_token}"}, name="lineage-frame",
  )["id"]
  token = token_auth.create_access_token({
    "sub": owner.username,
    "agent_chat": "calling-agent",
    "delegation_id": "original-delegation",
    "delegation_chat": "original-child",
  }, token_epoch=owner.token_epoch)
  response = client.post(
    "/api/auth/app-token", json={"app_id": app_id},
    headers={"Authorization": f"Bearer {token}"},
  )
  assert response.status_code == 200, response.text
  frame_token = response.json()["token"]
  principal = get_principal(frame_token, db)
  assert principal.delegation_id == "original-delegation"
  assert principal.delegation_chat == "original-child"
  assert principal.chat_id is None and principal.run_id is None
  # App credentials remain unable to remint a frame or grant owner controls.
  frame_auth = {"Authorization": f"Bearer {frame_token}"}
  assert client.post(
    "/api/auth/app-token", json={"app_id": app_id}, headers=frame_auth,
  ).status_code == 403
  assert client.put(
    f"/api/apps/{app_id}/secrets/test-key", json={"value": "synthetic"},
    headers=frame_auth,
  ).status_code == 403


@pytest.mark.parametrize("missing", ["delegation_id", "delegation_chat"])
def test_app_frame_mint_refuses_incomplete_delegation_without_server_error(
  client, owner_token, db, missing,
):
  from app import models

  owner = db.query(models.Owner).one()
  app_id = create_local_app(
    client, {"Authorization": f"Bearer {owner_token}"}, name="partial-lineage",
  )["id"]
  claims = {
    "sub": owner.username, "delegation_id": "original-delegation",
    "delegation_chat": "original-child",
  }
  claims.pop(missing)
  token = token_auth.create_access_token(claims, token_epoch=owner.token_epoch)
  response = client.post(
    "/api/auth/app-token", json={"app_id": app_id},
    headers={"Authorization": f"Bearer {token}"},
  )
  assert response.status_code == 401, response.text
  assert response.json() == {"detail": "Incomplete delegation lineage."}


def test_app_token_cannot_access_settings(client, owner_token):
  app_id = create_local_app(
    client, {"Authorization": f"Bearer {owner_token}"}, name="test-app",
  )["id"]

  r = client.post("/api/auth/app-token", json={
    "app_id": app_id,
  }, headers={"Authorization": f"Bearer {owner_token}"})
  app_token = r.json()["token"]

  # App token should be rejected by settings endpoint.
  r = client.get("/api/settings", headers={
    "Authorization": f"Bearer {app_token}",
  })
  assert r.status_code == 403


def test_app_token_can_access_storage(client, owner_token):
  app_id = create_local_app(
    client, {"Authorization": f"Bearer {owner_token}"}, name="test-app",
  )["id"]

  r = client.post("/api/auth/app-token", json={
    "app_id": app_id,
  }, headers={"Authorization": f"Bearer {owner_token}"})
  app_token = r.json()["token"]

  # App token should be accepted by storage endpoints.
  r = client.put(
    f"/api/storage/apps/{app_id}/test.json",
    json={"content": '{"hello": "world"}'},
    headers={
      "Authorization": f"Bearer {app_token}",
      "Origin": "null",
      "Sec-Fetch-Site": "cross-site",
    },
  )
  assert r.status_code == 204
  # `*`, not the echoed `null`: WebKit refuses to match the literal value and
  # blocks the response before the frame sees it. See
  # test_opaque_origin_cors.py for why widening this answer grants nothing.
  assert r.headers["access-control-allow-origin"] == "*"


def test_app_token_can_list_models(client, owner_token):
  """App tokens can GET /api/models — read-only, needed by in-app
  model pickers. Same response shape as the owner gets."""
  from app.providers import invalidate_model_cache
  invalidate_model_cache()
  _, app_token = _make_app_and_token(client, owner_token)
  r = client.get("/api/models", headers={
    "Authorization": f"Bearer {app_token}",
  })
  assert r.status_code == 200
  body = r.json()
  # Möbius and Gemini are platform-owned, so they are listed without any app installed.
  assert set(body["providers"]) == {"claude", "codex", "gemini", "mobius"}
  for entries in body["providers"].values():
    for entry in entries:
      assert set(entry) >= {"id", "label", "provider", "available"}


def test_app_token_cannot_write_settings(client, owner_token):
  """The models route accepting app tokens must not loosen the rest of
  the module — a settings WRITE with an app token is still rejected."""
  _, app_token = _make_app_and_token(client, owner_token)
  r = client.post("/api/settings", json={"provider": "codex"}, headers={
    "Authorization": f"Bearer {app_token}",
  })
  assert r.status_code == 403


def test_app_token_cannot_create_apps(client, owner_token):
  app_id = create_local_app(
    client, {"Authorization": f"Bearer {owner_token}"}, name="test-app",
  )["id"]

  r = client.post("/api/auth/app-token", json={
    "app_id": app_id,
  }, headers={"Authorization": f"Bearer {owner_token}"})
  app_token = r.json()["token"]

  # App token should not be able to create new apps.
  r = client.post(
    "/api/apps/apply",
    json={"source_dir": "/data/apps/another-app"},
    headers={"Authorization": f"Bearer {app_token}"},
  )
  assert r.status_code == 403


def test_app_token_requires_auth(client):
  # Requesting an app token without authentication should fail.
  r = client.post("/api/auth/app-token", json={"app_id": 1})
  assert r.status_code == 401


def test_app_token_invalid_app(client, owner_token):
  # Requesting a token for a non-existent app should fail.
  r = client.post("/api/auth/app-token", json={
    "app_id": 9999,
  }, headers={"Authorization": f"Bearer {owner_token}"})
  assert r.status_code == 404


def _make_app_and_token(client, owner_token):
  """Helper: creates an app and returns (app_id, app_token)."""
  app_id = create_local_app(
    client, {"Authorization": f"Bearer {owner_token}"}, name="test-app",
  )["id"]
  r = client.post("/api/auth/app-token", json={
    "app_id": app_id,
  }, headers={"Authorization": f"Bearer {owner_token}"})
  return app_id, r.json()["token"]


def test_app_token_cannot_write_shared_storage(client, owner_token):
  _, app_token = _make_app_and_token(client, owner_token)
  r = client.put(
    "/api/storage/shared/test.txt",
    json={"content": "injected"},
    headers={"Authorization": f"Bearer {app_token}"},
  )
  assert r.status_code == 403


def test_app_token_cannot_delete_shared_storage(client, owner_token):
  # Owner writes a file, then app token tries to delete it.
  client.put(
    "/api/storage/shared/victim.txt",
    json={"content": "important"},
    headers={"Authorization": f"Bearer {owner_token}"},
  )
  _, app_token = _make_app_and_token(client, owner_token)
  r = client.delete(
    "/api/storage/shared/victim.txt",
    headers={"Authorization": f"Bearer {app_token}"},
  )
  assert r.status_code == 403


def test_app_token_can_read_shared_storage(client, owner_token):
  client.put(
    "/api/storage/shared/skills/readable.md",
    json={"content": "hello"},
    headers={"Authorization": f"Bearer {owner_token}"},
  )
  _, app_token = _make_app_and_token(client, owner_token)
  r = client.get(
    "/api/storage/shared/skills/readable.md",
    headers={"Authorization": f"Bearer {app_token}"},
  )
  assert r.status_code == 200
  assert "hello" in r.text


def _create_app(client, owner_token, name, cross=None, share=None):
  return create_local_app(
    client,
    {"Authorization": f"Bearer {owner_token}"},
    name=name,
    cross_app_access=cross or "none",
    share_with_apps=share or "none",
  )["id"]


def _make_app_token(client, owner_token, app_id):
  r = client.post(
    "/api/auth/app-token", json={"app_id": app_id},
    headers={"Authorization": f"Bearer {owner_token}"},
  )
  return r.json()["token"]


def test_cross_app_storage_blocked_when_caller_cross_app_access_is_none(
  client, owner_token,
):
  """Subject-side: caller defaults to 'none' → blocked even if target shares."""
  caller_id = _create_app(client, owner_token, "caller")  # cross='none'
  caller_token = _make_app_token(client, owner_token, caller_id)
  target_id = _create_app(client, owner_token, "target", share="write")
  client.put(
    f"/api/storage/apps/{target_id}/data.json",
    json={"content": '{"k": 1}'},
    headers={"Authorization": f"Bearer {owner_token}"},
  )
  r = client.get(
    f"/api/storage/apps/{target_id}/data.json",
    headers={"Authorization": f"Bearer {caller_token}"},
  )
  assert r.status_code == 403


def test_cross_app_storage_blocked_when_target_share_is_none(
  client, owner_token,
):
  """Object-side: target defaults to 'none' → blocked even if caller is open."""
  caller_id = _create_app(client, owner_token, "caller", cross="write")
  caller_token = _make_app_token(client, owner_token, caller_id)
  target_id = _create_app(client, owner_token, "target")  # share='none'
  client.put(
    f"/api/storage/apps/{target_id}/data.json",
    json={"content": '{"k": 1}'},
    headers={"Authorization": f"Bearer {owner_token}"},
  )
  r = client.get(
    f"/api/storage/apps/{target_id}/data.json",
    headers={"Authorization": f"Bearer {caller_token}"},
  )
  assert r.status_code == 403


def test_cross_app_storage_read_when_both_sides_permit(client, owner_token):
  """Both sides 'read' (or higher) → GET succeeds, PUT blocked."""
  caller_id = _create_app(client, owner_token, "caller", cross="read")
  caller_token = _make_app_token(client, owner_token, caller_id)
  target_id = _create_app(client, owner_token, "target", share="read")
  client.put(
    f"/api/storage/apps/{target_id}/data.json",
    json={"content": '{"k": 1}'},
    headers={"Authorization": f"Bearer {owner_token}"},
  )
  r = client.get(
    f"/api/storage/apps/{target_id}/data.json",
    headers={"Authorization": f"Bearer {caller_token}"},
  )
  assert r.status_code == 200
  r = client.put(
    f"/api/storage/apps/{target_id}/data.json",
    json={"content": '{"tampered": true}'},
    headers={"Authorization": f"Bearer {caller_token}"},
  )
  assert r.status_code == 403


def test_cross_app_storage_write_when_both_sides_permit(client, owner_token):
  """Both sides 'write' → GET / PUT / DELETE all succeed."""
  caller_id = _create_app(client, owner_token, "caller", cross="write")
  caller_token = _make_app_token(client, owner_token, caller_id)
  target_id = _create_app(client, owner_token, "target", share="write")
  r = client.put(
    f"/api/storage/apps/{target_id}/data.json",
    json={"content": '{"k": 1}'},
    headers={"Authorization": f"Bearer {caller_token}"},
  )
  assert r.status_code == 204
  r = client.get(
    f"/api/storage/apps/{target_id}/data.json",
    headers={"Authorization": f"Bearer {caller_token}"},
  )
  assert r.status_code == 200


def test_cross_app_storage_refused_once_target_is_uninstalled(
  client, owner_token,
):
  """Uninstalling ends sharing: another app cannot reach the preserved tree,
  while the owner keeps it for recovery."""
  owner = {"Authorization": f"Bearer {owner_token}"}
  caller_id = _create_app(client, owner_token, "caller", cross="write")
  caller = {"Authorization": f"Bearer {_make_app_token(client, owner_token, caller_id)}"}
  target_id = _create_app(client, owner_token, "target", share="write")
  assert client.put(
    f"/api/storage/apps/{target_id}/data.json",
    json={"content": '{"k": 1}'}, headers=owner,
  ).status_code == 204
  assert client.delete(f"/api/apps/{target_id}", headers=owner).status_code == 204

  base = f"/api/storage/apps/{target_id}"
  assert client.get(f"{base}/data.json", headers=caller).status_code == 404
  assert client.get(
    f"/api/storage/apps-list/{target_id}/", headers=caller,
  ).status_code == 404
  assert client.put(
    f"{base}/planted.json", json={"content": '"x"'}, headers=caller,
  ).status_code == 404
  assert client.delete(f"{base}/data.json", headers=caller).status_code == 404
  assert client.post(
    f"{base}/move", json={"from": "data.json", "to": "moved.json"}, headers=caller,
  ).status_code == 404
  # The owner still reaches the preserved data during the recovery window.
  r = client.get(f"{base}/data.json", headers=owner)
  assert r.status_code == 200
  assert r.json()["content"] == '{"k": 1}'


def test_app_token_can_access_own_storage_regardless_of_share(
  client, owner_token,
):
  """Own-app storage is always full-access for that app's token."""
  app_id, app_token = _make_app_and_token(client, owner_token)
  # Both fields stay 'none' by default — still works for own data.
  r = client.put(
    f"/api/storage/apps/{app_id}/mine.json",
    json={"content": '{"k": 1}'},
    headers={"Authorization": f"Bearer {app_token}"},
  )
  assert r.status_code == 204
  r = client.get(
    f"/api/storage/apps/{app_id}/mine.json",
    headers={"Authorization": f"Bearer {app_token}"},
  )
  assert r.status_code == 200


def test_app_token_cannot_upload_to_chat(client, owner_token, db):
  """App tokens must not be able to upload files to chats."""
  from app import models
  chat = create_chat(id="upload-test", title="test", messages=[])
  db.add(chat)
  db.commit()

  _, app_token = _make_app_and_token(client, owner_token)
  r = client.post(
    "/api/chats/upload-test/uploads",
    files=[("files", ("evil.txt", io.BytesIO(b"payload"), "text/plain"))],
    headers={"Authorization": f"Bearer {app_token}"},
  )
  assert r.status_code == 403


def test_app_token_cannot_delete_upload(client, owner_token, db):
  """App tokens must not be able to delete chat uploads."""
  from app import models
  chat = create_chat(id="del-test", title="test", messages=[])
  db.add(chat)
  db.commit()

  # Owner uploads a file.
  client.post(
    "/api/chats/del-test/uploads",
    files=[("files", ("keep.txt", io.BytesIO(b"keep"), "text/plain"))],
    headers={"Authorization": f"Bearer {owner_token}"},
  )

  _, app_token = _make_app_and_token(client, owner_token)
  r = client.delete(
    "/api/chats/del-test/uploads/keep.txt",
    headers={"Authorization": f"Bearer {app_token}"},
  )
  assert r.status_code == 403


def test_app_token_can_list_shared_storage(client, owner_token):
  """App tokens can list the shared skills tree (read-only)."""
  # Create a subdirectory with a file so we have something to list.
  client.put(
    "/api/storage/shared/skills/listtest/listed.txt",
    json={"content": "visible"},
    headers={"Authorization": f"Bearer {owner_token}"},
  )
  _, app_token = _make_app_and_token(client, owner_token)
  r = client.get(
    "/api/storage/shared-list/skills/listtest",
    headers={"Authorization": f"Bearer {app_token}"},
  )
  assert r.status_code == 200
  # shared-list now returns the same {entries, next_cursor} shape as
  # apps-list (Codex review #10), each entry a full _list_entry.
  body = r.json()
  names = [e["name"] for e in body["entries"]]
  assert "listed.txt" in names
  assert "next_cursor" in body


def test_app_token_can_list_own_app_storage(client, owner_token):
  """An app's own token can list that app's storage directory."""
  app_id, app_token = _make_app_and_token(client, owner_token)
  client.put(
    f"/api/storage/apps/{app_id}/items/a.json",
    json={"k": 1},
    headers={"Authorization": f"Bearer {app_token}"},
  )
  r = client.get(
    f"/api/storage/apps-list/{app_id}/items",
    headers={"Authorization": f"Bearer {app_token}"},
  )
  assert r.status_code == 200
  names = [e["name"] for e in r.json()["entries"]]
  assert "a.json" in names


def test_cross_app_list_allowed_when_both_sides_permit(client, owner_token):
  """Permitted cross-app read → listing the other app's storage works."""
  caller_id = _create_app(client, owner_token, "caller", cross="read")
  caller_token = _make_app_token(client, owner_token, caller_id)
  target_id = _create_app(client, owner_token, "target", share="read")
  client.put(
    f"/api/storage/apps/{target_id}/items/shared.json",
    json={"k": 1},
    headers={"Authorization": f"Bearer {owner_token}"},
  )
  r = client.get(
    f"/api/storage/apps-list/{target_id}/items",
    headers={"Authorization": f"Bearer {caller_token}"},
  )
  assert r.status_code == 200
  names = [e["name"] for e in r.json()["entries"]]
  assert "shared.json" in names


def test_cross_app_list_blocked_when_not_permitted(client, owner_token):
  """Denied cross-app read → listing the other app's storage is 403."""
  caller_id = _create_app(client, owner_token, "caller")  # cross='none'
  caller_token = _make_app_token(client, owner_token, caller_id)
  target_id = _create_app(client, owner_token, "target", share="read")
  client.put(
    f"/api/storage/apps/{target_id}/items/secret.json",
    json={"k": 1},
    headers={"Authorization": f"Bearer {owner_token}"},
  )
  r = client.get(
    f"/api/storage/apps-list/{target_id}/items",
    headers={"Authorization": f"Bearer {caller_token}"},
  )
  assert r.status_code == 403


def test_deleted_app_token_rejected(client, owner_token):
  """An app token stops working the instant its app is uninstalled.

  get_principal requires the app row to still exist, so a not-yet-expired
  token for a deleted app can't read/recreate/list its storage tree (Codex
  review #1)."""
  app_id, app_token = _make_app_and_token(client, owner_token)
  app_auth = {"Authorization": f"Bearer {app_token}"}
  # Token works while the app exists.
  client.put(f"/api/storage/apps/{app_id}/x.json", json={"k": 1},
             headers=app_auth)
  assert client.get(f"/api/storage/apps/{app_id}/x.json",
                    headers=app_auth).status_code == 200
  # Owner uninstalls the app.
  assert client.delete(
    f"/api/apps/{app_id}",
    headers={"Authorization": f"Bearer {owner_token}"},
  ).status_code == 204
  # The same token now fails auth — not a 404, a 401 (the principal can't
  # be resolved at all).
  assert client.get(f"/api/storage/apps/{app_id}/x.json",
                    headers=app_auth).status_code == 401
  assert client.put(f"/api/storage/apps/{app_id}/y.json", json={"k": 2},
                    headers=app_auth).status_code == 401


def test_uninstall_preserves_storage_tree_for_recovery(client, owner_token):
  """Soft-delete (uninstall) PRESERVES the numeric /data/apps/<id> storage tree
  so a reinstall/recover keeps the app's data; the TTL purge removes it later
  (see test_app_uninstall_reversible.py). Feature 110."""
  import os
  app_id, app_token = _make_app_and_token(client, owner_token)
  client.put(
    f"/api/storage/apps/{app_id}/data.json", json={"k": 1},
    headers={"Authorization": f"Bearer {app_token}"},
  )
  storage_dir = os.path.join(os.environ["DATA_DIR"], "apps", str(app_id))
  assert os.path.isdir(storage_dir)
  assert client.delete(
    f"/api/apps/{app_id}",
    headers={"Authorization": f"Bearer {owner_token}"},
  ).status_code == 204
  # Tombstoned, not destroyed — the data survives the recovery window.
  assert os.path.isdir(storage_dir)
  assert os.path.isfile(os.path.join(storage_dir, "data.json"))


def test_deleted_app_token_rejected_on_shared_storage(client, owner_token):
  """The shared-storage routes reject a deleted app's token too.

  The shared routes use resolve_owner_or_app, not get_principal — the
  fix centralizes the app-row check so BOTH paths reject a stale token
  (Codex review #2)."""
  app_id, app_token = _make_app_and_token(client, owner_token)
  app_auth = {"Authorization": f"Bearer {app_token}"}
  owner_auth = {"Authorization": f"Bearer {owner_token}"}
  client.put("/api/storage/shared/skills/s.md", json={"content": "x"},
             headers=owner_auth)
  # App token can read shared while the app exists.
  assert client.get("/api/storage/shared/skills/s.md",
                    headers=app_auth).status_code == 200
  assert client.delete(f"/api/apps/{app_id}",
                       headers=owner_auth).status_code == 204
  # After uninstall the token is rejected on shared read AND shared-list,
  # not just the numeric per-app routes.
  assert client.get("/api/storage/shared/skills/s.md",
                    headers=app_auth).status_code == 401
  assert client.get("/api/storage/shared-list/skills",
                    headers=app_auth).status_code == 401


def test_app_token_rejected_after_id_reuse(client, owner_token, db):
  """A token can't authenticate against a DIFFERENT app that reused its
  SQLite integer id — the row's rotated token_nonce no longer matches the
  token's stamped app_nonce (Codex review #1)."""
  import app.models as models
  app_id, app_token = _make_app_and_token(client, owner_token)
  app_auth = {"Authorization": f"Bearer {app_token}"}
  assert client.put(f"/api/storage/apps/{app_id}/x.json", json={"k": 1},
                    headers=app_auth).status_code == 204
  # Simulate id reuse: the row at this id is now a different app identity
  # (a fresh install would get a fresh random nonce).
  row = db.query(models.App).filter(models.App.id == app_id).first()
  row.token_nonce = "rotated-deadbeef-nonce"
  db.commit()
  assert client.get(f"/api/storage/apps/{app_id}/x.json",
                    headers=app_auth).status_code == 401


def test_app_token_without_nonce_is_rejected(client, owner_token, db):
  """An app token must name its installation's nonce; the same token with
  the nonce works, without it the app is not authenticated at all."""
  import app.models as models
  app_id = create_local_app(
    client, {"Authorization": f"Bearer {owner_token}"}, name="nonce-app",
  )["id"]
  owner = db.query(models.Owner).one()
  row = db.get(models.App, app_id)
  claims = {"sub": owner.username, "scope": "app", "app_id": app_id}
  path = f"/api/storage/apps/{app_id}/x.json"

  bound = token_auth.create_access_token(
    {**claims, "app_nonce": row.token_nonce}, token_epoch=owner.token_epoch,
  )
  assert client.put(path, json={"k": 1},
                    headers={"Authorization": f"Bearer {bound}"}).status_code == 204

  unbound = token_auth.create_access_token(claims, token_epoch=owner.token_epoch)
  r = client.get(path, headers={"Authorization": f"Bearer {unbound}"})
  assert r.status_code == 401
  assert r.json()["detail"] == "App token no longer valid."
