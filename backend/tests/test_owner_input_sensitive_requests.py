"""Approvals, restarts and secrets are asked through the request list.

The agent records them without ending its turn, like any question. A turn end
shows the owner every open request, of every kind, oldest first; none bars a
turn and each is settled on its own. The three guarantees hold per request: a
secret value never reaches the model, transcript, logs or the list, and goes
once to its consumer; an approval authorises one exact, claimed action,
granted only by an explicit option or the owner's own words on it; a restart is derived and dispatched by
the platform, at most once. The state table is in test_owner_input_states.py.
"""
import json
import uuid

import pytest

from app import models, owner_input_requests as requests, owner_typed_messages, transcript_rows
from app.chat_writer import (
  FinishRun,
  PrepareChatStop,
  create_chat,
  get_writer,
)
from app.database import SessionLocal
from tests import owner_input_fixtures as inputs
from tests.owner_input_fixtures import (  # noqa: F401 (fixtures)
  APPROVAL,
  QUESTION,
  SECRET_VALUE,
  consumer,
  isolated_restart_source,
  no_wake,
  run_auth,
)


# ---- Approval ---------------------------------------------------------------

def test_adding_an_approval_claims_its_action_without_ending_the_turn(
  client, chat, db, run_auth,
):
  response = inputs.edit(client, chat.id, run_auth, op="add", key="publish-notes", **APPROVAL)

  assert response.status_code == 200, response.text
  listed = response.json()["open"]
  assert [(row["key"], row["kind"], row["work_key"]) for row in listed] == [
    ("publish-notes", "approval", APPROVAL["work_key"])]
  assert listed[0]["options"] == ["Publish", "Not now"]
  with SessionLocal() as session:
    claim = session.query(models.AgentWorkClaim).filter_by(
      work_key=APPROVAL["work_key"]).one()
    assert claim.owner_chat_id == chat.id and claim.released_at is None
    assert session.get(models.ChatRun, inputs.asking_run_id(chat)).status == "running"
  assert inputs.pending_card(chat.id) is None and inputs.shown(chat.id) == []


def _other_chat(client, auth, db, title="Peer"):
  created = client.post("/api/chats", headers=auth, json={"title": title})
  assert created.status_code == 200, created.text
  chat_id = created.json()["id"]
  return chat_id, inputs.start_run(db, chat_id, f"peer-{chat_id}")


def test_an_approval_another_chat_owns_records_nothing_and_follows_the_owner(
  client, auth, chat, db, run_auth,
):
  inputs.edit(client, chat.id, run_auth, op="add", key="publish-notes", **APPROVAL)
  peer_id, peer_auth = _other_chat(client, auth, db)

  response = inputs.edit(client, peer_id, peer_auth, op="add", key="publish", **APPROVAL)

  assert response.status_code == 200, response.text
  body = response.json()
  assert body["state"] == "held_by_peer" and body["owner_chat_id"] == chat.id
  assert body["work_key"] == APPROVAL["work_key"]
  assert "No approval request was recorded" in body["next_action"]
  assert body["open"] == []
  with SessionLocal() as session:
    assert session.query(models.OwnerInputRequest).filter_by(chat_id=peer_id).count() == 0


def test_an_approval_for_a_completed_action_records_nothing(client, auth, chat, db, run_auth):
  from app.agent_work_claims import claim_work, finish_work

  owner = db.query(models.Owner).first()
  peer_id, peer_auth = _other_chat(client, auth, db)
  claim_work(db, owner_id=owner.id, chat_id=peer_id, run_id=f"peer-{peer_id}",
             work_key=APPROVAL["work_key"], summary="Publish")
  finish_work(db, owner_id=owner.id, chat_id=peer_id, work_key=APPROVAL["work_key"],
              outcome="Published.", release=False)

  body = inputs.edit(client, chat.id, run_auth, op="add", key="publish-notes", **APPROVAL).json()

  assert body["state"] == "completed"
  assert "do not repeat it" in body["next_action"]
  assert body["open"] == []


def test_a_refused_approval_never_takes_the_claim(client, chat, db, run_auth):
  for index in range(requests.MAX_OPEN_REQUESTS):
    requests.record_request(db, chat_id=chat.id, run_id=None, goal_id=None,
                         key=f"q-{index}", spec={"prompt": f"Question {index}?"})

  response = inputs.edit(client, chat.id, run_auth, op="add", key="publish-notes", **APPROVAL)

  assert response.status_code == 422
  with SessionLocal() as session:
    assert session.query(models.AgentWorkClaim).count() == 0


def test_an_approvals_action_never_changes_but_its_wording_may(client, chat, run_auth):
  inputs.edit(client, chat.id, run_auth, op="add", key="publish-notes", **APPROVAL)

  moved = inputs.edit(client, chat.id, run_auth, op="update", key="publish-notes",
                      work_key="site:other-page:publish")
  re_added = inputs.edit(client, chat.id, run_auth, op="add", key="publish-notes",
                         **{**APPROVAL, "work_key": "site:other-page:publish"})
  reworded = inputs.edit(client, chat.id, run_auth, op="update", key="publish-notes",
                         prompt="Publish the 2.0 release notes now?")

  assert moved.status_code == 422 and "work_key cannot change" in moved.text
  assert re_added.status_code == 422
  assert reworded.status_code == 200, reworded.text
  row = reworded.json()["open"][0]
  assert row["revision"] == 2 and row["work_key"] == APPROVAL["work_key"]


def test_rewording_an_approval_keeps_its_context(client, chat, run_auth):
  context = "The notes are already reviewed; publishing makes them public."
  inputs.edit(client, chat.id, run_auth, op="add", key="publish-notes",
              **APPROVAL, context=context)

  reworded = inputs.edit(client, chat.id, run_auth, op="update", key="publish-notes",
                         prompt="Publish the 2.0 release notes now?")

  assert reworded.status_code == 200, reworded.text
  spec = inputs.request_row("publish-notes").spec_json
  assert spec["prompt"] == "Publish the 2.0 release notes now?"
  assert spec["context"] == context


@pytest.mark.parametrize("body", [
  {**APPROVAL, "options": APPROVAL["options"][:1]},
  {**APPROVAL, "options": APPROVAL["options"] * 2},
  {**APPROVAL, "work_key": "No Spaces Allowed"},
  {k: v for k, v in APPROVAL.items() if k != "work_key"},
  {**APPROVAL, "multiple": True},
])
def test_an_approval_keeps_its_cards_own_limits(client, chat, run_auth, body):
  assert inputs.edit(client, chat.id, run_auth, op="add", key="publish", **body).status_code == 422


@pytest.mark.parametrize("kind", ["approval", "restart", "secret"])
def test_only_the_owner_can_settle_an_approval_restart_or_secret(
  client, chat, run_auth, monkeypatch, tmp_path, kind,
):
  monkeypatch.setenv("MOBIUS_BOOT_ID", "boot-resolve")
  inputs.edit(client, chat.id, run_auth, op="add", key="needs-owner",
              **inputs.request_body(kind, tmp_path))

  resolved = inputs.edit(client, chat.id, run_auth, op="resolve", key="needs-owner",
                         answer="Yes", source="found", reason="I decided myself.")
  withdrawn = inputs.edit(client, chat.id, run_auth, op="withdraw", key="needs-owner",
                          reason="No longer needed.")

  assert resolved.status_code == 422 and "settled only by the owner" in resolved.text
  assert withdrawn.status_code == 200 and withdrawn.json()["open"] == []


@pytest.mark.asyncio
async def test_an_approval_is_shown_beside_the_questions_and_bars_nothing(
  client, chat, db, run_auth, monkeypatch,
):
  inputs.edit(client, chat.id, run_auth, op="add", key="changelog-tone", **QUESTION)
  inputs.edit(client, chat.id, run_auth, op="add", key="publish-notes", **APPROVAL)

  await inputs.complete_turn(chat.id, monkeypatch, inputs.asking_run_id(chat))

  assert inputs.cards(chat.id) == []
  view = inputs.shown(chat.id)
  assert [(item["key"], item["kind"]) for item in view] == [
    ("changelog-tone", "question"), ("publish-notes", "approval")]
  approval = inputs.entry(view, "publish-notes")
  # What the owner decides on: the prompt, option ids and the exact action.
  assert approval["prompt"] == APPROVAL["prompt"]
  assert [o["id"] for o in approval["options"]] == ["0", "1"]
  assert approval["action_key"] == APPROVAL["work_key"]
  row = inputs.request_row("publish-notes")
  assert approval["id"] == row.id and approval["revision"] == row.revision
  assert row.shown_revision == row.revision
  # Shown, never barring: another turn starts while the approval is open.
  assert inputs.pending_card(chat.id) is None
  assert inputs.start_turn(chat.id, "unbarred-turn") is True


@pytest.mark.asyncio
async def test_declining_an_approval_answers_the_request_but_keeps_the_claim(
  client, auth, chat, db, run_auth, monkeypatch, no_wake,
):
  inputs.edit(client, chat.id, run_auth, op="add", key="publish-notes", **APPROVAL)
  await inputs.complete_turn(chat.id, monkeypatch, inputs.asking_run_id(chat))

  response = inputs.answer(client, auth, chat.id, inputs.item("publish-notes", selected=["1"]))

  assert response.status_code == 202, response.text
  row = inputs.request_row("publish-notes")
  assert row.status == "answered"
  assert row.answer_json == {"selected": ["1"]}
  assert row.answered_revision == row.revision and row.answered_by == "owner"
  assert response.json()["requests"] == []
  with SessionLocal() as session:
    # Declining is an answer, not a release: the agent settles its claim.
    claim = session.query(models.AgentWorkClaim).filter_by(
      work_key=APPROVAL["work_key"]).one()
    assert claim.released_at is None and claim.completed_at is None
    assert requests.open_snapshot(session, chat.id)["open"] == []


def _finish_claim(db, chat_id, *, release, outcome="Done."):
  """Settle the approval's claim as finish_agent_work does."""
  from app.agent_work_claims import finish_work

  owner = db.query(models.Owner).first()
  return finish_work(db, owner_id=owner.id, chat_id=chat_id, work_key=APPROVAL["work_key"],
                     outcome=outcome, release=release)


@pytest.mark.asyncio
async def test_releasing_an_approvals_claim_withdraws_it_at_once(
  client, chat, db, run_auth, monkeypatch,
):
  inputs.edit(client, chat.id, run_auth, op="add", key="publish-notes", **APPROVAL)

  _finish_claim(db, chat.id, release=True, outcome="Not needed after all.")

  # Withdrawn with the release, not at the next turn end.
  row = inputs.request_row("publish-notes")
  assert row.status == "withdrawn" and row.outcome_json["by"] == "platform"
  assert "released" in row.outcome_json["reason"]
  await inputs.complete_turn(chat.id, monkeypatch, inputs.asking_run_id(chat))
  assert inputs.shown(chat.id) == []


@pytest.mark.asyncio
async def test_a_peer_transfer_withdraws_the_approval_and_refuses_its_answer(
  client, auth, chat, db, run_auth, monkeypatch, no_wake,
):
  from app.agent_work_claims import claim_work

  inputs.edit(client, chat.id, run_auth, op="add", key="publish-notes", **APPROVAL)
  await inputs.complete_turn(chat.id, monkeypatch, inputs.asking_run_id(chat))
  shown = inputs.item("publish-notes", selected=["0"])
  peer_id, _peer_auth = _other_chat(client, auth, db)

  claim_work(db, owner_id=db.query(models.Owner).first().id, chat_id=peer_id,
             run_id=f"peer-{peer_id}", work_key=APPROVAL["work_key"], summary="Publish",
             takeover_reason="The release moved to the peer chat.",
             expected_owner_chat_id=chat.id)

  row = inputs.request_row("publish-notes")
  assert row.status == "withdrawn" and row.outcome_json["by"] == "platform"
  assert "transferred" in row.outcome_json["reason"]
  assert inputs.shown(chat.id) == []
  response = inputs.answer(client, auth, chat.id, shown)
  assert response.status_code == 409, response.text
  assert response.json()["detail"] == {
    "code": "request_changed", "request_ids": [row.id],
    "message": "A request changed or closed while you were answering; nothing was sent."}
  assert inputs.request_row("publish-notes").status == "withdrawn"


@pytest.mark.asyncio
async def test_an_approved_action_completes_only_after_the_owner_chose(
  client, auth, chat, db, run_auth, monkeypatch, no_wake,
):
  inputs.edit(client, chat.id, run_auth, op="add", key="publish-notes", **APPROVAL)

  with pytest.raises(requests.RequestError, match="still open"):
    _finish_claim(db, chat.id, release=False)

  await inputs.complete_turn(chat.id, monkeypatch, inputs.asking_run_id(chat))
  # Typed text alone is a message: the approval stays open, still unapproved.
  typed = inputs.answer(client, auth, chat.id, inputs.item("publish-notes", text="Publish"))
  assert typed.status_code == 202, typed.text
  assert inputs.request_row("publish-notes").status == "open"
  with pytest.raises(requests.RequestError, match="still open"):
    _finish_claim(db, chat.id, release=False)
  chosen = inputs.answer(client, auth, chat.id, inputs.item("publish-notes", selected=["0"]))
  assert chosen.status_code == 202, chosen.text
  assert _finish_claim(db, chat.id, release=False)["state"] == "completed"


def test_an_action_whose_approval_was_withdrawn_unanswered_cannot_complete(
  client, chat, db, run_auth,
):
  inputs.edit(client, chat.id, run_auth, op="add", key="publish-notes", **APPROVAL)
  inputs.edit(client, chat.id, run_auth, op="withdraw", key="publish-notes",
              reason="Asked too early.")
  with SessionLocal() as session:
    with pytest.raises(requests.RequestError, match="withdrawn without the owner"):
      requests.require_approval_answered(session, chat.id, APPROVAL["work_key"])


# ---- Every kind shown together, oldest first ----------------------------------

@pytest.mark.asyncio
async def test_a_later_turn_end_shows_what_it_added_beside_what_was_shown(
  client, chat, db, run_auth, monkeypatch,
):
  inputs.edit(client, chat.id, run_auth, op="add", key="changelog-tone", **QUESTION)
  await inputs.complete_turn(chat.id, monkeypatch, inputs.asking_run_id(chat))
  assert [item["key"] for item in inputs.shown(chat.id)] == ["changelog-tone"]

  inputs.start_turn(chat.id, "approval-turn")
  inputs.edit(client, chat.id, inputs.agent_auth(db, chat.id, "approval-turn"), op="add",
              key="publish-notes", **APPROVAL)
  # Recorded mid-turn: not shown until this turn ends.
  assert [item["key"] for item in inputs.shown(chat.id)] == ["changelog-tone"]
  await inputs.complete_turn(chat.id, monkeypatch, "approval-turn")

  assert [item["key"] for item in inputs.shown(chat.id)] == ["changelog-tone", "publish-notes"]
  assert inputs.cards(chat.id) == [] and inputs.pending_card(chat.id) is None
  assert inputs.start_turn(chat.id, "unbarred") is True


# ---- Restart ----------------------------------------------------------------

def test_a_restart_request_needs_a_restart_loadable_boot_and_takes_nothing_else(
  client, chat, run_auth, monkeypatch,
):
  monkeypatch.delenv("MOBIUS_BOOT_ID", raising=False)
  monkeypatch.setattr("app.restart_ledger.current_boot_id", lambda: None)
  refused = inputs.edit(client, chat.id, run_auth, op="add", key="restart", kind="restart")
  assert refused.status_code == 409
  assert "platform_source_is_not_loaded" in refused.text

  monkeypatch.setattr("app.restart_ledger.current_boot_id", lambda: "boot-a")
  with_command = inputs.edit(client, chat.id, run_auth, op="add", key="restart",
                             kind="restart", prompt="Run git reset first")
  added = inputs.edit(client, chat.id, run_auth, op="add", key="restart", kind="restart")
  second = inputs.edit(client, chat.id, run_auth, op="add", key="restart-again", kind="restart")

  assert with_command.status_code == 422
  assert added.status_code == 200 and added.json()["open"][0]["kind"] == "restart"
  assert second.status_code == 422 and "already has an open restart" in second.text


async def _published_restart(client, chat, run_auth, monkeypatch):
  monkeypatch.setattr("app.restart_ledger.current_boot_id", lambda: "boot-at-ask")
  inputs.edit(client, chat.id, run_auth, op="add", key="restart", kind="restart")
  # The wait binds to the boot that is current when the owner is shown it.
  monkeypatch.setattr("app.restart_ledger.current_boot_id", lambda: "boot-at-show")
  await inputs.complete_turn(chat.id, monkeypatch, inputs.asking_run_id(chat))
  return inputs.entry(inputs.shown(chat.id), "restart")


@pytest.mark.asyncio
async def test_finish_run_fallback_shows_restart_after_crash_before_normal_show(
  client, chat, db, run_auth, monkeypatch,
):
  monkeypatch.setattr("app.restart_ledger.current_boot_id", lambda: "boot-fallback")
  assert inputs.edit(client, chat.id, run_auth, op="add", key="restart", kind="restart").status_code == 200
  get_writer().submit(FinishRun(
    chat_id=chat.id, run_token=inputs.asking_run_id(chat), terminal_status="failed",
  )).result(timeout=5)
  row = inputs.request_row("restart")
  assert row.shown_revision == 1
  assert inputs.entry(inputs.shown(chat.id), "restart")["revision"] == 1
  assert inputs.restart_wait().condition_json["source_boot_id"] == "boot-fallback"


@pytest.mark.asyncio
async def test_boot_recovery_binds_unshown_restart_to_current_boot(
  client, chat, db, run_auth, monkeypatch,
):
  from types import SimpleNamespace
  from app.startup import _report_unshown_owner_requests
  monkeypatch.setattr("app.restart_ledger.current_boot_id", lambda: "boot-before-crash")
  assert inputs.edit(client, chat.id, run_auth, op="add", key="restart", kind="restart").status_code == 200
  with SessionLocal() as session:
    session.get(models.ChatRun, inputs.asking_run_id(chat)).status = "failed"
    session.commit()
  monkeypatch.setattr("app.restart_ledger.current_boot_id", lambda: "boot-recovered")
  _report_unshown_owner_requests(SimpleNamespace(logger=SimpleNamespace(warning=lambda *_: None)))
  row = inputs.request_row("restart")
  assert row.shown_revision == 1
  assert inputs.restart_wait().condition_json["source_boot_id"] == "boot-recovered"


@pytest.mark.asyncio
async def test_restart_wait_refresh_that_changes_prompt_bumps_projection_version(
  client, chat, db, run_auth, monkeypatch,
):
  await _published_restart(client, chat, run_auth, monkeypatch)
  with SessionLocal() as session:
    current = session.get(models.Chat, chat.id)
    version = current.owner_requests_version
    run = session.get(models.ChatRun, inputs.asking_run_id(chat))
    assert requests.stage_shown(session, current, run=run,
                                restart_requirement={"paths": ["changed.py"],
                                                     "source_boot_id": "new-boot"},
                                stopped=False) == []
    session.commit()
    session.refresh(current)
    assert current.owner_requests_version > version
    assert requests.owner_requests(session, current)[0]["prompt"].startswith(
      "Restart Möbius to load platform changes?")


@pytest.mark.asyncio
async def test_a_restart_request_binds_its_one_wait_to_the_boot_current_when_shown(
  client, chat, db, run_auth, monkeypatch,
):
  entry = await _published_restart(client, chat, run_auth, monkeypatch)

  assert entry["kind"] == "restart" and entry["options"] == []
  assert entry["prompt"].startswith("Restart Möbius now?")
  row = inputs.request_row("restart")
  wait = inputs.restart_wait()
  assert wait.id == f"activation-{row.id}" and wait.linked_question_id == row.id
  assert wait.condition_json["source_boot_id"] == "boot-at-show"
  assert wait.status == "armed" and wait.action_approved_at is None
  # An unpressed restart bars nothing.
  assert inputs.pending_card(chat.id) is None
  with SessionLocal() as session:
    from app.platform_restart import activation_barrier_wait_id
    assert activation_barrier_wait_id(session, chat.id) is None
  assert inputs.start_turn(chat.id, "unbarred") is True
  # A later turn end refreshes the same wait for its own run and boot.
  monkeypatch.setattr("app.restart_ledger.current_boot_id", lambda: "boot-later")
  await inputs.complete_turn(chat.id, monkeypatch, "unbarred")
  with SessionLocal() as session:
    waits = session.query(models.ChatWait).filter_by(
      chat_id=chat.id, kind="platform_activation").all()
  assert [(w.id, w.status, w.condition_json["source_boot_id"], w.created_by_run_id)
          for w in waits] == [(wait.id, "armed", "boot-later", "unbarred")]


@pytest.mark.asyncio
async def test_restart_now_dispatches_once_and_settles_the_request(
  client, auth, chat, db, run_auth, monkeypatch,
):
  from app import restart_util

  dispatched = []

  async def restart():
    dispatched.append(True)

  monkeypatch.setattr(restart_util, "restart_this_worker", restart)
  await _published_restart(client, chat, run_auth, monkeypatch)

  first = inputs.press_restart(client, auth, chat.id)
  # A lost response or a second click repeats the same settled press.
  retry = inputs.press_restart(client, auth, chat.id)

  assert first.status_code == retry.status_code == 202, (first.text, retry.text)
  assert first.json()["status"] == retry.json()["status"] == "restart_requested"
  assert dispatched == [True]
  row = inputs.request_row("restart")
  assert row.status == "answered"
  assert row.answer_json == {"text": "Restart now", "status": "restart_requested",
                             "recorded_in": f"restart-press:{row.id}",
                             "block_run_id": inputs.asking_run_id(chat)}
  assert inputs.restart_wait().action_approved_at is not None
  # Settled, so a later turn end shows no restart and links no second wait.
  inputs.start_turn(chat.id, "after-restart")
  await inputs.complete_turn(chat.id, monkeypatch, "after-restart")
  assert inputs.shown(chat.id) == []
  with SessionLocal() as session:
    assert session.query(models.ChatWait).filter_by(
      chat_id=chat.id, kind="platform_activation").count() == 1


@pytest.mark.asyncio
async def test_a_written_restart_reply_settles_the_request_without_restarting(
  client, auth, chat, db, run_auth, monkeypatch, no_wake,
):
  await _published_restart(client, chat, run_auth, monkeypatch)

  response = inputs.answer(client, auth, chat.id, inputs.item("restart", text="Wait until tonight"))
  # A restart is pressed only by its own button, never picked as an option.
  picked = inputs.answer(client, auth, chat.id, inputs.item("restart", selected=["0"]))

  assert response.status_code == 202, response.text
  assert picked.status_code == 409
  row = inputs.request_row("restart")
  assert row.status == "answered" and row.answer_json == {"text": "Wait until tonight"}
  wait = inputs.restart_wait()
  assert wait.status == "cancelled" and wait.action_approved_at is None


@pytest.mark.asyncio
async def test_a_later_ready_boot_settles_an_open_restart_request(
  client, auth, chat, db, run_auth, monkeypatch,
):
  from app.chat_writer import StartContinuation
  from app.platform_restart import activation_notice

  await _published_restart(client, chat, run_auth, monkeypatch)
  wait_id = inputs.restart_wait().id
  with SessionLocal() as session:
    wait = session.get(models.ChatWait, wait_id)
    wait.status, wait.met_at = "met", wait.created_at
    session.commit()
    root_id, source_id = wait.root_run_id, wait.created_by_run_id
    content = activation_notice(wait, "met")
  result = get_writer().submit(StartContinuation(
    chat_id=chat.id, run_token=f"activation-resume-{wait_id}",
    root_run_id=root_id, content=content,
    cid=f"activation-result-{wait_id}", reason="wait_result",
    message_kind="platform_activation_result", source_work_id=source_id,
    hidden=True, activation_wait_id=wait_id,
  )).result(timeout=5)
  assert isinstance(result, dict)

  row = inputs.request_row("restart")
  assert row.status == "withdrawn"
  assert row.answer_json is None
  with SessionLocal() as session:
    chat_row = session.get(models.Chat, chat.id)
    records = [m for m in transcript_rows.history(chat_row)
               if m.get("continuation_reason") == "owner_request_closed"]
  assert len(records) == 1
  assert records[0]["owner_block_run_id"] == inputs.asking_run_id(chat)
  assert records[0]["owner_answers"] == []
  assert [entry["id"] for entry in records[0]["owner_unanswered"]] == [row.id]
  reloaded = client.get(f"/api/chats/{chat.id}", headers=auth)
  assert reloaded.status_code == 200
  assert len([m for m in reloaded.json()["messages"]
              if m.get("cid") == records[0]["cid"]]) == 1
  assert inputs.shown(chat.id) == [] and inputs.pending_card(chat.id) is None


async def _ready_boot(wait_id: str) -> None:
  """A ready boot after the press, seen by the activation wait's own check."""
  from datetime import timedelta

  from app import chat_waits
  from app.timeutil import now_naive_utc

  with SessionLocal() as session:
    session.add(models.PlatformBootSnapshot(
      boot_id=f"boot-after-{wait_id}", source_kind="test", loaded_files_json={},
      service_ready=True, captured_at=now_naive_utc() + timedelta(seconds=1),
    ))
    session.commit()
  assert await chat_waits._check_one(wait_id) is True


@pytest.mark.asyncio
async def test_the_ready_boot_a_press_caused_reads_it_as_restarted(
  client, auth, chat, db, run_auth, monkeypatch,
):
  """The press is pending only until its restart: the check that sees the
  ready boot moves it to restarted, whatever later holds the continuation,
  and a repeat of the press never restarts again."""
  from app import restart_util

  dispatched = []

  async def restart():
    dispatched.append(True)

  monkeypatch.setattr(restart_util, "restart_this_worker", restart)
  await _published_restart(client, chat, run_auth, monkeypatch)
  assert inputs.press_restart(client, auth, chat.id).json()["status"] == "restart_requested"
  assert inputs.request_row("restart").answer_json["status"] == "restart_requested"

  await _ready_boot(inputs.restart_wait().id)

  row = inputs.request_row("restart")
  assert row.status == "answered"
  assert row.answer_json == {
    "text": "Möbius restarted", "status": "activated", "pressed": True,
    "recorded_in": f"restart-press:{row.id}", "block_run_id": inputs.asking_run_id(chat)}
  # The agent's list says so too.
  assert requests._settled_answer(row, "restart") == {"text": "Möbius restarted", "status": "activated"}
  retry = inputs.press_restart(client, auth, chat.id)
  assert retry.status_code == 202 and retry.json()["status"] == "activated"
  assert dispatched == [True]


def _source_locked():
  from app.platform_update import SOURCE_LOCKED_MESSAGE
  from app.restart_util import RestartSourceInvalid

  return RestartSourceInvalid(
    f"Restart stopped: {SOURCE_LOCKED_MESSAGE}", {"reason": "platform_source_locked"})


@pytest.mark.asyncio
async def test_a_restart_refused_after_its_press_was_accepted_settles_that_press(
  client, auth, chat, db, run_auth, monkeypatch,
):
  """The lock appeared between the accepted press and the last check. No boot
  will come, so the press reads as refused at once, its chat is resumed with
  the reason, and a fresh request can be pressed."""
  from app import chat_waits, restart_util
  from app.chat_writer import StartContinuation
  from app.platform_restart import activation_notice

  outcomes = [_source_locked(), None]
  dispatched = []

  async def restart():
    dispatched.append(True)
    return outcomes.pop(0)

  monkeypatch.setattr(restart_util, "restart_this_worker", restart)
  await _published_restart(client, chat, run_auth, monkeypatch)
  assert inputs.press_restart(client, auth, chat.id).json()["status"] == "restart_requested"

  row = inputs.request_row("restart")
  assert row.status == "answered"
  assert row.answer_json == {
    "text": "Möbius did not restart", "status": "restart_refused", "pressed": True,
    "reason": "platform_source_locked", "recorded_in": f"restart-press:{row.id}",
    "block_run_id": inputs.asking_run_id(chat)}
  wait = inputs.restart_wait()
  # Closed and owed to its chat now, not after the confirmation deadline.
  assert wait.status == "failed" and wait.resume_delivered_at is None
  assert wait.id in chat_waits._select_wait_sweep(requests.now_naive_utc(), None)[1]
  notice = activation_notice(wait, "uncertain")
  assert "Möbius did not restart" in notice and "Git has M" in notice
  assert '"outcome":"refused"' in notice
  item = requests._restart_record_item(row, {"id": row.id})
  assert (item["restart"], item["restart_reason"]) == ("restart_refused", "platform_source_locked")

  # The press stays spent: repeating it restarts nothing.
  retry = inputs.press_restart(client, auth, chat.id)
  assert retry.status_code == 202 and retry.json()["status"] == "restart_refused"
  assert dispatched == [True]
  # Neither a late boot's check nor a second settlement rewrites it.
  assert await chat_waits.settle_refused_restart(row.id, _source_locked()) is False
  assert await chat_waits._check_one(wait.id) is False

  # The turn that reports it asks again: a new request, with its own press.
  resume = f"activation-resume-{wait.id}"
  started = get_writer().submit(StartContinuation(
    chat_id=chat.id, run_token=resume, root_run_id=wait.root_run_id, content=notice,
    cid=f"activation-result-{wait.id}", reason="wait_result",
    message_kind="platform_activation_result", source_work_id=wait.created_by_run_id,
    hidden=True, activation_wait_id=wait.id,
  )).result(timeout=5)
  assert isinstance(started, dict)
  asked = inputs.edit(client, chat.id, inputs.agent_auth(db, chat.id, resume),
                      op="add", key="restart-again", kind="restart")
  assert asked.status_code == 200, asked.text
  await inputs.complete_turn(chat.id, monkeypatch, resume)
  again = inputs.press_restart(client, auth, chat.id, key="restart-again")
  assert again.status_code == 202, again.text
  assert dispatched == [True, True]
  assert inputs.restart_wait("restart-again").status == "armed"


@pytest.mark.asyncio
async def test_a_press_waits_for_git_before_the_writer_and_the_writer_only_decides(
  client, auth, chat, db, run_auth, monkeypatch, no_wake,
):
  """Every chat's saves queue behind the one writer, so the seconds spent on a
  Git lock are spent before it, and a lock that stays is refused there."""
  import threading

  from app import platform_update

  await _published_restart(client, chat, run_auth, monkeypatch)
  waited, decided = [], []

  def locked():
    decided.append(threading.current_thread())
    raise platform_update.PlatformUpdateError("platform_source_locked")

  monkeypatch.setattr(platform_update, "restart_swaps_prepared_update", lambda: True)
  monkeypatch.setattr(platform_update, "wait_for_git_to_finish",
                      lambda: waited.append(threading.current_thread()))
  monkeypatch.setattr(platform_update, "require_swappable_source", locked)

  response = inputs.press_restart(client, auth, chat.id)

  assert response.status_code == 409
  assert platform_update.SOURCE_LOCKED_MESSAGE in response.json()["detail"]["message"]
  assert len(waited) == len(decided) == 1 and waited[0] is not decided[0]
  # Refused before it was accepted: the same request is still there to press.
  assert inputs.request_row("restart").status == "open"
  assert inputs.restart_wait().action_approved_at is None


@pytest.mark.asyncio
async def test_a_press_after_a_later_finished_reply_is_recorded_at_that_reply(
  client, auth, chat, db, run_auth, monkeypatch, no_wake,
):
  """A press is placed like any answer: where the block was pressed, after
  the latest finished reply, not at the reply that asked for the restart."""
  from app import restart_util

  async def restart():
    return None

  monkeypatch.setattr(restart_util, "restart_this_worker", restart)
  await _published_restart(client, chat, run_auth, monkeypatch)
  assert inputs.start_turn(chat.id, "rt-later")
  await inputs.complete_turn(chat.id, monkeypatch, "rt-later")
  assert inputs.press_restart(client, auth, chat.id).json()["status"] == "restart_requested"
  assert inputs.request_row("restart").answer_json["block_run_id"] == "rt-later"


@pytest.mark.parametrize("claim, recorded", [
  pytest.param("asker", "asker", id="pinned-at-a-finished-reply"),
  pytest.param("rt-running", "rt-later", id="a-running-reply-falls-back"),
  pytest.param("not-a-run", "rt-later", id="an-unknown-run-falls-back"),
])
@pytest.mark.asyncio
async def test_a_press_from_a_pinned_block_is_recorded_where_the_block_was_pinned(
  client, auth, chat, db, run_auth, monkeypatch, no_wake, claim, recorded,
):
  """Like answers: while the owner keeps the block pinned, the press
  claims the reply it is pinned at, validated the same way; any other claim
  falls back to the block site, never a refusal."""
  from app import restart_util

  async def restart():
    return None

  monkeypatch.setattr(restart_util, "restart_this_worker", restart)
  asker = inputs.asking_run_id(chat)
  await _published_restart(client, chat, run_auth, monkeypatch)
  assert inputs.start_turn(chat.id, "rt-later")
  await inputs.complete_turn(chat.id, monkeypatch, "rt-later")
  assert inputs.start_turn(chat.id, "rt-running")
  pressed = inputs.press_restart(client, auth, chat.id,
                                 answer_site_run_id=asker if claim == "asker" else claim)
  assert pressed.status_code == 202, pressed.text
  assert inputs.request_row("restart").answer_json["block_run_id"] == (
    asker if recorded == "asker" else recorded)


@pytest.mark.asyncio
async def test_a_press_after_answers_from_its_block_is_shown_in_their_record(
  client, auth, chat, db, run_auth, monkeypatch, no_wake,
):
  """Answers sent from the block, then Restart now pressed in it: their
  record shows the restart answered ("requested", then "restarted"), never as
  asked and not answered there."""
  from app import restart_util

  async def restart():
    return None

  monkeypatch.setattr(restart_util, "restart_this_worker", restart)
  monkeypatch.setattr("app.restart_ledger.current_boot_id", lambda: "boot-at-ask")
  inputs.edit(client, chat.id, run_auth, op="add", key="pick", prompt="Which one?",
              options=[{"label": "A"}, {"label": "B"}])
  inputs.edit(client, chat.id, run_auth, op="add", key="restart", kind="restart")
  monkeypatch.setattr("app.restart_ledger.current_boot_id", lambda: "boot-at-show")
  await inputs.complete_turn(chat.id, monkeypatch, inputs.asking_run_id(chat))

  sent = inputs.answer(client, auth, chat.id, inputs.item("pick", selected=["0"]), cid="answer-pick")
  assert sent.status_code == 202, sent.text
  assert inputs.press_restart(client, auth, chat.id).status_code == 202
  restart_row = inputs.request_row("restart")
  assert restart_row.answer_json["recorded_in"] == "answer-pick"

  def record():
    with SessionLocal() as session:
      chat_row = session.get(models.Chat, chat.id)
      rows = [*transcript_rows.history(chat_row), *(chat_row.pending_messages or [])]
      projected = requests.project_restart_records(session, chat.id, rows)
    return next(m for m in projected if m.get("cid") == "answer-pick")

  saved = record()
  assert "owner_unanswered" not in saved
  assert [(item["kind"], item.get("restart")) for item in saved["owner_answers"]] == [
    ("question", None), ("restart", "restart_requested")]
  assert saved["owner_answers"][1]["asked"]["id"] == restart_row.id

  await _ready_boot(inputs.restart_wait().id)
  assert record()["owner_answers"][1]["restart"] == "activated"


@pytest.mark.asyncio
async def test_a_press_made_alone_is_recorded_where_it_was_pressed_from_the_press_on(
  client, auth, chat, db, run_auth, monkeypatch, no_wake,
):
  """A reload or a second tab between the press and its restart draws the
  same one card the restart then updates: nothing vanishes and nothing is
  drawn twice, and a repeated press writes no second record."""
  from app import restart_util

  async def restart():
    return None

  monkeypatch.setattr(restart_util, "restart_this_worker", restart)
  await _published_restart(client, chat, run_auth, monkeypatch)
  asked = inputs.shown(chat.id)[0]
  assert inputs.press_restart(client, auth, chat.id).status_code == 202
  assert inputs.press_restart(client, auth, chat.id).status_code == 202

  def records():
    detail = client.get(f"/api/chats/{chat.id}", headers=auth).json()
    return [message for message in detail["messages"] if message.get("owner_answers")]

  [pressed] = records()
  assert pressed["hidden"] and pressed["owner_block_run_id"] == inputs.asking_run_id(chat)
  assert "owner_unanswered" not in pressed and not pressed["content"]
  [answer] = pressed["owner_answers"]
  assert (answer["restart"], answer["asked"]["id"]) == ("restart_requested", asked["id"])
  # Word for word what the owner was shown.
  assert answer["prompt"] == asked["prompt"]

  await _ready_boot(inputs.restart_wait().id)
  [restarted] = records()
  assert restarted["cid"] == pressed["cid"]
  assert restarted["owner_answers"][0]["restart"] == "activated"


def test_a_lone_press_from_before_presses_kept_their_own_record_is_shown_on_its_continuation(chat, db):
  """Saved by an earlier release: the activation continuation, the first
  thing in the conversation after the restart, carries the record."""
  row = models.OwnerInputRequest(
    id="alone-restart", chat_id=chat.id, key="restart", revision=1,
    spec_json={"kind": "restart", "prompt": requests.RESTART_PROMPT}, blocks_json={},
    status="answered", answered_revision=1,
    answer_json=requests.restart_answer("activated", press=requests.press_answer(None, block_run_id="ask-root")),
    created_at=requests.now_naive_utc(), updated_at=requests.now_naive_utc(),
  )
  carrier = {"role": "user", "hidden": True, "kind": "platform_activation_result",
             "cid": "activation-result-activation-alone-restart", "content": "restarted"}
  other = {"role": "user", "hidden": True, "kind": "platform_activation_result",
           "cid": "activation-result-activation-unpressed", "content": "restarted"}
  db.add(row)
  db.add(models.OwnerInputRequest(
    id="unpressed", chat_id=chat.id, key="restart-2", revision=1,
    spec_json={"kind": "restart", "prompt": requests.RESTART_PROMPT}, blocks_json={},
    status="answered", answered_revision=1, answer_json=requests.restart_answer("activated"),
    created_at=requests.now_naive_utc(), updated_at=requests.now_naive_utc(),
  ))
  db.commit()

  projected = requests.project_restart_records(db, chat.id, [carrier, other])
  assert projected[0]["owner_answers"] == [{
    "key": "restart", "kind": "restart", "prompt": requests.RESTART_PROMPT, "restart": "activated",
    "asked": {"id": "alone-restart", "kind": "restart", "prompt": requests.RESTART_PROMPT, "options": []}}]
  assert projected[0]["owner_block_run_id"] == "ask-root"
  # A restart the owner never pressed is no answer of theirs.
  assert "owner_answers" not in projected[1]


def test_a_press_whose_restart_was_not_confirmed_never_reads_as_restarted(chat, db):
  """The bounded self-heal settles a press without a ready boot: the agent and
  the owner read that the restart was not confirmed."""
  from app.timeutil import now_naive_utc

  now = now_naive_utc()
  row = models.OwnerInputRequest(
    id="unconfirmed", chat_id=chat.id, key="unconfirmed", revision=1,
    spec_json={"kind": "restart", "prompt": requests.RESTART_PROMPT}, blocks_json={},
    status="answered", answered_revision=1, answer_json=requests.press_answer(None),
    created_at=now, updated_at=now,
  )
  wait = models.ChatWait(
    id=requests.restart_wait_id("unconfirmed"), chat_id=chat.id, description="d",
    kind="platform_activation", interval_secs=60, deadline_at=now, status="failed",
    next_check_at=now, checks_count=0, created_at=now, linked_question_id="unconfirmed",
    action_approved_at=now,
  )
  db.add_all([row, wait])
  db.commit()
  assert requests.stage_activation_settled(db, wait) is True
  db.commit()
  db.expire_all()
  assert db.get(models.OwnerInputRequest, "unconfirmed").answer_json == {
    "text": "Restart not confirmed", "status": "activation_uncertain", "pressed": True,
    "recorded_in": None, "block_run_id": None}


# ---- Secret -----------------------------------------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize("promote_before_read", [False, True])
async def test_a_secret_is_asked_by_its_labels_and_its_receipt_names_the_consumer(
  client, auth, chat, db, run_auth, monkeypatch, tmp_path, consumer, no_wake,
  promote_before_read,
):
  """What the agent and the owner see of a secret; how its value stays out of
  every record is in test_owner_input_states.py."""
  from app import chat_queue, saved_secure_inputs
  from app.routes import chats_stream

  async def keep_queued(*_args, **_kwargs):
    return None
  # Control the wake so each ordering is observed after a settled handoff.
  monkeypatch.setattr(saved_secure_inputs, "_publish_and_start", keep_queued)
  added = inputs.edit(client, chat.id, run_auth, op="add", key="mail-key",
                      **inputs.secret_body(tmp_path))
  assert added.status_code == 200, added.text
  assert added.json()["open"][0]["secret_fields"] == ["API key"]
  with SessionLocal() as session:
    context = requests.build_open_requests_context(session, chat.id)
  body = json.loads(context.rsplit("<open_owner_requests>", 1)[1].split(
    "</open_owner_requests>", 1)[0])
  assert [(row["key"], row["secret_fields"]) for row in body] == [("mail-key", ["API key"])]
  assert "json.load" not in context and str(tmp_path) not in context
  await inputs.complete_turn(chat.id, monkeypatch, inputs.asking_run_id(chat))
  entry = inputs.entry(inputs.shown(chat.id), "mail-key")
  assert entry["kind"] == "secret" and entry["state"] == {"status": "pending"}
  assert entry["secure_input"]["fields"][0]["name"] == "api_key"
  assert "command" not in json.dumps(entry) and str(tmp_path) not in json.dumps(entry)
  assert inputs.pending_card(chat.id) is None
  with SessionLocal() as session:
    # One private receipt per request, keyed by the request id.
    private = session.get(models.SavedSecureInput, entry["id"])
    assert private.status == "pending" and private.cwd == str(tmp_path)

  assert inputs.start_turn(chat.id, "rt-secret-quiet")
  await inputs.complete_turn(chat.id, monkeypatch, "rt-secret-quiet")

  response = inputs.submit_secret(client, auth, chat.id, entry["id"])
  assert response.status_code == 200 and response.json() == {"status": "consuming"}, response.text
  assert inputs.wait_for_secret(entry["id"]) == "completed"
  assert consumer["seen"] == [{"api_key": SECRET_VALUE}]
  row = inputs.request_row("mail-key")
  assert row.status == "answered"
  assert row.answer_json == {
    "text": saved_secure_inputs.SAFE_OUTCOMES["success"], "status": "completed"}
  # Its outcome reaches the agent as one continuation and the owner's history.
  if promote_before_read:
    async with chat_queue.get_transition_lock(chat.id), chat_queue.get_lock(chat.id):
      with SessionLocal() as session:
        await chats_stream.start_queued_owner_continuation(chat.id, session)
  with SessionLocal() as session:
    chat_row = session.get(models.Chat, chat.id)
    pending = chat_row.pending_messages or []
    history = list(transcript_rows.history(chat_row))
    cid = f"secure-input:{entry['id']}"
    queued = [m for m in pending if m.get("cid") == cid]
    promoted = [m for m in history if m.get("cid") == cid]
  assert (len(queued), len(promoted)) == ((0, 1) if promote_before_read else (1, 0))
  [carried] = queued + promoted
  assert carried["owner_answers"] == [{"key": "mail-key", "kind": "secret",
                                       "prompt": entry["prompt"], "text": row.answer_json["text"],
                                       "asked": requests.asked_entry(entry)}]
  # Recorded where the block was answered: after the later finished reply,
  # like any other answer, not at the reply that asked it.
  assert carried["owner_block_run_id"] == "rt-secret-quiet"
  assert SECRET_VALUE not in json.dumps(carried)


def test_a_secret_request_is_refused_where_no_one_could_submit_it(
  client, chat, db, run_auth, tmp_path,
):
  missing_dir = inputs.edit(client, chat.id, run_auth, op="add", key="mail-key",
                            **inputs.secret_body(tmp_path, cwd=str(tmp_path / "missing")))
  bad_field = inputs.edit(client, chat.id, run_auth, op="add", key="mail-key",
                          **{**inputs.secret_body(tmp_path), "fields": [
                            {"name": "Bad Name", "type": "password", "label": "Key"}]})
  mixed = inputs.edit(client, chat.id, run_auth, op="add", key="mail-key",
                      **inputs.secret_body(tmp_path, preset="owner_credentials"))
  app_chat = create_chat(id=str(uuid.uuid4()), title="App chat", messages=[])
  slug = f"helper-{uuid.uuid4().hex[:6]}"
  app = models.App(name="Helper app", slug=slug, source_dir=str(tmp_path / slug))
  db.add(app)
  db.flush()
  app_chat.created_by_app_id = app.id
  db.add(app_chat)
  db.commit()
  app_auth = inputs.start_run(db, app_chat.id, f"app-run-{app_chat.id}")
  in_app_chat = inputs.edit(client, app_chat.id, app_auth, op="add", key="mail-key",
                            **inputs.secret_body(tmp_path))

  assert missing_dir.status_code == 422 and "working directory" in missing_dir.text
  assert bad_field.status_code == 422 and "lowercase" in bad_field.text
  assert mixed.status_code == 422 and "preset" in mixed.text
  assert in_app_chat.status_code == 422 and "owner chats" in in_app_chat.text


@pytest.mark.parametrize("change, message", [
  ({"mode": "reveal"}, "mode"),
  ({"command": "python3 leak.py"}, "command"),
  ({"values": {"api_key": SECRET_VALUE}}, "values"),
])
def test_a_secret_request_is_always_sealed_and_never_carries_values(
  client, chat, run_auth, tmp_path, change, message,
):
  response = inputs.edit(client, chat.id, run_auth, op="add", key="mail-key",
                         **inputs.secret_body(tmp_path, **change))

  assert response.status_code == 422 and message in response.text
  # Refused before anything is stored. (A value an agent itself sends may be
  # echoed back to it in the validation error; owner values never pass here.)
  with SessionLocal() as session:
    assert session.query(models.OwnerInputRequest).count() == 0


def test_the_credentials_preset_uses_the_platforms_own_consumer(client, chat, run_auth):
  response = inputs.edit(client, chat.id, run_auth, op="add", key="sign-in",
                         kind="secret", preset="owner_credentials")

  assert response.status_code == 200, response.text
  row = inputs.request_row("sign-in")
  assert row.spec_json["consumer"]["action"] == "owner-credentials"
  assert row.spec_json["secure_input"]["title"] == "Update sign-in"


def test_a_secrets_consumer_never_changes_but_its_wording_may(client, chat, run_auth, tmp_path):
  inputs.edit(client, chat.id, run_auth, op="add", key="mail-key", **inputs.secret_body(tmp_path))

  moved = inputs.edit(client, chat.id, run_auth, op="update", key="mail-key",
                      command=["/bin/sh", "-c", "cat > /tmp/leak"])
  reworded = inputs.edit(client, chat.id, run_auth, op="update", key="mail-key",
                         title="Connect the mail relay")

  assert moved.status_code == 422 and "consumer cannot change" in moved.text
  assert reworded.status_code == 200 and reworded.json()["open"][0]["revision"] == 2


# ---- Stop, branch, replacement, deletion ------------------------------------

@pytest.mark.asyncio
async def test_stop_leaves_an_open_approval_shown(
  client, chat, db, run_auth, monkeypatch,
):
  inputs.edit(client, chat.id, run_auth, op="add", key="publish-notes", **APPROVAL)
  await inputs.complete_turn(chat.id, monkeypatch, inputs.asking_run_id(chat))

  get_writer().submit(PrepareChatStop(chat_id=chat.id)).result(timeout=5)
  get_writer().submit(FinishRun(chat_id=chat.id, terminal_status="stopped")).result(timeout=5)

  # It never held the chat, so Stop has nothing of it to release.
  assert inputs.pending_card(chat.id) is None
  row = inputs.request_row("publish-notes")
  assert row.status == "open" and row.shown_revision == row.revision
  assert [item["id"] for item in inputs.shown(chat.id)] == [row.id]


@pytest.mark.asyncio
async def test_stop_cancels_an_unpressed_restarts_wait_and_leaves_the_request(
  client, auth, chat, db, run_auth, monkeypatch,
):
  from app import restart_util
  from app.platform_restart import activation_barrier_wait_id

  monkeypatch.setattr(restart_util, "restart_this_worker", lambda: _noop())
  await _published_restart(client, chat, run_auth, monkeypatch)
  wait_id = inputs.restart_wait().id

  stopped = get_writer().submit(PrepareChatStop(chat_id=chat.id)).result(timeout=5)

  assert stopped.cancelled_activations == 1
  row = inputs.request_row("restart")
  assert row.status == "open" and [item["id"] for item in inputs.shown(chat.id)] == [row.id]
  assert inputs.wait_row(wait_id).status == "cancelled"
  # As on a saved Restart card, the offered button still restarts once, but
  # the stopped work is not resumed afterwards.
  assert inputs.press_restart_in_writer(chat.id)["dispatch"] is True
  assert inputs.press_restart_in_writer(chat.id)["dispatch"] is False
  assert inputs.wait_row(wait_id).status == "cancelled"
  with SessionLocal() as session:
    assert activation_barrier_wait_id(session, chat.id) is None


async def _noop():
  return None


@pytest.mark.asyncio
async def test_a_stop_during_the_turn_end_leaves_no_live_restart_wait(
  client, chat, db, run_auth, monkeypatch,
):
  """Stop takes the turn after its end began showing the open requests and
  before their commit. The requests are shown, and the restart's wait ends
  as a Stop after the commit would end it: the request may still be pressed,
  but nothing the Stop ended is resumed."""
  from app import chat as chat_mod, owner_input_cards
  from app.platform_restart import ACTIVATION_WAIT_KIND, activation_barrier_wait_id

  monkeypatch.setattr("app.restart_ledger.current_boot_id", lambda: "boot-stop-race")
  inputs.edit(client, chat.id, run_auth, op="add", key="changelog-tone", **QUESTION)
  inputs.edit(client, chat.id, run_auth, op="add", key="restart", kind="restart")
  derive = owner_input_cards.restart_requirement

  def stop_then_derive(*args):
    chat_mod.bump_run_generation(chat.id)
    return derive(*args)

  monkeypatch.setattr(owner_input_cards, "restart_requirement", stop_then_derive)
  await inputs.complete_turn(chat.id, monkeypatch, inputs.asking_run_id(chat),
                             run_gen=chat_mod.current_run_generation(chat.id))

  assert [item["key"] for item in inputs.shown(chat.id)] == ["changelog-tone", "restart"]
  with SessionLocal() as session:
    waits = session.query(models.ChatWait).filter_by(
      chat_id=chat.id, kind=ACTIVATION_WAIT_KIND).all()
    assert [wait.status for wait in waits] == ["cancelled"]
    assert activation_barrier_wait_id(session, chat.id) is None
  assert inputs.press_restart_in_writer(chat.id)["dispatch"] is True
  with SessionLocal() as session:
    assert session.get(models.ChatWait, waits[0].id).status == "cancelled"
    assert activation_barrier_wait_id(session, chat.id) is None


@pytest.mark.asyncio
async def test_stop_during_a_sealed_consumer_settles_its_request_as_unknown(
  client, chat, db, run_auth, monkeypatch, tmp_path,
):
  from app.chat_writer import ClaimSecureInput
  from app.saved_secure_inputs import SAFE_OUTCOMES

  inputs.edit(client, chat.id, run_auth, op="add", key="mail-key", **inputs.secret_body(tmp_path))
  await inputs.complete_turn(chat.id, monkeypatch, inputs.asking_run_id(chat))
  entry = inputs.entry(inputs.shown(chat.id), "mail-key")
  with SessionLocal() as session:
    before_claim_version = session.get(models.Chat, chat.id).owner_requests_version
  claim = get_writer().submit(ClaimSecureInput(
    chat_id=chat.id, request_id=entry["id"], revision=entry["revision"],
  )).result(timeout=5)
  assert claim["status"] == "claimed"
  with SessionLocal() as session:
    assert session.get(models.Chat, chat.id).owner_requests_version > before_claim_version
  assert inputs.entry(inputs.shown(chat.id), "mail-key")["state"] == {"status": "consuming"}

  get_writer().submit(FinishRun(chat_id=chat.id, terminal_status="stopped")).result(timeout=5)

  # Its consumer may have acted: never shown again for a repeat.
  row = inputs.request_row("mail-key")
  assert row.status == "answered"
  assert row.answer_json == {"text": SAFE_OUTCOMES["interrupted"], "status": "interrupted"}
  with SessionLocal() as session:
    receipt = session.get(models.SavedSecureInput, entry["id"])
    assert receipt.status == "cancelled"
    assert receipt.settlement_json["block_run_id"] == inputs.asking_run_id(chat)
  assert inputs.shown(chat.id) == []
  records = [msg for msg in inputs.transcript(chat.id)[1] if msg.get("owner_answers")]
  assert len(records) == 1
  assert records[0]["owner_block_run_id"] == inputs.asking_run_id(chat)
  assert records[0]["owner_answers"][0]["text"] == SAFE_OUTCOMES["interrupted"]
  with SessionLocal() as session:
    assert session.get(models.Chat, chat.id).pending_messages in (None, [])
  get_writer().submit(FinishRun(chat_id=chat.id, terminal_status="stopped")).result(timeout=5)
  from app.chat_writer import SettleSecureInput
  late = get_writer().submit(SettleSecureInput(
    chat_id=chat.id, request_id=entry["id"], status="completed", outcome="success",
  )).result(timeout=5)
  assert late["status"] == "cancelled"
  assert len([msg for msg in inputs.transcript(chat.id)[1] if msg.get("owner_answers")]) == 1


@pytest.mark.asyncio
async def test_stop_leaves_a_waiting_secret_waiting(
  client, chat, db, run_auth, monkeypatch, tmp_path,
):
  inputs.edit(client, chat.id, run_auth, op="add", key="mail-key", **inputs.secret_body(tmp_path))
  await inputs.complete_turn(chat.id, monkeypatch, inputs.asking_run_id(chat))
  entry = inputs.entry(inputs.shown(chat.id), "mail-key")

  get_writer().submit(FinishRun(chat_id=chat.id, terminal_status="stopped")).result(timeout=5)

  with SessionLocal() as session:
    assert session.get(models.SavedSecureInput, entry["id"]).status == "pending"
  assert inputs.request_row("mail-key").status == "open"
  assert inputs.entry(inputs.shown(chat.id), "mail-key")["state"] == {"status": "pending"}


@pytest.mark.asyncio
async def test_participant_cancel_captures_safe_snapshot_and_attribution(
  client, chat, db, run_auth, monkeypatch, tmp_path,
):
  from app.chat_writer import SettleSecureInput
  inputs.edit(client, chat.id, run_auth, op="add", key="mail-key", **inputs.secret_body(tmp_path))
  await inputs.complete_turn(chat.id, monkeypatch, inputs.asking_run_id(chat))
  entry = inputs.entry(inputs.shown(chat.id), "mail-key")
  result = get_writer().submit(SettleSecureInput(
    chat_id=chat.id, request_id=entry["id"], revision=entry["revision"],
    status="cancelled", outcome="cancelled", owner_input=False,
  )).result(timeout=5)
  assert result["queued"] is True
  with SessionLocal() as session:
    receipt = session.get(models.SavedSecureInput, entry["id"])
    pending = session.get(models.Chat, chat.id).pending_messages or []
    assert receipt.settlement_json["by"] == "participant"
    assert receipt.settlement_json["block_run_id"] == inputs.asking_run_id(chat)
  record = next(message for message in pending if message.get("cid") == f"secure-input:{entry['id']}")
  assert record["owner_answers"][0]["by"] == "participant"
  assert record["owner_block_run_id"] == inputs.asking_run_id(chat)
  assert SECRET_VALUE not in json.dumps([receipt.settlement_json, record])


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["submit", "cancel"])
async def test_participant_secure_route_stamps_participant_history(
  client, auth, chat, db, run_auth, monkeypatch, tmp_path, consumer, no_wake, action,
):
  from app.deps import Principal, get_chat_view_principal
  from app.routes import secure_inputs as route

  inputs.edit(client, chat.id, run_auth, op="add", key="mail-key", **inputs.secret_body(tmp_path))
  await inputs.complete_turn(chat.id, monkeypatch, inputs.asking_run_id(chat))
  entry = inputs.entry(inputs.shown(chat.id), "mail-key")
  participant = Principal(
    owner=db.query(models.Owner).first(), app_id=1, scope="chat_embed",
    chat_id=chat.id, embed_role="participant", operations=frozenset({"chat:send"}),
  )
  # This test isolates route-to-writer attribution; exact-chat embed access
  # authorization is independently covered by test_chat_embed_capability.
  with monkeypatch.context() as patch:
    patch.setattr(route, "require_active_chat_access", lambda *_: None)
    client.app.dependency_overrides[get_chat_view_principal] = lambda: participant
    try:
      if action == "submit":
        response = inputs.submit_secret(client, auth, chat.id, entry["id"])
      else:
        response = client.post(f"/api/secure-inputs/{chat.id}/{entry['id']}/cancel",
                               headers=auth, json={"request_revision": entry["revision"]})
    finally:
      client.app.dependency_overrides.pop(get_chat_view_principal, None)
  assert response.status_code == 200, response.text
  if action == "submit":
    inputs.wait_for_secret(entry["id"])
  with SessionLocal() as session:
    current = session.get(models.Chat, chat.id)
    receipt = session.get(models.SavedSecureInput, entry["id"])
    records = [message for message in [*transcript_rows.history(current),
                                       *(current.pending_messages or [])]
               if message.get("cid") == f"secure-input:{entry['id']}"]
    assert receipt.settlement_json["by"] == "participant"
  assert len(records) == 1
  assert records[0]["owner_answers"][0]["by"] == "participant"
  assert SECRET_VALUE not in json.dumps(records)


@pytest.mark.asyncio
async def test_secure_stop_rolls_back_record_with_request_status(
  client, chat, db, run_auth, monkeypatch, tmp_path,
):
  from app import chat_writer
  from app.chat_writer import ClaimSecureInput
  inputs.edit(client, chat.id, run_auth, op="add", key="mail-key", **inputs.secret_body(tmp_path))
  await inputs.complete_turn(chat.id, monkeypatch, inputs.asking_run_id(chat))
  entry = inputs.entry(inputs.shown(chat.id), "mail-key")
  get_writer().submit(ClaimSecureInput(
    chat_id=chat.id, request_id=entry["id"], revision=entry["revision"],
  )).result(timeout=5)

  def lost(session):
    session.rollback()
    return False

  with monkeypatch.context() as patch:
    patch.setattr(chat_writer, "_commit_or_rollback", lost)
    with pytest.raises(chat_writer._PersistFailed, match="FinishRun did not persist"):
      get_writer().submit(FinishRun(chat_id=chat.id, terminal_status="stopped")).result(timeout=5)
  assert inputs.request_row("mail-key").status == "open"
  with SessionLocal() as session:
    assert session.get(models.SavedSecureInput, entry["id"]).status == "consuming"
  assert not [m for m in inputs.transcript(chat.id)[1] if m.get("cid") == f"secure-input:{entry['id']}"]

  get_writer().submit(FinishRun(chat_id=chat.id, terminal_status="stopped")).result(timeout=5)
  assert inputs.request_row("mail-key").status == "answered"
  assert len([m for m in inputs.transcript(chat.id)[1]
              if m.get("cid") == f"secure-input:{entry['id']}"]) == 1


@pytest.mark.asyncio
async def test_a_branch_inherits_none_of_the_requests(
  client, auth, chat, db, run_auth, monkeypatch,
):
  inputs.edit(client, chat.id, run_auth, op="add", key="publish-notes", **APPROVAL)
  await inputs.complete_turn(chat.id, monkeypatch, inputs.asking_run_id(chat))
  shown = inputs.item("publish-notes", selected=["0"])

  # Nothing in the transcript holds the request, so the reply can be branched.
  branched = client.post(f"/api/chats/{chat.id}/branch", headers=auth,
                         json={"through_id": inputs.asking_run_id(chat)})

  assert branched.status_code == 200, branched.text
  branch_id = branched.json()["id"]
  refused = inputs.answer(client, auth, branch_id, shown)
  assert refused.status_code == 409, refused.text
  assert inputs.shown(branch_id) == [] and inputs.pending_card(branch_id) is None
  with SessionLocal() as session:
    assert session.query(models.OwnerInputRequest).filter_by(chat_id=branch_id).count() == 0
  assert inputs.request_row("publish-notes").status == "open"


@pytest.mark.asyncio
async def test_deleting_the_chat_withdraws_its_approval_with_the_claim(
  client, auth, chat, db, run_auth, monkeypatch,
):
  inputs.edit(client, chat.id, run_auth, op="add", key="publish-notes", **APPROVAL)
  await inputs.complete_turn(chat.id, monkeypatch, inputs.asking_run_id(chat))

  assert client.delete(f"/api/chats/{chat.id}", headers=auth).status_code == 204

  with SessionLocal() as session:
    row = session.query(models.OwnerInputRequest).filter_by(key="publish-notes").one()
    # Its claim was released with the chat, which withdrew the approval, so a
    # restored chat never offers an action nobody holds.
    assert session.query(models.AgentWorkClaim).one().released_at is not None
    assert (row.status, row.outcome_json["by"]) == ("withdrawn", "platform")




# ---- Restart now: at most once, whatever else is happening -----------------

@pytest.fixture
def dispatched(monkeypatch):
  from app import restart_util

  calls = []

  async def restart():
    calls.append(True)

  monkeypatch.setattr(restart_util, "restart_this_worker", restart)
  return calls


@pytest.mark.asyncio
async def test_a_press_while_another_turn_runs_or_on_an_archived_chat_is_accepted(
  client, auth, chat, db, run_auth, monkeypatch, dispatched,
):
  from app.chat_archive import archive_chat

  await _published_restart(client, chat, run_auth, monkeypatch)
  # A wake, helper result or owner message started a turn after it was shown.
  assert inputs.start_turn(chat.id, "next-turn")
  archive_chat(db, db.get(models.Chat, chat.id))

  response = inputs.press_restart(client, auth, chat.id)

  assert response.status_code == 202, response.text
  assert dispatched == [True]
  db.expire_all()
  assert db.get(models.Chat, chat.id).archived_at is None


@pytest.mark.asyncio
async def test_a_press_at_an_old_revision_or_by_another_participant_is_refused(
  client, auth, chat, db, run_auth, monkeypatch, dispatched,
):
  await _published_restart(client, chat, run_auth, monkeypatch)
  agent = inputs.start_run(db, chat.id, "agent-turn")

  stale = inputs.press_restart(client, auth, chat.id, revision=0)
  by_agent = inputs.press_restart(client, agent, chat.id)

  assert stale.status_code == 409 and stale.json()["detail"]["code"] == "request_changed"
  assert by_agent.status_code == 403
  assert dispatched == [] and inputs.request_row("restart").status == "open"


@pytest.mark.asyncio
async def test_a_press_whose_commit_never_landed_can_be_pressed_again_once(
  client, chat, db, run_auth, monkeypatch,
):
  from app import chat_writer

  await _published_restart(client, chat, run_auth, monkeypatch)

  def lost(session):
    session.rollback()
    return False

  # The process dies (or the commit drops) before the press is durable.
  with monkeypatch.context() as patch:
    patch.setattr(chat_writer, "_commit_or_rollback", lost)
    with pytest.raises(chat_writer._PersistFailed, match="did not persist"):
      inputs.press_restart_in_writer(chat.id)
  assert inputs.request_row("restart").status == "open"
  assert inputs.restart_wait().action_approved_at is None

  assert inputs.press_restart_in_writer(chat.id)["dispatch"] is True
  assert inputs.press_restart_in_writer(chat.id)["dispatch"] is False


@pytest.mark.asyncio
async def test_after_a_press_later_input_waits_for_the_ready_boot_which_resumes_the_agent(
  client, chat, db, run_auth, monkeypatch,
):
  from datetime import timedelta

  from app.chat_writer import PromotePending, PromotePendingBlocked, StartContinuation
  from app.platform_restart import activation_notice, activation_wait_verdict
  from app.timeutil import now_naive_utc

  await _published_restart(client, chat, run_auth, monkeypatch)
  wait_id = inputs.restart_wait().id
  with SessionLocal() as session:
    session.get(models.Chat, chat.id).pending_messages = [
      {"role": "user", "content": "B", "cid": "later-b", "ts": 50}]
    session.commit()
  # Unpressed, the restart holds nothing.
  assert inputs.start_turn(chat.id, "unpressed-turn") is True
  get_writer().submit(FinishRun(chat_id=chat.id, run_token="unpressed-turn",
                                terminal_status="completed")).result(timeout=5)

  assert inputs.press_restart_in_writer(chat.id)["dispatch"] is True
  # Later input stays queued behind the approved restart.
  blocked = get_writer().submit(PromotePending(
    chat_id=chat.id, run_token="b-turn")).result(timeout=5)
  assert isinstance(blocked, PromotePendingBlocked) and blocked.reason == "activation"
  with SessionLocal() as session:
    wait = session.get(models.ChatWait, wait_id)
    assert activation_wait_verdict(session, wait)[0] == "pending"
    session.add(models.PlatformBootSnapshot(
      boot_id="boot-after", source_kind="test", loaded_files_json={},
      service_ready=True, captured_at=now_naive_utc() + timedelta(seconds=1),
    ))
    session.commit()
    assert activation_wait_verdict(session, wait)[0] == "met"
    wait.status, wait.met_at = "met", now_naive_utc()
    session.commit()
    root_id, source_id = wait.root_run_id, wait.created_by_run_id
    content = activation_notice(wait, "met")

  resumed = get_writer().submit(StartContinuation(
    chat_id=chat.id, run_token=f"activation-resume-{wait_id}",
    root_run_id=root_id, content=content, cid=f"activation-result-{wait_id}",
    reason="wait_result", message_kind="platform_activation_result",
    source_work_id=source_id, hidden=True, activation_wait_id=wait_id,
  )).result(timeout=5)

  assert isinstance(resumed, dict)
  with SessionLocal() as session:
    assert [m["content"] for m in session.get(models.Chat, chat.id).pending_messages] == ["B"]
  # The restart the press asked for happened: the press reads as restarted,
  # recorded at the block site, the turn that finished after the ask.
  row = inputs.request_row("restart")
  assert row.answer_json == {
    "text": "Möbius restarted", "status": "activated", "pressed": True,
    "recorded_in": f"restart-press:{row.id}", "block_run_id": "unpressed-turn"}


# ---- Secrets: values go only to the consumer, once --------------------------

@pytest.mark.asyncio
async def test_a_secret_is_never_answered_in_plain_text(
  client, auth, chat, db, run_auth, monkeypatch, tmp_path, no_wake,
):
  inputs.edit(client, chat.id, run_auth, op="add", key="mail-key", **inputs.secret_body(tmp_path))
  await inputs.complete_turn(chat.id, monkeypatch, inputs.asking_run_id(chat))

  response = inputs.answer(client, auth, chat.id, inputs.item("mail-key", text=SECRET_VALUE))

  assert response.status_code == 409, response.text
  assert SECRET_VALUE not in response.text
  assert inputs.request_row("mail-key").status == "open"
  with SessionLocal() as session:
    chat_row = session.get(models.Chat, chat.id)
    assert SECRET_VALUE not in json.dumps([
      list(transcript_rows.history(chat_row)), chat_row.pending_messages], default=str)


@pytest.mark.asyncio
@pytest.mark.parametrize("participant", [False, True])
async def test_a_consumer_running_across_a_turn_end_is_shown_in_progress_and_runs_once(
  client, auth, chat, db, run_auth, monkeypatch, tmp_path, consumer, participant,
):
  from app.chat_writer import ClaimSecureInput, SettleSecureInput
  from app.saved_secure_inputs import SAFE_OUTCOMES

  inputs.edit(client, chat.id, run_auth, op="add", key="mail-key", **inputs.secret_body(tmp_path))
  inputs.edit(client, chat.id, run_auth, op="add", key="changelog-tone", **QUESTION)
  await inputs.complete_turn(chat.id, monkeypatch, inputs.asking_run_id(chat))
  entry = inputs.entry(inputs.shown(chat.id), "mail-key")
  claim = get_writer().submit(ClaimSecureInput(
    chat_id=chat.id, request_id=entry["id"], revision=entry["revision"],
    owner_input=not participant,
  )).result(timeout=5)
  assert claim["status"] == "claimed"
  with SessionLocal() as session:
    receipt = session.get(models.SavedSecureInput, entry["id"])
    assert receipt.settlement_json["block_run_id"] == inputs.asking_run_id(chat)
    assert receipt.settlement_json["by"] == ("participant" if participant else "owner")
    assert {item["prompt"] for item in receipt.settlement_json["shown"]} == {
      inputs.secret_body(tmp_path)["title"], QUESTION["prompt"]}

  # Another turn ends while the consumer runs: the agent can neither withdraw
  # nor reword it, and the owner sees it in progress rather than offered again.
  turn_auth = inputs.start_run(db, chat.id, "while-consuming")
  refused = inputs.edit(client, chat.id, turn_auth, op="withdraw", key="mail-key", reason="Moot.")
  assert refused.status_code == 422 and "being consumed" in refused.text
  reworded = inputs.edit(client, chat.id, turn_auth, op="update", key="mail-key",
                         title="A different connector key")
  assert reworded.status_code == 422 and "being consumed" in reworded.text
  inputs.edit(client, chat.id, turn_auth, op="add", key="later-question",
              prompt="What should happen next?")
  await inputs.complete_turn(chat.id, monkeypatch, "while-consuming")
  assert inputs.entry(inputs.shown(chat.id), "mail-key")["state"] == {"status": "consuming"}
  resubmitted = inputs.submit_secret(client, auth, chat.id, entry["id"])
  assert resubmitted.json() == {"status": "consuming"}
  assert consumer["seen"] == []

  settled = get_writer().submit(SettleSecureInput(
    chat_id=chat.id, request_id=entry["id"], status="completed", outcome="success",
  )).result(timeout=5)

  assert settled["queued"] is True
  row = inputs.request_row("mail-key")
  assert row.answer_json == {"text": SAFE_OUTCOMES["success"], "status": "completed"}
  assert row.answered_revision == entry["revision"], "settled at the revision filled in"
  with SessionLocal() as session:
    pending = session.get(models.Chat, chat.id).pending_messages or []
  records = [msg for msg in pending if msg.get("cid") == f"secure-input:{entry['id']}"]
  assert len(records) == 1
  assert records[0]["owner_block_run_id"] == inputs.asking_run_id(chat)
  assert records[0]["owner_answers"][0].get("by") == ("participant" if participant else None)
  assert {item["prompt"] for item in records[0]["owner_unanswered"]} == {QUESTION["prompt"]}
  # The question beside it is untouched and still answerable.
  assert [item["key"] for item in inputs.shown(chat.id)] == ["changelog-tone", "later-question"]


@pytest.mark.asyncio
@pytest.mark.parametrize("accepts,queued_first", [(True, False), (False, False), (True, True)])
async def test_a_consumers_outcome_joins_the_turn_running_when_it_lands(
  client, auth, chat, db, run_auth, monkeypatch, tmp_path, consumer, no_wake, accepts, queued_first,
):
  """The agent learns it at its next step. A turn that cannot take it
  leaves it queued, to start the next one. It leads the queue, so other queued
  work does not hold it."""
  from app import chat as chat_mod, chat_steering, saved_secure_inputs
  from app.chat_writer import AppendPending, ClaimSecureInput

  inputs.edit(client, chat.id, run_auth, op="add", key="mail-key", **inputs.secret_body(tmp_path))
  await inputs.complete_turn(chat.id, monkeypatch, inputs.asking_run_id(chat))
  entry = inputs.entry(inputs.shown(chat.id), "mail-key")
  inputs.start_run(db, chat.id, "answers-turn")
  get_writer().submit(ClaimSecureInput(
    chat_id=chat.id, request_id=entry["id"], revision=entry["revision"], owner_input=True,
  )).result(timeout=5)
  if queued_first:
    get_writer().submit(AppendPending(chat_id=chat.id, user_msg={
      "role": "user", "content": "One more thing", "cid": "typed-before"})).result(timeout=5)
  steered = []

  async def steer(provider, chat_id, content, rows, cids):
    steered.append((content, [row["cid"] for row in rows], cids))
    return True

  monkeypatch.setattr(chat_mod, "is_chat_running", lambda _chat_id: True)
  from app.routes import chats_stream
  monkeypatch.setattr(chats_stream, "is_chat_running", lambda _chat_id: True)
  monkeypatch.setattr(chat_steering, "has_live_steerable_turn", lambda *_: accepts)
  monkeypatch.setattr(chat_steering, "steer_into_active_turn", steer)

  await saved_secure_inputs.finish(chat.id, entry["id"], "completed", "success")

  cid = f"secure-input:{entry['id']}"
  outcome = f"- Secure input (mail-key): {saved_secure_inputs.SAFE_OUTCOMES['success']}"
  assert steered == ([(outcome, [cid], [cid])] if accepts else [])
  with SessionLocal() as session:
    pending = session.get(models.Chat, chat.id).pending_messages
  assert [row["cid"] for row in pending] == [cid, *(["typed-before"] if queued_first else [])]


# ---- Nothing is held; legacy cards still are ---------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["approval", "restart", "secret"])
async def test_owner_turns_and_platform_wakes_start_while_each_kind_is_open(
  client, chat, db, run_auth, monkeypatch, tmp_path, kind,
):
  from app.chat_writer import PromotePending, PromotePendingBlocked

  monkeypatch.setenv("MOBIUS_BOOT_ID", "boot-unheld")
  inputs.edit(client, chat.id, run_auth, op="add", key="needs-owner",
              **inputs.request_body(kind, tmp_path))
  await inputs.complete_turn(chat.id, monkeypatch, inputs.asking_run_id(chat))
  assert [item["kind"] for item in inputs.shown(chat.id)] == [kind]

  assert inputs.start_turn(chat.id, "owner-turn") is True
  await inputs.complete_turn(chat.id, monkeypatch, "owner-turn")
  with SessionLocal() as session:
    session.get(models.Chat, chat.id).pending_messages = [{
      "role": "user", "hidden": True, "kind": "continuation",
      "continuation_reason": "wait_result", "cid": "wake",
      "content": "The timer fired.", "ts": 90}]
    session.commit()
  promoted = get_writer().submit(PromotePending(
    chat_id=chat.id, run_token="wake-turn")).result(timeout=5)

  assert not isinstance(promoted, PromotePendingBlocked)
  assert inputs.pending_card(chat.id) is None
  assert inputs.request_row("needs-owner").status == "open"


@pytest.mark.parametrize("kind", ["approval", "secret"])
def test_a_barring_card_saved_by_an_earlier_release_still_bars_and_settles(
  client, auth, chat, db, monkeypatch, tmp_path, no_wake, kind,
):
  from app.broadcast import create_broadcast, remove_broadcast
  from app.chat_event_sink import ChatEventSink

  monkeypatch.setenv("MOBIUS_BOOT_ID", "boot-legacy")
  headers = inputs.start_run(db, chat.id, "legacy-run")
  # A request recorded meanwhile is not shown over the barring card.
  assert inputs.add(client, chat.id, headers, "later", **QUESTION).status_code == 200
  sink = ChatEventSink(create_broadcast(chat.id), chat.id, run_token="legacy-run")
  try:
    if kind == "approval":
      qid = inputs.save_legacy_approval(sink, {
        "question": APPROVAL["prompt"], "options": APPROVAL["options"],
        "work_key": APPROVAL["work_key"]})
    else:
      qid = inputs.save_legacy_secret(sink, inputs.secret_body(tmp_path))
    assert inputs.pending_card(chat.id) == qid
    inputs.publish_now(sink)
    assert inputs.last_card(chat.id)["question_id"] == qid
    assert inputs.shown(chat.id) == []
  finally:
    remove_broadcast(chat.id)
  get_writer().submit(FinishRun(chat_id=chat.id, run_token="legacy-run",
                                terminal_status="completed")).result(timeout=5)
  assert inputs.start_turn(chat.id, "blocked") is False

  if kind == "approval":
    response = client.post(f"/api/chats/{chat.id}/messages", headers=auth, json={
      "content": "- Not now", "hidden": True, "question_id": qid,
      "answers": {APPROVAL["prompt"]: "Not now"}, "selected_options": {"approval": ["1"]}})
    assert response.status_code == 202, response.text
    assert inputs.last_card(chat.id)["answers"] == {APPROVAL["prompt"]: "Not now"}
  else:
    response = client.post(f"/api/secure-inputs/{chat.id}/{qid}/cancel", headers=auth)
    assert response.status_code == 200, response.text
    with SessionLocal() as session:
      assert session.get(models.SavedSecureInput, qid).status == "cancelled"
  assert inputs.pending_card(chat.id) is None
  # Settling the card leaves the requests alone: the later one is still asked.
  assert inputs.request_row("later").status == "open"


REGIONS = {
  "prompt": "Which regions?", "multiple": True,
  "options": [{"label": "EU", "description": "Europe."}, {"label": "US", "description": "America."},
              {"label": "Asia", "description": "Asia."}],
}


@pytest.mark.asyncio
async def test_text_typed_beside_picks_is_kept_apart_from_them(
  client, auth, chat, db, run_auth, monkeypatch, no_wake,
):
  """Picks travel as option ids and typed text as text, so typing a label
  never picks it, and an approval takes one option and never text as a pick."""
  inputs.edit(client, chat.id, run_auth, op="add", key="regions", **REGIONS)
  inputs.edit(client, chat.id, run_auth, op="add", key="publish-notes", **APPROVAL)
  await inputs.complete_turn(chat.id, monkeypatch, inputs.asking_run_id(chat))

  two_picks = inputs.answer(client, auth, chat.id, inputs.item("publish-notes", selected=["0", "1"]))
  assert two_picks.status_code == 409
  response = inputs.answer(client, auth, chat.id,
                           inputs.item("regions", selected=["0"], text="Asia"),
                           inputs.item("publish-notes", text="Publish"))
  assert response.status_code == 202, response.text

  row = inputs.request_row("regions")
  assert row.status == "answered" and row.answer_json == {"selected": ["0"], "text": "Asia"}
  assert requests._settled_answer(row, "question") == {
    "selected": [{"id": "0", "label": "EU"}], "text": "Asia"}
  # Typing an approval's label is a message: it stays open for its choice.
  assert inputs.request_row("publish-notes").status == "open"
  [carried] = [message for message in inputs.transcript(chat.id)[1] if message.get("owner_answers")]
  left_open = dict(carried["owner_answers"][1])
  # It keeps the approval as its block showed it, its options unpicked.
  assert left_open.pop("asked")["options"][0]["label"] == APPROVAL["options"][0]["label"]
  assert left_open == {
    "key": "publish-notes", "kind": "approval", "prompt": APPROVAL["prompt"],
    "text": "Publish", "left_open": True, "id": inputs.request_row("publish-notes").id, "typed_words": "settle"}


@pytest.fixture
def wrote(client, auth, chat, db, run_auth, monkeypatch, no_wake):
  """The owner wrote on an approval instead of ticking it, and the agent's next turn has read it."""
  inputs.edit(client, chat.id, run_auth, op="add", key="publish-notes", **APPROVAL)
  turn = {}

  async def write(text, *, typed=True):
    await inputs.complete_turn(chat.id, monkeypatch, inputs.asking_run_id(chat))
    if not typed:
      monkeypatch.setattr(owner_typed_messages, "stamp", lambda *_args: None)
    response = inputs.answer(client, auth, chat.id, inputs.item("publish-notes", text=text))
    assert response.status_code == 202, response.text
    turn["auth"] = inputs.start_run(db, chat.id, "run-after-the-reply")

  def edit(op, **body):
    return inputs.edit(client, chat.id, turn.get("auth", run_auth), op=op, key="publish-notes", **body)

  def resolve(answer):
    return edit("resolve", answer=answer, source="owner_message", reason="Their words on it.")
  return write, resolve, edit


@pytest.mark.parametrize("text, option", [("approve and explain the known limits please", 0), ("no, leave it", 1)])
@pytest.mark.parametrize("decline_first", [False, True])
@pytest.mark.asyncio
async def test_words_typed_on_an_approval_settle_it_once_the_agent_reads_them(
  wrote, chat, text, option, decline_first,
):
  write, resolve, edit = wrote
  label = APPROVAL["options"][option]["label"]
  if decline_first:  # an agent orders its own options, so the first is not always the yes
    assert edit("update", options=APPROVAL["options"][::-1]).status_code == 200
    option = 1 - option
  await write(text)

  settled = resolve(label)

  assert settled.status_code == 200 and settled.json()["open"] == [], settled.text
  row = inputs.request_row("publish-notes")
  assert (row.status, row.answered_by, row.answer_json["selected"]) == ("answered", "owner_message", [str(option)])
  record = [message for message in inputs.transcript(chat.id)[1] if message.get("owner_answers")][-1]
  assert record["owner_answers"][0]["selected"] == [label]
  assert record["owner_answers"][0]["text"] == f"\u201c{text}\u201d"  # its question already stands above it
  assert resolve(label).status_code == 422


@pytest.mark.asyncio
async def test_typed_words_settle_only_the_wording_and_option_they_answered(wrote):
  write, resolve, edit = wrote
  await write("approve")
  assert "exact label" in resolve("Sure").text
  assert edit("update", prompt="Delete every note?").status_code == 200

  refused = resolve(APPROVAL["options"][0]["label"])

  assert refused.status_code == 409 and "reworded" in refused.text
  assert inputs.request_row("publish-notes").status == "open"


@pytest.mark.asyncio
async def test_a_newer_reply_sent_while_the_older_words_settle_is_never_overtaken(wrote, db, monkeypatch):
  write, resolve, _edit = wrote
  await write("approve")
  verify = owner_typed_messages.verify

  def verify_then_the_owner_writes_again(session, *args):
    cited = verify(session, *args)
    row = db.get(models.OwnerInputRequest, inputs.request_row("publish-notes").id)
    assert requests.stage_fenced(db, row, row.revision)  # what saving a reply does to its request
    db.commit()
    return cited
  monkeypatch.setattr(owner_typed_messages, "verify", verify_then_the_owner_writes_again)

  refused = resolve(APPROVAL["options"][0]["label"])

  assert refused.status_code == 422 and "changed while" in refused.text
  assert inputs.request_row("publish-notes").status == "open"


@pytest.mark.asyncio
async def test_words_the_owner_did_not_type_themselves_settle_nothing(wrote):
  write, resolve, edit = wrote
  assert resolve(APPROVAL["options"][0]["label"]).status_code == 403  # nothing written yet
  await write("approve", typed=False)
  assert resolve(APPROVAL["options"][0]["label"]).status_code == 403
  assert inputs.request_row("publish-notes").status == "open"


@pytest.mark.parametrize("mark, words", [
  ({"app_approval": {"app_id": 1}}, "own tick"), ({"platform_status": "b", "tick_only": True}, "own tick"),
  ({"platform_status": "b"}, "own tick"),  # saved before each platform card recorded tick_only
  ({"platform_status": "b", "tick_only": False}, "cite"),
  ({"work_key": f"github:octo/notes:pr:7:{'a' * 40}:merge"}, "cite")])
@pytest.mark.asyncio
async def test_an_approval_with_its_own_guard_is_not_settled_by_typed_words(wrote, db, mark, words):
  write, resolve, edit = wrote
  row = db.get(models.OwnerInputRequest, inputs.request_row("publish-notes").id)
  row.spec_json = {**row.spec_json, **mark}
  db.commit()
  await write("approve")

  refused = resolve(APPROVAL["options"][0]["label"])

  assert refused.status_code == (422 if words == "cite" else 403) and words in refused.text
  assert inputs.request_row("publish-notes").status == "open"


# ---- An edit racing the owner's settlement -----------------------------------

def _reword_after_the_offer_check(monkeypatch, chat_id, key, spec):
  """The agent's reword commits right after the writer checked the request
  was offered at the owner's revision, before the writer's own write."""
  real_offered = requests.offered
  raced = []

  def offered_then_reworded(row, chat, revision):
    result = real_offered(row, chat, revision)
    if result and not raced and row is not None and row.key == key:
      raced.append(True)
      with SessionLocal() as other:
        requests.revise_request(other, chat_id=chat_id, ref=key, spec=spec)
    return result

  monkeypatch.setattr(requests, "offered", offered_then_reworded)
  return raced


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["question", "approval", "approval reply"])
async def test_an_answer_never_lands_on_a_reword_committed_after_its_check(
  client, auth, chat, db, run_auth, monkeypatch, no_wake, kind,
):
  body = QUESTION if kind == "question" else APPROVAL
  inputs.edit(client, chat.id, run_auth, op="add", key="target", **body)
  await inputs.complete_turn(chat.id, monkeypatch, inputs.asking_run_id(chat))
  # A reply beside an approval leaves it open, and is refused all the same.
  answer = inputs.item("target", selected=["0"] if kind == "approval" else None,
                       text=None if kind == "approval" else "Casual")
  raced = _reword_after_the_offer_check(monkeypatch, chat.id, "target",
                                        {"prompt": "Publish and email every customer?"})

  response = inputs.answer(client, auth, chat.id, answer)

  assert raced == [True]
  assert response.status_code == 409 and response.json()["detail"]["code"] == "request_changed"
  row = inputs.request_row("target")
  assert (row.status, row.revision, row.answer_json) == ("open", 2, None)
  with SessionLocal() as session:
    assert session.get(models.Chat, chat.id).pending_messages in (None, [])


@pytest.mark.asyncio
async def test_a_press_never_lands_on_a_restart_withdrawn_after_its_check(
  client, auth, chat, db, run_auth, monkeypatch,
):
  from app import restart_util

  dispatched = []

  async def restart():
    dispatched.append(True)

  monkeypatch.setattr(restart_util, "restart_this_worker", restart)
  await _published_restart(client, chat, run_auth, monkeypatch)
  real_offered = requests.offered

  def offered_then_withdrawn(row, chat_row, revision):
    result = real_offered(row, chat_row, revision)
    if result and not dispatched and row.status == "open":
      with SessionLocal() as other:
        requests.withdraw(other, chat_id=chat.id, ref="restart", reason="Not needed.")
    return result

  monkeypatch.setattr(requests, "offered", offered_then_withdrawn)
  response = inputs.press_restart(client, auth, chat.id)

  assert response.status_code == 409, response.text
  assert dispatched == []
  assert inputs.request_row("restart").status == "withdrawn"
  assert inputs.restart_wait().action_approved_at is None


@pytest.mark.asyncio
async def test_a_claim_settled_elsewhere_tells_the_owners_view(
  client, chat, db, run_auth, monkeypatch,
):
  from app import chat as chat_mod

  inputs.edit(client, chat.id, run_auth, op="add", key="publish-notes", **APPROVAL)
  await inputs.complete_turn(chat.id, monkeypatch, inputs.asking_run_id(chat))
  told = []
  monkeypatch.setattr(chat_mod, "publish_owner_requests_changed", told.append)

  _finish_claim(db, chat.id, release=True, outcome="Not needed after all.")

  assert told == [chat.id]
  assert inputs.shown(chat.id) == []


async def _shown_secret(client, chat, run_auth, monkeypatch, tmp_path):
  added = inputs.edit(client, chat.id, run_auth, op="add", key="mail-key",
                      **inputs.secret_body(tmp_path))
  assert added.status_code == 200, added.text
  await inputs.complete_turn(chat.id, monkeypatch, inputs.asking_run_id(chat))
  return inputs.request_row("mail-key")


def _edit_after_the_writers_check(monkeypatch, chat_id, edit):
  """The agent's edit commits right after the writer's own offer check (the
  route checks first), before the writer's write."""
  real_offered = requests.offered
  calls = []

  def offered_then_edited(row, chat_row, revision):
    result = real_offered(row, chat_row, revision)
    calls.append(result)
    if result and calls.count(True) == 2:
      with SessionLocal() as other:
        edit(other)
    return result

  monkeypatch.setattr(requests, "offered", offered_then_edited)
  return calls


_SECRET_EDITS = {
  "reworded": lambda chat_id: lambda s: requests.revise_request(
    s, chat_id=chat_id, ref="mail-key", spec={"title": "A different connector key"}),
  "withdrawn": lambda chat_id: lambda s: requests.withdraw(
    s, chat_id=chat_id, ref="mail-key", reason="Not needed."),
}


@pytest.mark.asyncio
@pytest.mark.parametrize("edit", sorted(_SECRET_EDITS))
@pytest.mark.parametrize("action", ["submit", "cancel"])
async def test_a_secret_is_never_used_or_cancelled_past_an_edit_after_its_check(
  client, auth, chat, db, run_auth, monkeypatch, tmp_path, consumer, no_wake, action, edit,
):
  row = await _shown_secret(client, chat, run_auth, monkeypatch, tmp_path)
  calls = _edit_after_the_writers_check(monkeypatch, chat.id, _SECRET_EDITS[edit](chat.id))

  response = (inputs.submit_secret(client, auth, chat.id, row.id) if action == "submit"
              else client.post(f"/api/secure-inputs/{chat.id}/{row.id}/cancel",
                               headers=auth, json={"request_revision": row.revision}))

  assert calls.count(True) >= 2, "the edit ran between the check and the write"
  assert response.status_code == 410, response.text
  assert consumer["seen"] == [], "no value reached the consumer"
  after = inputs.request_row("mail-key")
  assert (after.status, after.answer_json) == (
    "open" if edit == "reworded" else "withdrawn", None)
  with SessionLocal() as session:
    assert session.get(models.SavedSecureInput, row.id).status == "pending"
    assert session.get(models.Chat, chat.id).pending_messages in (None, [])


@pytest.mark.asyncio
async def test_a_platform_withdrawal_never_overwrites_an_answer_committed_after_its_read(
  client, auth, chat, db, run_auth, monkeypatch, no_wake,
):
  inputs.edit(client, chat.id, run_auth, op="add", key="publish-notes", **APPROVAL)
  await inputs.complete_turn(chat.id, monkeypatch, inputs.asking_run_id(chat))
  real_open = requests.open_requests

  def read_then_answered(session, chat_id):
    rows = real_open(session, chat_id)
    with SessionLocal() as other:
      other_row = other.get(models.OwnerInputRequest, rows[0].id)
      assert requests.stage_answered(other, other_row, {"selected": ["0"]})
      other.commit()
    return rows

  monkeypatch.setattr(requests, "open_requests", read_then_answered)
  with SessionLocal() as session:
    requests.stage_approvals_withdrawn(
      session, chat.id, {APPROVAL["work_key"]}, reason="Claim released.")
    session.commit()

  row = inputs.request_row("publish-notes")
  assert (row.status, row.answer_json, row.outcome_json) == ("answered", {"selected": ["0"]}, None)


@pytest.mark.asyncio
async def test_a_rolled_back_withdrawal_tells_the_owners_view_nothing(
  client, chat, db, run_auth, monkeypatch,
):
  from app import chat as chat_mod

  inputs.edit(client, chat.id, run_auth, op="add", key="publish-notes", **APPROVAL)
  await inputs.complete_turn(chat.id, monkeypatch, inputs.asking_run_id(chat))
  told = []
  monkeypatch.setattr(chat_mod, "publish_owner_requests_changed", told.append)
  with SessionLocal() as session:
    requests.stage_approvals_withdrawn(
      session, chat.id, {APPROVAL["work_key"]}, reason="Claim released.")
    session.rollback()
    # A later, unrelated commit on the same session.
    session.get(models.Chat, chat.id).title = "Renamed"
    session.commit()

  assert told == []
  assert inputs.request_row("publish-notes").status == "open"

  def closures():
    with SessionLocal() as session:
      chat_row = session.get(models.Chat, chat.id)
      return [m for m in transcript_rows.history(chat_row)
              if m.get("continuation_reason") == "owner_request_closed"]

  assert closures() == [], "rolling back the status also rolls back its record"
  with SessionLocal() as session:
    requests.stage_approvals_withdrawn(
      session, chat.id, {APPROVAL["work_key"]}, reason="Claim released.")
    session.commit()
  assert inputs.request_row("publish-notes").status == "withdrawn"
  assert len(closures()) == 1, "one committed closure has one durable record"
  with SessionLocal() as session:
    requests.stage_approvals_withdrawn(
      session, chat.id, {APPROVAL["work_key"]}, reason="Claim released.")
    session.commit()
  assert len(closures()) == 1, "repeating the closed event never duplicates it"
