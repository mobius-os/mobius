"""A new self-hosted install follows Stable; every other instance keeps its channel."""

import pytest

from app import models, owner_provision, platform_channel, setup_code


def _provision(db):
  return owner_provision.provision_owner(db, "owner", password=None)


def test_the_setup_page_starts_a_new_install_on_stable(client):
  response = client.post("/api/auth/setup", json={
    "setup_code": setup_code.current(), "username": "owner", "password": "a-long-password-1",
  })

  assert response.status_code == 200, response.text
  assert platform_channel.read_channel() == "stable"


def test_the_desktop_bootstrap_starts_a_new_install_on_stable(db):
  _provision(db)

  assert platform_channel.read_channel() == "stable"


def test_a_saved_choice_is_kept(db):
  platform_channel.write_channel("main")

  _provision(db)

  assert platform_channel.read_channel() == "main"


def test_an_unreadable_choice_is_kept(db):
  platform_channel.STATE_PATH.write_text("not json")

  _provision(db)

  assert platform_channel.STATE_PATH.read_text() == "not json"


def test_a_second_owner_attempt_leaves_an_existing_instance_on_main(db):
  _provision(db)
  platform_channel.STATE_PATH.unlink()

  with pytest.raises(owner_provision.OwnerAlreadyConfigured):
    owner_provision.provision_owner(db, "second", password=None)

  assert platform_channel.read_channel() == "main"


def test_an_install_on_railway_records_no_channel(db, monkeypatch):
  monkeypatch.setenv("RAILWAY_PROJECT_ID", "project")

  _provision(db)

  assert not platform_channel.STATE_PATH.exists()


def test_the_managed_sign_in_first_owner_records_no_channel(client, db, monkeypatch):
  from tests.test_auth import configure_managed_sso, configure_runtime_identity

  settings = configure_managed_sso(monkeypatch)
  configure_runtime_identity(monkeypatch, {
    "linked": True, "issuer": settings.mobius_sso_issuer, "subject": "user_managed-owner",
    "instance_id": settings.mobius_sso_instance_id,
  })

  assert client.get("/api/auth/setup/status").json()["auth_mode"] == "mobius"
  assert db.query(models.Owner).count() == 1
  assert not platform_channel.STATE_PATH.exists()


def test_a_failed_write_still_creates_the_owner_and_follows_main(db, monkeypatch):
  def full_disk(*_args, **_kwargs):
    raise OSError("no space left on device")
  monkeypatch.setattr(platform_channel, "write_channel", full_disk)

  assert _provision(db).username == "owner"
  assert platform_channel.read_channel() == "main"
