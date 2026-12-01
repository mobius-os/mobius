"""A project member's own assistant chats, opened in the ordinary embedded
chat (``routes/project_guest_chats``, ``routes/chat_embed``)."""

from __future__ import annotations

import asyncio
from urllib.parse import urlsplit

from app import models


def _member(client, auth, role="editor", name="Sam", project=None):
  if project is None:
    project = client.post(
      "/api/projects", headers=auth, json={"name": "Shared", "template_id": "blank"},
    ).json()["id"]
  invite = client.post(
    f"/api/projects/{project}/invites", headers=auth, json={"invitee_name": name, "role": role},
  ).json()
  body = client.post("/api/projects/invites/redeem", json={
    "invite": urlsplit(invite["join_url"]).fragment, "display_name": name,
  }).json()
  return project, body["member_id"], {"Authorization": f"Bearer {body['access_token']}"}


def _start(client, project, headers):
  response = client.post(f"/api/projects/{project}/guest-chats", headers=headers)
  assert response.status_code == 201, response.text
  return response.json()


def _used(db, chat_id):
  db.get(models.Chat, chat_id).has_messages = True
  db.commit()


def _share(client, project, chat_id, headers, shared=True):
  return client.patch(f"/api/projects/{project}/guest-chats/{chat_id}", headers=headers, json={"shared": shared})


def _open(client, project, chat_id, headers, instance="guest-instance-0001"):
  """Mint and exchange, as the embedded chat frame does: (session, headers)."""
  minted = client.post(
    f"/api/projects/{project}/guest-chats/{chat_id}/embed-capability",
    headers=headers, json={"instance_id": instance},
  )
  assert minted.status_code == 200, minted.text
  exchanged = client.post(
    "/api/app-chat-embeds/session", json={"instance_id": instance},
    headers={"Authorization": f"Bearer {minted.json()['capability']}"},
  )
  assert exchanged.status_code == 200, exchanged.text
  session = exchanged.json()
  return session, {
    "Authorization": f"Bearer {session['token']}", "X-Mobius-Embed-Instance": instance,
  }


def test_a_member_opens_their_own_chat_in_the_ordinary_embedded_chat(client, auth, db):
  project, _member_id, sam = _member(client, auth)
  chat = _start(client, project, sam)
  assert (chat["mine"], chat["shared"], chat["author"]) == (True, False, "Sam")
  # New again reopens the untouched blank rather than stacking another.
  assert _start(client, project, sam)["id"] == chat["id"]

  session, headers = _open(client, project, chat["id"], sam)
  assert (session["chat_id"], session["role"], session["app_id"]) == (chat["id"], "participant", None)
  assert "chat:send" in session["operations"]
  detail = client.get(f"/api/chats/{chat['id']}", headers=headers)
  assert detail.status_code == 200, detail.text
  assert detail.json()["session_id"] is None
  # The session reaches its own chat only.
  _used(db, chat["id"])
  other = _start(client, project, sam)
  assert other["id"] != chat["id"]
  assert client.get(f"/api/chats/{other['id']}", headers=headers).status_code == 403


def test_a_members_chat_is_private_until_shared_and_then_read_only(client, auth):
  project, _sam_id, sam = _member(client, auth, name="Sam")
  _project, _kim_id, kim = _member(client, auth, name="Kim", project=project)
  chat = _start(client, project, sam)

  assert client.get(f"/api/projects/{project}/guest-chats", headers=kim).json() == []
  refused = client.post(
    f"/api/projects/{project}/guest-chats/{chat['id']}/embed-capability",
    headers=kim, json={"instance_id": "kim-instance-00001"},
  )
  assert refused.status_code == 404

  assert _share(client, project, chat["id"], sam).json()["shared"] is True
  [listed] = client.get(f"/api/projects/{project}/guest-chats", headers=kim).json()
  assert (listed["id"], listed["mine"], listed["author"]) == (chat["id"], False, "Sam")

  session, headers = _open(client, project, chat["id"], kim, instance="kim-instance-00001")
  assert session["role"] == "reader"
  assert set(session["operations"]) == {"chat:read", "chat:stream", "chat:media"}
  assert client.get(f"/api/chats/{chat['id']}", headers=headers).status_code == 200
  sent = client.post(f"/api/chats/{chat['id']}/messages", headers=headers, json={"content": "hi"})
  assert sent.status_code == 403
  # Only the author shares or deletes it.
  assert _share(client, project, chat["id"], kim, shared=False).status_code == 404
  assert client.delete(f"/api/projects/{project}/guest-chats/{chat['id']}", headers=kim).status_code == 404

  # Unsharing ends the reader's open session at once.
  _share(client, project, chat["id"], sam, shared=False)
  assert client.get(f"/api/chats/{chat['id']}", headers=headers).status_code == 403


def test_to_the_owner_a_members_chat_does_not_exist(client, auth):
  project, _member_id, sam = _member(client, auth)
  chat = _start(client, project, sam)
  _share(client, project, chat["id"], sam)
  for method, path, body in (
    ("GET", f"/api/chats/{chat['id']}", None),
    ("PATCH", f"/api/chats/{chat['id']}", {"title": "Mine now"}),
    ("PUT", f"/api/chats/{chat['id']}", {"messages": []}),
    ("POST", f"/api/chats/{chat['id']}/messages", {"content": "hello"}),
    ("GET", f"/api/chat-logs/{chat['id']}", None),
  ):
    response = client.request(method, path, headers=auth, json=body)
    assert response.status_code == 404, (method, path, response.status_code)
  listed = client.get("/api/chats?include_app_chats=true", headers=auth).json()
  rows = listed if isinstance(listed, list) else listed.get("chats", listed.get("items", []))
  assert chat["id"] not in {row["id"] for row in rows}
  logs = client.get("/api/chat-logs", headers=auth).json()
  assert chat["id"] not in str(logs)
  assert chat["id"] not in {c["id"] for c in client.get(f"/api/projects/{project}/chats", headers=auth).json()}
  # A member's own Möbius session can't reach the guest routes as the owner.
  assert client.get(f"/api/projects/{project}/guest-chats", headers=auth).status_code == 403


def test_a_member_cannot_unhide_their_chat_by_resetting_its_settings(client, auth, db):
  project, _member_id, sam = _member(client, auth)
  chat = _start(client, project, sam)
  _session, headers = _open(client, project, chat["id"], sam)
  reset = client.patch(f"/api/chats/{chat['id']}", headers=headers, json={"clear_agent_settings": True})
  assert reset.status_code == 200, reset.text
  db.expire_all()
  assert db.get(models.Chat, chat["id"]).agent_settings_json["drawer_hidden"] is True


def test_a_members_questions_never_notify_the_owner(client, auth, db):
  from app.owner_input import notify_owner_input_card
  project, _member_id, sam = _member(client, auth)
  chat = _start(client, project, sam)
  before = db.query(models.Notification).count()
  asyncio.run(notify_owner_input_card(chat["id"], "question-1", [{"question": "Which bed?"}]))
  db.expire_all()
  assert db.query(models.Notification).count() == before


def test_a_viewer_reads_shared_chats_but_cannot_start_or_write(client, auth):
  project, sam_id, sam = _member(client, auth)
  _project, _viewer_id, viewer = _member(client, auth, role="viewer", name="Vi", project=project)
  assert client.post(f"/api/projects/{project}/guest-chats", headers=viewer).status_code == 403

  chat = _start(client, project, sam)
  _session, headers = _open(client, project, chat["id"], sam)
  # Demoted to viewer: their open session stops writing; reopening reads only.
  assert client.patch(f"/api/projects/{project}/members/{sam_id}", headers=auth, json={"role": "viewer"}).status_code == 200
  assert client.get(f"/api/chats/{chat['id']}", headers=headers).status_code == 403
  reopened, _headers = _open(client, project, chat["id"], sam, instance="guest-instance-0002")
  assert reopened["role"] == "reader"


def test_removing_a_member_ends_their_sessions_and_private_chats(client, auth, db):
  project, sam_id, sam = _member(client, auth, name="Sam")
  _project, _kim_id, kim = _member(client, auth, name="Kim", project=project)
  private = _start(client, project, sam)
  _used(db, private["id"])
  shared = _start(client, project, sam)
  _share(client, project, shared["id"], sam)
  _session, headers = _open(client, project, private["id"], sam)

  assert client.delete(f"/api/projects/{project}/members/{sam_id}", headers=auth).status_code == 204
  assert client.get(f"/api/chats/{private['id']}", headers=headers).status_code in (403, 404)
  db.expire_all()
  assert db.get(models.Chat, private["id"]).deleted_at is not None
  # What they shared stays readable to the others.
  assert [c["id"] for c in client.get(f"/api/projects/{project}/guest-chats", headers=kim).json()] == [shared["id"]]


def test_a_members_chat_runs_only_while_they_may_edit_and_the_project_is_confined(client, auth, db):
  from app import project_guest_chats
  project, sam_id, sam = _member(client, auth)
  chat = _start(client, project, sam)
  may_start, member = project_guest_chats.turn_author(db, chat["id"], confined=True)
  assert (may_start, member.display_name) == (True, "Sam")
  # Never as the owner's own full-access agent.
  assert project_guest_chats.turn_author(db, chat["id"], confined=False)[0] is False
  client.delete(f"/api/projects/{project}/members/{sam_id}", headers=auth)
  db.expire_all()
  assert project_guest_chats.turn_author(db, chat["id"], confined=True)[0] is False
  # Anyone else's chat is untouched by the rule.
  assert project_guest_chats.turn_author(db, "not-a-member-chat", confined=False) == (True, None)


def test_a_member_from_their_own_mobius_uses_their_own_assistant(client, auth, db):
  project, member_id, sam = _member(client, auth)
  db.get(models.ProjectMember, member_id).handle = "sam"
  db.commit()
  assert client.get(f"/api/projects/{project}/guest-chats", headers=sam).status_code == 403


def test_deleting_a_chat_tells_the_owner_nothing(client, auth, db):
  project, _member_id, sam = _member(client, auth)
  chat = _start(client, project, sam)
  before = db.query(models.Notification).count()
  assert client.delete(f"/api/projects/{project}/guest-chats/{chat['id']}", headers=sam).status_code == 204
  db.expire_all()
  assert db.get(models.Chat, chat["id"]).deleted_at is not None
  assert db.query(models.Notification).count() == before
  assert client.get(f"/api/projects/{project}/guest-chats", headers=sam).json() == []


def test_a_members_agent_is_told_whom_it_serves_and_credits_them(client, auth, db, monkeypatch):
  from types import SimpleNamespace
  from app import agent_workspaces, project_agent_access
  project, member_id, sam = _member(client, auth)
  chat = _start(client, project, sam)
  _p, _root, name, author_key = agent_workspaces._shared_project(chat["id"])
  assert (name, author_key) == ("Sam", f"member:{member_id}")

  monkeypatch.setattr(project_agent_access, "web_sentence", lambda room: "")
  monkeypatch.setattr(project_agent_access, "tools_prompt", lambda role, room: "")
  prompt = project_agent_access.system_prompt(
    project_agent_access.SHARED_ROLE, project_name="Shared", room=SimpleNamespace(data="/project"),
    context="", custom=None, member="Sam",
  )
  assert "You are talking with Sam" in prompt and "owner does not read it" in prompt


def test_upgrading_rebuilds_the_embed_grant_table_for_members(tmp_path):
  from sqlalchemy import create_engine, inspect, text
  from app.schema_migrations import _let_project_members_embed_chats
  eng = create_engine(f"sqlite:///{tmp_path / 'old.db'}")
  with eng.begin() as conn:
    conn.execute(text("CREATE TABLE apps (id INTEGER PRIMARY KEY)"))
    conn.execute(text("CREATE TABLE chats (id VARCHAR(64) PRIMARY KEY)"))
    conn.execute(text("CREATE TABLE project_members (id VARCHAR(64) PRIMARY KEY)"))
    conn.execute(text(
      "CREATE TABLE chat_embed_grants (id INTEGER PRIMARY KEY, token_hash VARCHAR(64) NOT NULL, "
      "app_id INTEGER NOT NULL, app_nonce VARCHAR(64) NOT NULL, chat_id VARCHAR(64) NOT NULL)"
    ))
    conn.execute(text("INSERT INTO chat_embed_grants VALUES (1, 'h', 1, 'n', 'c')"))
  _let_project_members_embed_chats(eng)
  _let_project_members_embed_chats(eng)  # idempotent
  columns = {c["name"]: c for c in inspect(eng).get_columns("chat_embed_grants")}
  assert columns["app_id"]["nullable"] and "project_member_id" in columns
  with eng.connect() as conn:
    assert conn.execute(text("SELECT COUNT(*) FROM chat_embed_grants")).scalar() == 0
