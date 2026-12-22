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
from app.broadcast import create_broadcast
from app.chat_event_sink import ChatEventSink
from app.chat_writer import (
  AnswerQuestion,
  PrepareChatStop,
  StartContinuation,
  get_writer,
)
from app.database import SessionLocal
from app.platform_restart import activation_notice, activation_wait_verdict
from app.timeutil import now_naive_utc
from tests import owner_input_fixtures as inputs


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


def _settled(chat_id, question_id, wait_id, *, choice):
  """Leave a card as an earlier release's press did: Restart now approves its
  wait, Not now (version 1) defers it; either releases the chat."""
  with SessionLocal() as db:
    chat = db.get(models.Chat, chat_id)
    messages = list(transcript_rows.history(chat))
    card = next(block for message in messages for block in message.get("blocks") or []
                if block.get("question_id") == question_id)
    option = "restart-id" if choice == "restart" else "cancel-id"
    card["answers"] = {"Restart?": "Restart now" if choice == "restart" else "Not now"}
    card["selected_options"] = {"restart": [option]}
    card["platform_action"]["status"] = "restart_requested" if choice == "restart" else "deferred"
    transcript_rows.replace_all(db, chat, messages)
    chat.pending_question_id = None
    if choice == "restart":
      db.get(models.ChatWait, wait_id).action_approved_at = now_naive_utc()
    db.commit()


def test_a_legacy_restart_card_takes_no_answer_and_stop_still_cancels_its_wait():
  qid, wait_id, _run, _requirement = _install("restart-guard")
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


@pytest.mark.parametrize("body", [
  {"selected_options": {"restart": ["restart-id"]}},
  {"answers": {"Restart?": "Please check the rollout first"}, "selected_options": {}},
])
def test_the_send_route_refuses_any_answer_to_a_legacy_restart_card(client, auth, monkeypatch, body):
  """Old transcripts keep the card; no press or written reply settles it."""
  calls = []

  async def captured_restart(*_args, **_kwargs):
    calls.append("restart")

  monkeypatch.setattr("app.restart_util.restart_this_worker", captured_restart)
  qid, wait_id, _run, _requirement = _install("restart-closed-route")

  response = client.post("/api/chats/restart-closed-route/messages", headers=auth, json={
    "content": "", "hidden": True, "question_id": qid, "cid": "closed-route", **body,
  })

  assert response.status_code == 410, response.text
  assert response.json()["detail"]["code"] == "question_state_changed"
  assert calls == []
  with SessionLocal() as db:
    chat = db.get(models.Chat, "restart-closed-route")
    wait = db.get(models.ChatWait, wait_id)
    card = list(transcript_rows.history(chat))[0]["blocks"][0]
    assert chat.pending_messages == []
    assert wait.status == "armed" and wait.action_approved_at is None
    assert "answers" not in card


@pytest.mark.parametrize("body", [
  {"selected_options": {"restart": ["restart-id"]}},
  {"answers": {"Restart?": "Restart now"}, "selected_options": {}},
])
def test_an_agent_answer_to_a_legacy_restart_card_is_refused_as_closed(client, auth, body):
  """An agent's answer meets the same closed card as the owner's, before any
  agent-card validation."""
  del auth  # creates the owner the agent token names
  qid, wait_id, run_id, _requirement = _install("restart-closed-agent")
  with SessionLocal() as db:
    db.get(models.ChatRun, run_id).status = "running"  # a live agent run
    db.commit()
    agent = inputs.agent_auth(db, "restart-closed-agent", run_id)

  response = client.post("/api/chats/restart-closed-agent/messages", headers=agent, json={
    "content": "", "hidden": True, "question_id": qid, "cid": "closed-agent", **body,
  })

  assert response.status_code == 410, response.text
  assert response.json()["detail"]["code"] == "question_state_changed"
  with SessionLocal() as db:
    chat = db.get(models.Chat, "restart-closed-agent")
    assert chat.pending_messages == []
    assert db.get(models.ChatWait, wait_id).action_approved_at is None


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
  _settled("restart-deferred-boundary", qid, wait_id, choice="cancel")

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


def _restart_request_prompt(client, chat, db) -> str:
  """What a restart request asks the owner once a turn end shows it."""
  run_id = f"request-disclosure-{chat.id}"
  _submit(chat_writer.StartTurn(
    chat_id=chat.id, run_token=run_id,
    user_msg={"role": "user", "content": "Prepare", "ts": 1},
  ))
  sink = ChatEventSink(create_broadcast(chat.id), chat.id, run_token=run_id)
  added = inputs.add(client, chat.id, inputs.agent_auth(db, chat.id, run_id), "restart",
                     kind="restart")
  assert added.status_code == 200, added.text
  inputs.publish_now(sink)
  return inputs.entry(inputs.shown(chat.id), "restart")["prompt"]


def test_restart_request_reports_proved_served_boot_debt(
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
  # The card says there are changes to load; the paths stay in its requirement.
  assert _restart_request_prompt(client, chat, db).startswith(
    "Restart Möbius to load platform changes?"
  )


def test_restart_request_discloses_unsaved_edits_the_restart_would_also_load(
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

  question = _restart_request_prompt(client, chat, db)

  assert question.startswith("Restart Möbius to load platform changes?")
  assert "also loads unsaved edits" in question
  assert "another chat's unfinished work" in question
  # The entry says what a restart does; it never lists files.
  assert "backend/" not in question
  assert question.endswith("for tens of seconds.")


def test_restart_request_stays_plain_when_the_tree_is_clean(
  client, chat, db, monkeypatch,
):
  monkeypatch.setenv("MOBIUS_BOOT_ID", "boot-clean")
  monkeypatch.setattr("app.platform_restart.pending_restart_paths", lambda: [])
  monkeypatch.setattr(
    "app.platform_restart.uncommitted_restart_paths", lambda: [],
  )

  question = _restart_request_prompt(client, chat, db)

  assert question.startswith("Restart Möbius now?")
  assert "unsaved" not in question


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


def _card_in(chat_id, question_id):
  with SessionLocal() as db:
    chat = db.get(models.Chat, chat_id)
    for message in transcript_rows.history(chat):
      for block in message.get("blocks") or []:
        if block.get("question_id") == question_id:
          return block
  raise AssertionError(f"no card {question_id} in {chat_id}")


def test_closing_migration_retires_every_open_legacy_restart_card():
  """0134 closes what only the removed card settle paths could have settled."""
  from app.database import engine
  from app.schema_migrations import _close_legacy_owner_cards

  # An open card holding its chat, its unpressed wait armed, its block also
  # in the separated live snapshot.
  open_qid, open_wait, _run, _req = _install("legacy-open")
  with SessionLocal() as db:
    chat = db.get(models.Chat, "legacy-open")
    chat.live_assistant = list(transcript_rows.history(chat))[0]
    db.commit()
  # An open card whose wait already saw a ready boot: that continuation is
  # still owed, so the wait is left for its own delivery.
  met_qid, met_wait, _run, _req = _install("legacy-met", status="met")
  # A pressed card whose restart was confirmed by a delivered continuation
  # that never moved the card off "restart_requested".
  pressed_qid, pressed_wait, _run, _req = _install("legacy-pressed")
  # A pressed card still waiting for its ready boot: left to that boot.
  waiting_qid, waiting_wait, _run, _req = _install("legacy-waiting")
  now = now_naive_utc()
  with SessionLocal() as db:
    for chat_id, qid, wait_id, delivered in (
      ("legacy-pressed", pressed_qid, pressed_wait, True),
      ("legacy-waiting", waiting_qid, waiting_wait, False),
    ):
      chat = db.get(models.Chat, chat_id)
      messages = list(transcript_rows.history(chat))
      card = messages[0]["blocks"][0]
      card["answers"] = {"Restart?": "Restart now"}
      card["selected_options"] = {"restart": ["restart-id"]}
      card["platform_action"]["status"] = "restart_requested"
      transcript_rows.replace_all(db, chat, messages)
      chat.pending_question_id = None
      wait = db.get(models.ChatWait, wait_id)
      wait.action_approved_at = now
      if delivered:
        wait.status, wait.met_at, wait.resume_delivered_at = "met", now, now
    # Other saved cards keep their own settle paths.
    db.add(create_chat(
      id="legacy-key-card", title="Key", pending_question_id="key-q",
      messages=[{"role": "assistant", "ts": 2, "blocks": [{
        "type": "question", "question_id": "key-q", "key_request": {"name": "K"},
        "questions": [{"id": "k", "question": "Add K?", "options": []}],
      }]}],
    ))
    db.add(create_chat(
      id="legacy-native-question", title="Ask", pending_question_id="ask-q",
      messages=[{"role": "assistant", "ts": 2, "blocks": [{
        "type": "question", "question_id": "ask-q",
        "questions": [{"id": "a", "question": "Which?", "options": []}],
      }]}],
    ))
    db.commit()
    versions = {row.id: row.owner_requests_version for row in db.query(models.Chat)}

  _close_legacy_owner_cards(engine)
  with SessionLocal() as db:
    first = {chat.id: transcript_rows.read_all(db, chat) for chat in db.query(models.Chat)}
  _close_legacy_owner_cards(engine)  # idempotent

  with SessionLocal() as db:
    assert {chat.id: transcript_rows.read_all(db, chat) for chat in db.query(models.Chat)} == first
    chats = {row.id: row for row in db.query(models.Chat)}
    waits = {row.id: row for row in db.query(models.ChatWait)}
    assert chats["legacy-open"].pending_question_id is None
    assert chats["legacy-open"].owner_requests_version == versions["legacy-open"] + 1
    assert chats["legacy-open"].live_assistant["blocks"][0]["platform_action"]["status"] == "expired"
    assert waits[open_wait].status == "cancelled"
    assert waits[open_wait].result_disposition == "withdrawn"
    assert chats["legacy-met"].pending_question_id is None
    assert waits[met_wait].status == "met"
    assert waits[met_wait].result_disposition is None
    assert waits[waiting_wait].status == "armed"
    assert waits[waiting_wait].action_approved_at is not None
    # Other saved cards and their chats are untouched.
    for chat_id, qid in (("legacy-key-card", "key-q"), ("legacy-native-question", "ask-q")):
      assert chats[chat_id].pending_question_id == qid
      assert chats[chat_id].owner_requests_version == versions[chat_id]
  for chat_id, qid in (
    ("legacy-open", open_qid), ("legacy-met", met_qid),
  ):
    card = _card_in(chat_id, qid)
    assert card["platform_action"]["status"] == "expired", chat_id
    assert "answers" not in card  # closing is never a forged answer
  assert _card_in("legacy-pressed", pressed_qid)["platform_action"]["status"] == "activated"
  assert _card_in("legacy-waiting", waiting_qid)["platform_action"]["status"] == "restart_requested"
  assert "platform_action" not in _card_in("legacy-key-card", "key-q")


def test_closing_migration_is_a_no_op_on_an_empty_database():
  from app.database import engine
  from app.schema_migrations import _close_legacy_owner_cards

  assert _close_legacy_owner_cards(engine) == {"cards_closed": 0, "chats_released": 0, "waits_withdrawn": 0}
