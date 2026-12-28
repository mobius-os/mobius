"""Chat route regression tests."""
from sqlalchemy.orm import object_session
from app import transcript_rows
from app.chat_writer import create_chat

from tests.goal_fixtures import goal_run as make_goal_run, persist_goal_fixture

import asyncio
from datetime import UTC, datetime, timedelta
import io
import pytest
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

from app import memory, models, questions, schema_migrations
from app.pending_questions import PendingQuestion
from app.recovery_notifications import recovery_resource_generation
from sqlalchemy import event


def _make_pending() -> PendingQuestion:
  """Builds a fresh PendingQuestion with a live future on the running loop."""
  return PendingQuestion(
    question_id=str(uuid4()),
    questions=[{"id": "q1", "question": "Pick one", "options": ["a", "b"]}],
    future=asyncio.get_event_loop().create_future(),
  )


def test_delete_chat_cancels_orphan_pending_question(client, auth, chat):
  # This belongs in the chat route tests because it exercises DELETE
  # /api/chats/{id} and its side effects on idle-chat cleanup.
  async def go():
    pending = _make_pending()
    questions.register(chat.id, pending)

    response = client.delete(f"/api/chats/{chat.id}", headers=auth)

    assert response.status_code == 204
    assert questions.get(chat.id) is None
    assert pending.future.done()

  asyncio.run(go())


def test_delete_and_recover_publish_exact_projection_events(
  client, auth, chat, db,
):
  """Shells receive authoritative ids for both sides of the tombstone."""
  with patch("app.routes.chats.get_system_broadcast") as mock_get_sb:
    fake_sb = MagicMock()
    mock_get_sb.return_value = fake_sb

    deleted = client.delete(f"/api/chats/{chat.id}", headers=auth)
    receipt = db.query(models.Notification).filter_by(
      title="Chat deleted",
    ).one()
    db.refresh(chat)
    assert receipt.actions == [{
      "resource_generation": recovery_resource_generation(
        "chat", chat.created_at,
      ),
      "deleted_at": chat.deleted_at.replace(tzinfo=UTC).isoformat(),
      "expires_at": (chat.deleted_at + timedelta(days=7)).replace(tzinfo=UTC).isoformat(),
      "action": "recover_chat",
      "title": "Undo",
      "resource_type": "chat",
      "resource_id": str(chat.id),
    }]
    recovered = client.post(
      f"/api/chats/{chat.id}/recover",
      headers=auth,
      json={"notification_id": receipt.id},
    )
    assert fake_sb.publish.call_args_list == [
      (({"type": "chat_deleted", "chatId": str(chat.id)},), {}),
      (({"type": "chat_recovered", "chatId": str(chat.id)},), {}),
    ]
    fake_sb.publish.reset_mock()
    repeated = client.post(
      f"/api/chats/{chat.id}/recover",
      headers=auth,
      json={"notification_id": receipt.id},
    )

  assert deleted.status_code == 204, deleted.text
  assert recovered.status_code == 200, recovered.text
  assert repeated.status_code == 200, repeated.text
  assert repeated.json()["completed_at"] == recovered.json()["completed_at"]
  db.refresh(receipt)
  assert receipt.actions[0]["completed_at"] == recovered.json()["completed_at"]
  # Receipt retries replay the projection, not the deletion or its receipt.
  fake_sb.publish.assert_called_once_with({
    "type": "chat_recovered", "chatId": str(chat.id),
  })


def test_delete_rolls_back_when_undo_receipt_cannot_be_staged(
  client, auth, chat,
):
  with (
    patch(
      "app.routes.chats.stage_recovery_notification",
      side_effect=RuntimeError("receipt failed"),
    ),
    pytest.raises(RuntimeError, match="receipt failed"),
  ):
    client.delete(f"/api/chats/{chat.id}", headers=auth)

  assert client.get(f"/api/chats/{chat.id}", headers=auth).status_code == 200


def test_delete_response_stays_authoritative_after_cleanup_failure(
  client, auth, chat,
):
  """Post-commit cleanup cannot turn a durable deletion into a false failure."""
  with (
    patch(
      "app.routes.chats._finish_run",
      new=AsyncMock(side_effect=RuntimeError("cleanup failed")),
    ),
    patch("app.routes.chats.get_system_broadcast") as mock_get_sb,
  ):
    fake_sb = MagicMock()
    mock_get_sb.return_value = fake_sb
    deleted = client.delete(f"/api/chats/{chat.id}", headers=auth)

  assert deleted.status_code == 204, deleted.text
  assert client.get(f"/api/chats/{chat.id}", headers=auth).status_code == 404
  fake_sb.publish.assert_called_once_with({
    "type": "chat_deleted", "chatId": str(chat.id),
  })


def test_agent_context_includes_evolving_chat_summary(
  client, auth, chat, monkeypatch,
):
  monkeypatch.setattr(
    "app.compaction.load_full_digest",
    lambda _data_dir, chat_id: (
      "The full digest." if chat_id == chat.id else None
    ),
  )
  monkeypatch.setattr(
    "app.memory.load_chat_summary_metadata",
    lambda _data_dir, chat_id: {
      "description": "A one-line summary" if chat_id == chat.id else None,
      "summary": "The short summary." if chat_id == chat.id else None,
    },
  )
  monkeypatch.setattr(
    "app.memory.build_memory_block",
    lambda *_args, **_kwargs: memory.MemoryBlock(
      text="<recent_chat>...</recent_chat>",
      loaded=["chats/older/index.md"],
      entries=[{
        "name": "Older chat",
        "location": "chats/older/index.md",
        "summary": "A short summary.",
      }],
      mode="recent_chats",
    ),
  )
  monkeypatch.setattr("app.providers.get_skill_origin", lambda: "platform")

  response = client.get(
    f"/api/chats/{chat.id}/agent-context",
    headers=auth,
  )

  assert response.status_code == 200
  payload = response.json()
  assert {
    key: payload[key]
    for key in ("chat_description", "chat_summary", "chat_digest")
  } == {
    "chat_description": "A one-line summary",
    "chat_summary": "The short summary.",
    "chat_digest": "The full digest.",
  }
  assert payload["recent_chat_entries"] == [{
    "name": "Older chat",
    "location": "chats/older/index.md",
    "summary": "A short summary.",
  }]
  assert payload["system_prompt_origin"] == "platform"


def test_chat_reads_keep_goal_identity_after_a_mid_turn_question(
  client, auth, chat, db,
):
  started_at = datetime.now(UTC)
  started_ms = int(started_at.timestamp() * 1000)
  transcript_rows.replace_all(object_session(chat), chat, [
    {
      "role": "user",
      "content": "/goal finish the review",
      "ts": started_ms - 5,
      "cid": "goal-start",
    },
    {"role": "assistant", "content": "Working", "ts": started_ms + 5},
    {
      "role": "user",
      "content": "A steered question",
      "ts": started_ms + 10,
      "cid": "goal-steer",
    },
  ])
  db.add(make_goal_run(db,
    id="active-goal-run",
    chat_id=chat.id,
    status="running",
    provider="codex",
    goal_objective="finish the review",
    started_at=started_at,
  ))
  db.commit()

  detail = client.get(f"/api/chats/{chat.id}", headers=auth)
  runtime = client.get(f"/api/chats/{chat.id}/runtime", headers=auth)

  assert detail.status_code == 200
  assert runtime.status_code == 200
  assert detail.json()["active_goal_objective"] == "finish the review"
  assert runtime.json()["active_goal_objective"] == "finish the review"
  assert detail.json()["goal"] == {
    "id": "active-goal-run",
    "revision": 0,
    "objective": "finish the review",
    "status": "active",
    "resumable": False,
    "handoff": {"kind": "working", "reason": None},
    "plan": None,
  }
  assert runtime.json()["goal"] == detail.json()["goal"]


@pytest.mark.parametrize("reason", ["usage_limit", "restart"])
def test_waiting_marks_only_latest_park(chat, db, monkeypatch, reason):
  from app.chat import continuation_handoff_for_chat

  base = datetime.now(UTC)
  chat.auto_resume_on_limit = True
  chat.auto_resume_on_restart = True
  from app import restart_ledger
  monkeypatch.setattr(restart_ledger, "authorized_restart_nonce", lambda: "approved")
  # Only a scheduler-eligible latest park is Waiting.
  parked = make_goal_run(db,
    id="usage-park", chat_id=chat.id, status="parked",
    provider="claude", park_reason=reason, started_at=base,
  )
  if reason == "restart":
    parked.restart_nonce = "approved"
  db.add(parked)
  db.commit()
  assert continuation_handoff_for_chat(db, chat.id)["kind"] == "automatic"

  # resume_pending is still awaiting resume and counts.
  db.query(models.ChatRun).filter_by(id="usage-park").update(
    {"status": "resume_pending"}
  )
  db.commit()
  assert continuation_handoff_for_chat(db, chat.id)["kind"] == "automatic"

  # A newer running row supersedes the park (latest-run-wins) → not waiting.
  db.add(make_goal_run(db,
    id="fresh-run", chat_id=chat.id, status="running",
    provider="claude", started_at=base + timedelta(seconds=1),
  ))
  db.commit()
  assert continuation_handoff_for_chat(db, chat.id)["kind"] == "none"


def test_waiting_ignores_restart_without_authorized_nonce(chat, db):
  from app.chat import continuation_handoff_for_chat

  # A restart without its exact approved nonce cannot promise an automatic wake.
  db.add(make_goal_run(db,
    id="restart-park", chat_id=chat.id, status="parked",
    provider="claude", park_reason="restart", started_at=datetime.now(UTC),
  ))
  db.commit()
  assert continuation_handoff_for_chat(db, chat.id) == {"kind": "recovery", "reason": "restart_manual"}


@pytest.mark.parametrize("status", ["parked", "resume_pending"])
@pytest.mark.parametrize("park_reason", ["restart", "model_capacity"])
@pytest.mark.parametrize("late_edits", [True, False])
def test_continuation_wait_agrees_across_detail_and_runtime(
  client, auth, chat, db, monkeypatch, status, late_edits, park_reason,
):
  from app import platform_update
  # Unmerged late update edits never change what a park says it waits for.
  monkeypatch.setattr(platform_update, "late_edits_pending", lambda: late_edits)
  base = datetime.now(UTC)
  db.add(make_goal_run(db,
    id="restart-wait", chat_id=chat.id, status=status, provider="codex",
    park_reason=park_reason, started_at=base,
  ))
  db.commit()

  def read_wait():
    detail = client.get(f"/api/chats/{chat.id}", headers=auth).json()
    runtime = client.get(f"/api/chats/{chat.id}/runtime", headers=auth).json()
    assert runtime["continuation_wait"] == detail["continuation_wait"]
    return runtime["continuation_wait"]

  reason = read_wait()
  assert reason == ("restart" if park_reason == "restart" else None)
  # Reading presentation must not launch, retire or otherwise mutate the park.
  db.expire_all()
  assert db.get(models.ChatRun, "restart-wait").status == status
  db.add(make_goal_run(db,
    id="newer-run", chat_id=chat.id, status="completed", provider="codex",
    started_at=base + timedelta(seconds=1),
  ))
  db.commit()
  reason = read_wait()
  assert reason is None


@pytest.mark.parametrize("status", ["interrupted", "completed", "failed"])
@pytest.mark.parametrize("park_reason", ["restart", "model_capacity"])
def test_terminal_recovery_history_never_claims_to_be_waiting(chat, db, status, park_reason):
  from app.chat import continuation_wait_for_chat
  db.add(make_goal_run(db,
    id="old-restart", chat_id=chat.id, status=status, provider="codex",
    park_reason=park_reason, started_at=datetime.now(UTC),
  ))
  db.commit()
  assert continuation_wait_for_chat(db, chat.id) is None


def test_busy_model_park_shows_no_wait_while_late_edits_are_pending(chat, db, monkeypatch):
  from app import platform_update
  from app.chat import continuation_wait_for_chat
  db.add(make_goal_run(db,
    id="busy-model-wait", chat_id=chat.id, status="parked", provider="codex",
    park_reason="model_capacity", started_at=datetime.now(UTC),
  ))
  db.commit()
  monkeypatch.setattr(platform_update, "late_edits_pending", lambda: True)
  assert continuation_wait_for_chat(db, chat.id) is None
  assert db.get(models.ChatRun, "busy-model-wait").status == "parked"


def test_chat_reads_retain_completed_and_paused_goals(client, auth, chat, db):
  completed_at = datetime.now(UTC)
  db.add_all([
    make_goal_run(db,
      id="completed-goal", root_run_id="completed-goal", chat_id=chat.id,
      status="completed", provider="codex", goal_objective="Finished work",
      goal_id="completed-id", started_at=completed_at,
    ),
    make_goal_run(db,
      id="paused-goal", root_run_id="paused-goal", chat_id=chat.id,
      status="stopped", provider="codex", goal_objective="Paused work",
      goal_id="paused-id", started_at=completed_at + timedelta(seconds=1),
    ),
  ])
  db.commit()

  detail = client.get(f"/api/chats/{chat.id}", headers=auth).json()
  runtime = client.get(f"/api/chats/{chat.id}/runtime", headers=auth).json()
  assert detail["active_goal_objective"] is None
  assert runtime["active_goal_objective"] is None
  assert detail["goal"] == {
    "id": "paused-id",
    "revision": 0,
    "objective": "Paused work",
    "status": "paused",
    "resumable": True,
    "pause_reason": "unknown",
    "handoff": {"kind": "recovery", "reason": "unknown_stop"},
    "plan": None,
  }
  assert runtime["goal"] == detail["goal"]


def test_chat_usage_reports_totals_and_historic_coverage(
  client, auth, chat, db,
):
  db.add_all([
    make_goal_run(db,
      id="historic-run",
      chat_id=chat.id,
      status="completed",
      provider="claude",
      started_at=datetime.now(UTC),
    ),
    make_goal_run(db,
      id="measured-run",
      chat_id=chat.id,
      status="completed",
      provider="codex",
      provider_session_id="thread-1",
      cost_usd=0.125,
      input_tokens=900,
      output_tokens=200,
      cache_read_input_tokens=500,
      cache_creation_input_tokens=0,
      reasoning_output_tokens=100,
      total_tokens=1_100,
      model_context_window=200_000,
      usage_json={"provider": "codex", "calculation": "thread_delta",
                  "cost_estimate": "rate_card"},
      started_at=datetime.now(UTC),
    ),
  ])
  db.commit()

  response = client.get(f"/api/chats/{chat.id}/usage", headers=auth)

  assert response.status_code == 200
  payload = response.json()
  assert payload["coverage"]["runs"] == 2
  assert payload["coverage"]["runs_with_usage"] == 1
  assert payload["coverage"]["runs_with_cost"] == 1
  # A rate-card cost is an estimate, and says so on the run and the total.
  assert payload["coverage"]["runs_with_estimated_cost"] == 1
  assert [run["cost_estimated"] for run in payload["runs"]] == [False, True]
  # The unmeasured historic run keeps the observed sums from reading as a
  # complete chat aggregate.
  assert payload["coverage"]["runs_by_quality"]["final"] == 1
  assert payload["coverage"]["runs_by_quality"]["missing"] == 1
  assert payload["totals"] == {
    "input_tokens": 900,
    "output_tokens": 200,
    "cache_read_input_tokens": 500,
    "cache_creation_input_tokens": 0,
    "reasoning_output_tokens": 100,
    "total_tokens": 1_100,
    "cost_usd": 0.125,
  }
  measured = next(
    run for run in payload["runs"] if run["id"] == "measured-run"
  )
  assert measured["provider_session_id"] == "thread-1"
  assert measured["model_context_window"] == 200_000
  assert measured["usage"]["calculation"] == "thread_delta"
  assert measured["usage_quality"] == "final"
  historic = next(run for run in payload["runs"] if run["id"] == "historic-run")
  assert historic["usage_quality"] == "missing"


def test_current_chat_usage_is_bounded_to_selected_provider_session(
  client, auth, chat, db,
):
  now = datetime.now(UTC)
  db.add_all([
    make_goal_run(db,
      id="older-thread",
      chat_id=chat.id,
      status="completed",
      provider="codex",
      provider_session_id="thread-old",
      model_context_window=200_000,
      usage_json={
        "provider": "codex",
        "model_calls": [{"input_tokens": 150_000}],
      },
      started_at=now,
    ),
    make_goal_run(db,
      id="selected-thread",
      chat_id=chat.id,
      status="completed",
      provider="codex",
      provider_session_id="thread-current",
      model_context_window=258_400,
      usage_json={
        "provider": "codex",
        "model_calls": [
          {"input_tokens": 80_000},
          {"input_tokens": 193_800},
        ],
      },
      started_at=now,
    ),
  ])
  db.commit()

  response = client.get(
    f"/api/chats/{chat.id}/usage/current",
    params={
      "provider": "codex",
      "provider_session_id": "thread-current",
    },
    headers=auth,
  )

  assert response.status_code == 200
  assert response.json() == {
    "provider": "codex",
    "provider_session_id": "thread-current",
    "input_tokens": 193_800,
    "context_window": 258_400,
  }


def test_current_chat_usage_reads_normalized_claude_call_occupancy(
  client, auth, chat, db,
):
  db.add(make_goal_run(db,
    id="selected-claude-session",
    chat_id=chat.id,
    status="completed",
    provider="claude",
    provider_session_id="claude-session-current",
    model_context_window=200_000,
    usage_json={
      "provider": "claude",
      "latest_model_input_tokens": 123_456,
    },
    started_at=datetime.now(UTC),
  ))
  db.commit()

  response = client.get(
    f"/api/chats/{chat.id}/usage/current",
    params={
      "provider": "claude",
      "provider_session_id": "claude-session-current",
    },
    headers=auth,
  )

  assert response.status_code == 200
  assert response.json() == {
    "provider": "claude",
    "provider_session_id": "claude-session-current",
    "input_tokens": 123_456,
    "context_window": 200_000,
  }


def test_current_chat_usage_reads_codex_shaped_app_provider_metrics(
  client, auth, chat, db,
):
  db.add(make_goal_run(db,
    id="mobius-evolve-run",
    chat_id=chat.id,
    status="completed",
    provider="mobius",
    provider_session_id="mobius-session",
    model_context_window=235_929,
    usage_json={
      "provider": "codex",
      "model_calls": [
        {"input_tokens": 12_000},
        {"input_tokens": 20_220},
      ],
    },
    started_at=datetime.now(UTC),
  ))
  db.commit()

  response = client.get(
    f"/api/chats/{chat.id}/usage/current",
    params={
      "provider": "mobius",
      "provider_session_id": "mobius-session",
    },
    headers=auth,
  )

  assert response.status_code == 200
  assert response.json() == {
    "provider": "mobius",
    "provider_session_id": "mobius-session",
    "input_tokens": 20_220,
    "context_window": 235_929,
  }


def test_current_chat_usage_reports_empty_context_before_the_first_settled_turn(
  client, auth, chat, db,
):
  # The first turn is still running: its row has no session stamp yet.
  db.add(make_goal_run(db,
    id="first-turn", chat_id=chat.id, status="running", provider="claude",
    started_at=datetime.now(UTC),
  ))
  db.commit()

  response = client.get(
    f"/api/chats/{chat.id}/usage/current",
    params={
      "provider": "claude",
      "provider_session_id": "session-without-a-turn",
    },
    headers=auth,
  )

  assert response.status_code == 200
  assert response.json() == {
    "provider": "claude",
    "provider_session_id": "session-without-a-turn",
    "input_tokens": 0,
    "context_window": None,
  }


def test_current_chat_usage_stays_unknown_when_a_settled_turn_lacks_usage(
  client, auth, chat, db,
):
  db.add(make_goal_run(db,
    id="interrupted-turn", chat_id=chat.id, status="interrupted",
    provider="claude", started_at=datetime.now(UTC),
  ))
  db.commit()

  response = client.get(
    f"/api/chats/{chat.id}/usage/current",
    params={"provider": "claude", "provider_session_id": "claude-session"},
    headers=auth,
  )

  assert response.json()["input_tokens"] is None


def test_create_chat_rejects_cross_site_request(client, auth):
  cross = client.post(
    "/api/chats",
    json={"title": "Blocked"},
    headers={**auth, "Sec-Fetch-Site": "cross-site"},
  )
  assert cross.status_code == 403


def test_create_chat_returns_canonical_owner_drawer_summary(client, auth):
  created = client.post(
    "/api/chats",
    json={"title": "Canonical create"},
    headers=auth,
  )
  assert created.status_code == 200
  body = created.json()

  listed = client.get("/api/chats", headers=auth)
  assert listed.status_code == 200
  row = next(item for item in listed.json() if item["id"] == body["id"])
  assert {key: body[key] for key in row} == row
  assert body["messages"] == []

  detail = client.get(f"/api/chats/{body['id']}", headers=auth)
  assert detail.status_code == 200
  detail_body = detail.json()
  assert body["detail"] == detail_body


def test_chat_list_ids_refresh_returns_only_those_visible_rows(
  client, auth, db,
):
  """A run event refreshes its own rows, identical to the full list's rows.

  Deleted and drawer-hidden chats are absent, which tells the caller to drop
  them; chats that were not asked for are never returned.
  """
  made = [
    client.post("/api/chats", json={"title": f"Row {n}"}, headers=auth).json()["id"]
    for n in range(4)
  ]
  kept, other, hidden, deleted = made
  hidden_row = db.get(models.Chat, hidden)
  hidden_row.agent_settings_json = {"drawer_hidden": True}
  db.commit()
  assert client.delete(f"/api/chats/{deleted}", headers=auth).status_code == 204

  scoped = client.get(
    "/api/chats",
    params=[("ids", kept), ("ids", hidden), ("ids", deleted), ("ids", "missing")],
    headers=auth,
  )
  assert scoped.status_code == 200
  full = {row["id"]: row for row in client.get("/api/chats", headers=auth).json()}
  assert scoped.json() == [full[kept]]
  assert other in full


def test_chat_list_ids_refresh_is_bounded(client, auth):
  def scoped(count):
    return client.get(
      "/api/chats",
      params=[("ids", f"chat-{n}") for n in range(count)],
      headers=auth,
    )

  assert scoped(200).status_code == 200
  assert scoped(201).status_code == 422


def test_chat_failure_attention_is_listed_and_acknowledged_by_version(
  client, auth, db,
):
  created = client.post(
    "/api/chats", json={"title": "Failed in background"}, headers=auth,
  )
  assert created.status_code == 200
  chat_id = created.json()["id"]
  db.add(models.ChatFailureActivity(
    chat_id=chat_id,
    run_id="failed-run-1",
    failed_at=datetime.now(UTC),
    activity_version=1,
    unseen=True,
  ))
  db.commit()

  listed = client.get("/api/chats", headers=auth)
  row = next(item for item in listed.json() if item["id"] == chat_id)
  assert row["has_unseen_failure"] is True
  assert row["unseen_failure_version"] == 1

  # A newer failure that lands before an old acknowledgement must remain red.
  state = db.get(models.ChatFailureActivity, chat_id)
  state.run_id = "failed-run-2"
  state.activity_version = 2
  state.unseen = True
  db.commit()
  stale = client.post(
    f"/api/chats/{chat_id}/failure-activity/seen",
    json={"activity_version": 1},
    headers=auth,
  )
  assert stale.status_code == 204
  db.refresh(state)
  assert state.unseen is True

  current = client.post(
    f"/api/chats/{chat_id}/failure-activity/seen",
    json={"activity_version": 2},
    headers=auth,
  )
  assert current.status_code == 204
  db.refresh(state)
  assert state.unseen is False
  listed = client.get("/api/chats", headers=auth)
  row = next(item for item in listed.json() if item["id"] == chat_id)
  assert row["has_unseen_failure"] is False
  assert row["unseen_failure_version"] is None


def test_chat_failure_acknowledgement_rejects_cross_site_request(
  client, auth,
):
  created = client.post(
    "/api/chats", json={"title": "Cross-site failure"}, headers=auth,
  )
  response = client.post(
    f"/api/chats/{created.json()['id']}/failure-activity/seen",
    json={"activity_version": 1},
    headers={**auth, "Sec-Fetch-Site": "cross-site"},
  )
  assert response.status_code == 403


def test_create_chat_honors_client_uuid_and_retries_idempotently(
  client, auth, db,
):
  chat_id = str(uuid4())
  payload = {"id": chat_id, "title": "Client-owned chat"}

  first = client.post("/api/chats", json=payload, headers=auth)
  retry = client.post("/api/chats", json=payload, headers=auth)

  assert first.status_code == 200, first.text
  assert retry.status_code == 200, retry.text
  assert first.json()["id"] == chat_id
  assert retry.json() == first.json()
  assert db.query(models.Chat).filter(models.Chat.id == chat_id).count() == 1

  detail = client.get(f"/api/chats/{chat_id}", headers=auth)
  assert detail.status_code == 200, detail.text
  assert retry.json()["detail"] == detail.json()


def test_create_chat_rejects_invalid_client_uuid(client, auth):
  created = client.post(
    "/api/chats",
    json={"id": "not-a-uuid", "title": "Invalid client id"},
    headers=auth,
  )

  assert created.status_code == 422
  assert created.json()["detail"] == "invalid chat id"


def test_create_chat_rejects_tombstoned_client_uuid(client, auth):
  chat_id = str(uuid4())
  created = client.post(
    "/api/chats",
    json={"id": chat_id, "title": "Delete this chat"},
    headers=auth,
  )
  assert created.status_code == 200, created.text
  deleted = client.delete(f"/api/chats/{chat_id}", headers=auth)
  assert deleted.status_code == 204, deleted.text

  retry = client.post(
    "/api/chats",
    json={"id": chat_id, "title": "Do not resurrect"},
    headers=auth,
  )

  assert retry.status_code == 409
  assert retry.json()["detail"] == "chat id was deleted"


def test_create_chat_returns_occupied_client_uuid_unchanged(client, auth):
  chat_id = str(uuid4())
  original_messages = [{"role": "user", "content": "Existing history"}]
  original = client.post(
    "/api/chats",
    json={
      "id": chat_id,
      "title": "Existing chat",
      "messages": original_messages,
    },
    headers=auth,
  )
  assert original.status_code == 200, original.text

  occupied = client.post(
    "/api/chats",
    json={
      "id": chat_id,
      "title": "Replacement title",
      "messages": [{"role": "user", "content": "Replacement history"}],
    },
    headers=auth,
  )

  assert occupied.status_code == 200, occupied.text
  assert occupied.json() == original.json()
  assert occupied.json()["title"] == "Existing chat"
  assert occupied.json()["messages"] == original_messages


def test_create_repair_chat_is_idempotent_across_ambiguous_retries(client, auth):
  payload = {
    "title": "Fix a Möbius error",
    "recovery_request_id": "recovery-request-1",
  }
  first = client.post("/api/chats", json=payload, headers=auth)
  retry = client.post("/api/chats", json=payload, headers=auth)

  assert first.status_code == 200
  assert retry.status_code == 200
  assert retry.json()["id"] == first.json()["id"]
  assert retry.json()["messages"] == []

  listed = client.get("/api/chats", headers=auth)
  assert listed.status_code == 200
  matches = [row for row in listed.json() if row["id"] == first.json()["id"]]
  assert len(matches) == 1


def test_chat_list_projects_summaries_without_hydrating_transcripts(
  client, auth, db,
):
  created = client.post(
    "/api/chats",
    json={
      "title": "Projected row",
      "messages": [{"role": "user", "content": "large history sentinel"}],
    },
    headers=auth,
  )
  assert created.status_code == 200

  hydrated_chat_ids = []
  drawer_selects = []

  def on_load(chat, _context):
    hydrated_chat_ids.append(chat.id)

  def capture_sql(_conn, _cursor, statement, parameters, _context, _many):
    if "FROM chats" in statement:
      drawer_selects.append((statement, parameters))

  schema_migrations._add_chat_archive(db.get_bind())
  event.listen(models.Chat, "load", on_load)
  event.listen(db.get_bind(), "before_cursor_execute", capture_sql)
  try:
    listed = client.get("/api/chats", headers=auth)
  finally:
    event.remove(models.Chat, "load", on_load)
    event.remove(db.get_bind(), "before_cursor_execute", capture_sql)

  assert listed.status_code == 200
  row = next(item for item in listed.json() if item["id"] == created.json()["id"])
  assert row["has_messages"] is True
  assert hydrated_chat_ids == [], (
    "the drawer list must not instantiate Chat objects and decode messages"
  )
  drawer_query, drawer_parameters = next(
    (statement, parameters) for statement, parameters in drawer_selects
    if "ORDER BY" in statement and "chats.has_messages" in statement
  )
  assert "chats.messages AS" not in drawer_query, (
    "the drawer list must not read the transcript blob"
  )
  plan = db.connection().exec_driver_sql(
    f"EXPLAIN QUERY PLAN {drawer_query}", drawer_parameters,
  ).fetchall()
  assert any("COVERING INDEX ix_chats_drawer_v2" in row[-1] for row in plan), (
    "every drawer column must come from ix_chats_drawer_v2; SQLite stores the "
    "transcript inline, so reading the chat row walks its whole history"
  )


def test_chat_list_message_summary_tracks_transcript_replacements(
  client, auth,
):
  created = client.post(
    "/api/chats",
    json={
      "title": "Summary invariant",
      "messages": [{"role": "user", "content": "hello"}],
    },
    headers=auth,
  )
  assert created.status_code == 200
  chat_id = created.json()["id"]

  cleared = client.put(
    f"/api/chats/{chat_id}", json={"messages": []}, headers=auth,
  )
  assert cleared.status_code == 200
  listed = client.get("/api/chats", headers=auth)
  assert next(row for row in listed.json() if row["id"] == chat_id)[
    "has_messages"
  ] is False

  restored = client.put(
    f"/api/chats/{chat_id}",
    json={"messages": [{"role": "user", "content": "back"}]},
    headers=auth,
  )
  assert restored.status_code == 200
  listed = client.get("/api/chats", headers=auth)
  assert next(row for row in listed.json() if row["id"] == chat_id)[
    "has_messages"
  ] is True


def test_chat_list_orders_by_owner_activity_not_agent_updates(
  client, auth, db,
):
  """A later agent write must not outrank a newer owner send or steer."""
  db.add_all([
    create_chat(
      id="agent-finished",
      title="Agent finished",
      messages=[{"role": "user", "content": "older owner activity"}],
      activity_at=datetime(2026, 7, 28, 9, 0, tzinfo=UTC),
      updated_at=datetime(2026, 7, 28, 12, 0, tzinfo=UTC),
    ),
    create_chat(
      id="owner-steered",
      title="Owner steered",
      messages=[{"role": "user", "content": "newer owner activity"}],
      activity_at=datetime(2026, 7, 28, 11, 0, tzinfo=UTC),
      updated_at=datetime(2026, 7, 28, 11, 0, tzinfo=UTC),
    ),
  ])
  db.commit()

  listed = client.get("/api/chats", headers=auth)

  assert listed.status_code == 200
  ids = [row["id"] for row in listed.json()]
  assert ids.index("owner-steered") < ids.index("agent-finished")


def test_update_chat_rejects_cross_site_request(client, auth, chat):
  cross = client.put(
    f"/api/chats/{chat.id}",
    json={"title": "Blocked"},
    headers={**auth, "Sec-Fetch-Site": "cross-site"},
  )
  assert cross.status_code == 403


def test_delete_chat_rejects_cross_site_request(client, auth, chat):
  cross = client.delete(
    f"/api/chats/{chat.id}",
    headers={**auth, "Sec-Fetch-Site": "cross-site"},
  )
  assert cross.status_code == 403


def test_recover_chat_rejects_cross_site_request(client, auth, chat):
  cross = client.post(
    f"/api/chats/{chat.id}/recover",
    headers={**auth, "Sec-Fetch-Site": "cross-site"},
  )
  assert cross.status_code == 403


def test_question_answers_rejects_cross_site_request(client, auth, chat):
  cross = client.post(
    f"/api/chats/{chat.id}/question-answers",
    json={"answers": {"q1": "red"}},
    headers={**auth, "Sec-Fetch-Site": "cross-site"},
  )
  assert cross.status_code == 403


def test_send_message_rejects_cross_site_request(client, auth, chat):
  cross = client.post(
    f"/api/chats/{chat.id}/messages",
    json={"content": "hi"},
    headers={**auth, "Sec-Fetch-Site": "cross-site"},
  )
  assert cross.status_code == 403


def test_goal_clear_text_command_is_retired_before_queueing(
  client, auth, chat, db,
):
  response = client.post(
    f"/api/chats/{chat.id}/messages",
    json={"content": "/goal clear"},
    headers=auth,
  )

  assert response.status_code == 409, response.text
  assert response.json()["detail"]["code"] == "goal_clear_retired"
  db.refresh(chat)
  assert list(transcript_rows.history(chat)) == []
  assert chat.pending_messages == []


def test_send_requires_explicit_model_before_any_durable_side_effect(
  client, auth, chat, db,
):
  chat.agent_settings_json = None
  db.commit()

  response = client.post(
    f"/api/chats/{chat.id}/messages",
    json={"content": "keep this as a draft", "cid": "missing-model"},
    headers=auth,
  )

  assert response.status_code == 409, response.text
  assert response.json()["detail"] == {
    "code": "model_selection_required",
    "message": "Choose a model before sending this chat.",
  }
  db.refresh(chat)
  assert list(transcript_rows.history(chat)) == []
  assert chat.pending_messages == []
  assert db.query(models.ChatRun).filter(
    models.ChatRun.chat_id == chat.id,
  ).count() == 0


def test_fresh_send_response_includes_stored_user_message(
  client, auth, chat, db, monkeypatch,
):
  from app.routes.chats_stream import _selected_model_for_chat

  expected_model = _selected_model_for_chat(chat)
  async def _noop_run_chat(*args, **kwargs):
    return None

  monkeypatch.setattr("app.routes.chats_stream.run_chat", _noop_run_chat)

  response = client.post(
    f"/api/chats/{chat.id}/messages",
    json={"content": "build forge"},
    headers=auth,
  )

  assert response.status_code == 202, response.text
  body = response.json()
  assert body["status"] == "started"
  assert body["message"]["role"] == "user"
  assert body["message"]["content"] == "build forge"
  assert isinstance(body["message"]["ts"], int)

  db.refresh(chat)
  assert list(transcript_rows.history(chat)) == [body["message"]]
  assert chat.provider == "claude"
  assert client.get("/api/owner/model-prefs", headers=auth).json()["recent_ids"][0] == expected_model


def test_uploaded_file_can_start_a_turn_without_typed_text(
  client, auth, chat, db, monkeypatch,
):
  async def _noop_run_chat(*args, **kwargs):
    return None

  monkeypatch.setattr("app.routes.chats_stream.run_chat", _noop_run_chat)
  uploaded = client.post(
    f"/api/chats/{chat.id}/uploads",
    files=[("files", ("brief.txt", io.BytesIO(b"review this"), "text/plain"))],
    headers=auth,
  )
  assert uploaded.status_code == 200, uploaded.text
  attachment = {
    key: uploaded.json()[0][key]
    for key in ("name", "size", "mime_type")
  }

  response = client.post(
    f"/api/chats/{chat.id}/messages",
    json={"content": "", "attachments": [attachment]},
    headers=auth,
  )

  assert response.status_code == 202, response.text
  body = response.json()
  assert body["status"] == "started"
  assert body["message"]["attachments"] == [attachment]
  assert "[Files in this session:" in body["message"]["content"]
  assert "brief.txt" in body["message"]["content"]

  db.refresh(chat)
  assert list(transcript_rows.history(chat)) == [body["message"]]


def test_retry_of_durable_message_is_acknowledged_without_new_turn(
  client, auth, chat, db, monkeypatch,
):
  calls = []

  async def _record_run_chat(*args, **kwargs):
    calls.append((args, kwargs))

  monkeypatch.setattr("app.routes.chats_stream.run_chat", _record_run_chat)
  stored = {
    "role": "user",
    "content": "build forge",
    "ts": 123,
    "cid": "cid-retry",
  }
  transcript_rows.replace_all(object_session(chat), chat, [stored])
  db.commit()

  response = client.post(
    f"/api/chats/{chat.id}/messages",
    json={"content": "build forge", "cid": "cid-retry"},
    headers=auth,
  )

  assert response.status_code == 200, response.text
  assert response.json() == {
    "status": "duplicate",
    "message": stored,
    "running": False,
  }
  db.refresh(chat)
  assert list(transcript_rows.history(chat)) == [stored]
  assert calls == []


def test_retry_of_durable_message_preserves_a_later_running_turn(
  client, auth, chat, db, monkeypatch,
):
  stored = {
    "role": "user",
    "content": "first request",
    "ts": 123,
    "cid": "cid-retry",
  }
  transcript_rows.replace_all(object_session(chat), chat, [stored])
  db.commit()
  monkeypatch.setattr(
    "app.routes.chats_stream.is_chat_running", lambda _chat_id: True,
  )

  response = client.post(
    f"/api/chats/{chat.id}/messages",
    json={"content": "first request", "cid": "cid-retry"},
    headers=auth,
  )

  assert response.status_code == 200, response.text
  assert response.json()["status"] == "duplicate"
  assert response.json()["running"] is True
  db.refresh(chat)
  assert list(transcript_rows.history(chat)) == [stored]


def test_retry_of_pending_message_returns_its_existing_queue_position(
  client, auth, chat, db, monkeypatch,
):
  first = {
    "role": "user", "content": "first", "ts": 10, "cid": "cid-first",
  }
  retry = {
    "role": "user", "content": "second", "ts": 11, "cid": "cid-retry",
  }
  chat.pending_messages = [first, retry]
  db.commit()
  monkeypatch.setattr(
    "app.routes.chats_stream.is_chat_running", lambda _chat_id: True,
  )

  response = client.post(
    f"/api/chats/{chat.id}/messages",
    json={"content": "second", "cid": "cid-retry"},
    headers=auth,
  )

  assert response.status_code == 202, response.text
  assert response.json()["status"] == "queued"
  assert response.json()["position"] == 2
  assert response.json()["pending_message"] == retry
  db.refresh(chat)
  assert chat.pending_messages == [first, retry]


def test_fresh_send_returns_503_when_writer_is_unavailable(client, auth, chat):
  from app.chat_writer import get_writer

  get_writer()._go_fatal()
  response = client.post(
    f"/api/chats/{chat.id}/messages",
    json={"content": "please keep this draft"},
    headers=auth,
  )

  assert response.status_code == 503
  assert response.json()["detail"] == "Could not save your message; please try again."


def test_queued_send_returns_503_when_writer_is_unavailable(
  client, auth, chat, db,
):
  from app.chat_writer import get_writer

  chat.pending_messages = [{
    "role": "user", "content": "already queued", "ts": 1, "cid": "prior",
  }]
  db.commit()
  get_writer()._go_fatal()

  response = client.post(
    f"/api/chats/{chat.id}/messages",
    json={"content": "queue this too"},
    headers=auth,
  )

  assert response.status_code == 503
  assert response.json()["detail"] == "Could not save your message; please try again."


def test_update_icon_rejects_cross_site_request(client, auth):
  # The cross-site dependency fires before the handler, so a non-existent
  # app id still 403s (mirrors test_update_app_rejects_cross_site_request).
  cross = client.put(
    "/api/apps/1/icon",
    content=b"not-an-image",
    headers={**auth, "Sec-Fetch-Site": "cross-site"},
  )
  assert cross.status_code == 403


def test_chat_title_naming_precedence(client, auth, db, chat):
  """user > agent > first-message: a manual rename locks the name (the agent's
  by_agent sync can't clobber it); clear unlocks + falls back to the first
  message; the agent can fill the name again once it's unlocked."""
  from app import models
  cid = chat.id
  transcript_rows.replace_all(object_session(chat), chat, [{"role": "user", "content": "help me dial in espresso"}])
  chat.title = "help me dial in espresso"
  db.commit()

  def patch(payload):
    return client.patch(f"/api/chats/{cid}", json=payload, headers=auth)

  def current():
    db.expire_all()
    return db.query(models.Chat).filter_by(id=cid).first()

  # 1) agent fills the name when not locked
  assert patch({"title": "Espresso shot dial-in", "by_agent": True}).status_code == 200
  c = current(); assert c.title == "Espresso shot dial-in" and c.title_locked is False
  # 2) a manual (user) rename locks it
  assert patch({"title": "Coffee help"}).status_code == 200
  c = current(); assert c.title == "Coffee help" and c.title_locked is True
  # 3) the agent can NOT overwrite a locked name
  patch({"title": "Something else", "by_agent": True})
  assert current().title == "Coffee help"
  # 4) clear unlocks + falls back to the first message
  assert patch({"clear_title": True}).status_code == 200
  c = current(); assert c.title == "help me dial in espresso" and c.title_locked is False
  # 5) the agent can fill again once unlocked
  patch({"title": "Espresso dial-in", "by_agent": True})
  assert current().title == "Espresso dial-in"


def test_committed_chat_rename_publishes_live_projection_event(
  client, auth, db, chat,
):
  """The summary-owned rename reaches open tabs only after durable commit."""
  with patch("app.routes.chats.get_system_broadcast") as mock_get_sb:
    fake_sb = MagicMock()
    mock_get_sb.return_value = fake_sb

    renamed = client.patch(
      f"/api/chats/{chat.id}",
      json={"title": "Current topic", "by_agent": True},
      headers=auth,
    )
    unchanged = client.patch(
      f"/api/chats/{chat.id}",
      json={"title": "Current topic", "by_agent": True},
      headers=auth,
    )

  assert renamed.status_code == 200
  assert unchanged.status_code == 200
  db.expire_all()
  refreshed = db.query(models.Chat).filter_by(id=chat.id).one()
  assert refreshed.title == "Current topic"
  fake_sb.publish.assert_called_once_with({
    "type": "chat_renamed",
    "chatId": str(chat.id),
    "title": "Current topic",
    "updatedAt": refreshed.updated_at.isoformat(),
    "activityAt": refreshed.activity_at.isoformat(),
  })


def test_clearing_chat_title_uses_the_same_first_message_preview_limit(
  client, auth, db, chat,
):
  """Resetting a name preserves the same 80-character drawer fallback."""
  content = [
    {"type": "text", "text": (
      "Explain how the chat drawer derives a temporary title"
    )},
    {"type": "text", "text": (
      "from the opening message before a summary is available"
    )},
  ]
  first_message = " ".join(part["text"] for part in content)
  transcript_rows.replace_all(object_session(chat), chat, [{"role": "user", "content": content}])
  chat.title = "Drawer title behavior"
  chat.title_locked = True
  db.commit()

  response = client.patch(
    f"/api/chats/{chat.id}",
    json={"clear_title": True},
    headers=auth,
  )

  assert response.status_code == 200
  db.expire_all()
  current = db.query(models.Chat).filter_by(id=chat.id).first()
  assert current.title == first_message[:80]
  assert current.title_locked is False


def test_handoff_projection_fired_wait_null_blocker_and_manual_barriers():
  from app.chat_handoffs import project_handoff
  none = {"kind": "none", "reason": None}
  project = lambda waits: project_handoff(
    owner_input=False, running=False, waits=waits, helper_count=0, park=none,
  )
  assert project([{"delivery_pending": True, "resume_blocker": None}])["kind"] == "automatic"
  for blocker in ("manual_resume", "resume_failed", "restart"):
    assert project([{"delivery_pending": True, "resume_blocker": blocker}])["kind"] == "recovery"
  assert project([{"delivery_pending": True, "resume_blocker": "owner_input"}])["kind"] == "owner_input"
  assert project_handoff(
    owner_input=True, running=False, waits=[], helper_count=1,
    park={"kind": "automatic", "reason": "memory"},
  )["kind"] == "owner_input"


def test_park_handoff_respects_paid_retry_policy_and_resource_autonomy(chat, db):
  from app.chat import continuation_handoff_for_chat
  parked = make_goal_run(db,
    id="policy-park", chat_id=chat.id, status="parked", provider="codex",
    park_reason="usage_limit", started_at=datetime.now(UTC),
  )
  db.add(parked)
  db.commit()
  assert continuation_handoff_for_chat(db, chat.id) == {
    "kind": "recovery", "reason": "manual_resume",
  }
  chat.auto_resume_on_limit = True
  db.commit()
  assert continuation_handoff_for_chat(db, chat.id)["kind"] == "automatic"
  parked.park_reason = "memory"
  chat.auto_resume_on_limit = False
  db.commit()
  assert continuation_handoff_for_chat(db, chat.id)["kind"] == "automatic"


def test_restart_park_handoff_requires_exact_ready_boot_authorization(chat, db, monkeypatch):
  from app import restart_ledger
  from app.chat import continuation_handoff_for_chat
  chat.auto_resume_on_restart = True
  parked = make_goal_run(db,
    id="restart-auth-park", chat_id=chat.id, status="parked",
    provider="codex", park_reason="restart", started_at=datetime.now(UTC),
  )
  parked.restart_nonce = "planned-boot"
  db.add(parked)
  db.commit()
  monkeypatch.setattr(restart_ledger, "authorized_restart_nonce", lambda: None)
  assert continuation_handoff_for_chat(db, chat.id) == {
    "kind": "recovery", "reason": "restart_manual",
  }
  monkeypatch.setattr(restart_ledger, "authorized_restart_nonce", lambda: "other-boot")
  assert continuation_handoff_for_chat(db, chat.id)["kind"] == "recovery"
  monkeypatch.setattr(restart_ledger, "authorized_restart_nonce", lambda: "planned-boot")
  assert continuation_handoff_for_chat(db, chat.id) == {
    "kind": "automatic", "reason": "restart",
  }


def test_park_handoff_remains_automatic_during_late_edits(chat, db, monkeypatch):
  from app import platform_update
  from app.chat import continuation_handoff_for_chat
  db.add(make_goal_run(db, id="late-edits-park", chat_id=chat.id, status="parked",
    provider="codex", park_reason="memory", started_at=datetime.now(UTC)))
  db.commit()
  monkeypatch.setattr(platform_update, "late_edits_pending", lambda: True)
  assert continuation_handoff_for_chat(db, chat.id) == {
    "kind": "automatic", "reason": "memory",
  }


def test_compact_park_handoff_never_selects_chat_transcript(chat, db):
  from sqlalchemy import event
  from app.chat import continuation_handoff_for_chat
  db.add(make_goal_run(db, id="compact-park", chat_id=chat.id, status="parked",
    provider="codex", park_reason="storage", started_at=datetime.now(UTC)))
  db.commit()
  chat_id = chat.id
  queries = []
  def capture(_conn, _cursor, statement, _parameters, _context, _many):
    queries.append(statement)
  event.listen(db.bind, "before_cursor_execute", capture)
  try:
    assert continuation_handoff_for_chat(db, chat_id)["kind"] == "automatic"
  finally:
    event.remove(db.bind, "before_cursor_execute", capture)
  chat_reads = [query for query in queries if "FROM chats" in query]
  assert chat_reads
  assert all("messages_v1" not in query for query in chat_reads)
  assert not any("FROM chat_messages" in query for query in queries)


def test_detail_carries_when_each_reply_run_ended_without_changing_row_identity(client, auth, db):
  """A row's `ts` is when its turn started; the footer needs when it ended."""
  db.add(create_chat(id="run-ended", title="Ended", messages=[
    {"role": "user", "cid": "ask", "content": "Go", "ts": 1},
    {"role": "assistant", "id": "done-run", "content": "a", "ts": 2},
    {"role": "user", "hidden": True, "steered": True, "content": "note", "ts": 3},
    {"role": "assistant", "id": "done-run:assistant:1", "content": "b", "ts": 4},
    {"role": "assistant", "id": "open-run", "content": "c", "ts": 5},
    {"role": "assistant", "content": "legacy", "ts": 6},
  ]))
  ended = datetime(2026, 11, 14, 9, 30)  # stored naive, in UTC
  db.add(models.ChatRun(id="done-run", chat_id="run-ended", status="completed", ended_at=ended))
  db.add(models.ChatRun(id="open-run", chat_id="run-ended", status="running"))
  db.commit()

  rows = client.get("/api/chats/run-ended?limit=10", headers=auth).json()["messages"]

  ended_ms = round(ended.replace(tzinfo=UTC).timestamp() * 1000)
  assert [row.get("run_ended_ts") for row in rows] == [None, ended_ms, None, ended_ms, None, None]
  assert [row["ts"] for row in rows] == [1, 2, 3, 4, 5, 6], "row identity is untouched"
  stored = transcript_rows.at(db, db.get(models.Chat, "run-ended"), 1)
  assert "run_ended_ts" not in stored, "the field is read-side only"


def test_restart_pause_time_survives_the_resumed_run_updating_its_end(client, auth, db):
  paused = datetime(2026, 11, 14, 9, 30)
  resumed = paused + timedelta(minutes=3)
  error = {"type": "error", "resumable": True, "pause": {"kind": "restart"}}
  db.add(create_chat(id="parked-chat", messages=[
    {"role": "assistant", "id": "parked-run", "blocks": [{"type": "text", "content": "Working."}], "ts": 1},
    {"role": "assistant", "id": "parked-run:assistant:1", "blocks": [error], "ts": 2},
  ]))
  run = models.ChatRun(
    id="parked-run", chat_id="parked-chat", status="parked",
    park_reason="restart", ended_at=paused,
  )
  db.add(run)
  db.commit()
  run.status = "completed"
  run.ended_at = resumed
  db.commit()
  response = client.get("/api/chats/parked-chat", headers=auth)
  assert response.status_code == 200
  first, second = response.json()["messages"]
  assert "restart_paused_ts" not in first
  assert second["restart_paused_ts"] == round(paused.replace(tzinfo=UTC).timestamp() * 1000)
  assert second["run_ended_ts"] == round(resumed.replace(tzinfo=UTC).timestamp() * 1000)


def test_a_restart_park_found_at_startup_reports_when_it_was_recorded(client, auth, db):
  error = {"type": "error", "resumable": True, "pause": {"kind": "restart"}}
  db.add(create_chat(id="startup-parked", messages=[
    {"role": "assistant", "id": "startup-run", "blocks": [error], "ts": 1},
  ]))
  # Startup recovery parks a restart run without recording an end.
  db.add(models.ChatRun(
    id="startup-run", chat_id="startup-parked", status="parked", park_reason="restart",
  ))
  db.commit()
  recorded = db.query(models.ChatRunUpdate.observed_at).filter_by(chat_run_id="startup-run").scalar()
  [row] = client.get("/api/chats/startup-parked", headers=auth).json()["messages"]
  assert row["restart_paused_ts"] == round(recorded.replace(tzinfo=UTC).timestamp() * 1000)


def test_detail_end_times_skip_runs_closed_by_recovery_and_follow_branches(client, auth, db):
  """A run closed by startup recovery records the recovery, not the reply's
  end, so it has none. A branch's copied replies keep their source's runs."""
  ended = datetime(2026, 11, 14, 9, 30)
  db.add(create_chat(id="branch-source", title="Source", messages=[
    {"role": "user", "cid": "ask", "content": "Go", "ts": 1},
    {"role": "assistant", "id": "source-run", "content": "a", "ts": 2},
    {"role": "user", "cid": "again", "content": "Again", "ts": 3},
    {"role": "assistant", "id": "recovered-run", "content": "b", "ts": 4},
  ]))
  db.add(create_chat(id="branch-copy", title="Branch", messages=[
    {"role": "user", "cid": "ask", "content": "Go", "ts": 1},
    {"role": "assistant", "id": "source-run", "content": "a", "ts": 2},
  ], branch_origin={"chat_id": "branch-source", "title": "Source", "through_count": 2}))
  db.add(models.ChatRun(id="source-run", chat_id="branch-source", status="completed", ended_at=ended))
  db.add(models.ChatRun(id="recovered-run", chat_id="branch-source", status="interrupted",
                        end_reason="server_restart", ended_at=ended + timedelta(hours=3)))
  db.commit()

  source = client.get("/api/chats/branch-source?limit=10", headers=auth).json()["messages"]
  branch = client.get("/api/chats/branch-copy?limit=10", headers=auth).json()["messages"]

  ended_ms = round(ended.replace(tzinfo=UTC).timestamp() * 1000)
  assert [row.get("run_ended_ts") for row in source] == [None, ended_ms, None, None]
  assert [row.get("run_ended_ts") for row in branch] == [None, ended_ms]
