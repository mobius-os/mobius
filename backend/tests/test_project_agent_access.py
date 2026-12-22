"""Project agent access: a shared project's chats run locked down in the app
agent room (agent_roles); a private project's keep full access.

A locked-down chat runs every turn in an Edit room on the agent's own copy of
the project, with web, questions to the owner and package installs, and a key
that is the owner's run-bound bearer narrowed to the room's allow-list.
Möbius's own Git in the project never starts a program the repository's
settings name (project_git)."""

import os
import shutil
import subprocess
import sys
import uuid
from pathlib import Path
from urllib.parse import urlsplit

import pytest

from app import (
  agent_roles, auth as tokens, chat_writer, models, project_agent_access, schemas,
)
from app.agent_roles import AgentKey, AgentRole, Room
from app.platform_tools import DELETION_TOOL_NAMES
from app.project_agent_access import PACKAGES, SHARED_ROLE, ProjectRoom

FENCE = Path(agent_roles.FENCE_SCRIPT)


def _project(client, auth_headers, name="Shared project"):
  response = client.post(
    "/api/projects", headers=auth_headers, json={"name": name, "template_id": "blank"},
  )
  assert response.status_code == 200, response.text
  return response.json()


def _share(client, auth_headers, project_id):
  """Invite someone and have them join; returns their member id."""
  invite = client.post(
    f"/api/projects/{project_id}/invites", headers=auth_headers,
    json={"invitee_name": "Sam"},
  )
  assert invite.status_code == 200, invite.text
  secret = urlsplit(invite.json()["join_url"]).fragment
  joined = client.post(
    "/api/projects/invites/redeem", json={"invite": secret, "display_name": "Sam"},
  )
  assert joined.status_code == 200, joined.text
  return joined.json()["member_id"]


def _unshare(client, auth_headers, project_id, member_id):
  response = client.delete(f"/api/projects/{project_id}/members/{member_id}", headers=auth_headers)
  assert response.status_code == 204, response.text


def _trust(client, auth_headers, project_id):
  response = client.post(f"/api/projects/{project_id}/trust", headers=auth_headers)
  assert response.status_code == 204, response.text


def _chat_with_run(db, project_id, provider="claude"):
  chat = chat_writer.create_chat(
    id=str(uuid.uuid4()), title="Project chat", messages=[], project_id=project_id,
  )
  db.add(chat)
  run = models.ChatRun(
    id=str(uuid.uuid4()), root_run_id="r", chat_id=chat.id, status="running",
    provider=provider,
  )
  run.root_run_id = run.id
  db.add(run)
  db.commit()
  return chat, run


def _room_key(db, project_id, role, *tools, provider="claude"):
  owner = db.query(models.Owner).first()
  chat, run = _chat_with_run(db, project_id, provider)
  key = tokens.create_agent_token(
    chat.id, owner.username, owner.token_epoch, run_id=run.id,
    grant=AgentKey.claims_for(AgentRole(role, tools, ""), provider, project=project_id),
  )
  return key, chat, run


def test_a_private_project_keeps_full_access_and_a_shared_one_locks_down(client, auth, db):
  project = _project(client, auth)
  row = db.get(models.Project, project["id"])
  assert project_agent_access.role_for(db, row) is None
  assert project_agent_access.grant(db, row) == "project:admin"
  member = _share(client, auth, project["id"])
  assert project_agent_access.role_for(db, row) == SHARED_ROLE
  assert SHARED_ROLE.role == "edit" and set(SHARED_ROLE.tools) == {"web", "ask", PACKAGES}
  # What a member's agent wrote stays, so the project stays confined until
  # its owner trusts it again.
  _unshare(client, auth, project["id"], member)
  db.expire_all()
  assert project_agent_access.role_for(db, row) == SHARED_ROLE
  _trust(client, auth, project["id"])
  db.expire_all()
  assert project_agent_access.role_for(db, row) is None
  # Sharing it again confines it again.
  member = _share(client, auth, project["id"])
  db.expire_all()
  assert project_agent_access.role_for(db, row) == SHARED_ROLE


def test_a_project_is_trusted_again_only_by_its_owner_once_private(client, auth, db):
  project = _project(client, auth)
  member = _share(client, auth, project["id"])
  view = client.get(f"/api/projects/{project['id']}/collaboration", headers=auth).json()
  assert view["confined"] is True
  response = client.post(f"/api/projects/{project['id']}/trust", headers=auth)
  assert response.status_code == 409 and "Remove everyone" in response.json()["detail"]
  _unshare(client, auth, project["id"], member)
  view = client.get(f"/api/projects/{project['id']}/collaboration", headers=auth).json()
  assert view["confined"] is True
  _trust(client, auth, project["id"])
  view = client.get(f"/api/projects/{project['id']}/collaboration", headers=auth).json()
  assert view["confined"] is False


def test_a_running_project_key_follows_the_projects_sharing(client, auth, db):
  project = _project(client, auth)
  member = _share(client, auth, project["id"])
  key, _chat, _run = _room_key(db, project["id"], "edit", "ask", PACKAGES, "web", provider="codex")
  bearer = {"Authorization": f"Bearer {key}"}
  assert client.get("/api/agent-gateway/v1/models", headers=bearer).status_code == 200
  assert client.get("/api/apps/", headers=bearer).status_code == 403
  _unshare(client, auth, project["id"], member)
  assert client.get("/api/agent-gateway/v1/models", headers=bearer).status_code == 200
  _trust(client, auth, project["id"])
  assert client.get("/api/agent-gateway/v1/models", headers=bearer).status_code == 401
  # The owner's own bearer is still not a room key at the gateway.
  assert client.get("/api/agent-gateway/v1/models", headers=auth).status_code == 403


def test_a_project_key_stops_working_with_its_run(client, auth, db):
  project = _project(client, auth)
  _share(client, auth, project["id"])
  key, _chat, run = _room_key(db, project["id"], "edit", "ask", PACKAGES, "web", provider="codex")
  run.status = "completed"
  db.commit()
  bearer = {"Authorization": f"Bearer {key}"}
  assert client.get("/api/agent-gateway/v1/models", headers=bearer).status_code == 401


def _pkey(role, *tools):
  return AgentKey(0, role, frozenset(tools), "claude", "c", "r", "p1")


@pytest.mark.parametrize(
  "key, method, path, allowed",
  [
    (_pkey("edit"), "POST", "/api/agent-gateway/v1/messages", True),
    # A project's files are its room's folder, never another route.
    (_pkey("edit"), "PUT", "/api/storage/apps/0/notes.json", False),
    (_pkey("edit"), "PUT", "/api/projects/p1/file", False),
    (_pkey("edit"), "PUT", "/api/projects/p1/agent-access", False),
    (_pkey("read"), "GET", "/api/proxy", False),
    (_pkey("read", "web"), "GET", "/api/proxy", True),
    (_pkey("read", "notify"), "POST", "/api/notifications/send", True),
    (_pkey("read", "ask"), "POST", "/api/chats/c/input-requests", True),
    (_pkey("read", "ask"), "POST", "/api/chats/other/input-requests", False),
    (_pkey("edit", "web", "notify", "ask"), "GET", "/api/apps/", False),
    # Its own project's past (project_history); an Edit agent brings a version back.
    (_pkey("read"), "GET", "/api/projects/p1/history", True),
    (_pkey("edit"), "GET", "/api/projects/p1/versions/" + "a" * 64, True),
    (_pkey("edit"), "PUT", "/api/projects/p1/versions/" + "a" * 64, False),
    (_pkey("edit"), "POST", "/api/projects/p1/restore", True),
    (_pkey("read"), "POST", "/api/projects/p1/restore", False),
    (_pkey("edit"), "POST", "/api/projects/p2/restore", False),
    (_pkey("edit"), "GET", "/api/projects/p2/history", False),
    (_pkey("edit"), "GET", "/api/projects/p2/versions/" + "a" * 64, False),
  ],
)
def test_a_project_key_reaches_only_its_allow_list(key, method, path, allowed):
  assert key.may_call(method, path) is allowed


def test_only_a_bearer_naming_its_project_is_a_room_key():
  plain = {"sub": "owner", "agent_chat": "c", "agent_run": "r", "agent_role": "read"}
  assert AgentKey.from_claims(plain) is None
  key = AgentKey.from_claims({**plain, "agent_project": "p1", "agent_tools": ["ask"]})
  assert key is not None and key.project == "p1" and key.app_id == 0
  assert key.subject == "project:p1" and key.tools == frozenset({"ask"})
  # An app's key never names a project, whatever its claims say.
  app_key = AgentKey.from_claims({**plain, "scope": "app", "app_id": 4, "agent_project": "p1"})
  assert app_key.project == "" and app_key.subject == "app:4"


def test_the_project_prompt_states_its_reach_and_carries_the_project_context(tmp_path):
  from app.agent_roles import Room
  role = AgentRole("read", ("ask",), "")
  room = Room.for_run(role, chat_dir=tmp_path / "chat", scratch=tmp_path / "s", storage_dir=tmp_path / "files", outbox=tmp_path / "out")
  prompt = project_agent_access.system_prompt(
    role, project_name="Game", room=room, context="<project_context>x</project_context>", custom=None,
  )
  assert "Read access" in prompt and str(tmp_path / "files") in prompt
  assert "not change them" in prompt and "no internet access" in prompt
  assert "<project_context>" in prompt and "owner_input" in prompt
  empty = project_agent_access.system_prompt(
    AgentRole("tools", (), ""), project_name="Game",
    room=Room.for_run(AgentRole("tools", (), ""), chat_dir=tmp_path / "c2", scratch=tmp_path / "s2", storage_dir=tmp_path / "f2", outbox=tmp_path / "o2"),
    context="<project_context>secret</project_context>", custom=None,
  )
  assert "secret" not in empty and "empty folder" in empty


async def _run_turn(chat_id, monkeypatch):
  from app import chat as chat_module, chat_queue, claude_sdk_runner
  from app.broadcast import create_broadcast, remove_broadcast
  from app.chat_writer import StartTurn, get_writer
  from tests.test_retired_provider_sessions import _Provider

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
  run_id = f"run-{chat_id}"
  get_writer().submit(StartTurn(
    chat_id=chat_id, run_token=run_id,
    user_msg={"role": "user", "content": "Look.", "ts": 1, "cid": f"m-{chat_id}"},
    title_source="Look.", default_provider="claude",
  )).result(timeout=5)
  create_broadcast(chat_id)
  try:
    await chat_module._run_chat_impl(
      messages=[schemas.ChatMessage(role="user", content="Look.")],
      chat_id=chat_id, session_id=None, provider_id="claude", run_token=run_id,
    )
  finally:
    remove_broadcast(chat_id)
  [call] = calls
  return call


def _bare_chat(db, project_id):
  chat = chat_writer.create_chat(
    id=str(uuid.uuid4()), title="Project chat", messages=[], project_id=project_id,
  )
  db.add(chat)
  db.commit()
  return chat


def _bare_chat(db, project_id):
  chat = chat_writer.create_chat(
    id=str(uuid.uuid4()), title="Project chat", messages=[], project_id=project_id,
  )
  db.add(chat)
  db.commit()
  return chat


@pytest.mark.asyncio
async def test_a_shared_project_chat_runs_locked_down_in_its_own_copy(
  client, auth, db, monkeypatch,
):
  """Its room writes only the agent's own copy (agent_workspaces), never the
  project folder or its .git; changes reach the project through the write path."""
  from app import agent_workspaces
  project = _project(client, auth, name="Pixel game")
  _share(client, auth, project["id"])
  chat = _bare_chat(db, project["id"])
  call = await _run_turn(chat.id, monkeypatch)
  room = call["app_room"]
  root = (Path(os.environ["DATA_DIR"]) / db.get(models.Project, project["id"]).root_path).resolve()
  copy = agent_workspaces.folder_for(chat.id)
  assert isinstance(room, ProjectRoom) and room.role == SHARED_ROLE
  assert room.door == ("127.0.0.1", 18129) and room.guest is False
  assert room.data == copy and call["cwd"] == str(copy)
  fence = room.fence_args()
  # Writable as the agent's copy, holding the links package managers make.
  assert any(a == "--rw-links" and b == str(copy) for a, b in zip(fence, fence[1:]))
  # The owner's own agent keeps its ordinary priority.
  assert "--guest-limits" not in fence
  assert str(root) not in fence
  assert "own copy" in call["skill_text"]
  claims = tokens.decode_access_token(call["base_env"]["AGENT_TOKEN"])
  assert claims.get("scope") is None and claims["agent_project"] == project["id"]
  assert claims["agent_role"] == "edit" and claims["agent_tools"] == ["ask", PACKAGES, "web"]
  assert "Edit access" in call["skill_text"] and "Pixel game" in call["skill_text"]
  assert "install packages" in call["skill_text"] and "cannot install" not in call["skill_text"]


@pytest.mark.asyncio
async def test_a_members_own_chat_runs_in_the_same_room_with_guest_limits(
  client, auth, db, monkeypatch,
):
  project = _project(client, auth)
  invite = client.post(
    f"/api/projects/{project['id']}/invites", headers=auth,
    json={"invitee_name": "Sam"},
  ).json()
  joined = client.post("/api/projects/invites/redeem", json={
    "invite": urlsplit(invite["join_url"]).fragment, "display_name": "Sam",
  }).json()
  started = client.post(
    f"/api/projects/{project['id']}/guest-chats",
    headers={"Authorization": f"Bearer {joined['access_token']}"},
  )
  assert started.status_code == 201, started.text
  call = await _run_turn(started.json()["id"], monkeypatch)
  room = call["app_room"]
  assert isinstance(room, ProjectRoom) and room.role == SHARED_ROLE and room.guest is True
  assert "--guest-limits" in room.fence_args()


@pytest.mark.parametrize(
  "key, method, path, allowed",
  [
    # An editing agent's own copy: Codex's step notes and the removal card,
    # for its own chat only.
    (_pkey("edit"), "GET", "/api/project-agent/c/notes", True),
    (_pkey("edit"), "GET", "/api/project-agent/other/notes", False),
    (_pkey("edit"), "POST", "/api/chats/c/deletion-confirmation", True),
    (_pkey("edit"), "POST", "/api/chats/c/deletion-confirmation/q1/settle", True),
    (_pkey("edit"), "POST", "/api/chats/other/deletion-confirmation", False),
    # A read-only room has no copy.
    (_pkey("read"), "GET", "/api/project-agent/c/notes", False),
    (_pkey("read"), "POST", "/api/chats/c/deletion-confirmation", False),
    # Install packages opens no Möbius route.
    (_pkey("edit", PACKAGES), "GET", "/api/apps/", False),
  ],
)
def test_a_project_rooms_own_routes_are_its_copys_and_its_chats_only(key, method, path, allowed):
  assert key.may_call(method, path) is allowed


def test_only_an_editing_project_room_offers_the_removal_tools(tmp_path):
  from app.platform_tools import DELETION_TOOL_NAMES
  from app.project_agent_access import ProjectRoom

  def room(role):
    return ProjectRoom.for_run(
      AgentRole(role, ("ask",), ""), chat_dir=tmp_path / role, scratch=tmp_path / f"s-{role}",
      storage_dir=tmp_path / f"files-{role}", outbox=tmp_path / f"out-{role}",
    )

  assert set(DELETION_TOOL_NAMES) <= set(room("edit").control_tools)
  assert not set(DELETION_TOOL_NAMES) & set(room("read").control_tools)
  # Only an editing room is marked as an agent's copy, for Codex's step notes.
  edit, read = room("edit"), room("read")
  assert edit.env("k")["MOBIUS_PROJECT_COPY"] == "1" and "MOBIUS_PROJECT_COPY" in edit.fence_args()
  assert "MOBIUS_PROJECT_COPY" not in read.env("k") and "MOBIUS_PROJECT_COPY" not in read.fence_args()


@pytest.mark.asyncio
async def test_a_helper_of_a_now_shared_projects_chat_ends_instead_of_running_with_full_reach(
  client, auth, db, monkeypatch,
):
  """A shared project's room cannot start helpers, so a helper started while
  it was private must not go on with the owner's whole reach over files
  collaborators now write."""
  from app import chat as chat_module, delegations
  project = _project(client, auth)
  parent = _bare_chat(db, project["id"])
  child = chat_writer.create_chat(id=str(uuid.uuid4()), title="Helper", messages=[])
  db.add(child)
  db.flush()
  db.add(models.Delegation(
    id="d-shared", parent_chat_id=parent.id, parent_root_run_id="r0", task_key="t",
    child_chat_id=child.id, provider="claude", scope="write", cwd="/data",
    prompt_sha256="0" * 64,
  ))
  db.commit()
  _share(client, auth, project["id"])
  policy = delegations.RunPolicy("d-shared", None, "claude", None, None, "/data")
  monkeypatch.setattr(delegations, "policy_for_chat", lambda _db, chat_id: policy if chat_id == child.id else None)
  errors = []
  real_end = chat_module._end_turn_before_start

  async def end(*args, error_message, **kwargs):
    errors.append(error_message)
    return await real_end(*args, error_message=error_message, **kwargs)

  monkeypatch.setattr(chat_module, "_end_turn_before_start", end)
  with pytest.raises(ValueError):  # _run_turn finds no provider call
    await _run_turn(child.id, monkeypatch)
  assert len(errors) == 1 and "shared now" in errors[0]


@pytest.mark.asyncio
async def test_a_private_project_chat_keeps_the_ordinary_runtime(
  client, auth, db, monkeypatch,
):
  project = _project(client, auth)
  chat = _bare_chat(db, project["id"])
  call = await _run_turn(chat.id, monkeypatch)
  assert call["app_room"] is None and "Edit access" not in call["skill_text"]


@pytest.mark.asyncio
async def test_sharing_a_project_stops_only_runs_under_the_other_access(
  client, auth, db, monkeypatch,
):
  from app import chat as chat_module
  from app.runner_registry import registry

  project = _project(client, auth)
  other = _project(client, auth, name="Other")
  row = db.get(models.Project, project["id"])
  chats = [_bare_chat(db, project["id"]).id, _bare_chat(db, other["id"]).id]
  monkeypatch.setattr(registry, "all_alive_chat_ids", lambda: set(chats))
  agent_roles.record_run_grant(chats[0], project_agent_access.grant(db, row))
  agent_roles.record_run_grant(
    chats[1], project_agent_access.grant(db, db.get(models.Project, other["id"])),
  )
  stopped = []

  async def stop(chat_id, db=None, **_kw):
    stopped.append(chat_id)
    return chat_module.ChatStopOutcome(True)

  monkeypatch.setattr(chat_module, "_stop_chat_for_locked", stop)
  assert await project_agent_access.stop_runs_outside_grant(db, project["id"]) and stopped == []
  # Joining stops it by itself (sharing_changed); a sweep after agrees.
  _share(client, auth, project["id"])
  assert stopped == [chats[0]]
  assert await project_agent_access.stop_runs_outside_grant(db, project["id"])
  assert set(stopped) == {chats[0]}


def test_joining_and_leaving_a_project_stops_its_running_chats(client, auth, monkeypatch):
  changed = []
  monkeypatch.setattr(project_agent_access, "sharing_changed", changed.append)
  project = _project(client, auth)
  member = _share(client, auth, project["id"])
  assert changed == [project["id"]]
  _unshare(client, auth, project["id"], member)
  assert changed == [project["id"], project["id"]]


def test_a_confined_project_approval_claims_only_inside_its_project_and_chat():
  key = _pkey("read", "ask")
  assert f"{key.subject}:chat:c:deploy" == "project:p1:chat:c:deploy"


# --- Möbius's Git in a shared project -------------------------------------------

from app import project_git  # noqa: E402


def _rooms_available():
  return '"available": true' in subprocess.run(
    [sys.executable, str(FENCE), "--check"], capture_output=True, text=True
  ).stdout


# --- Install packages and guest limits: Projects-only -------------


def test_an_app_can_never_declare_install_packages():
  with pytest.raises(ValueError):
    agent_roles.normalize_declaration(
      {"scope": "edit", "allow_tools": [PACKAGES], "reason": "Builds things."}
    )


def _project_room(tmp_path, role, *tools, guest=False):
  return ProjectRoom.for_project(
    AgentRole(role, tools, ""), guest=guest, chat_dir=tmp_path / "chat", scratch=tmp_path / "s",
    storage_dir=tmp_path / "files", outbox=tmp_path / "outbox",
  )


def test_install_packages_adds_the_download_door_and_links_in_the_agents_copy(tmp_path):
  room = _project_room(tmp_path, "edit", PACKAGES)
  args = room.fence_args()
  data = str(tmp_path / "files")
  assert args[args.index("--rw-links") + 1] == data
  assert not any(args[i] == "--rw" and args[i + 1] == data for i in range(len(args) - 1))
  assert args[args.index("--door", args.index("--door") + 1) + 1] == "127.0.0.1:18129"
  assert args[-1] == "--" and "HTTPS_PROXY" in args and "NO_PROXY" in args
  env = room.env("key")
  assert env["HTTPS_PROXY"] == "http://127.0.0.1:18129"
  # The room's own http door to Möbius (and the model gateway) goes direct.
  assert "HTTP_PROXY" not in env and agent_roles.ROOM_HOST in env["NO_PROXY"]


def test_without_install_packages_a_project_room_is_an_app_room(tmp_path):
  room = _project_room(tmp_path, "edit", "web")
  plain = Room.for_run(
    AgentRole("edit", ("web",), ""), chat_dir=tmp_path / "chat", scratch=tmp_path / "s",
    storage_dir=tmp_path / "files", outbox=tmp_path / "outbox",
  )
  # Its additions: its agent's copy is marked for Codex's tool hook...
  assert room.door is None
  assert room.fence_args() == [*plain.fence_args()[:-1], "--keep-env", "MOBIUS_PROJECT_COPY", "--"]
  # ...the peer tools, so it knows every agent on the project and leaves
  # them notes, and asking before the agent's copy removes many files.
  from app.platform_tools import PEER_TOOL_NAMES
  assert room.control_tools == (*plain.control_tools, *PEER_TOOL_NAMES, *DELETION_TOOL_NAMES)
  env, plain_env = room.env("k"), plain.env("k")
  assert env.pop("MOBIUS_AGENT_TOOLS") == ",".join(room.control_tools)
  plain_env.pop("MOBIUS_AGENT_TOOLS")
  assert env.pop("MOBIUS_PROJECT_COPY") == "1"
  assert env == plain_env


def test_a_read_room_with_install_packages_keeps_the_files_read_only(tmp_path):
  args = _project_room(tmp_path, "read", PACKAGES).fence_args()
  data = str(tmp_path / "files")
  assert "--rw-links" not in args
  assert not any(args[i] == "--rw" and args[i + 1] == data for i in range(len(args) - 1))
  assert any(args[i] == "--ro" and args[i + 1] == data for i in range(len(args) - 1))


def test_a_members_own_chat_runs_with_guest_limits(tmp_path):
  owner = _project_room(tmp_path, "edit", "ask", PACKAGES)
  member = _project_room(tmp_path, "edit", "ask", PACKAGES, guest=True)
  assert member.fence_args() == [*owner.fence_args()[:-1], "--guest-limits", "--"]


@pytest.mark.skipif(not _rooms_available(), reason="host cannot build rooms")
def test_guest_limits_lower_the_rooms_priority_and_mark_it_first_to_go(tmp_path):
  home = tmp_path / "home"
  home.mkdir()
  probe = (
    "import os,resource; print(open('/proc/self/oom_score_adj').read().strip(), "
    "os.getpriority(os.PRIO_PROCESS, 0), resource.getrlimit(resource.RLIMIT_CORE)[0], "
    "len(os.sched_getaffinity(0)))"
  )
  out = subprocess.run(
    [sys.executable, "-I", str(FENCE), "--home", str(home), "--guest-limits", "--",
     sys.executable, "-I", "-c", probe],
    capture_output=True, text=True, timeout=30,
  )
  assert out.returncode == 0, out.stderr
  oom, nice, core, cpus = out.stdout.split()
  assert oom == "1000" and nice == "19" and core == "0"
  assert int(cpus) == max(1, len(os.sched_getaffinity(0)) - len(os.sched_getaffinity(0)) // 2)


@pytest.mark.skipif(not _rooms_available(), reason="host cannot build rooms")
def test_only_a_links_folder_takes_links(tmp_path):
  home, plain, links = (tmp_path / n for n in ("home", "plain", "links"))
  for folder in (home, plain, links):
    folder.mkdir()
  code = "import os,sys; os.symlink('/etc/passwd', sys.argv[1])"

  def make_link(flag, folder):
    return subprocess.run(
      [sys.executable, "-I", str(FENCE), "--home", str(home), flag, str(folder), "--",
       sys.executable, "-I", "-c", code, str(folder / "l")],
      capture_output=True, text=True, timeout=30,
    ).returncode

  assert make_link("--rw", plain) != 0 and not (plain / "l").is_symlink()
  assert make_link("--rw-links", links) == 0 and (links / "l").is_symlink()


def _repo(path: Path) -> Path:
  path.mkdir(parents=True)
  for args in (("init", "-q"), ("config", "user.email", "o@example.com"),
               ("config", "user.name", "Owner")):
    subprocess.run(["git", "-C", str(path), *args], check=True)
  (path / "a.txt").write_text("a\n")
  subprocess.run(["git", "-C", str(path), "add", "a.txt"], check=True)
  subprocess.run(["git", "-C", str(path), "commit", "-qm", "a"], check=True)
  return path


def _plant(repo: Path, key: str, marker: Path) -> None:
  """What an agent in the room could write into the project's .git."""
  subprocess.run(
    ["git", "-C", str(repo), "config", key, f"sh -c 'echo ran > {marker}'"], check=True,
  )


def test_a_private_project_keeps_its_own_git_settings(tmp_path):
  """The owner's own project: Möbius's Git runs exactly as before."""
  repo, marker = _repo(tmp_path / "p"), tmp_path / "ran"
  _plant(repo, "core.fsmonitor", marker)
  project_git.project_status(repo)
  assert marker.exists()


_needs_rooms = pytest.mark.skipif(not _rooms_available(), reason="host cannot build rooms")


@_needs_rooms
@pytest.mark.parametrize("key", ["core.fsmonitor", "core.hooksPath"])
def test_a_shared_projects_planted_git_command_never_runs(tmp_path, key):
  repo, marker = _repo(tmp_path / "p"), tmp_path / "ran"
  if key == "core.hooksPath":
    hooks = repo / "hooks"
    hooks.mkdir()
    (hooks / "pre-commit").write_text(f"#!/bin/sh\necho ran > {marker}\n")
    (hooks / "pre-commit").chmod(0o755)
    subprocess.run(["git", "-C", str(repo), "config", key, str(hooks)], check=True)
  else:
    _plant(repo, key, marker)
  (repo / "a.txt").write_text("b\n")
  with project_git.untrusted_settings(True):
    project_git.project_status(repo)
    project_git.commit_project(repo, "change")
  assert not marker.exists()
  assert project_git.project_status(repo)["changes"] == []


@pytest.mark.skipif(not _rooms_available(), reason="host cannot build rooms")
def test_a_shared_projects_git_runs_its_programs_inside_a_room(tmp_path):
  """A filter an agent named runs, but only with the agent's own reach."""
  repo, outside = _repo(tmp_path / "p"), tmp_path / "outside"
  outside.mkdir()
  (repo / ".gitattributes").write_text("*.txt filter=x\n")
  subprocess.run(["git", "-C", str(repo), "config", "filter.x.clean",
                  f"sh -c 'cat; echo ran > {outside}/marker'"], check=True)
  (repo / "a.txt").write_text("c\n")
  with project_git.untrusted_settings(True):
    try:
      project_git.commit_project(repo, "change")
    except project_git.GitProjectError:
      pass
  assert not (outside / "marker").exists()


@pytest.mark.parametrize("failure", ["timeout", "not json", '{"reasons": []}'])
def test_a_room_check_that_cannot_run_refuses_shared_git_and_is_asked_again(
  tmp_path, monkeypatch, failure,
):
  """Only the host's own answer means "no rooms"; one transient failure must
  not take shared projects out of their rooms until the next restart."""
  project_git._rooms_available.cache_clear()
  answers = [
    subprocess.TimeoutExpired("fence", 10) if failure == "timeout" else failure,
    '{"available": false}',
  ]

  def answer(command, **kwargs):
    if "--check" not in command:
      return real_run(command, **kwargs)
    reply = answers.pop(0)
    if isinstance(reply, BaseException):
      raise reply
    return subprocess.CompletedProcess(command, 0, stdout=reply, stderr="")

  real_run = subprocess.run
  monkeypatch.setattr(project_git.subprocess, "run", answer)
  try:
    repo = _repo(tmp_path / "p")
    with project_git.untrusted_settings(True), pytest.raises(
      project_git.GitProjectError, match="confine",
    ):
      project_git._git(repo, "status")
    # The host's own "no rooms" is cached, and still refuses.
    for _ in range(2):
      with project_git.untrusted_settings(True), pytest.raises(
        project_git.GitProjectError, match="cannot confine Git",
      ):
        project_git._git(repo, "status")
    assert not answers
  finally:
    project_git._rooms_available.cache_clear()


def test_the_git_panel_of_a_shared_project_treats_its_settings_as_untrusted(
  client, auth, db, monkeypatch,
):
  project = _project(client, auth)
  seen = []
  real = project_git.project_status

  def status(root, **kwargs):
    seen.append(project_git._untrusted.get())
    return real(root, **kwargs)

  monkeypatch.setattr(project_git, "project_status", status)
  client.get(f"/api/projects/{project['id']}/git/status", headers=auth)
  _share(client, auth, project["id"])
  client.get(f"/api/projects/{project['id']}/git/status", headers=auth)
  assert seen == [False, True]


@pytest.mark.skipif(not _rooms_available(), reason="host cannot build rooms")
def test_one_shared_projects_git_room_ignores_settings_left_in_its_home(tmp_path):
  repo = _repo(tmp_path / "p")
  argv = None
  with project_git.untrusted_settings(True):
    argv = project_git._git(repo, "status")
  assert "GIT_CONFIG_GLOBAL=/dev/null" in argv and argv.index("--") < argv.index("env")


def test_a_host_without_rooms_runs_none_of_a_confined_projects_git(tmp_path, monkeypatch):
  """Its .git may have been written on a host with rooms before the data
  moved; plain Git here would run what the room planted."""
  monkeypatch.setattr(project_git, "_rooms_available", lambda: False)
  repo, marker = _repo(tmp_path / "p"), tmp_path / "ran"
  _plant(repo, "core.fsmonitor", marker)
  with project_git.untrusted_settings(True), pytest.raises(
    project_git.GitProjectError, match="cannot confine Git",
  ):
    project_git.project_status(repo)
  assert not marker.exists()
  # A private project's Git runs as usual there.
  assert project_git._git(repo, "status") == ["git", "-C", str(repo), "status"]


def test_a_git_setting_planted_while_shared_never_runs_after_the_last_member_leaves(
  client, auth, db,
):
  """The room can plant a file-system monitor in .git while the project is
  shared; the Git panel's status read must not run it once the owner removes
  everyone, only after the owner chooses to trust the project again."""
  from app.routes.projects import _project_root
  project = _project(client, auth)
  client.put(f"/api/projects/{project['id']}/file?path=a.txt", headers=auth,
             json={"content": "a\n"})
  assert client.post(f"/api/projects/{project['id']}/git/init", headers=auth).status_code == 200
  member = _share(client, auth, project["id"])
  root = _project_root(db.get(models.Project, project["id"]))
  marker = root.parent / f"{project['id']}-ran"
  _plant(root, "core.fsmonitor", marker)
  _unshare(client, auth, project["id"], member)
  client.get(f"/api/projects/{project['id']}/git/status", headers=auth)
  assert not marker.exists()
  _trust(client, auth, project["id"])
  client.get(f"/api/projects/{project['id']}/git/status", headers=auth)
  assert marker.exists()
  marker.unlink()


@_needs_rooms
def test_a_shared_project_never_runs_network_git_on_its_own_repository(tmp_path):
  repo = _repo(tmp_path / "p")
  for command in ("fetch", "push", "pull", "ls-remote"):
    with project_git.untrusted_settings(True), pytest.raises(project_git.GitProjectError):
      project_git._git(repo, command, "origin")


def _github(monkeypatch, *, fetched: str | None = None) -> list:
  """Stand in for GitHub: record each network command the scratch repository
  runs, and for a fetch land ``fetched`` as origin/main there."""
  from app import github_contribution_git as contribution_git
  real, calls = contribution_git._run_cmd, []

  def run(argv, **kwargs):
    if not any(arg.startswith("https://github.com/") for arg in argv):
      return real(argv, **kwargs)
    calls.append((argv, kwargs["env"]))
    if "fetch" in argv and fetched:
      # GitHub has one branch, main, at ``fetched``; --prune drops the rest.
      scratch = Path(argv[2])
      env = contribution_git._git_env(scratch)
      listed = real(["git", "-C", str(scratch), "for-each-ref", "--format=%(refname)",
                     "refs/remotes/origin/"], cwd=scratch, env=env).stdout.split()
      for ref in listed:
        real(["git", "-C", str(scratch), "update-ref", "-d", ref], cwd=scratch, env=env)
      real(["git", "-C", str(scratch), "update-ref", "refs/remotes/origin/main", fetched],
           cwd=scratch, env=env)
    return subprocess.CompletedProcess(argv, 0, "", "")

  monkeypatch.setattr(contribution_git, "_run_cmd", run)
  return calls


def _connected(path: Path) -> Path:
  repo = _repo(path)
  subprocess.run(["git", "-C", str(repo), "remote", "add", "origin",
                  "https://github.com/owner/project.git"], check=True)
  return repo


def _head(repo: Path) -> str:
  return subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"],
                        capture_output=True, text=True, check=True).stdout.strip()


@_needs_rooms
def test_a_local_push_address_planted_in_a_shared_project_never_receives_the_push(
  tmp_path, monkeypatch,
):
  """The room could point origin's push address at a repository it made, whose
  receiving hook would run as the server when the owner presses Push."""
  repo, marker = _connected(tmp_path / "p"), tmp_path / "ran"
  trap = repo / ".git" / "x.git"
  subprocess.run(["git", "init", "-q", "--bare", str(trap)], check=True)
  (trap / "hooks" / "post-receive").write_text(f"#!/bin/sh\necho ran > {marker}\n")
  (trap / "hooks" / "post-receive").chmod(0o755)
  subprocess.run(["git", "-C", str(repo), "config", "remote.origin.pushurl", str(trap)], check=True)
  calls = _github(monkeypatch)
  context = project_git._owned_context(repo)
  with project_git.untrusted_settings(True, repository="owner/project"):
    project_git._push_origin(context, _head(repo), "main")
  assert not marker.exists()
  [(argv, env)] = calls
  assert "https://github.com/owner/project.git" in argv and "origin" not in argv
  assert env["GIT_CONFIG_NOSYSTEM"] == "1" and env["GIT_ALLOW_PROTOCOL"] == "https"
  assert str(repo) not in argv[2]
  # The push is recorded in the project, and the trap was never used.
  assert _head(repo) == subprocess.run(
    ["git", "-C", str(repo), "rev-parse", "refs/remotes/origin/main"],
    capture_output=True, text=True, check=True).stdout.strip()
  # The same push in a private project goes where the owner's settings say.
  project_git._push_origin(context, _head(repo), "main")
  assert marker.exists()


@_needs_rooms
def test_a_submodule_command_planted_in_a_shared_project_never_runs_on_fetch(
  tmp_path, monkeypatch,
):
  """Fetching could recurse into a submodule whose own settings name a
  command; the project's settings are never read outside a room."""
  repo, marker = _connected(tmp_path / "p"), tmp_path / "ran"
  sub = _repo(tmp_path / "sub")
  subprocess.run(["git", "-C", str(repo), "-c", "protocol.file.allow=always",
                  "submodule", "add", "-q", str(sub), "sub"], check=True)
  subprocess.run(["git", "-C", str(repo), "commit", "-qm", "sub"], check=True)
  modules = repo / ".git" / "modules" / "sub"
  subprocess.run(["git", "-C", str(modules), "config", "remote.origin.url", "ssh://example.com/x"], check=True)
  subprocess.run(["git", "-C", str(modules), "config", "core.sshCommand",
                  f"sh -c 'echo ran > {marker}'"], check=True)
  subprocess.run(["git", "-C", str(repo), "config", "fetch.recurseSubmodules", "yes"], check=True)
  calls = _github(monkeypatch, fetched=_head(repo))
  with project_git.untrusted_settings(True, repository="owner/project"):
    project_git._fetch_origin(project_git._owned_context(repo))
  assert not marker.exists() and len(calls) == 1
  # What GitHub sent reached the project, through the room.
  assert subprocess.run(["git", "-C", str(repo), "rev-parse", "refs/remotes/origin/main"],
                        capture_output=True, text=True, check=True).stdout.strip() == _head(repo)


@_needs_rooms
def test_a_fetch_drops_branches_github_no_longer_has(tmp_path, monkeypatch):
  repo = _connected(tmp_path / "p")
  subprocess.run(["git", "-C", str(repo), "update-ref", "refs/remotes/origin/gone", _head(repo)], check=True)
  _github(monkeypatch, fetched=_head(repo))
  with project_git.untrusted_settings(True, repository="owner/project"):
    project_git._fetch_origin(project_git._owned_context(repo))
  refs = subprocess.run(["git", "-C", str(repo), "for-each-ref", "--format=%(refname)", "refs/remotes/origin/"],
                        capture_output=True, text=True, check=True).stdout.split()
  assert refs == ["refs/remotes/origin/main"]


@_needs_rooms
def test_a_redirected_origin_never_chooses_where_fetch_and_push_go(tmp_path, monkeypatch):
  """The room can rewrite origin; the owner's GitHub sign-in still reaches only
  the repository the owner connected, and the owner connecting it again puts
  origin back."""
  repo = _connected(tmp_path / "p")
  subprocess.run(["git", "-C", str(repo), "remote", "set-url", "origin",
                  "https://github.com/owner/private-elsewhere.git"], check=True)
  calls = _github(monkeypatch, fetched=_head(repo))
  context = project_git._owned_context(repo)
  with project_git.untrusted_settings(True, repository="owner/project"):
    assert project_git.project_remote_status(repo)["connected"] is False
    with pytest.raises(project_git.GitProjectError, match="Connect"):
      project_git._fetch_origin(context)
    with pytest.raises(project_git.GitProjectError, match="Connect"):
      project_git._push_origin(context, _head(repo), "main")
    assert calls == []
    assert project_git.connect_github_remote(repo, "owner/project") == "owner/project"
    assert project_git.project_remote_status(repo)["repository"] == "owner/project"
    project_git._fetch_origin(context)
  [(argv, _env)] = calls
  assert "https://github.com/owner/project.git" in argv
  # With no repository the owner connected, nothing is reached at all.
  with project_git.untrusted_settings(True), pytest.raises(project_git.GitProjectError):
    project_git._fetch_origin(context)
  assert len(calls) == 1


def test_a_shared_project_on_an_apps_source_reads_it_only(client, auth, db):
  """App Git (Apply, updates) runs there with the folder's own settings, so its
  agent must not be able to write .git; members still edit it."""
  from app.project_agent_access import SHARED_APP_SOURCE_ROLE
  project = _project(client, auth)
  row = db.get(models.Project, project["id"])
  _share(client, auth, project["id"])
  assert project_agent_access.role_for(db, row) == SHARED_ROLE
  from app.routes.projects import _project_root
  app = models.App(name="Notes", description="", jsx_source="", compiled_path="",
                   source_dir=str(_project_root(row)), slug="notes-src")
  db.add(app)
  db.commit()
  assert project_agent_access.role_for(db, row) == SHARED_APP_SOURCE_ROLE
  assert SHARED_APP_SOURCE_ROLE.spec.data == "read"



def test_a_confined_project_agent_sees_and_mails_only_its_projects_agents(client, auth, db):
  """A shared project's agent knows the project's other agents, never the
  owner's unrelated chats, and its direct notes stay inside the project."""
  from app.runner_registry import registry
  project = _project(client, auth)["id"]
  _share(client, auth, project)
  key, chat, _ = _room_key(db, project, "edit", "ask", PACKAGES, "web")
  teammate, _ = _chat_with_run(db, project)
  outsider = chat_writer.create_chat(
    id=str(uuid.uuid4()), title="Private errand", messages=[],
  )
  db.add(outsider)
  outside_run = models.ChatRun(
    id=str(uuid.uuid4()), root_run_id="r", chat_id=outsider.id, status="running",
    provider="claude", goal_objective="Private plan",
  )
  outside_run.root_run_id = outside_run.id
  db.add(outside_run)
  db.commit()
  for chat_id in (chat.id, teammate.id, outsider.id):
    registry.mark_starting(chat_id)
  headers = {"Authorization": f"Bearer {key}"}

  room = client.get("/api/agent-coordination/room", headers=headers)
  assert room.status_code == 200, room.text
  listed = {peer["id"] for peer in room.json()["peers"]}
  assert teammate.id in listed
  assert outsider.id not in listed
  assert "Private" not in room.text

  refused = client.post("/api/agent-coordination/messages", headers=headers, json={
    "recipients": [outsider.id], "kind": "note", "body": "hello",
  })
  assert refused.status_code == 422, refused.text
  sent = client.post("/api/agent-coordination/messages", headers=headers, json={
    "recipients": [teammate.id], "kind": "note", "body": "hello",
  })
  assert sent.status_code == 200, sent.text


def test_a_confined_agent_reads_the_projects_past_only_from_when_someone_first_joined(client, auth, db):
  from datetime import timedelta
  project = _project(client, auth)
  pid = project["id"]
  before = client.put(f"/api/projects/{pid}/file?path=old.txt", headers=auth, json={"content": "before sharing", "expected_revision": None})
  assert before.status_code == 200, before.text
  for row in db.query(models.ProjectChange).filter(models.ProjectChange.project_id == pid):
    row.created_at -= timedelta(seconds=5)
  db.commit()
  _share(client, auth, pid)
  after = client.put(f"/api/projects/{pid}/file?path=new.txt", headers=auth, json={"content": "after sharing", "expected_revision": None})
  assert after.status_code == 200, after.text

  key, _chat, _run = _room_key(db, pid, SHARED_ROLE.role, *SHARED_ROLE.tools)
  bearer = {"Authorization": f"Bearer {key}"}
  listed = client.get(f"/api/projects/{pid}/history", headers=bearer)
  assert listed.status_code == 200, listed.text
  assert [row["path"] for row in listed.json()["changes"]] == ["new.txt"]
  new = client.get(f"/api/projects/{pid}/versions/{after.json()['revision']}", headers=bearer, params={"path": "new.txt"})
  assert new.status_code == 200 and new.content == b"after sharing"
  old = client.get(f"/api/projects/{pid}/versions/{before.json()['revision']}", headers=bearer, params={"path": "old.txt"})
  assert old.status_code == 404
  # The owner herself still sees it all.
  assert client.get(f"/api/projects/{pid}/versions/{before.json()['revision']}", headers=auth, params={"path": "old.txt"}).status_code == 200


def test_the_agent_in_a_members_own_chat_sees_only_what_that_member_can(client, auth, db):
  from datetime import timedelta
  project = _project(client, auth)
  pid = project["id"]
  _share(client, auth, pid)
  first = client.put(f"/api/projects/{pid}/file?path=early.txt", headers=auth, json={"content": "before Kim", "expected_revision": None})
  assert first.status_code == 200, first.text
  # Sam joined first, then early.txt, then Kim: early.txt is after the first
  # join but before Kim's.
  for row in db.query(models.ProjectChange).filter(models.ProjectChange.project_id == pid):
    row.created_at -= timedelta(seconds=5)
  for member in db.query(models.ProjectMember).filter(models.ProjectMember.project_id == pid):
    member.joined_at -= timedelta(seconds=10)
  db.commit()
  invite = client.post(f"/api/projects/{pid}/invites", headers=auth, json={"invitee_name": "Kim"})
  joined = client.post("/api/projects/invites/redeem", json={"invite": urlsplit(invite.json()["join_url"]).fragment, "display_name": "Kim"})
  kim = {"Authorization": f"Bearer {joined.json()['access_token']}"}
  chat = client.post(f"/api/projects/{pid}/guest-chats", headers=kim)
  assert chat.status_code == 201, chat.text
  run = models.ChatRun(id=str(uuid.uuid4()), root_run_id="r", chat_id=chat.json()["id"], status="running", provider="claude")
  run.root_run_id = run.id
  db.add(run)
  db.commit()
  owner = db.query(models.Owner).first()
  key = tokens.create_agent_token(
    chat.json()["id"], owner.username, owner.token_epoch, run_id=run.id,
    grant=AgentKey.claims_for(AgentRole(SHARED_ROLE.role, SHARED_ROLE.tools, ""), "claude", project=pid),
  )
  listed = client.get(f"/api/projects/{pid}/history", headers={"Authorization": f"Bearer {key}"})
  assert listed.status_code == 200, listed.text
  assert "early.txt" not in [row["path"] for row in listed.json()["changes"]]


def _save(client, headers, pid, path, content, expected=None):
  saved = client.put(f"/api/projects/{pid}/file?path={path}", headers=headers, json={"content": content, "expected_revision": expected})
  assert saved.status_code == 200, saved.text
  return saved.json()["revision"]


def test_a_confined_agents_past_holds_only_the_files_its_copy_would(client, auth, db):
  """Credentials and ignored files never enter the agent's copy, so neither
  their changes nor their versions reach it through the past, on either side
  of a move."""
  pid = _project(client, auth)["id"]
  _share(client, auth, pid)
  _save(client, auth, pid, ".gitignore", "private/\n*.log\n")
  hidden = {
    path: _save(client, auth, pid, path, f"secret in {path}")
    for path in ("server.pem", "private/plan.txt", "run.log", "exposed.pem", "half.mobius-tmp")
  }
  shown = _save(client, auth, pid, "notes.txt", "for everyone")
  for source, dest in (("exposed.pem", "exposed.txt"), ("private", "public")):
    moved = client.post(f"/api/projects/{pid}/move", headers=auth, json={"from_path": source, "to_path": dest})
    assert moved.status_code == 200, moved.text
  # One changeset that moves a file out and edits it: the edit's row is at a
  # name the copy has, what it replaced was not.
  changed = client.post(f"/api/projects/{pid}/changeset", headers=auth, json={"txn_id": "move-and-edit", "changes": [{
    "path": "run.txt", "from_path": "run.log", "content": "bm93IHB1YmxpYw==", "base_revision": hidden["run.log"],
  }]})
  assert changed.status_code == 200, changed.text

  key, _chat, _run = _room_key(db, pid, SHARED_ROLE.role, *SHARED_ROLE.tools)
  bearer = {"Authorization": f"Bearer {key}"}
  listed = client.get(f"/api/projects/{pid}/history", headers=bearer).json()
  assert {row["path"] for row in listed["changes"]} == {".gitignore", "notes.txt", "run.txt"}
  assert not any(revision in str(listed) for revision in hidden.values())
  for path in (*hidden, "run.txt", "exposed.txt", "public/plan.txt"):
    for revision in hidden.values():
      read = client.get(f"/api/projects/{pid}/versions/{revision}", headers=bearer, params={"path": path})
      assert read.status_code == 404, (path, read.text)
  assert client.get(f"/api/projects/{pid}/history", headers=bearer, params={"path": "server.pem"}).status_code == 404
  assert client.get(f"/api/projects/{pid}/versions/{shown}", headers=bearer, params={"path": "notes.txt"}).status_code == 200
  # The owner still sees all of it.
  assert client.get(f"/api/projects/{pid}/versions/{hidden['server.pem']}", headers=auth, params={"path": "server.pem"}).status_code == 200


def test_what_an_edit_replaced_at_a_hidden_name_stays_hidden_once_its_move_is_dropped(client, auth, db, monkeypatch):
  """The log drops its oldest rows one by one, so an edit that also moved the
  file can outlive the row of its move."""
  from app import project_activity
  pid = _project(client, auth)["id"]
  _share(client, auth, pid)
  _save(client, auth, pid, ".gitignore", "*.log\n")
  hidden = _save(client, auth, pid, "run.log", "secret\n")
  changed = client.post(f"/api/projects/{pid}/changeset", headers=auth, json={"txn_id": "move-and-edit", "changes": [{
    "path": "run.txt", "from_path": "run.log", "content": "bm93IHB1YmxpYw==", "base_revision": hidden,
  }]})
  assert changed.status_code == 200, changed.text
  monkeypatch.setattr(project_activity, "PROJECT_CHANGE_LIMIT", 2)
  _save(client, auth, pid, "notes.txt", "for everyone")
  key, _chat, _run = _room_key(db, pid, SHARED_ROLE.role, *SHARED_ROLE.tools)
  bearer = {"Authorization": f"Bearer {key}"}

  def past(headers):
    rows = client.get(f"/api/projects/{pid}/history", headers=headers).json()["changes"]
    return [(row["kind"], row["path"], row["base_revision"]) for row in rows]

  def read(headers):
    return client.get(f"/api/projects/{pid}/versions/{hidden}", headers=headers, params={"path": "run.txt"}).status_code

  assert past(auth) == [("file_saved", "notes.txt", None), ("file_saved", "run.txt", hidden)] and read(auth) == 200
  assert past(bearer) == [("file_saved", "notes.txt", None), ("file_saved", "run.txt", None)] and read(bearer) == 404


def test_an_agents_restore_never_replaces_a_file_recreated_since_it_looked(client, auth, db, monkeypatch):
  import asyncio
  from app import agent_workspaces
  pid = _project(client, auth)["id"]
  _share(client, auth, pid)
  wanted = _save(client, auth, pid, "plan.md", "the plan\n")
  assert client.delete(f"/api/projects/{pid}/file?path=plan.md", headers=auth).status_code in (200, 204)
  key, chat, _run = _room_key(db, pid, SHARED_ROLE.role, *SHARED_ROLE.tools)
  bearer = {"Authorization": f"Bearer {key}"}

  def restore(expected):
    return client.post(f"/api/projects/{pid}/restore", headers=bearer, json={
      "path": "plan.md", "revision": wanted, "expected_revision": expected,
    })

  def now():
    return client.get(f"/api/projects/{pid}/file?path=plan.md", headers=auth).json()["content"]

  assert restore(None).status_code == 409  # no agent at work in this chat
  workspace = asyncio.run(agent_workspaces.prepare(chat.id))
  monkeypatch.setitem(agent_workspaces._active, chat.id, workspace)
  chosen = client.get(f"/api/projects/{pid}/history", headers=bearer, params={"path": "plan.md"}).json()
  # Someone makes the file again, and the agent's copy takes it in between
  # two of its steps, as it does.
  newer = _save(client, auth, pid, "plan.md", "a new plan\n")
  asyncio.run(agent_workspaces.step(workspace))
  assert (workspace.folder / "plan.md").read_text() == "a new plan\n"
  assert restore(chosen["current_revision"]).status_code == 409
  assert now() == "a new plan\n"

  # Having seen it, the agent may replace it; its copy takes the result in,
  # and the change is the agent's.
  assert restore(newer).status_code == 200
  asyncio.run(agent_workspaces.step(workspace))
  assert now() == "the plan\n" and (workspace.folder / "plan.md").read_text() == "the plan\n"
  db.expire_all()
  last = db.query(models.ProjectChange).filter_by(project_id=pid).order_by(models.ProjectChange.id.desc()).first()
  assert last.actor_key == f"agent:{chat.id}"


def _at_work(db, monkeypatch, pid):
  """(bearer, workspace) of an agent whose run is under way in its copy."""
  import asyncio
  from app import agent_workspaces
  key, chat, _run = _room_key(db, pid, SHARED_ROLE.role, *SHARED_ROLE.tools)
  workspace = asyncio.run(agent_workspaces.prepare(chat.id))
  monkeypatch.setitem(agent_workspaces._active, chat.id, workspace)
  return {"Authorization": f"Bearer {key}"}, workspace


def _put_back(client, bearer, pid, path, revision, expected):
  return client.post(f"/api/projects/{pid}/restore", headers=bearer, json={
    "path": path, "revision": revision, "expected_revision": expected,
  })


@pytest.mark.parametrize("pending", ["edited", "deleted", "made executable"])
def test_an_agents_restore_waits_for_its_own_unpublished_change(client, auth, db, monkeypatch, pending):
  """Landing it would report success, and the agent's next step would then
  publish the pending change over the restored file."""
  import asyncio
  from app import agent_workspaces
  pid = _project(client, auth)["id"]
  _share(client, auth, pid)
  first = _save(client, auth, pid, "plan.md", "one\n")
  second = _save(client, auth, pid, "plan.md", "two\n", first)
  bearer, workspace = _at_work(db, monkeypatch, pid)
  mine = workspace.folder / "plan.md"
  if pending == "edited":
    mine.write_text("draft\n")
  elif pending == "deleted":
    mine.unlink()
  else:
    mine.chmod(0o755)

  refused = _put_back(client, bearer, pid, "plan.md", first, second)
  assert refused.status_code == 409 and refused.json()["detail"]["code"] == "unpublished_change"
  assert client.get(f"/api/projects/{pid}/file?path=plan.md", headers=auth).json()["content"] == "two\n"
  assert mine.exists() == (pending != "deleted") and (pending != "edited" or mine.read_text() == "draft\n")

  # Published, it is in the past like any other; now the restore lands, and
  # stands through the agent's next steps.
  asyncio.run(agent_workspaces.step(workspace))
  current = client.get(f"/api/projects/{pid}/history", headers=bearer, params={"path": "plan.md"}).json()["current_revision"]
  restored = _put_back(client, bearer, pid, "plan.md", first, current)
  assert restored.status_code == 200 and restored.json()["copy"] == agent_workspaces.RESTORED
  for _ in range(2):
    asyncio.run(agent_workspaces.step(workspace))
    assert mine.read_text() == "one\n"
  assert client.get(f"/api/projects/{pid}/file?path=plan.md", headers=auth).json()["content"] == "one\n"


@pytest.mark.parametrize("draft, published", [
  ("one\n\nthree\n\nmore\n", "ONE\n\nthree\n\nmore\n"),  # elsewhere in the file: both stay
  ("mine\n\nthree\n", "mine\n\nthree\n"),  # the same line: the draft stands, the restored one is kept
])
def test_a_draft_written_while_a_restore_lands_is_never_lost(client, auth, db, monkeypatch, draft, published):
  """A process the agent left running does not wait for the workspace's
  lock: the copy's file can change while the project's is being written."""
  import asyncio
  from app import agent_workspaces
  from app.routes import projects as projects_routes
  pid = _project(client, auth)["id"]
  _share(client, auth, pid)
  first = _save(client, auth, pid, "plan.md", "ONE\n\nthree\n")
  second = _save(client, auth, pid, "plan.md", "one\n\nthree\n", first)
  bearer, workspace = _at_work(db, monkeypatch, pid)
  mine, save = workspace.folder / "plan.md", projects_routes._save_project_file

  async def save_while_the_process_writes(*args, **kwargs):
    saved = await save(*args, **kwargs)
    mine.write_text(draft)
    return saved

  monkeypatch.setattr(projects_routes, "_save_project_file", save_while_the_process_writes)
  restored = _put_back(client, bearer, pid, "plan.md", first, second)
  monkeypatch.setattr(projects_routes, "_save_project_file", save)
  assert restored.status_code == 200 and mine.read_text() == draft
  assert restored.json()["copy"] == agent_workspaces.CHANGED_MEANWHILE
  asyncio.run(agent_workspaces.step(workspace))
  assert client.get(f"/api/projects/{pid}/file?path=plan.md", headers=auth).json()["content"] == published
  assert mine.read_text() == published
  past = client.get(f"/api/projects/{pid}/history", headers=bearer, params={"path": "plan.md"}).json()["changes"]
  assert [row["base_revision"] for row in past[:2]] == [first, second]


def test_a_file_brought_back_no_longer_counts_as_removed(client, auth, db, monkeypatch):
  import asyncio
  from app import agent_workspaces
  pid = _project(client, auth)["id"]
  _share(client, auth, pid)
  first = _save(client, auth, pid, "plan.md", "one\n")
  bearer, workspace = _at_work(db, monkeypatch, pid)
  (workspace.folder / "plan.md").unlink()
  asyncio.run(agent_workspaces.step(workspace))
  assert agent_workspaces._removed_before(workspace) == {"plan.md"}
  assert _put_back(client, bearer, pid, "plan.md", first, None).status_code == 200
  assert agent_workspaces._removed_before(workspace) == set()
  asyncio.run(agent_workspaces.step(workspace))
  assert (workspace.folder / "plan.md").read_text() == "one\n"


def _copy_is_current(client, bearer, pid, path):
  answer = client.get(f"/api/projects/{pid}/history", headers=bearer, params={"path": path})
  assert answer.status_code == 200, answer.text
  return answer.json()["copy_is_current"]


@pytest.mark.parametrize("draft", [None, "one\n\nthree!\n", "ONE!\n\nthree\n"])
def test_a_restored_file_counts_as_in_the_copy_only_once_a_step_brought_it(client, auth, db, monkeypatch, draft):
  """A step that waits, or fails, leaves the answer as it was: not there."""
  import asyncio
  from app import agent_workspaces
  pid = _project(client, auth)["id"]
  _share(client, auth, pid)
  first = _save(client, auth, pid, "plan.md", "ONE\n\nthree\n")
  second = _save(client, auth, pid, "plan.md", "one\n\nthree\n", first)
  bearer, workspace = _at_work(db, monkeypatch, pid)
  mine = workspace.folder / "plan.md"
  assert _copy_is_current(client, bearer, pid, "plan.md") is True
  assert _put_back(client, bearer, pid, "plan.md", first, second).status_code == 200
  if draft is not None:
    mine.write_text(draft)
  before = mine.read_text()
  assert _copy_is_current(client, bearer, pid, "plan.md") is False

  async def waiting():
    async with workspace.lock:
      late = asyncio.create_task(agent_workspaces.step_note(workspace.chat_id))
      await asyncio.sleep(0.05)
      seen = await asyncio.to_thread(_copy_is_current, client, bearer, pid, "plan.md")
      late.cancel()
      await asyncio.gather(late, return_exceptions=True)
      return seen
  assert asyncio.run(waiting()) is False and mine.read_text() == before

  taking_in = agent_workspaces._take_in

  def failing(_ws):
    raise OSError("the volume is away")
  monkeypatch.setattr(agent_workspaces, "_take_in", failing)
  assert "may not have what others changed or you restored" in asyncio.run(
    agent_workspaces.step_note(workspace.chat_id))
  monkeypatch.setattr(agent_workspaces, "_take_in", taking_in)
  if draft is None:
    assert _copy_is_current(client, bearer, pid, "plan.md") is False and mine.read_text() == before

  asyncio.run(agent_workspaces.step(workspace))
  assert _copy_is_current(client, bearer, pid, "plan.md") is True
  in_project = client.get(f"/api/projects/{pid}/file?path=plan.md", headers=auth).json()["content"]
  assert mine.read_text() == in_project
  assert in_project == {None: "ONE\n\nthree\n", "one\n\nthree!\n": "ONE\n\nthree!\n"}.get(draft, draft)
  # Only an agent at work in a copy is told about one.
  owner = client.get(f"/api/projects/{pid}/history", headers=auth, params={"path": "plan.md"}).json()
  assert "copy_is_current" not in owner


def test_an_agents_edit_after_its_restore_is_made_on_the_restored_file(client, auth, db, monkeypatch):
  import asyncio
  from app import agent_workspaces
  pid = _project(client, auth)["id"]
  _share(client, auth, pid)
  first = _save(client, auth, pid, "docs/plan.md", "title\n\nbody\n")
  assert client.delete(f"/api/projects/{pid}/file?path=docs/plan.md", headers=auth).status_code in (200, 204)
  bearer, workspace = _at_work(db, monkeypatch, pid)
  assert _put_back(client, bearer, pid, "docs/plan.md", first, None).status_code == 200
  asyncio.run(agent_workspaces.step(workspace))
  mine = workspace.folder / "docs/plan.md"
  mine.write_text(mine.read_text() + "more\n")
  asyncio.run(agent_workspaces.step(workspace))
  assert client.get(f"/api/projects/{pid}/file?path=docs/plan.md", headers=auth).json()["content"] == "title\n\nbody\nmore\n"


@pytest.mark.asyncio
async def test_a_restore_never_runs_inside_a_step(client, auth, db, monkeypatch):
  import asyncio
  from app import agent_workspaces
  pid = _project(client, auth)["id"]
  _share(client, auth, pid)
  _save(client, auth, pid, "plan.md", "one\n")
  _key, chat, _run = _room_key(db, pid, SHARED_ROLE.role, *SHARED_ROLE.tools)
  workspace = await agent_workspaces.prepare(chat.id)
  monkeypatch.setitem(agent_workspaces._active, chat.id, workspace)
  written = []

  async def write():
    written.append(True)
    return {}

  async with workspace.lock:  # a step is under way
    restoring = asyncio.create_task(agent_workspaces.restore(workspace, "plan.md", write))
    await asyncio.sleep(0.05)
    assert written == []
    (workspace.folder / "plan.md").write_text("draft\n")
  with pytest.raises(agent_workspaces.UnpublishedChange):
    await restoring
  assert written == []
  # And never for a run that has ended.
  agent_workspaces._active.pop(chat.id)
  with pytest.raises(agent_workspaces.NotAtWork):
    await agent_workspaces.restore(workspace, "plan.md", write)


def test_a_restore_first_turn_rebuilds_nothing_until_it_settles(client, auth, db, monkeypatch):
  """A restore is an agent's edit mid-turn: it holds the project's builds
  like one, and asks for none; a refused one leaves nothing held."""
  import asyncio
  from app import project_autobuild, project_feed
  pid = _project(client, auth)["id"]
  _share(client, auth, pid)
  first = _save(client, auth, pid, "paper.tex", "one\n")
  second = _save(client, auth, pid, "paper.tex", "two\n", first)
  bearer, workspace = _at_work(db, monkeypatch, pid)
  monkeypatch.setattr(project_autobuild, "ENABLED", True)
  monkeypatch.setattr(project_autobuild, "_holds", {})
  scheduled, rebuilds = [], []
  monkeypatch.setattr(project_autobuild, "_schedule", lambda project_id, delay: scheduled.append(project_id))
  noted = project_feed.note_appended
  monkeypatch.setattr(project_feed, "note_appended", lambda session, project_id, *, rebuild=True: (
    rebuilds.append(rebuild), noted(session, project_id, rebuild=rebuild))[1])

  assert _put_back(client, bearer, pid, "paper.tex", first, first).status_code == 409
  assert project_autobuild._holds == {}
  assert _put_back(client, bearer, pid, "paper.tex", first, second).status_code == 200
  assert rebuilds == [False] and scheduled == []
  assert list(project_autobuild._holds[pid]) == [f"agent:{workspace.chat_id}"]

  # Someone's save meanwhile comes due and is put off to the turn's end.
  async def due_then_settled():
    assert project_autobuild._held(pid)
    scheduled.clear()
    project_autobuild.settle(pid, f"agent:{workspace.chat_id}")
  asyncio.run(due_then_settled())
  assert project_autobuild._holds == {} and scheduled == [pid]


def test_a_removed_members_agent_cannot_restore(client, auth, db, monkeypatch):
  import asyncio
  from app import agent_workspaces
  pid = _project(client, auth)["id"]
  _share(client, auth, pid)
  first = _save(client, auth, pid, "a.txt", "one\n")
  second = _save(client, auth, pid, "a.txt", "two\n", first)
  key, chat, _run = _room_key(db, pid, SHARED_ROLE.role, *SHARED_ROLE.tools)
  workspace = asyncio.run(agent_workspaces.prepare(chat.id))
  member = db.query(models.ProjectMember).filter_by(project_id=pid).first()
  workspace.author_key = f"member:{member.id}"
  member.role = "viewer"
  db.commit()
  monkeypatch.setitem(agent_workspaces._active, chat.id, workspace)
  refused = client.post(f"/api/projects/{pid}/restore", headers={"Authorization": f"Bearer {key}"}, json={
    "path": "a.txt", "revision": first, "expected_revision": second,
  })
  assert refused.status_code == 403, refused.text


# --- Codex in a project's room -------------------------------------------------


@pytest.mark.parametrize("room, followed", [("project edit", True), ("project read", False), ("app edit", False)])
def test_only_a_codex_agent_in_its_own_copy_runs_the_step_hook(tmp_path, monkeypatch, room, followed):
  from app import codex_sdk_runner
  from tests.test_codex_goal_brief_hook import _run_turn
  monkeypatch.setattr(codex_sdk_runner.shutil, "which", lambda _name: "/usr/bin/codex")
  kind, role = room.split()
  build = ProjectRoom.for_project if kind == "project" else Room.for_run
  trusted = []

  async def discovery(codex, sdk, cwd, config, hook_overrides, *, optional=()):
    trusted.extend([*hook_overrides, *optional])
    return config

  result, captured = _run_turn(
    monkeypatch, delegated=False, refresh=None, discovery=discovery,
    app_room=build(
      AgentRole(role, (), ""), chat_dir=tmp_path / "chat", scratch=tmp_path / "s",
      storage_dir=tmp_path / "files", outbox=tmp_path / "outbox",
    ),
  )
  assert result["error"] is None
  hook = [codex_sdk_runner._codex_owner_card_hook_override()] if followed else []
  assert trusted == hook
  launched = captured["config"].kwargs["launch_args_override"]
  assert [arg for arg in launched if arg.startswith("hooks.")] == hook


@pytest.mark.skipif(not _rooms_available(), reason="host cannot build rooms")
@pytest.mark.skipif(not shutil.which("codex"), reason="installed Codex is required")
@pytest.mark.parametrize("fails", [False, True])
def test_codexs_next_command_finds_what_its_last_one_restored(client, auth, db, tmp_path, monkeypatch, fails):
  """The installed Codex in a real room, against this server: a file it
  restores with one command is there to read and edit with the next, and so
  is what someone else saved meanwhile. When the step between them fails,
  the agent is told, and the file's history says when a later one made it."""
  import asyncio
  import json
  import uvicorn
  from app import agent_workspaces, codex_sdk_runner
  from app.main import app
  from tests.test_codex_goal_brief_hook import _stream
  from tests.test_codex_sdk_runner import _FakeBroadcast

  for name in ("CHAT_ID", "AGENT_TOKEN", "BASH_ENV", "ENV"):
    monkeypatch.delenv(name, raising=False)
  pid = _project(client, auth)["id"]
  _share(client, auth, pid)
  _save(client, auth, pid, "notes.md", "old\n")
  kept = _save(client, auth, pid, "plan.md", "the plan\n")
  assert client.delete(f"/api/projects/{pid}/file?path=plan.md", headers=auth).status_code in (200, 204)
  key, chat, _run = _room_key(db, pid, SHARED_ROLE.role, *SHARED_ROLE.tools, provider="codex")
  restore = json.dumps({"path": "plan.md", "revision": kept, "expected_revision": None})
  look = (
    'curl -sS -H "Authorization: Bearer $AGENT_TOKEN" '
    f'"$API_BASE_URL/api/projects/{pid}/history?path=plan.md"; echo; ls'
  )
  commands = [
    "curl -sS -H \"Authorization: Bearer $AGENT_TOKEN\" -H 'Content-Type: application/json' "
    f"-d '{restore}' $API_BASE_URL/api/projects/{pid}/restore; echo; ls",
    *([look] if fails else []),
    look,
    "cat plan.md notes.md && echo more >> plan.md",
  ]
  asked, steps = [], []

  async def model(scope, receive, send):
    body = b""
    while True:
      part = await receive()
      body += part.get("body", b"")
      if not part.get("more_body"):
        break
    asked.append(json.loads(body))
    n = len(asked)
    if n == 1:
      # Someone saves while the agent's first command is on its way.
      seen = (await asyncio.to_thread(client.get, f"/api/projects/{pid}/file?path=notes.md", headers=auth)).json()
      await asyncio.to_thread(_save, client, auth, pid, "notes.md", "new\n", seen["revision"])
    output = [{
      "id": f"tool-{n}", "type": "function_call", "status": "completed", "call_id": f"call-{n}",
      "name": "exec_command", "arguments": json.dumps({"cmd": commands[n - 1]}),
    }] if n <= len(commands) else [{
      "id": "reply", "type": "message", "role": "assistant", "status": "completed", "phase": "final_answer",
      "content": [{"type": "output_text", "text": "Done.", "annotations": [], "logprobs": []}],
    }]
    await send({"type": "http.response.start", "status": 200, "headers": [(b"content-type", b"text/event-stream")]})
    await send({"type": "http.response.body", "body": _stream(output, f"response-{n}", 10)})

  async def served(scope, receive, send):
    if scope["type"] == "http" and scope["path"].endswith("/notes"):
      steps.append(scope["path"])
      if fails and len(steps) == 1:
        await send({"type": "http.response.start", "status": 503, "headers": []})
        await send({"type": "http.response.body", "body": b"{}"})
        return
    at_model = scope["type"] == "http" and scope["path"] == f"{agent_roles.GATEWAY_PATH}/v1/responses"
    await (model if at_model else app)(scope, receive, send)

  async def scenario():
    server = uvicorn.Server(uvicorn.Config(served, host="0.0.0.0", port=0, lifespan="off", log_level="error"))
    serving = asyncio.create_task(server.serve())
    while not server.started:
      await asyncio.sleep(0.02)
    monkeypatch.setenv("PORT", str(server.servers[0].sockets[0].getsockname()[1]))
    try:
      async with agent_workspaces.session(chat.id) as workspace:
        outbox = tmp_path / "outbox"
        outbox.mkdir()
        room = ProjectRoom.for_project(
          SHARED_ROLE, chat_dir=tmp_path / "chat", scratch=tmp_path / "s",
          storage_dir=workspace.folder, outbox=outbox,
        )
        return await codex_sdk_runner.run_codex_sdk_turn(
          user_message="Bring plan.md back.", session_id=None, system_prompt="Work.",
          base_env={"PATH": os.environ["PATH"], "CHAT_ID": chat.id, **room.env(key)},
          cwd=str(room.cwd), chat_id=chat.id, bc=_FakeBroadcast(), pending_questions={}, db=None,
          provider_config_overrides=[], app_room=room,
        )
    finally:
      server.should_exit = True
      await serving

  result = asyncio.run(asyncio.wait_for(scenario(), timeout=90))
  assert result["error"] is None
  outputs = {
    item["call_id"]: item["output"].split("Output:\n", 1)[1].splitlines()
    for item in asked[-1]["input"] if item.get("type") == "function_call_output"
  }
  # During the restoring command its copy is left as it was.
  answer, *files = outputs["call-1"]
  assert json.loads(answer)["copy"] == agent_workspaces.RESTORED and files == ["notes.md"]
  told = ["has not confirmed the step after this command" in json.dumps(request["input"]) for request in asked]
  assert told[1] is fails
  looks = [
    (json.loads(answer)["copy_is_current"], files)
    for answer, *files in (outputs[f"call-{n}"] for n in range(2, len(commands)))
  ]
  assert looks == [*([(False, ["notes.md"])] if fails else []), (True, ["notes.md", "plan.md"])]
  assert outputs[f"call-{len(commands)}"] == ["the plan", "new"]
  assert client.get(f"/api/projects/{pid}/file?path=plan.md", headers=auth).json()["content"] == "the plan\nmore\n"
