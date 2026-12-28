"""A new install follows Stable where its image is one; every other instance keeps its channel."""

import shutil
import subprocess

import pytest

from app import models, owner_provision, platform_channel, platform_edit_mode, setup_code

OFFICIAL = "https://github.com/mobius-os/mobius.git"


def _installed_from(origin: str | None) -> None:
  root = platform_edit_mode.platform_root()
  shutil.rmtree(root, ignore_errors=True)
  subprocess.run(["git", "init", "-q", str(root)], check=True)
  if origin:
    subprocess.run(["git", "-C", str(root), "remote", "add", "origin", origin], check=True)


@pytest.fixture(autouse=True)
def official_install():
  _installed_from(OFFICIAL)
  yield
  shutil.rmtree(platform_edit_mode.platform_root(), ignore_errors=True)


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


@pytest.mark.parametrize("origin", [
  "https://github.com/someone/mobius.git", "https://git.example.com/mirrors/mobius.git", None,
])
def test_an_install_from_another_source_keeps_following_its_main(db, origin):
  """A fork or mirror may carry no Stable releases, so it would be offered nothing."""
  _installed_from(origin)

  _provision(db)

  assert not platform_channel.STATE_PATH.exists()
  assert platform_channel.read_channel() == "main"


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


@pytest.mark.parametrize("told", [None, "", "main", "beta"])
def test_a_hosted_install_not_started_from_the_stable_image_follows_main(db, monkeypatch, told):
  """It is newer than the last release, so on Stable it would be offered nothing."""
  monkeypatch.setenv("RAILWAY_PROJECT_ID", "project")
  if told is not None:
    monkeypatch.setenv(platform_channel.NEW_INSTALL_CHANNEL_ENV, told)

  _provision(db)

  assert not platform_channel.STATE_PATH.exists()


def test_a_new_hosted_instance_follows_stable_until_its_owner_chooses(client, db, monkeypatch):
  from tests.test_auth import configure_managed_sso, configure_runtime_identity

  monkeypatch.setenv("RAILWAY_PROJECT_ID", "project")
  monkeypatch.setenv(platform_channel.NEW_INSTALL_CHANNEL_ENV, "stable")
  settings = configure_managed_sso(monkeypatch)
  configure_runtime_identity(monkeypatch, {
    "linked": True, "issuer": settings.mobius_sso_issuer, "subject": "user_managed-owner",
    "instance_id": settings.mobius_sso_instance_id,
  })

  assert client.get("/api/auth/setup/status").json()["auth_mode"] == "mobius"
  assert db.query(models.Owner).count() == 1
  assert platform_channel.read_channel() == "stable"

  platform_channel.write_channel("main")
  assert client.get("/api/auth/setup/status").status_code == 200
  assert platform_channel.read_channel() == "main"


def test_a_running_hosted_instance_stays_on_main(client, db, monkeypatch):
  """Its owner exists already, so neither a sign-in nor an update records a channel."""
  from tests.test_auth import configure_managed_sso, configure_runtime_identity

  _provision(db)
  platform_channel.STATE_PATH.unlink()
  monkeypatch.setenv("RAILWAY_PROJECT_ID", "project")
  monkeypatch.setenv(platform_channel.NEW_INSTALL_CHANNEL_ENV, "stable")
  settings = configure_managed_sso(monkeypatch)
  configure_runtime_identity(monkeypatch, {
    "linked": True, "issuer": settings.mobius_sso_issuer, "subject": "user_managed-owner",
    "instance_id": settings.mobius_sso_instance_id,
  })

  assert client.get("/api/auth/setup/status").json()["auth_mode"] == "mobius"
  assert not platform_channel.STATE_PATH.exists()
  assert platform_channel.read_channel() == "main"


def test_a_failed_write_still_creates_the_owner_and_follows_main(db, monkeypatch):
  def full_disk(*_args, **_kwargs):
    raise OSError("no space left on device")
  monkeypatch.setattr(platform_channel, "write_channel", full_disk)

  assert _provision(db).username == "owner"
  assert platform_channel.read_channel() == "main"


@pytest.mark.parametrize("failure", [
  OSError("cannot allocate memory"), subprocess.TimeoutExpired("git", 30),
])
def test_an_origin_git_cannot_read_still_creates_the_owner_and_follows_main(db, monkeypatch, failure):
  def unreadable(*_args, **_kwargs):
    raise failure
  monkeypatch.setattr(platform_channel, "origin_url", unreadable)

  assert _provision(db).username == "owner"
  assert not platform_channel.STATE_PATH.exists()
