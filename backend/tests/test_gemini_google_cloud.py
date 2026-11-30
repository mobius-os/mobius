"""Gemini's Google Cloud sign-in, built on the connectors' Google-account sign-in."""

import asyncio
import json
import threading
import time
from urllib.parse import parse_qs, urlparse

import pytest

from app import connector_oauth as oauth
from app import connectors as core
from app import gemini_google_cloud as cloud
from app import providers

PROJECTS = [{"project_id": "my-proj-123", "name": "My project"}]
GOOGLE_CHECK = cloud._check_project


@pytest.fixture(autouse=True)
def _project_check_passes(monkeypatch):
  """Choosing a project calls Google once; tests that are not about that call pass it."""
  async def passes(*_args):
    return None

  monkeypatch.setattr(cloud, "_check_project", passes)


def _sign_in(monkeypatch, data_dir, tokens=None):
  tokens = tokens or {"access_token": "access-1", "refresh_token": "refresh-1", "expires_in": 3600}

  async def exchange(client_id, client_secret, code, verifier):
    assert code == "4/abc" and verifier
    return tokens

  async def projects(access):
    assert access == tokens["access_token"]
    return PROJECTS

  monkeypatch.setattr(oauth, "gcloud_exchange_code", exchange)
  monkeypatch.setattr(oauth, "list_google_projects", projects)
  state = parse_qs(urlparse(cloud.start()).query)["state"][0]
  return asyncio.run(cloud.accept_code(data_dir, "4/abc", state))


def test_the_link_is_googles_code_page_with_a_sealed_verifier():
  query = parse_qs(urlparse(cloud.start()).query)
  assert query["redirect_uri"] == ["https://sdk.cloud.google.com/authcode.html"]
  assert query["code_challenge_method"] == ["S256"]
  flow = oauth.open_flow(query["state"][0])
  assert flow["purpose"] == "gemini-google-cloud" and flow["verifier"]


def test_a_code_lists_projects_and_the_chosen_project_connects(tmp_path, monkeypatch):
  data_dir = str(tmp_path)
  assert _sign_in(monkeypatch, data_dir) == PROJECTS
  assert cloud.project(data_dir) is None, "not connected until a project is chosen"
  stored = (tmp_path / "cli-auth" / "gemini" / "google-cloud.json").read_text()
  assert "refresh-1" not in stored and "access-1" not in stored, "tokens are sealed"

  asyncio.run(cloud.choose_project(data_dir, "my-proj-123"))
  monkeypatch.setattr(providers, "provider_enabled", lambda *_: True)
  gemini = providers.PROVIDERS["gemini"]
  assert gemini.connection_kind(data_dir) == "google_cloud"
  credential = gemini.read_relay_key(data_dir)
  assert credential.base_url.endswith("/projects/my-proj-123/locations/global/publishers/google")
  assert credential.headers == {"authorization": "Bearer access-1", "x-goog-user-project": "my-proj-123"}


def test_a_sign_in_from_another_flow_or_without_lasting_access_is_refused(tmp_path, monkeypatch):
  with pytest.raises(cloud.GoogleCloudSignInError, match="expired"):
    asyncio.run(cloud.accept_code(str(tmp_path), "4/abc", oauth.seal_flow({"purpose": "connector"})))
  with pytest.raises(cloud.GoogleCloudSignInError, match="lasting access"):
    _sign_in(monkeypatch, str(tmp_path), {"access_token": "access-1"})
  with pytest.raises(cloud.GoogleCloudSignInError, match="project"):
    asyncio.run(cloud.choose_project(str(tmp_path), "Not A Project"))


def _expire(tmp_path):
  path = tmp_path / "cli-auth" / "gemini" / "google-cloud.json"
  record = json.loads(path.read_text())
  path.write_text(json.dumps({**record, "expires_at": time.time() - 1}))


def test_an_expiring_token_is_refreshed_and_kept(tmp_path, monkeypatch):
  data_dir = str(tmp_path)
  _sign_in(monkeypatch, data_dir)
  asyncio.run(cloud.choose_project(data_dir, "my-proj-123"))
  _expire(tmp_path)

  async def refresh(discovery, client_id, client_secret, refresh_token):
    assert refresh_token == "refresh-1"
    return {"access_token": "access-2", "expires_in": 3600}

  monkeypatch.setattr(oauth, "refresh_tokens", refresh)
  assert cloud.access_token(data_dir) == "access-2"
  assert cloud.access_token(data_dir) == "access-2", "the new token is stored, not refreshed again"
  assert cloud.project(data_dir) == "my-proj-123", "the refresh token survives a refresh without one"


def test_a_revoked_sign_in_disconnects_but_a_network_blip_keeps_the_last_token(tmp_path, monkeypatch):
  data_dir = str(tmp_path)
  _sign_in(monkeypatch, data_dir)
  asyncio.run(cloud.choose_project(data_dir, "my-proj-123"))
  _expire(tmp_path)

  async def unreachable(*_):
    raise core.ConnectorError("down", transient=True)

  monkeypatch.setattr(oauth, "refresh_tokens", unreachable)
  assert cloud.access_token(data_dir) == "access-1"

  async def revoked(*_):
    raise oauth.OAuthError("revoked")

  monkeypatch.setattr(oauth, "refresh_tokens", revoked)
  assert cloud.access_token(data_dir) is None
  assert cloud.project(data_dir) is None


class GoogleGrants:
  """Google's side of the Cloud SDK client: one authorization per account.

  Every refresh token the shared client issued to an account belongs to that
  one authorization, and revoking any of them ends all of them, as Google's
  revocation does (the owner's gcloud and connector sessions included).
  """

  def __init__(self, monkeypatch, account_of):
    self.account_of = account_of
    self.revoked_accounts = set()
    self.revocations = []
    monkeypatch.setattr(oauth, "refresh_tokens", self._refresh)
    monkeypatch.setattr(oauth, "oauth_json_request", self._request)

  def works(self, refresh_token):
    return self.account_of[refresh_token] not in self.revoked_accounts

  async def _refresh(self, discovery, client_id, client_secret, refresh_token):
    if not self.works(refresh_token):
      raise oauth.OAuthError("invalid_grant")
    return {"access_token": f"access-for-{refresh_token}", "expires_in": 3600}

  async def _request(self, method, url, **kwargs):
    assert url == "https://oauth2.googleapis.com/revoke"
    self.revocations.append(kwargs["form"]["token"])
    self.revoked_accounts.add(self.account_of[kwargs["form"]["token"]])
    return 200, {}, {}


def _sign_in_as(monkeypatch, data_dir, refresh):
  _sign_in(monkeypatch, data_dir, {"access_token": f"access-{refresh}", "refresh_token": refresh, "expires_in": 3600})


ONE_ACCOUNT = {"refresh-1": "me", "refresh-9": "me", "refresh-10": "me", "connector-refresh": "me"}


def test_signing_in_again_keeps_gemini_connected_until_the_new_project_is_chosen(tmp_path, monkeypatch):
  data_dir = str(tmp_path)
  GoogleGrants(monkeypatch, ONE_ACCOUNT)
  _sign_in_as(monkeypatch, data_dir, "refresh-1")
  asyncio.run(cloud.choose_project(data_dir, "my-proj-123"))

  _sign_in_as(monkeypatch, data_dir, "refresh-9")
  assert cloud.project(data_dir) == "my-proj-123", "the working sign-in stays until a project is chosen"
  assert cloud.access_token(data_dir) == "access-refresh-1"

  asyncio.run(cloud.choose_project(data_dir, "my-proj-123"))
  assert cloud.access_token(data_dir) == "access-refresh-9"


def test_reconnecting_the_same_google_account_leaves_the_replacement_usable(tmp_path, monkeypatch):
  """Replacing a sign-in must not revoke the old token: for one account that is the
  same authorization as the new one, so the new connection would die with it."""
  data_dir = str(tmp_path)
  google = GoogleGrants(monkeypatch, ONE_ACCOUNT)
  _sign_in_as(monkeypatch, data_dir, "refresh-1")
  asyncio.run(cloud.choose_project(data_dir, "my-proj-123"))
  _sign_in_as(monkeypatch, data_dir, "refresh-9")
  asyncio.run(cloud.choose_project(data_dir, "my-proj-123"))

  _expire(tmp_path)
  assert cloud.access_token(data_dir) == "access-for-refresh-9", "the replacement still refreshes"
  assert cloud.project(data_dir) == "my-proj-123"
  assert google.revocations == []
  assert google.works("connector-refresh"), "the owner's other sessions on that client are untouched"


def test_replacing_a_pending_sign_in_leaves_the_active_connection_usable(tmp_path, monkeypatch):
  data_dir = str(tmp_path)
  google = GoogleGrants(monkeypatch, ONE_ACCOUNT)
  _sign_in_as(monkeypatch, data_dir, "refresh-1")
  asyncio.run(cloud.choose_project(data_dir, "my-proj-123"))
  _sign_in_as(monkeypatch, data_dir, "refresh-9")
  _sign_in_as(monkeypatch, data_dir, "refresh-10")

  _expire(tmp_path)
  assert cloud.access_token(data_dir) == "access-for-refresh-1", "the active sign-in survives a replaced pending one"
  asyncio.run(cloud.choose_project(data_dir, "my-proj-123"))
  _expire(tmp_path)
  assert cloud.access_token(data_dir) == "access-for-refresh-10"
  assert google.revocations == []


def test_disconnecting_forgets_the_sign_in_here_and_revokes_nothing_at_google(tmp_path, monkeypatch):
  data_dir = str(tmp_path)
  google = GoogleGrants(monkeypatch, ONE_ACCOUNT)
  _sign_in_as(monkeypatch, data_dir, "refresh-1")
  asyncio.run(cloud.choose_project(data_dir, "my-proj-123"))
  _sign_in_as(monkeypatch, data_dir, "refresh-9")
  cloud.forget(data_dir)
  assert cloud.project(data_dir) is None
  assert not (tmp_path / "cli-auth" / "gemini" / "google-cloud.json").exists(), "the pending sign-in is gone too"
  assert google.revocations == []
  assert google.works("connector-refresh"), "other sessions of the same account keep working"


def test_the_chosen_projects_name_is_kept_for_settings(tmp_path, monkeypatch):
  data_dir = str(tmp_path)
  _sign_in(monkeypatch, data_dir)
  asyncio.run(cloud.choose_project(data_dir, "my-proj-123", "My project"))
  assert cloud.project_label(data_dir) == {"id": "my-proj-123", "name": "My project"}
  assert cloud.project_label(str(tmp_path / "other")) is None


def _google_answers(monkeypatch, outcome):
  """Make the project check real, answering with a status or raising an error; returns the requests."""
  seen = []

  async def request(method, url, **kwargs):
    seen.append((method, url, kwargs))
    if isinstance(outcome, Exception):
      raise outcome
    return outcome, {}, {}

  monkeypatch.setattr(cloud, "_check_project", GOOGLE_CHECK)
  monkeypatch.setattr(oauth, "oauth_json_request", request)
  return seen


def test_a_project_is_proven_with_one_gemini_call_before_it_replaces_the_connection(tmp_path, monkeypatch):
  data_dir = str(tmp_path)
  _sign_in(monkeypatch, data_dir)
  asyncio.run(cloud.choose_project(data_dir, "my-proj-123"))
  _sign_in(monkeypatch, data_dir, {"access_token": "access-9", "refresh_token": "refresh-9", "expires_in": 3600})

  seen = _google_answers(monkeypatch, 200)
  asyncio.run(cloud.choose_project(data_dir, "other-proj-456"))
  (method, url, kwargs), = seen
  assert method == "POST"
  assert url == ("https://aiplatform.googleapis.com/v1/projects/other-proj-456/locations/global"
                 "/publishers/google/models/gemini-3.8-flash:countTokens")
  assert kwargs["headers"] == {"Authorization": "Bearer access-9", "x-goog-user-project": "other-proj-456"}
  assert cloud.project(data_dir) == "other-proj-456"


@pytest.mark.parametrize("outcome, message", [
  (403, "did not accept typo-proj-999"),
  (400, "did not accept typo-proj-999"),
  (401, "did not accept typo-proj-999"),
  (429, "Could not check"),
  (503, "Could not check"),
  (core.ConnectorError("down", transient=True), "Could not check"),
])
def test_a_project_google_refuses_or_cannot_check_changes_nothing(tmp_path, monkeypatch, outcome, message):
  data_dir = str(tmp_path)
  _sign_in(monkeypatch, data_dir)
  asyncio.run(cloud.choose_project(data_dir, "my-proj-123"))
  _sign_in(monkeypatch, data_dir, {"access_token": "access-9", "refresh_token": "refresh-9", "expires_in": 3600})
  before = (tmp_path / "cli-auth" / "gemini" / "google-cloud.json").read_text()

  _google_answers(monkeypatch, outcome)
  with pytest.raises(cloud.GoogleCloudSignInError, match=message):
    asyncio.run(cloud.choose_project(data_dir, "typo-proj-999"))
  assert (tmp_path / "cli-auth" / "gemini" / "google-cloud.json").read_text() == before
  assert cloud.project(data_dir) == "my-proj-123"
  assert cloud.access_token(data_dir) == "access-1", "the working sign-in is still the one in use"

  monkeypatch.setattr(cloud, "_check_project", lambda *_: _ok())
  asyncio.run(cloud.choose_project(data_dir, "my-proj-123"))
  assert cloud.access_token(data_dir) == "access-9", "the pending sign-in survived, so Try again works"


async def _ok():
  return None


def test_an_expired_pending_sign_in_asks_to_start_again_without_calling_google(tmp_path, monkeypatch):
  data_dir = str(tmp_path)
  _sign_in(monkeypatch, data_dir)
  path = tmp_path / "cli-auth" / "gemini" / "google-cloud.json"
  record = json.loads(path.read_text())
  record["pending"]["expires_at"] = time.time() - 1
  path.write_text(json.dumps(record))
  seen = _google_answers(monkeypatch, 200)
  with pytest.raises(cloud.GoogleCloudSignInError, match="expired"):
    asyncio.run(cloud.choose_project(data_dir, "my-proj-123"))
  assert seen == []


def test_a_slow_token_refresh_does_not_freeze_the_event_loop(tmp_path, monkeypatch):
  """Signing out while a refresh waits on Google must answer at once, and the
  refresh that finishes afterwards must not bring the signed-out grant back."""
  data_dir = str(tmp_path)
  _sign_in(monkeypatch, data_dir)
  asyncio.run(cloud.choose_project(data_dir, "my-proj-123"))
  _expire(tmp_path)
  started, release = threading.Event(), threading.Event()

  async def slow_refresh(*_args):
    started.set()
    while not release.is_set():
      await asyncio.sleep(0.01)
    return {"access_token": "access-2", "expires_in": 3600}

  monkeypatch.setattr(oauth, "refresh_tokens", slow_refresh)
  result = {}

  async def scenario():
    worker = threading.Thread(target=lambda: result.update(token=cloud.access_token(data_dir)))
    worker.start()
    assert await asyncio.to_thread(started.wait, 5)
    ticks = 0

    async def ticker():
      nonlocal ticks
      while True:
        ticks += 1
        await asyncio.sleep(0.01)

    tick_task = asyncio.create_task(ticker())
    began = time.monotonic()
    cloud.forget(data_dir)
    elapsed = time.monotonic() - began
    tick_task.cancel()
    release.set()
    await asyncio.to_thread(worker.join, 5)
    return elapsed, ticks

  elapsed, ticks = asyncio.run(scenario())
  assert elapsed < 1, "forget did not wait for the refresh"
  assert result["token"] is None, "the signed-out grant is not revived by the refresh that was in flight"
  assert cloud.project(data_dir) is None
