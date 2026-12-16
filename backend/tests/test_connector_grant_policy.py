"""Owner MCP connections follow the owner's own chats, and an app's chats get
only the connections its app declares (agent_roles.owner_connection_urls)."""
from app.chat_writer import create_chat

import asyncio
import hashlib

import pytest

from app import chat as chat_mod
from app import chat_queue, models, schemas
from app.broadcast import create_broadcast, remove_broadcast
from app.chat_writer import StartTurn, alloc_run_token, get_writer
from app.connectors import ConnectorTurnPlan


CALENDAR_URL = "https://calendarmcp.googleapis.com/mcp/v1"


def _app_row(db, marker, *, connections=None):
  """A local app; ``connections`` declares an Admin role naming them."""
  contract = None
  if connections is not None:
    from app.app_capabilities import contract_from_manifest
    contract = contract_from_manifest({"agent": {
      "scope": "admin", "reason": "Answers Slack requests.",
      "connections": connections,
    }})
  row = models.App(
    slug=f"grant-policy-{marker}",
    source_dir=f"/tmp/mobius-tests/grant-policy-{marker}",
    name="grant-policy app",
    description="test",
    jsx_source="export default () => null",
    capability_contract=contract,
  )
  db.add(row)
  db.commit()
  db.refresh(row)
  return row


async def _drive_turn(chat_id, monkeypatch, *, expected_include):
  """Run one codex turn with fakes; return the connector plans the runner saw,
  the granted plan and the connection URL filter the turn asked for."""
  observed = []
  filters = []
  granted_plan = ConnectorTurnPlan()

  def fake_connector_plan(
    _db, *, include_owner_connectors, owner_id, owner_epoch,
    browser_grant_id, chat_id, only_urls, app_chat_id,
  ):
    observed.append(include_owner_connectors)
    # An app chat's connections are bound to the app chat that was given them.
    assert (app_chat_id is not None) == (only_urls is not None and include_owner_connectors)
    filters.append(only_urls)
    assert type(owner_id) is int and type(owner_epoch) is int
    assert browser_grant_id is None
    # The chat names where an owner confirmation for a held action came from.
    assert isinstance(chat_id, str) and chat_id
    return granted_plan if include_owner_connectors else None

  monkeypatch.setattr("app.connectors.build_turn_plan", fake_connector_plan)

  plans = []

  async def fake_runner(**kwargs):
    plans.append(kwargs["connector_plan"])
    return {"session_id": None, "cost_usd": 0.0, "error": None}

  async def fake_complete(**kwargs):
    kwargs["db"].close()
    return chat_queue.TerminalDisposition.EMPTY_TERMINAL_CLEARED

  monkeypatch.setattr("app.codex_sdk_runner.run_codex_sdk_turn", fake_runner)
  monkeypatch.setattr(
    "app.providers.CodexProvider.check_auth", lambda self, _data_dir: None,
  )
  monkeypatch.setattr(chat_mod, "_complete_turn", fake_complete)

  create_broadcast(chat_id)
  run_token = alloc_run_token()
  get_writer().submit(StartTurn(
    chat_id=chat_id,
    run_token=run_token,
    user_msg={
      "role": "user", "content": "hi", "ts": 1,
      "cid": f"message-{chat_id}",
    },
    title_source="hi",
    default_provider="codex",
  )).result(timeout=5)
  try:
    await asyncio.wait_for(chat_mod._run_chat_impl(
      messages=[schemas.ChatMessage(role="user", content="hi")],
      chat_id=chat_id,
      session_id="existing-session",
      provider_id="codex",
      run_gen=chat_mod.current_run_generation(chat_id),
      run_token=run_token,
    ), timeout=5)
  finally:
    remove_broadcast(chat_id)
  assert observed == [expected_include]
  return plans, granted_plan, filters[0]


@pytest.mark.asyncio
async def test_app_attributed_chat_does_not_inherit_owner_connections(
  chat, db, monkeypatch,
):
  app_row = _app_row(db, "attributed")
  chat.provider = "codex"
  chat.agent_settings_json = {"model": "gpt-5.4"}
  chat.created_by_app_id = app_row.id
  db.commit()

  plans, _granted, _only = await _drive_turn(chat.id, monkeypatch, expected_include=False)
  assert plans == [None]


@pytest.mark.asyncio
async def test_owner_chat_keeps_owner_connections(chat, db, monkeypatch):
  chat.provider = "codex"
  chat.agent_settings_json = {"model": "gpt-5.4"}
  db.commit()

  plans, granted, only_urls = await _drive_turn(
    chat.id, monkeypatch, expected_include=True,
  )
  assert plans == [granted] and only_urls is None


@pytest.mark.asyncio
async def test_delegated_chat_inherits_owner_connections(chat, db, monkeypatch):
  app_row = _app_row(db, "delegated")
  parent = create_chat(
    id="grant-policy-parent", title="Parent", messages=[], provider="codex",
  )
  db.add(parent)
  chat.provider = "codex"
  chat.agent_settings_json = {"model": "gpt-5.4"}
  chat.created_by_app_id = app_row.id
  db.add(models.Delegation(
    id="grant-policy-delegation",
    app_id=app_row.id,
    parent_chat_id=parent.id,
    parent_root_run_id="grant-policy-root",
    task_key="connected-review",
    child_chat_id=chat.id,
    provider="codex",
    model="gpt-5.4",
    effort=None,
    scope="write",
    cwd="/data",
    prompt_sha256=hashlib.sha256(b"hi").hexdigest(),
  ))
  db.commit()

  plans, granted, only_urls = await _drive_turn(
    chat.id, monkeypatch, expected_include=True,
  )
  assert plans == [granted] and only_urls is None


@pytest.mark.asyncio
async def test_app_chat_with_a_calendar_grant_gets_only_calendar(chat, db, monkeypatch):
  app_row = _app_row(db, "calendar", connections=["google/calendar"])
  chat.provider = "codex"
  chat.agent_settings_json = {"model": "gpt-5.4"}
  chat.created_by_app_id = app_row.id
  db.commit()

  plans, granted, only_urls = await _drive_turn(
    chat.id, monkeypatch, expected_include=True,
  )
  assert plans == [granted] and only_urls == frozenset({CALENDAR_URL})


def _helper_of(db, chat, parent, *, app_id=None, marker):
  """Make ``chat`` a helper started from ``parent`` (spawn_agent sends no app)."""
  chat.provider = "codex"
  chat.agent_settings_json = {"model": "gpt-5.4"}
  chat.created_by_app_id = app_id
  db.add(models.Delegation(
    id=f"grant-policy-{marker}",
    app_id=app_id,
    parent_chat_id=parent.id,
    parent_root_run_id=f"grant-policy-root-{marker}",
    task_key=marker,
    child_chat_id=chat.id,
    provider="codex",
    model="gpt-5.4",
    effort=None,
    scope="write",
    cwd="/data",
    prompt_sha256=hashlib.sha256(b"hi").hexdigest(),
  ))
  db.commit()


@pytest.mark.asyncio
async def test_helper_of_an_app_chat_gets_no_more_connections_than_its_parent(
  chat, db, monkeypatch,
):
  # An Admin app's chat starts helpers as an ordinary owner helper (no app
  # on the delegation), which used to hand them every owner connection.
  app_row = _app_row(db, "helper-ungranted")
  parent = create_chat(
    id="grant-policy-app-parent", title="App chat", messages=[], provider="codex",
    created_by_app_id=app_row.id,
  )
  db.add(parent)
  _helper_of(db, chat, parent, marker="ungranted-helper")

  plans, _granted, _only = await _drive_turn(chat.id, monkeypatch, expected_include=False)
  assert plans == [None]


@pytest.mark.asyncio
async def test_helper_of_a_granted_app_chat_gets_only_that_grant(chat, db, monkeypatch):
  app_row = _app_row(db, "helper-granted", connections=["google/calendar"])
  parent = create_chat(
    id="grant-policy-granted-parent", title="App chat", messages=[],
    provider="codex", created_by_app_id=app_row.id,
  )
  db.add(parent)
  _helper_of(db, chat, parent, marker="granted-helper")

  plans, granted, only_urls = await _drive_turn(
    chat.id, monkeypatch, expected_include=True,
  )
  assert plans == [granted] and only_urls == frozenset({CALENDAR_URL})


def test_delegated_prompt_allows_relevant_connected_tools():
  from app.delegations import RunPolicy

  policy = RunPolicy(
    delegation_id="delegation-1",
    app_id=2,
    provider="codex",
    model=None,
    effort=None,
    cwd="/data",
  )
  assert "connected tools" in policy.system_prompt
  assert "Owner-managed MCP connections are not available" not in policy.system_prompt


def test_app_chat_context_states_connections_unavailable(db):
  app_row = _app_row(db, "context")
  row = create_chat(
    id="grant-policy-context-chat",
    title="app chat",
    messages=[],
    created_by_app_id=app_row.id,
  )
  db.add(row)
  db.commit()

  from app.chat_context import _build_app_context

  block, _env = _build_app_context(
    db, "grant-policy-context-chat", "/tmp/mobius-tests",
  )
  assert "Owner-managed MCP connections are not available" in block


def test_app_chat_context_names_the_connections_it_may_use(db):
  app_row = _app_row(db, "context-granted", connections=["google/calendar"])
  row = create_chat(
    id="grant-policy-context-granted",
    title="app chat",
    messages=[],
    created_by_app_id=app_row.id,
  )
  db.add(row)
  db.commit()

  from app.chat_context import _build_app_context

  block, _env = _build_app_context(
    db, "grant-policy-context-granted", "/tmp/mobius-tests",
  )
  assert (
    "Owner-managed MCP connections this chat may use: Google Calendar, once the "
    "owner has connected them in Settings › Google." in block
  )
  assert "not available in this chat" not in block
