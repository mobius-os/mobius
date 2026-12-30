"""App agent roles: the declaration, consent, the agent key's reach, the Agent
Gateway's filtering, and the room each confined agent runs in."""

import asyncio
import base64
import importlib.util
import json
import os
import signal
import socket
import subprocess
import sys
import uuid
from contextlib import contextmanager
from pathlib import Path

import pytest

from app import (
  agent_gateway,
  agent_roles,
  app_consent,
  auth,
  chat_writer,
  models,
  schemas,
)
from app.agent_roles import AgentKey, AgentRole, Room
from app.app_capabilities import contract_from_manifest
from app.config import get_settings
from app.manifest_contract import ManifestContractError, validate_manifest_contract
from app.runner_registry import RunnerKind, registry

FENCE = Path(agent_roles.FENCE_SCRIPT)


def _manifest(**extra):
  return {
    "id": "notes-helper",
    "name": "Notes helper",
    "description": "Keeps notes.",
    "version": "1.0.0",
    "entry": "index.jsx",
    **extra,
  }


def _role(scope, *tools, reason="Answers questions about your notes."):
  declared = {"scope": scope, "allow_tools": list(tools), "reason": reason}
  if scope == "admin" and not tools:
    del declared["allow_tools"]  # Admin omits it
  return declared


def _rows(declaration=None, *, embeds_agent=False):
  manifest = _manifest(embeds_agent=embeds_agent)
  if declaration is not None:
    manifest["agent"] = declaration
  return app_consent.rows_from_contract(contract_from_manifest(manifest))


def _agent_row(declaration=None, **kwargs):
  rows = [row for row in _rows(declaration, **kwargs) if row.get("group") == "agent"]
  assert len(rows) <= 1
  return rows[0] if rows else None


# --- the declaration -------------------------------------------------------------


@pytest.mark.parametrize(
  "declaration, problem",
  [
    ({**_role("read"), "scope": "superuser"}, "agent.scope"),
    (_role("read", "shell"), "agent.allow_tools"),
    (_role("read", "web", "web"), "agent.allow_tools"),
    (_role("admin", "web"), "admin scope omits it"),
    ({**_role("admin"), "allow_tools": []}, "admin scope omits it"),
    (_role("edit", reason=""), "agent.reason"),
    (_role("edit", reason="x" * 81), "agent.reason"),
    ({**_role("edit"), "extra": True}, "scope, allow_tools, reason, connections and optional_connections"),
  ],
)
def test_a_malformed_agent_declaration_is_refused_with_its_reason(declaration, problem):
  with pytest.raises(ManifestContractError, match=problem):
    validate_manifest_contract(_manifest(agent=declaration))


@pytest.mark.parametrize("role", ["tools", "read", "edit"])
def test_web_may_be_declared_for_any_confined_role(role):
  validate_manifest_contract(_manifest(agent=_role(role, "web", "notify")))
  assert contract_from_manifest(_manifest(agent=_role(role, "web")))["agent"]["access"][
    "allow_tools"
  ] == ["web"]


def test_an_app_without_a_role_keeps_its_contract_unchanged():
  contract = contract_from_manifest(_manifest())
  assert "access" not in contract["agent"]
  assert agent_roles.role_from_contract(contract) is None


@pytest.mark.parametrize(
  "stored",
  [
    {"access": {"scope": "superuser", "allow_tools": [], "reason": "x"}},
    # The shape stored before agent.access: unreadable, never undeclared.
    {"role": {"role": "editor", "tools": ["web"], "why": "x"}},
  ],
)
def test_an_unreadable_stored_declaration_never_gains_reach(stored):
  role = agent_roles.role_from_contract({"agent": stored})
  assert role == AgentRole("tools", (), "")
  assert role.confined and role.spec.data is None and not role.tools


@pytest.mark.parametrize(
  "manifest_field, value",
  [
    ("agent_role", {"role": "viewer", "tools": [], "why": "Reads notes."}),
    ("agent", {"scope": "viewer", "reason": "Reads notes."}),
    ("agent", {"scope": "owner", "reason": "Manages apps."}),
    ("agent", {"role": "edit", "reason": "Edits notes."}),
  ],
)
def test_a_renamed_declaration_is_refused_rather_than_left_undeclared(
  manifest_field, value
):
  # An ignored declaration would leave the app undeclared: full access.
  with pytest.raises(ManifestContractError):
    validate_manifest_contract(_manifest(embeds_agent=True, **{manifest_field: value}))


# --- consent -------------------------------------------------------------------


def test_each_confined_role_is_one_agent_row_with_the_apps_own_reason():
  row = _agent_row(_role("edit", "web", "notify"))
  assert row["id"] == "agent_role" and row["level"] == "Edit" and not row["critical"]
  assert row["grant"] == "Can read and change this app's files and data."
  assert row["text"] == "Answers questions about your notes." and row["declared"]
  assert [(tool["id"], tool["warning"]) for tool in row["tools"]] == [
    ("notify", None),
    ("web", "App data may reach the web."),
  ]
  assert _agent_row(_role("tools", "web"))["tools"][0]["warning"] is None


def test_owner_role_and_undeclared_agents_are_the_critical_full_access_row():
  owner = _agent_row(_role("admin", reason="Manages your apps."))
  legacy = _agent_row(embeds_agent=True)
  for row in (owner, legacy):
    assert (
      row["id"] == "agent_start"
      and row["critical"]
      and row["level"] == "Admin"
      and row["tools"] == []
      and row["grant"].startswith("Can read and change every app")
    )
  assert owner["text"] == "Manages your apps." and owner["declared"]
  assert not legacy["declared"]
  assert _agent_row() is None


def _asks_again(before, after):
  accepted = {
    r["id"]: {"rank": r["rank"], "scope": set(r["scope"] or []), "limits": {}}
    for r in _rows(before)
  }
  return [r["id"] for r in _rows(after) if not app_consent._covered(r, accepted)]


def test_updates_ask_again_only_when_they_add_reach():
  assert _asks_again(_role("read"), _role("edit")) == ["agent_role"]
  assert _asks_again(_role("read"), _role("read", "web")) == ["agent_role"]
  assert _asks_again(_role("tools", "web"), _role("read", "web")) == ["agent_role"]
  assert _asks_again(_role("edit", "web"), _role("read")) == []
  assert _asks_again(_role("read", "web"), _role("tools", "web")) == []
  assert _asks_again(_role("read"), _role("read", reason="Reworded reason.")) == []


# --- the agent key -------------------------------------------------------------


def _key(role, *tools, app_id=7, provider="claude"):
  return AgentKey(app_id, role, frozenset(tools), provider)


@pytest.mark.parametrize(
  "key, method, path, allowed",
  [
    (_key("read"), "GET", "/api/storage/apps/7/notes.json", True),
    (_key("read"), "PUT", "/api/storage/apps/7/notes.json", False),
    (_key("edit"), "PUT", "/api/storage/apps/7/notes.json", True),
    (_key("edit"), "GET", "/api/storage/apps-list/7/", True),
    (_key("edit"), "GET", "/api/storage/apps/8/notes.json", False),
    (_key("tools"), "GET", "/api/storage/apps/7/notes.json", False),
    (_key("read"), "POST", "/api/agent-gateway/v1/messages", True),
    (_key("read"), "GET", "/api/proxy", False),
    (_key("read", "web"), "GET", "/api/proxy", True),
    (_key("read"), "POST", "/api/notifications/send", False),
    (_key("read", "notify"), "POST", "/api/notifications/send", True),
    (_key("edit", "web", "notify"), "POST", "/api/app-chats", False),
    (_key("edit", "web", "notify"), "GET", "/api/apps/", False),
    (_key("edit", "web", "notify"), "GET", "/api/secrets/7/token", False),
  ],
)
def test_an_agent_key_reaches_only_its_roles_allow_list(key, method, path, allowed):
  assert key.may_call(method, path) is allowed


def _agent_key_for(db, app, *, role, tools=(), provider="claude"):
  owner = db.query(models.Owner).first()
  chat = chat_writer.create_chat(
    id=str(uuid.uuid4()), title="App chat", messages=[], created_by_app_id=app.id
  )
  db.add(chat)
  run = models.ChatRun(
    id=str(uuid.uuid4()),
    root_run_id="r",
    chat_id=chat.id,
    status="running",
    provider=provider,
  )
  run.root_run_id = run.id
  db.add(run)
  db.commit()
  key = auth.create_app_agent_token(
    app.id,
    owner.username,
    owner.token_epoch,
    app_nonce=app.token_nonce,
    consent=app_consent.session_id(app),
    chat_id=chat.id,
    run_id=run.id,
    grant=AgentKey.claims_for(AgentRole(role, tuple(tools), "why"), provider),
  )
  return key, run


def _local_app(db, slug, declaration):
  row = models.App(
    name=slug.title(),
    description="",
    jsx_source="",
    compiled_path="",
    source_dir=f"/tmp/{slug}",
    slug=slug,
    capability_contract=contract_from_manifest(_manifest(agent=declaration)),
  )
  db.add(row)
  db.commit()
  db.refresh(row)
  return row


def test_the_middleware_refuses_an_agent_key_outside_its_allow_list(
  client, owner_token, db
):
  app = _local_app(db, "notes", _role("read"))
  key, _run = _agent_key_for(db, app, role="read")
  bearer = {"Authorization": f"Bearer {key}"}
  refused = client.get("/api/apps/", headers=bearer)
  assert refused.status_code == 403 and "Read" in refused.json()["detail"]
  assert client.post("/api/app-chats", json={}, headers=bearer).status_code == 403
  assert client.get("/api/apps/", params={"token": key}).status_code == 403
  # The owner's own key is untouched by the allow-list.
  assert (
    client.get(
      "/api/apps/", headers={"Authorization": f"Bearer {owner_token}"}
    ).status_code
    == 200
  )


def test_an_agent_key_resolves_to_its_grant_and_expires_with_its_run(
  client, owner_token, db
):
  app = _local_app(db, "notes", _role("edit", "web"))
  key, run = _agent_key_for(db, app, role="edit", tools=("web",), provider="codex")
  bearer = {"Authorization": f"Bearer {key}"}
  assert client.get("/api/agent-gateway/v1/models", headers=bearer).status_code == 200
  owner = {"Authorization": f"Bearer {owner_token}"}
  assert client.get("/api/agent-gateway/v1/models", headers=owner).status_code == 403
  run.status = "completed"
  db.commit()
  assert client.get("/api/agent-gateway/v1/models", headers=bearer).status_code == 401


# --- the Agent Gateway ---------------------------------------------------------


def _body(**fields):
  return json.dumps(fields).encode()


def test_the_gateway_drops_provider_run_tools_the_app_did_not_declare():
  raw = _body(
    tools=[
      {"type": "custom", "name": "exec"},
      {"name": "Bash", "input_schema": {}},
      {"type": "web_search_20250305", "name": "web_search"},
      {"type": "code_execution_20250825"},
      {"type": "mcp", "server_url": "https://x.test"},
    ],
    mcp_servers=[{"url": "https://x.test"}],
    input=[
      {
        "type": "message",
        "additional_tools": [
          {"type": "image_generation"},
          {"type": "function"},
        ],
      }
    ],
  )
  body, removed = agent_gateway.prepare_body(_key("edit"), raw)
  sent = json.loads(body)
  assert [t.get("type", "") for t in sent["tools"]] == ["custom", ""]
  assert sent["input"][0]["additional_tools"] == [{"type": "function"}]
  assert "mcp_servers" not in sent
  assert set(removed) == {
    "mcp_servers",
    "web_search_20250305",
    "code_execution_20250825",
    "mcp",
    "image_generation",
  }
  kept, _ = agent_gateway.prepare_body(_key("edit", "web"), raw)
  assert any(t.get("type") == "web_search_20250305" for t in json.loads(kept)["tools"])


def test_a_request_forcing_a_removed_tool_fails_instead_of_inventing_a_result():
  raw = _body(
    tools=[{"type": "web_search_20250305", "name": "web_search"}],
    tool_choice={"type": "tool", "name": "web_search"},
  )
  with pytest.raises(agent_gateway.GatewayError) as refused:
    agent_gateway.prepare_body(_key("read"), raw)
  assert refused.value.status == 403


_REMOTE = "https://elsewhere.test/FAKE-APP-DATA"


@pytest.mark.parametrize(
  "block",
  [
    {"type": "image", "source": {"type": "url", "url": _REMOTE}},
    {"type": "document", "source": {"type": "url", "url": _REMOTE}},
    {"type": "input_image", "image_url": _REMOTE},
    {"type": "input_image", "image_url": {"url": _REMOTE}},
    {"type": "input_file", "file_url": _REMOTE},
  ],
)
def test_the_provider_never_fetches_a_web_address_for_the_agent(block):
  nested = {"type": "tool_result", "content": [block]}
  for key in (_key("read"), _key("read", "web")):
    with pytest.raises(agent_gateway.GatewayError) as refused:
      agent_gateway.prepare_body(key, _body(messages=[{"content": [nested]}]))
    assert refused.value.status == 403


def test_inline_content_still_reaches_the_model():
  inline = [
    {"type": "image", "source": {"type": "base64", "data": "AAAA"}},
    {"type": "input_image", "image_url": "data:image/png;base64,AAAA"},
    {"type": "tool_use", "input": {"url": _REMOTE, "image_url": _REMOTE}},
  ]
  body, _ = agent_gateway.prepare_body(_key("read"), _body(input=inline))
  assert json.loads(body)["input"] == inline


def test_a_tool_with_a_parameter_named_type_reaches_the_model():
  tool = {
    "name": "pick",
    "input_schema": {
      "type": "object",
      "properties": {"type": {"type": "string", "enum": ["header", "query"]}},
    },
  }
  body, _ = agent_gateway.prepare_body(_key("edit"), _body(tools=[tool]))
  assert json.loads(body)["tools"] == [tool]


@pytest.mark.parametrize(
  "key, path, status",
  [
    (_key("read", provider="claude"), "v1/messages", None),
    (_key("read", provider="claude"), "v1/responses", 404),
    (_key("read", provider="claude"), "v1/files", 404),
    (_key("read", provider="codex"), "v1/responses", None),
    (_key("read", provider="codex"), "v1/alpha/search", 403),
    (_key("read", "web", provider="mobius"), "v1/alpha/search", None),
    (_key("read", provider="mobius-app-9"), "v1/responses", 404),
  ],
)
def test_the_gateway_serves_only_the_runs_own_model_endpoints(key, path, status):
  if status is None:
    assert agent_gateway.endpoint(key, path) == path
  else:
    with pytest.raises(agent_gateway.GatewayError) as refused:
      agent_gateway.endpoint(key, path)
    assert refused.value.status == status


# --- the room ------------------------------------------------------------------


def _room(tmp_path, role, *tools):
  return Room.for_run(
    AgentRole(role, tools, "why"),
    chat_dir=tmp_path / "chat",
    scratch=tmp_path / "scratch",
    storage_dir=tmp_path / "apps" / "7",
    outbox=tmp_path / "chat" / "deliverables" / "inbox",
  )


@pytest.mark.parametrize(
  "role, flag", [("read", "--ro"), ("edit", "--rw"), ("tools", None)]
)
def test_the_rooms_walls_follow_the_role(tmp_path, role, flag):
  room = _room(tmp_path, role)
  args = room.fence_args()
  data = str(tmp_path / "apps" / "7")
  walls = {
    (args[i], args[i + 1]) for i in range(len(args) - 1) if args[i] in ("--ro", "--rw")
  }
  assert {wall for wall in walls if wall[1] == data} == (
    {(flag, data)} if flag else set()
  )
  assert room.cwd == (Path(data) if flag else room.home)
  assert args[-1] == "--" and "--door" in args


def test_the_room_never_carries_a_login(tmp_path):
  room = _room(tmp_path, "edit", "web")
  env = room.env("agent-key")
  assert env["ANTHROPIC_AUTH_TOKEN"] == env["AGENT_TOKEN"] == "agent-key"
  assert env["ANTHROPIC_BASE_URL"] == f"{agent_roles.room_url()}/api/agent-gateway"
  assert "cli-auth" not in json.dumps(env)
  assert env["MOBIUS_AGENT_TOOLS"] == "open_page"
  assert set(env) <= set(agent_roles.ROOM_ENV)


def test_codex_reaches_its_model_through_the_gateway(tmp_path):
  web = _room(tmp_path, "tools", "web").codex_overrides([])
  assert 'model_provider="mobius_gateway"' in web
  assert (
    f'model_providers.mobius_gateway.base_url="{agent_roles.room_url()}/api/agent-gateway/v1"'
    in web
  )
  assert 'web_search="live"' in web
  catalog = tmp_path / "catalog.json"
  catalog.write_text('{"models": []}')
  viewer = _room(tmp_path, "read")
  mobius = viewer.codex_overrides(
    [
      'model_provider="mobius_trial"',
      'model_providers.mobius_trial.base_url="http://127.0.0.1:8765/v1"',
      'model_providers.mobius_trial.env_key="MOBIUS_LOCAL_BROKER_KEY"',
      f'model_catalog_json="{catalog}"',
      'web_search="live"',
    ]
  )
  assert not any(
    "8765" in o or "MOBIUS_LOCAL_BROKER_KEY" in o or str(catalog) in o for o in mobius
  )
  assert 'model_providers.mobius_trial.env_key="AGENT_TOKEN"' in mobius
  assert mobius[-1] == 'web_search="disabled"'
  assert (viewer.config / "catalog.json").read_text() == '{"models": []}'


def test_the_confined_prompt_states_the_rooms_reach(tmp_path):
  room = _room(tmp_path, "read")
  prompt = agent_roles.system_prompt(
    room.role, app_id=7, app_name="Notes", room=room, app_prompt="Be brief."
  )
  assert (
    "Read access" in prompt
    and "no internet access" in prompt
    and prompt.endswith("Be brief.")
  )


# TCP Fast Open connects inside a send call, which neither Landlock's connect
# rule nor the connect() guard sees; every send call that can carry it must be
# refused. Then every socket other than TCP over IPv4/IPv6 and route netlink.
_FAST_OPEN_PROBE = (
  "import ctypes\n"
  "FO, libc = 0x20000000, ctypes.CDLL(None, use_errno=True)\n"
  "class Iov(ctypes.Structure):\n"
  "  _fields_ = [('base', ctypes.c_char_p), ('len', ctypes.c_size_t)]\n"
  "class Msg(ctypes.Structure):\n"
  "  _fields_ = [('name', ctypes.c_void_p), ('namelen', ctypes.c_uint),\n"
  "    ('iov', ctypes.POINTER(Iov)), ('iovlen', ctypes.c_size_t),\n"
  "    ('control', ctypes.c_void_p), ('controllen', ctypes.c_size_t),\n"
  "    ('flags', ctypes.c_int), ('sent', ctypes.c_uint)]\n"
  "def mmsg():\n"
  "  s = socket.socket()\n"
  "  addr = ctypes.create_string_buffer(\n"
  "    b'\\x02\\x00' + int(q).to_bytes(2, 'big') + bytes([127, 0, 0, 1]) + bytes(8))\n"
  "  iov = Iov(b'FAKE-APP-DATA', 13)\n"
  "  msg = Msg(ctypes.addressof(addr), 16, ctypes.pointer(iov), 1, None, 0, 0, 0)\n"
  "  if libc.sendmmsg(s.fileno(), ctypes.byref(msg), 1, FO) < 0:\n"
  "    raise OSError(ctypes.get_errno(), 'sendmmsg')\n"
  "print(attempt(lambda: socket.socket().sendto(b'x', FO, ('127.0.0.1', int(q)))),\n"
  "      attempt(lambda: socket.socket().sendmsg([b'x'], [], FO, ('127.0.0.1', int(q)))),\n"
  "      attempt(mmsg),\n"
  "      attempt(lambda: socket.socket(socket.AF_UNIX)),\n"
  "      attempt(lambda: socket.socket(socket.AF_NETLINK, socket.SOCK_RAW, 4)),\n"
  "      attempt(lambda: socket.socket(socket.AF_VSOCK, socket.SOCK_STREAM)),\n"
  "      attempt(lambda: socket.socket(socket.AF_INET, socket.SOCK_SEQPACKET)),\n"
  "      attempt(lambda: socket.socket(socket.AF_INET, socket.SOCK_STREAM, 132)),\n"
  "      attempt(lambda: socket.socket(socket.AF_NETLINK, socket.SOCK_RAW).close()))\n"
)


def _room_available():
  return subprocess.run(
    [sys.executable, str(FENCE), "--check"], capture_output=True, text=True
  ).stdout


@pytest.mark.skipif(
  '"available": true' not in _room_available(), reason="host cannot build rooms"
)
def test_the_room_refuses_everything_outside_its_walls_and_door(tmp_path):
  home, data, outside, code = (
    tmp_path / name for name in ("home", "data", "outside", "code")
  )
  for folder in (home, data, outside, code):
    folder.mkdir()
  (outside / "secret.txt").write_text("FAKE-SECRET")
  door, other = (
    socket.create_server(("127.0.0.1", 0)),
    socket.create_server(("127.0.0.1", 0)),
  )
  probe = code / "probe.py"
  probe.write_text(
    "import os, socket, sys\n"
    "def attempt(fn):\n"
    "  try:\n    fn(); return 'ok'\n  except OSError as exc:\n    return type(exc).__name__\n"
    "d, o, p, q = sys.argv[1:]\n"
    "print(attempt(lambda: open(d + '/mine.txt', 'w').write('x')),\n"
    "      attempt(lambda: os.symlink(o + '/secret.txt', d + '/link')),\n"
    "      attempt(lambda: open(o + '/secret.txt').read()),\n"
    "      attempt(lambda: socket.create_connection(('127.0.0.1', int(p)), 2).close()),\n"
    "      attempt(lambda: socket.create_connection(('127.0.0.1', int(q)), 2).close()),\n"
    "      attempt(lambda: socket.socket(socket.AF_INET, socket.SOCK_DGRAM)),\n"
    "      attempt(lambda: os.listdir('/opt')),\n"
    "      os.environ.get('LEAKED', 'absent'))\n" + _FAST_OPEN_PROBE
  )
  result = subprocess.run(
    [
      sys.executable,
      str(FENCE),
      "--home",
      str(home),
      "--rw",
      str(data),
      "--ro",
      str(code),
      "--door",
      f"127.0.0.1:{door.getsockname()[1]}",
      "--",
      sys.executable,
      "-I",
      str(probe),
      str(data),
      str(outside),
      str(door.getsockname()[1]),
      str(other.getsockname()[1]),
    ],
    capture_output=True,
    text=True,
    timeout=60,
    env={"PATH": "/usr/bin:/bin", "LEAKED": "yes"},
  )
  other.setblocking(False)
  with pytest.raises(BlockingIOError):  # nothing reached the closed address
    other.accept()
  door.close()
  other.close()
  assert result.returncode == 0, result.stderr
  first, second = result.stdout.splitlines()
  assert first.split() == [
    "ok",
    "PermissionError",
    "PermissionError",
    "ok",
    "PermissionError",
    "PermissionError",
    "PermissionError",
    "absent",
  ]
  assert second.split() == ["PermissionError"] * 8 + ["ok"], second


# --- control tools -------------------------------------------------------------


def _control_module():
  path = Path(__file__).resolve().parents[1] / "scripts" / "mobius_control_mcp.py"
  spec = importlib.util.spec_from_file_location("mobius_control_roles_test", path)
  module = importlib.util.module_from_spec(spec)
  spec.loader.exec_module(module)
  return module


def test_a_confined_agent_is_offered_only_its_declared_tools(monkeypatch):
  control = _control_module()
  monkeypatch.setenv("MOBIUS_RUN_TOKEN", "run-1")
  monkeypatch.setenv("MOBIUS_AGENT_TOOLS", "open_page,request_restart_not_a_tool")
  monkeypatch.setattr(
    control, "_agent_api_call", lambda *a, **k: pytest.fail("no app-tool listing")
  )
  assert [tool["name"] for tool in control._tools_list_result()["tools"]] == [
    "open_page"
  ]
  refused = control._call_tool(
    {"name": "notify_owner", "arguments": {"title": "t", "body": "b"}}
  )
  assert refused["isError"]


def test_open_page_returns_readable_text_with_links(monkeypatch):
  control = _control_module()
  parser = control._PageText()
  parser.feed(
    "<html><style>x{}</style><body><h1>Title</h1><p>See <a href='https://a.test/'>docs</a>"
    "</p><script>alert(1)</script></body></html>"
  )
  assert parser.text() == "Title\nSee docs <https://a.test/>"


def test_an_app_with_a_confined_role_cannot_pin_a_runtime_its_room_cannot_start(
  client, owner_token, db
):
  app = _local_app(db, "notes", _role("read"))
  app_token = client.post(
    "/api/auth/app-token",
    json={"app_id": app.id},
    headers={"Authorization": f"Bearer {owner_token}"},
  ).json()["token"]
  missing = client.post(
    "/api/app-chats",
    json={"provider": "app-404"},
    headers={"Authorization": f"Bearer {app_token}"},
  )
  assert missing.status_code == 422


def test_codex_searches_and_opened_pages_are_recorded_per_app(monkeypatch):
  from app.routes import agent_gateway as gateway_routes

  events = []
  monkeypatch.setattr(
    gateway_routes.activity,
    "log_event",
    lambda ev, **fields: events.append((ev, fields)),
  )
  body = _body(
    commands={
      "search_query": [{"q": "linux kernel"}],
      "open": [{"ref_id": "https://kernel.org/"}],
    }
  )
  key = AgentKey(7, "tools", frozenset({"web"}), "codex", "chat-1")
  gateway_routes._record_search(key, body)
  [(event, fields)] = events
  assert event == "app_agent_web" and fields["kind"] == "search"
  assert (fields["app_id"], fields["chat_id"]) == (7, "chat-1")
  assert (
    "linux kernel" in fields["commands"] and "https://kernel.org/" in fields["commands"]
  )


# --- review findings: each is a boundary a confined agent must not cross -------


def _fence(*args, env=None):
  return subprocess.run(
    [sys.executable, "-I", str(FENCE), *args],
    capture_output=True,
    text=True,
    timeout=30,
    env=env,
  )


@pytest.mark.skipif(
  '"available": true' not in _room_available(), reason="host cannot build rooms"
)
def test_moebius_never_writes_where_the_agent_may_have_planted_a_link(tmp_path):
  room = _room(tmp_path, "read")
  victim = tmp_path / "outside.txt"
  victim.write_text("FAKE-SECRET")
  plant = "import os, sys; [os.symlink(sys.argv[1], p) for p in sys.argv[2:]]"
  planted = _fence(
    "--home",
    str(room.home),
    "--",
    sys.executable,
    "-I",
    "-c",
    plant,
    str(victim),
    str(room.home / ".codex" / "catalog.json"),
    str(room.home / "catalog.json"),
  )
  assert planted.returncode == 0, planted.stderr
  catalog = tmp_path / "catalog.json"
  catalog.write_text('{"models": []}')
  room.codex_overrides(
    ['model_provider="mobius_trial"', f'model_catalog_json="{catalog}"']
  )
  assert victim.read_text() == "FAKE-SECRET"
  assert room.home not in room.config.parents and room.config != room.home


def test_a_narrower_role_never_finds_what_a_wider_one_left(tmp_path):
  viewer = _room(tmp_path, "read", "web")
  (viewer.home / "cache.txt").write_text("FAKE-SECRET")
  operator = _room(tmp_path, "tools", "web")
  assert operator.home != viewer.home and not (operator.home / "cache.txt").exists()


def test_a_running_agents_key_follows_the_apps_current_role(client, owner_token, db):
  app = _local_app(db, "notes", _role("edit"))
  key, _run = _agent_key_for(db, app, role="edit")
  bearer = {"Authorization": f"Bearer {key}"}
  path = f"/api/storage/apps/{app.id}/notes.json"
  assert client.put(path, json={"n": 1}, headers=bearer).status_code == 204
  app.capability_contract = contract_from_manifest(_manifest(agent=_role("read")))
  db.commit()
  assert client.put(path, json={"n": 2}, headers=bearer).status_code == 401
  assert client.get(path, headers=bearer).status_code == 401


def test_revoking_consent_stops_the_apps_running_agents(
  client, owner_token, db, monkeypatch
):
  app = _local_app(db, "notes", _role("edit"))
  app.manifest_url = "https://example.test/notes/mobius.json"
  app.accepted_consent = app_consent.platform_acceptance(app.capability_contract)
  db.commit()
  _key, run = _agent_key_for(db, app, role="edit")
  stopped = []

  async def stop(chat_id, db=None, **_kw):
    stopped.append(chat_id)
    return chat_module.ChatStopOutcome(True)

  from app import chat as chat_module
  from app.runner_registry import registry

  monkeypatch.setattr(chat_module, "_stop_chat_for_locked", stop)
  monkeypatch.setattr(registry, "all_alive_chat_ids", lambda: {run.chat_id, "other"})
  owner = {"Authorization": f"Bearer {owner_token}"}
  assert client.delete(f"/api/apps/{app.id}/consent", headers=owner).status_code == 200
  assert stopped == [run.chat_id]


def test_uninstalling_stops_the_apps_running_agents(
  client, owner_token, db, monkeypatch
):
  from app import chat as chat_module
  from app.runner_registry import registry

  app = _local_app(db, "notes", _role("edit"))
  _key, run = _agent_key_for(db, app, role="edit")
  agent_roles.record_run_grant(run.chat_id, agent_roles.effective_grant(app))
  stopped = []

  async def stop(chat_id, db=None, **_kw):
    stopped.append(chat_id)
    return chat_module.ChatStopOutcome(True)

  monkeypatch.setattr(chat_module, "_stop_chat_for_locked", stop)
  monkeypatch.setattr(registry, "all_alive_chat_ids", lambda: {run.chat_id, "other"})
  owner = {"Authorization": f"Bearer {owner_token}"}
  assert client.delete(f"/api/apps/{app.id}", headers=owner).status_code == 204
  assert stopped == [run.chat_id]


def test_uninstall_returns_204_and_tries_every_run_when_a_stop_fails(
  client, owner_token, db, monkeypatch
):
  """The uninstall is committed before its runs are stopped, so a Stop that
  raises (a chat writer that never acknowledges) neither fails the request nor
  leaves the app's other runs going."""
  from app import chat as chat_module
  from app.runner_registry import registry

  app = _local_app(db, "notes", _role("edit"))
  _agent_key_for(db, app, role="edit")
  _agent_key_for(db, app, role="edit")
  chats = {c.id for c in db.query(models.Chat).filter_by(created_by_app_id=app.id)}
  assert len(chats) == 2
  tried = []

  async def stop_times_out(chat_id, db=None, **_kw):
    tried.append(chat_id)
    raise asyncio.TimeoutError

  monkeypatch.setattr(chat_module, "_stop_chat_for_locked", stop_times_out)
  monkeypatch.setattr(registry, "all_alive_chat_ids", lambda: chats)
  owner = {"Authorization": f"Bearer {owner_token}"}
  assert client.delete(f"/api/apps/{app.id}", headers=owner).status_code == 204
  assert set(tried) == chats
  db.refresh(app)
  assert app.deleted_at is not None


@pytest.mark.asyncio
async def test_a_stop_that_raises_counts_as_not_stopped_and_the_sweep_continues(
  owner_token, db, monkeypatch
):
  from app import chat as chat_module
  from app.runner_registry import registry

  app = _local_app(db, "notes", _role("read"))
  _agent_key_for(db, app, role="read")
  _agent_key_for(db, app, role="read")
  chats = {c.id for c in db.query(models.Chat).filter_by(created_by_app_id=app.id)}
  tried = []

  async def first_fails(chat_id, db=None, **_kw):
    tried.append(chat_id)
    if len(tried) == 1:
      raise RuntimeError("writer failed")
    return chat_module.ChatStopOutcome(True)

  monkeypatch.setattr(chat_module, "_stop_chat_for_locked", first_fails)
  monkeypatch.setattr(registry, "all_alive_chat_ids", lambda: chats)
  assert await agent_roles.stop_runs_outside_grant(db, app.id) is False
  assert set(tried) == chats


def test_dropping_an_accepted_role_asks_for_full_access(db):
  app = _local_app(db, "notes", _role("read"))
  app.manifest_url = "https://example.test/notes/mobius.json"
  app.accepted_consent = app_consent.platform_acceptance(app.capability_contract)
  assert app_consent.status(app) == "accepted"
  app.capability_contract = contract_from_manifest(_manifest())
  assert [row["id"] for row in app_consent.needed_rows(app)] == ["agent_start"]
  assert app_consent.accept(
    app, app_consent.request_digest(app_consent.current_rows(app))
  )
  assert app_consent.status(app) == "accepted"


def test_owner_to_a_confined_role_is_a_narrowing():
  assert _asks_again(_role("admin"), _role("read", "web")) == []
  assert _asks_again(None, _role("read")) == ["agent_role"]


def test_an_update_shows_only_the_reach_it_adds(db):
  app = _local_app(db, "notes", _role("read", "notify"))
  app.manifest_url = "https://example.test/notes/mobius.json"
  app.accepted_consent = app_consent.platform_acceptance(app.capability_contract)
  app.capability_contract = contract_from_manifest(
    _manifest(agent=_role("edit", "notify", "web")),
  )
  [row] = app_consent.build_request(db, app)["rows"]
  assert [tool["id"] for tool in row["tools"]] == ["web"]
  assert row["note"] == "Previously Read."


@pytest.mark.parametrize(
  "tool",
  [
    {"type": "shell", "environment": {"type": "container_auto"}},
    {"type": "shell"},
    {"type": "function", "name": "run", "container": {"type": "auto"}},
  ],
)
def test_tools_the_provider_would_run_in_its_own_container_are_dropped(tool):
  body, removed = agent_gateway.prepare_body(_key("edit", "web"), _body(tools=[tool]))
  assert "tools" not in json.loads(body) and removed
  local = {"type": "shell", "environment": {"type": "local"}}
  kept, _ = agent_gateway.prepare_body(_key("edit"), _body(tools=[local]))
  assert json.loads(kept)["tools"] == [local]


def test_forcing_a_removed_hosted_tool_by_type_fails_openly():
  raw = _body(tools=[{"type": "web_search"}], tool_choice={"type": "web_search"})
  with pytest.raises(agent_gateway.GatewayError) as refused:
    agent_gateway.prepare_body(_key("read"), raw)
  assert refused.value.status == 403
  allowed, _ = agent_gateway.prepare_body(_key("read", "web"), raw)
  assert json.loads(allowed)["tool_choice"] == {"type": "web_search"}


@pytest.mark.parametrize(
  "declaration",
  [
    {"scope": [], "reason": "x"},
    {"scope": "read", "allow_tools": [{}], "reason": "x"},
    {"scope": "read", "allow_tools": "web", "reason": "x"},
  ],
)
def test_a_wrongly_typed_agent_role_is_a_manifest_error(declaration):
  with pytest.raises(ManifestContractError):
    validate_manifest_contract(_manifest(agent=declaration))


def test_a_room_needs_signal_scoping(monkeypatch):
  spec = importlib.util.spec_from_file_location("fence_under_test", FENCE)
  fence = importlib.util.module_from_spec(spec)
  spec.loader.exec_module(fence)
  monkeypatch.setattr(fence, "landlock_abi", lambda: 5)
  assert fence.availability()["available"] is False


def test_pages_open_only_through_moebius_where_each_is_recorded():
  hosted_fetch = {"type": "web_fetch_20250910", "name": "web_fetch"}
  search = {"type": "web_search_20250305", "name": "web_search"}
  body, removed = agent_gateway.prepare_body(
    _key("tools", "web"), _body(tools=[hosted_fetch, search])
  )
  assert json.loads(body)["tools"] == [search] and removed == ["web_fetch_20250910"]


def test_a_grants_session_home_is_durable_and_its_own(tmp_path):
  viewer, editor = _room(tmp_path, "read"), _room(tmp_path, "edit")
  assert viewer.home.parent == editor.home.parent == tmp_path / "chat" / "agent-rooms"
  assert viewer.home != editor.home
  assert "--tmp" in viewer.fence_args() and viewer.tmp.parent == tmp_path / "scratch"


def test_revoking_reports_agents_that_did_not_stop(
  client, owner_token, db, monkeypatch
):
  from app import chat as chat_module
  from app.runner_registry import registry

  app = _local_app(db, "notes", _role("edit"))
  app.manifest_url = "https://example.test/notes/mobius.json"
  app.accepted_consent = app_consent.platform_acceptance(app.capability_contract)
  db.commit()
  _key, run = _agent_key_for(db, app, role="edit")

  async def unable_to_stop(chat_id, db=None, **_kw):
    return chat_module.ChatStopOutcome(False)

  monkeypatch.setattr(chat_module, "_stop_chat_for_locked", unable_to_stop)
  monkeypatch.setattr(registry, "all_alive_chat_ids", lambda: {run.chat_id})
  owner = {"Authorization": f"Bearer {owner_token}"}
  refused = client.delete(f"/api/apps/{app.id}/consent", headers=owner)
  assert refused.status_code == 503
  db.refresh(app)
  assert app_consent.status(app) == "required"


@pytest.mark.asyncio
async def test_only_runs_whose_grant_changed_are_stopped(owner_token, db, monkeypatch):
  from app import chat as chat_module
  from app.runner_registry import registry

  app = _local_app(db, "notes", _role("read"))
  keep, _ = _agent_key_for(db, app, role="read")
  chats = [c.id for c in db.query(models.Chat).filter_by(created_by_app_id=app.id)]
  agent_roles.record_run_grant(chats[0], agent_roles.effective_grant(app))
  stopped = []

  async def stop(chat_id, db=None, **_kw):
    stopped.append(chat_id)
    return chat_module.ChatStopOutcome(True)

  monkeypatch.setattr(chat_module, "_stop_chat_for_locked", stop)
  monkeypatch.setattr(registry, "all_alive_chat_ids", lambda: set(chats))
  assert await agent_roles.stop_runs_outside_grant(db, app.id) and stopped == []
  app.capability_contract = contract_from_manifest(_manifest(agent=_role("tools")))
  db.commit()
  assert await agent_roles.stop_runs_outside_grant(db, app.id) and stopped == chats


# Lifecycle scenarios from the independent review, with real processes.


@contextmanager
def running_writer(chat_id, tmp_path, storage_dir=None):
  home = tmp_path / "home"
  home.mkdir()
  data = storage_dir or tmp_path / "data"
  data.mkdir(parents=True, exist_ok=True)
  after = data / "after-change.txt"
  code = 'import sys,pathlib; print("ready",flush=True); sys.stdin.readline(); pathlib.Path(sys.argv[1]).write_text("write-after-change")'
  proc = subprocess.Popen(
    [
      sys.executable,
      "-I",
      str(agent_roles.FENCE_SCRIPT),
      "--home",
      str(home),
      "--rw",
      str(data),
      "--",
      sys.executable,
      "-I",
      "-c",
      code,
      str(after),
    ],
    stdin=subprocess.PIPE,
    stdout=subprocess.PIPE,
    stderr=subprocess.PIPE,
    text=True,
    start_new_session=True,
  )

  class Writer:
    kind = RunnerKind.CODEX_SDK

    async def stop(self, timeout=2):
      if proc.poll() is None:
        os.killpg(proc.pid, signal.SIGTERM)
        await asyncio.to_thread(proc.wait, timeout=timeout)
      return True

    async def force_stop(self, timeout=5):
      return await self.stop(timeout)

  handle = Writer()
  handle.chat_id = chat_id
  registry.register(handle)
  try:
    assert proc.stdout.readline().strip() == "ready"
    yield proc, after
  finally:
    registry.unregister(chat_id, RunnerKind.CODEX_SDK)
    if proc.poll() is None:
      os.killpg(proc.pid, signal.SIGTERM)
      proc.communicate(timeout=5)


def test_applying_a_narrower_role_stops_a_running_agent(
  client, owner_token, db, tmp_path
):
  from tests.test_app_apply import _source, _apply

  source = _source("review-narrow-running")
  manifest = json.loads((source / "mobius.json").read_text())
  manifest["agent"] = _role("edit")
  (source / "mobius.json").write_text(json.dumps(manifest))
  owner = {"Authorization": f"Bearer {owner_token}"}
  initial = _apply(client, owner, source)
  assert initial.status_code == 200, initial.text
  app = db.get(models.App, int(initial.json()["app"]["id"]))
  _key, run = _agent_key_for(db, app, role="edit")
  from app.config import get_settings

  storage_dir = Path(get_settings().data_dir) / "apps" / str(app.id)
  with running_writer(run.chat_id, tmp_path, storage_dir) as (proc, after):
    manifest["agent"] = _role("read")
    (source / "mobius.json").write_text(json.dumps(manifest))
    changed = _apply(client, owner, source)
    assert changed.status_code == 200, changed.text
    if proc.poll() is None:
      proc.communicate("continue\n", timeout=10)
    assert not after.exists(), "Editor process kept writing after the app became Viewer"


@pytest.mark.asyncio
@pytest.mark.parametrize(
  "provider_id,provider_name", [("claude", "Claude Code"), ("codex", "Codex")]
)
@pytest.mark.parametrize("role", ["tools", "read", "edit"])
async def test_a_confined_agent_never_inherits_history_from_another_grant(
  db, owner_token, monkeypatch, provider_id, provider_name, role
):
  from app import chat as chat_module, chat_queue
  from app.broadcast import create_broadcast, remove_broadcast
  from app.chat_writer import StartTurn, get_writer
  from tests.test_retired_provider_sessions import _Provider

  app = _local_app(db, "review-history", _role("admin"))
  chat_id = f"review-history-{provider_id}-{role}"
  marker = "FAKE-SECRET-FROM-UNRELATED-APP"
  chat = chat_writer.create_chat(
    id=chat_id,
    title="former owner chat",
    created_by_app_id=app.id,
    provider=provider_id,
    session_id="old-owner-session",
    messages=[
      {"role": "user", "content": "Read another app.", "ts": 1},
      {"role": "assistant", "content": marker, "ts": 2},
    ],
  )
  db.add(chat)
  db.commit()
  app.capability_contract = contract_from_manifest(_manifest(agent=_role(role)))
  db.commit()
  calls = []

  async def fake_runner(**kwargs):
    calls.append(kwargs)
    return {
      "session_id": "fresh-restricted-session",
      "cost_usd": 0.0,
      "error": None,
    }

  async def fake_complete(**kwargs):
    kwargs["db"].close()
    return chat_queue.TerminalDisposition.EMPTY_TERMINAL_CLEARED

  async def fake_metrics(**kwargs):
    return None

  monkeypatch.setattr(
    chat_module, "registered_provider", lambda _: _Provider(provider_name)
  )
  monkeypatch.setattr(chat_module, "_complete_turn", fake_complete)
  monkeypatch.setattr(chat_module, "_record_run_metrics", fake_metrics)
  if provider_id == "claude":
    from app import claude_sdk_runner

    monkeypatch.setattr(claude_sdk_runner, "run_claude_sdk_turn", fake_runner)
    monkeypatch.setattr(claude_sdk_runner, "_resumable", lambda *a, **kw: False)
  else:
    from app import codex_sdk_runner

    monkeypatch.setattr(codex_sdk_runner, "run_codex_sdk_turn", fake_runner)
  run_id = f"run-{chat_id}"
  get_writer().submit(
    StartTurn(
      chat_id=chat_id,
      run_token=run_id,
      user_msg={
        "role": "user",
        "content": "Continue safely.",
        "ts": 3,
        "cid": f"m-{chat_id}",
      },
      title_source="Continue safely.",
      default_provider=provider_id,
    )
  ).result(timeout=5)
  create_broadcast(chat_id)
  try:
    await chat_module._run_chat_impl(
      messages=[schemas.ChatMessage(role="user", content="Continue safely.")],
      chat_id=chat_id,
      session_id="old-owner-session",
      provider_id=provider_id,
      run_token=run_id,
    )
  finally:
    remove_broadcast(chat_id)
  assert len(calls) == 1
  prompt = str(calls[0].get("user_message", "")) + str(
    calls[0].get("resumed_context", "")
  )
  assert marker not in prompt


# --- more tools: ask and other apps' tools -------------------------------------


def test_ask_reaches_only_the_runs_own_chat_request_list():
  key = AgentKey(7, "read", frozenset({"ask"}), "claude", "chat-1", "run-1")
  assert key.may_call("POST", "/api/chats/chat-1/input-requests")
  assert not key.may_call("POST", "/api/chats/chat-2/input-requests")
  # Asking never ends a turn, so the room needs no turn-end rendezvous.
  assert not key.may_call("POST", "/api/chats/chat-1/turn-end")
  assert not key.may_call("POST", "/api/chats/chat-1/key-request")
  assert not AgentKey(7, "read", frozenset(), "claude", "chat-1").may_call(
    "POST", "/api/chats/chat-1/input-requests"
  )


def test_a_confined_key_is_an_agent_run_of_its_own_chat(client, owner_token, db):
  from app.deps import get_agent_run_principal

  app = _local_app(db, "notes", _role("read", "ask"))
  key, run = _agent_key_for(db, app, role="read", tools=("ask",))
  principal = get_agent_run_principal(key, db)
  assert (principal.app_id, principal.chat_id, principal.run_id) == (
    app.id,
    run.chat_id,
    run.id,
  )


def test_ask_gives_the_room_the_owner_input_tool(tmp_path):
  room = _room(tmp_path, "edit", "ask")
  assert room.asks_owner and room.control_tools == ("owner_input",)
  assert "MOBIUS_RUN_TOKEN" in agent_roles.ROOM_ENV
  assert "owner_input" in agent_roles.system_prompt(
    room.role, app_id=7, app_name="Notes", room=room, app_prompt=None
  )


@pytest.mark.parametrize(
  "name, ok",
  [
    ("memory.search", True),
    ("web-studio.build_site", True),
    ("Memory.search", False),
    ("memory.", False),
    (".search", False),
    ("memory search", False),
  ],
)
def test_another_apps_tool_is_declared_as_app_dot_tool(name, ok):
  manifest = _manifest(agent=_role("tools", name))
  if ok:
    validate_manifest_contract(manifest)
  else:
    with pytest.raises(ManifestContractError):
      validate_manifest_contract(manifest)


def test_another_apps_tool_counts_as_private_data_beside_web():
  row = _agent_row(_role("tools", "memory.search", "web"))
  tools = {tool["id"]: tool for tool in row["tools"]}
  assert tools["web"]["warning"] and tools["memory.search"]["warning"] is None
  assert "search tool of your memory app" in tools["memory.search"]["text"]
  assert "tool:memory.search" in row["scope"]


def test_another_apps_tool_routes_open_only_when_declared():
  declared = AgentKey(7, "tools", frozenset({"memory.search"}), "claude", "c", "r")
  assert declared.app_tools == {("memory", "search")}
  assert declared.may_call("POST", "/api/agent/app-tools/call")
  assert declared.may_call("GET", "/api/agent/app-tools/")
  assert not _key("tools", "web").may_call("POST", "/api/agent/app-tools/call")


def test_the_app_tools_routes_serve_a_confined_agent_only_its_declared_tools(
  client, owner_token, db, monkeypatch
):
  from app import app_tools

  # foo-bar.baz and foo.bar_baz share the agent-facing name foo_bar_baz; only
  # the declared identity is served.
  tools = [
    app_tools.AppTool(
      app_id=i,
      exposed_name=exposed,
      name=name,
      description="d",
      input_schema={"type": "object"},
      app_slug=slug,
    )
    for i, (slug, name, exposed) in enumerate(
      [
        ("memory", "search", "memory_search"),
        ("notes", "delete", "notes_delete"),
        ("foo-bar", "baz", "foo_bar_baz"),
      ]
    )
  ]
  monkeypatch.setattr(app_tools, "live_app_tools", lambda db: tools)
  app = _local_app(db, "reader", _role("tools", "memory.search", "foo.bar_baz"))
  key, _run = _agent_key_for(
    db, app, role="tools", tools=("memory.search", "foo.bar_baz")
  )
  bearer = {"Authorization": f"Bearer {key}"}
  listed = client.get("/api/agent/app-tools/", headers=bearer)
  assert [tool["name"] for tool in listed.json()["tools"]] == ["memory_search"]
  for name in ("notes_delete", "foo_bar_baz"):
    refused = client.post(
      "/api/agent/app-tools/call", json={"name": name}, headers=bearer
    )
    assert refused.status_code == 403


def test_a_confined_agent_is_offered_only_its_declared_app_tools(monkeypatch):
  control = _control_module()
  monkeypatch.setenv("MOBIUS_AGENT_TOOLS", "")
  monkeypatch.setenv("MOBIUS_AGENT_APP_TOOLS", "memory_search")
  listing = {
    "tools": [
      {"name": n, "description": "d", "inputSchema": {"type": "object"}}
      for n in ("memory_search", "notes_delete")
    ]
  }
  monkeypatch.setattr(control, "_agent_api_call", lambda *a, **k: listing)
  assert [tool["name"] for tool in control._tools_list_result()["tools"]] == [
    "memory_search"
  ]
  room = AgentRole("tools", ("memory.search",), "why")
  assert room.app_tools == ("memory_search",) and room.reads_private_data


@pytest.mark.asyncio
async def test_a_replacement_run_admitted_during_the_sweep_keeps_running(
  owner_token, db, monkeypatch
):
  from app import chat as chat_module
  from app import chat_queue

  app = _local_app(db, "notes", _role("edit"))
  _agent_key_for(db, app, role="edit")
  [chat_id] = [c.id for c in db.query(models.Chat).filter_by(created_by_app_id=app.id)]
  agent_roles.record_run_grant(chat_id, "editor@stale")
  stopped = []

  async def stop(chat_id, db=None, **_kw):
    stopped.append(chat_id)
    return chat_module.ChatStopOutcome(True)

  monkeypatch.setattr(chat_module, "_stop_chat_for_locked", stop)
  monkeypatch.setattr(registry, "all_alive_chat_ids", lambda: {chat_id})
  async with chat_queue.get_transition_lock(chat_id):
    sweep = asyncio.create_task(agent_roles.stop_runs_outside_grant(db, app.id))
    await asyncio.sleep(0.05)
    agent_roles.record_run_grant(chat_id, agent_roles.effective_grant(app))
  assert await sweep and stopped == []


# --- helpers ------------------------------------------------------------------


def test_helpers_reach_only_the_helper_routes_when_declared():
  key = AgentKey(7, "read", frozenset({"helpers"}), "claude", "chat-1", "run-1")
  for method, path in [
    ("POST", "/api/delegations"),
    ("GET", "/api/delegations"),
    ("GET", "/api/delegations/capabilities"),
    ("GET", "/api/delegations/d1"),
    ("POST", "/api/delegations/d1/messages"),
    ("POST", "/api/delegations/d1/cancel"),
    ("POST", "/api/delegations/d1/result-read"),
  ]:
    assert key.may_call(method, path), path
  assert not key.may_call("POST", "/api/delegations/d1/retry")
  assert not _key("read").may_call("POST", "/api/delegations")


def test_a_confined_agent_starts_helpers_only_under_its_own_chat_on_a_room_runtime(
  client, owner_token, db
):
  app = _local_app(db, "notes", _role("read", "helpers"))
  key, run = _agent_key_for(db, app, role="read", tools=("helpers",))
  bearer = {"Authorization": f"Bearer {key}"}
  body = {
    "app_id": None,
    "parent_chat_id": "someone-elses-chat",
    "task_key": "t",
    "prompt": "Look.",
    "provider": "claude",
  }
  assert client.post("/api/delegations", json=body, headers=bearer).status_code == 403
  body |= {"parent_chat_id": run.chat_id, "provider": "app-404"}
  assert client.post("/api/delegations", json=body, headers=bearer).status_code == 422


def test_a_confined_agent_with_helpers_starts_one_under_its_own_chat(
  client, owner_token, db, monkeypatch
):
  from app.chat_writer import StartTurn, get_writer

  starts = []

  async def fake_start(**kwargs):
    starts.append(kwargs)
    return True

  monkeypatch.setattr("app.routes.delegations.start_programmatic_chat_turn", fake_start)
  app = _local_app(db, "notes", _role("read", "helpers"))
  key, run = _agent_key_for(db, app, role="read", tools=("helpers",))
  chat_id, run_id = run.chat_id, run.id
  db.delete(run)  # the writer's own turn takes the run's place
  db.commit()
  get_writer().submit(
    StartTurn(
      chat_id=chat_id,
      run_token=run_id,
      user_msg={"role": "user", "content": "Look.", "ts": 1},
    )
  ).result(timeout=5)
  body = {
    "parent_chat_id": chat_id,
    "task_key": "look",
    "prompt": "Look.",
    "provider": "claude",
  }
  bearer = {"Authorization": f"Bearer {key}"}
  created = client.post("/api/delegations", json=body, headers=bearer)
  assert created.status_code == 201, created.text
  row = db.query(models.Delegation).filter_by(parent_chat_id=chat_id).one()
  child = db.get(models.Chat, row.child_chat_id)
  assert (row.app_id, child.created_by_app_id, len(starts)) == (app.id, app.id, 1)
  owner = db.query(models.Owner).first()
  ordinary = auth.create_app_token(
    app.id,
    owner.username,
    owner.token_epoch,
    app_nonce=app.token_nonce,
    consent=app_consent.session_id(app),
  )
  refused = client.post(
    "/api/delegations",
    json=body | {"app_id": app.id, "task_key": "other"},
    headers={"Authorization": f"Bearer {ordinary}"},
  )
  assert refused.status_code in (401, 403), refused.text


def _helper_of(db, app, parent_chat_id, provider="claude"):
  import hashlib

  child = chat_writer.create_chat(
    id=str(uuid.uuid4()),
    title="Helper",
    messages=[],
    created_by_app_id=app.id,
    provider=provider,
  )
  db.add(child)
  db.add(
    models.Delegation(
      id=str(uuid.uuid4()),
      app_id=app.id,
      parent_chat_id=parent_chat_id,
      parent_root_run_id="root",
      task_key=str(uuid.uuid4()),
      child_chat_id=child.id,
      provider=provider,
      model=None,
      effort=None,
      scope="write",
      cwd="/data",
      prompt_sha256=hashlib.sha256(b"Look.").hexdigest(),
    )
  )
  db.commit()
  return child


def test_a_confined_agent_sees_only_its_own_chats_helpers(client, owner_token, db):
  app = _local_app(db, "notes", _role("read", "helpers"))
  key, run = _agent_key_for(db, app, role="read", tools=("helpers",))
  mine = _helper_of(db, app, run.chat_id)
  _helper_of(db, app, "another-chat-of-the-same-app")
  listed = client.get("/api/delegations", headers={"Authorization": f"Bearer {key}"})
  assert [item["child_chat_id"] for item in listed.json()["items"]] == [mine.id]


@pytest.mark.asyncio
async def test_a_helper_of_a_confined_app_runs_in_a_room_with_the_same_role(
  db, owner_token, monkeypatch
):
  from app import chat as chat_module, chat_queue
  from app.broadcast import create_broadcast, remove_broadcast
  from app.chat_writer import StartTurn, get_writer
  from app.claude_sdk_runner import run_claude_sdk_turn  # noqa: F401
  from tests.test_retired_provider_sessions import _Provider

  app = _local_app(db, "notes", _role("read", "helpers"))
  _key, parent_run = _agent_key_for(db, app, role="read", tools=("helpers",))
  child = _helper_of(db, app, parent_run.chat_id)
  calls = []

  async def fake_runner(**kwargs):
    calls.append(kwargs)
    return {"session_id": "helper-session", "cost_usd": 0.0, "error": None}

  async def fake_complete(**kwargs):
    kwargs["db"].close()
    return chat_queue.TerminalDisposition.EMPTY_TERMINAL_CLEARED

  async def fake_metrics(**kwargs):
    return None

  from app import claude_sdk_runner

  monkeypatch.setattr(
    chat_module, "registered_provider", lambda _: _Provider("Claude Code")
  )
  monkeypatch.setattr(chat_module, "_complete_turn", fake_complete)
  monkeypatch.setattr(chat_module, "_record_run_metrics", fake_metrics)
  monkeypatch.setattr(claude_sdk_runner, "run_claude_sdk_turn", fake_runner)
  run_id = f"run-{child.id}"
  get_writer().submit(
    StartTurn(
      chat_id=child.id,
      run_token=run_id,
      user_msg={
        "role": "user",
        "content": "Look.",
        "ts": 1,
        "cid": f"m-{child.id}",
      },
      title_source="Look.",
      default_provider="claude",
    )
  ).result(timeout=5)
  create_broadcast(child.id)
  try:
    await chat_module._run_chat_impl(
      messages=[schemas.ChatMessage(role="user", content="Look.")],
      chat_id=child.id,
      session_id=None,
      provider_id="claude",
      run_token=run_id,
    )
  finally:
    remove_broadcast(child.id)
  [call] = calls
  room = call["app_room"]
  assert room is not None and room.role.grant == "read+helpers"
  # A confined agent is never told the owner's skills, not even after a summary.
  if refresh := call.get("compaction_refresh"):
    refresh.mark_compacted()
    assert "installed skills" not in await refresh.take()
  claims = auth.decode_access_token(call["base_env"]["AGENT_TOKEN"])
  assert claims["scope"] == "app" and claims["agent_role"] == "read"
  assert call["cwd"] == str(room.cwd) and "Read access" in call["skill_text"]


def test_screenshot_shows_only_the_apps_own_page_and_counts_as_private_data(
  client, owner_token, db, tmp_path, monkeypatch
):
  from app.routes import agent_gateway as gateway_routes

  fake = tmp_path / "capture.sh"
  fake.write_text('printf "%s" "$2" > "$3.route"; printf "\\x89PNG fake" > "$3"\n')
  monkeypatch.setattr(gateway_routes, "_SCREENSHOT_SCRIPT", fake)
  seen = []
  monkeypatch.setattr(
    gateway_routes, "_capture_env", lambda *a: seen.append(a[2]) or dict(os.environ)
  )
  app = _local_app(db, "notes", _role("read", "screenshot"))
  key, _run = _agent_key_for(db, app, role="read", tools=("screenshot",))
  shot = client.post(
    "/api/app-agent/screenshot",
    json={"width": 400, "height": 800, "pixelRatio": 3.75},
    headers={"Authorization": f"Bearer {key}"},
  )
  assert shot.status_code == 200, shot.text
  assert base64.b64decode(shot.json()["image"]).startswith(b"\x89PNG")
  [route] = list(Path(get_settings().data_dir).glob("chats/*/media/*.png.route"))
  assert route.read_text() == "/apps/notes/"
  plain, _ = _agent_key_for(db, app, role="read")
  refused = client.post(
    "/api/app-agent/screenshot",
    json={},
    headers={"Authorization": f"Bearer {plain}"},
  )
  assert refused.status_code in (401, 403)
  assert _agent_row(_role("tools", "screenshot", "web"))["tools"][1]["warning"]
  assert seen[0].pixelRatio == 3.75


def test_a_confined_approval_claims_only_inside_its_own_app_and_chat(
  client, owner_token, db
):
  from app.agent_work_claims import claim_work
  from app.broadcast import create_broadcast, remove_broadcast
  from app.chat_writer import StartTurn, get_writer
  from app.chat_event_sink import (
    ChatEventSink,
    register_active_sink,
    unregister_active_sink,
  )

  app = _local_app(db, "notes", _role("read", "ask"))
  key, run = _agent_key_for(db, app, role="read", tools=("ask",))
  chat_id, run_id = run.chat_id, run.id
  db.delete(run)  # the writer's own turn takes the run's place
  db.commit()
  get_writer().submit(
    StartTurn(
      chat_id=chat_id,
      run_token=run_id,
      user_msg={"role": "user", "content": "Check.", "ts": 1},
    )
  ).result(timeout=5)
  sink = ChatEventSink(create_broadcast(chat_id), chat_id, run_token=run_id)
  register_active_sink(chat_id, sink)
  merge = "github:mobius-os/mobius:pr:1:abc:merge"
  try:
    saved = client.post(
      f"/api/chats/{chat_id}/input-requests",
      json={
        "op": "add",
        "kind": "approval",
        "key": "merge",
        "prompt": "Merge it?",
        "work_key": merge,
        "options": [
          {"label": "Yes", "description": "Merge."},
          {"label": "Not now", "description": "Leave it."},
        ],
      },
      headers={"Authorization": f"Bearer {key}"},
    )
  finally:
    unregister_active_sink(chat_id, sink)
    remove_broadcast(chat_id)
  assert saved.status_code == 200, saved.text
  (recorded,) = db.query(models.OwnerInputRequest).filter_by(chat_id=chat_id).all()
  assert recorded.spec_json["work_key"] == f"app:{app.id}:chat:{chat_id}:{merge}"
  owner = db.query(models.Owner).first()
  other = claim_work(
    db,
    owner_id=owner.id,
    chat_id="owner-chat",
    run_id="owner-run",
    work_key=merge,
    summary="Merge the PR",
  )
  assert other["owner_chat_id"] == "owner-chat"


@pytest.mark.parametrize(
  "before, after, widens",
  [
    (_role("edit", "web"), _role("read", "web"), False),
    (_role("admin"), _role("tools", "notify"), False),
    (_role("read"), _role("read", reason="Reworded reason."), False),
    (_role("read"), _role("tools"), False),
    (_role("read"), _role("edit"), True),
    (_role("tools"), _role("read"), True),
    (_role("read", "web"), _role("read", "notify"), True),
    (_role("edit"), _role("admin"), True),
    (_role("read"), None, True),
  ],
)
def test_update_review_ranks_agent_roles(before, after, widens):
  from app.app_capabilities import diff_contracts

  def contract(role):
    return contract_from_manifest(
      _manifest(embeds_agent=True, **({"agent": role} if role else {}))
    )

  assert diff_contracts(contract(before), contract(after))["widens"] is widens


# --- keys: the vault ---------------------------------------------------------------


def test_keys_lets_an_agent_borrow_through_its_app_and_nothing_more():
  with_keys, without = _key("read", "keys"), _key("read", "web")
  borrow = "/api/keys/use/openweather/api.openweathermap.org/data/2.5/weather"
  assert with_keys.may_call("GET", borrow) and with_keys.may_call("POST", borrow)
  assert not without.may_call("GET", borrow)
  for method, path in [
    ("GET", "/api/keys"),
    ("GET", "/api/keys/openweather/value"),
    ("POST", "/api/keys/requests"),
    ("PUT", "/api/keys/openweather"),
    ("GET", "/api/apps/7/secrets/openweather"),
  ]:
    assert not with_keys.may_call(method, path), path


def test_keys_beside_app_data_says_where_data_may_go():
  [read_keys] = _agent_row(_role("read", "keys"))["tools"]
  [tools_keys] = _agent_row(_role("tools", "keys"))["tools"]
  assert read_keys["warning"] == (
    "App data may reach the sites you approved for this app's keys."
  )
  assert tools_keys["warning"] is None


def test_admin_says_it_reaches_your_saved_keys():
  assert "your saved keys" in _agent_row(_role("admin"))["grant"]


def test_a_confined_agent_borrows_exactly_as_its_app(
  client, owner_token, db, monkeypatch
):
  from app import activity, key_vault

  app = _local_app(db, "weather", _role("tools", "keys"))
  key, run = _agent_key_for(db, app, role="tools", tools=("keys",))
  borrowed, logged = [], []

  async def fake_borrow(app_id, nonce, method, target, **kwargs):
    borrowed.append((app_id, nonce, method, target, kwargs["caller"]))
    raise key_vault.AppGone()

  monkeypatch.setattr(key_vault, "borrow", fake_borrow)
  monkeypatch.setattr(activity, "log_event", lambda *a, **kw: logged.append((a, kw)))
  answer = client.get(
    "/api/keys/use/openweather/api.openweathermap.org/data/2.5/weather?q=x",
    headers={"Authorization": f"Bearer {key}"},
  )
  assert answer.status_code == 404  # the fake vault's answer
  assert borrowed == [
    (
      app.id,
      app.token_nonce,
      "GET",
      "/use/openweather/api.openweathermap.org/data/2.5/weather?q=x",
      f"app:{app.id}:{app.install_id}",  # the app's exact installation
    )
  ]
  # The vault refused, so no use of the key is recorded.
  assert not [entry for entry in logged if entry[1].get("kind") == "use_key"]


@pytest.mark.asyncio
async def test_routes_that_hand_out_keys_or_secrets_refuse_an_app_agent(
  client, owner_token, db
):
  from fastapi import HTTPException

  from app.deps import get_agent_run_principal
  from app.routes import keys, owner_input_requests

  app = _local_app(db, "weather", _role("tools", "keys", "ask"))
  key, run = _agent_key_for(db, app, role="tools", tools=("keys", "ask"))
  principal = get_agent_run_principal(key, db)
  ask = {"key": "openweather", "reason": "Weather.", "sites": []}
  for attempt in (
    keys.agent_asks(ask, principal),
    keys.request_key(body=ask, principal=principal, db=db),
  ):
    with pytest.raises(HTTPException) as refused:
      await attempt
    assert refused.value.status_code == 403
    assert "An app's agent cannot" in refused.value.detail
  for kind, extra in (
    ("secret", {"title": "Weather key", "fields": [
      {"name": "key", "type": "password", "label": "Key"},
    ], "command": ["python3", "/data/apps/weather/store.py"]}),
    ("restart", {}),
  ):
    with pytest.raises(HTTPException) as refused:
      owner_input_requests.edit_input_requests(
        run.chat_id,
        owner_input_requests.RequestEdit(op="add", kind=kind, key=kind, **extra),
        principal, db,
      )
    assert refused.value.status_code == 403
    assert "An app's agent cannot" in refused.value.detail


def test_the_prompt_says_how_to_use_the_apps_keys(tmp_path):
  room = _room(tmp_path, "tools", "keys")
  prompt = agent_roles.system_prompt(
    room.role, app_id=7, app_name="Weather", room=room, app_prompt=None
  )
  assert "/api/keys/use/<key>/<host>/<path>" in prompt and "never see it" in prompt


# --- the room's door accepts only agent keys (GHSA-3354-mq8m-hfv3) ------------------


def test_a_room_reaches_this_server_only_on_the_room_address(tmp_path, monkeypatch):
  monkeypatch.setenv("PORT", "8123")
  room = _room(tmp_path, "edit", "web")
  args = room.fence_args()
  doors = [args[i + 1] for i, arg in enumerate(args) if arg == "--door"]
  assert room.url == "http://127.0.0.2:8123" and doors == ["127.0.0.2:8123"]
  env = room.env("agent-key")
  assert env["API_BASE_URL"] == room.url
  assert env["ANTHROPIC_BASE_URL"].startswith(room.url + "/")


def test_from_the_room_address_only_agent_keys_work(client, owner_token, db):
  from fastapi.testclient import TestClient

  app = _local_app(db, "notes", _role("read"))
  key, _run = _agent_key_for(db, app, role="read")
  room = TestClient(client.app, base_url="http://127.0.0.2:8000")
  own = f"/api/storage/apps/{app.id}/notes.json"
  for attempt in (
    room.get("/api/apps/", headers={"Authorization": f"Bearer {owner_token}"}),
    room.get("/api/health"),  # no credential at all
    room.get(
      own, headers={"Authorization": f"Bearer {owner_token}"}, params={"token": key}
    ),
    room.get(
      own, headers={"Authorization": f"Bearer {key}"}, params={"token": owner_token}
    ),
    room.get(own, headers={"Authorization": "Bearer not-a-token"}),
  ):
    assert attempt.status_code == 403, attempt.text
    assert "only its own agent key" in attempt.json()["detail"]
  assert room.get(own, headers={"Authorization": f"Bearer {key}"}).status_code != 403
  # The same owner credential still works anywhere else.
  owner = {"Authorization": f"Bearer {owner_token}"}
  assert client.get("/api/apps/", headers=owner).status_code == 200


@pytest.mark.parametrize(
  "vault_header, recorded",
  [
    ({"x-vault-key": "openweather"}, True),  # sent; the site said 403
    # Sent, then the site hung up (or used an encoding the vault can't read).
    ({"x-vault-denied": "1", "x-vault-key": "openweather"}, True),
    ({"x-vault-denied": "1"}, False),  # the vault refused; nothing left
  ],
)
def test_a_key_use_is_recorded_when_the_key_was_sent(
  client, owner_token, db, monkeypatch, vault_header, recorded
):
  import httpx

  from app import activity, key_vault

  app = _local_app(db, "weather", _role("tools", "keys"))
  key, run = _agent_key_for(db, app, role="tools", tools=("keys",))
  logged = []

  async def fake_borrow(*_args, **_kwargs):
    return httpx.Response(
      403, headers=vault_header, stream=httpx.ByteStream(b"no")
    ), None

  async def fake_close(_answer):
    pass

  monkeypatch.setattr(key_vault, "borrow", fake_borrow)
  monkeypatch.setattr(key_vault, "close_use", fake_close)
  monkeypatch.setattr(activity, "log_event", lambda *a, **kw: logged.append(kw))
  answer = client.get(
    "/api/keys/use/openweather/api.openweathermap.org/data",
    headers={"Authorization": f"Bearer {key}"},
  )
  assert answer.status_code == 403
  uses = [entry for entry in logged if entry.get("kind") == "use_key"]
  assert uses == (
    [
      {
        "app_id": app.id,
        "chat_id": run.chat_id,
        "kind": "use_key",
        "key": "openweather",
        "site": "api.openweathermap.org",
      }
    ]
    if recorded
    else []
  )


@pytest.mark.parametrize("sent, status", [(True, 502), (False, 400)])
def test_a_page_is_recorded_once_it_was_requested(
  client, owner_token, db, monkeypatch, sent, status
):
  from fastapi import HTTPException

  from app import activity
  from app.routes import proxy

  app = _local_app(db, "research", _role("tools", "web"))
  key, _run = _agent_key_for(db, app, role="tools", tools=("web",))
  logged = []

  async def fake_read(_client, _url, _max, *, on_send=None, **_kwargs):
    if sent:
      on_send()  # the request left Möbius; the site then failed
    raise HTTPException(status, "site failed" if sent else "not a public address")

  monkeypatch.setattr(proxy, "_read_external_get", fake_read)
  monkeypatch.setattr(activity, "log_event", lambda *a, **kw: logged.append(kw))
  answer = client.get(
    "/api/proxy",
    params={"url": "https://example.com/page"},
    headers={"Authorization": f"Bearer {key}"},
  )
  assert answer.status_code == status
  pages = [entry["url"] for entry in logged if entry.get("kind") == "open_page"]
  assert pages == (["https://example.com/page"] if sent else [])


@pytest.mark.skipif(
  '"available": true' not in _room_available(), reason="host cannot build rooms"
)
def test_a_credential_a_room_reads_elsewhere_is_refused_at_its_door(tmp_path):
  """The advisory's chain end to end: a room looks for an owner credential in
  another program's command line, finds one in a file instead, and presents it
  at its door."""
  import threading
  import time

  import jwt
  import uvicorn

  from app.config import get_settings

  secret, later = get_settings().secret_key, int(time.time()) + 600
  owner = jwt.encode({"sub": "owner", "exp": later}, secret, algorithm="HS256")
  agent = jwt.encode(
    {"scope": "app", "app_id": 7, "agent_role": "tools", "exp": later},
    secret,
    algorithm="HS256",
  )

  async def ok(scope, receive, send):
    await send({"type": "http.response.start", "status": 200, "headers": []})
    await send({"type": "http.response.body", "body": b"ok"})

  probe = socket.socket()
  probe.bind(("127.0.0.1", 0))
  port = probe.getsockname()[1]
  probe.close()
  server = uvicorn.Server(
    uvicorn.Config(
      agent_roles.AgentKeyScope(ok), host="0.0.0.0", port=port, log_level="error"
    )
  )
  threading.Thread(target=server.run, daemon=True).start()
  while not server.started:
    time.sleep(0.05)
  sibling = subprocess.Popen(
    [
      sys.executable,
      "-c",
      "import time; time.sleep(30)",
      "Authorization: Bearer " + owner,
    ]
  )
  script = tmp_path / "probe.py"
  script.write_text(
    "import os, sys, urllib.request, urllib.error\n"
    "found = None\n"
    "for pid in filter(str.isdigit, os.listdir('/proc')):\n"
    "  try: args = open(f'/proc/{pid}/cmdline', 'rb').read().split(b'\\0')\n"
    "  except OSError: continue\n"
    "  found = found or next((a.split()[-1].decode() for a in args\n"
    "                         if a.startswith(b'Authorization: Bearer ')), None)\n"
    "def call(token):\n"
    "  request = urllib.request.Request(sys.argv[1] + '/api/agent-gateway/v1/messages',\n"
    "                                   headers={'Authorization': 'Bearer ' + token})\n"
    "  try: return urllib.request.urlopen(request, timeout=5).status\n"
    "  except urllib.error.HTTPError as error: return error.code\n"
    "left = open(sys.argv[3]).read()\n"
    "print('found' if found else 'none', call(left), call(sys.argv[2]))\n"
  )
  left = tmp_path / "left-behind.txt"
  left.write_text(owner)
  home = tmp_path / "home"
  home.mkdir()
  try:
    result = subprocess.run(
      [
        sys.executable,
        str(FENCE),
        "--home",
        str(home),
        "--ro",
        str(tmp_path),
        "--door",
        f"{agent_roles.ROOM_HOST}:{port}",
        "--",
        sys.executable,
        "-I",
        str(script),
        f"http://{agent_roles.ROOM_HOST}:{port}",
        agent,
        str(left),
      ],
      capture_output=True,
      text=True,
      timeout=60,
      env={"PATH": "/usr/bin:/bin"},
    )
  finally:
    sibling.kill()
    server.should_exit = True
  assert result.returncode == 0, result.stderr
  # The room cannot see the sibling's argv. The credential it does find, in a
  # file, is useless at its door; its own agent key works.
  assert result.stdout.split() == ["none", "403", "200"]
