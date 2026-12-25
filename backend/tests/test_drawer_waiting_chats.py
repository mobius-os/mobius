"""A chat the drawer normally hides is listed while it waits on the owner.

Hidden app panels, background chats and archived chats can all ask the owner
something. The drawer list surfaces the hidden ones only while a card or a
secure input waits, and never changes their stored visibility flags, so each
returns to its normal place once nothing waits.
"""
import uuid

from app import models, secure_inputs
from app.chat_writer import create_chat
from app.routes import chats as chats_route
from app.timeutil import now_naive_utc
from test_app_fixtures import create_local_app


def _full_list_ids(client, auth):
  return {row["id"] for row in client.get("/api/chats", headers=auth).json()}


def _row_refresh(client, auth, chat_id):
  rows = client.get(f"/api/chats?ids={chat_id}", headers=auth).json()
  return next((row for row in rows if row["id"] == chat_id), None)


def _hidden_chat(db, **settings):
  chat_id = str(uuid.uuid4())
  db.add(create_chat(
    id=chat_id, title="Background work",
    messages=[{"role": "user", "content": "work"}],
    agent_settings_json={"model": "claude-sonnet-4-5", **settings},
  ))
  db.commit()
  return chat_id


def _app_panel_chat(client, owner_token, db):
  app_id = create_local_app(
    client, {"Authorization": f"Bearer {owner_token}"}, name="waiting-panel",
  )["id"]
  app_token = client.post(
    "/api/auth/app-token", json={"app_id": app_id},
    headers={"Authorization": f"Bearer {owner_token}"},
  ).json()["token"]
  created = client.post(
    "/api/app-chats", json={"title": "Embedded panel"},
    headers={"Authorization": f"Bearer {app_token}"},
  )
  assert created.status_code == 201, created.text
  chat_id = created.json()["id"]
  row = db.get(models.Chat, chat_id)
  row.has_messages = True
  db.commit()
  return chat_id


def _set_barring_question(db, chat_id, question_id):
  db.expire_all()
  db.get(models.Chat, chat_id).pending_question_id = question_id
  db.commit()


def _show_request(db, chat_id):
  db.add(models.OwnerInputRequest(
    id=str(uuid.uuid4()), chat_id=chat_id, key="approve-update",
    spec_json={"kind": "approval"}, blocks_json={}, status="open",
    revision=1, shown_revision=1,
  ))
  db.commit()


def test_hidden_app_chat_is_listed_only_while_its_question_waits(
  client, owner_token, auth, db,
):
  chat_id = _app_panel_chat(client, owner_token, db)
  assert chat_id not in _full_list_ids(client, auth)

  _set_barring_question(db, chat_id, "q-panel")

  assert chat_id in _full_list_ids(client, auth)
  refreshed = _row_refresh(client, auth, chat_id)
  assert refreshed is not None, "a row refresh must add a chat that starts waiting"
  assert refreshed["owner_input_kind"] == "question"
  assert refreshed["handoff"]["kind"] == "owner_input"

  _set_barring_question(db, chat_id, None)

  assert chat_id not in _full_list_ids(client, auth)
  assert _row_refresh(client, auth, chat_id) is None


def test_hidden_background_chat_surfaces_for_a_shown_request_only_while_idle(
  client, auth, db, monkeypatch,
):
  chat_id = _hidden_chat(db, drawer_hidden=True)
  _show_request(db, chat_id)

  assert chat_id in _full_list_ids(client, auth)

  # An open request never bars a turn, so a running chat is not waiting on it.
  real_running = chats_route.is_chat_running
  monkeypatch.setattr(
    chats_route, "is_chat_running", lambda cid: cid == chat_id or real_running(cid),
  )
  assert chat_id not in _full_list_ids(client, auth)
  assert _row_refresh(client, auth, chat_id) is None


def test_pending_secure_input_surfaces_a_hidden_chat(client, auth, db, monkeypatch):
  chat_id = _hidden_chat(db, drawer_hidden=True)
  monkeypatch.setattr(secure_inputs, "pending_chat_ids", lambda: frozenset({chat_id}))

  row = _row_refresh(client, auth, chat_id)

  assert row is not None
  assert row["owner_input_kind"] == "secure_input"


def test_surfacing_a_waiting_chat_never_changes_its_stored_place(
  client, auth, db,
):
  hidden_id = _hidden_chat(db, drawer_hidden=True)
  archived_id = _hidden_chat(db)
  db.get(models.Chat, archived_id).archived_at = now_naive_utc()
  db.commit()
  _set_barring_question(db, hidden_id, "q-hidden")
  _set_barring_question(db, archived_id, "q-archived")

  rows = {row["id"]: row for row in client.get("/api/chats", headers=auth).json()}

  # The archived chat stays archived on the row; the drawer keeps it under
  # Archived and marks that tab from owner_input_kind (Drawer.jsx).
  assert rows[archived_id]["archived_at"] is not None
  assert rows[archived_id]["owner_input_kind"] == "question"
  db.expire_all()
  assert db.get(models.Chat, hidden_id).agent_settings_json["drawer_hidden"] is True
  assert db.get(models.Chat, archived_id).archived_at is not None


def test_ordinary_chats_are_listed_whether_or_not_they_wait(client, auth, db):
  chat_id = _hidden_chat(db)
  row = _row_refresh(client, auth, chat_id)
  assert row is not None and row["owner_input_kind"] is None

  _set_barring_question(db, chat_id, "q-ordinary")

  assert _row_refresh(client, auth, chat_id)["owner_input_kind"] == "question"
