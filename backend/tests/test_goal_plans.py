"""Durable Goal-plan validation, ordering, progress, and route contracts."""
from app import transcript_rows
from app.chat_writer import create_chat

from tests.goal_fixtures import goal_run as make_goal_run

import asyncio
import hashlib
import json
from datetime import UTC, datetime, timedelta

import pytest

from app import auth as auth_mod, goals, models
from app import broadcast as broadcast_mod
from app.runner_registry import RunnerKind, registry


def _active_goal(client, owner_token, db):
  auth = {"Authorization": f"Bearer {owner_token}"}
  response = client.post("/api/chats", json={"title": "Planned goal"}, headers=auth)
  assert response.status_code == 200, response.text
  chat_id = response.json()["id"]
  db.add(make_goal_run(db,
    id="goal-root",
    root_run_id="goal-root",
    chat_id=chat_id,
    status="running",
    provider="codex",
    goal_objective="Ship the release",
    goal_id="goal-1",
  ))
  db.commit()
  return auth, chat_id


def _agent_run_auth(db, chat_id, run_id):
  owner = db.query(models.Owner).first()
  token = auth_mod.create_agent_token(
    chat_id,
    owner.username,
    owner.token_epoch,
    run_id=run_id,
    expires_delta=timedelta(minutes=5),
  )
  return {"Authorization": f"Bearer {token}"}


def _update(client, db, chat_id, body, run_id="goal-root"):
  """Drive the single agent-facing Goal operation with an agent-run token."""
  return client.post(
    f"/api/chats/{chat_id}/goal/update", json=body,
    headers=_agent_run_auth(db, chat_id, run_id),
  )


def test_a_goal_update_is_saved_off_the_event_loop(client, owner_token, db, monkeypatch):
  """Its first write waits up to 5 seconds for another writer. On the event
  loop that froze every open page, and then the update failed."""
  _auth, chat_id = _active_goal(client, owner_token, db)
  saved = []
  real_update = goals.update_goal_record

  def update(*args, **kwargs):
    try:
      asyncio.get_running_loop()
      saved.append("on the loop")
    except RuntimeError:
      saved.append("in a worker")
    return real_update(*args, **kwargs)

  monkeypatch.setattr(goals, "update_goal_record", update)

  response = _update(client, db, chat_id, {"next_action": "Write the report"})

  assert response.status_code == 200, response.text
  assert saved == ["in a worker"]


def test_terminal_goal_history_projects_onto_final_assistant_message(
  client, owner_token, db,
):
  auth = {"Authorization": f"Bearer {owner_token}"}
  base = datetime(2026, 8, 23, 12, 0, tzinfo=UTC)
  created = client.post(
    "/api/chats",
    json={
      "title": "Goal history",
      "messages": [
        {"role": "user", "content": "start", "ts": 1_787_486_400_000},
        {"role": "assistant", "content": "first leg", "ts": 1_787_486_401_000},
        {"role": "user", "content": "continue", "ts": 1_787_486_410_000},
        {"role": "assistant", "content": "finished", "ts": 1_787_486_411_000},
      ],
    },
    headers=auth,
  )
  chat_id = created.json()["id"]
  db.add_all([
    make_goal_run(db,
      id="history-root", root_run_id="history-root", chat_id=chat_id,
      status="completed", provider="codex", goal_objective="Ship safely",
      goal_id="history-goal", started_at=base,
      ended_at=base + timedelta(seconds=5),
      goal_plan_json={
        "version": 1,
        "updated_at": base.isoformat(),
        "tasks": [{
          "id": "ship", "title": "Ship safely", "status": "completed",
          "depends_on": [],
        }],
      },
      goal_plan_revision=1,
    ),
    make_goal_run(db,
      id="history-resume", root_run_id="history-root", chat_id=chat_id,
      status="completed", provider="codex", goal_objective="Ship safely",
      goal_id="history-goal", started_at=base + timedelta(seconds=10),
      ended_at=base + timedelta(seconds=15),
    ),
  ])
  db.commit()

  response = client.get(f"/api/chats/{chat_id}?limit=20", headers=auth)
  assert response.status_code == 200, response.text
  messages = response.json()["messages"]
  assert "goal_summaries" not in messages[1]
  summary = messages[3]["goal_summaries"][0]
  assert summary["id"] == "history-goal"
  assert summary["objective"] == "Ship safely"
  assert summary["status"] == "completed"
  assert summary["duration_seconds"] == 15
  assert summary["plan"]["summary"] == {
    "completed": 1,
    "total": 1,
    "running": [],
    "ready": [],
    "can_complete": True,
    "completion_blockers": [],
  }


@pytest.mark.parametrize("compact", [False, True])
@pytest.mark.parametrize("summarized", [False, True])
@pytest.mark.parametrize("complete", [True, "Verified exact result"])
@pytest.mark.parametrize("migrated", [False, True])
def test_completed_card_stays_at_successful_completion_not_later_segment(
  client, owner_token, db, compact, summarized, complete, migrated,
):
  auth = {"Authorization": f"Bearer {owner_token}"}
  base = datetime(2026, 8, 23, 12, 0, tzinfo=UTC)
  completion = {
    "type": "tool", "tool": "mobius_control:update_goal",
    "input": f"complete={complete}" if summarized else json.dumps({"complete": complete}),
    "output": "Goal completed, revision 2: 1/1 tasks complete.",
    "status": "done", "output_exit_code": 0, "tool_use_id": "complete-call",
  }
  blocks = [
    {"type": "text", "content": "Before completion"},
    {**completion, "tool_use_id": "refused-call", "output_exit_code": 1},
    {"type": "tool", "tool": "Bash", "status": "done", "tool_use_id": "verify"},
    completion,
    {"type": "tool", "tool": "Bash", "status": "done", "tool_use_id": "after-1"},
    {"type": "tool", "tool": "Bash", "status": "done", "tool_use_id": "after-2"},
    {"type": "text", "content": "Later prose"},
  ]
  messages = [
    {"role": "assistant", "id": "anchor-run", "blocks": blocks,
     "ts": int((base + timedelta(seconds=60)).timestamp() * 1000)},
    {"role": "user", "content": "follow-up"},
    {"role": "assistant", "id": "anchor-run:assistant:1", "content": "Later segment"},
  ]
  chat_id = client.post("/api/chats", json={"title": "Completion anchor", "messages": messages}, headers=auth).json()["id"]
  db.add(make_goal_run(db,
    id="anchor-run", root_run_id="anchor-run", chat_id=chat_id,
    status="completed", provider="codex", goal_objective="Ship safely",
    goal_id="anchor-goal", started_at=base, ended_at=base + timedelta(seconds=5),
  ))
  db.flush()
  goal = db.get(models.ChatGoal, "anchor-goal")
  goal.status = "completed"
  goal.result = complete if isinstance(complete, str) else None
  if migrated:
    goal.completion_run_id = "anchor-run"  # 0086 backfill has no outcome position.
  db.commit()

  payload = client.get(f"/api/chats/{chat_id}?limit=20&compact={str(compact).lower()}", headers=auth).json()
  returned = payload["messages"]
  projected = returned[0]["blocks"]
  card_index = next(i for i, b in enumerate(projected) if b["type"] == "goal_history")
  card = projected[card_index]
  assert card["summary"]["completion_tool_use_id"] == "complete-call"
  assert projected[card_index + 1].get("tool_use_id") == "after-1" or projected[card_index + 1].get("type") == "activity"
  assert projected[card_index - 1].get("tool_use_id") == "complete-call" or projected[card_index - 1].get("end") == 4
  if compact:
    after = projected[card_index + 1]
    assert (after["start"], after["end"]) == (4, 6), "lazy details keep stored ordinals"
  assert "goal_summaries" not in returned[0]
  assert "goal_summaries" not in returned[2]
  latest_page = client.get(f"/api/chats/{chat_id}?limit=1", headers=auth).json()["messages"]
  assert "goal_summaries" not in latest_page[0]
  db.refresh(db.get(models.Chat, chat_id))
  saved = list(transcript_rows.history(db.get(models.Chat, chat_id)))[0]["blocks"]
  assert saved == blocks, "placement is a projection, never a transcript rewrite"


def test_terminal_goal_history_uses_run_identity_despite_timestamp_skew(
  client, owner_token, db,
):
  auth = {"Authorization": f"Bearer {owner_token}"}
  base = datetime(2026, 8, 23, 12, 0, tzinfo=UTC)
  created = client.post(
    "/api/chats",
    json={"title": "Skewed goal history", "messages": [
      {"role": "user", "content": "start", "ts": 1_787_486_400_000},
      {"role": "assistant", "id": "skew-root", "content": "finished",
       "ts": 1_787_486_461_000},
    ]}, headers=auth,
  )
  chat_id = created.json()["id"]
  db.add(make_goal_run(db,
    id="skew-root", root_run_id="skew-root", chat_id=chat_id,
    status="completed", provider="codex", goal_objective="Ship safely",
    goal_id="skew-goal", started_at=base, ended_at=base + timedelta(seconds=5),
    goal_plan_json={"version": 1, "updated_at": base.isoformat(), "tasks": [{
      "id": "ship", "title": "Ship safely", "status": "completed",
      "depends_on": [],
    }]}, goal_plan_revision=1,
  ))
  db.commit()

  payload = client.get(
    f"/api/chats/{chat_id}?limit=20", headers=auth,
  ).json()
  messages = payload["messages"]
  assert messages[1]["goal_summaries"][0]["id"] == "skew-goal"


@pytest.mark.parametrize(
  "assistant_suffixes", [["", ":assistant:1", ":assistant:2"], [":assistant:1"]],
)
def test_terminal_goal_history_uses_final_steered_segment(
  client, owner_token, db, assistant_suffixes,
):
  auth = {"Authorization": f"Bearer {owner_token}"}
  base = datetime(2026, 8, 23, 12, 15, tzinfo=UTC)
  run_id = "steered-root"
  messages = [{"role": "user", "content": "start", "ts": 1_787_487_300_000}]
  for index, suffix in enumerate(assistant_suffixes):
    if index:
      messages.append({"role": "user", "content": f"steer {index}",
                       "ts": 1_787_487_310_000 + index})
    messages.append({"role": "assistant", "id": f"{run_id}{suffix}",
                     "content": f"segment {index}",
                     "ts": 1_787_487_400_000 + index})
  chat_id = client.post(
    "/api/chats", json={"title": "Steered", "messages": messages}, headers=auth,
  ).json()["id"]
  db.add(make_goal_run(db,
    id=run_id, root_run_id=run_id, chat_id=chat_id,
    status="completed", provider="codex", goal_objective="Ship safely",
    goal_id="steered-goal", started_at=base, ended_at=base + timedelta(seconds=5),
    goal_plan_json={"version": 1, "updated_at": base.isoformat(), "tasks": [{
      "id": "ship", "title": "Ship safely", "status": "completed",
      "depends_on": [],
    }]}, goal_plan_revision=1,
  ))
  db.commit()

  returned = client.get(
    f"/api/chats/{chat_id}?limit=20", headers=auth,
  ).json()["messages"]
  assistant_indexes = [
    i for i, message in enumerate(returned)
    if message.get("role") == "assistant"
  ]
  assert all("goal_summaries" not in returned[i] for i in assistant_indexes[:-1])
  assert returned[assistant_indexes[-1]]["goal_summaries"][0]["id"] == "steered-goal"


def test_legacy_goal_history_fallback_ignores_other_goal_ids(
  client, owner_token, db,
):
  auth = {"Authorization": f"Bearer {owner_token}"}
  base = datetime(2026, 8, 23, 12, 30, tzinfo=UTC)
  chat_id = client.post(
    "/api/chats", json={"title": "Mixed legacy history", "messages": [
      {"role": "user", "content": "start", "ts": 1_787_488_200_000},
      {"role": "assistant", "content": "legacy finished", "ts": 1_787_488_201_000},
      {
        "role": "assistant", "id": "other-run", "content": "later",
        "ts": 1_787_488_300_000,
      },
    ]}, headers=auth,
  ).json()["id"]
  db.add(make_goal_run(db,
    id="legacy-root", root_run_id="legacy-root", chat_id=chat_id,
    status="completed", provider="codex", goal_objective="Ship safely",
    goal_id="legacy-goal", started_at=base, ended_at=base + timedelta(seconds=5),
    goal_plan_json={"version": 1, "updated_at": base.isoformat(), "tasks": [{
      "id": "ship", "title": "Ship safely", "status": "completed",
      "depends_on": [],
    }]}, goal_plan_revision=1,
  ))
  db.commit()

  payload = client.get(
    f"/api/chats/{chat_id}?limit=20", headers=auth,
  ).json()
  messages = payload["messages"]
  assert messages[1]["goal_summaries"][0]["id"] == "legacy-goal"
  assert "goal_summaries" not in messages[2]

def test_terminal_goal_history_respects_message_pagination_and_clear(
  client, owner_token, db,
):
  auth = {"Authorization": f"Bearer {owner_token}"}
  base = datetime(2026, 8, 23, 13, 0, tzinfo=UTC)
  created = client.post(
    "/api/chats",
    json={
      "title": "Paginated goal history",
      "messages": [
        {"role": "user", "content": "older", "ts": 1_787_490_000_000},
        {"role": "assistant", "content": "done", "ts": 1_787_490_001_000},
        {"role": "user", "content": "newer", "ts": 1_787_490_010_000},
      ],
    },
    headers=auth,
  )
  chat_id = created.json()["id"]
  chat = db.query(models.Chat).filter(models.Chat.id == chat_id).one()
  chat.dismissed_goal_id = "old-goal"
  db.add(make_goal_run(db,
    id="old-goal-run", root_run_id="old-goal-run", chat_id=chat_id,
    status="completed", provider="claude", goal_objective="Old Goal",
    goal_id="old-goal", started_at=base,
    ended_at=base + timedelta(seconds=3),
  ))
  db.commit()

  db.get(models.ChatGoal, "old-goal").status = "completed"
  db.commit()
  latest = client.get(f"/api/chats/{chat_id}?limit=1", headers=auth).json()
  assert latest["offset"] == 2
  assert "goal_summaries" not in latest["messages"][0]
  older = client.get(
    f"/api/chats/{chat_id}?limit=2&before=2", headers=auth,
  ).json()
  assert older["messages"][1]["goal_summaries"][0]["id"] == "old-goal"


def test_current_turn_promotes_atomically_without_a_goal_message(
  client, owner_token, db,
):
  owner_auth = {"Authorization": f"Bearer {owner_token}"}
  created = client.post("/api/chats", json={"title": "Ordinary"}, headers=owner_auth)
  chat_id = created.json()["id"]
  db.add(make_goal_run(db,
    id="ordinary-run",
    root_run_id="ordinary-run",
    chat_id=chat_id,
    status="running",
    provider="codex",
  ))
  db.commit()
  agent_auth = _agent_run_auth(db, chat_id, "ordinary-run")

  broadcast = broadcast_mod.create_broadcast(chat_id)
  try:
    promoted = client.post(
      f"/api/chats/{chat_id}/goal",
      json={"objective": "Repair every defect and verify the suite"},
      headers=agent_auth,
    )
    assert promoted.status_code == 200, promoted.text
    assert promoted.json()["state"] == "promoted"
    assert promoted.json()["goal_id"]
    assert promoted.json()["root_run_id"] == "ordinary-run"
    assert promoted.json()["run_id"] == "ordinary-run"
    assert [event["type"] for event in broadcast.event_log] == ["goal_activated"]
    db.expire_all()
    run = db.query(models.ChatRun).filter(models.ChatRun.id == "ordinary-run").one()
    assert run.goal_objective == "Repair every defect and verify the suite"
    assert run.goal_id == promoted.json()["goal_id"]
    chat = db.query(models.Chat).filter(models.Chat.id == chat_id).one()
    assert all(
      "/goal" not in str(message.get("content", ""))
      for message in list(transcript_rows.history(chat))
    )

    retry = client.post(
      f"/api/chats/{chat_id}/goal",
      json={"objective": "Repair every defect and verify the suite"},
      headers=agent_auth,
    )
    assert retry.status_code == 200
    assert retry.json()["state"] == "active"
    db.expire_all()
    assert (
      db.query(models.ChatRun)
      .filter(models.ChatRun.id == "ordinary-run")
      .one()
      .goal_id
      == promoted.json()["goal_id"]
    )
    assert [event["type"] for event in broadcast.event_log] == ["goal_activated"]
    conflict = client.post(
      f"/api/chats/{chat_id}/goal",
      json={"objective": "Do something else"},
      headers=agent_auth,
    )
    assert conflict.status_code == 409

    plan = client.post(
      f"/api/chats/{chat_id}/goal/update",
      json={"tasks": [{"id": "repair", "title": "Repair every defect"}]},
      headers=agent_auth,
    )
    assert plan.status_code == 200, plan.text
    assert (
      plan.json()["plan"]["objective"]
      == "Repair every defect and verify the suite"
    )
  finally:
    broadcast_mod.remove_broadcast(chat_id)


def test_resuming_goal_publishes_activation_only_for_attachment_transition(
  client, owner_token, db,
):
  owner_auth = {"Authorization": f"Bearer {owner_token}"}
  chat_id = client.post(
    "/api/chats", json={"title": "Active goal"}, headers=owner_auth,
  ).json()["id"]
  now = datetime.now(UTC).replace(tzinfo=None)
  db.add_all([
    make_goal_run(db,
      id="previous-goal-run", root_run_id="previous-goal-run", chat_id=chat_id,
      status="failed", provider="codex", goal_objective="Finish the work",
      goal_id="active-goal", started_at=now - timedelta(minutes=1),
    ),
    make_goal_run(db,
      id="active-run", root_run_id="active-run", chat_id=chat_id,
      status="running", provider="codex", started_at=now,
    ),
  ])
  db.commit()

  broadcast = broadcast_mod.create_broadcast(chat_id)
  try:
    # A write attaches this ordinary turn to the presented Goal, publishing the
    # activation exactly once for that transition.
    attached = _update(
      client, db, chat_id,
      {"tasks": [{"id": "finish", "title": "Finish the work"}]},
      run_id="active-run",
    )
    assert attached.status_code == 200, attached.text
    assert attached.json()["goal"]["id"] == "active-goal"
    assert len([event for event in broadcast.event_log if event["type"] == "goal_activated"]) == 1

    already_active = _update(
      client, db, chat_id,
      {"tasks": [{"id": "finish", "status": "running"}]},
      run_id="active-run",
    )
    assert already_active.status_code == 200, already_active.text
    assert len([event for event in broadcast.event_log if event["type"] == "goal_activated"]) == 1
  finally:
    broadcast_mod.remove_broadcast(chat_id)


def test_goal_promotion_rejects_browser_wrong_chat_and_terminal_run_tokens(
  client, owner_token, db,
):
  owner_auth = {"Authorization": f"Bearer {owner_token}"}
  first = client.post("/api/chats", json={"title": "First"}, headers=owner_auth).json()
  second = client.post("/api/chats", json={"title": "Second"}, headers=owner_auth).json()
  db.add_all([
    make_goal_run(db,
      id="live-run", root_run_id="live-run", chat_id=first["id"],
      status="running", provider="claude",
    ),
    make_goal_run(db,
      id="settled-run", root_run_id="settled-run", chat_id=first["id"],
      status="completed", provider="claude",
    ),
  ])
  db.commit()
  agent_auth = _agent_run_auth(db, first["id"], "live-run")
  settled_auth = _agent_run_auth(db, first["id"], "settled-run")

  browser = client.post(
    f"/api/chats/{first['id']}/goal",
    json={"objective": "Not allowed"}, headers=owner_auth,
  )
  assert browser.status_code == 403
  wrong_chat = client.post(
    f"/api/chats/{second['id']}/goal",
    json={"objective": "Not allowed"}, headers=agent_auth,
  )
  assert wrong_chat.status_code == 403
  terminal = client.post(
    f"/api/chats/{first['id']}/goal",
    json={"objective": "Too late"}, headers=settled_auth,
  )
  assert terminal.status_code == 401
  assert "no longer active" in terminal.json()["detail"]


def test_confirmed_goal_clear_is_exact_and_preserves_real_pending_work(
  client, owner_token, db,
):
  auth = {"Authorization": f"Bearer {owner_token}"}
  chat_id = client.post(
    "/api/chats", json={"title": "Clear directly"}, headers=auth,
  ).json()["id"]
  chat = db.query(models.Chat).filter(models.Chat.id == chat_id).one()
  chat.pending_messages = [{
    "role": "user", "content": "keep this follow-up", "ts": 2,
    "cid": "real-follow-up",
  }]
  db.add(make_goal_run(db,
    id="clear-goal-run", root_run_id="clear-goal-run", chat_id=chat_id,
    status="running", provider="claude", goal_objective="Clear safely",
    goal_id="clear-goal-id",
  ))
  db.commit()

  stale = client.request(
    "DELETE", f"/api/chats/{chat_id}/goal",
    json={"goal_id": "stale-goal-id"}, headers=auth,
  )
  assert stale.status_code == 409, stale.text
  db.expire_all()
  chat = db.query(models.Chat).filter(models.Chat.id == chat_id).one()
  run = db.query(models.ChatRun).filter(
    models.ChatRun.id == "clear-goal-run",
  ).one()
  assert chat.dismissed_goal_id is None
  assert [row["cid"] for row in chat.pending_messages] == ["real-follow-up"]
  assert run.status == "running"

  cleared = client.request(
    "DELETE", f"/api/chats/{chat_id}/goal",
    json={"goal_id": "clear-goal-id"}, headers=auth,
  )
  assert cleared.status_code == 200, cleared.text
  assert cleared.json() == {"cleared": True, "goal": None}
  db.expire_all()
  chat = db.query(models.Chat).filter(models.Chat.id == chat_id).one()
  run = db.query(models.ChatRun).filter(
    models.ChatRun.id == "clear-goal-run",
  ).one()
  assert chat.dismissed_goal_id == "clear-goal-id"
  assert [row["cid"] for row in chat.pending_messages] == ["real-follow-up"]
  assert run.status == "stopped"


def test_completed_plan_clear_dismisses_without_interrupting_final_response(
  client, owner_token, db,
):
  class FinishingGoal:
    chat_id = ""
    kind = RunnerKind.CODEX_SDK

    def __init__(self, chat_id):
      self.chat_id = chat_id
      self.clear_calls = 0

    async def clear_goal(self):
      self.clear_calls += 1

  auth = {"Authorization": f"Bearer {owner_token}"}
  chat_id = client.post(
    "/api/chats", json={"title": "Finishing goal"}, headers=auth,
  ).json()["id"]
  run = make_goal_run(db,
    id="finishing-goal-run", root_run_id="finishing-goal-run",
    chat_id=chat_id, status="running", provider="codex",
    goal_objective="Finish without interruption", goal_id="finishing-goal-id",
    goal_plan_json={
      "version": 1,
      "tasks": [{
        "id": "finish", "title": "Finish the work", "status": "completed",
        "depends_on": [],
      }],
    },
    goal_plan_revision=1,
  )
  db.add(run)
  db.commit()
  handle = FinishingGoal(chat_id)
  registry.register(handle)

  try:
    cleared = client.request(
      "DELETE", f"/api/chats/{chat_id}/goal",
      json={"goal_id": "finishing-goal-id"}, headers=auth,
    )
  finally:
    registry.unregister(chat_id, handle.kind)

  assert cleared.status_code == 200, cleared.text
  assert cleared.json() == {"cleared": True, "goal": None}
  assert handle.clear_calls == 0
  db.expire_all()
  chat = db.query(models.Chat).filter(models.Chat.id == chat_id).one()
  persisted_run = db.query(models.ChatRun).filter(
    models.ChatRun.id == "finishing-goal-run",
  ).one()
  assert chat.dismissed_goal_id == "finishing-goal-id"
  assert persisted_run.status == "running"
  assert persisted_run.ended_at is None


def test_idle_goal_lifecycle_is_stable_while_exact_handoffs_are_projected(db, chat):
  """A handoff describes the next move without rewriting Goal lifecycle."""
  from app.chat_waits import declare_wait
  from app.goal_plans import presented_goal

  goal_run = make_goal_run(db,
    id="idle-goal-run", root_run_id="idle-goal-run", chat_id=chat.id,
    status="completed", provider="codex", goal_objective="Ship it",
    goal_id="idle-goal-id", started_at=datetime.now(UTC),
  )
  db.add(goal_run)
  db.commit()
  expected = {
    "id": "idle-goal-id", "revision": 0, "objective": "Ship it", "status": "paused",
    "resumable": True,
    "handoff": {"kind": "none", "reason": None},
    "plan": None,
  }
  assert presented_goal(db, chat.id) == expected

  chat.pending_question_id = "any-card"
  declare_wait(
    db, chat_id=chat.id, description="goal wait", kind="timer",
    delay_secs=60, created_by_run_id=goal_run.id,
  )
  db.commit()
  assert presented_goal(db, chat.id) == {
    **expected, "handoff": {"kind": "owner_input", "reason": "saved_card"},
  }


def test_retained_goal_does_not_inherit_unrelated_question_wait_or_park(db, chat):
  from app.chat_waits import declare_wait
  from app.goal_plans import presented_goal
  base = datetime.now(UTC)
  db.add(make_goal_run(db, id="retained-source", chat_id=chat.id,
    goal_id="retained", goal_objective="Original outcome", status="completed",
    provider="codex", started_at=base))
  db.add(make_goal_run(db, id="unrelated-source", chat_id=chat.id,
    status="completed", provider="codex", started_at=base + timedelta(seconds=1)))
  chat.pending_question_id = "unrelated-card"
  db.commit()
  declare_wait(db, chat_id=chat.id, created_by_run_id="unrelated-source",
    description="Unrelated work", kind="timer", delay_secs=60)
  assert presented_goal(db, chat.id)["handoff"] == {"kind": "none", "reason": None}
  source = db.get(models.ChatRun, "unrelated-source")
  source.status, source.park_reason = "parked", "memory"
  db.commit()
  assert presented_goal(db, chat.id)["handoff"]["kind"] == "none"
  goal = db.get(models.ChatGoal, "retained")
  goal.status = "stopped"
  db.commit()
  held = presented_goal(db, chat.id)
  assert held["pause_reason"] == "unknown"
  assert held["handoff"] == {"kind": "recovery", "reason": "unknown_stop"}


def test_exact_goal_wait_does_not_borrow_an_unrelated_question_action(db, chat):
  from app.chat_waits import declare_wait
  from app.goal_plans import presented_goal
  base = datetime.now(UTC)
  db.add(make_goal_run(db, id="original-source", chat_id=chat.id, goal_id="original",
    goal_objective="Original outcome", status="completed", provider="codex", started_at=base))
  db.add(make_goal_run(db, id="other-source", chat_id=chat.id,
    status="completed", provider="codex", started_at=base + timedelta(seconds=1)))
  db.commit()
  wait = declare_wait(db, chat_id=chat.id, created_by_run_id="original-source",
    description="Original work", kind="timer", delay_secs=60)
  assert presented_goal(db, chat.id)["handoff"]["kind"] == "automatic"
  wait.status = "met"
  chat.pending_question_id = "other-card"
  db.commit()
  assert presented_goal(db, chat.id)["handoff"] == {"kind": "blocked", "reason": "other_work"}


def test_legacy_queued_goal_clear_is_retired_without_opening_a_turn(db, chat):
  from app.chat_writer import PromotePending, get_writer

  chat.pending_messages = [{
    "role": "user", "content": "/goal clear", "ts": 1,
    "cid": "legacy-goal-clear",
  }]
  db.commit()

  result = get_writer().submit(PromotePending(
    chat_id=chat.id, run_token="must-not-open",
  )).result(timeout=5)

  assert result["promoted"] is None
  db.expire_all()
  assert db.query(models.Chat).filter(
    models.Chat.id == chat.id,
  ).one().pending_messages == []
  assert db.query(models.ChatRun).filter(
    models.ChatRun.id == "must-not-open",
  ).first() is None


def test_goal_promotion_rejects_delegation_and_app_scope_tokens(
  client, owner_token, db,
):
  owner_auth = {"Authorization": f"Bearer {owner_token}"}
  chat_id = client.post(
    "/api/chats", json={"title": "Scoped"}, headers=owner_auth,
  ).json()["id"]
  db.add(make_goal_run(db,
    id="scoped-run", root_run_id="scoped-run", chat_id=chat_id,
    status="running", provider="codex",
  ))
  app = models.App(
    name="Delegate", description="", slug="goal-scope-app",
    source_dir="/tmp/mobius-tests/goal-scope-app",
    jsx_source="export default () => null", token_nonce="scope-nonce",
  )
  db.add(app)
  db.commit()
  db.refresh(app)

  owner = db.query(models.Owner).first()
  # (a) A real delegated execution bearer deliberately remains owner-scoped so
  # ordinary tools are inherited. Its delegation claim is therefore the
  # parent-only boundary Goal promotion must enforce explicitly.
  from app.delegations import RunPolicy, delegation_execution_token

  parent = create_chat(
    id="goal-scope-parent", title="Parent", messages=[],
    pending_messages=[], provider="codex",
  )
  delegation_id = "goal-scope-delegation"
  db.add(parent)
  db.add(models.Delegation(
    id=delegation_id, app_id=app.id, parent_chat_id=parent.id,
    parent_root_run_id=parent.id, task_key="goal-boundary",
    child_chat_id=chat_id, provider="codex", model=None, effort=None,
    scope="write", cwd="/data/platform",
    prompt_sha256=hashlib.sha256(b"check goal boundary").hexdigest(),
  ))
  db.commit()
  delegated_token = delegation_execution_token(db, RunPolicy(
    delegation_id=delegation_id, app_id=app.id, provider="codex",
    model=None, effort=None, cwd="/data/platform",
  ), run_id="scoped-run")
  delegation_auth = {
    "Authorization": "Bearer " + auth_mod.create_delegation_token(
      "delegation-scope", app.id, chat_id, owner.username, owner.token_epoch,
    )
  }
  delegated = client.post(
    f"/api/chats/{chat_id}/goal",
    json={"objective": "Delegated cannot promote"}, headers=delegation_auth,
  )
  assert delegated.status_code in (401, 403), delegated.text

  # (b) A write-scope app token (app_id set) is likewise rejected: it is not
  # the current owner agent run.
  app_auth = {
    "Authorization": "Bearer " + auth_mod.create_app_token(
      app.id, owner.username, owner.token_epoch, "scope-nonce",
    )
  }
  app_scoped = client.post(
    f"/api/chats/{chat_id}/goal",
    json={"objective": "App cannot promote"}, headers=app_auth,
  )
  assert app_scoped.status_code in (401, 403), app_scoped.text


def test_delegated_execution_bearer_cannot_mutate_or_clear_any_goal(
  client, owner_token, db,
):
  owner_auth = {"Authorization": f"Bearer {owner_token}"}
  child_id = client.post(
    "/api/chats", json={"title": "Delegated child"}, headers=owner_auth,
  ).json()["id"]
  parent_id = client.post(
    "/api/chats", json={"title": "Delegation parent"}, headers=owner_auth,
  ).json()["id"]
  foreign_id = client.post(
    "/api/chats", json={"title": "Unrelated chat"}, headers=owner_auth,
  ).json()["id"]
  app = models.App(
    name="Goal boundary", description="", slug="goal-boundary-app",
    source_dir="/tmp/mobius-tests/goal-boundary-app",
    jsx_source="export default () => null", token_nonce="goal-boundary-nonce",
  )
  db.add(app)
  db.flush()
  delegation_id = "goal-mutation-delegation"
  db.add(models.Delegation(
    id=delegation_id, app_id=app.id, parent_chat_id=parent_id,
    parent_root_run_id=parent_id, task_key="goal-mutation-boundary",
    child_chat_id=child_id, provider="codex", model=None, effort=None,
    scope="write", cwd="/data/platform",
    prompt_sha256=hashlib.sha256(b"check every goal route").hexdigest(),
  ))
  db.add(make_goal_run(db,
    id="goal-mutation-run", root_run_id="goal-mutation-run",
    chat_id=child_id, status="running", provider="codex",
  ))
  db.add(make_goal_run(db,
    id="parent-goal-run", root_run_id="parent-goal-run",
    chat_id=parent_id, status="running", provider="claude",
    goal_objective="Owner Goal", goal_id="owner-goal-id",
    goal_plan_json={
      "revision": 4,
      "tasks": [{"id": "ship", "title": "Ship", "status": "running"}],
    },
  ))
  db.commit()

  from app.delegations import RunPolicy, delegation_execution_token

  token = delegation_execution_token(db, RunPolicy(
    delegation_id=delegation_id, app_id=app.id, provider="codex",
    model=None, effort=None, cwd="/data/platform",
  ), run_id="goal-mutation-run")
  auth = {"Authorization": f"Bearer {token}"}

  for target_id in (child_id, parent_id, foreign_id):
    promoted = client.post(
      f"/api/chats/{target_id}/goal",
      json={"objective": "Delegated Goal"}, headers=auth,
    )
    updated = client.post(
      f"/api/chats/{target_id}/goal/update",
      json={"tasks": [{"id": "ship", "title": "Ship"}]}, headers=auth,
    )
    cleared = client.request(
      "DELETE", f"/api/chats/{target_id}/goal",
      json={"goal_id": "delegated-goal"}, headers=auth,
    )

    assert promoted.status_code == 403, promoted.text
    assert updated.status_code == 403, updated.text
    assert cleared.status_code == 403, cleared.text

  db.expire_all()
  parent_goal = db.get(models.ChatRun, "parent-goal-run")
  assert parent_goal.status == "running"
  assert parent_goal.goal_id == "owner-goal-id"
  assert db.get(models.ChatGoal, "owner-goal-id").plan_json["revision"] == 4


def test_promote_run_to_goal_rejects_a_terminal_run(client, owner_token, db):
  from app import chat_writer

  owner_auth = {"Authorization": f"Bearer {owner_token}"}
  chat_id = client.post(
    "/api/chats", json={"title": "Terminal"}, headers=owner_auth,
  ).json()["id"]
  db.add(make_goal_run(db,
    id="done-run", root_run_id="done-run", chat_id=chat_id,
    status="completed", provider="codex",
  ))
  db.commit()

  result = chat_writer.get_writer()._promote_run_to_goal(
    db,
    chat_writer.PromoteRunToGoal(
      chat_id=chat_id, run_token="done-run", objective="Too late",
    ),
  )
  assert isinstance(result, chat_writer.GoalPromotionRejected)
  assert result.reason == "run_not_active"


def test_promote_run_to_goal_rejects_a_superseded_run(client, owner_token, db):
  from app import chat_writer

  owner_auth = {"Authorization": f"Bearer {owner_token}"}
  chat_id = client.post(
    "/api/chats", json={"title": "Superseded"}, headers=owner_auth,
  ).json()["id"]
  now = datetime.now(UTC).replace(tzinfo=None)
  db.add_all([
    make_goal_run(db,
      id="prior-run", root_run_id="prior-run", chat_id=chat_id,
      status="running", provider="codex",
      started_at=now - timedelta(minutes=1),
    ),
    make_goal_run(db,
      id="newer-run", root_run_id="newer-run", chat_id=chat_id,
      status="running", provider="codex", started_at=now,
    ),
  ])
  db.commit()

  result = chat_writer.get_writer()._promote_run_to_goal(
    db,
    chat_writer.PromoteRunToGoal(
      chat_id=chat_id, run_token="prior-run", objective="Not current",
    ),
  )
  assert isinstance(result, chat_writer.GoalPromotionRejected)
  assert result.reason == "run_not_current"


def test_promote_run_to_goal_rejects_a_missing_logical_root(
  client, owner_token, db,
):
  from app import chat_writer

  owner_auth = {"Authorization": f"Bearer {owner_token}"}
  chat_id = client.post(
    "/api/chats", json={"title": "Rootless"}, headers=owner_auth,
  ).json()["id"]
  db.add(make_goal_run(db,
    id="orphan-run", root_run_id="absent-root", chat_id=chat_id,
    status="running", provider="codex",
  ))
  db.commit()

  result = chat_writer.get_writer()._promote_run_to_goal(
    db,
    chat_writer.PromoteRunToGoal(
      chat_id=chat_id, run_token="orphan-run", objective="No root",
    ),
  )
  assert isinstance(result, chat_writer.GoalPromotionRejected)
  assert result.reason == "logical_root_missing"


def test_promotion_creates_intent_without_rewriting_prior_attempts(
  client, owner_token, db,
):
  owner_auth = {"Authorization": f"Bearer {owner_token}"}
  chat_id = client.post(
    "/api/chats", json={"title": "Continued"}, headers=owner_auth,
  ).json()["id"]
  db.add_all([
    make_goal_run(db,
      id="logical-root", root_run_id="logical-root", chat_id=chat_id,
      status="interrupted", provider="claude",
    ),
    make_goal_run(db,
      id="physical-resume", root_run_id="logical-root", chat_id=chat_id,
      status="running", provider="claude",
    ),
  ])
  db.commit()

  promoted = client.post(
    f"/api/chats/{chat_id}/goal",
    json={"objective": "Finish the resumed migration"},
    headers=_agent_run_auth(db, chat_id, "physical-resume"),
  )

  assert promoted.status_code == 200, promoted.text
  assert promoted.json()["root_run_id"] == "logical-root"
  db.expire_all()
  roots = {
    row.id: row.goal_objective
    for row in db.query(models.ChatRun).filter(models.ChatRun.chat_id == chat_id)
  }
  assert roots == {
    "logical-root": None,
    "physical-resume": "Finish the resumed migration",
  }
  assert db.get(models.ChatGoal, promoted.json()["goal_id"]).objective == "Finish the resumed migration"


def test_goal_promotion_commit_failure_is_loud_and_atomic(
  client, owner_token, db, monkeypatch,
):
  from app import chat_writer

  owner_auth = {"Authorization": f"Bearer {owner_token}"}
  chat_id = client.post(
    "/api/chats", json={"title": "Atomic failure"}, headers=owner_auth,
  ).json()["id"]
  db.add(make_goal_run(db,
    id="failing-run", root_run_id="failing-run", chat_id=chat_id,
    status="running", provider="codex",
  ))
  db.commit()

  def fail_commit(session):
    session.rollback()
    return False

  monkeypatch.setattr(chat_writer, "_commit_or_rollback", fail_commit)
  with pytest.raises(chat_writer._PersistFailed, match="PromoteRunToGoal"):
    chat_writer.get_writer()._promote_run_to_goal(
      db,
      chat_writer.PromoteRunToGoal(
        chat_id=chat_id,
        run_token="failing-run",
        objective="Persist all-or-nothing",
      ),
    )

  db.expire_all()
  run = db.query(models.ChatRun).filter(models.ChatRun.id == "failing-run").one()
  assert run.goal_objective is None


def test_parallel_roots_release_dependent_task_only_after_all_complete(
  client, owner_token, db,
):
  _, chat_id = _active_goal(client, owner_token, db)
  created = _update(client, db, chat_id, {"tasks": [
    {"id": "a", "title": "Run A", "depends_on": []},
    {"id": "b", "title": "Run B", "depends_on": []},
    {"id": "c", "title": "Run C", "depends_on": ["a", "b"]},
  ]})
  assert created.status_code == 200, created.text
  plan = created.json()["plan"]
  assert plan["revision"] == 1
  assert plan["summary"] == {
    "completed": 0,
    "total": 3,
    "running": [],
    "ready": ["a", "b"],
    "can_complete": False,
    "completion_blockers": ["a", "b", "c"],
  }

  a_running = _update(client, db, chat_id, {"tasks": [{"id": "a", "status": "running"}]})
  assert a_running.status_code == 200, a_running.text
  assert a_running.json()["plan"]["summary"]["running"] == ["a"]

  premature = _update(client, db, chat_id, {"tasks": [{"id": "c", "status": "running"}]})
  assert premature.status_code == 422
  assert "dependencies complete" in premature.json()["detail"]["message"]

  for task_id, status in (
    ("a", "completed"),
    ("b", "running"),
    ("b", "completed"),
    ("c", "running"),
  ):
    response = _update(client, db, chat_id, {"tasks": [{"id": task_id, "status": status}]})
    assert response.status_code == 200, response.text
  final = response.json()["plan"]
  assert final["summary"]["running"] == ["c"]
  assert final["summary"]["completed"] == 2
  assert final["summary"]["can_complete"] is False
  assert final["summary"]["completion_blockers"] == ["c"]


def test_identical_plan_write_is_a_cas_noop_and_stale_writer_conflicts(
  client, owner_token, db, monkeypatch,
):
  """Rewriting the same plan cannot mint a new Goal rollover allowance.

  ``update_goal`` never carries a caller revision, so CAS/no-op semantics are
  exercised directly against ``replace_plan``, their sole owner.
  """
  from app.goal_plans import GoalPlanConflict, replace_plan

  _, chat_id = _active_goal(client, owner_token, db)
  run = db.get(models.ChatRun, "goal-root")
  goal = db.get(models.ChatGoal, "goal-1")
  tasks = [{"id": "audit", "title": "Run the audit", "status": "running"}]

  invalidated = []
  monkeypatch.setattr("app.goal_plans.publish_goal_changed", invalidated.append)
  created = replace_plan(db, physical=run, root=goal, expected_revision=0, tasks=tasks)
  assert created["revision"] == 1

  identical = replace_plan(db, physical=run, root=goal, expected_revision=1, tasks=tasks)
  assert identical["revision"] == 1
  assert invalidated == [chat_id]

  with pytest.raises(GoalPlanConflict):
    replace_plan(db, physical=run, root=goal, expected_revision=0, tasks=tasks)


def test_unreadable_plan_is_reported_and_replaced_at_the_goal_revision(
  client, owner_token, db,
):
  from app.goal_plans import replace_plan

  auth, chat_id = _active_goal(client, owner_token, db)
  tasks = [{"id": "audit", "title": "Run the audit", "status": "running"}]
  run = db.get(models.ChatRun, "goal-root")
  goal = db.query(models.ChatGoal).filter(models.ChatGoal.id == "goal-1").one()
  replace_plan(db, physical=run, root=goal, expected_revision=0, tasks=tasks)
  goal.plan_json = {"version": 1, "tasks": [{"id": "broken"}]}
  db.commit()

  damaged = client.get(f"/api/chats/{chat_id}/goal-plan", headers=auth).json()
  assert damaged["plan"] is None and damaged["plan_unreadable"] is True
  db.refresh(goal)
  repaired = replace_plan(
    db, physical=run, root=goal,
    expected_revision=damaged["goal"]["revision"], tasks=tasks,
  )
  assert repaired["revision"] == 2
  after = client.get(f"/api/chats/{chat_id}/goal-plan", headers=auth).json()
  assert after["plan"]["revision"] == 2 and after["plan_unreadable"] is False

def test_repeated_task_needs_full_progress_and_stale_revision_cannot_overwrite(
  client, owner_token, db,
):
  from app.goal_plans import GoalPlanConflict, replace_plan

  _, chat_id = _active_goal(client, owner_token, db)
  created = _update(client, db, chat_id, {"tasks": [{
    "id": "repeat",
    "title": "Run the audit three times",
    "status": "running",
    "depends_on": [],
    "progress": {"current": 0, "total": 3},
  }]})
  assert created.status_code == 200, created.text

  partial = _update(client, db, chat_id, {
    "tasks": [{"id": "repeat", "progress": {"current": 2, "total": 3}}]})
  assert partial.status_code == 200, partial.text
  not_done = _update(client, db, chat_id, {
    "tasks": [{"id": "repeat", "status": "completed"}]})
  assert not_done.status_code == 422
  # A typed refusal: the client names its own one-call fix from the facts.
  assert not_done.json()["detail"] == {
    "code": "progress_incomplete", "task_id": "repeat", "current": 2,
    "total": 3, "message": "repeat cannot complete at 2/3 progress",
  }

  # A stale writer cannot overwrite a newer revision; CAS lives in replace_plan.
  run = db.get(models.ChatRun, "goal-root")
  goal = db.get(models.ChatGoal, "goal-1")
  db.refresh(goal)
  with pytest.raises(GoalPlanConflict):
    replace_plan(db, physical=run, root=goal, expected_revision=1, tasks=[{
      "id": "repeat", "title": "Stale", "status": "running",
      "progress": {"current": 1, "total": 3},
    }])

  completed = _update(client, db, chat_id, {"tasks": [{
    "id": "repeat", "progress": {"current": 3, "total": 3}, "status": "completed"}]})
  assert completed.status_code == 200, completed.text
  assert completed.json()["plan"]["summary"]["completed"] == 1
  assert completed.json()["plan"]["summary"]["can_complete"] is True
  assert completed.json()["plan"]["summary"]["completion_blockers"] == []


def test_cancelled_work_is_removed_from_the_completion_route(
  client, owner_token, db,
):
  _, chat_id = _active_goal(client, owner_token, db)
  created = _update(client, db, chat_id, {"tasks": [
    {"id": "done", "title": "Required work", "status": "completed"},
    {"id": "removed", "title": "No longer needed", "status": "cancelled"},
  ]})
  assert created.status_code == 200, created.text
  summary = created.json()["plan"]["summary"]
  assert summary["can_complete"] is True
  assert summary["completion_blockers"] == []


def test_nested_children_settle_before_parent_becomes_ready_to_verify(
  client, owner_token, db,
):
  _, chat_id = _active_goal(client, owner_token, db)
  created = _update(client, db, chat_id, {"tasks": [
    {"id": "b", "title": "Deliver B", "status": "running"},
    {"id": "x", "title": "Do X", "parent_id": "b"},
    {"id": "y", "title": "Do Y", "parent_id": "b"},
  ]})
  assert created.status_code == 200, created.text
  for task_id in ("x", "y"):
    response = _update(client, db, chat_id, {"tasks": [{"id": task_id, "status": "completed"}]})
    assert response.status_code == 200, response.text
  tasks = {task["id"]: task for task in response.json()["plan"]["tasks"]}
  assert tasks["b"]["children"] == ["x", "y"]
  assert tasks["b"]["ready_to_verify"] is True

  incomplete_parent = _update(client, db, chat_id, {"tasks": [
    {"id": "b", "status": "completed"},
    {"id": "x", "status": "pending"},
  ]})
  assert incomplete_parent.status_code == 422
  assert "children settle" in incomplete_parent.json()["detail"]["message"]


def test_nested_plan_exposes_ready_sibling_leaves_not_their_parent(
  client, owner_token, db,
):
  _, chat_id = _active_goal(client, owner_token, db)
  created = _update(client, db, chat_id, {"tasks": [
    {"id": "parent", "title": "Coordinate the work"},
    {"id": "left", "title": "Independent left", "parent_id": "parent"},
    {"id": "right", "title": "Independent right", "parent_id": "parent"},
  ]})
  assert created.status_code == 200, created.text
  plan = created.json()["plan"]
  tasks = {task["id"]: task for task in plan["tasks"]}
  assert plan["summary"]["ready"] == ["left", "right"]
  assert tasks["parent"]["ready"] is False
  assert tasks["parent"]["ready_to_verify"] is False


def test_parent_dependency_gates_every_descendant_leaf(
  client, owner_token, db,
):
  _, chat_id = _active_goal(client, owner_token, db)
  created = _update(client, db, chat_id, {"tasks": [
    {"id": "first", "title": "Establish the input"},
    {
      "id": "parent", "title": "Coordinate dependent work",
      "depends_on": ["first"],
    },
    {"id": "child", "title": "Use the input", "parent_id": "parent"},
  ]})
  assert created.status_code == 200, created.text
  plan = created.json()["plan"]
  child = next(task for task in plan["tasks"] if task["id"] == "child")
  assert plan["summary"]["ready"] == ["first"]
  assert child["waiting_on"] == ["first"]

  premature = _update(client, db, chat_id, {"tasks": [{"id": "child", "status": "running"}]})
  assert premature.status_code == 422
  assert "dependencies complete" in premature.json()["detail"]["message"]

  completed = _update(client, db, chat_id, {"tasks": [{"id": "first", "status": "completed"}]})
  assert completed.status_code == 200, completed.text
  assert completed.json()["plan"]["summary"]["ready"] == ["child"]


def test_cancelled_dependency_releases_downstream_work(
  client, owner_token, db,
):
  _, chat_id = _active_goal(client, owner_token, db)
  created = _update(client, db, chat_id, {"tasks": [
    {"id": "removed", "title": "No longer needed", "status": "cancelled"},
    {"id": "next", "title": "Continue", "depends_on": ["removed"]},
  ]})
  assert created.status_code == 200, created.text
  assert created.json()["plan"]["summary"]["ready"] == ["next"]

  running = _update(client, db, chat_id, {"tasks": [{"id": "next", "status": "running"}]})
  assert running.status_code == 200, running.text


def test_mixed_parent_dependency_cycle_is_rejected_before_it_can_deadlock(
  client, owner_token, db,
):
  _, chat_id = _active_goal(client, owner_token, db)
  response = _update(client, db, chat_id, {"tasks": [
    {"id": "parent", "title": "Parent", "status": "running"},
    {
      "id": "child", "title": "Child", "parent_id": "parent",
      "depends_on": ["parent"],
    },
  ]})
  assert response.status_code == 422
  assert "completion cycle" in response.json()["detail"]["message"]


def test_failed_parent_never_masquerades_as_ready_to_verify(
  client, owner_token, db,
):
  _, chat_id = _active_goal(client, owner_token, db)
  response = _update(client, db, chat_id, {"tasks": [
    {"id": "parent", "title": "Parent", "status": "failed"},
    {
      "id": "child", "title": "Child", "parent_id": "parent",
      "status": "completed",
    },
  ]})
  assert response.status_code == 200, response.text
  tasks = {task["id"]: task for task in response.json()["plan"]["tasks"]}
  assert tasks["parent"]["ready_to_verify"] is False


def test_plan_follows_stable_goal_identity_across_a_new_logical_run(
  client, owner_token, db,
):
  auth, chat_id = _active_goal(client, owner_token, db)
  created = _update(client, db, chat_id, {"tasks": [{"id": "a", "title": "A"}]})
  assert created.status_code == 200, created.text
  db.query(models.ChatRun).filter(models.ChatRun.id == "goal-root").update({
    models.ChatRun.status: "interrupted",
  })
  db.add(make_goal_run(db,
    id="recovered-root", root_run_id="recovered-root", chat_id=chat_id,
    status="running", provider="codex", goal_objective="Ship the release",
    goal_id="goal-1",
  ))
  db.commit()
  recovered = client.get(f"/api/chats/{chat_id}/goal-plan", headers=auth)
  assert recovered.status_code == 200, recovered.text
  assert recovered.json()["plan"]["revision"] == 1
  assert recovered.json()["plan"]["goal_id"] == "goal-1"


def test_plan_projects_recursive_delegation_ownership_without_transcripts(
  client, owner_token, db,
):
  auth, chat_id = _active_goal(client, owner_token, db)
  created = _update(client, db, chat_id, {"tasks": [{
    "id": "b", "title": "Do B", "status": "completed",
  }]})
  assert created.status_code == 200, created.text
  app = models.App(
    slug="goal-tree-subagents", source_dir="/tmp/goal-tree-subagents",
    name="Subagents", description="", jsx_source="",
  )
  db.add(app)
  db.flush()
  child_b = create_chat(
    id="child-b", title="B", messages=[], created_by_app_id=app.id,
  )
  child_x = create_chat(
    id="child-x", title="X", messages=[], created_by_app_id=app.id,
  )
  db.add_all([child_b, child_x])
  db.flush()
  common = {
    "app_id": None, "provider": "codex", "model": None,
    "effort": None, "scope": "write", "cwd": "/data",
    "prompt_sha256": hashlib.sha256(b"").hexdigest(),
  }
  db.add_all([
    models.Delegation(
      id="delegation-b", parent_chat_id=chat_id,
      parent_root_run_id="goal-root", task_key="review-b", goal_task_id="b",
      child_chat_id="child-b", goal_id="goal-1", **common,
    ),
    models.Delegation(
      id="delegation-x", parent_chat_id="child-b",
      parent_root_run_id="child-b-run", task_key="x", child_chat_id="child-x",
      goal_id="goal-1", **common,
    ),
    make_goal_run(db,
      id="child-b-run", root_run_id="child-b-run", chat_id="child-b",
      status="running", provider="codex",
    ),
    make_goal_run(db,
      id="child-x-run", root_run_id="child-x-run", chat_id="child-x",
      status="running", provider="codex",
    ),
  ])
  db.commit()

  plan = client.get(f"/api/chats/{chat_id}/goal-plan", headers=auth).json()["plan"]
  # The helper is filed under task b by its recorded plan_task, not its name;
  # while it works, b does not count as complete.
  assert plan["delegations"] == [{
    "id": "delegation-b", "task_key": "review-b", "plan_task": "b",
    "title": "Do B", "helper_title": "B", "question": None,
    "provider": "codex", "status": "running", "children": [{
      "id": "delegation-x", "task_key": "x", "plan_task": None,
      "title": None, "helper_title": "X", "question": None,
      "provider": "codex", "status": "running", "children": [],
    }],
  }]
  assert plan["summary"]["completed"] == 0
  assert plan["summary"]["can_complete"] is False
  assert plan["summary"]["completion_blockers"] == ["review-b", "x"]

  db.get(models.ChatRun, "child-b-run").status = "completed"
  db.add(models.DelegationQuestion(
    id="saved-question", delegation_id="delegation-b", child_chat_id="child-b",
    root_run_id="child-b-run", asking_run_id="child-b-run",
    answer_run_id="reserved-answer", question="Which release?",
    options_json=["Stable", "Beta"],
  ))
  db.commit()
  waiting = client.get(f"/api/chats/{chat_id}/goal-plan", headers=auth).json()["plan"]
  assert waiting["delegations"][0]["status"] == "needs_input"
  assert waiting["delegations"][0]["question"] == {
    "id": "saved-question", "text": "Which release?", "options": ["Stable", "Beta"],
  }


def test_resumed_goal_projects_only_latest_delegation_attempt_per_task(
  client, owner_token, db,
):
  auth, chat_id = _active_goal(client, owner_token, db)
  created = _update(client, db, chat_id, {"tasks": [{
    "id": "audit", "title": "Audit", "status": "completed",
  }]})
  assert created.status_code == 200, created.text
  app = models.App(
    slug="goal-retry-subagents", source_dir="/tmp/goal-retry-subagents",
    name="Subagents", description="", jsx_source="",
  )
  db.add(app)
  db.flush()
  old_child = create_chat(
    id="goal-old-child", title="Old", messages=[], created_by_app_id=app.id,
  )
  new_child = create_chat(
    id="goal-new-child", title="New", messages=[], created_by_app_id=app.id,
  )
  db.add_all([old_child, new_child])
  db.flush()
  common = {
    "app_id": None, "provider": "codex", "model": None,
    "effort": None, "scope": "write", "cwd": "/data",
    "prompt_sha256": hashlib.sha256(b"").hexdigest(),
  }
  now = datetime.now(UTC).replace(tzinfo=None)
  db.add_all([
    make_goal_run(db,
      id="resumed-goal-run", root_run_id="resumed-goal-run", chat_id=chat_id,
      status="interrupted", provider="codex", goal_objective="Ship the release",
      goal_id="goal-1",
    ),
    models.Delegation(
      id="old-attempt", parent_chat_id=chat_id,
      parent_root_run_id="goal-root", task_key="audit", goal_task_id="audit",
      child_chat_id=old_child.id, created_at=now - timedelta(minutes=1),
      goal_id="goal-1", **common,
    ),
    models.Delegation(
      id="new-attempt", parent_chat_id=chat_id,
      parent_root_run_id="resumed-goal-run", task_key="audit", goal_task_id="audit",
      child_chat_id=new_child.id, created_at=now,
      goal_id="goal-1", **common,
    ),
    make_goal_run(db,
      id="old-attempt-run", root_run_id="old-attempt-run",
      chat_id=old_child.id, status="completed", provider="codex",
    ),
    make_goal_run(db,
      id="new-attempt-run", root_run_id="new-attempt-run",
      chat_id=new_child.id, status="running", provider="codex",
    ),
  ])
  db.commit()

  plan = client.get(f"/api/chats/{chat_id}/goal-plan", headers=auth).json()["plan"]
  assert [node["id"] for node in plan["delegations"]] == ["new-attempt"]
  assert plan["summary"]["completed"] == 0
  assert plan["summary"]["completion_blockers"] == ["audit"]


def test_plan_rejects_cycles_missing_dependencies_and_settled_attempt_writes(
  client, owner_token, db,
):
  auth, chat_id = _active_goal(client, owner_token, db)
  cycle = _update(client, db, chat_id, {"tasks": [
    {"id": "a", "title": "A", "depends_on": ["b"]},
    {"id": "b", "title": "B", "depends_on": ["a"]},
  ]})
  assert cycle.status_code == 422
  assert "cycle" in cycle.json()["detail"]["message"]

  missing = _update(client, db, chat_id, {"tasks": [
    {"id": "a", "title": "A", "depends_on": ["gone"]}]})
  assert missing.status_code == 422
  assert "missing task" in missing.json()["detail"]["message"]

  created = _update(client, db, chat_id, {"tasks": [{"id": "a", "title": "A"}]})
  assert created.status_code == 200

  db.query(models.ChatRun).filter(models.ChatRun.id == "goal-root").update({
    models.ChatRun.status: "completed",
  })
  db.commit()
  inactive = client.get(f"/api/chats/{chat_id}/goal-plan", headers=auth)
  assert inactive.status_code == 200
  assert inactive.json()["plan"]["summary"]["can_complete"] is False
  # The saved attempt's token is now inert: it can no longer write the plan.
  rejected = _update(client, db, chat_id, {"tasks": [{"id": "a", "title": "A"}]})
  assert rejected.status_code == 401
  assert "no longer active" in rejected.json()["detail"]


def _plan_with(client, db, chat_id, tasks):
  created = _update(client, db, chat_id, {"tasks": tasks})
  assert created.status_code == 200, created.text


def test_new_helper_files_under_the_single_running_task_not_by_name(
  client, owner_token, db,
):
  """A helper joins the plan's current focus whatever it is named."""
  from app.goal_plans import helper_plan_task

  _, chat_id = _active_goal(client, owner_token, db)
  _plan_with(client, db, chat_id, [
    {"id": "r1", "title": "Round one", "status": "completed"},
    {"id": "r2", "title": "Round two", "status": "running", "depends_on": ["r1"]},
    {"id": "report", "title": "Report", "depends_on": ["r2"]},
  ])
  db.expire_all()
  assert helper_plan_task(db, chat_id, None) == "r2"
  assert helper_plan_task(db, chat_id, "report") == "report"


def test_helper_plan_task_refusal_lists_the_real_task_ids(client, owner_token, db):
  from app.goal_plans import GoalPlanError, helper_plan_task

  _, chat_id = _active_goal(client, owner_token, db)
  _plan_with(client, db, chat_id, [{"id": "r2", "title": "Round two"}])
  db.expire_all()
  with pytest.raises(GoalPlanError, match="plan tasks: r2"):
    helper_plan_task(db, chat_id, "round-2")


def test_helper_stays_unfiled_when_several_leaves_are_running(
  client, owner_token, db,
):
  """With parallel focus the platform does not guess; plan_task decides."""
  from app.goal_plans import helper_plan_task

  _, chat_id = _active_goal(client, owner_token, db)
  _plan_with(client, db, chat_id, [
    {"id": "a", "title": "A", "status": "running"},
    {"id": "b", "title": "B", "status": "running"},
    {"id": "p", "title": "Parent", "status": "running"},
    {"id": "p1", "title": "Child", "status": "running", "parent_id": "p"},
  ])
  db.expire_all()
  assert helper_plan_task(db, chat_id, None) is None


def test_running_parent_defers_to_its_running_child_leaf(client, owner_token, db):
  from app.goal_plans import helper_plan_task

  _, chat_id = _active_goal(client, owner_token, db)
  _plan_with(client, db, chat_id, [
    {"id": "p", "title": "Parent", "status": "running"},
    {"id": "p1", "title": "Child", "status": "running", "parent_id": "p"},
  ])
  db.expire_all()
  assert helper_plan_task(db, chat_id, None) == "p1"


def test_helper_without_a_goal_is_unfiled_and_cannot_name_a_task(db):
  from app.goal_plans import GoalPlanError, helper_plan_task

  db.add(create_chat(id="plain-chat", title="Plain", messages=[]))
  db.commit()
  assert helper_plan_task(db, "plain-chat", None) is None
  with pytest.raises(GoalPlanError, match="no active Goal plan"):
    helper_plan_task(db, "plain-chat", "r2")


def test_a_task_note_preserves_full_text():
  from app.goal_plans import normalize_tasks

  note = "n" * 20_000
  assert normalize_tasks([{"id": "a", "title": "A", "note": note}])[0]["note"] == note


def test_runtime_goal_embeds_plan_and_idle_invalidation(client, owner_token, db, monkeypatch):
  auth, chat_id = _active_goal(client, owner_token, db)
  emitted = []
  monkeypatch.setattr("app.broadcast.get_system_broadcast", lambda: type(
    "Bus", (), {"publish": lambda self, event: emitted.append(event)})())
  saved = _update(client, db, chat_id, {"tasks": [
    {"id": "one", "title": "First step", "status": "running"},
  ]})
  assert saved.status_code == 200, saved.text
  assert emitted[-1] == {"type": "chat_wait_changed", "chatId": chat_id,
                         "chat_id": chat_id, "source": "goal"}
  runtime = client.get(f"/api/chats/{chat_id}/runtime", headers=auth)
  assert runtime.status_code == 200, runtime.text
  goal = runtime.json()["goal"]
  assert goal["id"] == "goal-1"
  assert goal["plan"] == saved.json()["plan"]
  assert set(goal) == {"id", "revision", "objective", "status", "resumable",
                       "handoff", "plan"}


def test_history_uses_goal_identity_and_position_after_same_run_rebind(db, client, owner_token):
  from app.goal_plans import terminal_goal_summaries_by_message_index
  auth = {"Authorization": f"Bearer {owner_token}"}
  chat_id = client.post("/api/chats", json={"title": "Two outcomes"}, headers=auth).json()["id"]
  base = datetime(2026, 8, 23, 12, 0, tzinfo=UTC)
  messages = [
    {"role": "assistant", "id": "same-run", "content": "A done", "ts": int(base.timestamp() * 1000)},
    {"role": "assistant", "id": "same-run:assistant:1", "content": "B done",
     "ts": int((base + timedelta(seconds=2)).timestamp() * 1000)},
  ]
  run = make_goal_run(db, id="same-run", root_run_id="same-run", chat_id=chat_id,
                      status="completed", provider="codex", goal_objective="A",
                      goal_id="goal-A", started_at=base, ended_at=base + timedelta(seconds=3))
  db.add(run)
  db.flush()
  a = db.get(models.ChatGoal, "goal-A")
  a.status = "completed"
  a.completed_at = base + timedelta(seconds=1)
  a.completion_run_id = run.id
  b = models.ChatGoal(id="goal-B", chat_id=chat_id, objective="B", status="completed",
                      created_at=base + timedelta(seconds=1),
                      completed_at=base + timedelta(seconds=3), completion_run_id=run.id)
  db.add(b)
  run.goal_id = "goal-B"
  run.goal_objective = "B"
  db.add_all([
    models.ChatActivityPosition(chat_id=chat_id, event_id="goal-outcome:goal-A",
                                position={"assistant_message_id": "same-run", "block_index": 0}),
    models.ChatActivityPosition(chat_id=chat_id, event_id="goal-outcome:goal-B",
                                position={"assistant_message_id": "same-run:assistant:1", "block_index": 0}),
  ])
  db.commit()
  cards = terminal_goal_summaries_by_message_index(db, chat_id, messages)
  assert [card["id"] for card in cards[0]] == ["goal-A"]
  assert [card["id"] for card in cards[1]] == ["goal-B"]
  assert terminal_goal_summaries_by_message_index(db, chat_id, messages,
    message_start=1, message_end=2).keys() == {1}


@pytest.mark.parametrize("results", [("A result", "B result"), (None, None), ("Same", "Same")])
def test_migrated_shared_run_without_position_matches_only_exact_goal_receipt(
  db, client, owner_token, results,
):
  from app.goal_plans import terminal_goal_summaries_by_message_index
  auth = {"Authorization": f"Bearer {owner_token}"}
  chat_id = client.post("/api/chats", json={"title": "Rebound receipts"}, headers=auth).json()["id"]
  base = datetime(2026, 8, 23, 12, 0, tzinfo=UTC)
  def receipt(result, call):
    return {"type": "tool", "tool": "mobius_control:update_goal",
            "input": json.dumps({"complete": result}), "output": "Goal completed",
            "status": "done", "output_exit_code": 0, "tool_use_id": call}
  messages = [
    {"role": "assistant", "id": "same-run", "blocks": [receipt(results[0] if results[0] is not None else True, "a-call")],
     "ts": int((base + timedelta(seconds=60)).timestamp() * 1000)},
    {"role": "assistant", "id": "same-run:assistant:1",
     "blocks": [receipt(results[1] if results[1] is not None else True, "b-call")],
     "ts": int((base + timedelta(seconds=61)).timestamp() * 1000)},
  ]
  run = make_goal_run(db, id="same-run", root_run_id="same-run", chat_id=chat_id,
                      status="completed", provider="codex", goal_objective="A",
                      goal_id="goal-A", started_at=base, ended_at=base + timedelta(seconds=3))
  db.add(run)
  db.flush()
  a = db.get(models.ChatGoal, "goal-A")
  a.status = "completed"
  a.result = results[0]
  a.completed_at = base + timedelta(seconds=1)
  a.completion_run_id = run.id
  b = models.ChatGoal(id="goal-B", chat_id=chat_id, objective="B", status="completed",
                      result=results[1], created_at=base + timedelta(seconds=1),
                      completed_at=base + timedelta(seconds=3), completion_run_id=run.id)
  db.add(b)
  run.goal_id = "goal-B"
  run.goal_objective = "B"
  db.commit()
  cards = terminal_goal_summaries_by_message_index(db, chat_id, messages)
  if results[0] == results[1]:
    assert cards == {}  # No immutable position or distinguishable receipt.
    return
  assert cards[0][0]["id"] == "goal-A"
  assert cards[0][0]["completion_tool_use_id"] == "a-call"
  assert cards[1][0]["id"] == "goal-B"
  assert cards[1][0]["completion_tool_use_id"] == "b-call"


def test_shared_run_missing_position_message_does_not_use_legacy_receipt(
  db, client, owner_token,
):
  from app.goal_plans import terminal_goal_summaries_by_message_index
  auth = {"Authorization": f"Bearer {owner_token}"}
  chat_id = client.post("/api/chats", json={"title": "Missing frontier message"},
                        headers=auth).json()["id"]
  base = datetime(2026, 8, 23, 12, 0, tzinfo=UTC)
  run = make_goal_run(db, id="shared-run", root_run_id="shared-run", chat_id=chat_id,
                      status="completed", provider="codex", goal_objective="A",
                      goal_id="goal-A", started_at=base, ended_at=base + timedelta(seconds=3))
  db.add(run)
  db.flush()
  a = db.get(models.ChatGoal, "goal-A")
  a.status = "completed"
  a.result = "A result"
  a.completed_at = base + timedelta(seconds=1)
  a.completion_run_id = run.id
  db.add(models.ChatGoal(id="goal-B", chat_id=chat_id, objective="B", status="completed",
                         result="B result", created_at=base + timedelta(seconds=1),
                         completed_at=base + timedelta(seconds=3), completion_run_id=run.id))
  run.goal_id = "goal-B"
  run.goal_objective = "B"
  db.add_all([
    models.ChatActivityPosition(chat_id=chat_id, event_id="goal-outcome:goal-A",
                                position={"assistant_message_id": "missing-message",
                                          "block_key": "tool:real-a-call"}),
    models.ChatActivityPosition(chat_id=chat_id, event_id="goal-outcome:goal-B",
                                position={"assistant_message_id": "shared-run:assistant:1",
                                          "block_key": "tool:b-call"}),
  ])
  db.commit()
  messages = [
    {"role": "assistant", "id": "shared-run", "blocks": [{
      "type": "tool", "tool": "mobius_control:update_goal",
      "input": json.dumps({"complete": "A result"}), "output": "Goal completed",
      "status": "done", "output_exit_code": 0, "tool_use_id": "legacy-a-call",
    }], "ts": int(base.timestamp() * 1000)},
    {"role": "assistant", "id": "shared-run:assistant:1", "content": "B done",
     "ts": int((base + timedelta(seconds=2)).timestamp() * 1000)},
  ]
  cards = terminal_goal_summaries_by_message_index(db, chat_id, messages)
  assert 0 not in cards
  assert [card["id"] for card in cards[1]] == ["goal-B"]
  assert cards[1][0]["completion_tool_use_id"] == "b-call"


def test_large_plans_keep_every_task_and_full_text():
  from app.goal_plans import normalize_tasks
  tasks = [{"id": f"t{i}", "title": "T" * 500, "status": "pending"}
           for i in range(200)]
  tasks[-1]["depends_on"] = [f"t{i}" for i in range(150)]
  tasks[-1]["completion_condition"] = "C" * 5000
  tasks[-1]["note"] = "N" * 5000
  tasks[-1]["result"] = "R" * 5000
  normalized = normalize_tasks(tasks)
  assert len(normalized) == 200
  assert normalized[-1]["title"] == "T" * 500
  assert normalized[-1]["depends_on"] == [f"t{i}" for i in range(150)]
  assert normalized[-1]["completion_condition"] == "C" * 5000
  assert normalized[-1]["note"] == "N" * 5000
  assert normalized[-1]["result"] == "R" * 5000


def test_a_long_dependency_chain_is_valid():
  from app.goal_plans import normalize_tasks
  tasks = [{"id": f"t{i}", "title": "Task", "status": "pending",
            "depends_on": [f"t{i-1}"] if i else []} for i in range(500)]
  assert len(normalize_tasks(tasks)) == 500


def test_nested_helper_invalidation_targets_parent_and_goal_owner_once(
  db, client, owner_token, monkeypatch,
):
  from app.goal_plans import publish_plan_for_delegation
  auth, owner = _active_goal(client, owner_token, db)
  db.add_all([
    create_chat(id="middle-helper-chat", title="Middle", messages=[]),
    create_chat(id="leaf-helper-chat", title="Leaf", messages=[]),
  ])
  db.flush()
  row = models.Delegation(
    id="leaf-helper", parent_chat_id="middle-helper-chat",
    parent_root_run_id="middle-run", task_key="leaf", goal_id="goal-1",
    child_chat_id="leaf-helper-chat", provider="codex", scope="write",
    cwd="/data", prompt_sha256="0" * 64,
  )
  db.add(row)
  db.commit()
  emitted = []
  monkeypatch.setattr("app.broadcast.get_system_broadcast", lambda: type(
    "Bus", (), {"publish": lambda self, event: emitted.append(event)})())
  publish_plan_for_delegation(db, row)
  assert {event["chatId"] for event in emitted} == {"middle-helper-chat", owner}
  assert len(emitted) == 2
  assert all(event["source"] == "goal" for event in emitted)
  direct = models.Delegation(
    id="direct-helper", parent_chat_id=owner,
    parent_root_run_id="goal-root", task_key="direct", goal_id="goal-1",
    child_chat_id="middle-helper-chat", provider="codex", scope="write",
    cwd="/data", prompt_sha256="0" * 64,
  )
  db.add(direct)
  db.commit()
  emitted.clear()
  publish_plan_for_delegation(db, direct)
  assert [event["chatId"] for event in emitted] == [owner]


def test_dependency_checks_stay_linear_in_deeply_nested_plans(monkeypatch):
  from app import goal_plans

  class Counting(frozenset):
    checks = 0

    def __contains__(self, value):
      Counting.checks += 1
      return frozenset.__contains__(self, value)

  monkeypatch.setattr(goal_plans, "SETTLED_TASK_STATUSES", Counting(goal_plans.SETTLED_TASK_STATUSES))
  depth = 2000
  tasks = [{"id": f"d{i}", "title": "Done", "status": "completed"} for i in range(depth)]
  tasks += [{"id": f"g{i}", "title": "Group", "status": "pending",
             "parent_id": f"g{i - 1}" if i else None, "depends_on": [f"d{i}"]}
            for i in range(depth)]
  tasks[-1]["status"] = "running"
  for task in tasks:
    if task.get("parent_id") is None:
      task.pop("parent_id", None)
  assert len(goal_plans.normalize_tasks(tasks)) == 2 * depth
  # Each dependency and child is checked a constant number of times; an
  # inherited-chain rescan per task would need about depth**2 / 2 checks.
  assert Counting.checks < 10 * len(tasks)


def test_a_five_thousand_task_plan_normalizes():
  from app.goal_plans import normalize_tasks
  tasks = [{"id": "root", "title": "Root", "status": "running"}]
  tasks += [{"id": f"t{i}", "title": "Task", "status": "completed", "parent_id": "root",
             "depends_on": [f"t{i - 1}"] if i else []} for i in range(5000)]
  assert len(normalize_tasks(tasks)) == 5001


def test_serialized_waiting_lists_stay_linear_in_deep_plans(monkeypatch):
  from types import SimpleNamespace
  from app import goal_plans

  class Counting(frozenset):
    checks = 0

    def __contains__(self, value):
      Counting.checks += 1
      return frozenset.__contains__(self, value)

  depth = 2000
  tasks = [{"id": f"d{i}", "title": "Done", "status": "completed"} for i in range(depth)]
  tasks += [{"id": f"g{i}", "title": "Group", "status": "pending",
             **({"parent_id": f"g{i - 1}"} if i else {}), "depends_on": [f"d{i}"]}
            for i in range(depth)]
  monkeypatch.setattr(goal_plans, "_delegation_tree", lambda *args: [])
  monkeypatch.setattr(goal_plans, "_active_helper_nodes", lambda nodes: [])
  monkeypatch.setattr(goal_plans, "SETTLED_TASK_STATUSES", Counting(goal_plans.SETTLED_TASK_STATUSES))
  root = SimpleNamespace(id="g", objective="O", revision=1, plan_json={"tasks": tasks})
  physical = SimpleNamespace(id="r", root_run_id="r")
  plan = goal_plans.serialize_plan(None, physical, root)
  assert plan["summary"]["ready"] == [f"g{depth - 1}"]
  assert all(task["waiting_on"] == [] for task in plan["tasks"])
  assert Counting.checks < 20 * len(tasks)


def test_a_refusal_names_a_few_unsettled_dependencies_and_counts_the_rest():
  from app.goal_plans import GoalPlanError, normalize_tasks
  tasks = [{"id": f"d{i:04d}", "title": "Dep"} for i in range(1200)]
  tasks.append({"id": "run", "title": "Run", "status": "running",
                "depends_on": [task["id"] for task in tasks]})
  with pytest.raises(GoalPlanError) as refused:
    normalize_tasks(tasks)
  message = str(refused.value)
  assert "d0000, " in message and "d0009 and 1190 more (1200 in all)" in message
  assert "d0010" not in message


def test_helper_edits_and_task_choice_stay_linear_on_deep_plans(monkeypatch):
  from types import SimpleNamespace
  from app import goal_plans

  depth = 3000
  tasks = [{"id": f"t{i}", "title": "Task", "status": "running",
            **({"parent_id": f"t{i - 1}"} if i else {})} for i in range(depth)]
  goal = SimpleNamespace(status="open", plan_json={"tasks": tasks})
  assignment = SimpleNamespace(goal=goal, plan_task="t10", plan_task_missing=False)
  calls = []
  real = goal_plans._branch_members
  monkeypatch.setattr(goal_plans, "_branch_members",
                      lambda *args: calls.append(1) or real(*args))
  document = goal_plans.stage_helper_task_edits(
    assignment, [{"id": f"t{depth - 1}", "note": "deep edit"}])
  assert document["tasks"][-1]["note"] == "deep edit"
  # One branch walk per side, not one per task.
  assert len(calls) == 2
  with pytest.raises(goal_plans.GoalPlanError, match="Helpers may edit only"):
    goal_plans.stage_helper_task_edits(assignment, [{"id": "t5", "note": "outside"}])


def test_a_missing_plan_task_names_a_few_tasks_and_counts_the_rest(db, monkeypatch):
  from types import SimpleNamespace
  from app import goal_plans

  tasks = [{"id": f"t{i:04d}", "title": "Task"} for i in range(500)]
  goal = SimpleNamespace(plan_json={"tasks": tasks})
  monkeypatch.setattr(goal_plans, "active_goal_rows", lambda db, chat_id: (None, goal))
  with pytest.raises(goal_plans.GoalPlanError) as refused:
    goal_plans.helper_plan_task(db, "chat", "missing")
  assert "t0009 and 490 more (500 in all)" in str(refused.value)


def test_goal_update_route_carries_exact_reader_reports_into_claim_settlement(client, owner_token, db):
  from app.agent_work_claims import claim_work

  _, chat_id = _active_goal(client, owner_token, db)
  owner = db.query(models.Owner).first()
  key = "test:goal-report"
  claim_work(db, owner_id=owner.id, chat_id=chat_id, run_id="goal-root",
             work_key=key, summary="Compare exact routes")
  report = {"purpose": "Compare routes", "result": "Three options compared."}
  response = _update(client, db, chat_id, {
    "complete": True, "finished_claims": [key], "claim_reports": {key: report},
  })
  assert response.status_code == 200, response.text
  db.expire_all()
  claim = db.query(models.AgentWorkClaim).filter_by(work_key=key).one()
  assert claim.completed_at is not None
  assert claim.work_report == report
  assert db.get(models.ChatGoal, "goal-1").result is None


def test_task_waiting_on_an_open_owner_request_cannot_be_completed(client, owner_token, db):
  from app import owner_input_requests

  _auth, chat_id = _active_goal(client, owner_token, db)
  assert _update(client, db, chat_id, {"tasks": [
    {"id": "build", "title": "Build"}, {"id": "deploy", "title": "Deploy"},
  ]}).status_code == 200
  owner_input_requests.record_request(
    db, chat_id=chat_id, run_id="goal-root", goal_id="goal-1", key="release-target",
    spec={"prompt": "Staging or production?"}, blocks={"tasks": ["deploy"]},
  )

  independent = _update(client, db, chat_id, {"tasks": [{"id": "build", "status": "completed"}]})
  blocked = _update(client, db, chat_id, {"tasks": [{"id": "deploy", "status": "completed"}]})
  closing = _update(client, db, chat_id, {"complete": True})

  assert independent.status_code == 200, independent.text
  assert blocked.status_code == 422 and "release-target" in blocked.text, blocked.text
  assert closing.status_code == 422 and "open owner requests" in closing.text, closing.text

  owner_input_requests.withdraw(
    db, chat_id=chat_id, ref="release-target", reason="Owner chose staging in chat.",
  )
  assert _update(client, db, chat_id, {
    "tasks": [{"id": "deploy", "status": "completed"}],
  }).status_code == 200
