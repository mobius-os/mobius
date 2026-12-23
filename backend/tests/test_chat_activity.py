"""Inline chat activity is durable, exact-chat scoped, and stably paged."""
from app import transcript_rows
from app.chat_writer import create_chat

from datetime import datetime
import hashlib

from app import models


def _app(db, suffix: str) -> models.App:
  row = models.App(
    slug=f"activity-{suffix}",
    source_dir=f"/tmp/activity-{suffix}",
    name=f"Activity {suffix}",
    description="",
    jsx_source="",
  )
  db.add(row)
  db.flush()
  return row


def _helper(
  db,
  *,
  suffix: str,
  parent_chat_id: str,
  created_at: datetime,
  notify: bool = True,
  attached_source_work_id: str | None = None,
  child_status: str | None = "completed",
  source_work_status: str | None = None,
):
  app = _app(db, suffix)
  child_id = f"child-{suffix}"
  db.add(create_chat(
    id=child_id,
    title=f"Child {suffix}",
    messages=[{
      "role": "assistant",
      "blocks": [{"type": "text", "content": f"result {suffix}"}],
    }],
    created_by_app_id=app.id,
  ))
  db.add(models.Delegation(
    id=f"helper-{suffix}",
    app_id=app.id,
    parent_chat_id=parent_chat_id,
    parent_root_run_id=f"goal-{suffix}",
    task_key=f"task-{suffix}",
    child_chat_id=child_id,
    provider="claude",
    model="claude-sonnet-4-6",
    effort="high",
    scope="write",
    cwd="/data/platform",
    prompt_sha256=hashlib.sha256(suffix.encode()).hexdigest(),
    notify_parent_on_complete=notify,
    source_work_id=attached_source_work_id,
    source_work_status=(
      source_work_status
      if source_work_status is not None
      else "completed" if attached_source_work_id else None
    ),
    source_work_result=(
      f"source result {suffix}" if source_work_status is not None else None
    ),
    created_at=created_at,
  ))
  if child_status is not None:
    db.add(models.ChatRun(
      id=f"child-run-{suffix}",
      root_run_id=f"child-run-{suffix}",
      chat_id=child_id,
      status=child_status,
      provider="claude",
      started_at=created_at,
      ended_at=(created_at if child_status != "running" else None),
    ))


def test_activity_route_merges_same_time_events_without_sibling_direct_leaks(
  client, auth, db,
):
  stamp = datetime(2026, 9, 9, 2, 15)
  db.add_all([
    create_chat(id="activity-self", title="Self", messages=[]),
    create_chat(id="activity-peer", title="Peer", messages=[]),
    create_chat(id="activity-sibling", title="Sibling", messages=[]),
    create_chat(id="activity-other", title="Other", messages=[]),
  ])
  db.add(models.ChatRun(
    id="activity-parent-run",
    root_run_id="activity-goal",
    chat_id="activity-self",
    status="completed",
    provider="claude",
    started_at=stamp,
    ended_at=stamp,
  ))
  db.add_all([
    models.AgentCoordinationMessage(
      id="z-visible", room_kind="workspace", room_id="owner",
      from_chat_id="activity-peer", to_chat_id="activity-self",
      kind="finding", delivery="next_turn", body="visible inbound",
      created_at=stamp,
    ),
    models.AgentCoordinationMessage(
      id="a-visible", room_kind="workspace", room_id="owner",
      from_chat_id="activity-self", to_chat_id="activity-peer",
      kind="note", delivery="next_turn", body="visible outbound",
      created_at=stamp,
    ),
    models.AgentCoordinationMessage(
      id="zz-hidden-direct", room_kind="workspace", room_id="owner",
      from_chat_id="activity-sibling", to_chat_id="activity-other",
      kind="note", delivery="next_turn", body="must stay hidden",
      created_at=stamp,
    ),
  ])
  _helper(
    db,
    suffix="same-time",
    parent_chat_id="activity-self",
    created_at=stamp,
    attached_source_work_id="contribution-job-not-owner-goal",
  )
  _helper(
    db,
    suffix="other-parent",
    parent_chat_id="activity-other",
    created_at=stamp,
  )
  db.commit()

  first = client.get(
    "/api/chats/activity-self/activity?limit=2", headers=auth,
  )
  assert first.status_code == 200, first.text
  first_page = first.json()
  assert [item["id"] for item in first_page["events"]] == [
    "peer:z-visible", "peer:a-visible",
  ]
  assert first_page["next_before"]
  assert first_page["events"][0]["message_id"] == "z-visible"
  assert first_page["events"][0]["type"] == "peer_message"

  second = client.get(
    "/api/chats/activity-self/activity",
    params={"limit": 2, "before": first_page["next_before"]},
    headers=auth,
  )
  assert second.status_code == 200, second.text
  second_page = second.json()
  assert [item["id"] for item in second_page["events"]] == [
    "delegation:helper-same-time:running",
  ]
  helper = second_page["events"][0]
  assert helper == {
    "id": "delegation:helper-same-time:running",
    "type": "helper_result",
    "created_at": stamp.isoformat(),
    "delegation_id": "helper-same-time",
    "task_key": "task-same-time",
    "title": "Child same-time",
    "provider": "claude",
    "model": "claude-sonnet-4-6",
    "started_at": stamp.isoformat(),
    "duration_ms": 0,
    "activity": None,
    "status": "completed",
    "child_chat_id": "child-same-time",
    "source_work_id": "goal-same-time",
    "consumption": "available",
    "display_position": None,
  }
  assert second_page["next_before"] is None
  all_ids = {
    item["id"] for item in [*first_page["events"], *second_page["events"]]
  }
  assert "peer:zz-hidden-direct" not in all_ids
  assert "delegation:helper-other-parent:running" not in all_ids


def test_terminal_inline_helper_without_acceptance_evidence_is_unknown(
  client, auth, db,
):
  stamp = datetime(2026, 9, 9, 3, 0)
  db.add(create_chat(id="inline-parent", title="Inline", messages=[]))
  _helper(
    db,
    suffix="inline-history",
    parent_chat_id="inline-parent",
    created_at=stamp,
    notify=False,
  )
  db.commit()

  response = client.get("/api/chats/inline-parent/activity", headers=auth)
  assert response.status_code == 200, response.text
  event = response.json()["events"][0]
  assert event["consumption"] == "unknown"
  assert "body" not in event  # the result is read in the helper's conversation


def test_disconnected_blocking_attachment_claim_does_not_imply_incorporation(
  client, auth, db,
):
  from app.delegations import claim_inline_delegation_observation

  stamp = datetime(2026, 9, 9, 3, 10)
  db.add(create_chat(id="claimed-parent", title="Claimed", messages=[]))
  _helper(
    db,
    suffix="claimed-inline",
    parent_chat_id="claimed-parent",
    created_at=stamp,
    child_status="running",
  )
  db.commit()

  row = db.get(models.Delegation, "helper-claimed-inline")
  assert claim_inline_delegation_observation(db, row) == "inline"
  # The blocking caller disconnects after claiming the inline channel. The
  # helper then finishes, but no agent response commits that result.
  run = db.get(models.ChatRun, "child-run-claimed-inline")
  run.status = "completed"
  run.ended_at = stamp
  db.commit()

  response = client.get("/api/chats/claimed-parent/activity", headers=auth)
  assert response.status_code == 200, response.text
  event = response.json()["events"][0]
  assert event["consumption"] == "unknown"
  assert db.get(
    models.Delegation, "helper-claimed-inline",
  ).incorporated_run_id is None


def test_source_only_activity_uses_the_derived_status_terminal_contract(
  client, auth, db,
):
  stamp = datetime(2026, 9, 9, 3, 20)
  db.add(create_chat(id="source-only-parent", title="Source", messages=[]))
  _helper(
    db,
    suffix="source-review",
    parent_chat_id="source-only-parent",
    created_at=stamp,
    attached_source_work_id="source-review-work",
    child_status=None,
    source_work_status="needs_review",
  )
  _helper(
    db,
    suffix="source-fake-terminal",
    parent_chat_id="source-only-parent",
    created_at=stamp,
    attached_source_work_id="source-fake-terminal-work",
    child_status=None,
    source_work_status="completed",
  )
  db.commit()

  response = client.get("/api/chats/source-only-parent/activity", headers=auth)
  assert response.status_code == 200, response.text
  # Every helper has its one row; only the derived terminal contract settles it.
  events = {event["delegation_id"]: event for event in response.json()["events"]}
  assert events["helper-source-review"] == {
    "id": "delegation:helper-source-review:running",
    "type": "helper_result",
    "created_at": stamp.isoformat(),
    "delegation_id": "helper-source-review",
    "task_key": "task-source-review",
    "title": "Child source-review",
    "provider": "claude",
    "model": "claude-sonnet-4-6",
    "started_at": stamp.isoformat(),
    "duration_ms": None,
    "activity": None,
    "status": "needs_review",
    "child_chat_id": "child-source-review",
    "source_work_id": "goal-source-review",
    "consumption": "unknown",
    "display_position": None,
  }
  # Retired source work settled without a run keeps its stored outcome.
  assert events["helper-source-fake-terminal"]["status"] == "completed"


def test_activity_route_requires_exact_chat_access_and_valid_cursor(
  client, auth, db,
):
  db.add(create_chat(id="activity-auth", title="Authorized", messages=[]))
  db.commit()

  path = "/api/chats/activity-auth/activity"
  assert client.get(path).status_code == 401
  assert client.get(path, params={"before": "not-a-cursor"}, headers=auth).status_code == 422
  assert client.get(path, params={"limit": 101}, headers=auth).status_code == 422
  assert client.get("/api/chats/missing/activity", headers=auth).status_code == 404


def test_a_settled_helper_keeps_its_launch_position(db):
  import asyncio
  from app.activity_position import record_activity_position
  from app.broadcast import ChatBroadcast
  from app.chat_activity import chat_activity_page
  from app.chat_event_sink import ChatEventSink, register_active_sink, unregister_active_sink
  from app.delegations import wake_parent_after_child_settled

  parent_id = 'helper-position-parent'
  db.add(create_chat(id=parent_id, messages=[]))
  _helper(db, suffix='position', parent_chat_id=parent_id,
          created_at=datetime(2026, 9, 9), notify=False)
  db.commit()
  sink = ChatEventSink(ChatBroadcast(parent_id), chat_id=parent_id)
  register_active_sink(parent_id, sink)
  try:
    sink.publish({'type': 'text', 'content': 'before'})
    record_activity_position(db, parent_id, 'delegation:helper-position:running')
    db.commit()
    sink.publish({'type': 'text', 'content': ' after the launch'})
    asyncio.run(wake_parent_after_child_settled('child-position'))
    db.expire_all()
    event = chat_activity_page(db, parent_id)['events'][0]
    assert event['status'] == 'completed'
    assert event['display_position'] == {
      'assistant_message_id': sink.assistant_message_id,
      'block_index': 0, 'text_offset': 6,
    }
    assert list(transcript_rows.history(db.get(models.Chat, parent_id))) == []
  finally:
    unregister_active_sink(parent_id, sink)


def test_only_restart_interruptions_carry_the_restart_timestamp(db):
  from app.chat_activity import chat_activity_page

  parent_id = "restart-interruption-parent"
  stamp = datetime(2026, 12, 9, 17, 30)
  db.add(create_chat(id=parent_id, messages=[]))
  for reason in ("server_restart", "restart_drain", "host_lost"):
    _helper(db, suffix=reason, parent_chat_id=parent_id, child_status="interrupted", created_at=stamp)
  db.flush()
  for reason in ("server_restart", "restart_drain", "host_lost"):
    db.get(models.ChatRun, f"child-run-{reason}").end_reason = reason
  db.commit()
  events = {item["delegation_id"]: item for item in chat_activity_page(db, parent_id)["events"]}
  assert events["helper-server_restart"]["restart_interrupted_at"] == stamp.isoformat()
  assert events["helper-restart_drain"]["restart_interrupted_at"] == stamp.isoformat()
  assert "restart_interrupted_at" not in events["helper-host_lost"]


def test_a_helper_parked_at_startup_reports_its_park_not_the_later_sweep(db):
  """The drain parks the parent cleanly, but the child falls back to startup,
  which parks it with no end. The sweep later refuses to resume it and marks
  it interrupted, filling the end then; the card needs the original park."""
  import time

  from app.chat_activity import chat_activity_page
  from app.chat_writer import ReconcileStartupChat, ResolvePark, get_writer
  from app.database import SessionLocal
  from app.timeutil import now_naive_utc

  parent_id = "startup-park-parent"
  launched = datetime(2026, 12, 9, 17, 0)
  db.add(create_chat(id=parent_id, messages=[]))
  db.add(models.ChatRun(
    id="parent-drained", root_run_id="parent-drained", chat_id=parent_id, status="parked",
    park_reason="restart", provider="claude", started_at=launched, ended_at=launched,
  ))
  _helper(db, suffix="startup", parent_chat_id=parent_id, child_status="running", created_at=launched)
  db.commit()
  child_run = "child-run-startup"
  get_writer().submit(ReconcileStartupChat(
    chat_id="child-startup", messages=transcript_rows.read_all(db, db.get(models.Chat, "child-startup")),
    running_run_ids=(child_run,), restart_run_id=child_run, recovered_at=now_naive_utc(),
  )).result(timeout=5)
  with SessionLocal() as session:
    parked = session.get(models.ChatRun, child_run)
    assert (parked.status, parked.park_reason, parked.ended_at) == ("parked", "restart", None)
    observed = session.query(models.ChatRunUpdate.observed_at).filter_by(
      chat_run_id=child_run, status="parked",
    ).scalar()
  time.sleep(0.02)
  assert get_writer().submit(ResolvePark(chat_id="child-startup", run_token=child_run)).result(timeout=5)
  db.expire_all()
  swept = db.get(models.ChatRun, child_run)
  assert (swept.status, swept.end_reason) == ("interrupted", "restart_drain")
  assert swept.ended_at.replace(tzinfo=None) > observed, "the sweep filled a later end"
  [event] = chat_activity_page(db, parent_id)["events"]
  assert event["restart_interrupted_at"] == observed.isoformat()


def test_a_helper_settled_before_launch_rows_keeps_its_recorded_place(db):
  from app.chat_activity import chat_activity_page

  parent_id = 'helper-legacy-parent'
  db.add(create_chat(id=parent_id, messages=[]))
  _helper(db, suffix='legacy', parent_chat_id=parent_id,
          created_at=datetime(2026, 9, 9), notify=False)
  db.add(models.ChatActivityPosition(
    chat_id=parent_id, event_id='delegation:helper-legacy:completed',
    position={'assistant_message_id': 'old-answer', 'block_index': 2},
  ))
  db.commit()
  event = chat_activity_page(db, parent_id)['events'][0]
  assert event['id'] == 'delegation:helper-legacy:running'
  assert event['display_position'] == {'assistant_message_id': 'old-answer', 'block_index': 2}


def test_unstarted_retired_source_work_settles_on_startup_repair(db):
  import asyncio

  from app import chat_activity, delegations

  stamp = datetime(2026, 9, 9, 3, 30)
  db.add(create_chat(id="retired-source-parent", title="Source", messages=[]))
  for status in ("accepted", "retrying"):
    _helper(
      db,
      suffix=f"retired-{status}",
      parent_chat_id="retired-source-parent",
      created_at=stamp,
      attached_source_work_id=f"retired-{status}-work",
      child_status=None,
      source_work_status=status,
    )
  db.commit()
  rows = db.query(models.Delegation).filter(
    models.Delegation.parent_chat_id == "retired-source-parent",
  ).all()
  for row in rows:
    row.startup_prompt = "prepare the contribution"
  # The active-chat slot is unique, so only one row can hold it.
  rows[0].source_work_active_chat_id = "retired-source-parent"
  db.commit()
  assert all(
    delegations.derived_status(db, row)[0] in delegations.ACTIVE_DELEGATION_STATUSES
    for row in rows
  )

  assert asyncio.run(delegations.reconcile_unstarted_delegations()) == 0
  db.expire_all()

  for row in rows:
    status, run, result = delegations.derived_status(db, row)
    assert (status, run) == ("needs_review", None)
    assert result == delegations.RETIRED_SOURCE_WORK_RESULT
    assert row.startup_prompt is None and row.source_work_active_chat_id is None
    assert delegations.active_delegation_ids_for_app(db, row.app_id) == []
  page = chat_activity.chat_activity_page(db, "retired-source-parent")
  statuses = {e["delegation_id"]: e["status"] for e in page["events"]}
  assert statuses == {
    "helper-retired-accepted": "needs_review",
    "helper-retired-retrying": "needs_review",
  }
  # Idempotent: a second repair pass changes nothing.
  assert delegations.retire_unstarted_source_work(db) == 0


def test_retired_source_work_completed_without_start_stays_settled(db):
  """The old reconciler's no-run "completed" is history, not a working helper."""
  from app import chat_activity, delegations

  stamp = datetime(2026, 9, 9, 3, 40)
  db.add(create_chat(id="retired-done-parent", title="Source", messages=[]))
  _helper(
    db,
    suffix="retired-done",
    parent_chat_id="retired-done-parent",
    created_at=stamp,
    attached_source_work_id="retired-done-work",
    child_status=None,
    source_work_status="completed",
  )
  db.commit()
  row = db.get(models.Delegation, "helper-retired-done")

  assert delegations.derived_status(db, row)[0] == "completed"
  assert delegations.active_delegation_ids_for_app(db, row.app_id) == []
  page = chat_activity.chat_activity_page(db, "retired-done-parent")
  event = page["events"][0]
  assert (event["status"], event["delegation_id"]) == ("completed", "helper-retired-done")
  # Startup repair leaves a settled outcome alone.
  assert delegations.retire_unstarted_source_work(db) == 0
