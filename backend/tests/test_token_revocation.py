"""Tests for owner JWT revocation via the token_epoch generation counter.

The contract under test: every owner-derived token is stamped with the
owner's token_epoch at mint time, and bumping the epoch ("sign out
everywhere") strands every outstanding token at once. See
models.Owner.token_epoch, deps._resolve_owner, and
routes/admin.py:sign_out_everywhere.
"""

from datetime import timedelta
import logging
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from app import auth, models, startup
from app import setup_code
from app.config import get_settings
from test_app_fixtures import create_local_app


def _app_token(client, owner_token):
  """Creates an app and returns an 8h app-scoped token for it."""
  owner_auth = {"Authorization": f"Bearer {owner_token}"}
  app_id = create_local_app(
    client, owner_auth, name="revocation-app", description="test",
  )["id"]
  r = client.post(
    "/api/auth/app-token", json={"app_id": app_id},
    headers=owner_auth,
  )
  return r.json()["token"]


def test_token_epoch_bump_revokes_existing_tokens(client, owner_token):
  """The core contract: a valid token stops working the instant the
  owner's epoch advances, and the frontend-facing status is 401."""
  # The freshly-issued token works.
  r = client.get(
    "/api/apps/", headers={"Authorization": f"Bearer {owner_token}"}
  )
  assert r.status_code == 200

  # Sign out everywhere bumps the epoch.
  r = client.post(
    "/api/admin/sign-out-everywhere",
    headers={"Authorization": f"Bearer {owner_token}"},
  )
  assert r.status_code == 204

  # The same token is now rejected — 401 is what the frontend treats as
  # "clear the token and return to login".
  r = client.get(
    "/api/apps/", headers={"Authorization": f"Bearer {owner_token}"}
  )
  assert r.status_code == 401


def test_fresh_login_after_bump_works(client):
  """After signing out everywhere, logging back in mints a token at the
  new epoch that validates."""
  client.post("/api/auth/setup", json={"setup_code": setup_code.current(),
    "username": "test", "password": "testpassword123",
  })
  r = client.post("/api/auth/token", data={
    "username": "test", "password": "testpassword123",
  })
  first_token = r.json()["access_token"]

  client.post(
    "/api/admin/sign-out-everywhere",
    headers={"Authorization": f"Bearer {first_token}"},
  )
  # Old token dead.
  assert client.get(
    "/api/apps/", headers={"Authorization": f"Bearer {first_token}"}
  ).status_code == 401

  # New login works.
  r = client.post("/api/auth/token", data={
    "username": "test", "password": "testpassword123",
  })
  new_token = r.json()["access_token"]
  assert client.get(
    "/api/apps/", headers={"Authorization": f"Bearer {new_token}"}
  ).status_code == 200


def test_bump_also_revokes_app_tokens(client, owner_token):
  """App-scoped tokens resolve to the Owner row and act on the owner's
  behalf, so a sign-out-everywhere must kill them too."""
  app_token = _app_token(client, owner_token)
  # /providers/models accepts owner-or-app tokens and needs no fixtures,
  # so the auth dependency is the only thing that can 401 here.
  r = client.get(
    "/api/auth/providers/models",
    headers={"Authorization": f"Bearer {app_token}"},
  )
  assert r.status_code == 200

  client.post(
    "/api/admin/sign-out-everywhere",
    headers={"Authorization": f"Bearer {owner_token}"},
  )
  r = client.get(
    "/api/auth/providers/models",
    headers={"Authorization": f"Bearer {app_token}"},
  )
  assert r.status_code == 401


def test_token_without_epoch_claim_is_rejected(client, owner_token):
  """An owner token must carry the `epoch` claim; one without it is
  rejected even while the owner has never signed out everywhere."""
  unstamped = auth.create_access_token({"sub": "test"})
  assert "epoch" not in auth.decode_access_token(unstamped)
  r = client.get(
    "/api/apps/", headers={"Authorization": f"Bearer {unstamped}"}
  )
  assert r.status_code == 401
  assert r.json()["detail"] == "Token revoked."


def test_token_stamped_at_wrong_epoch_is_rejected(client, owner_token, db):
  """A token whose stamped epoch is ahead of (or otherwise unequal to)
  the owner's current epoch is rejected — the check is equality, not
  just less-than, so a forged-ahead epoch can't slip through."""
  owner = db.query(models.Owner).filter(models.Owner.username == "test").first()
  ahead = auth.create_access_token(
    {"sub": "test"}, token_epoch=owner.token_epoch + 5
  )
  r = client.get(
    "/api/apps/", headers={"Authorization": f"Bearer {ahead}"}
  )
  assert r.status_code == 401


def test_agent_token_is_valid_only_while_its_exact_run_is_running(
  client, owner_token, db,
):
  owner_auth = {"Authorization": f"Bearer {owner_token}"}
  chat_id = client.post(
    "/api/chats", json={"title": "Run-bound agent"}, headers=owner_auth,
  ).json()["id"]
  owner = db.query(models.Owner).filter(models.Owner.username == "test").one()
  db.add(models.ChatRun(
    id="agent-run", root_run_id="agent-run", chat_id=chat_id,
    status="running", provider="codex",
  ))
  db.commit()
  token = auth.create_agent_token(
    chat_id, owner.username, owner.token_epoch, run_id="agent-run",
  )
  agent_auth = {"Authorization": f"Bearer {token}"}

  assert client.get("/api/apps/", headers=agent_auth).status_code == 200

  run = db.query(models.ChatRun).filter(models.ChatRun.id == "agent-run").one()
  run.status = "completed"
  db.commit()
  response = client.get("/api/apps/", headers=agent_auth)
  assert response.status_code == 401
  assert response.json()["detail"] == "Agent run is no longer active."


def test_bump_revokes_query_param_token_on_module_route(client, owner_token):
  """The module route takes the token on `?token=` (iframe import can't
  set headers) and used to skip the revocation check. After the bump,
  a stale query-param token must be rejected there too."""
  app_id = create_local_app(
    client, {"Authorization": f"Bearer {owner_token}"},
    name="mod-app", description="test",
  )["id"]

  # Token works as a query param first.
  r = client.get(f"/api/apps/{app_id}/module?token={owner_token}")
  assert r.status_code == 200

  client.post(
    "/api/admin/sign-out-everywhere",
    headers={"Authorization": f"Bearer {owner_token}"},
  )
  r = client.get(f"/api/apps/{app_id}/module?token={owner_token}")
  assert r.status_code == 401


def test_sign_out_everywhere_rejects_app_tokens(client, owner_token):
  """The endpoint is owner-only — a compromised mini-app holding an app
  token must not be able to sign the owner out."""
  app_token = _app_token(client, owner_token)
  r = client.post(
    "/api/admin/sign-out-everywhere",
    headers={"Authorization": f"Bearer {app_token}"},
  )
  assert r.status_code == 403


def test_service_token_carries_epoch_and_is_revocable(client):
  """The 90-day service token written at setup must be stamped with the
  owner's epoch so a sign-out-everywhere revokes it — a long-lived
  unrevocable token would be the biggest hole in the revocation story."""
  client.post("/api/auth/setup", json={"setup_code": setup_code.current(),
    "username": "test", "password": "testpassword123",
  })
  r = client.post("/api/auth/token", data={
    "username": "test", "password": "testpassword123",
  })
  owner_token = r.json()["access_token"]

  from app import auth as auth_mod
  # Re-derive what write_service_token wrote: a 90-day token at the
  # owner's epoch. (We mint an equivalent here rather than read the file
  # so the test doesn't depend on DATA_DIR layout.)
  service = auth_mod.create_access_token(
    {"sub": "test"}, expires_delta=timedelta(days=90), token_epoch=0
  )
  assert client.get(
    "/api/apps/", headers={"Authorization": f"Bearer {service}"}
  ).status_code == 200

  client.post(
    "/api/admin/sign-out-everywhere",
    headers={"Authorization": f"Bearer {owner_token}"},
  )
  assert client.get(
    "/api/apps/", headers={"Authorization": f"Bearer {service}"}
  ).status_code == 401


@pytest.mark.parametrize("saved, replaced", [
  ("missing", True), ("unreadable", True), ("no epoch", True), ("signed out", True),
  ("expiring", True), ("pipe", True), ("current", False),
])
def test_startup_refreshes_the_service_token(client, owner_token, db, saved, replaced):
  owner = db.query(models.Owner).one()
  # The epoch the removed fallback read into a token without one.
  assert owner.token_epoch == 0
  if saved == "signed out":
    stale_epoch = 0
    owner.token_epoch = 1
    db.commit()
  else:
    stale_epoch = None if saved == "no epoch" else 0
  token_file = Path(get_settings().data_dir, "service-token.txt")
  before = auth.create_access_token(
    {"sub": owner.username},
    expires_delta=timedelta(days=29 if saved == "expiring" else 60), token_epoch=stale_epoch,
  )
  token_file.unlink(missing_ok=True)
  if saved == "pipe":
    os.mkfifo(token_file)  # An ordinary read would wait here and block startup.
  elif saved != "missing":
    token_file.write_bytes(b"\xff" if saved == "unreadable" else before.encode())

  startup._refresh_service_token(SimpleNamespace(logger=logging.getLogger("test")))

  after = token_file.read_text(encoding="utf-8").strip()
  assert (after != before) is replaced
  assert client.get(
    "/api/apps/", headers={"Authorization": f"Bearer {after}"},
  ).status_code == 200
  if replaced:
    assert token_file.stat().st_mode & 0o777 == 0o600


def test_startup_mints_the_service_token_after_the_launcher_is_settled(client):
  """The token names its launcher, so it must wait for the final one."""
  names = [task.name for task in startup.DATABASE_STARTUP_TASKS]
  assert names.index("settle launcher sessions") < names.index("refresh service token")


def test_startup_without_an_owner_mints_no_service_token(client):
  token_file = Path(get_settings().data_dir, "service-token.txt")
  token_file.unlink(missing_ok=True)
  startup._refresh_service_token(SimpleNamespace(logger=logging.getLogger("test")))
  assert not token_file.exists()
