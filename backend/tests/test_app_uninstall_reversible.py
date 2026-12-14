"""Reversible app uninstall (feature 110).

Uninstall must soft-delete (tombstone) a mini-app, preserving its source +
runtime data, so a reinstall reattaches to the SAME numeric id + data instead
of minting a fresh empty app. Recovery is agent-driven and consistent with
chats: POST /api/apps/{id}/recover, plus reinstall-reattach for store apps.
"""
from app.chat_writer import create_chat

import hashlib
import io
import json
from datetime import datetime, timedelta, UTC
from pathlib import Path
from unittest.mock import patch, MagicMock
from urllib.parse import urlparse

import pytest

from app import models
from app.config import get_settings
from test_app_fixtures import accept_app_consent, write_git_package

JSX = "export default function App() { return <div>ok</div> }"


@pytest.fixture(autouse=True)
def _bypass_cron_scaffold():
  with patch("app.install.CRON_SCAFFOLD", Path("/nonexistent/scaffold.sh")):
    yield


@pytest.fixture
def bypass_url_validation():
  with patch("app.install._validate_url_safe",
             lambda url: (url, urlparse(url).netloc, urlparse(url).hostname)):
    yield


def _png_bytes() -> bytes:
  from PIL import Image
  buf = io.BytesIO()
  Image.new("RGB", (16, 16), (139, 108, 247)).save(buf, format="PNG")
  return buf.getvalue()


def _make_response(status, body, headers=None):
  r = MagicMock()
  r.status_code = status
  r.content = body
  r.text = body.decode("utf-8", errors="replace")
  r.headers = headers or {}
  return r


class _StreamCtx:
  def __init__(self, status, body, headers=None):
    self._resp = _make_response(status, body, headers)
    self._chunks = [body]

  async def __aenter__(self):
    return self

  async def __aexit__(self, *exc):
    return False

  def __getattr__(self, name):
    return getattr(self._resp, name)

  async def aiter_bytes(self):
    for chunk in self._chunks:
      yield chunk


def _fake_async_client(responses):
  class _FakeClient:
    async def __aenter__(self):
      return self

    async def __aexit__(self, *exc):
      return False

    def stream(self, method, url, **kwargs):
      if url not in responses:
        return _StreamCtx(404, b"")
      return _StreamCtx(*responses[url])

  return lambda *a, **kw: _FakeClient()


MANIFEST = {
  "id": "revtest",
  "name": "Rev Test",
  "version": "1.0.0",
  "description": "reversible-uninstall fixture",
  "entry": "index.jsx",
  "icon": "icon.png",
  "permissions": {"cross_app_access": "none", "share_with_apps": "none"},
  "runtime": {"imports": ["react"], "esm_deps": []},
}
BASE = "https://raw.githubusercontent.com/x/app-revtest/main/"


def _app_token(client, auth, app_id):
  """Mint the app's token, first accepting what it asks for (Store apps wait)."""
  accept_app_consent(client, auth, app_id)
  minted = client.post("/api/auth/app-token", headers=auth, json={"app_id": app_id})
  assert minted.status_code == 200, minted.text
  return minted.json()["token"]


def _install(client, auth, manifest=MANIFEST, base=BASE):
  responses = {
    base + "mobius.json": (200, json.dumps(manifest).encode()),
    base + "index.jsx": (200, JSX.encode()),
    base + "icon.png": (200, _png_bytes()),
  }
  bare = write_git_package(
    Path(get_settings().data_dir) / ".test-git-packages" / manifest["id"],
    {
      "mobius.json": json.dumps(manifest),
      "index.jsx": JSX,
      "icon.png": _png_bytes(),
    },
  )
  with patch(
    "app.install._derive_repo_ref", return_value=(bare.as_uri(), "main"),
  ), patch("app.install.httpx.AsyncClient",
           side_effect=_fake_async_client(responses)):
    r = client.post("/api/apps/install", headers=auth,
                    json={"manifest_url": base + "mobius.json"})
  assert r.status_code == 201, r.text
  return r.json()


def _seed_data(app_id, name="entries.json", body="[1,2,3]"):
  """Write a runtime data file to the id-keyed storage tree."""
  d = Path(get_settings().data_dir) / "apps" / str(app_id)
  d.mkdir(parents=True, exist_ok=True)
  (d / name).write_text(body)
  return d / name


def test_uninstall_soft_deletes_and_preserves_data(
  client, auth, db, bypass_url_validation,
):
  app = _install(client, auth)
  app_id = app["id"]
  data_file = _seed_data(app_id)

  r = client.delete(f"/api/apps/{app_id}", headers=auth)
  assert r.status_code == 204, r.text

  # Row tombstoned, not gone; data tree preserved.
  row = db.query(models.App).filter(models.App.id == app_id).first()
  assert row is not None
  assert row.deleted_at is not None
  assert data_file.exists()
  assert data_file.read_text() == "[1,2,3]"

  # Hidden from the drawer list and a direct fetch.
  listed = client.get("/api/apps/", headers=auth).json()
  assert app_id not in [a["id"] for a in listed]
  assert client.get(f"/api/apps/{app_id}", headers=auth).status_code == 404


def test_reinstall_reattaches_same_id_and_data(
  client, auth, db, bypass_url_validation,
):
  app = _install(client, auth)
  app_id = app["id"]
  old_token = _app_token(client, auth, app_id)
  old_nonce = db.query(models.App).filter(models.App.id == app_id).one().token_nonce
  data_file = _seed_data(app_id, body="kept")

  assert client.delete(f"/api/apps/{app_id}", headers=auth).status_code == 204

  again = _install(client, auth)  # same manifest_url
  assert again["mode"] == "update"       # revived, not a fresh install
  assert again["id"] == app_id           # SAME numeric id
  assert again["slug"] == app["slug"]    # no slug flip

  row = db.query(models.App).filter(models.App.id == app_id).first()
  assert row.deleted_at is None
  assert row.token_nonce != old_nonce
  assert data_file.exists() and data_file.read_text() == "kept"
  assert client.get(
    f"/api/storage/apps/{app_id}/entries.json",
    headers={"Authorization": f"Bearer {old_token}"},
  ).status_code == 401
  assert app_id in [a["id"] for a in client.get("/api/apps/", headers=auth).json()]


def test_recover_endpoint_restores_app(client, auth, db, bypass_url_validation):
  app = _install(client, auth)
  app_id = app["id"]
  data_file = _seed_data(app_id, body="recover-me")
  assert client.delete(f"/api/apps/{app_id}", headers=auth).status_code == 204

  receipt = db.query(models.Notification).filter_by(title="App deleted").one()
  assert receipt.actions[0]["resource_id"] == str(app_id)

  payload = {"notification_id": receipt.id}
  r = client.post(f"/api/apps/{app_id}/recover", headers=auth, json=payload)
  assert r.status_code == 200, r.text
  assert r.json()["ok"] is True
  assert r.json()["completed_at"]
  repeated = client.post(
    f"/api/apps/{app_id}/recover", headers=auth, json=payload,
  )
  assert repeated.status_code == 200, repeated.text
  assert repeated.json()["completed_at"] == r.json()["completed_at"]
  db.refresh(receipt)
  assert receipt.actions[0]["completed_at"] == r.json()["completed_at"]

  db.expire_all()
  row = db.query(models.App).filter(models.App.id == app_id).first()
  assert row.deleted_at is None
  assert data_file.read_text() == "recover-me"
  assert app_id in [a["id"] for a in client.get("/api/apps/", headers=auth).json()]


def test_deleting_an_app_ends_its_schedule_activation_and_recovery_starts_a_new_one(
  client, auth, db, bypass_url_validation,
):
  """Recovered at 09:20, the app does not catch up an occurrence from before."""
  from datetime import UTC, datetime

  from app import app_cron, cron_activation

  app_id = _install(client, auth)["id"]
  state = app_cron.schedule_state_dir(app_id)
  state.mkdir(parents=True, exist_ok=True)
  (state / "init-cron.sh").write_text(
    'ENTRY="* * * * * python3 /app/scripts/app-job-runner.py --scheduled '
    f"--wall-clock Europe/Belgrade '30 2 * * *' {app_id} /data/apps/x/fetch.sh\"\n"
    'SCHEDULE_TZ="Europe/Belgrade"\nSCHEDULE_SOURCE="30 2 * * *"\n'
  )
  old = datetime(2026, 1, 1, tzinfo=UTC)
  cron_activation.ensure_activation(
    state, "fetch.sh", "Europe/Belgrade", "30 2 * * *", old,
  )

  assert client.delete(f"/api/apps/{app_id}", headers=auth).status_code == 204
  assert cron_activation.activation(
    state, "fetch.sh", "Europe/Belgrade", "30 2 * * *",
  ) is None

  receipt = db.query(models.Notification).filter_by(title="App deleted").one()
  payload = {"notification_id": receipt.id}
  assert client.post(
    f"/api/apps/{app_id}/recover", headers=auth, json=payload,
  ).status_code == 200
  started = cron_activation.activation(
    state, "fetch.sh", "Europe/Belgrade", "30 2 * * *",
  )
  assert started is not None and started > old
  # A retried recovery keeps the interval it started.
  assert client.post(
    f"/api/apps/{app_id}/recover", headers=auth, json=payload,
  ).status_code == 200
  assert cron_activation.activation(
    state, "fetch.sh", "Europe/Belgrade", "30 2 * * *",
  ) == started


def test_recover_refreshes_tombstoned_old_runtime_bundle(
  client, auth, db, bypass_url_validation,
):
  from app.app_compile_contract import COMPILED_RUNTIME_BANNER

  app = _install(client, auth)
  app_id = app["id"]
  row = db.query(models.App).filter(models.App.id == app_id).one()
  current = Path(row.compiled_path)
  current_bytes = current.read_bytes()
  current_banner = COMPILED_RUNTIME_BANNER.encode("ascii")
  assert current_bytes.startswith(current_banner)

  old_banner = b"/* mobius-compiled-runtime-abi:1 */"
  old_bytes = old_banner + current_bytes[len(current_banner):]
  old_digest = hashlib.sha256(old_bytes).hexdigest()
  old_bundle = current.parent / f"app-{app_id}-{old_digest}.js"
  old_bundle.write_bytes(old_bytes)
  row.compiled_path = str(old_bundle)
  db.commit()
  current.unlink()

  assert client.delete(f"/api/apps/{app_id}", headers=auth).status_code == 204
  response = client.post(f"/api/apps/{app_id}/recover", headers=auth)

  assert response.status_code == 200, response.text
  db.expire_all()
  recovered = db.query(models.App).filter(models.App.id == app_id).one()
  recovered_bundle = Path(recovered.compiled_path)
  assert recovered.deleted_at is None
  assert recovered_bundle.read_bytes().startswith(current_banner)
  assert recovered_bundle != old_bundle
  assert not old_bundle.exists()


def test_recover_never_reactivates_pre_uninstall_app_token(
  client, auth, bypass_url_validation,
):
  app = _install(client, auth)
  app_id = app["id"]
  token = _app_token(client, auth, app_id)
  app_auth = {"Authorization": f"Bearer {token}"}

  assert client.get("/api/apps/", headers=app_auth).status_code == 200

  assert client.delete(f"/api/apps/{app_id}", headers=auth).status_code == 204
  assert client.post(
    f"/api/apps/{app_id}/recover", headers=auth,
  ).status_code == 200

  assert client.get("/api/apps/", headers=app_auth).status_code == 401


def test_recover_expired_returns_410(client, auth, db, bypass_url_validation):
  app = _install(client, auth)
  app_id = app["id"]
  row = db.query(models.App).filter(models.App.id == app_id).first()
  row.deleted_at = datetime.now(UTC).replace(tzinfo=None) - timedelta(days=8)
  db.commit()

  r = client.post(f"/api/apps/{app_id}/recover", headers=auth)
  assert r.status_code == 410


def test_recover_active_returns_404(client, auth, bypass_url_validation):
  app = _install(client, auth)
  r = client.post(f"/api/apps/{app['id']}/recover", headers=auth)
  assert r.status_code == 404


def test_purge_after_ttl_hard_deletes(client, auth, db, bypass_url_validation, monkeypatch):
  from app import key_vault
  forgotten = []

  async def forget(app_id):
    forgotten.append(app_id)
  monkeypatch.setattr(key_vault, "forget_app", forget)
  app = _install(client, auth)
  app_id = app["id"]
  data_file = _seed_data(app_id)
  # An app model provider's engine home (threads, transcripts) is id-keyed.
  engine_home = Path(get_settings().data_dir) / "cli-auth" / f"app-{app_id}"
  (engine_home / "claude").mkdir(parents=True)
  (engine_home / "claude" / "transcript.jsonl").write_text("{}")
  assert client.delete(f"/api/apps/{app_id}", headers=auth).status_code == 204

  # Age the tombstone past the TTL, then a list call sweeps it.
  row = db.query(models.App).filter(models.App.id == app_id).first()
  row.deleted_at = datetime.now(UTC).replace(tzinfo=None) - timedelta(days=8)
  db.commit()

  client.get("/api/apps/", headers=auth)

  db.expire_all()
  assert db.query(models.App).filter(models.App.id == app_id).first() is None
  assert not data_file.exists()
  assert not engine_home.exists()
  # The freed id may be reused, so its key grants go with it.
  assert forgotten == [app_id]


def test_trash_then_recover_keeps_the_installation_its_key_grants_name(
  client, auth, db, bypass_url_validation, tmp_path,
):
  """Trash and recovery rotate the app's tokens but keep its installation,
  so a key grant given before the trash holds for the recovered app's new
  token, never for the token from before."""
  from app import key_vault
  from app.deps import get_principal
  from app.routes import keys as keys_routes
  kv = key_vault._vault_rules()
  store = kv.Vault(tmp_path / "vault")
  app = _install(client, auth)
  app_id = app["id"]
  row = db.get(models.App, app_id)
  install, nonce = row.install_id, row.token_nonce
  assert app["install_id"] == install
  site = {"host": "api.example.com", "methods": ["GET"], "paths": ["/*"]}
  store.put_key("lent", {"value": "dummy-lent-0123456789", "inject": {"type": "header", "name": "X-Key"},
                         "grants": {"apps": [{"id": app_id, "install": install, "sites": [site]}]}})

  def borrows(token):
    caller = kv.parse_caller(keys_routes._caller(get_principal(token=token, db=db)))
    return store.authorize("lent", caller, "GET", "api.example.com", "/x").values["value"] == "dummy-lent-0123456789"

  assert borrows(_app_token(client, auth, app_id))
  assert client.delete(f"/api/apps/{app_id}", headers=auth).status_code == 204
  db.expire_all()
  assert db.get(models.App, app_id).install_id == install
  assert client.post(f"/api/apps/{app_id}/recover", headers=auth).status_code == 200
  db.expire_all()
  row = db.get(models.App, app_id)
  assert row.install_id == install and row.token_nonce != nonce
  assert borrows(_app_token(client, auth, app_id))


def test_trashed_apps_model_settings_survive_saves_until_permanent_delete(
  client, auth, db, bypass_url_validation, monkeypatch,
):
  """A trashed app's background row and switch wait for its recovery, but a
  permanent delete frees the id, so a later app must not inherit them."""
  from app import key_vault, providers

  async def forget(app_id):
    return None
  monkeypatch.setattr(key_vault, "forget_app", forget)
  app_id = _install(client, auth)["id"]
  assert client.delete(f"/api/apps/{app_id}", headers=auth).status_code == 204
  data_dir = get_settings().data_dir
  app_row = {"provider": f"app-{app_id}", "model": "old-model", "effort": "high", "enabled": True}
  claude = {"provider": "claude", "model": "claude-opus-4-8", "effort": "low", "enabled": True}
  providers.write_agent_settings(data_dir, {
    "background_agents": {"providers": [app_row, claude]},
    "model_providers_enabled": {f"app-{app_id}": False, "mobius": False},
  })
  saved = client.post(
    "/api/settings", json={"background_agents": {"providers": [claude]}}, headers=auth,
  )
  assert saved.status_code == 200, saved.text
  assert providers._load_agent_settings(data_dir)["background_agents"] == {
    "providers": [app_row, claude],
  }

  assert client.delete(f"/api/apps/{app_id}/permanent", headers=auth).status_code == 204

  stored = providers._load_agent_settings(data_dir)
  assert stored["background_agents"] == {"providers": [claude]}
  assert stored["model_providers_enabled"] == {"mobius": False}


def test_a_draft_from_before_recovery_keeps_the_recovered_apps_row(
  client, auth, db, bypass_url_validation, monkeypatch,
):
  """Settings hid the app's row while it was in the trash, so a draft built
  then omits it. Saving that draft after recovery must keep the saved row."""
  from app import providers

  app_id = _install(client, auth)["id"]
  data_dir = get_settings().data_dir
  provider_id = f"app-{app_id}"
  app_row = {"provider": provider_id, "model": "m1", "effort": "high", "enabled": True}
  claude = {"provider": "claude", "model": "claude-opus-4-8", "effort": "medium", "enabled": True}
  providers.write_agent_settings(data_dir, {
    "background_agents": {"providers": [app_row, claude]},
  })
  assert client.delete(f"/api/apps/{app_id}", headers=auth).status_code == 204
  shown = client.get("/api/settings", headers=auth).json()["background_agents"]["providers"]
  assert provider_id not in [row["provider"] for row in shown]
  receipt = db.query(models.Notification).filter_by(title="App deleted").one()
  recovered = client.post(
    f"/api/apps/{app_id}/recover", headers=auth, json={"notification_id": receipt.id},
  )
  assert recovered.status_code == 200, recovered.text
  # The recovered app's model connection is selectable again.
  real_selectable = providers.provider_selectable
  monkeypatch.setattr(
    providers, "provider_selectable",
    lambda d, provider: provider == provider_id or real_selectable(d, provider),
  )

  draft = [{**row, "effort": "low"} if row["provider"] == "claude" else row for row in shown]
  saved = client.post(
    "/api/settings", json={"background_agents": {"providers": draft}}, headers=auth,
  )

  assert saved.status_code == 200, saved.text
  stored = providers._load_agent_settings(data_dir)["background_agents"]["providers"]
  assert stored[0] == app_row
  assert stored[1] == {**claude, "effort": "low"}


def test_permanent_delete_keeps_the_apps_data_while_the_vault_is_down(
  client, auth, db, bypass_url_validation, monkeypatch,
):
  from app import key_vault
  async def vault_down(app_id):
    raise key_vault.VaultUnavailable("vault is down")
  monkeypatch.setattr(key_vault, "forget_app", vault_down)
  app_id = _install(client, auth)["id"]
  data_file = _seed_data(app_id)
  assert client.delete(f"/api/apps/{app_id}", headers=auth).status_code == 204
  response = client.delete(f"/api/apps/{app_id}/permanent", headers=auth)
  assert response.status_code == 503
  db.expire_all()
  assert db.query(models.App).filter(models.App.id == app_id).first() is not None
  assert data_file.exists(), "nothing is removed before the vault forgets the app"


def test_provider_app_purge_detaches_but_preserves_native_project(
  client, auth, db, bypass_url_validation,
):
  app_id = _install(client, auth)["id"]
  data_root = Path(get_settings().data_dir)
  project_id = "81d0f51c-cf79-4e82-b0f2-110864cf914e"
  chat_id = "e85ab07c-4b40-4883-9ae7-ff18cfd0c8a8"
  project_root = data_root / "projects" / project_id
  project_root.mkdir(parents=True)
  (project_root / "keep.txt").write_text("snapshot-owned")
  db.add(create_chat(id=chat_id, title="Native project", messages=[]))
  db.add(models.Project(
    id=project_id,
    name="Native project",
    project_type="provider:template",
    root_path=f"projects/{project_id}",
    chat_id=chat_id,
    source_app_id=app_id,
    template_snapshot_json={"name": "Snapshot"},
  ))
  db.commit()

  assert client.delete(f"/api/apps/{app_id}", headers=auth).status_code == 204
  app = db.get(models.App, app_id)
  app.deleted_at = datetime.now(UTC).replace(tzinfo=None) - timedelta(days=8)
  db.commit()
  assert client.get("/api/apps/", headers=auth).status_code == 200

  db.expire_all()
  project = db.get(models.Project, project_id)
  assert project is not None
  assert project.source_app_id is None
  assert (project_root / "keep.txt").read_text() == "snapshot-owned"


def test_purge_keeps_the_row_when_id_keyed_storage_survives(
  client, auth, db, bypass_url_validation, monkeypatch,
):
  """A failed storage wipe must not free the integer id for reuse.

  App.id has no AUTOINCREMENT, so a freed id can be handed to the next install.
  If the hard-delete committed the row deletion while /data/apps/<id> lingered,
  that replacement app could read the orphaned tree under its own credentials.
  So the row (hence the id) must stay claimed until the storage is really gone.
  """
  from app.routes import apps as apps_route

  app_id = _install(client, auth)["id"]
  data_file = _seed_data(app_id)
  assert client.delete(f"/api/apps/{app_id}", headers=auth).status_code == 204
  row = db.query(models.App).filter(models.App.id == app_id).first()
  row.deleted_at = datetime.now(UTC).replace(tzinfo=None) - timedelta(days=8)
  db.commit()

  def _boom(path):
    raise OSError("simulated storage removal failure")

  monkeypatch.setattr(apps_route, "_rmtree_strict", _boom)

  # The sweep must not 500 the drawer, and must leave the tombstone in place.
  assert client.get("/api/apps/", headers=auth).status_code == 200
  db.expire_all()
  survivor = db.query(models.App).filter(models.App.id == app_id).first()
  assert survivor is not None, "id was freed while its storage survived"
  assert survivor.deleted_at is not None
  assert data_file.exists()


def test_rmtree_strict_removes_a_symlinked_root_instead_of_following_it(tmp_path):
  """A symlinked storage root must be removed (the link), never left behind.

  Path.exists() follows a symlink, so a DANGLING root link would look
  already-gone and survive — later readable under a reused id if its target
  reappears. _rmtree_strict must drop the link itself, for both a live and a
  dangling target, and never delete the link's target tree.
  """
  import os as _os
  from app.routes import apps as apps_route

  # Dangling link: removed cleanly, nothing raised.
  dangling = tmp_path / "dangling"
  dangling.symlink_to(tmp_path / "nowhere")
  apps_route._rmtree_strict(dangling)
  assert not _os.path.lexists(dangling)

  # Live link to a real tree: the LINK is removed, the target is untouched.
  target = tmp_path / "real"
  (target).mkdir()
  (target / "keep.txt").write_text("keep me")
  link = tmp_path / "live"
  link.symlink_to(target)
  apps_route._rmtree_strict(link)
  assert not _os.path.lexists(link)
  assert (target / "keep.txt").read_text() == "keep me"


def test_data_wipe_reports_failure_when_data_survives(
  client, auth, db, bypass_url_validation, monkeypatch,
):
  """DELETE /data must not answer 204 while artifact values remain on disk."""
  from app.routes import apps as apps_route

  app_id = _install(client, auth)["id"]
  data_file = _seed_data(app_id)
  before = db.query(models.App).filter(models.App.id == app_id).one().token_nonce

  def _boom(path):
    raise OSError("simulated wipe failure")

  monkeypatch.setattr(apps_route, "_rmtree_strict", _boom)
  response = client.delete(f"/api/apps/{app_id}/data", headers=auth)

  assert response.status_code == 500, response.text
  assert data_file.exists(), "the wipe reported failure but deleted the data"
  db.expire_all()
  after = db.query(models.App).filter(models.App.id == app_id).one()
  assert after.deleted_at is None, "the app must stay live after a failed wipe"
  assert after.token_nonce == before, "nonce rotated despite the wipe failing"


def test_tombstoned_app_module_and_frame_404(
  client, auth, owner_token, bypass_url_validation,
):
  app = _install(client, auth)
  app_id = app["id"]
  assert client.delete(f"/api/apps/{app_id}", headers=auth).status_code == 204
  # A cached deep-link must not render a deleted app. The module endpoint takes
  # the token as a query param (dynamic import() can't set headers); the frame
  # is public.
  assert client.get(
    f"/api/apps/{app_id}/module?token={owner_token}"
  ).status_code == 404
  assert client.get(f"/api/apps/{app_id}/frame").status_code == 404


def test_tombstoned_app_standalone_route_404(
  client, auth, bypass_url_validation,
):
  app = _install(client, auth)
  app_id, slug = app["id"], app["slug"]
  assert client.delete(f"/api/apps/{app_id}", headers=auth).status_code == 204
  # A home-screen PWA deep-link must not render an uninstalled app.
  assert client.get(f"/apps/{slug}/manifest.json").status_code == 404


def test_tombstoned_app_cannot_mint_token(
  client, auth, owner_token, bypass_url_validation,
):
  """No fresh app authority for an uninstalled app — the mint endpoint 404s,
  which also keeps its cron/run-job endpoints unreachable. Revive makes it
  mintable again (security contract, feature 110 Q12)."""
  app = _install(client, auth)
  app_id = app["id"]
  assert client.delete(f"/api/apps/{app_id}", headers=auth).status_code == 204
  r = client.post("/api/auth/app-token", json={"app_id": app_id},
                  headers={"Authorization": f"Bearer {owner_token}"})
  assert r.status_code == 404


def test_tombstoned_app_no_slug_redirect_or_static(
  client, auth, bypass_url_validation,
):
  """The /<slug> alias redirect and /app-assets static resolver both treat a
  tombstoned app as absent (feature 110)."""
  from app.main import (
    _top_level_app_slug_alias, _open_app_runtime_for_static_asset,
  )
  app = _install(client, auth)
  app_id, slug = app["id"], app["slug"]
  assert _top_level_app_slug_alias(slug) == slug
  runtime, pin = _open_app_runtime_for_static_asset(slug=slug)
  assert runtime is not None
  pin.close()

  assert client.delete(f"/api/apps/{app_id}", headers=auth).status_code == 204
  assert _top_level_app_slug_alias(slug) is None
  assert _open_app_runtime_for_static_asset(slug=slug) == (None, None)
  assert _open_app_runtime_for_static_asset(app_id=app_id) == (None, None)


# --- delete app data (wipe storage, keep app installed) ---


def test_delete_app_data_wipes_storage_and_keeps_app(
  client, auth, db, bypass_url_validation,
):
  """DELETE /api/apps/{id}/data must wipe the id-keyed storage tree while
  leaving the app fully installed: the DB row stays live (deleted_at IS NULL),
  the app is still listed, and only the runtime data is gone."""
  app = _install(client, auth)
  app_id = app["id"]
  old_token = _app_token(client, auth, app_id)
  old_nonce = db.query(models.App).filter(models.App.id == app_id).one().token_nonce
  data_file = _seed_data(app_id, body="wipe-me")
  storage_dir = Path(get_settings().data_dir) / "apps" / str(app_id)
  assert data_file.exists()

  r = client.delete(f"/api/apps/{app_id}/data", headers=auth)
  assert r.status_code == 204, r.text

  # Storage tree gone.
  assert not data_file.exists()
  assert not storage_dir.exists()

  # App row still LIVE — not tombstoned, not hard-deleted.
  db.expire_all()
  row = db.query(models.App).filter(models.App.id == app_id).first()
  assert row is not None
  assert row.deleted_at is None
  assert row.token_nonce != old_nonce
  assert client.put(
    f"/api/storage/apps/{app_id}/stale.json",
    json={"stale": True},
    headers={"Authorization": f"Bearer {old_token}"},
  ).status_code == 401

  # Still listed and still reachable (unlike an uninstall, the app stays).
  listed = client.get("/api/apps/", headers=auth).json()
  assert app_id in [a["id"] for a in listed]
  assert client.get(f"/api/apps/{app_id}", headers=auth).status_code == 200


def test_delete_app_data_stops_the_job_holding_the_old_token(
  client, auth, bypass_url_validation,
):
  """The wipe's new nonce refuses a running job's token, so the job is ended
  instead of holding the app's run lock until its token expires."""
  from tests.test_app_consent import _leased_job, _stopped

  app_id = _install(client, auth)["id"]
  job = _leased_job(app_id)
  assert client.delete(f"/api/apps/{app_id}/data", headers=auth).status_code == 204
  assert _stopped(job)


def test_delete_app_data_stops_a_running_job_before_erasing(
  client, auth, bypass_url_validation, monkeypatch,
):
  """A job writes its job-state folder inside the erased tree directly, so it
  must be gone before the erase starts, or it could recreate files there."""
  from app import app_jobs
  from app.routes import apps as apps_routes
  from tests.test_app_consent import _leased_job, _stopped

  app_id = _install(client, auth)["id"]
  job = _leased_job(app_id)
  alive_at_erase = []
  erase = apps_routes._rmtree_strict

  def spy(path):
    alive_at_erase.append(app_jobs._start_ticks(job.pid) is not None)
    erase(path)

  monkeypatch.setattr(apps_routes, "_rmtree_strict", spy)
  assert client.delete(f"/api/apps/{app_id}/data", headers=auth).status_code == 204
  assert _stopped(job)
  assert alive_at_erase == [False]


def test_a_job_token_minted_during_a_data_wipe_waits_for_the_new_nonce(
  client, auth, db, bypass_url_validation,
):
  """A run starting while a wipe holds the app's storage lock gets its token
  only after the new nonce commits, so it cannot write into the tree while it
  is being erased or keep a token the wipe refuses."""
  import asyncio
  from types import SimpleNamespace

  from app import auth as app_auth, fs_locks, models, schemas
  from app.routes.auth import create_app_job_token_endpoint

  app_id = _install(client, auth)["id"]
  owner = db.query(models.Owner).one()
  app = db.get(models.App, app_id)

  async def mint_during_wipe():
    async with fs_locks.app_storage_lock(app_id):  # held by the wipe
      mint = asyncio.create_task(create_app_job_token_endpoint(
        schemas.AppTokenRequest(app_id=app_id), owner, SimpleNamespace(chat_id=None), db,
      ))
      await asyncio.sleep(0.05)
      assert not mint.done()
      app.token_nonce = "rotated-by-the-wipe"
      db.commit()
    return await mint

  token = asyncio.run(mint_during_wipe())["token"]
  assert app_auth.decode_access_token(token)["app_nonce"] == "rotated-by-the-wipe"


def test_delete_app_data_404s_tombstoned(client, auth, db, bypass_url_validation):
  """A wipe on an uninstalled (tombstoned) app 404s — it resolves through the
  live-app filter, so a data wipe can't touch a soft-deleted app's preserved
  tree (which the recovery window still owns)."""
  app = _install(client, auth)
  app_id = app["id"]
  assert client.delete(f"/api/apps/{app_id}", headers=auth).status_code == 204
  assert client.delete(f"/api/apps/{app_id}/data", headers=auth).status_code == 404


def test_delete_app_data_preserves_tombstoned_storage(
  client, auth, db, bypass_url_validation, monkeypatch,
):
  """A wipe request that loses the liveness race to uninstall must not delete
  the preserved id-keyed tree. The first live-app check has already passed here;
  the app enters its recovery window before the storage-lock body runs."""
  from app.database import SessionLocal
  from app.routes import apps as apps_route
  from app.timeutil import now_naive_utc

  app = _install(client, auth)
  app_id = app["id"]
  data_file = _seed_data(app_id, body="preserve-me")

  real_app_storage_lock = apps_route.fs_locks.app_storage_lock
  tombstoned = False

  class _TombstoneOnEnter:
    def __init__(self, lock):
      self._lock = lock

    async def __aenter__(self):
      nonlocal tombstoned
      await self._lock.__aenter__()
      if not tombstoned:
        tombstoned = True
        other_db = SessionLocal()
        try:
          row = other_db.query(models.App).filter(models.App.id == app_id).first()
          row.deleted_at = now_naive_utc()
          other_db.commit()
        finally:
          other_db.close()
      return self

    async def __aexit__(self, exc_type, exc, tb):
      return await self._lock.__aexit__(exc_type, exc, tb)

  def race_lock(lock_app_id):
    return _TombstoneOnEnter(real_app_storage_lock(lock_app_id))

  monkeypatch.setattr(apps_route.fs_locks, "app_storage_lock", race_lock)

  r = client.delete(f"/api/apps/{app_id}/data", headers=auth)
  assert r.status_code == 404
  assert data_file.exists()
  assert data_file.read_text() == "preserve-me"


def test_delete_app_data_on_empty_tree_succeeds(
  client, auth, db, bypass_url_validation,
):
  """Wiping an app that has never written data is a no-op success — the
  rmtree is ignore_errors, so an absent tree is fine."""
  app = _install(client, auth)
  app_id = app["id"]
  r = client.delete(f"/api/apps/{app_id}/data", headers=auth)
  assert r.status_code == 204, r.text
  assert app_id in [a["id"] for a in client.get("/api/apps/", headers=auth).json()]


# --- feature 113: soft-delete tooling (live_app helper, now_naive_utc) ---


def test_validate_app_404s_tombstoned(client, auth, db, bypass_url_validation):
  """A tombstoned app must not validate.

  validate_app was the one per-app read path the feature-110 sweep AND two
  reviews all missed — it queried by id with no deleted_at filter. This is
  the regression guard for the 113 live_app_or_404 conversion.
  """
  app = _install(client, auth)
  app_id = app["id"]
  assert client.delete(f"/api/apps/{app_id}", headers=auth).status_code == 204
  assert client.get(
    f"/api/apps/{app_id}/validate", headers=auth
  ).status_code == 404


def test_app_read_endpoints_hide_tombstoned(
  client, auth, db, bypass_url_validation,
):
  """Every owner-facing per-app GET resolves through the live-app filter, so a
  future read endpoint that forgets it fails CI (the scatter 113 centralizes)."""
  app = _install(client, auth)
  app_id = app["id"]
  assert client.delete(f"/api/apps/{app_id}", headers=auth).status_code == 204
  for path in (
    f"/api/apps/{app_id}",
    f"/api/apps/{app_id}/validate",
    f"/api/apps/{app_id}/update-candidate-preview",
  ):
    assert client.get(path, headers=auth).status_code == 404, path


def test_live_app_helpers(client, auth, db, bypass_url_validation):
  """live_app returns None / live_app_or_404 raises 404 for a tombstoned or
  missing app; both return the row when live (the App analogue of
  get_active_chat_or_404)."""
  from fastapi import HTTPException
  from app.resource_access import live_app, live_app_or_404
  app = _install(client, auth)
  app_id = app["id"]
  assert live_app(db, app_id) is not None
  assert live_app_or_404(db, app_id).id == app_id

  assert client.delete(f"/api/apps/{app_id}", headers=auth).status_code == 204
  db.expire_all()
  assert live_app(db, app_id) is None
  with pytest.raises(HTTPException) as ei:
    live_app_or_404(db, app_id)
  assert ei.value.status_code == 404

  assert live_app(db, 10_000_001) is None
  with pytest.raises(HTTPException):
    live_app_or_404(db, 10_000_001)


def test_now_naive_utc_returns_naive():
  """now_naive_utc centralizes the datetime.now(UTC).replace(tzinfo=None)
  boilerplate the soft-delete write/compare sites repeat (App wrote naive,
  Chat wrote aware — this aligns them)."""
  from app.timeutil import now_naive_utc
  v = now_naive_utc()
  assert v.tzinfo is None


# --- cron-tombstone declaration robustness ------------------------------


def _write_init_cron(source_dir: Path) -> Path:
  """Drop a harmless init-cron.sh into an app's source tree.

  The real scaffold installs a crontab entry; this stub exercises the durable
  tombstone/restore path without declaring a schedule.
  """
  script = source_dir / "init-cron.sh"
  script.write_text("#!/bin/bash\nexit 0\n")
  return script


def test_tombstone_disables_init_cron_replay(
  client, auth, db, bypass_url_validation,
):
  """Tombstoning moves the durable declaration aside until recovery."""
  app = _install(client, auth)
  app_id = app["id"]
  source_dir = Path(
    db.query(models.App).filter(models.App.id == app_id).first().source_dir
  )
  script = _write_init_cron(source_dir)
  tombstoned = source_dir / "init-cron.sh.tombstoned"

  assert client.delete(f"/api/apps/{app_id}", headers=auth).status_code == 204

  # The live app no longer presents a schedule declaration.
  assert not script.exists()
  assert tombstoned.exists()


def test_recover_reenables_init_cron_replay(
  client, auth, db, bypass_url_validation,
):
  """Recovery restores init-cron.sh for supervised schedule reconciliation."""
  app = _install(client, auth)
  app_id = app["id"]
  source_dir = Path(
    db.query(models.App).filter(models.App.id == app_id).first().source_dir
  )
  script = _write_init_cron(source_dir)
  tombstoned = source_dir / "init-cron.sh.tombstoned"

  assert client.delete(f"/api/apps/{app_id}", headers=auth).status_code == 204
  assert tombstoned.exists() and not script.exists()

  assert client.post(
    f"/api/apps/{app_id}/recover", headers=auth
  ).status_code == 200

  # Renamed back into place; the tombstoned copy is gone.
  assert script.exists()
  assert not tombstoned.exists()


def test_recover_migrates_preserved_direct_cron_without_executing_it(
  client, auth, db, bypass_url_validation,
):
  """A pre-supervision replay script is parsed and replaced, never run."""
  app = _install(client, auth)
  app_id = app["id"]
  source_dir = Path(
    db.query(models.App).filter(models.App.id == app_id).first().source_dir
  )
  job = source_dir / "fetch.sh"
  job.write_text("#!/bin/sh\n", encoding="utf-8")
  (source_dir / "init-cron.sh").write_text(
    f'ENTRY="15 4 * * * {job} {app_id}"\n', encoding="utf-8",
  )

  from app import app_git, applied_app_runtime
  row = db.get(models.App, app_id)
  app_git.commit_local(source_dir, "accept fixture job")
  row.source_commit = app_git.head_sha(source_dir, app_git.LOCAL_BRANCH)
  row.runtime_revision = None
  db.commit()
  assert applied_app_runtime.bootstrap_legacy_runtimes(db) == (1, [])

  assert client.delete(f"/api/apps/{app_id}", headers=auth).status_code == 204

  with patch("app.app_cron.register_cron") as register, \
       patch("app.app_cron.read_crontab", return_value=""), \
       patch("app.routes.apps.subprocess.run") as direct_run:
    response = client.post(f"/api/apps/{app_id}/recover", headers=auth)

  assert response.status_code == 200, response.text
  register.assert_called_once_with(
    source_dir.name, "15 4 * * *", job.resolve(), app_id,
  )
  # The invariant is that the app-owned replay script is never EXECUTED —
  # only parsed. Asserting "no subprocess at all" overshot that: patching
  # `<module>.subprocess.run` rebinds the attribute on the shared subprocess
  # module, so it also captures unrelated platform-owned calls such as
  # reconciliation's crontab read. Assert the real guarantee instead.
  executed = [
    call for call in direct_run.call_args_list
    if "init-cron.sh" in str(call.args[0] if call.args else call)
  ]
  assert executed == [], f"replay script was executed: {executed}"


@pytest.mark.parametrize("location", ["source", "storage"])
@pytest.mark.parametrize("project_deleted", [False, True])
def test_linked_project_files_survive_app_uninstall_and_purge(
  client, auth, db, bypass_url_validation, location, project_deleted,
):
  """Source ownership, not template provider, protects live and recoverable work."""
  import uuid

  app_id = _install(client, auth)["id"]
  app = db.get(models.App, app_id)
  data_root = Path(get_settings().data_dir)
  root = (
    Path(app.source_dir) if location == "source"
    else data_root / "apps" / str(app_id) / "sources" / "standalone"
  )
  root.mkdir(parents=True, exist_ok=True)
  source = root / "keep.txt"
  source.write_text("existing builder work")
  project_id = str(uuid.uuid4())
  project = models.Project(
    id=project_id,
    name="Linked builder work",
    project_type="builder:template",
    root_path=str(root.relative_to(data_root)),
    # Deliberately no provider FK: the source-owning app is not necessarily
    # the app that contributed this project's template.
    template_snapshot_json={"imported_from": {"management": "linked"}},
    deleted_at=datetime.now(UTC).replace(tzinfo=None) if project_deleted else None,
  )
  db.add(project)
  db.commit()

  response = client.delete(f"/api/apps/{app_id}", headers=auth)
  assert response.status_code == (204 if project_deleted else 409)
  if not project_deleted:
    assert response.json()["detail"]["project_id"] == project_id

  # Simulate an app tombstone predating import as well as an ordinary uninstall.
  app.deleted_at = datetime.now(UTC).replace(tzinfo=None) - timedelta(days=8)
  db.commit()
  assert client.get("/api/apps/", headers=auth).status_code == 200
  db.expire_all()
  assert db.get(models.App, app_id) is not None
  assert db.get(models.Project, project_id) is not None
  assert source.read_text() == "existing builder work"
