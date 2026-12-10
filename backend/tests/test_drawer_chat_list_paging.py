"""The drawer chat list is bounded: one page of Recents plus what must show.

The shell reads the first page and the always-shown chats (pins, and anything
running, waiting on the owner, handing off or failed) on every revalidation,
and pages further back only as the owner scrolls. Archived chats page
separately. The cursor header names where a page ended so the shell knows
which part of the list each answer covered.
"""
import uuid
from datetime import UTC, datetime, timedelta

from sqlalchemy import event, text

from app import models, schema_migrations
from app import owner_input_requests as requests
from app.chat_writer import create_chat
from app.routes.chats import CHAT_LIST_NEXT_CURSOR_HEADER

BASE = datetime(2026, 1, 1, 12, 0, 0)


def _chat(db, *, minutes, title=None, **fields):
  chat_id = str(uuid.uuid4())
  settings = fields.pop("agent_settings_json", {"model": "claude-sonnet-4-5"})
  row = create_chat(
    id=chat_id, title=title or f"Chat {minutes}",
    messages=[{"role": "user", "content": "hello"}],
    agent_settings_json=settings,
  )
  row.activity_at = BASE + timedelta(minutes=minutes)
  for name, value in fields.items():
    setattr(row, name, value)
  db.add(row)
  db.commit()
  return chat_id


def _page(client, auth, **params):
  response = client.get("/api/chats", headers=auth, params=params)
  assert response.status_code == 200, response.text
  return [row["id"] for row in response.json()], response.headers.get(CHAT_LIST_NEXT_CURSOR_HEADER)


def test_recents_pages_follow_drawer_order_without_gaps_or_repeats(client, auth, db):
  newest_first = [_chat(db, minutes=minute) for minute in range(7)][::-1]
  # A legacy backfill stored this stamp without fractional seconds; paging
  # compares the stored text the list sorts by, so it is still read once.
  db.execute(text(
    "UPDATE chats SET activity_at = '2026-01-01 12:03:00' WHERE id = :id"
  ), {"id": newest_first[3]})
  db.commit()

  seen, cursor = _page(client, auth, limit=3)
  assert seen == newest_first[:3]
  assert cursor is not None and cursor.endswith(f"|{newest_first[2]}")
  while cursor is not None:
    more, cursor = _page(client, auth, limit=3, cursor=cursor)
    seen.extend(more)

  assert seen == newest_first


def test_first_read_adds_every_chat_that_must_show_wherever_it_sits(client, auth, db):
  pinned = _chat(db, minutes=0, pinned_at=BASE)
  running = _chat(db, minutes=1)
  db.add(models.ChatRun(id=str(uuid.uuid4()), chat_id=running, status="running"))
  failed = _chat(db, minutes=2)
  db.add(models.ChatFailureActivity(
    chat_id=failed, run_id="failed-run", failed_at=datetime.now(UTC),
    activity_version=1, unseen=True,
  ))
  asking = _chat(db, minutes=3, pending_question_id="q-old")
  archived_asking = _chat(db, minutes=4, archived_at=BASE, pending_question_id="q-filed")
  requesting = _chat(db, minutes=5)
  request, _ = requests.record_request(
    db, chat_id=requesting, run_id=None, goal_id=None, key="ship",
    spec={"prompt": "Ship the release today?"},
  )
  request.shown_revision = request.revision
  recent = [_chat(db, minutes=10 + minute) for minute in range(3)][::-1]
  db.commit()

  first, cursor = _page(client, auth, limit=2)

  assert first[0] == pinned, "pinned chats lead in drawer order"
  assert set(first) == {
    pinned, running, failed, asking, archived_asking, requesting, *recent[:2],
  }
  assert cursor.endswith(f"|{recent[1]}")
  # Continuing pages carry Recents only: the always-shown rows came first.
  rest, cursor = _page(client, auth, limit=50, cursor=cursor)
  assert rest == [recent[2], requesting, asking, failed, running]
  assert cursor is None


def test_unseen_failures_on_hidden_chats_stay_out_of_the_first_read(client, auth, db):
  from app import chat_failure_activity

  hidden = _chat(db, minutes=0, agent_settings_json={"drawer_hidden": True})
  shown = _chat(db, minutes=1)
  for chat_id in (hidden, shown):
    db.add(models.ChatFailureActivity(
      chat_id=chat_id, run_id=f"run-{chat_id}", failed_at=datetime.now(UTC),
      activity_version=1, unseen=True,
    ))
  db.commit()

  # Helper chats collect unseen failures the owner never opens, so only the
  # normally shown ones are added to the first read; the value itself is
  # reported for every chat.
  assert chat_failure_activity.drawer_unseen_chat_ids(db) == {shown}
  assert chat_failure_activity.unseen_versions(db) == {hidden: 1, shown: 1}
  assert chat_failure_activity.unseen_versions(db, [hidden]) == {hidden: 1}
  first, _ = _page(client, auth, limit=5)
  assert first == [shown]
  roster = client.get("/api/chats", headers=auth, params={"include_app_chats": "true"})
  assert {row["id"]: row.get("unseen_failure_version") for row in roster.json()} == {
    hidden: 1, shown: 1,
  }


def test_a_hidden_waiting_chat_keeps_its_failure_badge_on_every_read(client, auth, db):
  asking = _chat(
    db, minutes=0, pending_question_id="q-hidden",
    agent_settings_json={"drawer_hidden": True},
  )
  db.add(models.ChatFailureActivity(
    chat_id=asking, run_id="failed-run", failed_at=datetime.now(UTC),
    activity_version=3, unseen=True,
  ))
  db.commit()

  first = client.get("/api/chats", headers=auth, params={"limit": 5}).json()
  by_id = client.get("/api/chats", headers=auth, params={"ids": [asking]}).json()

  assert [row["id"] for row in first] == [asking]
  assert first[0]["unseen_failure_version"] == by_id[0]["unseen_failure_version"] == 3


def test_a_quiet_candidate_outside_page_one_waits_for_its_own_page(client, auth, db):
  # A stopped Goal with no deferred hold is a loose attention candidate; once
  # its handoff reads "none" it is an ordinary Recents row, not an extra.
  stopped = _chat(db, minutes=0)
  db.add(models.ChatGoal(
    id=str(uuid.uuid4()), chat_id=stopped, objective="Ship it", status="stopped",
  ))
  recent = [_chat(db, minutes=10 + minute) for minute in range(3)][::-1]
  db.commit()

  first, cursor = _page(client, auth, limit=2)
  assert first == recent[:2]
  rest, cursor = _page(client, auth, limit=5, cursor=cursor)
  assert rest == [recent[2], stopped] and cursor is None


def test_archived_chats_page_separately_by_archive_time(client, auth, db):
  live = _chat(db, minutes=30)
  filed = [
    _chat(db, minutes=minute, archived_at=BASE + timedelta(days=minute))
    for minute in range(3)
  ][::-1]

  recents, _ = _page(client, auth)
  assert recents == [live]

  first, cursor = _page(client, auth, archived="true", limit=2)
  assert first == filed[:2]
  rest, cursor = _page(client, auth, archived="true", limit=2, cursor=cursor)
  assert rest == [filed[2]] and cursor is None


def test_a_page_reads_past_hidden_chats_to_fill_itself(client, auth, db):
  visible = []
  for minute in range(0, 300, 3):
    visible.append(_chat(db, minutes=minute))
    _chat(db, minutes=minute + 1, agent_settings_json={"drawer_hidden": True})
    _chat(db, minutes=minute + 2, agent_settings_json={"drawer_hidden": True})

  first, cursor = _page(client, auth, limit=60)

  assert first == visible[::-1][:60]
  assert cursor is not None


def test_a_hidden_chat_waiting_on_the_owner_survives_paging(client, auth, db):
  # A normally hidden chat that asks the owner is listed (listed_in_owner_drawer):
  # the first read includes it wherever it sits, and the page that covers its
  # position returns it too, so the shell never drops it as no longer listed.
  asking = _chat(
    db, minutes=0, pending_question_id="q-hidden",
    agent_settings_json={"drawer_hidden": True},
  )
  quiet = _chat(db, minutes=1, agent_settings_json={"drawer_hidden": True})
  recent = [_chat(db, minutes=10 + minute) for minute in range(3)][::-1]

  first, cursor = _page(client, auth, limit=2)
  assert first[:2] == recent[:2] and set(first[2:]) == {asking}
  rest, cursor = _page(client, auth, limit=2, cursor=cursor)
  assert rest == [recent[2], asking] and cursor is None
  assert quiet not in first + rest


def test_a_malformed_cursor_is_refused(client, auth):
  for cursor in ("not-a-cursor", "2026-01-01T00:00:00|", "yesterday|abc"):
    response = client.get("/api/chats", headers=auth, params={"cursor": cursor})
    assert response.status_code == 422, cursor


def test_the_app_roster_stays_complete_and_unpaged(client, auth, db):
  ids = {_chat(db, minutes=minute) for minute in range(5)}
  hidden = _chat(db, minutes=9, agent_settings_json={"drawer_hidden": True})

  response = client.get(
    "/api/chats", headers=auth, params={"include_app_chats": "true", "limit": 2},
  )

  assert response.status_code == 200
  assert ids | {hidden} <= {row["id"] for row in response.json()}
  assert CHAT_LIST_NEXT_CURSOR_HEADER not in response.headers


def test_drawer_page_reads_only_the_covering_index(client, auth, db):
  for minute in range(5):
    _chat(db, minutes=minute)
  schema_migrations._add_chat_archive(db.get_bind())
  statements = []

  def capture(_conn, _cursor, statement, parameters, _context, _many):
    if "FROM chats" in statement and "ORDER BY" in statement:
      statements.append((statement, parameters))

  event.listen(db.get_bind(), "before_cursor_execute", capture)
  try:
    _, cursor = _page(client, auth, limit=2)
    _page(client, auth, limit=2, cursor=cursor)
  finally:
    event.remove(db.get_bind(), "before_cursor_execute", capture)

  assert statements
  for statement, parameters in statements:
    plan = db.connection().exec_driver_sql(
      f"EXPLAIN QUERY PLAN {statement}", parameters,
    ).fetchall()
    assert any("COVERING INDEX ix_chats_drawer_v2" in row[-1] for row in plan), (
      statement, plan,
    )


def test_every_runner_handle_writer_holds_the_lock_the_drawer_reads_under():
  # The drawer reads alive chat ids from a worker thread under the admission
  # lock, so turn-end and delete cleanup must write under it too.
  import threading

  from app.runner_registry import RunnerRegistry

  class RecordingLock:
    def __init__(self):
      self.inner = threading.Lock()
      self.entered = 0

    def __enter__(self):
      self.entered += 1
      return self.inner.__enter__()

    def __exit__(self, *exc):
      return self.inner.__exit__(*exc)

  registry = RunnerRegistry()
  for cleanup in (registry.forget, registry.mark_deleted):
    lock = registry._admission_lock = RecordingLock()
    cleanup("chat-1")
    assert lock.entered == 1, cleanup.__name__
