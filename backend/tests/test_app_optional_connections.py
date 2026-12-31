"""An Admin app may name owner connections it asks for only when a feature needs
them (``agent.optional_connections``): never at first open, never pausing the
app, and given to its chats only after the owner's own tap allows each one."""

import pytest

from app import agent_roles, app_consent, auth as auth_mod, models
from app.app_capabilities import contract_from_manifest
from app.chat_writer import create_chat
from app.manifest_contract import ManifestContractError, validate_manifest_contract

GMAIL_URL = "https://gmailmcp.googleapis.com/mcp/v1"
STORE_URL = "https://example.test/store/"
GMAIL = {"connection": "google/gmail"}


def _manifest(**agent):
  return {
    "id": "bridge", "name": "Bridge", "description": "Answers Slack.",
    "version": "1.0.0", "entry": "index.jsx",
    "agent": {"scope": "admin", "reason": "Answers Slack requests as your agent.", **agent},
  }


def _contract(**agent):
  return contract_from_manifest(_manifest(**agent))


def _rows(contract):
  return {row["id"] for row in app_consent.rows_from_contract(contract)}


# --- the declaration ------------------------------------------------------------


def test_optional_connections_are_declared_and_asked_for_nowhere_at_first_open():
  validate_manifest_contract(_manifest(optional_connections=["google/gmail", "google/calendar"]))
  contract = _contract(optional_connections=["google/gmail", "google/calendar"])
  assert contract["agent"]["access"]["optional_connections"] == ["google/calendar", "google/gmail"]
  role = agent_roles.role_from_contract(contract)
  assert role.optional_connections == ("google/calendar", "google/gmail")
  assert role.connections == ()
  assert "agent_connections" not in _rows(contract)
  assert "optional_connections" not in _contract()["agent"]["access"]


def test_a_connection_listed_both_ways_is_a_manifest_error():
  with pytest.raises(ManifestContractError, match="repeats a connection"):
    validate_manifest_contract(_manifest(
      connections=["google/gmail"], optional_connections=["google/gmail"]))


def test_a_confined_scope_cannot_name_optional_connections():
  manifest = _manifest(optional_connections=["google/gmail"])
  manifest["agent"].update(scope="read", allow_tools=[])
  with pytest.raises(ManifestContractError, match="optional_connections` needs the admin scope"):
    validate_manifest_contract(manifest)


def test_moving_a_connection_to_optional_never_asks_and_adding_one_never_asks():
  before = _contract(connections=["google/gmail"])
  accepted = app_consent.platform_acceptance(before)
  app = models.App(manifest_url=STORE_URL + "x", accepted_consent=accepted,
                   capability_contract=_contract(optional_connections=["google/gmail", "google/calendar"]))
  assert not app_consent.dormant(app)


# --- the owner's answers --------------------------------------------------------


def _app(db, slug, contract, *, store=False, accepted=None):
  row = models.App(
    name="Bridge", description="", jsx_source="", compiled_path="",
    source_dir=f"/tmp/mobius-tests/{slug}", slug=slug, token_nonce=f"{slug}-nonce",
    manifest_url=STORE_URL + slug if store else None,
    capability_contract=contract, accepted_consent=accepted,
  )
  db.add(row)
  db.commit()
  return row


def _chat(db, chat_id, app):
  row = create_chat(id=chat_id, title="chat", messages=[], created_by_app_id=app.id)
  db.add(row)
  db.commit()
  return row


def test_an_app_chat_gets_an_optional_connection_only_once_allowed(db):
  app = _app(db, "opt-chat", _contract(optional_connections=["google/gmail"]))
  chat = _chat(db, "opt-chat-chat", app)
  assert agent_roles.owner_connection_urls(db, chat, None) == frozenset()
  before = agent_roles.effective_grant(app, chat)
  assert app_consent.set_connection(app, "google/gmail", True)
  assert agent_roles.owner_connection_urls(db, chat, None) == frozenset({GMAIL_URL})
  # The grant names it, so withdrawing it ends a turn that started with it.
  assert agent_roles.effective_grant(app, chat) != before
  assert app_consent.set_connection(app, "google/gmail", False)
  assert agent_roles.owner_connection_urls(db, chat, None) == frozenset()
  assert not app_consent.set_connection(app, "google/calendar", True)


def test_an_earlier_outright_acceptance_counts_until_the_owner_answers_one_by_one():
  accepted = app_consent.platform_acceptance(_contract(connections=["google/gmail"]))
  app = models.App(manifest_url=STORE_URL + "y", accepted_consent=accepted,
                   capability_contract=_contract(optional_connections=["google/gmail"]))
  assert app_consent.granted_connections(app) == ("google/gmail",)
  app_consent.set_connection(app, "google/gmail", False)
  assert app_consent.granted_connections(app) == ()


def test_answering_the_first_open_request_again_keeps_what_was_allowed():
  contract = _contract(optional_connections=["google/gmail"])
  app = models.App(manifest_url=STORE_URL + "z", capability_contract=contract,
                   accepted_consent=app_consent.platform_acceptance(contract))
  app_consent.set_connection(app, "google/gmail", True)
  app.capability_contract = _contract(optional_connections=["google/gmail"], connections=["google/calendar"])
  assert app_consent.dormant(app)
  assert app_consent.accept(app, app_consent.request_digest(app_consent.current_rows(app)))
  assert app_consent.granted_connections(app) == ("google/gmail",)
  app_consent.revoke(app)
  assert app_consent.granted_connections(app) == ()


def test_a_store_update_carries_each_answer_on_its_own():
  # Gmail was accepted outright; the owner then allowed optional Calendar.
  accepted = app_consent.platform_acceptance(
    _contract(connections=["google/gmail"], optional_connections=["google/calendar"]))
  app = models.App(manifest_url=STORE_URL + "carry", accepted_consent=accepted,
                   capability_contract=_contract(connections=["google/gmail"],
                                                 optional_connections=["google/calendar"]))
  app_consent.set_connection(app, "google/calendar", True)
  # An update moves Gmail to optional: Calendar's answer does not hide Gmail's.
  app.capability_contract = _contract(optional_connections=["google/gmail", "google/calendar"])
  assert not app_consent.dormant(app)
  assert app_consent.granted_connections(app) == ("google/calendar", "google/gmail")


def test_accepting_a_new_request_keeps_an_inherited_optional_connection():
  # Gmail was accepted outright; an update makes it optional and newly requires Calendar.
  accepted = app_consent.platform_acceptance(_contract(connections=["google/gmail"]))
  app = models.App(manifest_url=STORE_URL + "inherit", accepted_consent=accepted,
                   capability_contract=_contract(connections=["google/calendar"],
                                                 optional_connections=["google/gmail", "google/drive"]))
  app_consent.set_connection(app, "google/drive", False)
  assert app_consent.granted_connections(app) == ("google/gmail",)
  assert app_consent.dormant(app)
  # The owner was asked only about Calendar: Gmail stays on, Drive stays off.
  assert app_consent.accept(app, app_consent.request_digest(app_consent.current_rows(app)))
  assert not app_consent.dormant(app)
  assert app_consent.granted_connections(app) == ("google/gmail",)


def test_a_withdrawn_connection_asked_for_outright_again_asks_the_owner_again():
  accepted = app_consent.platform_acceptance(_contract(connections=["google/gmail"]))
  app = models.App(manifest_url=STORE_URL + "back", accepted_consent=accepted,
                   capability_contract=_contract(optional_connections=["google/gmail"]))
  app_consent.set_connection(app, "google/gmail", False)
  # The old outright acceptance no longer covers it.
  app.capability_contract = _contract(connections=["google/gmail"])
  assert app_consent.dormant(app)
  assert app_consent.accept(app, app_consent.request_digest(app_consent.current_rows(app)))
  assert not app_consent.dormant(app)
  # Accepting answered it, so moving it to optional later keeps it allowed.
  app.capability_contract = _contract(optional_connections=["google/gmail"])
  assert app_consent.granted_connections(app) == ("google/gmail",)


def test_a_confirmation_is_good_only_for_the_state_it_was_given_in():
  contract = _contract(optional_connections=["google/gmail", "google/calendar"])
  app = models.App(manifest_url=STORE_URL + "gen", capability_contract=contract,
                   accepted_consent=app_consent.platform_acceptance(contract))
  first = app_consent.connection_generation(app, "google/gmail")
  calendar = app_consent.connection_generation(app, "google/calendar")
  app_consent.set_connection(app, "google/gmail", False)
  assert app_consent.connection_generation(app, "google/gmail") != first
  # An answer about another connection leaves this one's confirmation alone.
  assert app_consent.connection_generation(app, "google/calendar") == calendar
  app_consent.revoke(app)
  app_consent.accept(app, app_consent.request_digest(app_consent.current_rows(app)))
  assert app_consent.connection_generation(app, "google/calendar") != calendar


# --- over HTTP, with real bearers ------------------------------------------------


@pytest.fixture
def bridge(client, owner_token, db):
  owner = db.query(models.Owner).first()
  app = _app(db, "opt-http", _contract(optional_connections=["google/gmail"]))
  other = _app(db, "opt-other", _contract())
  db.add_all([create_chat(id="opt-agent-chat", title="Agent"),
              models.ChatRun(id="opt-run", chat_id="opt-agent-chat", status="running")])
  db.commit()

  def bearer(token):
    return {"Authorization": f"Bearer {token}"}

  def app_token(row):
    return bearer(auth_mod.create_app_token(
      row.id, owner.username, owner.token_epoch, app_nonce=row.token_nonce))

  heads = {
    "owner": bearer(owner_token), "app": app_token(app), "other": app_token(other),
    "agent": bearer(auth_mod.create_agent_token(
      "opt-agent-chat", owner.username, owner.token_epoch, run_id="opt-run")),
  }
  path = f"/api/apps/{app.id}/connections"

  def call(method, who, body=GMAIL):
    kwargs = {"headers": heads[who]}
    if method != "GET":
      kwargs["json"] = body
    return client.request(method, path, **kwargs)

  def sheet(who="owner", body=GMAIL):
    ask = {"app_id": app.id, "action": "connection", "scope": {}, "body": body}
    return client.post("/api/owner-grants/preview", json=ask, headers=heads[who]), ask

  def confirm():
    preview, ask = sheet()
    assert preview.status_code == 200, preview.text
    minted = client.post("/api/owner-grants", json={**ask, "digest": preview.json()["digest"]},
                         headers=heads["owner"])
    assert minted.status_code == 200, minted.text

  return type("Bridge", (), dict(call=staticmethod(call), sheet=staticmethod(sheet),
                                 confirm=staticmethod(confirm), app_id=app.id))


def _allowed(response):
  return {c["connection"]: c["allowed"] for c in response.json()["connections"]}


def test_the_app_reads_where_each_stands_and_another_app_cannot(bridge):
  read = bridge.call("GET", "app")
  assert read.status_code == 200, read.text
  [gmail] = read.json()["connections"]
  assert gmail == {"connection": "google/gmail", "name": "Gmail", "allowed": False,
                   "connected": False, "managed_in": "Settings › Google",
                   "settings_section": "google", "asks_before_sending": True}
  assert bridge.call("GET", "other").status_code == 403


def test_the_app_allows_a_connection_only_with_the_owners_tap_spent_once(bridge):
  refused = bridge.call("POST", "app")
  assert refused.status_code == 403 and refused.json()["detail"]["code"] == "owner_grant_required"
  bridge.confirm()
  allowed = bridge.call("POST", "app")
  assert allowed.status_code == 200, allowed.text
  assert _allowed(allowed) == {"google/gmail": True}
  again = bridge.call("POST", "app")
  assert again.status_code == 403


def test_the_sheet_names_the_app_and_says_when_the_connection_is_not_set_up(bridge):
  preview, _ = bridge.sheet()
  words = preview.json()
  assert words["headline"] == "Let Bridge use your Gmail" and words["verb"] == "Allow"
  assert any(f["label"] == "Not connected yet" and "Settings › Google" in f["value"]
             for f in words["facts"])


def test_an_agent_can_neither_confirm_nor_allow(bridge):
  assert bridge.sheet("agent")[0].status_code == 403
  assert bridge.call("POST", "agent").status_code == 403


def test_an_undeclared_connection_is_refused_before_anything_is_asked(bridge):
  calendar = {"connection": "google/calendar"}
  assert bridge.sheet(body=calendar)[0].status_code == 422
  assert bridge.call("POST", "owner", calendar).status_code == 422


def test_the_owner_allows_directly_and_the_app_withdraws_without_asking(bridge):
  assert _allowed(bridge.call("POST", "owner")) == {"google/gmail": True}
  withdrawn = bridge.call("DELETE", "app")
  assert withdrawn.status_code == 200, withdrawn.text
  assert _allowed(withdrawn) == {"google/gmail": False}


def test_a_confirmation_given_before_a_withdrawal_cannot_turn_it_back_on(bridge):
  bridge.confirm()
  assert bridge.call("DELETE", "app").status_code == 200
  stale = bridge.call("POST", "app")
  assert stale.status_code == 403 and stale.json()["detail"]["code"] == "owner_grant_required"
  bridge.confirm()
  assert _allowed(bridge.call("POST", "app")) == {"google/gmail": True}


def test_each_change_reads_the_record_as_it_is_now(bridge, db):
  # This session read the app before another request changed it.
  stale = db.get(models.App, bridge.app_id)
  assert app_consent.granted_connections(stale) == ()
  assert _allowed(bridge.call("POST", "owner")) == {"google/gmail": True}
  current = app_consent.locked_app(db, bridge.app_id)
  assert app_consent.granted_connections(current) == ("google/gmail",)
  db.rollback()


def test_a_store_app_waiting_for_first_open_consent_cannot_ask_yet(client, owner_token, db):
  contract = _contract(optional_connections=["google/gmail"])
  app = _app(db, "opt-dormant", contract, store=True)
  assert app_consent.dormant(app)
  response = client.post(f"/api/apps/{app.id}/connections", json=GMAIL,
                         headers={"Authorization": f"Bearer {owner_token}"})
  assert response.status_code == 409 and response.json()["detail"]["code"] == "consent_required"


# --- a chat that names only some of the app's connections -----------------------


def _urls(*names):
  from app.connection_managers import services_named
  return frozenset(service.url for service in services_named(names))


def test_a_chat_naming_some_connections_never_gets_the_others(db):
  app = _app(db, "opt-some", _contract(optional_connections=["google/gmail", "google/calendar"]))
  chat = create_chat(id="opt-some-chat", title="chat", messages=[], created_by_app_id=app.id,
                     agent_access={"connections": ["google/calendar"]})
  db.add(chat)
  db.commit()
  # It keeps the app's own (unconfined) access ...
  assert agent_roles.confined_role_for_chat(app, chat) is None
  # ... and gets a named connection only while the owner allows it.
  assert agent_roles.owner_connection_urls(db, chat, None) == frozenset()
  app_consent.set_connection(app, "google/gmail", True)
  assert agent_roles.owner_connection_urls(db, chat, None) == frozenset()
  app_consent.set_connection(app, "google/calendar", True)
  assert agent_roles.owner_connection_urls(db, chat, None) == _urls("google/calendar")
  assert agent_roles.effective_grant(app, chat).startswith("admin+google/calendar@")


@pytest.mark.parametrize("stored", [
  {"connections": "google/gmail"},
  {"connections": ["google/gmail"], "allow_tools": ["web"]},
  {"connections": ["google/gmail"], "scope": "tools"},
])
def test_an_unreadable_connection_list_gets_no_connections(db, stored):
  app = _app(db, f"opt-bad-{len(str(stored))}", _contract(optional_connections=["google/gmail"]))
  app_consent.set_connection(app, "google/gmail", True)
  chat = type("Chat", (), {"agent_access": stored})()
  assert agent_roles.connections_for_chat(app, chat) == ()


def test_an_app_starts_a_chat_with_only_connections_it_declares(client, owner_token, db, monkeypatch):
  from app.app_capabilities import contract_from_manifest as contract_of
  from tests.test_app_chat_scope_identity import _accept_first_turns, _make_app, _start

  app_id, token = _make_app(client, owner_token, "opt-start")
  app = db.get(models.App, app_id)
  app.capability_contract = {
    **(app.capability_contract or {}),
    **contract_of(_manifest(optional_connections=["google/gmail", "google/calendar"])),
  }
  db.commit()
  _accept_first_turns(monkeypatch)
  only = {"connections": ["google/calendar"]}
  started = _start(client, token, "slack:T1:C1:9.0", agent_access=only)
  assert started.status_code == 200, started.text
  assert started.json()["agent_access"] == only
  # A chat keeps the connections it started with: different ones need a new scope.
  assert _start(client, token, "slack:T1:C1:9.0").status_code == 409
  assert _start(client, token, "slack:T1:C1:9.0", agent_access=only).json()["outcome"] == "reused"
  undeclared = _start(client, token, "slack:T1:C1:9.1", agent_access={"connections": ["google/drive"]})
  assert undeclared.status_code == 422
  mixed = _start(client, token, "slack:T1:C1:9.2",
                 agent_access={"connections": [], "scope": "tools", "allow_tools": []})
  assert mixed.status_code == 422


def test_a_confined_app_cannot_name_connections_for_a_chat(client, owner_token, db, monkeypatch):
  from tests.test_app_chat_agent_access import _contract as confined_contract
  from tests.test_app_chat_scope_identity import _accept_first_turns, _make_app, _start

  app_id, token = _make_app(client, owner_token, "opt-confined")
  app = db.get(models.App, app_id)
  app.capability_contract = {**(app.capability_contract or {}), **confined_contract("read", "web")}
  db.commit()
  _accept_first_turns(monkeypatch)
  refused = _start(client, token, "slack:T1:C1:9.3", agent_access={"connections": ["google/gmail"]})
  assert refused.status_code == 422


# --- the broker checks the app's grant on every use -----------------------------


def test_a_brokered_connection_ends_when_the_app_withdraws_it(db, owner_token):
  from app import connectors

  owner = db.query(models.Owner).first()
  app = _app(db, "opt-broker", _contract(optional_connections=["google/gmail"]))
  chat = _chat(db, "opt-broker-chat", app)
  gmail = models.Connector(slug="gmail", name="Gmail", url=GMAIL_URL, enabled=True,
                           status="ok", tools_json=[], est_tokens=0)
  db.add(gmail)
  app_consent.set_connection(app, "google/gmail", True)
  db.commit()

  def mint() -> str:
    plan = connectors.build_turn_plan(
      db, include_owner_connectors=True, owner_id=owner.id, owner_epoch=owner.token_epoch,
      browser_grant_id=None, chat_id=chat.id,
      only_urls=agent_roles.owner_connection_urls(db, chat, None), app_chat_id=chat.id)
    [server] = plan.claude_servers.values()
    return server["headers"]["Authorization"].removeprefix("Bearer ")

  token = mint()

  def admitted() -> bool:
    try:
      connectors.verify_broker_capability(token, gmail.id, gmail.capability_id, db=db)
    except connectors.ConnectorError:
      return False
    return True

  assert admitted()
  # Withdrawn: the turn's capability stops working, stopped or not.
  app_consent.set_connection(app, "google/gmail", False)
  db.commit()
  assert not admitted()
  # Allowed again: a turn that did not stop does not get it back; a new
  # turn's plan mints a fresh capability under the new grant.
  app_consent.set_connection(app, "google/gmail", True)
  db.commit()
  assert not admitted()
  token = mint()
  assert admitted()
  # Revoking and accepting the app's access again also retires it.
  app.manifest_url = STORE_URL + "opt-broker"
  db.commit()
  app_consent.revoke(app)
  app_consent.accept(app, app_consent.request_digest(app_consent.current_rows(app)))
  app_consent.set_connection(app, "google/gmail", True)
  db.commit()
  assert not admitted()
  # A grant state copied onto another chat names that chat's grant, not this one's.
  outsider = _chat(db, "opt-broker-outsider", _app(db, "opt-broker-other", _contract()))
  forged = connectors.mint_broker_capability(
    gmail.id, gmail.capability_id, owner_id=owner.id, owner_epoch=owner.token_epoch,
    app_chat_id=outsider.id,
    app_grant=connectors.app_grant_state(db, chat.id, GMAIL_URL))
  with pytest.raises(connectors.ConnectorError):
    connectors.verify_broker_capability(forged, gmail.id, gmail.capability_id, db=db)


def test_a_withdrawal_before_dispatch_stops_the_request_reaching_the_provider(monkeypatch):
  import asyncio

  import httpx
  from fastapi import HTTPException
  from starlette.requests import Request

  from app import connectors as core
  from app.routes import connectors as routes

  sent = []

  async def never_send(self, request, **_kwargs):
    sent.append(request)
    raise AssertionError("the provider must not receive a withdrawn request")

  monkeypatch.setattr(core, "_safe_endpoint", lambda url: (url, "provider.example", "provider.example"))
  monkeypatch.setattr(httpx.AsyncClient, "send", never_send)
  # Withdrawn after admission, while the request was being prepared.
  monkeypatch.setattr(routes, "_broker_lineage_active", lambda _connector_id, _snapshot: False)
  snapshot = routes._BrokerSnapshot(
    url="https://provider.example/mcp", auth_header=None, secret=None,
    connector_id=1, generation="g", lineage={})
  request = Request({"type": "http", "method": "POST", "path": "/", "headers": [],
                     "query_string": b""})
  with pytest.raises(HTTPException) as refused:
    asyncio.run(routes._open_broker_upstream(request, snapshot, body=b"{}"))
  assert refused.value.status_code == 401 and sent == []


def test_an_app_grant_change_wakes_open_exchanges():
  from app import access_signal

  assert models.App.__tablename__ in access_signal.ACCESS_TABLES
