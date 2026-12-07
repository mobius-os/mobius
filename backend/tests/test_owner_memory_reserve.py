"""Memory pressure never takes the owner's own room to work and recover.

Helper, delegated, scheduled and automatic turns stop starting earlier than
a turn the owner started, leaving a reserve sized for one owner turn; and
when memory still runs out, the kernel kills background agent processes
before the owner's chat, and the owner's chat before the server.
"""

import logging
import subprocess

import pytest

import app.chat as chat_mod
from app import agent_admission, models, process_groups
from app.agent_admission import AgentTurnDeferred, TurnStartHolds, require_agent_turn_admission
from app.chat_writer import create_chat
from app.resource_pressure import GIB, assess_memory_pressure, owner_memory_reserve_bytes
from app.timeutil import now_naive_utc


@pytest.fixture(autouse=True)
def _isolated_start_holds(monkeypatch):
  monkeypatch.setattr(agent_admission, "START_HOLDS", TurnStartHolds())


def _status(working_set_ratio: float, limit: int = 10 * GIB) -> dict:
  memory = assess_memory_pressure({
    "available": True,
    "working_set_bytes": int(limit * working_set_ratio),
    "limit_bytes": limit,
  })
  return {
    "facts": {"disk": {"free_bytes": 8 * GIB}},
    "pressure": {"disk": {"state": "normal"}, "memory": memory},
  }


def test_owner_reserve_is_one_owner_turn_but_at_most_a_fifth_of_a_small_limit():
  assert owner_memory_reserve_bytes(10 * GIB) == 1 * GIB
  assert owner_memory_reserve_bytes(64 * GIB) == 1 * GIB
  assert owner_memory_reserve_bytes(4 * GIB) == int(0.8 * GIB)


@pytest.mark.parametrize(("limit", "background_at"), [
  (10 * GIB, 0.80),
  (4 * GIB, 0.70),
])
def test_background_line_sits_the_owner_reserve_below_critical(limit, background_at):
  memory = _status(0.5, limit)["pressure"]["memory"]
  assert memory["critical_at_ratio"] == 0.90
  assert memory["background_at_ratio"] == pytest.approx(background_at)


@pytest.mark.asyncio
async def test_owner_turn_starts_where_a_helper_turn_waits_for_memory():
  status = _status(0.85)

  with pytest.raises(AgentTurnDeferred) as waiting:
    await require_agent_turn_admission("/data", status_reader=lambda _path: status)
  assert waiting.value.resource == "memory"
  assert "background turn" in str(waiting.value)
  assert "your own messages keep room" in str(waiting.value)
  assert "pauses at 80%" in str(waiting.value)

  hold = await require_agent_turn_admission(
    "/data", status_reader=lambda _path: status, owner_turn=True,
  )
  hold.release()


@pytest.mark.asyncio
async def test_owner_turn_still_waits_at_the_critical_line():
  with pytest.raises(AgentTurnDeferred, match="pauses at 90%") as waiting:
    await require_agent_turn_admission(
      "/data", status_reader=lambda _path: _status(0.92), owner_turn=True,
    )
  assert "background turn" not in str(waiting.value)


def _run(db, run_id, chat_id, *, owner_input=True, reason=None, supersedes=None):
  control = {"reason": reason, "control_id": run_id} if reason else None
  if supersedes:
    control["supersedes_run_token"] = supersedes
  run = models.ChatRun(
    id=run_id, root_run_id=run_id, chat_id=chat_id, status="running",
    provider="claude", started_at=now_naive_utc(),
    # Every superseding retry copies owner_input_at, so it is set here too.
    owner_input_at=now_naive_utc() if owner_input else None,
    continuation_json=control,
  )
  db.add(run)
  db.commit()
  return run


def test_only_the_owners_own_top_level_turns_are_owner_turns(db):
  db.add(create_chat(id="top", title="Top", provider="claude", messages=[]))
  db.add(create_chat(id="helper", title="Helper", provider="claude", messages=[]))
  db.flush()
  db.add(models.Delegation(
    id="d1", app_id=None, parent_chat_id="top", parent_root_run_id="r-top",
    task_key="t", child_chat_id="helper", provider="claude", model="m",
    scope="write", cwd="/data", prompt_sha256="0" * 64,
  ))
  db.commit()

  assert chat_mod.owner_started_run(db, _run(db, "r-top", "top"))
  assert chat_mod.owner_started_run(db, _run(db, "r-manual", "top", reason="manual"))

  assert not chat_mod.owner_started_run(db, _run(db, "r-auto", "top", owner_input=False))
  assert not chat_mod.owner_started_run(db, _run(db, "r-goal", "top", reason="goal_settlement"))
  assert not chat_mod.owner_started_run(db, _run(db, "r-limit", "top", reason="usage_limit"))
  # The owner's own message in a helper chat is part of the parent's task.
  assert not chat_mod.owner_started_run(db, _run(db, "r-helper", "helper"))
  assert not chat_mod.owner_started_run(db, None)


@pytest.mark.parametrize("reason", ["memory", "storage", "model_capacity", "compaction"])
def test_an_automatic_retry_is_an_owner_turn_only_when_what_it_replaced_was(db, reason):
  """The owner's message retried after a resource wait, a busy provider or a
  compaction is still that message; the same retry of a generated
  continuation (a Goal settlement, which copies owner_input_at) is not."""
  db.add(create_chat(id="top", title="Top", provider="claude", messages=[]))
  db.commit()
  _run(db, "r-top", "top")
  _run(db, "r-goal", "top", reason="goal_settlement")

  owner_retry = _run(db, "r-retry", "top", reason=reason, supersedes="r-top")
  assert chat_mod.owner_started_run(db, owner_retry)
  # A retry of that retry walks back to the owner's send.
  again = _run(db, "r-again", "top", reason="memory", supersedes="r-retry")
  assert chat_mod.owner_started_run(db, again)

  goal_retry = _run(db, "r-goal-retry", "top", reason=reason, supersedes="r-goal")
  assert not chat_mod.owner_started_run(db, goal_retry)
  orphan = _run(db, "r-orphan", "top", reason=reason)
  assert not chat_mod.owner_started_run(db, orphan)


@pytest.mark.asyncio
async def test_run_chat_admits_and_runs_with_the_turns_origin(monkeypatch):
  seen = {}

  async def admit(_data_dir, **kwargs):
    seen["admission"] = kwargs["owner_turn"]
    return TurnStartHolds().hold()

  async def impl(*_args, **kwargs):
    seen["runner"] = kwargs["owner_turn"]
    return chat_mod.chat_queue.TerminalDisposition.STALE_NO_ACTION

  monkeypatch.setattr(chat_mod, "_run_is_owner_started", lambda *_args: True)
  monkeypatch.setattr(chat_mod, "require_agent_turn_admission", admit)
  monkeypatch.setattr(chat_mod, "_run_chat_impl", impl)
  await chat_mod.run_chat([], chat_id="c-origin", run_token="rt-origin")

  assert seen == {"admission": True, "runner": True}


@pytest.mark.parametrize(("owner_turn", "expected"), [
  (True, process_groups.OWNER_TURN_OOM_SCORE_ADJ),
  (False, process_groups.AGENT_OOM_SCORE_ADJ),
])
def test_agent_cli_group_gets_its_turns_oom_preference(owner_turn, expected):
  """Background agents die first, then the owner's chat; the server keeps the
  container's own value (0), below both."""
  assert 0 < process_groups.OWNER_TURN_OOM_SCORE_ADJ < process_groups.AGENT_OOM_SCORE_ADJ

  leader = subprocess.Popen(["sleep", "30"], start_new_session=True)
  try:
    assert process_groups.lower_process_group_priority(
      leader.pid, logger=logging.getLogger(__name__), label="test",
      oom_score_adj=process_groups.agent_oom_score_adj(owner_turn=owner_turn),
    ) is True
    with open(f"/proc/{leader.pid}/oom_score_adj") as handle:
      assert int(handle.read()) == expected
  finally:
    leader.kill()
    leader.wait()
