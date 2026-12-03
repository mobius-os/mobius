"""One app chat may run with less reach than its app.

A Slack bridge with full access gives a colleague's thread only web and one
other app's tool: the chat's access is fixed when the app starts it, every
run (and helper) of that chat is confined to it, and an app can never use it
to reach more than the owner accepted for the app.
"""

import uuid
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from app import agent_roles, app_consent, auth, chat_writer, models
from app.agent_roles import AgentKey, AgentRole, chat_access_role
from app.app_capabilities import contract_from_manifest
from tests.test_app_chat_scope_identity import _accept_first_turns, _make_app, _start


def _contract(scope, *tools):
  declared = {"scope": scope, "reason": "Answers Slack requests."}
  if scope != "admin":
    declared["allow_tools"] = list(tools)
  return contract_from_manifest({
    "id": "bridge", "name": "Bridge", "description": "d", "version": "1.0.0",
    "entry": "index.jsx", "agent": declared,
  })


class _App:
  def __init__(self, contract):
    self.capability_contract = contract


LIMITED = {"scope": "tools", "allow_tools": ["review-bot.queue_review", "web"]}


def test_a_full_access_apps_chat_runs_confined_to_its_own_access():
  role = chat_access_role(_App(_contract("admin")), LIMITED)
  assert role is not None and role.grant == "tools+review-bot.queue_review+web"


def test_an_app_without_chat_access_keeps_its_own_role():
  assert chat_access_role(_App(_contract("admin")), None) is None
  assert chat_access_role(_App(_contract("read", "web")), None).grant == "read+web"


def test_a_chat_never_reaches_beyond_its_apps_current_role():
  # Stored when the app reached more; the app has since been narrowed.
  role = chat_access_role(
    _App(_contract("read", "web")), {"scope": "edit", "allow_tools": ["web", "notify"]}
  )
  assert role.grant == "read+web"


@pytest.mark.parametrize("stored", [{"scope": "admin"}, {"scope": "x"}, "edit"])
def test_unreadable_chat_access_never_gains_reach(stored):
  role = chat_access_role(_App(_contract("admin")), stored)
  assert role is not None and role.grant == "tools"


def _chat(db, app_id):
  db.expire_all()
  return db.query(models.Chat).filter(models.Chat.created_by_app_id == app_id).one()


def test_an_app_starts_a_chat_with_narrower_access(client, owner_token, db, monkeypatch):
  app_id, token = _make_app(client, owner_token, "slack-full")
  _accept_first_turns(monkeypatch)
  started = _start(client, token, "slack:T1:C1:1.0", agent_access=LIMITED)
  assert started.status_code == 200, started.text
  assert _chat(db, app_id).agent_access == {
    "scope": "tools", "allow_tools": ["review-bot.queue_review", "web"],
  }


def test_an_app_cannot_start_a_chat_reaching_more_than_it_may(
  client, owner_token, db, monkeypatch
):
  app_id, token = _make_app(client, owner_token, "slack-read")
  app = db.get(models.App, app_id)
  app.capability_contract = {**(app.capability_contract or {}), **_contract("read", "web")}
  db.commit()
  _accept_first_turns(monkeypatch)
  refused = _start(client, token, "slack:T1:C1:2.0",
                   agent_access={"scope": "edit", "allow_tools": ["web"]})
  assert refused.status_code == 422
  assert "only narrow" in refused.json()["detail"]
  assert _start(client, token, "slack:T1:C1:2.0",
                agent_access={"scope": "admin"}).status_code == 422


def test_a_reused_scope_never_answers_with_different_access(
  client, owner_token, db, monkeypatch
):
  app_id, token = _make_app(client, owner_token, "slack-reuse")
  _accept_first_turns(monkeypatch)
  assert _start(client, token, "slack:T1:C1:3.0", agent_access=LIMITED).status_code == 200
  again = _start(client, token, "slack:T1:C1:3.0", agent_access=LIMITED)
  assert again.status_code == 200 and again.json()["outcome"] == "reused"
  wider = _start(client, token, "slack:T1:C1:3.0")
  assert wider.status_code == 409
  assert wider.json()["detail"]["code"] == "access_mismatch"


def test_a_scope_stays_usable_after_its_app_is_narrowed(
  client, owner_token, db, monkeypatch
):
  app_id, token = _make_app(client, owner_token, "slack-narrowed")
  _accept_first_turns(monkeypatch)
  stored = {"scope": "edit", "allow_tools": ["web"]}
  assert _start(client, token, "slack:T1:C1:5.0", agent_access=stored).status_code == 200
  app = db.get(models.App, app_id)
  app.capability_contract = {**(app.capability_contract or {}), **_contract("read", "web")}
  db.commit()
  # The same access still reuses the chat; every run is intersected with the
  # app's current (narrower) role anyway.
  again = _start(client, token, "slack:T1:C1:5.0", agent_access=stored)
  assert again.status_code == 200, again.text
  assert again.json()["outcome"] == "reused"
  other = _start(client, token, "slack:T1:C1:5.0",
                 agent_access={"scope": "tools", "allow_tools": ["web"]})
  assert other.status_code == 409
  assert other.json()["detail"]["code"] == "access_mismatch"


def _key_on_chat(db, app, chat, role, *tools):
  owner = db.query(models.Owner).first()
  run = models.ChatRun(id=str(uuid.uuid4()), root_run_id="r", chat_id=chat.id,
                       status="running", provider="claude")
  run.root_run_id = run.id
  db.add(run)
  db.commit()
  return auth.create_app_agent_token(
    app.id, owner.username, owner.token_epoch,
    app_nonce=app.token_nonce, consent=app_consent.session_id(app),
    chat_id=chat.id, run_id=run.id,
    grant=AgentKey.claims_for(AgentRole(role, tuple(tools), "why"), "claude"),
  )


def test_an_agent_key_must_match_its_chats_narrower_access(client, owner_token, db):
  app_id, _token = _make_app(client, owner_token, "slack-keys")
  app = db.get(models.App, app_id)
  chat = chat_writer.create_chat(
    id=str(uuid.uuid4()), title="Thread", messages=[], created_by_app_id=app_id,
    agent_access={"scope": "read", "allow_tools": []},
  )
  db.add(chat)
  db.commit()
  path = f"/api/storage/apps/{app_id}/notes.json"
  read_key = _key_on_chat(db, app, chat, "read")
  assert client.get(path, headers={"Authorization": f"Bearer {read_key}"}).status_code != 401
  edit_key = _key_on_chat(db, app, chat, "edit")
  wider = client.get(path, headers={"Authorization": f"Bearer {edit_key}"})
  assert wider.status_code == 401
  assert "access has changed" in wider.json()["detail"]


def test_a_helper_inherits_its_parent_chats_access(client, owner_token, db):
  from app.delegations import DelegationIntent, _parent_agent_access

  app_id, _token = _make_app(client, owner_token, "slack-helpers")
  parent = chat_writer.create_chat(
    id=str(uuid.uuid4()), title="Thread", messages=[], created_by_app_id=app_id,
    agent_access=LIMITED,
  )
  db.add(parent)
  db.commit()
  intent = DelegationIntent(
    app_id=app_id, parent_chat_id=parent.id, parent_root_run_id="r",
    task_key="look", prompt="Look.", provider="claude", model=None,
    effort=None, cwd="/data",
  )
  assert _parent_agent_access(db, intent) == LIMITED


def test_the_run_grant_names_the_chats_access(monkeypatch):
  app = _App(_contract("admin"))
  app.deleted_at = None
  monkeypatch.setattr(app_consent, "dormant", lambda _app: False)
  monkeypatch.setattr(app_consent, "session_id", lambda _app: "s")
  chat = type("Chat", (), {"agent_access": LIMITED})()
  assert agent_roles.effective_grant(app, chat) == "tools+review-bot.queue_review+web@s"
  assert agent_roles.effective_grant(app) == "admin@s"


@pytest.mark.asyncio
async def test_a_full_access_apps_narrowed_chat_runs_in_a_room(
  client, owner_token, db, monkeypatch
):
  from app import chat as chat_module, chat_queue, claude_sdk_runner, schemas
  from app.broadcast import create_broadcast, remove_broadcast
  from app.chat_writer import StartTurn, get_writer
  from tests.test_retired_provider_sessions import _Provider

  app_id, _token = _make_app(client, owner_token, "slack-room")
  chat = chat_writer.create_chat(
    id=str(uuid.uuid4()), title="Thread", messages=[], created_by_app_id=app_id,
    provider="claude", agent_access=LIMITED,
  )
  db.add(chat)
  db.commit()
  calls = []

  async def fake_runner(**kwargs):
    calls.append(kwargs)
    return {"session_id": "s", "cost_usd": 0.0, "error": None}

  async def fake_complete(**kwargs):
    kwargs["db"].close()
    return chat_queue.TerminalDisposition.EMPTY_TERMINAL_CLEARED

  async def fake_metrics(**kwargs):
    return None

  monkeypatch.setattr(chat_module, "registered_provider", lambda _: _Provider("Claude Code"))
  monkeypatch.setattr(chat_module, "_complete_turn", fake_complete)
  monkeypatch.setattr(chat_module, "_record_run_metrics", fake_metrics)
  monkeypatch.setattr(claude_sdk_runner, "run_claude_sdk_turn", fake_runner)
  run_id = f"run-{chat.id}"
  get_writer().submit(StartTurn(
    chat_id=chat.id, run_token=run_id,
    user_msg={"role": "user", "content": "Hi.", "ts": 1, "cid": f"m-{chat.id}"},
    title_source="Hi.", default_provider="claude",
  )).result(timeout=5)
  create_broadcast(chat.id)
  try:
    await chat_module._run_chat_impl(
      messages=[schemas.ChatMessage(role="user", content="Hi.")],
      chat_id=chat.id, session_id=None, provider_id="claude", run_token=run_id,
    )
  finally:
    remove_broadcast(chat.id)
  [call] = calls
  room = call["app_room"]
  assert room is not None and room.role.grant == "tools+review-bot.queue_review+web"
  claims = auth.decode_access_token(call["base_env"]["AGENT_TOKEN"])
  assert claims["scope"] == "app" and claims["agent_role"] == "tools"
  assert set(claims["agent_tools"]) == {"review-bot.queue_review", "web"}


def test_creating_an_app_chat_echoes_its_access_so_the_app_can_confirm_it(
  client, owner_token, db, monkeypatch
):
  app_id, token = _make_app(client, owner_token, "slack-confirm")
  bearer = {"Authorization": f"Bearer {token}"}
  created = client.post("/api/app-chats", json={
    "title": "Thread", "scope": "slack:T1:C1:4.0:limited", "agent_access": LIMITED,
  }, headers=bearer)
  assert created.status_code == 201, created.text
  assert created.json()["agent_access"] == LIMITED
  # The scoped start then binds that chat and keeps its access.
  _accept_first_turns(monkeypatch)
  started = _start(client, token, "slack:T1:C1:4.0:limited", agent_access=LIMITED)
  assert started.status_code == 200 and started.json()["chat_id"] == created.json()["id"]
  assert started.json()["agent_access"] == LIMITED


def test_a_scoped_start_echoes_its_chats_access(client, owner_token, db, monkeypatch):
  _app_id, token = _make_app(client, owner_token, "slack-start-echo")
  _accept_first_turns(monkeypatch)
  started = _start(client, token, "slack:T1:C1:6.0", agent_access=LIMITED)
  assert started.json()["outcome"] == "started"
  assert started.json()["agent_access"] == LIMITED
  reused = _start(client, token, "slack:T1:C1:6.0", agent_access=LIMITED)
  assert reused.json()["outcome"] == "reused"
  assert reused.json()["agent_access"] == LIMITED
  assert _start(client, token, "slack:T1:C1:7.0").json()["agent_access"] is None


def _outbox_room(tmp_path):
  from app import generated_files
  from app.agent_roles import Room

  data_dir = str(tmp_path / "data")
  outbox = generated_files.output_dir(data_dir, "c1", create=True)
  room = Room.for_run(
    AgentRole("tools", ("web",), "why"),
    chat_dir=generated_files.chat_folder(data_dir, "c1"),
    scratch=tmp_path / "scratch", storage_dir=tmp_path / "apps" / "7", outbox=outbox,
  )
  return data_dir, outbox, room


def test_a_room_may_write_only_its_own_chats_outbox(tmp_path):
  _data_dir, outbox, room = _outbox_room(tmp_path)
  args = room.fence_args()
  pairs = {(args[i], args[i + 1]) for i in range(len(args) - 1)}
  assert ("--rw", str(outbox)) in pairs
  assert ("--keep-env", "MOBIUS_GENERATED_DIR") in pairs
  writable = {value for flag, value in pairs if flag == "--rw"}
  assert writable == {str(outbox)}  # a Tools room has no app data


def test_a_room_may_read_only_its_own_chats_uploads(tmp_path):
  from app import upload_lifecycle

  data_dir, _outbox, room = _outbox_room(tmp_path)
  args = room.fence_args()
  pairs = {(args[i], args[i + 1]) for i in range(len(args) - 1)}
  with patch.object(upload_lifecycle, "get_settings", return_value=SimpleNamespace(data_dir=data_dir)):
    uploads = upload_lifecycle.upload_dir("c1")
  assert ("--ro", str(uploads)) in pairs and uploads.is_dir()
  assert ("--rw", str(uploads)) not in pairs


def test_a_confined_agent_is_told_where_its_chats_files_are(tmp_path):
  _data_dir, _outbox, room = _outbox_room(tmp_path)
  prompt = agent_roles.system_prompt(
    room.role, app_id=7, app_name="Bridge", room=room, app_prompt=None
  )
  assert f"Files attached to this chat's messages are in {room.uploads}" in prompt
  assert "read but not change" in prompt


def _rooms_available():
  import subprocess
  import sys

  return '"available": true' in subprocess.run(
    [sys.executable, str(agent_roles.FENCE_SCRIPT), "--check"],
    capture_output=True, text=True,
  ).stdout


@pytest.mark.skipif(not _rooms_available(), reason="host cannot build rooms")
def test_a_rooms_outbox_hands_over_its_files_and_never_a_file_outside(tmp_path):
  import os
  import subprocess
  import sys

  from app import generated_files

  data_dir, outbox, room = _outbox_room(tmp_path)
  victim = tmp_path / "owner-secret.txt"
  victim.write_text("FAKE-SECRET")
  probe = (
    "import os, sys\n"
    "out, victim = sys.argv[1:]\n"
    "def attempt(fn):\n"
    "  try:\n    fn(); return 'ok'\n  except OSError as exc:\n    return type(exc).__name__\n"
    "print(attempt(lambda: open(out + '/report.csv', 'w').write('a,b\\n')),\n"
    "      attempt(lambda: os.symlink(victim, out + '/leak.csv')),\n"
    "      attempt(lambda: os.link(victim, out + '/hard.csv')),\n"
    "      attempt(lambda: open(victim).read()))\n"
  )
  ran = subprocess.run(
    [*room.fence_args(), sys.executable, "-I", "-c", probe, str(outbox), str(victim)],
    capture_output=True, text=True, timeout=30,
  )
  assert ran.returncode == 0, ran.stderr
  wrote, symlinked, hardlinked, read = ran.stdout.split()
  assert wrote == "ok"
  assert "ok" not in (symlinked, hardlinked, read)
  # Even a link that got there some other way is never followed out.
  os.symlink(victim, outbox / "planted.csv")
  assert generated_files._inbox_names(data_dir, "c1") == ["report.csv"]
  assert generated_files._freeze_file(data_dir, "c1", "planted.csv") is None
  frozen = generated_files._freeze_file(data_dir, "c1", "report.csv")
  assert frozen is not None and frozen["size"] == 4


@pytest.mark.skipif(not _rooms_available(), reason="host cannot build rooms")
def test_a_room_reads_its_chats_uploads_but_cannot_change_them_or_see_another_chats(tmp_path):
  import subprocess
  import sys

  from app import generated_files

  data_dir, _outbox, room = _outbox_room(tmp_path)
  mine = generated_files.chat_folder(data_dir, "c1") / "uploads" / "shot.png"
  mine.write_bytes(b"PNG")
  theirs = generated_files.chat_folder(data_dir, "c2") / "uploads" / "other.png"
  theirs.parent.mkdir(parents=True)
  theirs.write_bytes(b"PNG")
  probe = (
    "import sys\n"
    "mine, theirs = sys.argv[1:]\n"
    "def attempt(fn):\n"
    "  try:\n    fn(); return 'ok'\n  except OSError as exc:\n    return type(exc).__name__\n"
    "print(attempt(lambda: open(mine, 'rb').read()),\n"
    "      attempt(lambda: open(mine, 'ab').write(b'x')),\n"
    "      attempt(lambda: open(mine + '.new', 'wb').write(b'x')),\n"
    "      attempt(lambda: open(theirs, 'rb').read()))\n"
  )
  ran = subprocess.run(
    [*room.fence_args(), sys.executable, "-I", "-c", probe, str(mine), str(theirs)],
    capture_output=True, text=True, timeout=30,
  )
  assert ran.returncode == 0, ran.stderr
  read, appended, created, other = ran.stdout.split()
  assert read == "ok"
  assert "ok" not in (appended, created, other)
  assert mine.read_bytes() == b"PNG"
