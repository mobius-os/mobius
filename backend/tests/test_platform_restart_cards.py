"""Typed Restart actions stay exact, at-most-once, and ahead of queued work."""

from __future__ import annotations
from sqlalchemy.orm import object_session
from app import transcript_rows
from app.chat_writer import create_chat
from tests.goal_fixtures import goal_run as make_goal_run

from datetime import timedelta
import asyncio

import pytest

from app import chat_writer, models
from app import auth as auth_mod
from app.broadcast import create_broadcast
from app.chat_event_sink import (
  ChatEventSink, register_active_sink, unregister_active_sink,
)
from app.chat_writer import (
  AppendRestartFeedback,
  AnswerQuestion,
  PrepareChatStop,
  ResolvePlatformRestartCard,
  StartContinuation,
  get_writer,
)
from app.database import SessionLocal
from app.platform_restart import activation_notice, activation_wait_verdict
from app.routes import chats_stream
from app.timeutil import now_naive_utc


@pytest.fixture(autouse=True)
def isolated_restart_source(monkeypatch, tmp_path):
  # Card tests exercise the real preflight boundary without importing the live
  # editable platform. Broken-source rejection is covered explicitly below;
  # the router-verdict contract lives in test_restart_util.
  root = tmp_path / "platform"
  app = root / "backend" / "app"
  app.mkdir(parents=True)
  (app / "__init__.py").write_text("", encoding="utf-8")
  (app / "main.py").write_text("from app import routes\n", encoding="utf-8")
  (app / "routes.py").write_text(
    "def require_all_routers_loaded():\n  return None\n", encoding="utf-8",
  )
  monkeypatch.setenv("MOBIUS_PLATFORM_DIR", str(root))


def _requirement(action_id="platform-restart:test"):
  return {
    "version": 1,
    "action_id": action_id,
    "source_boot_id": "boot-old",
    "target_sha": "a" * 40,
    "paths": ["backend/app/example.py"],
    "files": {
      "backend/app/example.py": {
        "state": "file", "mode": "100644", "sha256": "b" * 64,
      },
    },
  }


def _card(question_id, wait_id, requirement):
  return {
    "type": "question",
    "question_id": question_id,
    "response_mode": "continuation",
    "questions": [{
      "id": "restart", "header": "Restart Möbius", "question": "Restart?",
      "options": [
        {"id": "cancel-id", "label": "Not now", "description": "Wait.",
         "on_answer": "close"},
        {"id": "restart-id", "label": "Restart now", "description": "Restart.",
         "on_answer": "close"},
      ],
    }],
    "platform_action": {
      "version": 1, "type": "restart",
      "action_id": requirement["action_id"],
      "restart_option_id": "restart-id", "cancel_option_id": "cancel-id",
      "wait_id": wait_id, "requirement": requirement,
      "status": "awaiting_owner",
    },
  }


def _install(
  chat_id, *, action_id="platform-restart:test", target_sha=None,
  status="armed", queued=False,
):
  now = now_naive_utc()
  question_id = f"question-{chat_id}"
  wait_id = f"wait-{chat_id}"
  run_id = f"run-{chat_id}"
  requirement = _requirement(action_id)
  if target_sha is not None:
    requirement["target_sha"] = target_sha
  with SessionLocal() as db:
    db.add(create_chat(
      id=chat_id, title="Restart", pending_question_id=question_id,
      messages=[{"role": "assistant", "blocks": [
        _card(question_id, wait_id, requirement),
      ], "ts": 2}],
      pending_messages=(
        [{"role": "user", "content": "B", "cid": f"b-{chat_id}", "ts": 3}]
        if queued else []
      ),
    ))
    db.add(make_goal_run(db,
      id=run_id, chat_id=chat_id, root_run_id=run_id, status="completed",
      provider="claude", started_at=now - timedelta(minutes=1), ended_at=now,
      goal_objective=f"Goal {chat_id}", goal_id=f"goal-{chat_id}",
    ))
    db.add(models.ChatWait(
      id=wait_id, chat_id=chat_id, created_by_run_id=run_id,
      root_run_id=run_id, goal_id=f"goal-{chat_id}",
      linked_question_id=question_id, description="Load source",
      condition_owner="Möbius startup", kind="platform_activation",
      condition_json=requirement, interval_secs=60,
      deadline_at=now + timedelta(days=1), next_check_at=now,
      status=status, created_at=now,
      met_at=now if status == "met" else None,
    ))
    db.commit()
  return question_id, wait_id, run_id, requirement


def _submit(command):
  return get_writer().submit(command).result(timeout=5)


def test_restart_press_dispatches_once_and_retry_is_idempotent():
  q1, w1, _r1, _requirement = _install("restart-one")

  first = _submit(ResolvePlatformRestartCard(
    chat_id="restart-one", question_id=q1, selected_option_id="restart-id",
  ))
  retry = _submit(ResolvePlatformRestartCard(
    chat_id="restart-one", question_id=q1, selected_option_id="restart-id",
  ))

  # Pressing restart always dispatches; an identical retry of the same settled
  # card does not. The one-actual-restart-per-worker guarantee lives in
  # restart_util's in-process admission latch, not a durable claim row.
  assert first["dispatch"] is True
  assert first["status"] == "restart_requested"
  assert retry["dispatch"] is False
  with SessionLocal() as db:
    assert db.get(models.ChatWait, w1).action_approved_at is not None


@pytest.mark.parametrize("opening", [
  {"content": "/goal Help me resolve this Möbius update blocker while preserving my local work.\n"
              "An older chat offered to finish a server update."},
  {"kind": "platform_update_resolver", "content": "Finish the bound update."},
])
def test_legacy_update_repair_restart_card_requires_settings(
  client, auth, monkeypatch, opening,
):
  chat_id = "update-repair-with-restart"
  qid, wait_id, _run, _requirement = _install(chat_id)
  with SessionLocal() as db:
    chat = db.get(models.Chat, chat_id)
    transcript_rows.replace_all(db, chat, [
      {"role": "user", **opening}, *list(transcript_rows.history(chat)),
    ])
    db.commit()

  async def must_not_restart():
    pytest.fail("A repair card may not dispatch a restart outside Settings.")

  monkeypatch.setattr("app.restart_util.restart_this_worker", must_not_restart)
  response = client.post(f"/api/chats/{chat_id}/messages", headers=auth, json={
    "content": "", "hidden": True, "question_id": qid,
    "selected_options": {"restart": ["restart-id"]},
  })
  assert response.status_code == 409, response.text
  assert "Settings" in response.json()["detail"]["message"]
  with SessionLocal() as db:
    wait = db.get(models.ChatWait, wait_id)
    assert wait.action_approved_at is None
    assert wait.status == "armed"
    chat = db.get(models.Chat, chat_id)
    assert chat.pending_question_id == qid


@pytest.mark.parametrize("opening", [
  {"content": "Help me resolve this Möbius update blocker while preserving my local work.\n"
              "Repair the update blocker."},
  {"kind": "platform_update_resolver",
   "content": "Möbius just finished a platform update. Edits made on the previous version overlap."},
])
def test_update_repair_chat_does_not_create_new_restart_card(
  client, auth, chat, db, monkeypatch, opening,
):
  from app import auth as auth_mod
  from app.chat_event_sink import ChatEventSink, register_active_sink, unregister_active_sink
  from app.broadcast import create_broadcast

  def no_restart_preflight():
    pytest.fail("A repair request must stop before creating a Restart card.")

  monkeypatch.setattr("app.restart_ledger.current_boot_id", no_restart_preflight)
  run_id = f"request-{chat.id}"
  _submit(chat_writer.StartTurn(
    chat_id=chat.id, run_token=run_id,
    user_msg={"role": "user", **opening, "ts": 1},
  ))
  sink = ChatEventSink(create_broadcast(chat.id), chat.id, run_token=run_id)
  register_active_sink(chat.id, sink)
  owner = db.query(models.Owner).one()
  token = auth_mod.create_agent_token(
    chat_id=chat.id, owner_username=owner.username,
    token_epoch=owner.token_epoch, run_id=run_id,
    expires_delta=timedelta(minutes=5),
  )
  try:
    response = client.post(f"/api/chats/{chat.id}/restart-request", json={},
                           headers={"Authorization": f"Bearer {token}"})
  finally:
    unregister_active_sink(chat.id, sink)

  assert response.status_code == 409, response.text
  assert response.json()["detail"]["code"] == "confirm_update_in_settings"
  with SessionLocal() as read:
    assert read.get(models.Chat, chat.id).pending_question_id is None
    assert read.query(models.ChatWait).filter_by(chat_id=chat.id).count() == 0


def test_retained_restart_button_does_not_orphan_newer_question():
  old_id, _wait_id, _run, _requirement = _install("restart-retained")
  newer_id = "question-newer"
  with SessionLocal() as db:
    chat = db.get(models.Chat, "restart-retained")
    transcript_rows.replace_all(object_session(chat), chat, [*list(transcript_rows.history(chat)), {
      "role": "assistant", "ts": 3,
      "blocks": [{
        "type": "question", "question_id": newer_id,
        "questions": [{"id": "new", "question": "New?", "options": []}],
      }],
    }])
    chat.pending_question_id = newer_id
    db.commit()

  result = _submit(ResolvePlatformRestartCard(
    chat_id="restart-retained", question_id=old_id,
    selected_option_id="restart-id",
  ))
  assert result["dispatch"] is True
  with SessionLocal() as db:
    assert db.get(models.Chat, "restart-retained").pending_question_id == newer_id


def test_restart_press_keeps_card_open_when_next_boot_would_fall_back(
  monkeypatch,
):
  from app import restart_util

  qid, wait_id, _run, _requirement = _install("restart-invalid-source")
  monkeypatch.setattr(
    restart_util,
    "validate_restart_source",
    lambda: (_ for _ in ()).throw(
      restart_util.RestartSourceInvalid("dangling Settings reference")
    ),
  )

  with pytest.raises(
    chat_writer.RestartCardActionConflict,
    match="dangling Settings reference",
  ):
    _submit(ResolvePlatformRestartCard(
      chat_id="restart-invalid-source", question_id=qid,
      selected_option_id="restart-id",
    ))

  with SessionLocal() as db:
    chat = db.get(models.Chat, "restart-invalid-source")
    wait = db.get(models.ChatWait, wait_id)
    card = list(transcript_rows.history(chat))[0]["blocks"][0]
    assert chat.pending_question_id == qid
    assert wait.action_approved_at is None
    assert card["platform_action"]["status"] == "awaiting_owner"
    assert not card.get("answers")


def test_free_text_cannot_claim_restart_but_post_stop_button_still_does():
  qid, wait_id, _run, _requirement = _install("restart-guard")
  with pytest.raises(Exception):
    _submit(ResolvePlatformRestartCard(
      chat_id="restart-guard", question_id=qid,
      selected_option_id="Restart now",
    ))
  with pytest.raises(Exception):
    _submit(AnswerQuestion(
      chat_id="restart-guard", question_id=qid,
      answers={"restart": "Restart now"},
    ))
  assert _submit(PrepareChatStop(chat_id="restart-guard")).cancelled_activations == 1
  with SessionLocal() as db:
    chat = db.get(models.Chat, "restart-guard")
    wait = db.get(models.ChatWait, wait_id)
    card = list(transcript_rows.history(chat))[0]["blocks"][0]
    assert wait.status == "cancelled"
    assert chat.pending_question_id is None
    assert card["platform_action"]["status"] == "awaiting_owner"

  result = _submit(ResolvePlatformRestartCard(
    chat_id="restart-guard", question_id=qid,
    selected_option_id="restart-id",
  ))
  assert result["dispatch"] is True
  assert result["status"] == "restart_requested"


def test_written_restart_response_atomically_closes_wait_and_queues_feedback():
  qid, wait_id, _run, _requirement = _install("restart-feedback")
  result = _submit(AppendRestartFeedback(
    chat_id="restart-feedback", question_id=qid,
    answers={"Restart?": "Please check the rollout first"},
    user_msg={
      "role": "user", "content": "Please check the rollout first",
      "hidden": True, "cid": "restart-feedback-answer",
      "kind": "continuation", "continuation_reason": "question_answer",
      "ts": 3,
    },
  ))

  assert result["platform_action"]["status"] == "responded"
  with SessionLocal() as db:
    chat = db.get(models.Chat, "restart-feedback")
    wait = db.get(models.ChatWait, wait_id)
    card = list(transcript_rows.history(chat))[0]["blocks"][0]
    assert wait.status == "cancelled"
    assert wait.cancelled_at is not None
    assert chat.pending_question_id is None
    assert card["answers"] == {"Restart?": "Please check the rollout first"}
    assert card["selected_options"] == {}
    assert card["platform_action"]["status"] == "responded"
    assert [row["cid"] for row in chat.pending_messages] == [
      "restart-feedback-answer",
    ]


def test_written_restart_response_retries_only_the_same_message_identity():
  qid, _wait_id, _run, _requirement = _install("restart-feedback-identity")
  answer = {"Restart?": "Please check the rollout first"}
  original = {
    "role": "user", "content": answer["Restart?"], "hidden": True,
    "cid": "restart-feedback-original", "kind": "continuation",
    "continuation_reason": "question_answer", "ts": 3,
  }

  first = _submit(AppendRestartFeedback(
    chat_id="restart-feedback-identity", question_id=qid,
    answers=answer, user_msg=original,
  ))
  retry = _submit(AppendRestartFeedback(
    chat_id="restart-feedback-identity", question_id=qid,
    answers=answer, user_msg=original,
  ))

  assert first["duplicate"] is False
  assert retry["duplicate"] is True
  with pytest.raises(chat_writer.RestartCardStateChanged):
    _submit(AppendRestartFeedback(
      chat_id="restart-feedback-identity", question_id=qid,
      answers=answer,
      user_msg={**original, "cid": "restart-feedback-other-tab", "ts": 4},
    ))

  with SessionLocal() as db:
    chat = db.get(models.Chat, "restart-feedback-identity")
    assert [row["cid"] for row in chat.pending_messages] == [
      "restart-feedback-original",
    ]


def test_existing_unrelated_cid_cannot_false_acknowledge_an_open_restart_card():
  qid, wait_id, _run, _requirement = _install("restart-feedback-cid-collision")
  collision = {
    "role": "user", "content": "Older unrelated message",
    "cid": "restart-feedback-collision", "ts": 1,
  }
  with SessionLocal() as db:
    chat = db.get(models.Chat, "restart-feedback-cid-collision")
    transcript_rows.replace_all(object_session(chat), chat, [collision, *list(transcript_rows.history(chat))])
    db.commit()

  with pytest.raises(chat_writer.RestartCardActionConflict):
    _submit(AppendRestartFeedback(
      chat_id="restart-feedback-cid-collision", question_id=qid,
      answers={"Restart?": "Please check the rollout first"},
      user_msg={
        "role": "user", "content": "Please check the rollout first",
        "hidden": True, "cid": collision["cid"], "kind": "continuation",
        "continuation_reason": "question_answer", "ts": 3,
      },
    ))

  with SessionLocal() as db:
    chat = db.get(models.Chat, "restart-feedback-cid-collision")
    wait = db.get(models.ChatWait, wait_id)
    card = list(transcript_rows.history(chat))[-1]["blocks"][0]
    assert wait.status == "armed"
    assert chat.pending_question_id == qid
    assert not card.get("answers")
    assert chat.pending_messages == []


def test_promoted_written_restart_retry_is_acknowledged_without_a_new_turn(
  client, auth,
):
  qid, _wait_id, _run, _requirement = _install("restart-feedback-promoted")
  answer = {"Restart?": "Please check the rollout first"}
  original = {
    "role": "user", "content": answer["Restart?"], "hidden": True,
    "cid": "restart-feedback-promoted-cid", "kind": "continuation",
    "continuation_reason": "question_answer", "ts": 3,
  }
  _submit(AppendRestartFeedback(
    chat_id="restart-feedback-promoted", question_id=qid,
    answers=answer, user_msg=original,
  ))
  with SessionLocal() as db:
    chat = db.get(models.Chat, "restart-feedback-promoted")
    chat.pending_messages = []
    transcript_rows.replace_all(object_session(chat), chat, [*list(transcript_rows.history(chat)), original])
    db.commit()

  response = client.post(
    "/api/chats/restart-feedback-promoted/messages", headers=auth, json={
      "content": answer["Restart?"], "hidden": True,
      "answers": answer, "question_id": qid,
      "selected_options": {}, "cid": original["cid"],
    },
  )

  assert response.status_code == 202, response.text
  assert response.json()["status"] == "duplicate"
  assert response.json()["answer_turn"] == "none"
  with SessionLocal() as db:
    chat = db.get(models.Chat, "restart-feedback-promoted")
    assert chat.pending_messages == []
    assert [row.get("cid") for row in list(transcript_rows.history(chat))].count(original["cid"]) == 1


def test_queued_written_restart_retry_is_acknowledged_while_turn_is_running(
  client, auth, monkeypatch,
):
  qid, _wait_id, _run, _requirement = _install("restart-feedback-running")
  answer = {"Restart?": "Please check the rollout first"}
  body = {
    "content": answer["Restart?"], "hidden": True,
    "answers": answer, "question_id": qid,
    "selected_options": {}, "cid": "restart-feedback-running-cid",
  }
  monkeypatch.setattr(chats_stream, "is_chat_running", lambda _chat_id: True)

  first = client.post(
    "/api/chats/restart-feedback-running/messages", headers=auth, json=body,
  )
  retry = client.post(
    "/api/chats/restart-feedback-running/messages", headers=auth, json=body,
  )

  assert first.status_code == 202, first.text
  assert first.json()["status"] == "queued"
  assert retry.status_code == 202, retry.text
  assert retry.json()["status"] == "duplicate"
  assert retry.json()["answer_turn"] == "none"
  assert retry.json()["running"] is True
  with SessionLocal() as db:
    chat = db.get(models.Chat, "restart-feedback-running")
    assert [row["cid"] for row in chat.pending_messages] == [body["cid"]]


def test_same_written_restart_text_from_another_tab_refreshes_stale_card(
  client, auth, monkeypatch,
):
  qid, _wait_id, _run, _requirement = _install("restart-feedback-other-tab")
  answer = {"Restart?": "Please check the rollout first"}
  monkeypatch.setattr(chats_stream, "_selected_model_for_chat", lambda _chat: None)

  first = client.post(
    "/api/chats/restart-feedback-other-tab/messages", headers=auth, json={
      "content": answer["Restart?"], "hidden": True,
      "answers": answer, "question_id": qid,
      "selected_options": {}, "cid": "restart-feedback-first-tab",
    },
  )

  assert first.status_code == 202, first.text
  assert first.json()["status"] == "queued"

  response = client.post(
    "/api/chats/restart-feedback-other-tab/messages", headers=auth, json={
      "content": answer["Restart?"], "hidden": True,
      "answers": answer, "question_id": qid,
      "selected_options": {}, "cid": "restart-feedback-second-tab",
    },
  )

  assert response.status_code == 410, response.text
  assert response.json()["detail"]["code"] == "question_state_changed"
  with SessionLocal() as db:
    chat = db.get(models.Chat, "restart-feedback-other-tab")
    assert [row["cid"] for row in chat.pending_messages] == [
      "restart-feedback-first-tab",
    ]


def test_stale_written_restart_response_has_a_state_changed_outcome():
  qid, _wait_id, _run, _requirement = _install("restart-feedback-stale")
  with SessionLocal() as db:
    chat = db.get(models.Chat, "restart-feedback-stale")
    chat.pending_question_id = None
    db.commit()

  with pytest.raises(chat_writer.RestartCardStateChanged):
    _submit(AppendRestartFeedback(
      chat_id="restart-feedback-stale", question_id=qid,
      answers={"Restart?": "Please check the rollout first"},
      user_msg={
        "role": "user", "content": "Please check the rollout first",
        "hidden": True, "cid": "restart-feedback-stale-answer",
        "kind": "continuation", "continuation_reason": "question_answer",
        "ts": 3,
      },
    ))

  with SessionLocal() as db:
    chat = db.get(models.Chat, "restart-feedback-stale")
    assert chat.pending_messages == []


def test_restart_activation_wait_does_not_expire_while_owner_is_deciding(monkeypatch):
  from app import chat_waits

  _qid, wait_id, _run, _requirement = _install("restart-no-expiry")
  past = now_naive_utc() - timedelta(seconds=1)
  with SessionLocal() as db:
    wait = db.get(models.ChatWait, wait_id)
    wait.deadline_at = past
    wait.next_check_at = past
    db.commit()
  monkeypatch.setattr(
    "app.platform_restart.activation_wait_verdict",
    lambda _db, _wait: ("pending", ""),
  )

  assert asyncio.run(chat_waits._check_one(wait_id)) is False
  with SessionLocal() as db:
    wait = db.get(models.ChatWait, wait_id)
    assert wait.status == "armed"
    assert wait.next_check_at > now_naive_utc()


def test_late_manual_boot_cannot_retroactively_confirm_restart():
  _qid, wait_id, _run, _requirement = _install("restart-late-manual-boot")
  approved = now_naive_utc() - timedelta(minutes=20)
  with SessionLocal() as db:
    wait = db.get(models.ChatWait, wait_id)
    wait.created_at = approved - timedelta(minutes=1)
    wait.action_approved_at = approved
    db.add(models.PlatformBootSnapshot(
      boot_id="manual-redeploy", source_kind="checkout", source_sha="a" * 40,
      loaded_files_json={}, service_ready=True,
      captured_at=approved + timedelta(minutes=19),
    ))
    db.commit()
    outcome, detail = activation_wait_verdict(db, wait)

  assert outcome == "failed"
  assert "did not confirm" in detail


def test_timely_ready_boot_still_confirms_restart_after_later_review():
  _qid, wait_id, _run, _requirement = _install("restart-timely-boot")
  approved = now_naive_utc() - timedelta(minutes=20)
  with SessionLocal() as db:
    wait = db.get(models.ChatWait, wait_id)
    wait.created_at = approved - timedelta(minutes=1)
    wait.action_approved_at = approved
    db.add(models.PlatformBootSnapshot(
      boot_id="timely-boot", source_kind="checkout", source_sha="a" * 40,
      loaded_files_json={}, service_ready=True,
      captured_at=approved + timedelta(minutes=2),
    ))
    db.commit()
    outcome, _detail = activation_wait_verdict(db, wait)

  assert outcome == "met"


def test_restart_wait_hides_storage_deadline_from_owner_and_agent_context():
  from app.chat_waits import build_active_waits_context, serialize_wait

  _qid, wait_id, _run, _requirement = _install("restart-no-visible-expiry")
  with SessionLocal() as db:
    wait = db.get(models.ChatWait, wait_id)
    assert wait.deadline_at is not None  # Legacy shared-schema storage only.
    assert serialize_wait(wait, db=db)["deadline_at"] is None
    assert '"deadline_at":null' in build_active_waits_context(
      db, "restart-no-visible-expiry",
    )


def test_generic_wait_cancel_cannot_strand_an_open_restart_card(client, auth):
  qid, wait_id, _run, _requirement = _install("restart-cancel-boundary")

  response = client.post(f"/api/chat-waits/{wait_id}/cancel", headers=auth)

  assert response.status_code == 409, response.text
  assert "Restart card" in response.json()["detail"]
  with SessionLocal() as db:
    chat = db.get(models.Chat, "restart-cancel-boundary")
    wait = db.get(models.ChatWait, wait_id)
    assert chat.pending_question_id == qid
    assert wait.status == "armed"


def test_generic_wait_cancel_cannot_desynchronize_a_deferred_legacy_card(
  client, auth,
):
  qid, wait_id, _run, _requirement = _install("restart-deferred-boundary")
  result = _submit(ResolvePlatformRestartCard(
    chat_id="restart-deferred-boundary", question_id=qid,
    selected_option_id="cancel-id",
  ))
  assert result["status"] == "deferred"

  response = client.post(f"/api/chat-waits/{wait_id}/cancel", headers=auth)

  assert response.status_code == 409, response.text
  with SessionLocal() as db:
    assert db.get(models.ChatWait, wait_id).status == "armed"


def test_activation_continuation_precedes_and_preserves_queued_b():
  qid, wait_id, root_id, _requirement = _install(
    "restart-order", status="met", queued=True,
  )
  with SessionLocal() as db:
    wait = db.get(models.ChatWait, wait_id)
    content = activation_notice(wait, "met")

  result = _submit(StartContinuation(
    chat_id="restart-order", run_token=f"activation-resume-{wait_id}",
    root_run_id=root_id, content=content,
    cid=f"activation-result-{wait_id}", reason="wait_result",
    message_kind="platform_activation_result", source_work_id=root_id,
    hidden=True, activation_wait_id=wait_id,
  ))
  assert isinstance(result, dict)
  with SessionLocal() as db:
    chat = db.get(models.Chat, "restart-order")
    assert [m["content"] for m in chat.pending_messages] == ["B"]
    assert list(transcript_rows.history(chat))[-1]["cid"] == f"activation-result-{wait_id}"
    assert list(transcript_rows.history(chat))[-1]["hidden"] is True
    assert chat.pending_question_id is None
    card = list(transcript_rows.history(chat))[0]["blocks"][0]
    assert card["platform_action"]["status"] == "activated"
    assert "answers" not in card  # external proof is never a forged Yes
    run = db.get(models.ChatRun, f"activation-resume-{wait_id}")
    assert run.root_run_id == root_id
    assert run.goal_id == "goal-restart-order"


def test_not_now_defers_execution_without_abandoning_activation():
  qid, wait_id, _run, _requirement = _install("restart-cancel")
  result = _submit(ResolvePlatformRestartCard(
    chat_id="restart-cancel", question_id=qid,
    selected_option_id="cancel-id",
  ))
  assert result["dispatch"] is False
  assert result["status"] == "deferred"
  with SessionLocal() as db:
    wait = db.get(models.ChatWait, wait_id)
    assert wait.status == "armed"
    assert wait.action_approved_at is None


def test_authenticated_agent_from_another_chat_dispatches_restart_once(
  client, chat, auth, db, monkeypatch,
):
  monkeypatch.setenv("MOBIUS_BOOT_ID", "boot-route")
  calls = []

  async def captured_restart(*_args, **_kwargs):
    calls.append("restart")

  monkeypatch.setattr(
    "app.restart_util.restart_this_worker", captured_restart,
  )
  run_id = f"request-{chat.id}"
  _submit(chat_writer.StartTurn(
    chat_id=chat.id, run_token=run_id,
    user_msg={"role": "user", "content": "Prepare", "ts": 1},
  ))
  sink = ChatEventSink(
    create_broadcast(chat.id), chat.id, run_token=run_id,
  )
  register_active_sink(chat.id, sink)
  owner = db.query(models.Owner).first()
  token = auth_mod.create_agent_token(
    chat_id=chat.id, owner_username=owner.username,
    token_epoch=owner.token_epoch, run_id=run_id,
    expires_delta=timedelta(minutes=5),
  )
  answerer_id = client.post(
    "/api/chats", json={"title": "Restart answerer"}, headers=auth,
  ).json()["id"]
  answerer_token = auth_mod.create_agent_token(
    chat_id=answerer_id, owner_username=owner.username,
    token_epoch=owner.token_epoch,
    expires_delta=timedelta(minutes=5),
  )
  answerer_auth = {"Authorization": f"Bearer {answerer_token}"}
  try:
    saved = client.post(
      f"/api/chats/{chat.id}/restart-request", json={},
      headers={"Authorization": f"Bearer {token}"},
    )
    assert saved.status_code == 200, saved.text
    qid = saved.json()["question_id"]
    with SessionLocal() as read:
      row = read.get(models.Chat, chat.id)
      block = list(transcript_rows.history(row))[-1]["blocks"][-1]
      assert block["platform_action"]["version"] == 2
      assert [option["label"] for option in block["questions"][0]["options"]] == [
        "Restart now",
      ]
      assert "cancel_option_id" not in block["platform_action"]
      restart_id = block["platform_action"]["restart_option_id"]
    body = {
      "content": "", "hidden": True, "question_id": qid,
      "selected_options": {"restart": [restart_id]},
    }
    first = client.post(
      f"/api/chats/{chat.id}/messages", json=body, headers=answerer_auth,
    )
    retry = client.post(
      f"/api/chats/{chat.id}/messages", json=body, headers=answerer_auth,
    )
  finally:
    unregister_active_sink(chat.id, sink)

  assert first.status_code == 202, first.text
  assert first.json()["answer_turn"] == "none"
  assert retry.status_code == 202, retry.text
  assert calls == ["restart"]


def test_route_sends_written_restart_feedback_without_restart_authority(
  client, chat, auth, db, monkeypatch,
):
  monkeypatch.setenv("MOBIUS_BOOT_ID", "boot-feedback-route")
  run_id = f"request-feedback-{chat.id}"
  _submit(chat_writer.StartTurn(
    chat_id=chat.id, run_token=run_id,
    user_msg={"role": "user", "content": "Prepare", "ts": 1},
  ))
  sink = ChatEventSink(
    create_broadcast(chat.id), chat.id, run_token=run_id,
  )
  register_active_sink(chat.id, sink)
  owner = db.query(models.Owner).first()
  token = auth_mod.create_agent_token(
    chat_id=chat.id, owner_username=owner.username,
    token_epoch=owner.token_epoch, run_id=run_id,
    expires_delta=timedelta(minutes=5),
  )
  try:
    # The restart card shares the 20,000-character closing-message limit.
    over = client.post(
      f"/api/chats/{chat.id}/restart-request", json={"message": "x" * 20_001},
      headers={"Authorization": f"Bearer {token}"},
    )
    assert over.status_code == 422
    saved = client.post(
      f"/api/chats/{chat.id}/restart-request",
      json={"message": "The fix is committed and tested." + " " + "y" * 19_967},
      headers={"Authorization": f"Bearer {token}"},
    )
    assert saved.status_code == 200, saved.text
    qid = saved.json()["question_id"]
    with SessionLocal() as read:
      row = read.get(models.Chat, chat.id)
      block = list(transcript_rows.history(row))[-1]["blocks"][-1]
      assert block["message"] == "The fix is committed and tested." + " " + "y" * 19_967
      assert len(block["message"]) == 20_000
      prompt = block["questions"][0]["question"]
      wait_id = block["platform_action"]["wait_id"]
    response = client.post(
      f"/api/chats/{chat.id}/messages", headers=auth, json={
        "content": f"- {prompt}: Please run the broader checks first",
        "hidden": True,
        "answers": {prompt: "Please run the broader checks first"},
        "question_id": qid,
        "selected_options": {},
        "cid": "restart-feedback-route-answer",
      },
    )
  finally:
    unregister_active_sink(chat.id, sink)

  assert response.status_code == 202, response.text
  assert response.json()["answer_turn"] == "queued"
  assert response.json()["platform_action"]["status"] == "responded"
  with SessionLocal() as read:
    row = read.get(models.Chat, chat.id)
    wait = read.get(models.ChatWait, wait_id)
    assert wait.status == "cancelled"
    assert row.pending_question_id is None
    assert [item["cid"] for item in row.pending_messages] == [
      "restart-feedback-route-answer",
    ]


def test_stale_restart_route_signals_authoritative_card_refresh(
  client, chat, auth, monkeypatch,
):
  from concurrent.futures import Future
  from app.chat_writer import RestartCardStateChanged

  requirement = _requirement("platform-restart:stale-route")
  block = _card("stale-restart-card", "stale-wait", requirement)
  monkeypatch.setattr(
    "app.platform_restart.restart_action_block", lambda _chat, _qid: block,
  )

  class RefusingWriter:
    def submit(self, _command):
      result = Future()
      result.set_exception(RestartCardStateChanged("card already settled"))
      return result

  monkeypatch.setattr(chats_stream, "get_writer", lambda: RefusingWriter())
  response = client.post(
    f"/api/chats/{chat.id}/messages", headers=auth, json={
      "content": "", "hidden": True,
      "question_id": "stale-restart-card",
      "selected_options": {"restart": ["restart-id"]},
    },
  )

  assert response.status_code == 410, response.text
  assert response.json()["detail"]["code"] == "question_state_changed"


def test_restart_route_keeps_transient_writer_failure_retryable(
  client, chat, auth, monkeypatch,
):
  from concurrent.futures import Future

  requirement = _requirement("platform-restart:writer-failure")
  block = _card("writer-failure-card", "writer-failure-wait", requirement)
  monkeypatch.setattr(
    "app.platform_restart.restart_action_block", lambda _chat, _qid: block,
  )

  class FailingWriter:
    def submit(self, _command):
      result = Future()
      result.set_exception(RuntimeError("database temporarily unavailable"))
      return result

  monkeypatch.setattr(chats_stream, "get_writer", lambda: FailingWriter())
  response = client.post(
    f"/api/chats/{chat.id}/messages", headers=auth, json={
      "content": "", "hidden": True,
      "question_id": "writer-failure-card",
      "selected_options": {"restart": ["restart-id"]},
    },
  )

  assert response.status_code == 503, response.text
  assert "try again" in response.json()["detail"].lower()


def test_stale_written_restart_feedback_refreshes_instead_of_ghost_queuing(
  client, chat, auth, monkeypatch,
):
  from concurrent.futures import Future

  requirement = _requirement("platform-restart:stale-written-route")
  block = _card("stale-written-card", "stale-written-wait", requirement)
  monkeypatch.setattr(
    "app.platform_restart.restart_action_block", lambda _chat, _qid: block,
  )

  class RefusingWriter:
    def submit(self, _command):
      result = Future()
      result.set_exception(
        chat_writer.RestartCardStateChanged("card already settled")
      )
      return result

  monkeypatch.setattr(chats_stream, "get_writer", lambda: RefusingWriter())
  response = client.post(
    f"/api/chats/{chat.id}/messages", headers=auth, json={
      "content": "- Restart?: Please check the rollout first",
      "hidden": True,
      "answers": {"Restart?": "Please check the rollout first"},
      "question_id": "stale-written-card",
      "selected_options": {},
      "cid": "stale-written-feedback",
    },
  )

  assert response.status_code == 410, response.text
  assert response.json()["detail"]["code"] == "question_state_changed"


def test_written_restart_feedback_keeps_transient_failure_retryable(
  client, chat, auth, monkeypatch,
):
  from concurrent.futures import Future

  requirement = _requirement("platform-restart:written-writer-failure")
  block = _card("written-failure-card", "written-failure-wait", requirement)
  monkeypatch.setattr(
    "app.platform_restart.restart_action_block", lambda _chat, _qid: block,
  )

  class FailingWriter:
    def submit(self, _command):
      result = Future()
      result.set_exception(RuntimeError("database temporarily unavailable"))
      return result

  monkeypatch.setattr(chats_stream, "get_writer", lambda: FailingWriter())
  response = client.post(
    f"/api/chats/{chat.id}/messages", headers=auth, json={
      "content": "- Restart?: Please check the rollout first",
      "hidden": True,
      "answers": {"Restart?": "Please check the rollout first"},
      "question_id": "written-failure-card",
      "selected_options": {},
      "cid": "written-failure-feedback",
    },
  )

  assert response.status_code == 503, response.text
  assert "try again" in response.json()["detail"].lower()


def test_failed_restart_wait_still_honors_exact_restart_button(
  client, auth, monkeypatch,
):
  calls = []

  async def captured_restart(*_args, **_kwargs):
    calls.append("restart")

  monkeypatch.setattr("app.restart_util.restart_this_worker", captured_restart)
  qid, _wait_id, _run, _requirement = _install(
    "restart-failed-wait", status="failed",
  )

  response = client.post(
    "/api/chats/restart-failed-wait/messages", headers=auth, json={
      "content": "", "hidden": True, "question_id": qid,
      "selected_options": {"restart": ["restart-id"]},
    },
  )

  assert response.status_code == 202, response.text
  assert response.json()["status"] == "restart_requested"
  assert response.json()["answer_turn"] == "none"
  assert calls == ["restart"]


def test_idle_written_restart_feedback_starts_exactly_one_continuation(
  client, auth, monkeypatch,
):
  """The ordinary post-turn card path must not leave feedback queued idle."""
  chat_id = "restart-feedback-idle"
  qid, wait_id, _run, _requirement = _install(chat_id)
  scheduled = []
  monkeypatch.setattr(
    chats_stream, "_selected_model_for_chat", lambda _chat: "test-model",
  )
  monkeypatch.setattr(
    chats_stream, "_schedule_continuation",
    lambda **kwargs: scheduled.append(kwargs),
  )
  try:
    response = client.post(
      f"/api/chats/{chat_id}/messages", headers=auth, json={
        "content": "- Restart?: Please run the broader checks first",
        "hidden": True,
        "answers": {"Restart?": "Please run the broader checks first"},
        "question_id": qid,
        "selected_options": {},
        "cid": "restart-feedback-idle-answer",
      },
    )

    assert response.status_code == 202, response.text
    assert response.json()["status"] == "started"
    assert response.json()["answer_turn"] == "new"
    assert response.json()["message"]["cid"] == "restart-feedback-idle-answer"
    assert len(scheduled) == 1
    assert scheduled[0]["next_user"]["cid"] == "restart-feedback-idle-answer"
    with SessionLocal() as read:
      row = read.get(models.Chat, chat_id)
      wait = read.get(models.ChatWait, wait_id)
      assert wait.status == "cancelled"
      assert row.pending_question_id is None
      assert row.pending_messages == []
      assert list(transcript_rows.history(row))[-1]["cid"] == "restart-feedback-idle-answer"
  finally:
    from app.chat import discard_starting
    discard_starting(chat_id)


def test_activation_delivery_repairs_committed_but_unscheduled_run(
  monkeypatch,
):
  from app import chat as chat_mod, chat_waits

  _qid, wait_id, _root_id, _requirement = _install(
    "restart-repair", status="met", queued=True,
  )
  attempts = []

  def schedule(**kwargs):
    attempts.append(kwargs["run_token"])
    if len(attempts) == 1:
      chat_mod.discard_starting(kwargs["chat_id"])
      return False
    return True

  monkeypatch.setattr(chat_mod, "_schedule_continuation", schedule)
  assert asyncio.run(chat_waits._deliver_resume(wait_id)) is False
  assert asyncio.run(chat_waits._deliver_resume(wait_id)) is True

  with SessionLocal() as db:
    chat = db.get(models.Chat, "restart-repair")
    assert [m["content"] for m in chat.pending_messages] == ["B"]
    assert sum(
      m.get("cid") == f"activation-result-{wait_id}"
      for m in list(transcript_rows.history(chat))
    ) == 1
    assert db.query(models.ChatRun).filter(
      models.ChatRun.id == f"activation-resume-{wait_id}",
    ).count() == 1
    assert db.get(models.ChatWait, wait_id).resume_delivered_at is not None
  assert attempts == [
    f"activation-resume-{wait_id}", f"activation-resume-{wait_id}",
  ]


def test_activation_attaches_to_same_root_recovery_without_duplicate_run():
  from app.chat_writer import StartContinuationAttached

  _qid, wait_id, root_id, _requirement = _install(
    "restart-attached", status="met", queued=True,
  )
  with SessionLocal() as db:
    source = db.get(models.ChatRun, root_id)
    source.status = "running"
    source.ended_at = None
    wait = db.get(models.ChatWait, wait_id)
    content = activation_notice(wait, "met")
    db.commit()

  result = _submit(StartContinuation(
    chat_id="restart-attached", activation_attach_run_token=root_id,
    run_token=f"activation-resume-{wait_id}", root_run_id=root_id,
    content=content, cid=f"activation-result-{wait_id}",
    reason="wait_result", message_kind="platform_activation_result",
    source_work_id=root_id, hidden=True, activation_wait_id=wait_id,
  ))
  assert isinstance(result, StartContinuationAttached)
  with SessionLocal() as db:
    assert db.query(models.ChatRun).filter(
      models.ChatRun.chat_id == "restart-attached",
    ).count() == 1
    chat = db.get(models.Chat, "restart-attached")
    assert [m["content"] for m in chat.pending_messages] == ["B"]
    assert chat.pending_question_id is None


def test_one_ready_boot_wakes_every_linked_restart_goal(
  monkeypatch,
):
  from app import chat_start, chat_waits

  _q1, w1, r1, requirement = _install(
    "restart-goal-one", action_id="platform-restart:shared",
  )
  _q2, w2, r2, _ = _install(
    "restart-goal-two", action_id="platform-restart:shared",
  )
  _q3, w3, _r3, other = _install(
    "restart-goal-other", action_id="platform-restart:other",
  )
  other["files"]["backend/app/example.py"]["sha256"] = "c" * 64
  with SessionLocal() as db:
    third = db.get(models.ChatWait, w3)
    third.condition_json = other
    card = list(transcript_rows.history(db.get(models.Chat, 'restart-goal-other')))
    card[0]["blocks"][0]["platform_action"]["requirement"] = other
    transcript_rows.replace_all(object_session(db.get(models.Chat, 'restart-goal-other')), db.get(models.Chat, 'restart-goal-other'), card)
    created = max(db.get(models.ChatWait, wid).created_at for wid in (w1, w2, w3))
    db.add(models.PlatformBootSnapshot(
      boot_id="boot-shared", source_kind="platform", source_sha="a" * 40,
      loaded_files_json=requirement["files"], service_ready=True,
      captured_at=created + timedelta(seconds=1),
    ))
    db.commit()

  assert asyncio.run(chat_waits._check_one(w1)) is True
  assert asyncio.run(chat_waits._check_one(w2)) is True
  assert asyncio.run(chat_waits._check_one(w3)) is True
  calls = []

  async def capture_start(**kwargs):
    calls.append(kwargs)
    return True

  monkeypatch.setattr(
    chat_start, "start_programmatic_chat_continuation", capture_start,
  )
  assert asyncio.run(chat_waits._deliver_resume(w1)) is True
  assert asyncio.run(chat_waits._deliver_resume(w2)) is True
  assert asyncio.run(chat_waits._deliver_resume(w3)) is True
  assert {(call["chat_id"], call["root_run_id"]) for call in calls} == {
    ("restart-goal-one", r1), ("restart-goal-two", r2),
    ("restart-goal-other", _r3),
  }
  with SessionLocal() as db:
    assert db.get(models.ChatWait, w1).resume_delivered_at is not None
    assert db.get(models.ChatWait, w2).resume_delivered_at is not None
    assert db.get(models.ChatWait, w3).resume_delivered_at is not None


def _save_restart_card(client, chat, db, *, objective=None) -> str:
  run_id = f"request-disclosure-{chat.id}"
  _submit(chat_writer.StartTurn(
    chat_id=chat.id, run_token=run_id,
    user_msg={"role": "user", "content": "Prepare", "ts": 1},
  ))
  sink = ChatEventSink(create_broadcast(chat.id), chat.id, run_token=run_id)
  register_active_sink(chat.id, sink)
  owner = db.query(models.Owner).first()
  token = auth_mod.create_agent_token(
    chat_id=chat.id, owner_username=owner.username,
    token_epoch=owner.token_epoch, run_id=run_id,
    expires_delta=timedelta(minutes=5),
  )
  try:
    if objective is not None:
      promoted = client.post(
        f"/api/chats/{chat.id}/goal", json={"objective": objective},
        headers={"Authorization": f"Bearer {token}"},
      )
      assert promoted.status_code == 200, promoted.text
    saved = client.post(
      f"/api/chats/{chat.id}/restart-request", json={},
      headers={"Authorization": f"Bearer {token}"},
    )
  finally:
    unregister_active_sink(chat.id, sink)
  assert saved.status_code == 200, saved.text
  if objective is not None:
    from app import chat as chat_mod

    async def finish():
      with SessionLocal() as read:
        await chat_mod._complete_turn(
          bc=sink.bc, sink=sink, db=read, chat_id=chat.id, run_gen=None,
          provider_id=chat.provider, cost_usd=0, close_browser=False,
        )

    asyncio.run(finish())
  with SessionLocal() as read:
    block = list(transcript_rows.history(read.get(models.Chat, chat.id)))[-1]["blocks"][-1]
    return block["questions"][0]["question"]


def test_restart_card_names_proved_served_boot_debt(
  client, chat, db, monkeypatch, tmp_path,
):
  import subprocess
  from app import platform_restart, platform_update

  path = "backend/app/config.py"
  subprocess.run(["git", "-C", str(tmp_path), "init", "-q"], check=True)
  subprocess.run(["git", "-C", str(tmp_path), "config", "user.email", "t@example.com"], check=True)
  subprocess.run(["git", "-C", str(tmp_path), "config", "user.name", "t"], check=True)
  (tmp_path / "test.txt").write_text("base\n")
  subprocess.run(["git", "-C", str(tmp_path), "add", "-A"], check=True)
  subprocess.run(["git", "-C", str(tmp_path), "commit", "-qm", "base"], check=True)
  monkeypatch.setenv("MOBIUS_BOOT_ID", "boot-served-debt")
  monkeypatch.setattr(platform_update, "PLATFORM_REPO", tmp_path)
  monkeypatch.setattr(platform_update, "_served_platform_sha", lambda: "a" * 40)
  monkeypatch.setattr(platform_update, "_activation_paths_between", lambda *_: [path])
  monkeypatch.setattr(
    platform_update, "_pending_activation_work",
    lambda *_, **__: ([], [path]),
  )

  assert platform_restart.pending_restart_paths() == [path]
  assert path in _save_restart_card(client, chat, db)


def test_restart_card_names_uncommitted_edits_the_restart_would_also_load(
  client, chat, db, monkeypatch,
):
  # A restart serves the whole tree, so another chat's unfinished edit goes
  # live with it; the owner must see that on the card, not only the commits.
  monkeypatch.setenv("MOBIUS_BOOT_ID", "boot-disclosure")
  monkeypatch.setattr(
    "app.platform_restart.pending_restart_paths",
    lambda: ["backend/app/routes/identity.py"],
  )
  monkeypatch.setattr(
    "app.platform_restart.uncommitted_restart_paths",
    lambda: ["backend/app/models.py", "backend/app/system_prompts.py"],
  )

  question = _save_restart_card(client, chat, db)

  assert "tested platform changes in backend/app/routes/identity.py" in question
  assert (
    "also load uncommitted edits in backend/app/models.py, "
    "backend/app/system_prompts.py" in question
  )
  assert question.endswith("unavailable for tens of seconds.")


def test_restart_card_stays_plain_when_the_tree_is_clean(
  client, chat, db, monkeypatch,
):
  monkeypatch.setenv("MOBIUS_BOOT_ID", "boot-clean")
  monkeypatch.setattr("app.platform_restart.pending_restart_paths", lambda: [])
  monkeypatch.setattr(
    "app.platform_restart.uncommitted_restart_paths", lambda: [],
  )

  question = _save_restart_card(client, chat, db)

  assert question.startswith("Restart Möbius now?")
  assert "uncommitted" not in question


def test_uncommitted_restart_paths_lists_only_restart_loaded_working_edits(
  tmp_path, monkeypatch,
):
  import subprocess

  from app import platform_restart, platform_update

  def git(*args):
    subprocess.run(
      ["git", "-C", str(tmp_path), *args], check=True, capture_output=True,
    )

  git("init", "-q")
  git("config", "user.email", "t@example.com")
  git("config", "user.name", "t")
  (tmp_path / "backend/app").mkdir(parents=True)
  (tmp_path / "backend/tests").mkdir(parents=True)
  (tmp_path / "backend/app/models.py").write_text("a = 1\n")
  (tmp_path / "backend/app/settled.py").write_text("b = 1\n")
  git("add", "-A")
  git("commit", "-qm", "base")
  (tmp_path / "backend/app/models.py").write_text("a = 2\n")
  (tmp_path / "backend/app/new_module.py").write_text("c = 1\n")
  (tmp_path / "backend/tests/test_new.py").write_text("def test(): pass\n")
  monkeypatch.setattr(platform_update, "PLATFORM_REPO", tmp_path)

  assert platform_restart.uncommitted_restart_paths() == [
    "backend/app/models.py", "backend/app/new_module.py",
  ]


def test_uncommitted_restart_paths_name_dual_use_boot_module_edits(
  tmp_path, monkeypatch,
):
  # Boot modules classify as image work, yet the restarted server still
  # imports their served copy, so an unfinished edit there goes live too.
  import subprocess

  from app import platform_restart, platform_update

  def git(*args):
    subprocess.run(
      ["git", "-C", str(tmp_path), *args], check=True, capture_output=True,
    )

  git("init", "-q")
  git("config", "user.email", "t@example.com")
  git("config", "user.name", "t")
  (tmp_path / "backend/app").mkdir(parents=True)
  (tmp_path / "backend/app/config.py").write_text("a = 1\n")
  git("add", "-A")
  git("commit", "-qm", "base")
  (tmp_path / "backend/app/config.py").write_text("a = 2\n")
  monkeypatch.setattr(platform_update, "PLATFORM_REPO", tmp_path)

  assert platform_restart.uncommitted_restart_paths() == [
    "backend/app/config.py",
  ]


def test_each_chat_saves_its_own_restart_decision_without_a_shared_claim(
  client, auth, db, monkeypatch,
):
  # The card registers this chat's follow-through, not ownership of the worker.
  monkeypatch.setenv("MOBIUS_BOOT_ID", "boot-independent-cards")
  saved = []
  for title in ("Activate first fix", "Activate second fix"):
    created = client.post("/api/chats", headers=auth, json={"title": title})
    assert created.status_code == 200, created.text
    chat_id = created.json()["id"]
    _save_restart_card(client, db.get(models.Chat, chat_id), db)
    with SessionLocal() as read:
      row = read.get(models.Chat, chat_id)
      qid = row.pending_question_id
      card = list(transcript_rows.history(row))[-1]["blocks"][-1]
      wait = read.get(models.ChatWait, card["platform_action"]["wait_id"])
      assert qid == card["question_id"]
      assert wait.chat_id == chat_id
      assert wait.linked_question_id == qid
      assert wait.status == "armed"
      assert wait.resume_delivered_at is None
      saved.append((chat_id, qid, wait.id, wait.condition_json["action_id"]))
    detail = client.get(f"/api/chats/{chat_id}", headers=auth)
    assert detail.status_code == 200, detail.text
    assert detail.json()["pending_question_id"] == qid
    assert [wait["kind"] for wait in detail.json()["waits"]] == [
      "platform_activation",
    ]
  assert len({qid for _, qid, _, _ in saved}) == 2
  assert len({wid for _, _, wid, _ in saved}) == 2
  assert len({action for _, _, _, action in saved}) == 2
  with SessionLocal() as read:
    assert read.query(models.AgentWorkClaim).count() == 0
    for chat_id, qid, _, _ in saved:
      assert read.get(models.Chat, chat_id).pending_question_id == qid


@pytest.mark.parametrize("selected", ["first", "second"])
@pytest.mark.parametrize("also_click_other", [False, True])
def test_any_restart_card_wakes_all_registered_chats_once_without_bypassing_input(
  client, auth, db, monkeypatch, selected, also_click_other,
):
  from app import chat as chat_mod, chat_waits, restart_util

  monkeypatch.setenv("MOBIUS_BOOT_ID", "boot-old")
  participants = {}
  for name in ("first", "second", "unrelated-input", "stopped"):
    created = client.post("/api/chats", headers=auth, json={"title": name})
    assert created.status_code == 200, created.text
    chat_id = created.json()["id"]
    _save_restart_card(client, db.get(models.Chat, chat_id), db,
                       objective=f"Activate {name}")
    with SessionLocal() as read:
      row = read.get(models.Chat, chat_id)
      card = list(transcript_rows.history(row))[-1]["blocks"][-1]
      wait = read.get(models.ChatWait, card["platform_action"]["wait_id"])
      assert card["platform_action"]["version"] == 2
      participants[name] = (chat_id, row.pending_question_id, wait.id,
                            wait.root_run_id, wait.condition_json)
    _submit(chat_writer.AppendPending(chat_id=chat_id, user_msg={
      "role": "user", "content": "B", "cid": f"b-{chat_id}", "ts": 3,
    }))
  stopped_id, _, stopped_wait, _, _ = participants["stopped"]
  assert _submit(PrepareChatStop(chat_id=stopped_id)).cancelled_activations == 1
  input_id, input_qid, input_wait, _, _ = participants["unrelated-input"]
  newer_qid = "unrelated-owner-decision"
  with SessionLocal() as read:
    row = read.get(models.Chat, input_id)
    transcript_rows.replace_all(object_session(row), row, [*list(transcript_rows.history(row)), {"role": "assistant", "ts": 3, "blocks": [{
      "type": "question", "question_id": newer_qid,
      "questions": [{"id": "later", "question": "Keep the data?", "options": []}],
    }]}])
    row.pending_question_id = newer_qid
    read.commit()

  restarts = []
  drains = []

  class NoSignalTimer:
    def __init__(self, *_args):
      self.daemon = False

    def start(self):
      pass

  async def drain():
    drains.append(True)
    return "boot-old", "shared-restart-nonce", []

  monkeypatch.setattr(restart_util, "validate_restart_source", lambda: None)
  monkeypatch.setattr(restart_util, "_drain_exact_restart", drain)
  monkeypatch.setattr(restart_util.threading, "Timer", NoSignalTimer)
  monkeypatch.setattr(
    "app.restart_ledger.request_restart", lambda **kwargs: restarts.append(kwargs),
  )
  # No live shutdown path may escape this fixture, even on failure.
  monkeypatch.setattr(restart_util.os, "kill", lambda *_args: pytest.fail("unexpected signal"))
  selected_id, qid, _, _, _ = participants[selected]
  with SessionLocal() as read:
    card = list(transcript_rows.history(read.get(models.Chat, selected_id)))[-1]["blocks"][-1]
    restart_id = card["platform_action"]["restart_option_id"]
  body = {"content": "", "hidden": True, "question_id": qid,
          "selected_options": {"restart": [restart_id]}}
  answer = client.post(f"/api/chats/{selected_id}/messages", headers=auth, json=body)
  retry = client.post(f"/api/chats/{selected_id}/messages", headers=auth, json=body)
  assert answer.status_code == retry.status_code == 202
  if also_click_other:
    other_id, other_qid, _, _, _ = participants["second" if selected == "first" else "first"]
    with SessionLocal() as read:
      other_card = list(transcript_rows.history(read.get(models.Chat, other_id)))[-1]["blocks"][-1]
      other_option = other_card["platform_action"]["restart_option_id"]
    other_answer = client.post(f"/api/chats/{other_id}/messages", headers=auth, json={
      "content": "", "hidden": True, "question_id": other_qid,
      "selected_options": {"restart": [other_option]},
    })
    assert other_answer.status_code == 202, other_answer.text
  assert len(drains) == len(restarts) == 1
  with SessionLocal() as read:
    created = max(read.get(models.ChatWait, item[2]).created_at for item in participants.values())
    read.add(models.PlatformBootSnapshot(
      boot_id="boot-one-ready", source_kind="platform", source_sha="d" * 40,
      loaded_files_json={}, service_ready=True, captured_at=created + timedelta(seconds=1),
    ))
    read.commit()
  scheduled = []
  monkeypatch.setattr(chat_mod, "_schedule_continuation", lambda **kwargs: (
    scheduled.append(kwargs) or True
  ))
  try:
    for name, (chat_id, _, wait_id, _, _) in participants.items():
      if name == "stopped":
        assert asyncio.run(chat_waits._check_one(wait_id)) is False
      else:
        assert asyncio.run(chat_waits._check_one(wait_id)) is True
      delivered = asyncio.run(chat_waits._deliver_resume(wait_id))
      assert delivered is (name in ("first", "second"))
      assert asyncio.run(chat_waits._deliver_resume(wait_id)) is False
    assert {call["chat_id"] for call in scheduled} == {
      participants["first"][0], participants["second"][0],
    }
    with SessionLocal() as read:
      assert read.get(models.ChatWait, stopped_wait).status == "cancelled"
      assert read.get(models.Chat, input_id).pending_question_id == newer_qid
      assert read.get(models.ChatWait, input_wait).resume_delivered_at is None
      for name in ("first", "second"):
        chat_id, _, wait_id, root_id, _ = participants[name]
        row = read.get(models.Chat, chat_id)
        resumed = read.get(models.ChatRun, f"activation-resume-{wait_id}")
        assert resumed.root_run_id == root_id
        saved_goal_id = read.get(models.ChatWait, wait_id).goal_id
        assert saved_goal_id and saved_goal_id != root_id
        assert resumed.goal_id == saved_goal_id
        assert row.pending_question_id is None
        assert [m["content"] for m in row.pending_messages] == ["B"]
        assert sum(m.get("cid") == f"activation-result-{wait_id}" for m in list(transcript_rows.history(row))) == 1
        card = next(block for message in list(transcript_rows.history(row)) for block in message.get("blocks", [])
                    if block.get("question_id") == participants[name][1])
        assert card["platform_action"]["status"] == "activated"
        if name != selected and not also_click_other:
          assert not card.get("answers")  # A ready boot is not manufactured consent.
    _submit(AnswerQuestion(chat_id=input_id, question_id=newer_qid,
                           answers={"Keep the data?": "Yes"}))
    assert asyncio.run(chat_waits._deliver_resume(input_wait)) is True
    assert asyncio.run(chat_waits._deliver_resume(input_wait)) is False
    assert len(scheduled) == 3
    with SessionLocal() as read:
      assert read.get(models.Chat, input_id).pending_question_id is None
      assert read.get(models.ChatWait, input_wait).resume_delivered_at is not None
  finally:
    for chat_id, *_ in participants.values():
      chat_mod.discard_starting(chat_id)


def test_fresh_restart_card_waits_for_a_new_boot_after_the_previous_shared_restart():
  from copy import deepcopy
  from app import chat_waits

  chat_id = "restart-after-shared-boot"
  _, wait_id, _, _ = _install(chat_id)
  with SessionLocal() as db:
    wait = db.get(models.ChatWait, wait_id)
    requirement = {**wait.condition_json, "source_boot_id": "boot-already-ready"}
    wait.condition_json = requirement
    row = db.get(models.Chat, chat_id)
    messages = deepcopy(list(transcript_rows.history(row)))
    messages[0]["blocks"][0]["platform_action"]["requirement"] = requirement
    transcript_rows.replace_all(object_session(row), row, messages)
    db.add(models.PlatformBootSnapshot(
      boot_id="boot-already-ready", source_kind="platform", source_sha="e" * 40,
      loaded_files_json={}, service_ready=True, captured_at=wait.created_at,
    ))
    db.commit()
  assert asyncio.run(chat_waits._check_one(wait_id)) is False
  with SessionLocal() as db:
    wait = db.get(models.ChatWait, wait_id)
    assert wait.status == "armed"
    db.add(models.PlatformBootSnapshot(
      boot_id="boot-later-ready", source_kind="platform", source_sha="f" * 40,
      loaded_files_json={}, service_ready=True,
      captured_at=wait.created_at + timedelta(seconds=1),
    ))
    db.commit()
  assert asyncio.run(chat_waits._check_one(wait_id)) is True
