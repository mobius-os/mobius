"""A project member's own assistant chats, opened in the ordinary embedded
chat (``routes/project_guest_chats``, ``routes/chat_embed``)."""

from __future__ import annotations

import asyncio
import uuid
from urllib.parse import urlsplit

import pytest

from app import models, project_guest_chats
from app.timeutil import now_naive_utc
from tests._member_roles import set_member_role


def _member(client, auth, role="editor", name="Sam", project=None):
  if project is None:
    project = client.post(
      "/api/projects", headers=auth, json={"name": "Shared", "template_id": "blank"},
    ).json()["id"]
  invite = client.post(
    f"/api/projects/{project}/invites", headers=auth, json={"invitee_name": name},
  ).json()
  body = client.post("/api/projects/invites/redeem", json={
    "invite": urlsplit(invite["join_url"]).fragment, "display_name": name,
  }).json()
  set_member_role(body["member_id"], role)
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
  # Opening the project again reopens the untouched blank rather than adding one.
  assert _start(client, project, sam)["id"] == chat["id"]

  session, headers = _open(client, project, chat["id"], sam)
  assert (session["chat_id"], session["role"], session["app_id"]) == (chat["id"], "participant", None)
  assert "chat:send" in session["operations"]
  detail = client.get(f"/api/chats/{chat['id']}", headers=headers)
  assert detail.status_code == 200, detail.text
  assert detail.json()["session_id"] is None
  # The owner's spend on a member's chat stays the owner's.
  assert "chat:usage" not in session["operations"]
  assert client.get(f"/api/chats/{chat['id']}/usage", headers=headers).status_code == 403
  # The session reaches its own chat only.
  _used(db, chat["id"])
  other = _start(client, project, sam)
  assert other["id"] != chat["id"]
  assert client.get(f"/api/chats/{other['id']}", headers=headers).status_code == 403


def test_new_chat_starts_as_many_chats_as_a_member_asks_for(client, auth, db):
  project, _member_id, sam = _member(client, auth)
  url = f"/api/projects/{project}/guest-chats"
  ids = [str(uuid.uuid4()) for _ in range(3)]
  started = [client.post(url, headers=sam, json={"id": chat_id}) for chat_id in ids]
  assert [(r.status_code, r.json()["id"], r.json()["has_messages"]) for r in started] == [(201, i, False) for i in ids]
  # A repeated request (its answer was lost) is the same chat, not a fourth.
  assert client.post(url, headers=sam, json={"id": ids[0]}).json()["id"] == ids[0]
  assert {row["id"] for row in client.get(url, headers=sam).json()} == set(ids)
  # One written in since says so, so New chat moves on to another.
  _used(db, ids[1])
  assert client.post(url, headers=sam, json={"id": ids[1]}).json()["has_messages"] is True


def test_a_request_repeated_before_the_first_answered_is_the_same_chat(client, auth, monkeypatch):
  project, _member_id, sam = _member(client, auth)
  url = f"/api/projects/{project}/guest-chats"
  chat_id = str(uuid.uuid4())
  create = project_guest_chats.create
  answers = []

  def overtaken(*args, **kwargs):
    monkeypatch.setattr(project_guest_chats, "create", create)
    answers.append(client.post(url, headers=sam, json={"id": chat_id}))
    return create(*args, **kwargs)

  monkeypatch.setattr(project_guest_chats, "create", overtaken)
  answers.append(client.post(url, headers=sam, json={"id": chat_id}))
  assert [(r.status_code, r.json()["id"]) for r in answers] == [(201, chat_id)] * 2
  assert [row["id"] for row in client.get(url, headers=sam).json()] == [chat_id]


def test_new_chat_never_reaches_someone_elses_chat_by_its_id(client, auth):
  project, _member_id, sam = _member(client, auth)
  _project, _other, kim = _member(client, auth, name="Kim", project=project)
  url = f"/api/projects/{project}/guest-chats"
  sams = _start(client, project, sam)["id"]
  owners = client.post(f"/api/projects/{project}/chats", headers=auth, json={"id": str(uuid.uuid4())}).json()["id"]
  assert client.post(url, headers=kim, json={"id": sams}).status_code == 409
  assert client.post(url, headers=kim, json={"id": owners}).status_code == 409
  assert client.post(f"/api/projects/{project}/chats", headers=auth, json={"id": sams}).status_code == 409
  # A deleted chat's id is not used again.
  assert client.delete(f"{url}/{sams}", headers=sam).status_code == 204
  assert client.post(url, headers=sam, json={"id": sams}).status_code == 409


def test_a_members_list_says_which_chats_they_never_wrote_in(client, auth, db):
  # The member's sidebar leaves untouched blanks out, as the Möbius sidebar does.
  project, _member_id, sam = _member(client, auth)
  used = _start(client, project, sam)
  assert used["has_messages"] is False
  _used(db, used["id"])
  blank = _start(client, project, sam)
  assert blank["id"] != used["id"]
  listed = {row["id"]: row["has_messages"] for row in client.get(f"/api/projects/{project}/guest-chats", headers=sam).json()}
  assert listed == {used["id"]: True, blank["id"]: False}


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


def test_to_the_owner_a_members_chat_does_not_exist(client, auth, db):
  project, _member_id, sam = _member(client, auth)
  private = _start(client, project, sam)
  _used(db, private["id"])
  owners = client.post(f"/api/projects/{project}/chats", headers=auth, json={})
  assert owners.status_code == 201, owners.text
  # The project list carries each project's chats: only the owner's own.
  listed = {
    c["id"]
    for p in client.get("/api/projects", headers=auth).json() if p["id"] == project
    for c in p["chats"]
  }
  assert owners.json()["id"] in listed
  assert private["id"] not in listed
  # Nor can the owner's agent claim work under a member's chat.
  claim = client.put(f"/api/projects/{project}/work-claim", headers=auth, json={"chat_id": private["id"], "summary": "x"})
  assert claim.status_code == 404, claim.text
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


def test_a_legacy_viewer_reads_shared_chats_but_cannot_start_one(client, auth):
  project, _sam_id, _sam = _member(client, auth)
  _project, _viewer_id, viewer = _member(client, auth, role="viewer", name="Vi", project=project)
  assert client.post(f"/api/projects/{project}/guest-chats", headers=viewer).status_code == 403


def test_members_have_no_roles_to_change(client, auth):
  project, sam_id, _sam = _member(client, auth)
  changed = client.patch(f"/api/projects/{project}/members/{sam_id}", headers=auth, json={"role": "viewer"})
  assert changed.status_code in (404, 405)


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


def test_leaving_ends_a_members_sessions_and_private_chats_as_removal_does(client, auth, db):
  project, sam_id, sam = _member(client, auth, name="Sam")
  _project, _kim_id, kim = _member(client, auth, name="Kim", project=project)
  private = _start(client, project, sam)
  _used(db, private["id"])
  shared = _start(client, project, sam)
  _share(client, project, shared["id"], sam)
  _session, headers = _open(client, project, private["id"], sam)

  assert client.post(f"/api/projects/{project}/member-access/leave", headers=sam).status_code == 204
  assert client.get(f"/api/chats/{private['id']}", headers=headers).status_code in (403, 404)
  db.expire_all()
  assert db.get(models.ProjectMember, sam_id).revoked_at is not None
  assert db.get(models.Chat, private["id"]).deleted_at is not None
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
  _p, _root, name, author_key, _joined = agent_workspaces._shared_project(chat["id"])
  assert (name, author_key) == ("Sam", f"member:{member_id}")

  monkeypatch.setattr(project_agent_access, "web_sentence", lambda room: "")
  monkeypatch.setattr(project_agent_access, "tools_prompt", lambda role, room: "")
  prompt = project_agent_access.system_prompt(
    project_agent_access.SHARED_ROLE, project_name="Shared", room=SimpleNamespace(data="/project"),
    custom=None, member="Sam",
  )
  assert "You are talking with Sam" in prompt and "owner does not read it" in prompt


def _owner_chat(db, project):
  import uuid
  from app.chat_writer import create_chat
  chat_id = str(uuid.uuid4())
  db.add(create_chat(id=chat_id, title="Mine", messages=[], pending_messages=[], project_id=project))
  db.commit()
  return chat_id


def _upload(chat_id, name="note.txt"):
  from pathlib import Path
  from app.config import get_settings
  folder = Path(get_settings().data_dir) / "chats" / chat_id / "uploads"
  folder.mkdir(parents=True, exist_ok=True)
  (folder / name).write_text("private")


def test_a_members_chat_files_reach_only_their_embedded_session(client, auth, db):
  project, _member_id, sam = _member(client, auth)
  chat = _start(client, project, sam)
  _share(client, project, chat["id"], sam)
  _upload(chat["id"])
  # Denied: the owner's own sign-in, for the member's uploads and media.
  for path in (f"/api/chats/{chat['id']}/uploads/note.txt", f"/api/chats/{chat['id']}/media/note.png"):
    assert client.get(path, headers=auth).status_code == 404, path
  assert client.post(f"/api/chats/{chat['id']}/media-token", headers=auth).status_code == 404
  # Allowed: the member, through their own embedded session's media link.
  _session, headers = _open(client, project, chat["id"], sam)
  media = client.post(f"/api/chats/{chat['id']}/media-token", headers=headers)
  assert media.status_code == 200, media.text
  served = client.get(f"/api/chats/{chat['id']}/uploads/note.txt?token={media.json()['token']}")
  assert served.status_code == 200 and served.content == b"private"
  # And the owner still reaches her own chat's files.
  own = _owner_chat(db, project)
  _upload(own)
  assert client.get(f"/api/chats/{own}/uploads/note.txt", headers=auth).status_code == 200


def test_a_members_chat_activity_is_not_the_owners(client, auth, db):
  from datetime import datetime
  project, _member_id, sam = _member(client, auth)
  chat = _start(client, project, sam)
  _share(client, project, chat["id"], sam)
  own = _owner_chat(db, project)
  for chat_id in (chat["id"], own):
    db.add(models.ChatRun(
      id=f"run-{chat_id}", chat_id=chat_id, provider="claude", status="running",
      started_at=datetime(2026, 12, 2, 10, 0, 0),
    ))
  db.commit()
  # Denied: the owner's run feed, agent notes, created apps and branches.
  feed = client.get("/api/chats/lifecycle-events?after_id=0&runs_after_id=0", headers=auth).json()
  assert {run["chat_id"] for run in feed["runs"]} == {own}
  scoped = client.get(
    f"/api/chats/lifecycle-events?after_id=0&runs_after_id=0&chat_id={chat['id']}", headers=auth,
  ).json()
  assert scoped["runs"] == [] and scoped["events"] == []
  for method, path, body in (
    ("GET", f"/api/projects/{project}/agent-messages?chat_id={chat['id']}", None),
    ("GET", f"/api/apps/chat-artifacts/{chat['id']}", None),
    ("POST", f"/api/apps/chat-artifacts/{chat['id']}/seen", {"touches": []}),
    ("POST", f"/api/chats/{chat['id']}/branch", {"through_id": "anything"}),
  ):
    response = client.request(method, path, headers=auth, json=body)
    assert response.status_code == 404, (method, path, response.status_code, response.text)
  # Allowed: the same views of the owner's own chat.
  assert client.get(f"/api/projects/{project}/agent-messages?chat_id={own}", headers=auth).status_code == 200
  assert client.get(f"/api/apps/chat-artifacts/{own}", headers=auth).status_code == 200


def test_only_the_member_deletes_their_chat_and_the_owner_cannot_recover_it(client, auth, db):
  project, _member_id, sam = _member(client, auth)
  chat = _start(client, project, sam)
  _share(client, project, chat["id"], sam)
  # Denied: the owner deleting it, or recovering it once the member did.
  assert client.delete(f"/api/chats/{chat['id']}", headers=auth).status_code == 404
  db.expire_all()
  assert db.get(models.Chat, chat["id"]).deleted_at is None
  assert client.delete(f"/api/projects/{project}/guest-chats/{chat['id']}", headers=sam).status_code == 204
  assert client.post(f"/api/chats/{chat['id']}/recover", headers=auth).status_code == 404
  db.expire_all()
  assert db.get(models.Chat, chat["id"]).deleted_at is not None
  # Allowed: the owner deletes and recovers her own chat as before.
  own = _owner_chat(db, project)
  assert client.delete(f"/api/chats/{own}", headers=auth).status_code == 204
  assert client.post(f"/api/chats/{own}/recover", headers=auth).status_code == 200


def test_deleting_and_recovering_a_project_tells_the_owner_only_of_her_own_chats(client, auth, db, monkeypatch):
  from app import project_guest_chats
  from app.broadcast import get_system_broadcast
  project, _member_id, sam = _member(client, auth)
  private = _start(client, project, sam)
  _used(db, private["id"])
  own = client.post(f"/api/projects/{project}/chats", headers=auth, json={}).json()["id"]
  published = []
  monkeypatch.setattr(get_system_broadcast(), "publish", published.append)

  assert client.delete(f"/api/projects/{project}", headers=auth).status_code == 204
  # The owner chose to bring back the people who joined by link.
  recovered = client.post(f"/api/projects/{project}/recover?link_access=keep", headers=auth)
  assert recovered.status_code == 200, recovered.text
  # The member's chat comes back with the project, unseen by the owner.
  db.expire_all()
  assert db.get(models.Chat, private["id"]).deleted_at is None
  assert [c["id"] for c in recovered.json()["chats"]] == [own]
  # The events name it, and the owner's stream leaves it out of every one.
  assert private["id"] in str(published)
  seen = [e for e in (project_guest_chats.owner_event(e, project_guest_chats.is_member_chat) for e in published) if e]
  assert private["id"] not in str(seen)
  assert {"chat_deleted", "chat_recovered", "project_deleted", "project_recovered"} <= {e["type"] for e in seen}
  assert own in str(seen)
  # Knowing its id doesn't get her the chat through an idempotent create.
  taken = client.post("/api/chats", headers=auth, json={"id": private["id"]})
  assert taken.status_code == 409, taken.text
  assert private["id"] not in taken.text
  assert client.get(f"/api/chats/{private['id']}", headers=auth).status_code == 404
  # Still allowed: the member reads their chat, and the owner's own create-by-id is idempotent.
  assert [c["id"] for c in client.get(f"/api/projects/{project}/guest-chats", headers=sam).json()] == [private["id"]]
  again = client.post("/api/chats", headers=auth, json={"id": own})
  assert again.status_code == 200 and again.json()["id"] == own


def test_a_removed_members_unpublished_edits_never_land(client, auth, db):
  from app import agent_workspaces
  from app.routes.projects import _project_root
  project, sam_id, sam = _member(client, auth, name="Sam")
  _p, kim_id, kim = _member(client, auth, name="Kim", project=project)
  assert client.put(f"/api/projects/{project}/file?path=notes.md", headers=auth,
                    json={"content": "plan\n", "expected_revision": None}).status_code == 200
  db.expire_all()
  root = _project_root(db.get(models.Project, project))

  def workspace(member_headers):
    ws = asyncio.run(agent_workspaces.prepare(_start(client, project, member_headers)["id"]))
    assert ws is not None
    return ws

  sam_ws, kim_ws = workspace(sam), workspace(kim)
  # Allowed: an editor's assistant publishes, credited to them.
  (sam_ws.folder / "notes.md").write_text("plan\nsam was here\n")
  asyncio.run(agent_workspaces.step(sam_ws, take_in=False))
  assert (root / "notes.md").read_text() == "plan\nsam was here\n"

  # Denied: edits not published before a removal.
  (kim_ws.folder / "notes.md").write_text("plan\nkim after removal\n")
  assert client.delete(f"/api/projects/{project}/members/{kim_id}", headers=auth).status_code == 204
  asyncio.run(agent_workspaces.step(kim_ws, take_in=False))
  assert (root / "notes.md").read_text() == "plan\nsam was here\n"
  assert not kim_ws.folder.exists()  # their copy went with them
  db.expire_all()
  actors = {row.actor_key for row in db.query(models.ProjectChange).filter_by(project_id=project)}
  assert f"member:{kim_id}" not in actors


def test_a_members_provider_switch_leaves_the_owners_default_alone(client, auth, db, monkeypatch):
  from app import providers
  monkeypatch.setattr(providers.CodexProvider, "check_auth", lambda self, d: None)
  project, _member_id, sam = _member(client, auth)
  chat = _start(client, project, sam)
  _session, headers = _open(client, project, chat["id"], sam)
  db.expire_all()
  before = db.query(models.Owner).first().provider
  switched = client.patch(f"/api/chats/{chat['id']}", headers=headers, json={"provider": "codex"})
  assert switched.status_code == 200, switched.text
  assert switched.json()["provider"] == "codex"
  db.expire_all()
  assert db.query(models.Owner).first().provider == before


def test_the_owners_search_never_finds_a_members_chat(client, auth, db):
  from app import transcript_rows
  project, _member_id, sam = _member(client, auth)
  member_chat = _start(client, project, sam)
  owner_chat = client.post("/api/chats", headers=auth, json={}).json()["id"]
  for chat_id in (member_chat["id"], owner_chat):
    chat = db.get(models.Chat, chat_id)
    transcript_rows.replace_all(db, chat, [{"role": "user", "content": "where do the zucchini go"}])
    # Even unhidden from the drawer, a member's chat is not the owner's.
    chat.agent_settings_json = {k: v for k, v in (chat.agent_settings_json or {}).items() if k != "drawer_hidden"}
  db.commit()
  found = {row["chat_id"] if "chat_id" in row else row["id"] for row in client.get("/api/chats/search?q=zucchini", headers=auth).json()}
  assert owner_chat in found
  assert member_chat["id"] not in found


def test_a_member_renames_their_own_chat_and_only_theirs(client, auth, db):
  project, _sam_id, sam = _member(client, auth, name="Sam")
  _project, _kim_id, kim = _member(client, auth, name="Kim", project=project)
  chat = _start(client, project, sam)
  _share(client, project, chat["id"], sam)
  renamed = client.patch(f"/api/projects/{project}/guest-chats/{chat['id']}", headers=sam, json={"title": " Beds "})
  assert renamed.status_code == 200, renamed.text
  assert (renamed.json()["title"], renamed.json()["shared"]) == ("Beds", True)
  db.expire_all()
  # A name the author chose is kept: the agent no longer retitles it.
  assert db.get(models.Chat, chat["id"]).title_locked is True
  assert client.patch(f"/api/projects/{project}/guest-chats/{chat['id']}", headers=kim, json={"title": "Mine"}).status_code == 404


def test_the_owner_shares_her_chat_and_members_only_read_it(client, auth, db):
  project, _sam_id, sam = _member(client, auth, name="Sam")
  own = _owner_chat(db, project)
  assert client.get(f"/api/projects/{project}/guest-chats", headers=sam).json() == []
  [row] = client.get(f"/api/projects/{project}/chats", headers=auth).json()
  assert row["shared"] is False
  # A member cannot share it, and cannot open it before she does.
  assert client.put(f"/api/projects/{project}/chats/{own}/sharing", headers=sam, json={"shared": True}).status_code in (401, 403)
  refused = client.post(
    f"/api/projects/{project}/guest-chats/{own}/embed-capability",
    headers=sam, json={"instance_id": "sam-instance-00001"},
  )
  assert refused.status_code == 404

  shared = client.put(f"/api/projects/{project}/chats/{own}/sharing", headers=auth, json={"shared": True})
  assert shared.status_code == 200, shared.text
  assert shared.json()["shared"] is True
  # The project itself reports it too, so the owner's sidebar offers Stop sharing.
  detail = client.get(f"/api/projects/{project}", headers=auth).json()
  assert [c["shared"] for c in detail["chats"] if c["id"] == own] == [True]
  assert client.get(f"/api/projects/{project}/chats", headers=auth).json()[0]["shared"] is True
  [listed] = client.get(f"/api/projects/{project}/guest-chats", headers=sam).json()
  assert (listed["id"], listed["mine"], listed["shared"]) == (own, False, True)

  session, headers = _open(client, project, own, sam, instance="sam-instance-00001")
  assert session["role"] == "reader"
  assert set(session["operations"]) == {"chat:read", "chat:stream", "chat:media"}
  assert client.get(f"/api/chats/{own}", headers=headers).status_code == 200
  assert client.post(f"/api/chats/{own}/messages", headers=headers, json={"content": "hi"}).status_code == 403
  # A member can neither rename, share nor delete the owner's chat.
  assert client.patch(f"/api/projects/{project}/guest-chats/{own}", headers=sam, json={"title": "x"}).status_code == 404
  assert client.delete(f"/api/projects/{project}/guest-chats/{own}", headers=sam).status_code == 404

  # Unsharing ends the reader's open session and the row leaves their list.
  client.put(f"/api/projects/{project}/chats/{own}/sharing", headers=auth, json={"shared": False})
  assert client.get(f"/api/chats/{own}", headers=headers).status_code == 403
  assert client.get(f"/api/projects/{project}/guest-chats", headers=sam).json() == []


@pytest.mark.parametrize("ending", ["removed", "left"])
def test_whoever_joins_after_everyone_left_does_not_see_chats_shared_before(client, auth, db, ending):
  project, sam_id, sam = _member(client, auth, name="Sam")
  _project, kim_id, _kim = _member(client, auth, name="Kim", project=project)
  own = _owner_chat(db, project)
  client.put(f"/api/projects/{project}/chats/{own}/sharing", headers=auth, json={"shared": True})

  assert client.delete(f"/api/projects/{project}/members/{kim_id}", headers=auth).status_code == 204
  # Sam is still there, so nothing changes for the two of them.
  assert [row["id"] for row in client.get(f"/api/projects/{project}/guest-chats", headers=sam).json()] == [own]
  if ending == "removed":
    ended = client.delete(f"/api/projects/{project}/members/{sam_id}", headers=auth)
  else:
    ended = client.post(f"/api/projects/{project}/member-access/leave", headers=sam)
  assert ended.status_code == 204, ended.text
  assert client.get(f"/api/projects/{project}/chats", headers=auth).json()[0]["shared"] is False

  _project, _mo_id, mo = _member(client, auth, name="Mo", project=project)
  assert client.get(f"/api/projects/{project}/guest-chats", headers=mo).json() == []
  refused = client.post(
    f"/api/projects/{project}/guest-chats/{own}/embed-capability",
    headers=mo, json={"instance_id": "mo-instance-000001"},
  )
  assert refused.status_code == 404


def test_the_update_ends_shares_left_in_projects_everyone_had_left(client, auth, db):
  from app.schema_migrations import _end_shares_of_left_projects
  left, sam_id, _sam = _member(client, auth, name="Sam")
  still_shared, _kim_id, _kim = _member(client, auth, name="Kim")
  never_shared = client.post("/api/projects", headers=auth, json={"name": "New", "template_id": "blank"}).json()["id"]
  chats = {project: _owner_chat(db, project) for project in (left, still_shared, never_shared)}
  shared_at = now_naive_utc()
  assert client.delete(f"/api/projects/{left}/members/{sam_id}", headers=auth).status_code == 204
  db.add_all(models.ProjectSharedChat(chat_id=chat, shared_at=shared_at) for chat in chats.values())
  since = _owner_chat(db, left)
  db.add(models.ProjectSharedChat(chat_id=since))
  db.commit()
  for _again in range(2):
    _end_shares_of_left_projects(db.get_bind())
    db.expire_all()
    # A share made while nobody was there is meant for whoever comes.
    assert {row.chat_id for row in db.query(models.ProjectSharedChat)} == {
      chats[still_shared], chats[never_shared], since,
    }


def test_a_chat_in_a_shared_project_cannot_be_filed_elsewhere(client, auth, db):
  # Its history holds what members wrote and it runs in the project's agent
  # room, so, as with taking it out, it stays in that project.
  project, _sam_id, sam = _member(client, auth, name="Sam")
  own = _owner_chat(db, project)
  client.put(f"/api/projects/{project}/chats/{own}/sharing", headers=auth, json={"shared": True})
  other = client.post("/api/projects", headers=auth, json={"name": "Other", "template_id": "blank"}).json()["id"]

  moved = client.put(f"/api/projects/{other}/chats/{own}/link", headers=auth)
  assert moved.status_code == 409, moved.text
  db.expire_all()
  assert db.get(models.Chat, own).project_id == project
  assert [row["id"] for row in client.get(f"/api/projects/{project}/guest-chats", headers=sam).json()] == [own]


def test_filing_a_chat_elsewhere_ends_its_old_share(client, auth, db):
  # A share was a decision about the source project's members: the
  # destination's members see the chat only if the owner shares it there.
  source = client.post("/api/projects", headers=auth, json={"name": "Source", "template_id": "blank"}).json()["id"]
  own = _owner_chat(db, source)
  db.add(models.ProjectSharedChat(chat_id=own))
  db.commit()
  destination, _kim_id, kim = _member(client, auth, name="Kim")

  moved = client.put(f"/api/projects/{destination}/chats/{own}/link", headers=auth)
  assert moved.status_code == 200, moved.text
  assert moved.json()["shared"] is False
  db.expire_all()
  assert db.get(models.ProjectSharedChat, own) is None
  assert client.get(f"/api/projects/{destination}/guest-chats", headers=kim).json() == []
  refused = client.post(
    f"/api/projects/{destination}/guest-chats/{own}/embed-capability",
    headers=kim, json={"instance_id": "kim-instance-00001"},
  )
  assert refused.status_code == 404


def _owner_open(client, project, chat_id, auth, instance="owner-reader-00001"):
  minted = client.post(
    f"/api/projects/{project}/member-chats/{chat_id}/embed-capability",
    headers=auth, json={"instance_id": instance},
  )
  if minted.status_code != 200:
    return minted, None
  exchanged = client.post(
    "/api/app-chat-embeds/session", json={"instance_id": instance},
    headers={"Authorization": f"Bearer {minted.json()['capability']}"},
  )
  assert exchanged.status_code == 200, exchanged.text
  session = exchanged.json()
  return session, {"Authorization": f"Bearer {session['token']}", "X-Mobius-Embed-Instance": instance}


def test_the_owner_reads_a_members_shared_chat_and_never_a_private_one(client, auth, db):
  project, _sam_id, sam = _member(client, auth, name="Sam")
  chat = _start(client, project, sam)
  # Private: not listed, and no reader grant.
  assert client.get(f"/api/projects/{project}/member-chats", headers=auth).json() == []
  refused, _ = _owner_open(client, project, chat["id"], auth)
  assert refused.status_code == 404
  # A member may not use the owner's list.
  assert client.get(f"/api/projects/{project}/member-chats", headers=sam).status_code in (401, 403)

  _share(client, project, chat["id"], sam)
  [listed] = client.get(f"/api/projects/{project}/member-chats", headers=auth).json()
  assert (listed["id"], listed["author"], listed["mine"]) == (chat["id"], "Sam", False)
  session, headers = _owner_open(client, project, chat["id"], auth)
  assert (session["role"], session["app_id"]) == ("reader", None)
  assert set(session["operations"]) == {"chat:read", "chat:stream", "chat:media"}
  assert client.get(f"/api/chats/{chat['id']}", headers=headers).status_code == 200
  assert client.post(f"/api/chats/{chat['id']}/messages", headers=headers, json={"content": "hi"}).status_code == 403
  # Her ordinary token still finds no such chat: only the reader view reads it.
  assert client.get(f"/api/chats/{chat['id']}", headers=auth).status_code == 404
  # The session reaches only that chat, never the member's private ones.
  _used(db, chat["id"])
  other = _start(client, project, sam)
  assert other["id"] != chat["id"]
  assert client.get(f"/api/chats/{other['id']}", headers=headers).status_code == 403

  # Unsharing ends her view at once.
  _share(client, project, chat["id"], sam, shared=False)
  assert client.get(f"/api/chats/{chat['id']}", headers=headers).status_code == 403
  assert client.get(f"/api/projects/{project}/member-chats", headers=auth).json() == []


def test_members_hear_when_the_owner_renames_deletes_or_recovers_a_chat_she_shared(client, auth, db, monkeypatch):
  from app import project_feed
  project, _sam_id, _sam = _member(client, auth, name="Sam")
  shared = _owner_chat(db, project)
  private = _owner_chat(db, project)
  client.put(f"/api/projects/{project}/chats/{shared}/sharing", headers=auth, json={"shared": True})
  touched = []
  monkeypatch.setattr(project_feed, "touch", lambda project_id, *topics: touched.append((project_id, topics)))

  assert client.patch(f"/api/chats/{shared}", headers=auth, json={"title": "Renamed"}).status_code == 200
  assert touched == [(project, ("chats",))]
  touched.clear()
  assert client.delete(f"/api/chats/{shared}", headers=auth).status_code == 204
  assert touched == [(project, ("chats",))]
  touched.clear()
  assert client.post(f"/api/chats/{shared}/recover", headers=auth).status_code == 200
  assert touched == [(project, ("chats",))]

  # A chat she never shared is not the members' business.
  touched.clear()
  assert client.patch(f"/api/chats/{private}", headers=auth, json={"title": "Mine"}).status_code == 200
  assert client.delete(f"/api/chats/{private}", headers=auth).status_code == 204
  assert touched == []


def test_a_member_deleting_their_own_chat_tells_the_project_once(client, auth, monkeypatch):
  from app import project_feed
  project, _sam_id, sam = _member(client, auth, name="Sam")
  chat = _start(client, project, sam)
  touched = []
  monkeypatch.setattr(project_feed, "touch", lambda project_id, *topics: touched.append((project_id, topics)))
  assert client.delete(f"/api/projects/{project}/guest-chats/{chat['id']}", headers=sam).status_code == 204
  assert touched == [(project, ("chats",))]


def test_a_members_message_waits_while_the_owners_mobius_is_busy(client, auth, db, monkeypatch):
  """At half the container's processes a member's room starts nothing: the
  message is held and continues by itself, while the owner's still runs."""
  import pytest
  from app import agent_admission, chat as chat_mod
  from app.resource_pressure import assess_resource_pressure
  tasks = 600

  def status(_data_dir):
    facts = {"processes": {"available": True, "current_tasks": tasks, "limit_tasks": 1000}}
    return {"facts": facts, "pressure": assess_resource_pressure(facts)}
  monkeypatch.setattr(agent_admission, "resource_status", status)
  monkeypatch.setattr(agent_admission, "START_HOLDS", agent_admission.TurnStartHolds())
  project, _member_id, sam = _member(client, auth)
  hers = _start(client, project, sam)["id"]
  owners = client.post(f"/api/projects/{project}/chats", headers=auth, json={}).json()["id"]

  def admit(chat):
    return asyncio.run(chat_mod._admit_run(chat, "run", owner_turn=True))
  with pytest.raises(agent_admission.AgentTurnDeferred) as held:
    admit(hers)
  assert held.value.resource in models.RESOURCE_PARK_REASONS
  assert "busy" in str(held.value) and "600" not in str(held.value)
  admit(owners)[0].release()

  # The same question decides when the waiting message continues.
  asked = []

  async def deferral(_data_dir, **options):
    asked.append(options["guest_room"])
    return None
  monkeypatch.setattr(chat_mod, "agent_turn_deferral", deferral)
  monkeypatch.setattr(chat_mod, "_schedule_continuation", lambda **_kw: None)
  now = chat_mod.datetime.now(chat_mod.UTC).replace(tzinfo=None)
  for chat in (hers, owners):
    db.add(models.ChatRun(
      id=f"busy-{chat}", chat_id=chat, status="parked", park_reason="processes",
      parked_until=now - chat_mod.timedelta(minutes=1),
    ))
  db.commit()
  try:
    asyncio.run(chat_mod.sweep_reset_parks(db))
    assert sorted(asked) == [False, True]
  finally:
    for chat in (hers, owners):
      chat_mod.discard_starting(chat)
