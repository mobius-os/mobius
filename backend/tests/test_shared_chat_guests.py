"""Sharing a chat with a person: invitations, the guest's pass and session, and its limits.

A guest writes in the owner's own chat through a chat-only embedded session
(``chat_shares``, ``routes/chat_shares``). These tests hold the boundary:
only the owner shares, only ordinary chats are shared, an invitation is spent
once, the session reaches exactly one chat and a few operations, a guest is
never the owner, and removal, deletion or the owner's sign-out ends it at
once, open streams included.
"""
from __future__ import annotations

import uuid
from datetime import timedelta
from urllib.parse import urlsplit

import pytest

from app import auth as auth_mod
from app import chat_shares, chat_writer, guest_responses, models, owner_typed_messages, transcript_rows
from app.chat_writer import StartTurn, get_writer
from app.deps import chat_embed_owner_reader, chat_embed_session_is_active
from app.routes import chat_shares as routes
from app.routes import chats_stream


@pytest.fixture(autouse=True)
def _directory(monkeypatch):
  """No account service or other Möbius in tests: the owner is @olivia and
  every delivery provably fails, so the owner gets a join link."""
  async def handle(_db, _owner):
    return "olivia"

  async def deliver(*_args):
    return "failed"

  monkeypatch.setattr(routes, "_owner_handle", handle)
  monkeypatch.setattr(chat_shares, "deliver", deliver)
  # Every test client joins from one address: each test starts its own minute.
  routes.join_limiter.reset()


def _invite(client, auth, chat_id, handle="alice"):
  res = client.post(f"/api/chat-shares/{chat_id}/people", headers=auth, json={"handle": handle})
  assert res.status_code == 200, res.text
  return res.json()


def _secret(invited):
  return urlsplit(invited["join_url"]).fragment


def _join(client, secret, key=None):
  return client.post("/api/chat-guests/join", json={"secret": secret, **({"key": key} if key else {})})


def _open(client, guest_pass, instance="guest-instance-0001"):
  minted = client.post("/api/chat-guests/embed-capability", json={"instance_id": instance},
                       headers={"Authorization": f"Bearer {guest_pass}"})
  assert minted.status_code == 200, minted.text
  exchanged = client.post("/api/app-chat-embeds/session", json={"instance_id": instance},
                          headers={"Authorization": f"Bearer {minted.json()['capability']}"})
  assert exchanged.status_code == 200, exchanged.text
  session = exchanged.json()
  return session, {"Authorization": f"Bearer {session['token']}", "X-Mobius-Embed-Instance": instance}


@pytest.fixture
def guest(client, auth, chat):
  invited = _invite(client, auth, chat.id)
  joined = _join(client, _secret(invited), key="k" * 32)
  assert joined.status_code == 200, joined.text
  session, headers = _open(client, joined.json()["pass"])
  return {"pass": joined.json()["pass"], "session": session, "headers": headers,
          "member": invited["invited"], "secret": _secret(invited)}


def _other_chat(db):
  other = chat_writer.create_chat(id=str(uuid.uuid4()), title="Private", messages=[
    {"role": "user", "content": "my private thing", "ts": 1},
  ], agent_settings_json={"model": "claude-opus-4-8"})
  db.add(other)
  db.commit()
  return other


# -- Only the owner shares, only ordinary chats --------------------------------------

def test_inviting_lists_the_person_and_offers_a_one_use_join_link_when_delivery_fails(client, auth, chat):
  invited = _invite(client, auth, chat.id)
  assert invited["delivery"] == "failed"
  assert invited["join_url"].split("#")[0].endswith("/join-chat")
  assert [(p["handle"], p["kind"], p["state"]) for p in invited["people"]] == [("@alice", "link", "invited")]
  assert invited["listed_as_shared"] is True
  again = client.post(f"/api/chat-shares/{chat.id}/people", headers=auth, json={"handle": "@Alice"})
  assert again.status_code == 409
  own = client.post(f"/api/chat-shares/{chat.id}/people", headers=auth, json={"handle": "olivia"})
  assert own.status_code == 400


def test_only_the_owners_own_session_shares_a_chat(client, chat, db):
  owner = db.query(models.Owner).first()
  db.add(models.ChatRun(id="agent-run", chat_id=chat.id, status="running"))
  db.commit()
  agent = auth_mod.create_agent_token(chat_id=chat.id, owner_username=owner.username,
                                      token_epoch=owner.token_epoch, run_id="agent-run",
                                      expires_delta=timedelta(minutes=5))
  res = client.post(f"/api/chat-shares/{chat.id}/people", json={"handle": "alice"},
                    headers={"Authorization": f"Bearer {agent}"})
  assert res.status_code == 403
  assert db.get(models.ChatShare, chat.id) is None


@pytest.mark.parametrize("kind", ["project", "app", "helper", "hidden"])
def test_a_project_app_helper_or_hidden_chat_is_refused(client, auth, chat, db, kind):
  if kind == "hidden":
    chat.agent_settings_json = {**(chat.agent_settings_json or {}), "drawer_hidden": True}
  elif kind == "app":
    app = models.App(name="A", slug="a", token_nonce="n", source_dir="/tmp/a")
    db.add(app)
    db.flush()
    chat.created_by_app_id = app.id
  elif kind == "helper":
    db.add(models.Delegation(
      id="d1", parent_chat_id=str(uuid.uuid4()), parent_root_run_id="root", task_key="t",
      child_chat_id=chat.id, provider="claude", scope="write", cwd="/data", prompt_sha256="fixture",
    ))
  else:
    project = client.post("/api/projects", headers=auth, json={"name": "P", "template_id": "blank"}).json()
    chat.project_id = project["id"]
  db.commit()
  res = client.post(f"/api/chat-shares/{chat.id}/people", headers=auth, json={"handle": "alice"})
  assert res.status_code in (404, 409), res.text
  assert db.get(models.ChatShare, chat.id) is None


# -- Invitations are spent once -------------------------------------------------------

def test_an_invitation_is_spent_once_and_a_lost_answer_is_repeatable_with_its_key(client, auth, chat):
  secret = _secret(_invite(client, auth, chat.id))
  first = _join(client, secret, key="k" * 32)
  assert first.status_code == 200 and first.json()["handle"] == "@alice"
  assert _join(client, secret).status_code == 410
  assert _join(client, secret, key="x" * 32).status_code == 410
  again = _join(client, secret, key="k" * 32)
  assert again.status_code == 200 and again.json()["chat_id"] == chat.id


def test_an_expired_revoked_or_removed_persons_invitation_is_refused(client, auth, chat, db):
  secret = _secret(_invite(client, auth, chat.id))
  # The join link carries a fresh secret (the delivered one is revoked).
  row = db.query(models.ChatShareInvite).filter(models.ChatShareInvite.revoked_at.is_(None)).one()
  row.expires_at = row.created_at - timedelta(seconds=1)
  db.commit()
  assert _join(client, secret).status_code == 410
  member = db.query(models.ChatShareMember).one()
  link = client.post(f"/api/chat-shares/{chat.id}/people/{member.id}/join-link", headers=auth).json()
  fresh = urlsplit(link["join_url"]).fragment
  # A new join link retires the earlier one.
  assert _join(client, secret).status_code == 410
  client.delete(f"/api/chat-shares/{chat.id}/people/{member.id}", headers=auth)
  assert _join(client, fresh).status_code == 410


def test_someone_who_joined_by_link_can_be_sent_a_new_one(client, auth, chat, guest):
  """Their pass lives in one browser tab, so closing it needs a way back."""
  path = f"/api/chat-shares/{chat.id}/people/{guest['member']}/join-link"
  link = client.post(path, headers=auth)
  assert link.status_code == 200, link.text
  joined = _join(client, urlsplit(link.json()["join_url"]).fragment)
  assert joined.status_code == 200, joined.text
  _session, headers = _open(client, joined.json()["pass"], "guest-instance-0002")
  assert client.get(f"/api/chats/{chat.id}", headers=headers).status_code == 200
  # Someone removed is invited again instead.
  client.delete(f"/api/chat-shares/{chat.id}/people/{guest['member']}", headers=auth)
  assert client.post(path, headers=auth).status_code in (404, 409)


def test_someone_who_joined_through_their_own_mobius_gets_no_join_link(client, auth, chat, db, guest):
  member = db.get(models.ChatShareMember, guest["member"])
  member.kind = "handle"
  db.commit()
  res = client.post(f"/api/chat-shares/{chat.id}/people/{member.id}/join-link", headers=auth)
  assert res.status_code == 409
  db.refresh(member)
  assert member.kind == "handle"


# -- The guest's session: one chat, a few operations, never the owner ------------------

def test_a_guest_reads_and_writes_the_chat_and_their_message_is_stamped_as_theirs(client, chat, db, guest, monkeypatch):
  read = client.get(f"/api/chats/{chat.id}", headers=guest["headers"])
  assert read.status_code == 200, read.text
  monkeypatch.setattr(chats_stream, "is_chat_running", lambda _id: True)
  sent = client.post(f"/api/chats/{chat.id}/messages", headers=guest["headers"],
                     json={"content": "hello from alice", "cid": "2f097cd3-55fe-5ab9-a6e8-c8311fd04808",
                           "_author": {"role": "owner", "handle": "@olivia", "member": None}})
  assert sent.status_code in (200, 202), sent.text
  db.expire_all()
  row = next(m for m in db.get(models.Chat, chat.id).pending_messages if m["cid"] == "2f097cd3-55fe-5ab9-a6e8-c8311fd04808")
  assert row["_author"] == {"role": "guest", "handle": "@alice", "member": guest["member"]}
  assert owner_typed_messages.STAMP not in row and "_owner_input_at" not in row


def test_a_guest_session_reaches_no_other_chat_and_no_owner_route(client, chat, db, guest):
  other = _other_chat(db)
  headers = guest["headers"]
  for method, path in (
    ("get", f"/api/chats/{other.id}"),
    ("post", f"/api/chats/{other.id}/messages"),
    ("get", "/api/chats"),
    ("get", f"/api/chats/{chat.id}/usage"),
    ("patch", f"/api/chats/{chat.id}"),
    ("get", "/api/auth/providers/status"),
    ("get", f"/api/chat-shares/{chat.id}"),
    ("post", f"/api/chat-shares/{chat.id}/people"),
    ("get", "/api/settings"),
    ("get", "/api/search?q=private"),
  ):
    res = getattr(client, method)(path, headers=headers, **({"json": {"content": "x"}} if method != "get" else {}))
    assert res.status_code in (401, 403, 404, 405), (method, path, res.status_code)
  # The pass itself opens nothing but new sessions of its own chat.
  pass_headers = {"Authorization": f"Bearer {guest['pass']}"}
  for path in (f"/api/chats/{chat.id}", "/api/chats", f"/api/chats/{other.id}"):
    assert client.get(path, headers=pass_headers).status_code in (401, 403)


def test_a_guests_grant_is_never_the_owners_reader_view(db, guest):
  grant = db.query(models.ChatEmbedGrant).filter(
    models.ChatEmbedGrant.chat_share_member_id == guest["member"],
  ).first()
  assert grant is not None and grant.role == "guest"
  assert not chat_embed_owner_reader(grant)
  assert set(grant.operations_json) == {
    "chat:read", "chat:stream", "chat:send", "chat:stop", "chat:uploads", "chat:media",
  }


def test_a_guests_message_can_never_be_cited_as_the_owners_approval(client, chat, db, guest):
  member = db.get(models.ChatShareMember, guest["member"])
  get_writer().submit(StartTurn(
    chat_id=chat.id, run_token="g-run", author={"role": "guest", "handle": member.handle, "member": member.id},
    user_msg={"role": "user", "content": "Yes, merge it.", "ts": 1, "cid": "yes"},
  )).result(timeout=5)
  db.expire_all()
  owner = db.query(models.Owner).first()
  from fastapi import HTTPException
  from app.deps import Principal
  agent = Principal(owner=owner, app_id=None, chat_id=chat.id, run_id="g-run")
  with pytest.raises(HTTPException) as refused:
    owner_typed_messages.verify(db, agent, owner_typed_messages.OwnerMessageCitation(chat_id=chat.id, cid="yes"))
  assert refused.value.status_code == 403
  assert transcript_rows.read_all(db, chat.id)[0]["_author"]["role"] == "guest"


# -- Ending access is immediate ---------------------------------------------------------

def test_removing_a_person_ends_their_session_and_open_stream_at_once(client, auth, chat, guest):
  session_id = guest["session"]["token"]
  from app.auth import decode_access_token
  embed_session = decode_access_token(session_id)["embed_session"]
  assert chat_embed_session_is_active(embed_session)
  client.delete(f"/api/chat-shares/{chat.id}/people/{guest['member']}", headers=auth)
  assert not chat_embed_session_is_active(embed_session)
  assert client.get(f"/api/chats/{chat.id}", headers=guest["headers"]).status_code in (401, 403)
  assert client.post("/api/chat-guests/embed-capability", json={"instance_id": "guest-instance-0002"},
                     headers={"Authorization": f"Bearer {guest['pass']}"}).status_code == 401


def test_deleting_the_chat_ends_every_guest_session(client, auth, chat, guest):
  assert client.delete(f"/api/chats/{chat.id}", headers=auth).status_code in (200, 204)
  assert client.get(f"/api/chats/{chat.id}", headers=guest["headers"]).status_code in (401, 403, 404)
  assert client.post("/api/chat-guests/embed-capability", json={"instance_id": "guest-instance-0003"},
                     headers={"Authorization": f"Bearer {guest['pass']}"}).status_code == 401


def test_a_chat_deleted_for_good_leaves_no_sharing_records(client, auth, chat, db, guest):
  from app.chat_retention import purge_expired_chat_tombstones
  gone, kept = chat.id, _other_chat(db).id
  _invite(client, auth, kept, "bob")
  tables = (models.ChatShare, models.ChatShareMember, models.ChatShareInvite)
  assert all(db.query(table).filter_by(chat_id=gone).count() for table in tables)
  chat.deleted_at = chat.created_at - timedelta(days=400)
  db.commit()
  assert purge_expired_chat_tombstones(db) == [gone]
  assert [db.query(table).filter_by(chat_id=gone).count() for table in tables] == [0, 0, 0]
  assert all(db.query(table).filter_by(chat_id=kept).count() for table in tables)


def test_signing_out_everywhere_ends_guest_passes_and_sessions(client, chat, db, guest):
  owner = db.query(models.Owner).first()
  owner.token_epoch += 1
  db.commit()
  assert client.get(f"/api/chats/{chat.id}", headers=guest["headers"]).status_code == 401
  assert client.post("/api/chat-guests/embed-capability", json={"instance_id": "guest-instance-0004"},
                     headers={"Authorization": f"Bearer {guest['pass']}"}).status_code == 401


def test_a_guest_answers_nothing_only_the_owner_settles(client, chat, db, guest, monkeypatch):
  from app import owner_input_requests as requests
  from tests.owner_input_fixtures import APPROVAL
  monkeypatch.setattr(chats_stream, "is_chat_running", lambda _id: True)
  requests.record_request(db, chat_id=chat.id, run_id=None, goal_id=None, key="publish", spec=dict(APPROVAL))
  row = db.query(models.OwnerInputRequest).filter_by(key="publish").one()
  row.shown_revision = row.revision
  db.commit()
  option = row.spec_json["fields"][0]["options"][0]["id"]
  res = client.post(f"/api/chats/{chat.id}/input-requests/answers", headers=guest["headers"], json={
    "answers": [{"request_id": row.id, "revision": row.revision, "selected": [option]}],
  })
  assert res.status_code in (403, 409), res.text
  db.expire_all()
  assert db.get(models.OwnerInputRequest, row.id).status == "open"


def test_a_guest_is_served_the_open_questions_but_not_the_owners_approvals(client, chat, db, guest, auth):
  from app import owner_input_requests as requests
  from tests.owner_input_fixtures import APPROVAL, QUESTION
  for key, spec in (("publish", APPROVAL), ("tone", QUESTION)):
    requests.record_request(db, chat_id=chat.id, run_id=None, goal_id=None, key=key, spec=dict(spec))
  for row in db.query(models.OwnerInputRequest).filter_by(chat_id=chat.id):
    row.shown_revision = row.revision
  db.commit()

  def keys(response):
    assert response.status_code == 200, response.text
    return sorted(request["key"] for request in response.json()["owner_requests"])

  assert keys(client.get(f"/api/chats/{chat.id}", headers=guest["headers"])) == ["tone"]
  assert keys(client.get(f"/api/chats/{chat.id}/runtime", headers=guest["headers"])) == ["tone"]
  assert keys(client.get(f"/api/chats/{chat.id}/runtime", headers=auth)) == ["publish", "tone"]
  event = {"type": "owner_requests_changed", **requests.owner_projection(db, chat)}
  assert [request["key"] for request in guest_responses.Stream().event(event)["requests"]] == ["tone"]
