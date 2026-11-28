"""A Restart now press on a request-list card's restart entry, through the
real route, with the body the interface sends (the shared fixture the
interface's own test checks it against). Each condition that refuses a press
gives the status and code asserted here and dispatches nothing.
"""
import json
from pathlib import Path

import pytest

from app import models
from app.chat_archive import archive_chat
from tests import owner_input_fixtures as inputs
from tests.owner_input_fixtures import (  # noqa: F401 (fixtures)
  QUESTION,
  boot,
  isolated_restart_source,
  run_auth,
)


@pytest.fixture
def dispatched(monkeypatch):
  calls = []

  async def restart_worker(*args, **kwargs):
    calls.append(True)

  monkeypatch.setattr("app.restart_util.restart_this_worker", restart_worker)
  return calls


async def _restart_card(client, chat, run_auth, monkeypatch, *, with_question=False):
  if with_question:
    inputs.edit(client, chat.id, run_auth, op="add", key="tone", **QUESTION)
  response = inputs.edit(client, chat.id, run_auth, op="add", key="restart", kind="restart")
  assert response.status_code == 200, response.text
  await inputs.complete_turn(chat.id, monkeypatch, inputs.asking_run_id(chat))
  return inputs.cards(chat.id)[-1]


_PRESS_BODY = Path(__file__).parent / "fixtures" / "restart_entry_press_body.json"


def _press_body(card, **extra):
  """The exact body the interface sends for Restart now on this card."""
  entry = inputs.entry(card, "restart")
  body = _PRESS_BODY.read_text(encoding="utf-8")
  for placeholder, value in (
    ("<QUESTION_ID>", card["question_id"]), ("<REQUEST_ID>", entry["id"]),
    ("<RESTART_OPTION_ID>", entry["platform_action"]["restart_option_id"]),
  ):
    body = body.replace(placeholder, value)
  return {**json.loads(body), **extra}


def _post(client, auth, chat_id, body):
  return client.post(f"/api/chats/{chat_id}/messages", headers=auth, json=body)


@pytest.mark.asyncio
async def test_the_exact_press_body_both_interfaces_send_is_accepted_and_dispatches_once(
  client, auth, chat, db, run_auth, monkeypatch, boot, dispatched,
):
  card = await _restart_card(client, chat, run_auth, monkeypatch)

  response = _post(client, auth, chat.id, _press_body(card))

  assert response.status_code == 202, response.text
  assert response.json()["state"]["status"] == "restart_requested"
  assert dispatched == [True]
  # The same press again (a second tap, a lost response) changes nothing.
  again = _post(client, auth, chat.id, _press_body(card))
  assert again.status_code == 202, again.text
  assert again.json()["state"]["status"] == "restart_requested"
  assert dispatched == [True]


@pytest.mark.asyncio
async def test_a_press_while_another_turn_runs_is_accepted(
  client, auth, chat, db, run_auth, monkeypatch, boot, dispatched,
):
  card = await _restart_card(client, chat, run_auth, monkeypatch)
  # A wake, helper result or owner message started a turn after the card.
  assert inputs.start_turn(chat.id, "next-turn")

  response = _post(client, auth, chat.id, _press_body(card))

  assert response.status_code == 202, response.text
  assert dispatched == [True]


@pytest.mark.asyncio
async def test_a_press_on_an_archived_chat_is_accepted_and_restores_it(
  client, auth, chat, db, run_auth, monkeypatch, boot, dispatched,
):
  card = await _restart_card(client, chat, run_auth, monkeypatch)
  archive_chat(db, db.get(models.Chat, chat.id))

  response = _post(client, auth, chat.id, _press_body(card))

  assert response.status_code == 202, response.text
  db.expire_all()
  assert db.get(models.Chat, chat.id).archived_at is None


@pytest.mark.asyncio
async def test_an_older_card_still_on_screen_is_refused_with_its_own_code_and_the_newer_one_accepted(
  client, auth, chat, db, run_auth, monkeypatch, boot, dispatched,
):
  older = await _restart_card(client, chat, run_auth, monkeypatch)
  assert inputs.start_turn(chat.id, "republish")
  await inputs.complete_turn(chat.id, monkeypatch, "republish")
  newer = inputs.cards(chat.id)[-1]
  assert inputs.entry(newer, "restart")["id"] == inputs.entry(older, "restart")["id"], (
    "both cards show one request")

  stale = _post(client, auth, chat.id, _press_body(older))
  assert stale.status_code == 410, stale.text
  assert stale.json()["detail"]["code"] == "question_state_changed"
  assert dispatched == []

  current = _post(client, auth, chat.id, _press_body(newer))
  assert current.status_code == 202, current.text
  assert dispatched == [True]


@pytest.mark.asyncio
async def test_a_press_with_other_answers_or_files_is_refused_409(
  client, auth, chat, db, run_auth, monkeypatch, boot, dispatched,
):
  card = await _restart_card(client, chat, run_auth, monkeypatch, with_question=True)
  entry = inputs.entry(card, "restart")

  other = _post(client, auth, chat.id, _press_body(card, answers={QUESTION["prompt"]: "Casual"}))
  files = _post(client, auth, chat.id, _press_body(card, attachments=[{"name": "a.txt"}]))
  assert other.status_code == 409, other.text
  assert files.status_code == 409, files.text
  assert dispatched == []
  assert inputs.request_row("restart").status == "open"

  # The entry's own label is allowed beside the press.
  own_label = _post(client, auth, chat.id, _press_body(card, answers={entry["question"]: "Restart now"}))
  assert own_label.status_code == 202, own_label.text


@pytest.mark.asyncio
async def test_a_press_naming_an_unknown_card_is_refused_410(
  client, auth, chat, db, run_auth, monkeypatch, boot, dispatched,
):
  card = await _restart_card(client, chat, run_auth, monkeypatch)
  body = _press_body(card, question_id="card-that-does-not-exist")

  response = _post(client, auth, chat.id, body)

  assert response.status_code == 410, response.text
  assert dispatched == []
