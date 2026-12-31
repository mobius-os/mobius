"""The drawer's chat list costs what is live, not what has ever happened.

Every finished chat, helper, wait and Goal stays in the database. A read that
visits them gets slower each week without any code changing, so these checks
compare the same request over a short and a long history. They count the
database's own steps, which do not depend on the machine or its load.
"""
import uuid
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import event, insert, select

from app import delegations, models
from app.chat_writer import create_chat
from app.routes.chats import list_chats

BASE = datetime(2026, 1, 1, 12, 0, 0)
STEPS_PER_TICK = 50


def _finished_history(db, count):
  """``count`` owner chats, each with a Goal, a wait and two helpers, all over."""
  chats, goals, waits, runs, helpers, failures = [], [], [], [], [], []
  offset = db.query(models.Chat).count()
  for index in range(offset, offset + count):
    at = BASE + timedelta(minutes=index)
    chat_id, goal_id = str(uuid.uuid4()), str(uuid.uuid4())
    root = f"root-{chat_id}"
    chats.append({"id": chat_id, "title": "Done", "activity_at": at,
                  "agent_settings_json": {"model": "claude-sonnet-4-5"}})
    runs.append({"id": root, "chat_id": chat_id, "status": "completed",
                 "started_at": at, "goal_id": goal_id})
    goals.append({"id": goal_id, "chat_id": chat_id, "objective": "Done", "status": "completed"})
    waits.append({"id": str(uuid.uuid4()), "chat_id": chat_id, "description": "Done",
                  "kind": "timer", "status": "met", "deadline_at": at, "next_check_at": at,
                  "resume_delivered_at": at, "result_disposition": "delivered"})
    for helper in range(2):
      child = str(uuid.uuid4())
      chats.append({"id": child, "title": "Helper", "activity_at": at,
                    "agent_settings_json": {"drawer_hidden": True}})
      runs.append({"id": f"run-{child}", "chat_id": child, "status": "completed",
                   "started_at": at, "goal_id": None})
      helpers.append({
        "id": str(uuid.uuid4()), "parent_chat_id": chat_id, "parent_root_run_id": root,
        "goal_id": goal_id, "task_key": f"helper-{helper}", "child_chat_id": child,
        "provider": "claude", "scope": "write", "cwd": "/data", "prompt_sha256": "0" * 64,
        "notify_parent_on_complete": True, "delivered_run_id": f"run-{child}",
      })
    failures.append({"chat_id": chat_id, "run_id": root, "failed_at": at, "unseen": False})
  for model, rows in (
    (models.Chat, chats), (models.ChatRun, runs), (models.ChatGoal, goals),
    (models.ChatWait, waits), (models.Delegation, helpers),
    (models.ChatFailureActivity, failures),
  ):
    db.execute(insert(model), rows)
  db.commit()


def _work(db, read):
  """``read``'s answer, with the database steps and queries it took."""
  ticks, queries = [0], [0]

  def tick():
    ticks[0] += 1

  def query(*_args):
    queries[0] += 1

  driver = db.connection().connection.driver_connection
  driver.set_progress_handler(tick, STEPS_PER_TICK)
  event.listen(db.get_bind(), "before_cursor_execute", query)
  try:
    answer = read()
  finally:
    event.remove(db.get_bind(), "before_cursor_execute", query)
    driver.set_progress_handler(None, 0)
  return answer, ticks[0] * STEPS_PER_TICK, queries[0]


def _first_page(db):
  return list_chats(
    include_app_chats=False, ids=None, limit=60, cursor=None, archived=False,
    _=None, principal=SimpleNamespace(browser=None), db=db,
  )


@pytest.mark.parametrize("read", [
  _first_page,
  delegations.background_helper_chat_ids,
  lambda db: delegations._wake_recovery_groups(db, after=None, batch_size=16),
], ids=["drawer list", "waiting on helpers", "helper result sweep"])
def test_ten_times_the_finished_work_costs_a_chat_list_read_nothing_more(db, read):
  _finished_history(db, 100)
  read(db)
  _, short_steps, short_queries = _work(db, lambda: read(db))
  _finished_history(db, 900)

  _, long_steps, long_queries = _work(db, lambda: read(db))

  assert long_queries == short_queries
  # Not equal to the step: which rows a page lands on varies a little.
  assert long_steps <= 1.2 * short_steps + STEPS_PER_TICK, (short_steps, long_steps)


def test_a_helpers_newest_run_is_kept_for_every_way_a_run_or_helper_is_written(db):
  """Results owed are found by it, so one missed write would lose a result."""
  def helper(name, *, runs_first=False):
    parent, child = f"parent-{name}", f"child-{name}"
    db.add_all([create_chat(id=parent, messages=[]), create_chat(id=child, messages=[])])
    db.commit()
    row = models.Delegation(
      id=name, parent_chat_id=parent, parent_root_run_id="root", task_key=name,
      child_chat_id=child, provider="claude", scope="write", cwd="/data",
      prompt_sha256="0" * 64, notify_parent_on_complete=True,
    )
    if runs_first:
      db.execute(insert(models.ChatRun), run(child, "early", 1))
    db.add(row)
    db.commit()
    return child

  def run(chat_id, run_id, minute):
    return {"id": run_id, "chat_id": chat_id, "status": "completed",
            "started_at": BASE + timedelta(minutes=minute)}

  def newest(name):
    return db.scalar(select(models.Delegation.latest_run_id).where(models.Delegation.id == name))

  child = helper("a")
  assert newest("a") is None
  db.add(models.ChatRun(**run(child, "run-2", 2)))
  db.commit()
  assert newest("a") == "run-2"
  # An older run written later is still older, and ids break a tie.
  db.execute(insert(models.ChatRun), [run(child, "run-1", 1), run(child, "run-3", 2)])
  assert newest("a") == "run-3"
  db.query(models.ChatRun).filter_by(id="run-1").update({"started_at": BASE + timedelta(minutes=9)})
  assert newest("a") == "run-1"
  db.delete(db.get(models.ChatRun, "run-1"))
  db.commit()
  assert newest("a") == "run-3"

  helper("b", runs_first=True)
  assert newest("b") == "early"
  assert newest("a") == "run-3"
