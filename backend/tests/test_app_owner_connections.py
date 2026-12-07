"""An Admin app may name owner MCP connections its own chats use
(``agent.connections``); nothing else of the owner's connections reaches them."""

from datetime import UTC, datetime

import pytest

from app import agent_roles, app_consent, connectors, models
from app.app_capabilities import contract_from_manifest
from app.chat_writer import create_chat
from app.delegations import RunPolicy
from app.manifest_contract import ManifestContractError, validate_manifest_contract

CALENDAR_URL = "https://calendarmcp.googleapis.com/mcp/v1"
GMAIL_URL = "https://gmailmcp.googleapis.com/mcp/v1"
STORE_URL = "https://example.test/store/"


def _manifest(agent=None):
  manifest = {
    "id": "bridge", "name": "Bridge", "description": "Answers Slack.",
    "version": "1.0.0", "entry": "index.jsx",
  }
  if agent is not None:
    manifest["agent"] = agent
  return manifest


def _admin(*connections, reason="Answers Slack requests as your agent."):
  declared = {"scope": "admin", "reason": reason}
  if connections:
    declared["connections"] = list(connections)
  return declared


def _contract(*connections):
  return contract_from_manifest(_manifest(_admin(*connections)))


# --- the declaration ------------------------------------------------------------


def test_an_admin_app_may_name_a_managed_connection():
  validate_manifest_contract(_manifest(_admin("google/calendar")))
  access = _contract("google/calendar", "google/gmail")["agent"]["access"]
  assert access["connections"] == ["google/calendar", "google/gmail"]
  role = agent_roles.role_from_contract(_contract("google/calendar"))
  assert role.connections == ("google/calendar",) and not role.confined


def test_declaring_no_connections_leaves_the_contract_unchanged():
  plain = _contract()
  assert "connections" not in plain["agent"]["access"]
  assert contract_from_manifest(
    _manifest({**_admin(), "connections": []})
  ) == plain


@pytest.mark.parametrize("connections", [
  ["google/contacts"], ["calendar"], "google/calendar",
])
def test_an_unknown_connection_is_a_manifest_error_naming_the_known_ones(connections):
  with pytest.raises(ManifestContractError, match="google/calendar, google/drive"):
    validate_manifest_contract(_manifest({**_admin(), "connections": connections}))


def test_a_connection_named_twice_is_a_manifest_error_saying_so():
  with pytest.raises(ManifestContractError, match="lists a connection twice"):
    validate_manifest_contract(
      _manifest(_admin("google/calendar", "google/calendar"))
    )


def test_a_stored_connection_no_longer_registered_keeps_the_app_admin():
  contract = _contract("google/calendar")
  contract["agent"]["access"]["connections"] = ["google/calendar", "google/tasks"]
  role = agent_roles.role_from_contract(contract)
  assert role.role == "admin" and not role.confined
  assert role.connections == ("google/calendar", "google/tasks")
  # The stale name grants nothing and is not shown; the live one still asks.
  row = _rows(contract)["agent_connections"]
  assert row["title"] == "Use your Google Calendar"
  contract["agent"]["access"]["connections"] = ["google/tasks"]
  assert "agent_connections" not in _rows(contract)


def test_a_malformed_stored_connection_name_still_reads_as_narrowest():
  contract = _contract("google/calendar")
  contract["agent"]["access"]["connections"] = ["calendar"]
  assert agent_roles.role_from_contract(contract).confined


@pytest.mark.parametrize("scope", ["tools", "read", "edit"])
def test_a_confined_scope_cannot_name_connections(scope):
  declared = {"scope": scope, "allow_tools": [], "reason": "Reads notes.",
              "connections": ["google/calendar"]}
  with pytest.raises(ManifestContractError, match="needs the admin scope"):
    validate_manifest_contract(_manifest(declared))


# --- consent -------------------------------------------------------------------


def _rows(contract):
  return {row["id"]: row for row in app_consent.rows_from_contract(contract)}


def test_declared_connections_are_one_consent_row_naming_each():
  row = _rows(_contract("google/calendar"))["agent_connections"]
  assert row["title"] == "Use your Google Calendar"
  assert row["scope"] == ["google/calendar"]
  both = _rows(_contract("google/calendar", "google/gmail"))["agent_connections"]
  assert both["title"] == "Use your Google Calendar and Gmail"
  assert "agent_connections" not in _rows(_contract())


def _asks_again(before, after):
  rows = app_consent.rows_from_contract(before)
  accepted = {
    r["id"]: {"rank": r["rank"], "scope": set(r["scope"] or []), "limits": {}}
    for r in rows
  }
  return [r["id"] for r in app_consent.rows_from_contract(after)
          if not app_consent._covered(r, accepted)]


def test_adding_a_connection_asks_again_and_dropping_one_does_not():
  assert _asks_again(_contract(), _contract("google/calendar")) == ["agent_connections"]
  assert _asks_again(
    _contract("google/calendar"), _contract("google/calendar", "google/gmail"),
  ) == ["agent_connections"]
  assert _asks_again(_contract("google/calendar", "google/gmail"), _contract("google/calendar")) == []


def test_a_store_update_adding_a_connection_widens_and_dropping_one_does_not():
  from app.app_capabilities import diff_contracts

  assert diff_contracts(_contract(), _contract("google/calendar"))["widens"] is True
  assert diff_contracts(
    _contract("google/calendar"), _contract("google/calendar", "google/gmail"),
  )["widens"] is True
  assert diff_contracts(
    _contract("google/calendar", "google/gmail"), _contract("google/calendar"),
  )["widens"] is False
  assert diff_contracts(_contract("google/calendar"), _contract())["widens"] is False


# --- which connections a turn gets ------------------------------------------------


def _app(db, slug, contract, *, store=False, accepted=None):
  row = models.App(
    name=slug, description="", jsx_source="", compiled_path="",
    source_dir=f"/tmp/mobius-tests/{slug}", slug=slug,
    manifest_url=STORE_URL + slug if store else None,
    capability_contract=contract, accepted_consent=accepted,
  )
  db.add(row)
  db.commit()
  return row


def _chat(db, chat_id, app=None, *, agent_access=None):
  row = create_chat(
    id=chat_id, title="chat", messages=[],
    created_by_app_id=app.id if app is not None else None,
    agent_access=agent_access,
  )
  db.add(row)
  db.commit()
  return row


def test_an_app_chat_gets_only_its_declared_connections(db):
  app = _app(db, "conn-granted", _contract("google/calendar"))
  chat = _chat(db, "conn-granted-chat", app)
  assert agent_roles.owner_connection_urls(db, chat, None) == frozenset({CALENDAR_URL})


def test_an_app_chat_without_a_grant_gets_none(db):
  app = _app(db, "conn-ungranted", _contract())
  chat = _chat(db, "conn-ungranted-chat", app)
  assert agent_roles.owner_connection_urls(db, chat, None) == frozenset()


def test_a_chat_started_with_narrower_access_gets_none(db):
  # A colleague's Slack thread: Tools+web, never the owner's calendar.
  app = _app(db, "conn-confined-chat", _contract("google/calendar"))
  chat = _chat(db, "conn-confined-chat", app,
               agent_access={"scope": "tools", "allow_tools": ["web"]})
  assert agent_roles.owner_connection_urls(db, chat, None) == frozenset()


def test_the_owners_own_chat_keeps_every_connection(db):
  chat = _chat(db, "conn-owner-chat")
  assert agent_roles.owner_connection_urls(db, chat, None) is None


def test_a_removed_app_or_unanswered_store_update_gets_none(db):
  removed = _app(db, "conn-removed", _contract("google/calendar"))
  removed_chat = _chat(db, "conn-removed-chat", removed)
  removed.deleted_at = datetime.now(UTC)
  waiting = _app(db, "conn-waiting", _contract("google/calendar"), store=True,
                 accepted=app_consent.platform_acceptance(_contract()))
  waiting_chat = _chat(db, "conn-waiting-chat", waiting)
  db.commit()
  assert app_consent.dormant(waiting)
  assert agent_roles.owner_connection_urls(db, removed_chat, None) == frozenset()
  assert agent_roles.owner_connection_urls(db, waiting_chat, None) == frozenset()


def test_an_accepted_store_app_gets_its_declared_connections(db):
  contract = _contract("google/calendar")
  app = _app(db, "conn-accepted", contract, store=True,
             accepted=app_consent.platform_acceptance(contract))
  chat = _chat(db, "conn-accepted-chat", app)
  assert not app_consent.dormant(app)
  assert agent_roles.owner_connection_urls(db, chat, None) == frozenset({CALENDAR_URL})


def _helper(db, chat_id, parent, marker):
  child = _chat(db, chat_id)
  db.add(models.Delegation(
    id=f"conn-{marker}", app_id=None, parent_chat_id=parent.id,
    parent_root_run_id=f"root-{marker}", task_key=marker, child_chat_id=child.id,
    provider="codex", model=None, effort=None, scope="write", cwd="/data",
    prompt_sha256="0" * 64,
  ))
  db.commit()
  return child, RunPolicy(f"conn-{marker}", None, "codex", None, None, "/data")


def test_a_helper_tree_is_held_to_the_chat_that_started_it(db):
  app = _app(db, "conn-tree", _contract("google/calendar"))
  app_chat = _chat(db, "conn-tree-app-chat", app)
  helper, policy = _helper(db, "conn-tree-helper", app_chat, "tree-1")
  nested, nested_policy = _helper(db, "conn-tree-nested", helper, "tree-2")
  assert agent_roles.owner_connection_urls(db, helper, policy) == frozenset({CALENDAR_URL})
  assert agent_roles.owner_connection_urls(db, nested, nested_policy) == frozenset({CALENDAR_URL})

  owner_chat = _chat(db, "conn-tree-owner-chat")
  owner_helper, owner_policy = _helper(db, "conn-tree-owner-helper", owner_chat, "tree-3")
  assert agent_roles.owner_connection_urls(db, owner_helper, owner_policy) is None


def test_a_connection_change_ends_the_apps_running_turns(db):
  # stop_runs_outside_grant compares these: the running turn holds the
  # connections it started with until it ends.
  app = _app(db, "conn-grant", _contract("google/calendar"))
  chat = _chat(db, "conn-grant-chat", app)
  before = agent_roles.effective_grant(app, chat)
  app.capability_contract = _contract()
  assert before.startswith("admin+google/calendar@")
  assert agent_roles.effective_grant(app, chat).startswith("admin@")


# --- the plan ---------------------------------------------------------------------


class _Rows:
  def __init__(self, rows):
    self.rows = rows

  def query(self, _model):
    return self

  def filter(self, *_args):
    return self

  def order_by(self, *_args):
    return self

  def all(self):
    return self.rows


def _connector(row_id, slug, url):
  return models.Connector(
    id=row_id, capability_id=(f"stable-{row_id}-{slug}-" + "x" * 64)[:64],
    slug=slug, name=slug, url=url, enabled=True, tools_json=[], est_tokens=0,
    status="ok",
  )


def test_the_turn_plan_keeps_only_the_granted_connection_servers():
  rows = [_connector(1, "gmail", GMAIL_URL), _connector(2, "google-calendar", CALENDAR_URL)]
  lineage = {"owner_id": None, "owner_epoch": None, "browser_grant_id": None}
  plan = connectors.build_turn_plan(
    _Rows(rows), include_owner_connectors=True, only_urls=frozenset({CALENDAR_URL}),
    **lineage,
  )
  assert set(plan.claude_servers) == {"mobius_connector_2_google_calendar"}
  assert set(plan.codex_config["mcp_servers"]) == {"mobius_connector_2_google_calendar"}
  everything = connectors.build_turn_plan(_Rows(rows), include_owner_connectors=True, **lineage)
  assert len(everything.claude_servers) == 2
