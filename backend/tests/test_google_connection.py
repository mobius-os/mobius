"""Settings › Google: one personal-mode client and one consent screen connect Gmail, Calendar and Drive.

A Google-shaped fake serves the three MCP resources (handshake open, calls
gated by published protected-resource metadata), Google's authorization server
without self-registration, its token, revocation and userinfo endpoints,
driven through the real connection, sign-in and callback code.
"""

import json
from urllib.parse import parse_qs, urlparse

import httpx
import pytest

from app import connector_oauth as cox
from app import connectors as core
from app import google_workspace
from app import key_vault
from app import models

GMAIL = "https://gmailmcp.googleapis.com/mcp/v1"
CALENDAR = "https://calendarmcp.googleapis.com/mcp/v1"
DRIVE = "https://drivemcp.googleapis.com/mcp/v1"
AUTHORIZE = "https://accounts.google.com/o/oauth2/v2/auth"
AUTH = "https://www.googleapis.com/auth/"
EVERY_SCOPE = " ".join(google_workspace.consent_scopes())
_REAL_ASYNC_CLIENT = httpx.AsyncClient


class FakeGoogle:
  def __init__(self):
    self.codes = {}       # code -> the scope the owner granted
    self.issued = 0
    self.refreshable = {}  # refresh token -> the scope it was granted
    self.revoked = []
    self.secrets_seen = []
    self.tool_calls = []  # (tool, the access token it carried)

  def authorize(self, authorize_url: str, code: str, granted: str | None = None) -> dict:
    query = parse_qs(urlparse(authorize_url).query)
    assert authorize_url.startswith(AUTHORIZE)
    self.codes[code] = granted if granted is not None else query["scope"][0]
    return query

  def handler(self, request: httpx.Request) -> httpx.Response:
    host, path = request.url.host, request.url.path
    form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()} if (
      request.headers.get("content-type", "").startswith("application/x-www-form-urlencoded")
    ) else {}
    if host.endswith("mcp.googleapis.com"):
      if path.startswith("/.well-known/oauth-protected-resource"):
        return httpx.Response(200, json={
          "resource": f"https://{host}/mcp/v1",
          "authorization_servers": ["https://accounts.google.com/"],
        })
      body = json.loads(request.content or b"{}")
      meta = body.get("params", {}).get("_meta", {})
      if version := meta.get("io.modelcontextprotocol/protocolVersion"):
        assert request.headers["mcp-protocol-version"] == version
        assert request.headers["mcp-method"] == body["method"]
        if body["method"] == "tools/call":
          assert request.headers["mcp-name"] == body["params"]["name"]
      if body.get("method") == "notifications/initialized":
        return httpx.Response(202)
      if body.get("method") == "tools/call":
        self.tool_calls.append((body["params"]["name"], request.headers.get("authorization")))
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": body.get("id"), "result": {
          "content": [{"type": "text", "text": "done"}]}})
      names = {"gmailmcp.googleapis.com": ["search_threads", "send_message", "trash_thread"],
               "calendarmcp.googleapis.com": ["list_events", "delete_event"],
               "drivemcp.googleapis.com": ["search_files", "trash_file", "a_future_tool"]}[host]
      result = {"tools": [{"name": name} for name in names]} if body.get("method") == "tools/list" else {
        "protocolVersion": "2025-06-18", "serverInfo": {"name": "StatelessServer"},
        "capabilities": {"tools": {}},
      }
      return httpx.Response(200, json={"jsonrpc": "2.0", "id": body.get("id"), "result": result})
    if host == "accounts.google.com" and path.startswith("/.well-known/"):
      return httpx.Response(200, json={
        "issuer": "https://accounts.google.com",
        "authorization_endpoint": AUTHORIZE,
        "token_endpoint": "https://oauth2.googleapis.com/token",
        "revocation_endpoint": "https://oauth2.googleapis.com/revoke",
        "code_challenge_methods_supported": ["S256"],
        "token_endpoint_auth_methods_supported": ["client_secret_post"],
      })
    if host == "oauth2.googleapis.com" and path == "/token":
      self.secrets_seen.append(form.get("client_secret"))
      if form.get("grant_type") == "refresh_token":
        granted = self.refreshable.get(form.get("refresh_token"))
        if granted is None:
          return httpx.Response(400, json={"error": "invalid_grant"})
        self.issued += 1
        return httpx.Response(200, json={
          "access_token": f"access-{self.issued}", "expires_in": 3599, "token_type": "Bearer", "scope": granted,
        })
      granted = self.codes.pop(form.get("code"), None)
      if granted is None:
        return httpx.Response(400, json={"error": "invalid_grant"})
      self.issued += 1
      self.refreshable[f"refresh-{self.issued}"] = granted
      return httpx.Response(200, json={
        "access_token": f"access-{self.issued}", "refresh_token": f"refresh-{self.issued}",
        "expires_in": 3599, "token_type": "Bearer", "scope": granted,
      })
    if host == "oauth2.googleapis.com" and path == "/revoke":
      self.revoked.append(form.get("token"))
      return httpx.Response(200)
    if host == "openidconnect.googleapis.com" and path == "/v1/userinfo":
      return httpx.Response(200, json={"email": "owner@example.com"})
    return httpx.Response(404)


class FakeVault:
  """The key vault's owner and platform calls, kept in memory."""

  def __init__(self):
    self.keys = {}
    self.reads = []
    self.locked = set()  # sealed to the vault password and not unlocked now

  async def call(self, method, path, payload=None, *, caller=None):
    if method == "GET" and path == "/keys":
      return {"keys": [{"name": name, **record, "locked": name in self.locked, "unlocked_until": None}
                       for name, record in self.keys.items()]}
    name = path.split("/")[2].split("?")[0]
    if method == "GET" and "/value?part=" in path:
      part = path.split("?part=")[1]
      if name not in self.keys:
        raise key_vault.VaultRefused(404, f"No key named {name}")
      if name in self.locked:
        raise key_vault.VaultRefused(423, f"{name} is locked. The owner unlocks it in Settings › Keys.")
      self.reads.append((name, part, caller))
      return {"value": next(p["value"] for p in self.keys[name]["parts"] if p["name"] == part)}
    if method == "PUT":
      self.keys[name] = {**payload, "caller": caller}
      return {"name": name}
    if method == "DELETE":
      self.keys.pop(name, None)
      return {"ok": True}
    raise AssertionError((method, path))


def _no_blocking_vault_call(*args, **kwargs):
  raise AssertionError("the Google client is read without blocking the server")


@pytest.fixture
def vault(monkeypatch):
  fake = FakeVault()
  monkeypatch.setattr(key_vault, "vault_call", fake.call)
  monkeypatch.setattr(key_vault, "vault_call_sync", _no_blocking_vault_call)
  return fake


@pytest.fixture
def google(monkeypatch, vault):
  fake = FakeGoogle()
  monkeypatch.setattr(core, "_safe_endpoint", lambda url: (url, httpx.URL(url).host, httpx.URL(url).host))
  monkeypatch.setattr(core.httpx, "AsyncClient", lambda **kwargs: _REAL_ASYNC_CLIENT(
    transport=httpx.MockTransport(fake.handler), timeout=kwargs.get("timeout"), follow_redirects=False,
  ))
  return fake


def _connect(client, auth, secret="personal-secret", client_id="personal-client"):
  return client.post("/api/google-connection", headers=auth,
                     json={"client_id": client_id, "client_secret": secret})


def _consent(client, google, authorize_url, code, granted=None):
  query = google.authorize(authorize_url, code, granted)
  return client.get("/api/connectors/oauth/callback",
                    params={"code": code, "state": query["state"][0]}, follow_redirects=False)


def _status(client, auth):
  return client.get("/api/google-connection", headers=auth).json()


def test_one_connect_asks_google_once_for_every_service(client, auth, google):
  started = _connect(client, auth)
  assert started.status_code == 200, started.text
  assert "personal-secret" not in started.text
  query = parse_qs(urlparse(started.json()["authorize_url"]).query)
  assert query["client_id"] == ["personal-client"]
  assert query["scope"] == [EVERY_SCOPE]
  # One consent line per access level, read and write apart, as Google lists them.
  assert EVERY_SCOPE.split() == ["openid", "email", *(AUTH + scope for scope in (
    "gmail.readonly", "gmail.compose", "gmail.modify",
    "calendar.events.readonly", "calendar.events", "calendar.calendarlist.readonly",
    "calendar.events.freebusy", "drive.readonly", "drive.file"))]
  assert sorted(query["resource"]) == sorted([GMAIL, CALENDAR, DRIVE])  # RFC 8707, one per server

  page = _consent(client, google, started.json()["authorize_url"], "code-1")
  assert page.status_code == 200 and "connected" in page.text
  assert google.secrets_seen == ["personal-secret"]  # one exchange for all three

  status = _status(client, auth)
  assert status["account"] == "owner@example.com"
  assert status["client_id"] == "personal-client" and status["client_key"] == "Google"
  assert all(s["connected"] for s in status["services"].values())
  assert {k: s["access"] for k, s in status["services"].items()} == {
    "gmail": ["Read", "Drafts and sending", "Full access"],
    "calendar": ["View events", "Edit events", "See your calendars", "See free and busy times"],
    "drive": ["Read", "Files used with Möbius"]}
  listed = client.get("/api/connectors", headers=auth).json()["connectors"]
  assert {c["url"] for c in listed if c["signed_in"]} == {GMAIL, CALENDAR, DRIVE}


def test_a_service_unticked_on_google_stays_disconnected_until_granted(client, auth, google):
  started = _connect(client, auth).json()
  without_drive = " ".join(s for s in EVERY_SCOPE.split() if not s.startswith(f"{AUTH}drive"))
  _consent(client, google, started["authorize_url"], "code-1", granted=without_drive)

  status = _status(client, auth)
  assert status["services"]["gmail"]["connected"] and status["services"]["calendar"]["connected"]
  assert status["services"]["drive"]["connected"] is False
  assert status["services"]["drive"]["detail"] == "Not granted on the sign-in screen."
  listed = client.get("/api/connectors", headers=auth).json()["connectors"]
  drive = next(c for c in listed if c["url"] == DRIVE)
  assert drive["signed_in"] is False and drive["status"] == "oauth_required"  # withheld from the agent

  # Granting it later reuses the saved client: no secret, the same one screen.
  again = _connect(client, auth, secret="")
  assert again.status_code == 200, again.text
  _consent(client, google, again.json()["authorize_url"], "code-2")
  assert _status(client, auth)["services"]["drive"]["connected"] is True


def test_each_service_holds_exactly_what_was_allowed_on_google(client, auth, google):
  started = _connect(client, auth).json()
  granted = " ".join(["openid", "email", *(AUTH + scope for scope in (
    "gmail.readonly", "gmail.compose", "calendar.events.readonly", "drive.readonly"))])
  _consent(client, google, started["authorize_url"], "code-1", granted=granted)
  services = _status(client, auth)["services"]
  assert services["gmail"]["access"] == ["Read", "Drafts and sending"]
  assert services["calendar"]["access"] == ["View events"]
  assert services["drive"]["access"] == ["Read"]
  # What Google's screen could still add, so Settings offers "Add access" only then.
  assert services["gmail"]["not_granted"] == ["Full access"]
  assert services["calendar"]["not_granted"] == ["Edit events", "See your calendars", "See free and busy times"]
  assert services["drive"]["not_granted"] == ["Files used with Möbius"]


def _broker(db, url, method, params, rpc_id=4):
  return _broker_response(db, url, method, params, rpc_id).json()


def _broker_response(db, url, method, params, rpc_id=4, query=""):
  from fastapi.testclient import TestClient

  from app.main import app
  row = db.query(models.Connector).filter_by(url=url).one()
  db.refresh(row)
  capability = core.mint_broker_capability(row.id, row.capability_id, chat_id="chat-1")
  with TestClient(app, client=("127.0.0.1", 43110)) as loopback:
    return loopback.post(f"/api/connectors/{row.id}/broker{query}", headers={
      "Authorization": f"Bearer {capability}", "Content-Type": "application/json",
      "Accept": "application/json, text/event-stream",
    }, json={"jsonrpc": "2.0", "id": rpc_id, "method": method, "params": params})


def _granting(client, auth, google, *scopes):
  started = _connect(client, auth).json()
  granted = " ".join(["openid", "email", *(AUTH + scope for scope in scopes)])
  _consent(client, google, started["authorize_url"], "code-1", granted=granted)
  return granted


def test_the_agent_sees_every_tool_and_which_need_a_permission_not_granted(client, auth, db, google):
  _granting(client, auth, google, "gmail.readonly", "gmail.compose", "calendar.events", "drive.readonly")

  def listed(url):
    return {t["name"]: t.get("description") for t in _broker(db, url, "tools/list", {})["result"]["tools"]}

  gmail = listed(GMAIL)
  assert gmail["search_threads"] is None  # granted: no note
  assert "Needs the owner" not in gmail["send_message"]
  assert gmail["trash_thread"].startswith("Needs the owner's Gmail permission “Full access”, not granted yet.")
  assert set(listed(CALENDAR)) == {"list_events", "delete_event"}
  drive = listed(DRIVE)
  assert drive["trash_file"].startswith("Needs the owner's Google Drive permission “Files used with Möbius”")
  assert drive["a_future_tool"] is None  # unknown to Möbius: Google enforces it


def test_tools_on_demand_list_the_same_tools_with_the_same_permission_notes(client, auth, db, google):
  _granting(client, auth, google, "gmail.readonly", "gmail.compose", "calendar.events", "drive.readonly")

  def listed(url):
    reply = _broker_response(db, url, "tools/list", {}, query="?tools=on_demand").json()
    return {t["name"]: t["description"] for t in reply["result"]["tools"]}

  gmail = listed(GMAIL)
  assert set(gmail) == {"search_threads", "send_message", "trash_thread", core.TOOL_INSTRUCTIONS_TOOL}
  assert gmail["search_threads"] == ""  # granted: no note
  assert gmail["trash_thread"].startswith("Needs the owner's Gmail permission “Full access”, not granted yet.")
  # A tool no offered permission allows is left out here too.
  assert set(listed(CALENDAR)) == {"list_events", "delete_event", core.TOOL_INSTRUCTIONS_TOOL}
  read = _broker(db, GMAIL, "tools/call", {"name": core.TOOL_INSTRUCTIONS_TOOL,
                                           "arguments": {"tools": ["trash_thread"]}})
  assert read["result"]["content"][0]["text"].count("Needs the owner") == 0  # direct path: no query
  read = _broker_response(db, GMAIL, "tools/call", {
    "name": core.TOOL_INSTRUCTIONS_TOOL, "arguments": {"tools": ["trash_thread"]},
  }, query="?tools=on_demand").json()
  assert "Needs the owner's Gmail permission" in read["result"]["content"][0]["text"]
  assert [name for name, _ in google.tool_calls] == ["tool_instructions"]  # only the direct one reached Google


def test_a_call_on_demand_still_asks_the_owner_for_a_missing_permission(client, auth, db, google, owner):
  import threading
  _granting(client, auth, google, "gmail.readonly")
  results = []
  thread = threading.Thread(target=lambda: results.append(_broker_response(
    db, GMAIL, "tools/call", {"name": "trash_thread", "arguments": {"threadId": "t1"}},
    rpc_id=9, query="?tools=on_demand").json()))
  thread.start()
  _, card = _card(owner)
  assert "Full access" in card["question"]
  owner.choose("Don't allow")
  thread.join(10)
  result = results[0]["result"]
  assert result["isError"] is True and "did not grant" in result["content"][0]["text"]
  assert google.tool_calls == []  # nothing was trashed


class Owner:
  """The owner's side of the permission card: it waits for the test to answer."""

  def __init__(self):
    import threading
    self.cards, self.answer, self.ready = [], None, threading.Event()

  async def ask_in_chat(self, chat_id, question):
    import asyncio
    self.cards.append((chat_id, question))
    await asyncio.to_thread(self.ready.wait, 10)
    return self.answer

  def choose(self, label):
    self.answer = label
    self.ready.set()


@pytest.fixture
def owner(monkeypatch):
  from app import connector_confirmations
  fake = Owner()
  fake.turn = (object(), 1)  # the agent's live turn (sink, run generation); None once it ends
  monkeypatch.setattr(connector_confirmations, "_ask_in_chat", fake.ask_in_chat)
  monkeypatch.setattr(connector_confirmations, "running_turn", lambda chat_id: fake.turn)
  return fake


def _in_background(db, url, tool):
  import threading
  results = []
  thread = threading.Thread(target=lambda: results.append(
    _broker(db, url, "tools/call", {"name": tool, "arguments": {}}, rpc_id=9)))
  thread.start()
  return thread, results


def _card(owner):
  import time
  deadline = time.time() + 10
  while time.time() < deadline:
    if owner.cards:
      return owner.cards[0]
    time.sleep(0.05)
  raise AssertionError("no permission card was asked")


def test_a_missing_permission_is_granted_by_the_owner_and_the_call_continues(client, auth, db, google, owner):
  before = _granting(client, auth, google, "gmail.readonly", "calendar.events", "drive.readonly")
  thread, results = _in_background(db, GMAIL, "send_message")
  chat_id, card = _card(owner)
  assert chat_id == "chat-1"
  assert "header" not in card
  assert card["question"].startswith("**Allow the “Drafts and sending” permission for Gmail?**\n\n")
  assert "send_message" not in card["question"]
  assert [o["label"] for o in card["options"]] == ["Allow", "Don't allow"]

  # The owner's Allow, from the shell: the card's sign-in, then the answer.
  started = client.post(f"/api/connector-confirmations/sign-in/{card['sign_in']}", headers=auth)
  assert started.status_code == 200, started.text
  owner.choose("Allow")
  # Google's incremental authorization: only the new permission, added to the grant.
  query = parse_qs(urlparse(started.json()["authorize_url"]).query)
  assert query["scope"] == [f"openid email {AUTH}gmail.compose"]
  assert query["include_granted_scopes"] == ["true"]
  assert sorted(query["resource"]) == sorted([GMAIL, CALENDAR, DRIVE])
  _consent(client, google, started.json()["authorize_url"], "code-2", granted=f"{before} {AUTH}gmail.compose")

  thread.join(10)
  assert results[0] == {"jsonrpc": "2.0", "id": 9, "result": {"content": [{"type": "text", "text": "done"}]}}
  assert google.tool_calls == [("send_message", "Bearer access-2")]  # on the new grant
  services = _status(client, auth)["services"]
  assert services["gmail"]["access"] == ["Read", "Drafts and sending"]
  assert services["calendar"]["access"] == ["Edit events"]  # the earlier grant kept
  # The sign-in ends with its call.
  assert client.post(f"/api/connector-confirmations/sign-in/{card['sign_in']}", headers=auth).status_code == 404


def test_stopping_the_turn_after_allow_runs_nothing_even_once_google_grants_it(client, auth, db, google, owner):
  before = _granting(client, auth, google, "gmail.readonly")
  thread, results = _in_background(db, GMAIL, "trash_thread")
  _, card = _card(owner)
  started = client.post(f"/api/connector-confirmations/sign-in/{card['sign_in']}", headers=auth)
  owner.choose("Allow")
  owner.turn = None  # the owner pressed Stop
  # …then finished Google's screen anyway, to keep the permission for later.
  _consent(client, google, started.json()["authorize_url"], "code-2", granted=f"{before} {AUTH}gmail.modify")
  thread.join(10)
  result = results[0]["result"]
  assert result["isError"] is True and "did not run" in result["content"][0]["text"]
  assert google.tool_calls == []  # nothing was trashed
  assert "Full access" in _status(client, auth)["services"]["gmail"]["access"]  # kept for later


def test_a_client_removed_from_the_vault_signs_the_services_out_with_the_reason(client, auth, db, google, vault):
  _granting(client, auth, google, "gmail.readonly")
  for oauth in db.query(models.ConnectorOAuth).all():
    oauth.access_expires_at = cox.now_naive_utc()  # due for its hourly refresh
  db.commit()
  vault.keys.pop("Google")  # removed in Settings › Keys
  reply = _broker_response(db, GMAIL, "tools/call", {"name": "search_threads", "arguments": {}})
  assert reply.status_code == 404  # signed out, not a server error
  db.expire_all()
  gmail = db.query(models.Connector).filter(models.Connector.url == GMAIL).one()
  assert gmail.status == "oauth_required"
  assert gmail.status_detail == "The sign-in client “Google” in Settings › Keys is unavailable."
  assert google.tool_calls == []


def test_a_locked_client_keeps_the_grant_and_says_to_unlock_it(client, auth, db, google, vault):
  _granting(client, auth, google, "gmail.readonly")
  for oauth in db.query(models.ConnectorOAuth).all():
    oauth.access_expires_at = cox.now_naive_utc()  # due for its hourly refresh
  db.commit()
  vault.locked.add("Google")  # the vault password's hour is over
  reply = _broker_response(db, GMAIL, "tools/call", {"name": "search_threads", "arguments": {}})
  assert reply.status_code == 503
  assert reply.json()["detail"] == "Google is locked. The owner unlocks it in Settings › Keys."
  db.expire_all()
  gmail = db.query(models.Connector).filter(models.Connector.url == GMAIL).one()
  assert gmail.status == "ok"
  assert db.query(models.ConnectorOAuth).filter_by(connector_id=gmail.id).one().refresh_token_encrypted  # kept
  status = _status(client, auth)
  assert status["client_locked"] is True and status["client_open"] is False
  assert status["services"]["gmail"]["connected"] is True
  # A sign-in would fail when Google answers, so it is refused now, with why.
  refused = _connect(client, auth, secret="")
  assert refused.status_code == 409
  assert refused.json()["detail"] == "“Google” is locked in Settings › Keys. Unlock it there, then try again."
  # Unlocked again: the same grant refreshes and the call runs.
  vault.locked.discard("Google")
  assert _broker(db, GMAIL, "tools/call", {"name": "search_threads", "arguments": {}})["result"]
  assert google.tool_calls == [("search_threads", "Bearer access-2")]


def test_the_agent_cannot_open_a_permission_sign_in(client, auth, db, google, owner, chat):
  from app import auth as auth_mod
  _granting(client, auth, google, "gmail.readonly")
  thread, results = _in_background(db, GMAIL, "send_message")
  _, card = _card(owner)
  agent = {"Authorization": f"Bearer {auth_mod.create_agent_token(chat.id, 'test', 0)}"}
  refused = client.post(f"/api/connector-confirmations/sign-in/{card['sign_in']}", headers=agent)
  assert refused.status_code == 403
  owner.choose("Don't allow")
  thread.join(10)


def test_a_declined_permission_tells_the_agent_and_never_reaches_google(client, auth, db, google, owner):
  _granting(client, auth, google, "gmail.readonly")
  thread, results = _in_background(db, GMAIL, "trash_thread")
  _, card = _card(owner)
  assert card["question"].startswith("**Allow the “Full access” permission for Gmail?**")
  owner.choose("Don't allow")
  thread.join(10)
  result = results[0]["result"]
  assert result["isError"] is True and results[0]["id"] == 9
  assert "the owner did not grant it" in result["content"][0]["text"]
  assert google.tool_calls == []


def test_a_permission_left_unticked_on_google_ends_the_call(client, auth, db, google, owner):
  before = _granting(client, auth, google, "gmail.readonly")
  thread, results = _in_background(db, GMAIL, "send_message")
  _, card = _card(owner)
  started = client.post(f"/api/connector-confirmations/sign-in/{card['sign_in']}", headers=auth)
  owner.choose("Allow")
  _consent(client, google, started.json()["authorize_url"], "code-2", granted=before)
  thread.join(10)
  assert "the owner did not grant it" in results[0]["result"]["content"][0]["text"]
  assert google.tool_calls == []
  assert _status(client, auth)["services"]["gmail"]["access"] == ["Read"]


def test_closing_googles_window_without_granting_ends_the_call_at_once(client, auth, db, google, owner):
  import time
  _granting(client, auth, google, "gmail.readonly")
  thread, results = _in_background(db, GMAIL, "send_message")
  _, card = _card(owner)
  assert client.post(f"/api/connector-confirmations/sign-in/{card['sign_in']}", headers=auth).status_code == 200
  owner.choose("Allow")
  time.sleep(0.3)
  started = time.time()
  closed = client.post(f"/api/connector-confirmations/sign-in/{card['sign_in']}/closed", headers=auth)
  assert closed.status_code == 200 and closed.json() == {"ok": True}
  thread.join(10)
  assert time.time() - started < 5  # not the full sign-in wait
  assert "the owner did not grant it" in results[0]["result"]["content"][0]["text"]
  assert google.tool_calls == []


def test_an_unanswered_permission_request_ends_the_call(client, auth, db, google, owner):
  _granting(client, auth, google, "gmail.readonly")
  owner.choose(None)  # the card closed unanswered
  reply = _broker(db, GMAIL, "tools/call", {"name": "send_message", "arguments": {}})
  assert reply["result"]["isError"] is True
  assert google.tool_calls == []


def test_a_granted_tool_runs_without_asking(client, auth, db, google, owner):
  _granting(client, auth, google, "gmail.readonly")
  reply = _broker(db, GMAIL, "tools/call", {"name": "search_threads", "arguments": {}})
  assert reply["result"]["content"][0]["text"] == "done"
  assert owner.cards == []


def test_google_connections_are_managed_by_settings_google(client, auth, db, google):
  _granting(client, auth, google, "gmail.readonly", "calendar.events", "drive.readonly")
  listed = client.get("/api/connectors", headers=auth).json()["connectors"]
  managed = {c["url"]: c["managed_by"] for c in listed}
  assert managed[GMAIL] == {"name": "Settings › Google", "settings_section": "google", "connection": "Google"}
  assert managed[CALENDAR] == managed[DRIVE] == managed[GMAIL]

  gmail = next(c for c in listed if c["url"] == GMAIL)
  header = {**auth, "X-Mobius-Connector-Generation": gmail["generation"]}
  base = f"/api/connectors/{gmail['id']}"
  # Its manager's actions are refused one connection at a time…
  for method, path, body in (
    ("post", "/oauth/start", None),
    ("post", "/oauth/client", {"client_id": "other", "client_secret": "x"}),
    ("delete", "/oauth/client", None),
    ("post", "/oauth/disconnect", None),
    ("delete", "", None),
  ):
    response = getattr(client, method)(base + path, headers=header, **({"json": body} if body else {}))
    assert response.status_code == 409, (method, path, response.text)
    assert response.json()["detail"] == "Settings › Google manages this connection. Change it there."
  # …while switching it off and on stays available everywhere.
  off = client.patch(base, headers=header, json={"enabled": False})
  assert off.status_code == 200 and off.json()["enabled"] is False
  assert google.revoked == []
  assert _status(client, auth)["services"]["gmail"]["connected"] is True


def test_signing_out_one_of_several_connections_sharing_a_grant_keeps_it(client, auth, db, google, monkeypatch):
  """Generic: a sign-in shared by several connections is not revoked by one of them."""
  from app import connection_managers
  _granting(client, auth, google, "gmail.readonly", "calendar.events", "drive.readonly")
  monkeypatch.setattr(connection_managers, "_managers", [])  # as an ordinary bundle
  listed = client.get("/api/connectors", headers=auth).json()["connectors"]
  gmail = next(c for c in listed if c["url"] == GMAIL)
  out = client.post(f"/api/connectors/{gmail['id']}/oauth/disconnect",
                    headers={**auth, "X-Mobius-Connector-Generation": gmail["generation"]})
  assert out.status_code == 200, out.text
  assert google.revoked == []  # Calendar and Drive still hold the same grant
  services = _status(client, auth)["services"]
  assert services["calendar"]["connected"] and services["drive"]["connected"]


def test_the_client_is_kept_in_the_key_vault_never_in_the_database(client, auth, db, google, vault):
  _connect(client, auth)
  key = vault.keys["Google"]
  parts = {part["name"]: part for part in key["parts"]}
  assert parts["client_id"] == {"name": "client_id", "label": "Client ID", "value": "personal-client", "secret": False}
  assert parts["client_secret"]["secret"] is True
  assert key["inject"] == {"type": "basic", "username": "client_id", "password": "client_secret"}
  assert key["grants"]["agents"] is False  # agents never read the client secret
  assert key["caller"] == "owner"
  reg = db.query(models.OAuthClientRegistration).one()
  assert reg.mode == "vault:Google" and reg.client_secret_encrypted is None


def test_a_client_removed_in_settings_keys_asks_for_the_secret_again(client, auth, google, vault):
  _connect(client, auth)
  vault.keys.clear()
  assert _status(client, auth)["client_id"] == ""
  refused = _connect(client, auth, secret="")
  assert refused.status_code == 400 and refused.json()["detail"] == "Enter the client secret."


def test_a_different_client_id_needs_its_secret(client, auth, google):
  _connect(client, auth)
  refused = _connect(client, auth, secret="", client_id="another-client")
  assert refused.status_code == 400
  assert refused.json()["detail"] == "Enter the client secret."
  assert _connect(client, auth, client_id="").status_code == 400


def test_disconnect_removes_every_service_revokes_the_one_grant_and_forgets_the_client(
  client, auth, db, google, vault,
):
  started = _connect(client, auth).json()
  _consent(client, google, started["authorize_url"], "code-1")
  gone = client.delete("/api/google-connection", headers=auth)
  assert gone.status_code == 200
  assert google.revoked == ["refresh-1"]
  assert gone.json()["client_id"] == "" and not any(s["connected"] for s in gone.json()["services"].values())
  assert db.query(models.Connector).count() == 0
  assert db.query(models.ConnectorOAuth).count() == 0
  assert db.query(models.OAuthClientRegistration).count() == 0
  assert vault.keys == {}


def test_a_service_removed_while_google_was_open_is_not_revived(client, auth, db, google):
  started = _connect(client, auth).json()
  drive = db.query(models.Connector).filter_by(url=DRIVE).one()
  drive.capability_id = "rotated-since"
  db.commit()
  page = _consent(client, google, started["authorize_url"], "code-1")
  assert page.status_code == 200 and "connected" in page.text
  status = _status(client, auth)
  assert status["services"]["gmail"]["connected"] is True
  assert status["services"]["drive"]["connected"] is False


def test_a_single_connection_sign_in_still_names_only_its_own_server():
  discovery = cox.Discovery(
    resource=GMAIL, issuer="https://accounts.google.com",
    authorization_endpoint=AUTHORIZE, token_endpoint="https://oauth2.googleapis.com/token",
    scopes=["https://mail.google.com/", AUTH + "gmail.readonly"],
  )
  single = parse_qs(urlparse(cox.authorization_url(discovery, "id", "c", "s")).query)
  assert single["resource"] == [GMAIL]
  assert "https://mail.google.com/" in single["scope"][0]  # everything advertised by default
  chosen = parse_qs(urlparse(cox.authorization_url(
    discovery, "id", "c", "s", [AUTH + "gmail.readonly"], [GMAIL, DRIVE],
  )).query)
  assert chosen["scope"] == [AUTH + "gmail.readonly"]
  assert chosen["resource"] == [GMAIL, DRIVE]
