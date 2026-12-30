""""Let the agent change Möbius itself": the owner's switch over /data/platform.

No record means on, so an existing instance keeps working as it did; creating
the first owner writes it off, so a new install starts off. Only the owner's
own input turns it on (Settings, or Turn on on an edit_mode request). While
it is off an owner's own typed message asking for a Möbius change allows it
in that chat and its helpers only, until they pick Not now there or turn the
switch off again. Each turn says it is off, and Claude's
file tools refuse to write the platform tree; its .git folder, the update
resolver chat and every path outside the tree stay writable.
"""
import hashlib
import json
import uuid
from pathlib import Path

import pytest

from app import auth as auth_mod, models, owner_input_requests as requests, platform_edit_mode
from app.chat_writer import StartTurn, get_writer
from app.config import get_settings
from app.database import SessionLocal
from tests import owner_input_fixtures as inputs
from tests.owner_input_fixtures import isolated_restart_source, no_wake, run_auth  # noqa: F401

REASON = "make the sidebar remember collapsed folders"
ASKED = "Please change the Möbius sidebar so it remembers my collapsed folders."


def _off() -> None:
  platform_edit_mode.set_agent_may_change_mobius(False)


def _platform(*parts: str) -> str:
  return str(Path(get_settings().data_dir, "platform", *parts))


# ---- The record -------------------------------------------------------------

def test_an_instance_without_a_record_keeps_the_agent_changing_mobius():
  assert not platform_edit_mode.state_path().exists()
  assert platform_edit_mode.agent_may_change_mobius() is True


def test_the_switch_reads_what_was_saved_and_an_unreadable_record_reads_off():
  _off()
  assert platform_edit_mode.agent_may_change_mobius() is False
  assert json.loads(platform_edit_mode.state_path().read_text())["agent_may_change_mobius"] is False
  platform_edit_mode.set_agent_may_change_mobius(True)
  assert platform_edit_mode.agent_may_change_mobius() is True
  platform_edit_mode.state_path().write_text("{not json")
  assert platform_edit_mode.agent_may_change_mobius() is False


def test_first_owner_setup_starts_a_new_install_off(client):
  from app import setup_code

  response = client.post("/api/auth/setup", json={
    "setup_code": setup_code.current(), "username": "owner", "password": "a-long-password-1",
  })

  assert response.status_code == 200, response.text
  assert platform_edit_mode.agent_may_change_mobius() is False


def test_desktop_bootstrap_starts_a_new_install_off(db):
  from app import owner_provision

  owner_provision.provision_owner(db, "owner", password=None)

  assert platform_edit_mode.agent_may_change_mobius() is False


def test_the_managed_sign_in_first_owner_starts_a_new_install_off(client, db, monkeypatch):
  from tests.test_auth import configure_managed_sso, configure_runtime_identity

  settings = configure_managed_sso(monkeypatch)
  configure_runtime_identity(monkeypatch, {
    "linked": True, "issuer": settings.mobius_sso_issuer, "subject": "user_managed-owner",
    "instance_id": settings.mobius_sso_instance_id,
  })

  assert client.get("/api/auth/setup/status").json()["auth_mode"] == "mobius"
  assert db.query(models.Owner).count() == 1
  assert platform_edit_mode.agent_may_change_mobius() is False


def test_an_existing_owner_never_turns_the_switch_off(client, owner_token):
  from app import setup_code

  again = client.post("/api/auth/setup", json={
    "setup_code": setup_code.current(), "username": "second", "password": "a-long-password-2",
  })

  assert again.status_code in (400, 403)
  assert not platform_edit_mode.state_path().exists()
  assert platform_edit_mode.agent_may_change_mobius() is True


# ---- The Settings route -----------------------------------------------------

def test_the_owner_reads_and_saves_the_switch_in_settings(client, auth):
  assert client.get("/api/platform/edit-mode", headers=auth).json() == {"agent_may_change_mobius": True}

  off = client.put("/api/platform/edit-mode", headers=auth, json={"agent_may_change_mobius": False})

  assert off.status_code == 200, off.text
  assert off.json() == {"agent_may_change_mobius": False}
  assert client.get("/api/platform/edit-mode", headers=auth).json() == {"agent_may_change_mobius": False}
  on = client.put("/api/platform/edit-mode", headers=auth, json={"agent_may_change_mobius": True})
  assert on.status_code == 200 and platform_edit_mode.agent_may_change_mobius() is True


def test_an_agent_can_never_turn_the_switch_on_itself(client, chat, db, run_auth):
  _off()

  response = client.put("/api/platform/edit-mode", headers=run_auth, json={"agent_may_change_mobius": True})

  assert response.status_code == 403
  assert response.json()["detail"] == "Agent tokens cannot supply owner input."
  assert platform_edit_mode.agent_may_change_mobius() is False


def test_a_helper_can_never_turn_the_switch_on(client, auth, db):
  _off()
  owner = db.query(models.Owner).one()
  helper = auth_mod.create_agent_token(
    "helper-chat", owner.username, owner.token_epoch,
    delegation_id="helper-delegation", delegation_chat="helper-chat",
  )

  response = client.put("/api/platform/edit-mode", headers={"Authorization": f"Bearer {helper}"},
                        json={"agent_may_change_mobius": True})

  assert response.status_code == 403
  assert platform_edit_mode.agent_may_change_mobius() is False


# ---- Asking: the edit_mode request ------------------------------------------

def _ask(client, chat, run_auth, **extra):
  return inputs.edit(client, chat.id, run_auth, op="add", key="edit-mode",
                     kind="edit_mode", reason=REASON, **extra)


def test_an_edit_mode_request_is_the_platforms_card_with_the_agents_reason(client, chat, run_auth):
  _off()

  response = _ask(client, chat, run_auth)

  assert response.status_code == 200, response.text
  [listed] = response.json()["open"]
  assert listed["kind"] == "edit_mode"
  assert listed["prompt"] == "Let the agent change Möbius itself?"
  assert listed["options"] == ["Turn on", "Not now"]
  inputs.publish_now(_sink(chat))
  entry = inputs.entry(inputs.shown(chat.id), "edit-mode")
  assert entry["context"] == (
    f"Needed to: {REASON}\nThis turns it on for all chats. You can turn it off any time "
    "in Settings › Customization."
  )


def _sink(chat):
  from app.broadcast import create_broadcast
  from app.chat_event_sink import ChatEventSink

  return ChatEventSink(create_broadcast(chat.id), chat.id, run_token=inputs.asking_run_id(chat))


def test_an_edit_mode_request_takes_only_a_one_line_reason(client, chat, run_auth):
  _off()

  prompt = _ask(client, chat, run_auth, prompt="Turn it on?")
  two_lines = inputs.edit(client, chat.id, run_auth, op="add", key="edit-mode",
                          kind="edit_mode", reason="one\ntwo")
  none = inputs.edit(client, chat.id, run_auth, op="add", key="edit-mode", kind="edit_mode")

  assert prompt.status_code == 422 and "does not take prompt" in prompt.text
  assert two_lines.status_code == 422 and "one line" in two_lines.text
  assert none.status_code == 422 and "reason" in none.text


def test_no_edit_mode_request_is_needed_while_the_switch_is_on(client, chat, run_auth):
  response = _ask(client, chat, run_auth)

  assert response.status_code == 422 and "already on" in response.text
  assert inputs.edit(client, chat.id, run_auth, op="list").json()["open"] == []


def test_only_the_owner_settles_an_edit_mode_request(client, chat, run_auth):
  _off()
  _ask(client, chat, run_auth)

  resolved = inputs.edit(client, chat.id, run_auth, op="resolve", key="edit-mode",
                         answer="Turn on", source="found", reason="I think so")

  assert resolved.status_code == 422 and "settled only by the owner" in resolved.text
  assert inputs.request_row("edit-mode").status == "open"


@pytest.mark.usefixtures("no_wake")
def test_turn_on_on_the_card_itself_saves_the_switch(client, auth, chat, run_auth):
  _off()
  _ask(client, chat, run_auth)
  inputs.publish_now(_sink(chat))

  response = inputs.answer(client, auth, chat.id, inputs.item("edit-mode", selected=[requests.EDIT_MODE_TURN_ON]))

  assert response.status_code in (200, 202), response.text
  assert platform_edit_mode.agent_may_change_mobius() is True
  row = inputs.request_row("edit-mode")
  assert row.status == "answered" and row.answered_by == requests.OWNER_ANSWER


@pytest.mark.usefixtures("no_wake")
def test_not_now_leaves_the_switch_off(client, auth, chat, run_auth):
  _off()
  _ask(client, chat, run_auth)
  inputs.publish_now(_sink(chat))

  response = inputs.answer(client, auth, chat.id, inputs.item("edit-mode", selected=[requests.EDIT_MODE_NOT_NOW]))

  assert response.status_code in (200, 202), response.text
  assert platform_edit_mode.agent_may_change_mobius() is False
  assert inputs.request_row("edit-mode").status == "answered"
  with SessionLocal() as db:
    assert not platform_edit_mode.chat_may_change_mobius(db, chat.id)


@pytest.mark.usefixtures("no_wake")
def test_a_typed_reply_leaves_the_edit_mode_request_open_and_the_switch_off(client, auth, chat, run_auth):
  _off()
  _ask(client, chat, run_auth)
  inputs.publish_now(_sink(chat))

  response = inputs.answer(client, auth, chat.id, inputs.item("edit-mode", text="What would it change?"))

  assert response.status_code in (200, 202), response.text
  assert "Not turned on: only Turn on changes the switch" in response.json()["message"]["content"]
  assert inputs.request_row("edit-mode").status == "open"
  assert platform_edit_mode.agent_may_change_mobius() is False


def test_a_participant_other_than_the_owner_cannot_turn_it_on(chat, db, run_auth):
  _off()
  requests.record_request(db, chat_id=chat.id, run_id=None, goal_id=None, key="edit-mode",
                          spec={"kind": "edit_mode", "reason": REASON})
  row = db.query(models.OwnerInputRequest).filter_by(key="edit-mode").one()
  row.shown_revision = row.revision
  db.commit()

  with pytest.raises(requests.AnswerInvalid, match="only the owner settles"):
    requests.stage_owner_answers(db, db.get(models.Chat, chat.id), [
      {"request_id": row.id, "revision": row.revision, "selected": [requests.EDIT_MODE_TURN_ON]},
    ], owner=False)
  assert platform_edit_mode.agent_may_change_mobius() is False


@pytest.fixture
def https(client, monkeypatch):
  from app.routes.browser_access import _limiter
  _limiter.reset()
  monkeypatch.setattr(get_settings(), "frontend_origin", "https://shared.example")
  client.base_url = "https://shared.example"
  client.headers["Origin"] = "https://shared.example"
  return client


@pytest.mark.usefixtures("no_wake")
def test_a_shared_browser_guest_cannot_answer_the_card_through_the_route(https, chat, db, run_auth):
  from tests.test_browser_access_routes import invite

  _off()
  _ask(https, chat, run_auth)
  inputs.publish_now(_sink(chat))
  _grant, token, _secret = invite(https)
  guest = {"Authorization": "Bearer " + token}

  turn_on = inputs.answer(https, guest, chat.id, inputs.item("edit-mode", selected=[requests.EDIT_MODE_TURN_ON]))
  not_now = inputs.answer(https, guest, chat.id, inputs.item("edit-mode", selected=[requests.EDIT_MODE_NOT_NOW]))

  for response in (turn_on, not_now):
    assert response.status_code == 409, response.text
    assert "only the installation owner" in response.text
  assert platform_edit_mode.agent_may_change_mobius() is False
  assert inputs.request_row("edit-mode").status == "open"


def _fail_the_answer_commit(monkeypatch):
  """The answer's commit is dropped (a SQLite lock): the writer rolls back."""
  import sys
  from app import chat_writer

  real = chat_writer._commit_or_rollback

  def commit(db, *args, **kwargs):
    if sys._getframe(1).f_code.co_name == "_append_pending":
      db.rollback()
      return False
    return real(db, *args, **kwargs)

  monkeypatch.setattr(chat_writer, "_commit_or_rollback", commit)


@pytest.mark.usefixtures("no_wake")
def test_turn_on_whose_answer_fails_to_save_leaves_the_switch_off(client, auth, chat, run_auth, monkeypatch):
  _off()
  _ask(client, chat, run_auth)
  inputs.publish_now(_sink(chat))
  _fail_the_answer_commit(monkeypatch)

  response = inputs.answer(client, auth, chat.id, inputs.item("edit-mode", selected=[requests.EDIT_MODE_TURN_ON]))

  assert response.status_code >= 500, response.text
  assert platform_edit_mode.agent_may_change_mobius() is False
  assert inputs.request_row("edit-mode").status == "open"


@pytest.mark.usefixtures("no_wake")
def test_a_saved_turn_on_whose_switch_write_fails_leaves_the_switch_off(client, auth, chat, run_auth, monkeypatch):
  _off()
  _ask(client, chat, run_auth)
  inputs.publish_now(_sink(chat))

  def unwritable(allowed):
    raise OSError("read-only volume")

  monkeypatch.setattr(platform_edit_mode, "set_agent_may_change_mobius", unwritable)
  response = inputs.answer(client, auth, chat.id, inputs.item("edit-mode", selected=[requests.EDIT_MODE_TURN_ON]))

  assert response.status_code in (200, 202), response.text
  assert platform_edit_mode.agent_may_change_mobius() is False
  assert inputs.request_row("edit-mode").status == "answered"


def test_the_agent_revises_its_edit_mode_reason_with_update(client, chat, run_auth):
  _off()
  _ask(client, chat, run_auth)

  response = inputs.edit(client, chat.id, run_auth, op="update", key="edit-mode",
                         reason="keep collapsed folders after a reload")

  assert response.status_code == 200, response.text
  assert response.json()["result"] == "revised"
  row = inputs.request_row("edit-mode")
  assert row.spec_json["reason"] == "keep collapsed folders after a reload"
  assert row.spec_json["context"].startswith("Needed to: keep collapsed folders after a reload\n")


def test_a_turned_on_switch_withdraws_an_open_edit_mode_request_at_the_turn_end(client, chat, run_auth):
  _off()
  _ask(client, chat, run_auth)
  platform_edit_mode.set_agent_may_change_mobius(True)

  inputs.publish_now(_sink(chat))

  row = inputs.request_row("edit-mode")
  assert row.status == "withdrawn"
  assert row.outcome_json == {"reason": "Changing Möbius itself is already on", "by": "platform"}


# ---- The owner's own message counts for that chat only ----------------------

def _typed_chat(db, chat_id: str, run_id: str) -> dict:
  owner = db.query(models.Owner).first()
  get_writer().submit(StartTurn(
    chat_id=chat_id, run_token=run_id, owner_input=True, owner_typed_by=owner.id,
    user_msg={"role": "user", "content": ASKED, "ts": 1, "cid": "asked"},
  )).result(timeout=5)
  return inputs.agent_auth(db, chat_id, run_id)


def _new_chat(client, auth, title: str) -> str:
  created = client.post("/api/chats", headers=auth, json={"title": title})
  assert created.status_code == 200, created.text
  return created.json()["id"]


def _helper_of(db, parent_chat_id: str, child_chat_id: str) -> None:
  db.add(models.Delegation(
    id=str(uuid.uuid4()), parent_chat_id=parent_chat_id, parent_root_run_id="root",
    task_key=f"task-{child_chat_id}", child_chat_id=child_chat_id, provider="claude",
    scope="write", cwd="/data", prompt_sha256=hashlib.sha256(b"task").hexdigest(),
  ))
  db.commit()


def test_the_owners_own_message_allows_mobius_changes_in_that_chat_only(client, auth, db):
  _off()
  asking = _new_chat(client, auth, "Sidebar")
  other = _new_chat(client, auth, "Elsewhere")
  helper = _new_chat(client, auth, "Helper")
  _helper_of(db, asking, helper)
  agent = _typed_chat(db, asking, "typed-run")

  response = inputs.edit(client, asking, agent, op="add", key="edit-mode", kind="edit_mode",
                         reason=REASON, owner_message={"chat_id": asking, "cid": "asked"})

  assert response.status_code == 200, response.text
  body = response.json()
  assert body["result"] == "allowed_by_owner_message" and body["open"] == []
  assert "stays off for other chats" in body["next_action"]
  row = inputs.request_row("edit-mode")
  assert row.status == "answered" and row.answered_by == requests.OWNER_MESSAGE_ANSWER
  assert row.answer_json["owner_message"]["excerpt"] == ASKED
  # The switch stays as it is; only this chat and its helper may change Möbius.
  assert platform_edit_mode.agent_may_change_mobius() is False
  db.expire_all()
  assert platform_edit_mode.chat_may_change_mobius(db, asking)
  assert platform_edit_mode.chat_may_change_mobius(db, helper)
  assert not platform_edit_mode.chat_may_change_mobius(db, other)
  assert platform_edit_mode.turn_context(asking) == ""
  assert platform_edit_mode.turn_context(other) == platform_edit_mode.TURN_CONTEXT
  target = _platform("frontend", "src", "Sidebar.jsx")
  assert platform_edit_mode.platform_write_refusal(asking, target) is None
  assert platform_edit_mode.platform_write_refusal(helper, target) is None
  assert platform_edit_mode.platform_write_refusal(other, target) == platform_edit_mode.WRITE_REFUSAL
  # The owner sees, in their chat, what their message allowed.
  _cards, history = inputs.transcript(asking)
  [record] = [m for m in history if m.get("cid") == f"owner-message-approval:{row.id}"]
  assert record["owner_answers"][0]["kind"] == "edit_mode"
  assert record["owner_answers"][0]["selected"] == [requests.OWNER_MESSAGE_EDIT_MODE]


def test_the_owners_message_settles_an_edit_mode_card_already_open(client, auth, db):
  _off()
  chat_id = _new_chat(client, auth, "Sidebar")
  agent = _typed_chat(db, chat_id, "typed-run")
  inputs.edit(client, chat_id, agent, op="add", key="edit-mode", kind="edit_mode", reason=REASON)

  response = inputs.edit(client, chat_id, agent, op="add", key="owner-asked", kind="edit_mode",
                         reason=REASON, owner_message={"chat_id": chat_id, "cid": "asked"})

  assert response.status_code == 200, response.text
  row = inputs.request_row("edit-mode")
  assert row.status == "answered" and row.answered_by == requests.OWNER_MESSAGE_ANSWER
  with SessionLocal() as session:
    assert session.query(models.OwnerInputRequest).filter_by(chat_id=chat_id).count() == 1


def test_a_message_the_owner_did_not_type_allows_nothing(client, chat, db, run_auth):
  _off()

  response = _ask(client, chat, run_auth, owner_message={"chat_id": chat.id, "index": 0})

  assert response.status_code == 403
  assert "Ask with edit_mode and a reason instead" in response.text
  assert inputs.edit(client, chat.id, run_auth, op="list").json()["open"] == []
  db.expire_all()
  assert not platform_edit_mode.chat_may_change_mobius(db, chat.id)


def _declined(db, chat_id: str, key: str = "declined") -> None:
  """The owner picked Not now on an edit_mode card in this chat."""
  requests.record_request(db, chat_id=chat_id, run_id=None, goal_id=None, key=key,
                          spec={"kind": "edit_mode", "reason": REASON})
  row = db.query(models.OwnerInputRequest).filter_by(chat_id=chat_id, key=key).one()
  row.shown_revision = row.revision
  db.commit()
  requests.stage_owner_answers(db, db.get(models.Chat, chat_id), [
    {"request_id": row.id, "revision": row.revision, "selected": [requests.EDIT_MODE_NOT_NOW]},
  ], owner=True)
  db.commit()


def test_a_message_typed_before_the_owners_not_now_allows_nothing(client, auth, db):
  _off()
  chat_id = _new_chat(client, auth, "Sidebar")
  agent = _typed_chat(db, chat_id, "typed-run")
  _declined(db, chat_id)

  response = inputs.edit(client, chat_id, agent, op="add", key="owner-asked", kind="edit_mode",
                         reason=REASON, owner_message={"chat_id": chat_id, "cid": "asked"})

  assert response.status_code == 422, response.text
  assert "Not now" in response.text
  db.expire_all()
  assert not platform_edit_mode.chat_may_change_mobius(db, chat_id)
  assert db.query(models.OwnerInputRequest).filter_by(chat_id=chat_id, key="owner-asked").count() == 0


def test_a_message_typed_after_the_owners_not_now_still_allows_the_chat(client, auth, db):
  _off()
  chat_id = _new_chat(client, auth, "Sidebar")
  _declined(db, chat_id)
  agent = _typed_chat(db, chat_id, "typed-run")

  response = inputs.edit(client, chat_id, agent, op="add", key="owner-asked", kind="edit_mode",
                         reason=REASON, owner_message={"chat_id": chat_id, "cid": "asked"})

  assert response.status_code == 200, response.text
  db.expire_all()
  assert platform_edit_mode.chat_may_change_mobius(db, chat_id)


def test_a_later_not_now_withdraws_what_an_earlier_message_allowed(client, auth, db):
  _off()
  chat_id = _new_chat(client, auth, "Sidebar")
  helper = _new_chat(client, auth, "Helper")
  _helper_of(db, chat_id, helper)
  agent = _typed_chat(db, chat_id, "typed-run")
  cite = {"chat_id": chat_id, "cid": "asked"}
  allowed = inputs.edit(client, chat_id, agent, op="add", key="owner-asked", kind="edit_mode",
                        reason=REASON, owner_message=cite)
  assert allowed.status_code == 200, allowed.text
  assert platform_edit_mode.chat_may_change_mobius(db, helper)

  _declined(db, chat_id)

  db.expire_all()
  assert not platform_edit_mode.chat_may_change_mobius(db, chat_id)
  assert not platform_edit_mode.chat_may_change_mobius(db, helper)
  assert platform_edit_mode.turn_context(chat_id) == platform_edit_mode.TURN_CONTEXT
  target = _platform("frontend", "src", "Sidebar.jsx")
  assert platform_edit_mode.platform_write_refusal(chat_id, target) == platform_edit_mode.WRITE_REFUSAL
  # Citing the same message again is not a retry any more: Not now is newer.
  again = inputs.edit(client, chat_id, agent, op="add", key="owner-asked-again", kind="edit_mode",
                      reason=REASON, owner_message=cite)
  assert again.status_code == 422, again.text
  assert "Not now" in again.text


def test_turning_the_switch_off_withdraws_what_an_earlier_message_allowed(client, auth, db):
  _off()
  chat_id = _new_chat(client, auth, "Sidebar")
  helper = _new_chat(client, auth, "Helper")
  _helper_of(db, chat_id, helper)
  agent = _typed_chat(db, chat_id, "typed-run")
  cite = {"chat_id": chat_id, "cid": "asked"}
  allowed = inputs.edit(client, chat_id, agent, op="add", key="owner-asked", kind="edit_mode",
                        reason=REASON, owner_message=cite)
  assert allowed.status_code == 200, allowed.text
  assert platform_edit_mode.chat_may_change_mobius(db, helper)

  for choice in (True, False):
    saved = client.put("/api/platform/edit-mode", headers=auth, json={"agent_may_change_mobius": choice})
    assert saved.status_code == 200, saved.text

  db.expire_all()
  assert not platform_edit_mode.chat_may_change_mobius(db, chat_id)
  assert not platform_edit_mode.chat_may_change_mobius(db, helper)
  assert platform_edit_mode.turn_context(chat_id) == platform_edit_mode.TURN_CONTEXT
  target = _platform("frontend", "src", "Sidebar.jsx")
  assert platform_edit_mode.platform_write_refusal(chat_id, target) == platform_edit_mode.WRITE_REFUSAL
  # Citing the same message again is not a retry any more: Off is newer.
  again = inputs.edit(client, chat_id, agent, op="add", key="owner-asked-again", kind="edit_mode",
                      reason=REASON, owner_message=cite)
  assert again.status_code == 422, again.text
  assert "turned the switch off" in again.text


def test_a_message_typed_while_the_switch_was_on_allows_nothing_after_off(client, auth, db):
  chat_id = _new_chat(client, auth, "Sidebar")
  agent = _typed_chat(db, chat_id, "typed-run")
  _off()

  response = inputs.edit(client, chat_id, agent, op="add", key="owner-asked", kind="edit_mode",
                         reason=REASON, owner_message={"chat_id": chat_id, "cid": "asked"})

  assert response.status_code == 422, response.text
  db.expire_all()
  assert not platform_edit_mode.chat_may_change_mobius(db, chat_id)


def test_a_switch_saved_off_without_a_time_keeps_what_a_message_allowed(client, auth, db):
  platform_edit_mode.state_path().write_text('{"agent_may_change_mobius": false}')
  chat_id = _new_chat(client, auth, "Sidebar")
  agent = _typed_chat(db, chat_id, "typed-run")

  response = inputs.edit(client, chat_id, agent, op="add", key="owner-asked", kind="edit_mode",
                         reason=REASON, owner_message={"chat_id": chat_id, "cid": "asked"})

  assert response.status_code == 200, response.text
  db.expire_all()
  assert platform_edit_mode.chat_may_change_mobius(db, chat_id)


def test_a_retried_owner_message_call_returns_the_record_it_made(client, auth, db):
  _off()
  chat_id = _new_chat(client, auth, "Sidebar")
  agent = _typed_chat(db, chat_id, "typed-run")
  cite = {"chat_id": chat_id, "cid": "asked"}

  first = inputs.edit(client, chat_id, agent, op="add", key="owner-asked", kind="edit_mode",
                      reason=REASON, owner_message=cite)
  again = inputs.edit(client, chat_id, agent, op="add", key="owner-asked", kind="edit_mode",
                      reason=REASON, owner_message=cite)

  assert first.status_code == 200 and again.status_code == 200, again.text
  assert again.json()["result"] == "allowed_by_owner_message"
  with SessionLocal() as session:
    assert session.query(models.OwnerInputRequest).filter_by(chat_id=chat_id).count() == 1
  _cards, history = inputs.transcript(chat_id)
  assert len([m for m in history if str(m.get("cid", "")).startswith("owner-message-approval:")]) == 1


def test_an_answered_card_tap_never_grants_a_chat_after_the_switch_is_off_again(client, auth, chat, db, run_auth, no_wake):
  _off()
  _ask(client, chat, run_auth)
  inputs.publish_now(_sink(chat))
  inputs.answer(client, auth, chat.id, inputs.item("edit-mode", selected=[requests.EDIT_MODE_TURN_ON]))
  assert platform_edit_mode.agent_may_change_mobius() is True

  client.put("/api/platform/edit-mode", headers=auth, json={"agent_may_change_mobius": False})

  db.expire_all()
  assert not platform_edit_mode.chat_may_change_mobius(db, chat.id)


# ---- Enforcement: the turn context and the file-tool guard ------------------

def test_each_turn_says_it_is_off_and_nothing_while_it_is_on(chat):
  assert platform_edit_mode.turn_context(chat.id) == ""
  _off()
  context = platform_edit_mode.turn_context(chat.id)
  assert context.startswith("Changing Möbius itself is off on this Möbius")
  assert "contributes.parts" in context, "an app that changes Möbius's screens too"
  assert "owner_input kind edit_mode" in context and "owner_message" in context


def test_a_helper_is_told_to_ask_its_parent_not_the_owner(client, auth, db):
  _off()
  parent = _new_chat(client, auth, "Parent")
  helper = _new_chat(client, auth, "Helper")
  _helper_of(db, parent, helper)
  target = _platform("frontend", "src", "Sidebar.jsx")

  assert platform_edit_mode.turn_context(helper) == platform_edit_mode.HELPER_TURN_CONTEXT
  assert platform_edit_mode.platform_write_refusal(helper, target) == platform_edit_mode.HELPER_WRITE_REFUSAL
  for said in (platform_edit_mode.HELPER_TURN_CONTEXT, platform_edit_mode.HELPER_WRITE_REFUSAL):
    assert "ask_parent" in said and "owner_input" not in said
  assert platform_edit_mode.turn_context(parent) == platform_edit_mode.TURN_CONTEXT
  assert platform_edit_mode.platform_write_refusal(parent, target) == platform_edit_mode.WRITE_REFUSAL


def test_the_guard_refuses_platform_writes_while_off_and_allows_them_while_on(chat):
  target = _platform("backend", "app", "main.py")
  assert platform_edit_mode.platform_write_refusal(chat.id, target) is None
  _off()
  refusal = platform_edit_mode.platform_write_refusal(chat.id, target)
  assert refusal == platform_edit_mode.WRITE_REFUSAL
  assert "owner_input kind edit_mode" in refusal
  assert platform_edit_mode.platform_write_refusal(chat.id, _platform()) == refusal
  assert platform_edit_mode.platform_write_refusal(chat.id, "skill/core.md", _platform()) == refusal


def test_the_guard_never_blocks_git_or_paths_outside_the_platform_tree(chat, tmp_path):
  _off()
  data = Path(get_settings().data_dir)
  for allowed in (
    _platform(".git", "mobius-overlay-candidate", "backend", "app", "main.py"),
    str(Path(_platform()).parent / "platform-update-candidate" / "backend" / "app" / "main.py"),
    _platform(".git"),
    str(data / "apps" / "notes" / "index.jsx"),
    str(data / "shared" / "skills" / "notes.md"),
    str(data / "contrib" / "fix" / "worktree" / "backend" / "app" / "main.py"),
    str(data / "platform-copy" / "main.py"),
  ):
    assert platform_edit_mode.platform_write_refusal(chat.id, allowed) is None, allowed
  assert platform_edit_mode.platform_write_refusal(chat.id, None) is None


def test_the_guard_follows_links_into_the_platform_tree(chat, tmp_path):
  _off()
  Path(_platform("frontend")).mkdir(parents=True, exist_ok=True)
  link = tmp_path / "shortcut"
  link.symlink_to(_platform("frontend"))
  assert platform_edit_mode.platform_write_refusal(chat.id, str(link / "App.jsx")) is not None


def test_the_update_resolver_chat_may_merge_into_the_platform_while_off(chat, monkeypatch):
  _off()
  monkeypatch.setattr("app.platform_update._read_conflict_flag", lambda: {"chat_id": chat.id})

  assert platform_edit_mode.platform_write_refusal(chat.id, _platform("backend", "app", "x.py")) is None
  assert platform_edit_mode.turn_context(chat.id) == ""


@pytest.mark.asyncio
async def test_claudes_file_tools_meet_the_guard(chat):
  from app import claude_sdk_runner

  hook = claude_sdk_runner.platform_write_hook(chat.id)
  _off()
  denied = await hook({"tool_name": "Edit", "tool_input": {"file_path": _platform("skill", "core.md")}}, None, {})
  allowed = await hook({"tool_name": "Write", "tool_input": {"file_path": _platform(".git", "x")}}, None, {})
  notebook = await hook({"tool_name": "NotebookEdit",
                         "tool_input": {"notebook_path": _platform("docs", "n.ipynb")}}, None, {})

  assert denied["hookSpecificOutput"]["permissionDecision"] == "deny"
  assert denied["hookSpecificOutput"]["permissionDecisionReason"] == platform_edit_mode.WRITE_REFUSAL
  assert allowed == {"continue_": True}
  assert notebook["hookSpecificOutput"]["permissionDecision"] == "deny"
  platform_edit_mode.set_agent_may_change_mobius(True)
  assert await hook({"tool_name": "Edit", "tool_input": {"file_path": _platform("skill", "core.md")}}, None, {}) == {"continue_": True}


def test_the_claude_hook_table_routes_only_file_writes_to_the_guard():
  from app import claude_sdk_runner, claude_warm

  calls = {}
  callbacks = claude_warm.TurnCallbacks(**{name: (lambda *a, name=name: calls.setdefault(name, a))
                                          for name in ("can_use_tool", "user_prompt_submit",
                                                       "before_card", "before_platform_write",
                                                       "before_movable_tool",
                                                       "after_tool", "after_card_failure", "precompact", "session_start",
                                                       "stop", "stderr")})
  table = claude_sdk_runner._sdk_hooks(callbacks, turn_identity=False)
  [guard] = [m for m in table["PreToolUse"] if callbacks.before_platform_write in m.hooks]
  assert guard.matcher == "Write|Edit|MultiEdit|NotebookEdit"


@pytest.mark.asyncio
async def test_an_idle_warm_process_refuses_a_file_write():
  from app import claude_warm

  router = claude_warm.HookRouter(None)
  result = await router.before_platform_write({"tool_name": "Write"}, None, {})
  assert result["hookSpecificOutput"]["permissionDecision"] == "deny"


@pytest.mark.asyncio
async def test_a_helper_in_a_shared_host_meets_the_same_guard(chat, tmp_path):
  from tests.test_helper_hosts import _claude_host, _turn

  _off()
  host = _claude_host(tmp_path)
  turn = _turn(tmp_path)
  turn.chat_id, turn.agent_id = chat.id, "agent-1"
  turn.started.set()
  host._turn_by_agent["agent-1"] = turn

  def write(path, use):
    return host.pre_tool_use({"tool_name": "Write", "agent_id": "agent-1",
                              "tool_input": {"file_path": path}}, use, {})

  denied = await write(_platform("backend", "app", "x.py"), "use-1")
  outside = await write(str(Path(get_settings().data_dir, "apps", "x.js")), "use-2")

  assert denied["hookSpecificOutput"]["permissionDecision"] == "deny"
  assert denied["hookSpecificOutput"]["permissionDecisionReason"] == platform_edit_mode.WRITE_REFUSAL
  assert outside == {}
