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
from app.chat_writer import AppendPending, PromotePending, StartTurn, get_writer
from app.database import SessionLocal
from app.deps import chat_embed_owner_reader, chat_embed_session_is_active
from app.routes import chat_shares as routes
from app.routes import chats_stream
from app.timeutil import now_naive_utc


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
  listed = next(row for row in client.get("/api/chats", headers=auth).json() if row["id"] == chat.id)
  assert (listed["shared"], listed["shared_with"]) == (True, ["@alice"])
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


# -- Access that ends by itself: 30 days away, or the owner's sign-out everywhere --------

def _open_status(client, guest_pass):
  return client.post("/api/chat-guests/embed-capability", json={"instance_id": "guest-instance-0009"},
                     headers={"Authorization": f"Bearer {guest_pass}"})


def _states(client, auth, chat_id):
  return [person["state"] for person in client.get(f"/api/chat-shares/{chat_id}", headers=auth).json()["people"]]


def test_opening_the_chat_renews_the_pass(client, auth, chat, db, guest):
  member = db.get(models.ChatShareMember, guest["member"])
  member.pass_expires_at = now_naive_utc() + timedelta(days=1)
  db.commit()
  opened = _open_status(client, guest["pass"])
  assert opened.status_code == 200, opened.text
  db.refresh(member)
  assert member.pass_expires_at > now_naive_utc() + timedelta(days=29)
  assert _open_status(client, opened.json()["pass"]).status_code == 200
  assert _states(client, auth, chat.id) == ["joined"]


@pytest.mark.parametrize("ended_by", ["thirty days away", "sign-out everywhere"])
@pytest.mark.parametrize("kind", ["link", "handle"])
@pytest.mark.parametrize("way_back", ["join link", "invite"])
def test_someone_whose_access_ended_is_invited_back_as_the_same_person(
  client, auth, chat, db, monkeypatch, ended_by, kind, way_back,
):
  invited = _invite(client, auth, chat.id)
  secret, member_id = _secret(invited), invited["invited"]
  with monkeypatch.context() as patched:
    if ended_by == "thirty days away":
      patched.setattr(auth_mod, "CHAT_GUEST_TTL", timedelta(seconds=-1))
    old_pass = _join(client, secret, key="k" * 32).json()["pass"]
  db.get(models.ChatShareMember, member_id).kind = kind
  if ended_by == "sign-out everywhere":
    owner = db.query(models.Owner).first()
    owner.token_epoch += 1
    db.commit()
    auth = {"Authorization": f"Bearer {auth_mod.create_access_token({'sub': owner.username}, token_epoch=owner.token_epoch)}"}
  db.commit()
  assert _open_status(client, old_pass).status_code == 401
  assert _states(client, auth, chat.id) == ["ended"]

  if way_back == "invite":
    again = _invite(client, auth, chat.id)
    assert again["invited"] == member_id
  else:
    again = client.post(f"/api/chat-shares/{chat.id}/people/{member_id}/join-link", headers=auth)
    assert again.status_code == 200, again.text
    again = again.json()
  # Invited, not in the chat: neither the old pass nor the old invitation opens it.
  assert _states(client, auth, chat.id) == ["invited"]
  assert _open_status(client, old_pass).status_code == 401
  assert _join(client, secret, key="k" * 32).status_code == 410
  joined = _join(client, _secret(again))
  assert joined.status_code == 200, joined.text
  assert _open_status(client, joined.json()["pass"]).status_code == 200
  assert _states(client, auth, chat.id) == ["joined"]


def test_people_who_joined_before_passes_were_recorded_keep_their_access(tmp_path, monkeypatch):
  """An install that ran shared chats before the columns existed: someone who
  joined reads as joined until their pass ends, someone invited as invited."""
  from sqlalchemy import create_engine, text
  from sqlalchemy.orm import Session
  from app.schema_migrations import _add_chat_share_member_pass
  eng = create_engine(f"sqlite:///{tmp_path}/older.db")
  models.Base.metadata.create_all(bind=eng)
  joined = now_naive_utc() - timedelta(days=10)
  with eng.begin() as conn:
    for column in ("pass_expires_at", "pass_owner_epoch"):
      conn.execute(text(f"ALTER TABLE chat_share_members DROP COLUMN {column}"))
    for who, at in (("in", joined), ("invited", None)):
      conn.execute(text(
        "INSERT INTO chat_share_members (id, chat_id, handle, kind, invited_at, joined_at) "
        "VALUES (:who, 'c', '@' || :who, 'handle', :invited, :at)"), {"who": who, "invited": joined, "at": at})
    conn.execute(text(
      "INSERT INTO chat_share_invites (id, chat_id, member_id, token_hash, owner_epoch, created_at, expires_at, consumed_at) "
      "VALUES ('i', 'c', 'in', 'd', 3, :at, :at, :at)"), {"at": joined})
  for _ in range(2):
    _add_chat_share_member_pass(eng)
  with Session(eng) as old:
    member = old.get(models.ChatShareMember, "in")
    assert abs(member.pass_expires_at - (joined + timedelta(days=30))) < timedelta(seconds=1)
    assert member.pass_owner_epoch == 3
    assert old.get(models.ChatShareMember, "invited").pass_expires_at is None
  eng.dispose()


# -- A message on its way when access ends -----------------------------------------------

def _remove(member_id):
  with SessionLocal() as other:
    chat_shares.remove(other, other.get(models.ChatShareMember, member_id))


def _sign_out_everywhere(_member_id):
  with SessionLocal() as other:
    other.query(models.Owner).first().token_epoch += 1
    other.commit()


@pytest.mark.parametrize("busy", [True, False])
@pytest.mark.parametrize("end_access", [_remove, _sign_out_everywhere])
@pytest.mark.parametrize("moment", ["before it is saved", "while it is being saved"])
def test_a_message_on_its_way_when_its_senders_access_ends_is_refused(
  client, chat, db, guest, monkeypatch, busy, end_access, moment,
):
  """The route let it in; only the commit that would save it can be sure."""
  if busy:
    monkeypatch.setattr(chats_stream, "is_chat_running", lambda _id: True)
  ended = []

  def end_once():
    if not ended:
      ended.append(True)
      end_access(guest["member"])

  if moment == "before it is saved":
    settings = chats_stream._selected_settings_for_send

    async def meanwhile(*args):
      end_once()
      return await settings(*args)

    monkeypatch.setattr(chats_stream, "_selected_settings_for_send", meanwhile)
  else:
    stamp = chat_writer._stamp_sender  # the writer has read the chat, and written nothing yet
    monkeypatch.setattr(chat_writer, "_stamp_sender", lambda *args: (end_once(), stamp(*args)))
  sent = client.post(f"/api/chats/{chat.id}/messages", headers=guest["headers"],
                     json={"content": "too late", "cid": str(uuid.uuid4())})
  assert sent.status_code == 401 and sent.json()["detail"] == chat_shares.ACCESS_ENDED
  db.expire_all()
  stored = db.get(models.Chat, chat.id)
  assert not stored.pending_messages and transcript_rows.read_all(db, stored) == []
  assert db.query(models.ChatRun).filter_by(chat_id=chat.id).count() == 0
  # The refusal left nothing locked: the owner's next message is saved.
  get_writer().submit(AppendPending(
    chat_id=chat.id, run_token="", owner_input=True, user_msg={"role": "user", "content": "next", "ts": 1, "cid": "next"},
  )).result(timeout=5)


def test_a_queued_message_never_starts_a_turn_once_its_sender_is_removed(chat, db, guest):
  """Even when a turn ends between the removal and the queue being cleared."""
  member = db.get(models.ChatShareMember, guest["member"])
  mine = {"role": "guest", "handle": member.handle, "member": member.id}
  for cid, author in (("hers", mine), ("owners", None)):
    get_writer().submit(AppendPending(
      chat_id=chat.id, run_token="", author=author, owner_input=author is None,
      user_msg={"role": "user", "content": cid, "ts": 1, "cid": cid},
    )).result(timeout=5)
  member.removed_at = now_naive_utc()
  db.commit()
  promoted = get_writer().submit(PromotePending(chat_id=chat.id, run_token="next")).result(timeout=5)
  assert [row["cid"] for row in promoted["promoted"]["_messages"]] == ["owners"]
  db.expire_all()
  assert not db.get(models.Chat, chat.id).pending_messages


@pytest.mark.parametrize("sent", [
  {}, {"kind": "continuation", "continuation_reason": "question_answer", "hidden": True},
], ids=["message", "answer"])
def test_a_removed_persons_paused_turn_does_not_bring_their_words_back(chat, db, guest, sent):
  """A turn put off for low memory never reached the agent; going on with it
  carries the message or answer it was for, but not that of someone removed
  since."""
  from app.continuations import undelivered_input
  member = db.get(models.ChatShareMember, guest["member"])
  get_writer().submit(StartTurn(
    chat_id=chat.id, run_token="put-off", author={"role": "guest", "handle": member.handle, "member": member.id},
    user_msg={"role": "user", "content": "do this", "ts": 1, "cid": "hers", **sent},
  )).result(timeout=5)
  db.expire_all()
  run = db.get(models.ChatRun, "put-off")
  run.status, run.provider_execution_admitted = "resume_pending", False
  db.commit()
  assert [row["content"] for row in undelivered_input(db, chat, run)] == ["do this"]
  _remove(guest["member"])
  db.expire_all()
  assert undelivered_input(db, chat, run) == []


def test_someone_invited_back_keeps_the_message_they_had_waiting(client, chat, db, guest):
  member = db.get(models.ChatShareMember, guest["member"])
  get_writer().submit(AppendPending(
    chat_id=chat.id, run_token="", author={"role": "guest", "handle": member.handle, "member": member.id},
    user_msg={"role": "user", "content": "still waiting", "ts": 1, "cid": "hers"},
  )).result(timeout=5)
  _sign_out_everywhere(member.id)
  db.expire_all()
  chat_shares.issue_join_link(db, member)
  db.commit()
  promoted = get_writer().submit(PromotePending(chat_id=chat.id, run_token="next")).result(timeout=5)
  assert [row["content"] for row in promoted["promoted"]["_messages"]] == ["still waiting"]


def test_a_used_invitation_never_renews_access_that_ended(client, auth, chat, db, guest):
  member = db.get(models.ChatShareMember, guest["member"])
  key = "k" * 32
  assert _join(client, guest["secret"], key=key).status_code == 200  # a lost answer, asked again
  member.pass_expires_at = now_naive_utc() - timedelta(seconds=1)
  db.commit()
  assert _join(client, guest["secret"], key=key).status_code == 410
  again = client.post(f"/api/chat-shares/{chat.id}/people/{member.id}/join-link", headers=auth).json()
  assert _join(client, _secret(again), key="n" * 32).status_code == 200
  assert _join(client, guest["secret"], key=key).status_code == 410
  assert _join(client, _secret(again), key="n" * 32).status_code == 200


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
