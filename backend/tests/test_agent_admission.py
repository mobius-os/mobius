"""Provider turns pause only for measured critical resource pressure."""

import asyncio

import pytest

from app import agent_admission
from app.agent_admission import (
  START_HOLD_SECONDS,
  AgentTurnDeferred,
  TurnStartHolds,
  agent_turn_deferral,
  require_agent_turn_admission,
)
from app.resource_pressure import assess_resource_pressure


@pytest.fixture(autouse=True)
def _isolated_start_holds(monkeypatch):
  """Admitted turns here never end, so keep their holds out of other tests."""
  monkeypatch.setattr(agent_admission, "START_HOLDS", TurnStartHolds())


def _status(state: str, free: int = 512 * 1024 * 1024) -> dict:
  return {
    "facts": {"disk": {"free_bytes": free}},
    "pressure": {"disk": {
      "state": state,
      "critical_below_bytes": 1024 * 1024 * 1024,
    }},
  }


@pytest.mark.asyncio
async def test_unpressured_storage_starts_without_sweeping():
  swept = False

  async def sweep():
    nonlocal swept
    swept = True
    return {}

  await require_agent_turn_admission(
    "/data",
    status_reader=lambda _path: _status("normal", 2 * 1024 * 1024 * 1024),
    scratch_sweeper=sweep,
  )

  assert swept is False


@pytest.mark.asyncio
async def test_unavailable_storage_telemetry_fails_open_without_sweeping():
  swept = False

  async def sweep():
    nonlocal swept
    swept = True
    return {}

  await require_agent_turn_admission(
    "/data",
    status_reader=lambda _path: {
      "facts": {"disk": {"free_bytes": None}},
      "pressure": {"disk": {"state": "unknown"}},
    },
    scratch_sweeper=sweep,
  )

  assert swept is False


@pytest.mark.asyncio
async def test_constrained_storage_starts_without_sweeping():
  swept = False

  async def sweep():
    nonlocal swept
    swept = True
    return {}

  await require_agent_turn_admission(
    "/data",
    status_reader=lambda _path: _status("constrained", 1995 * 1024 * 1024),
    scratch_sweeper=sweep,
  )

  assert swept is False


@pytest.mark.asyncio
async def test_idle_scratch_reclaim_can_restore_critical_admission():
  statuses = iter([
    _status("critical"),
    _status("constrained", 2 * 1024 * 1024 * 1024),
  ])
  sweeps = 0

  async def sweep():
    nonlocal sweeps
    sweeps += 1
    return {"removed": 1, "bytes": 1024}

  await require_agent_turn_admission(
    "/data",
    status_reader=lambda _path: next(statuses),
    scratch_sweeper=sweep,
  )

  assert sweeps == 1


@pytest.mark.asyncio
async def test_persistent_critical_pressure_defers_with_truthful_reason():
  async def sweep():
    return {"removed": 0, "bytes": 0}

  with pytest.raises(
    AgentTurnDeferred,
    match="512 MiB free; safety floor 1024 MiB",
  ):
    await require_agent_turn_admission(
      "/data",
      status_reader=lambda _path: _status("critical"),
      scratch_sweeper=sweep,
    )


@pytest.mark.asyncio
async def test_cleanup_error_still_returns_the_resource_deferral():
  async def sweep():
    raise OSError("scratch disappeared during cleanup")

  with pytest.raises(
    AgentTurnDeferred,
    match="512 MiB free; safety floor 1024 MiB",
  ):
    await require_agent_turn_admission(
      "/data",
      status_reader=lambda _path: _status("critical"),
      scratch_sweeper=sweep,
    )


def _memory_status(
  state: str,
  *signals: str,
  working_set_ratio: float = 0.5,
) -> dict:
  return {
    "facts": {"disk": {"free_bytes": 8 * 1024 * 1024 * 1024}},
    "pressure": {
      "disk": {"state": "normal"},
      "memory": {
        "state": state,
        "working_set_ratio": working_set_ratio,
        "critical_at_ratio": 0.9,
        "reason": {"signals": list(signals)} if signals else None,
      },
    },
  }


@pytest.mark.asyncio
async def test_the_default_status_reader_is_looked_up_when_admission_runs(monkeypatch):
  """Overrides the suite's roomy stub (tests/conftest.py): with no
  ``status_reader``, admission reads the module's ``resource_status`` at call
  time, so production measures and tests never read the host by accident."""
  monkeypatch.setattr(
    agent_admission, "resource_status",
    lambda _path: _memory_status("critical", working_set_ratio=0.94),
  )
  with pytest.raises(AgentTurnDeferred, match="RAM is 94% full"):
    await require_agent_turn_admission("/data")


@pytest.mark.asyncio
async def test_constrained_memory_still_admits_new_turns():
  await require_agent_turn_admission(
    "/data",
    status_reader=lambda _path: _memory_status(
      "constrained", "PSI some avg60 1.8 >= 1.0",
    ),
    scratch_sweeper=None,
  )


@pytest.mark.asyncio
async def test_critical_memory_defers_new_turns_and_names_the_signal():
  """Starting another agent under critical memory invites the OOM killer."""
  async def sweep():
    return {"removed": 0, "bytes": 0}

  with pytest.raises(
    AgentTurnDeferred,
    match=r"RAM is 94% full",
  ):
    await require_agent_turn_admission(
      "/data",
      status_reader=lambda _path: _memory_status(
        "critical",
        "unreclaimable footprint is 94% of the limit (threshold 90%)",
        working_set_ratio=0.94,
      ),
      scratch_sweeper=sweep,
    )

  with pytest.raises(AgentTurnDeferred, match="continues by itself"):
    await require_agent_turn_admission(
      "/data",
      status_reader=lambda _path: _memory_status(
        "critical", working_set_ratio=0.94,
      ),
      scratch_sweeper=sweep,
    )


@pytest.mark.asyncio
async def test_critical_memory_alone_never_sweeps_paused_chats_scratch():
  """Scratch cleanup frees disk, not memory, so memory pressure keeps it."""
  swept = False

  async def sweep():
    nonlocal swept
    swept = True
    return {}

  with pytest.raises(AgentTurnDeferred):
    await require_agent_turn_admission(
      "/data",
      status_reader=lambda _path: _memory_status(
        "critical", working_set_ratio=0.94,
      ),
      scratch_sweeper=sweep,
    )
  assert swept is False


@pytest.mark.asyncio
async def test_psi_only_critical_memory_is_diagnostic_not_an_admission_veto():
  await require_agent_turn_admission(
    "/data",
    status_reader=lambda _path: _memory_status(
      "critical",
      "PSI full avg60 2.0 >= 2.0",
      working_set_ratio=0.5,
    ),
  )


@pytest.mark.asyncio
async def test_warned_storage_override_admits_the_turn_under_storage_pressure():
  await require_agent_turn_admission(
    "/data", owner_overrides=frozenset({"storage"}),
    status_reader=lambda _path: _status("critical"), scratch_sweeper=_no_sweep,
  )
  with pytest.raises(AgentTurnDeferred) as waiting:
    await require_agent_turn_admission(
      "/data", status_reader=lambda _path: _status("critical"),
      scratch_sweeper=_no_sweep,
    )
  assert waiting.value.resource == "storage", "later turns retain normal admission"


async def _no_sweep():
  return {}


@pytest.mark.asyncio
async def test_storage_override_does_not_override_critical_memory():
  status = _status("critical")
  status["pressure"]["memory"] = _memory_status(
    "critical", working_set_ratio=0.94,
  )["pressure"]["memory"]
  with pytest.raises(AgentTurnDeferred) as waiting:
    await require_agent_turn_admission(
      "/data", owner_overrides=frozenset({"storage"}),
      status_reader=lambda _path: status, scratch_sweeper=_no_sweep,
    )
  assert waiting.value.resource == "memory"


@pytest.mark.asyncio
async def test_critical_process_headroom_defers_new_turns_before_the_task_cap():
  """A burst of agents past the thread cap took every route down; wait instead."""
  async def sweep():
    raise AssertionError("scratch cleanup frees no threads")

  status = {
    "facts": {"disk": {"free_bytes": 8 * 1024 * 1024 * 1024}},
    "pressure": {
      "disk": {"state": "normal"},
      "memory": {"state": "normal", "working_set_ratio": 0.4, "critical_at_ratio": 0.9},
      "processes": {"state": "critical", "current_tasks": 870, "limit_tasks": 1000},
    },
  }
  with pytest.raises(AgentTurnDeferred, match=r"870 of its 1000 processes") as raised:
    await require_agent_turn_admission(
      "/data", status_reader=lambda _path: status, scratch_sweeper=sweep,
    )
  assert raised.value.resource == "processes"

  status["pressure"]["processes"]["state"] = "constrained"
  await require_agent_turn_admission(
    "/data", status_reader=lambda _path: status, scratch_sweeper=sweep,
  )


def _tasks_status(current: int, limit: int = 1000) -> dict:
  facts = {
    "disk": {"free_bytes": 8 * 1024 * 1024 * 1024},
    "processes": {"available": True, "current_tasks": current, "limit_tasks": limit},
  }
  return {"facts": facts, "pressure": assess_resource_pressure(facts)}


async def _sweep_frees_no_threads():
  raise AssertionError("scratch cleanup frees no threads")


@pytest.mark.asyncio
async def test_simultaneous_burst_cannot_all_pass_one_pre_burst_task_count():
  """Every turn in a burst reads the same count, taken before any CLI starts.

  Each admitted turn holds a per-turn task budget, so the burst stops short of
  the cap instead of every member seeing 700 of 1000 and starting.
  """
  holds = TurnStartHolds()
  status = _tasks_status(700)
  assert status["pressure"]["processes"]["state"] == "constrained"

  async def admit():
    try:
      return await require_agent_turn_admission(
        "/data", status_reader=lambda _path: status, scratch_sweeper=_sweep_frees_no_threads,
        holds=holds,
      )
    except AgentTurnDeferred as deferred:
      return deferred

  outcomes = await asyncio.gather(*(admit() for _ in range(10)))
  deferred = [o for o in outcomes if isinstance(o, AgentTurnDeferred)]
  admitted = len(outcomes) - len(deferred)
  # 700 + 4 * 40 = 860 crosses the 85% critical ratio.
  assert admitted == 4
  assert {d.resource for d in deferred} == {"processes"}
  assert "700 of its 1000 processes and threads in use and 4 more agent turns still starting" in str(deferred[0])
  assert holds.starting_turns() == 4


@pytest.mark.asyncio
async def test_start_hold_ends_when_its_turn_ends_or_has_had_time_to_start():
  now = [0.0]
  holds = TurnStartHolds(clock=lambda: now[0])
  status = _tasks_status(820)

  async def admit():
    return await require_agent_turn_admission(
      "/data", status_reader=lambda _path: status, scratch_sweeper=_sweep_frees_no_threads,
      holds=holds,
    )

  first = await admit()
  with pytest.raises(AgentTurnDeferred, match="1 more agent turn still starting"):
    await admit()
  first.release()
  first.release()
  assert holds.starting_turns() == 0

  await admit()
  now[0] = START_HOLD_SECONDS
  # By now the measured count includes the started turn; its hold lapses.
  assert holds.starting_turns() == 0
  await admit()


def test_a_slow_copy_stays_counted_until_it_is_made():
  """A copy can outlast the time an agent takes to start, and its agent only
  starts after it."""
  now = [0.0]
  holds = TurnStartHolds(clock=lambda: now[0])
  slow = holds.hold(copy_bytes=500)
  now[0] = START_HOLD_SECONDS * 4
  assert [hold.copy_bytes for hold in holds.starting()] == [500]
  slow.copied()
  now[0] += START_HOLD_SECONDS - 1
  assert [hold.copy_bytes for hold in holds.starting()] == [0]
  now[0] += 1
  assert holds.starting() == []

  stopped = holds.hold(copy_bytes=500)
  stopped.release()
  stopped.copied()
  assert holds.starting() == []


@pytest.mark.asyncio
async def test_resume_check_counts_starting_turns_without_taking_a_hold():
  """The continuation sweep asks before resuming; asking must not reserve."""
  holds = TurnStartHolds()
  status = _tasks_status(820)

  def reader(_path):
    return status

  assert await agent_turn_deferral("/data", status_reader=reader, holds=holds) is None
  assert holds.starting_turns() == 0
  holds.hold()
  waiting = await agent_turn_deferral("/data", status_reader=reader, holds=holds)
  assert waiting is not None and waiting.resource == "processes"


@pytest.mark.asyncio
async def test_unknown_task_cap_never_holds_turns_for_starting_ones():
  """Uncapped hosts fail open even while many turns are starting."""
  holds = TurnStartHolds()
  for _ in range(50):
    holds.hold()
  status = _tasks_status(700, limit=None)
  await require_agent_turn_admission(
    "/data", status_reader=lambda _path: status, scratch_sweeper=_sweep_frees_no_threads,
    holds=holds,
  )


@pytest.mark.asyncio
async def test_warned_process_override_admits_one_turn_and_still_holds_its_start():
  """Continue anyway is the owner's way out when the cap is held elsewhere."""
  holds = TurnStartHolds()
  status = _tasks_status(900)
  hold = await require_agent_turn_admission(
    "/data", owner_overrides=frozenset({"processes"}),
    status_reader=lambda _path: status, scratch_sweeper=_sweep_frees_no_threads,
    holds=holds,
  )
  assert holds.starting_turns() == 1, "an overridden turn still counts while it starts"
  hold.release()
  with pytest.raises(AgentTurnDeferred) as waiting:
    await require_agent_turn_admission(
      "/data", status_reader=lambda _path: status,
      scratch_sweeper=_sweep_frees_no_threads, holds=holds,
    )
  assert waiting.value.resource == "processes", "later turns retain normal admission"


@pytest.mark.asyncio
async def test_each_override_lifts_only_its_own_floor():
  status = _tasks_status(900)
  status["facts"]["disk"]["free_bytes"] = 945 * 1024**2
  status["pressure"]["disk"] = {"state": "critical", "critical_below_bytes": 1024**3}
  with pytest.raises(AgentTurnDeferred) as storage_lifted:
    await require_agent_turn_admission(
      "/data", owner_overrides=frozenset({"storage"}),
      status_reader=lambda _path: status, scratch_sweeper=_sweep_frees_no_threads,
      holds=TurnStartHolds(),
    )
  assert storage_lifted.value.resource == "processes"
  with pytest.raises(AgentTurnDeferred) as processes_lifted:
    await require_agent_turn_admission(
      "/data", owner_overrides=frozenset({"processes"}),
      status_reader=lambda _path: status, scratch_sweeper=_no_sweep,
      holds=TurnStartHolds(),
    )
  assert processes_lifted.value.resource == "storage"


@pytest.mark.asyncio
async def test_process_override_does_not_override_critical_memory():
  status = _tasks_status(900)
  status["pressure"]["memory"] = _memory_status(
    "critical", working_set_ratio=0.94,
  )["pressure"]["memory"]
  with pytest.raises(AgentTurnDeferred) as waiting:
    await require_agent_turn_admission(
      "/data", owner_overrides=frozenset({"processes", "storage"}),
      status_reader=lambda _path: status, scratch_sweeper=_sweep_frees_no_threads,
      holds=TurnStartHolds(),
    )
  assert waiting.value.resource == "memory"


def test_a_members_turn_waits_where_its_room_would_refuse_it():
  """Guest rooms start nothing once the container is half full, so a member's
  turn waits before that instead of failing at its first thread."""
  from tests.test_fence_guest_tasks import _fence
  assert agent_admission.GUEST_ROOMS_TASK_RATIO == 1 / _fence().GUEST_ALL_ROOMS_TASK_SHARE

  async def waits(current, limit=1000, **options):
    return await agent_turn_deferral(
      "/data", status_reader=lambda _path: _tasks_status(current, limit),
      scratch_sweeper=_sweep_frees_no_threads, holds=TurnStartHolds(), **options,
    )
  assert asyncio.run(waits(450, guest_room=True)) is None
  held = asyncio.run(waits(460, guest_room=True))  # its own start would reach half
  assert held.resource == "busy_host"
  # Numbers and "stop other work" are for the owner, who can act on them.
  assert str(held) == agent_admission.GUEST_ROOM_WAIT_MESSAGE
  assert asyncio.run(waits(600)) is None
  assert asyncio.run(waits(600, limit=None, guest_room=True)) is None


def test_a_members_wait_for_memory_asks_nothing_of_them():
  """They have no list of what is using the owner's memory to stop."""
  full = {"pressure": {"memory": {"working_set_ratio": 0.95, "critical_at_ratio": 0.9}}}
  held = asyncio.run(agent_turn_deferral(
    "/data", status_reader=lambda _path: full,
    scratch_sweeper=_sweep_frees_no_threads, holds=TurnStartHolds(),
    owner_turn=True, guest_room=True,
  ))
  assert (held.resource, str(held)) == ("busy_host", agent_admission.GUEST_ROOM_WAIT_MESSAGE)


MIB = 1024 * 1024
# A small, commonly hosted volume: a tenth of it (~896 MiB) counts as constrained, half
# that (~448 MiB) as critical, and 64 MiB as exhausted.
_SMALL_VOLUME = 8960 * MIB


def _measured(free_mib: int) -> dict:
  facts = {"disk": {
    "available": True, "total_bytes": _SMALL_VOLUME, "free_bytes": free_mib * MIB,
  }}
  return {"facts": facts, "pressure": assess_resource_pressure(facts)}


async def _sweep_is_not_for_copies():
  raise AssertionError("one chat's copy is no reason to delete other chats' scratch")


@pytest.mark.asyncio
async def test_a_small_project_copy_starts_wherever_an_ordinary_turn_does():
  """Copies once needed a tenth of the volume free, twice the ordinary line, so
  a 1 MB project was refused with 742 MiB free while other chats ran."""
  status = _measured(742)
  assert status["pressure"]["disk"]["state"] == "constrained"
  await require_agent_turn_admission(
    "/data", copy_bytes=1 * MIB, status_reader=lambda _path: status,
    scratch_sweeper=_sweep_is_not_for_copies,
  )


@pytest.mark.asyncio
async def test_a_copy_that_would_cross_the_storage_floor_waits_and_says_why():
  with pytest.raises(AgentTurnDeferred, match=(
    "742 MiB of storage free, of which 448 MiB must stay free, "
    "and this chat's own copy of the shared project needs about 300 MiB"
  )) as waiting:
    await require_agent_turn_admission(
      "/data", copy_bytes=300 * MIB, status_reader=lambda _path: _measured(742),
      scratch_sweeper=_sweep_is_not_for_copies,
    )
  assert waiting.value.resource == "storage"


@pytest.mark.asyncio
@pytest.mark.parametrize("free_mib, copy_mib, starts", [
  (742, 300, True),   # the copy crosses the ordinary floor
  (400, 1, True),     # the volume is already below it
  (400, 350, False),  # saving chats would start to fail
])
async def test_continue_anyway_admits_a_copy_that_still_leaves_room_to_save(free_mib, copy_mib, starts):
  admission = require_agent_turn_admission(
    "/data", copy_bytes=copy_mib * MIB, owner_overrides=frozenset({"storage"}),
    status_reader=lambda _path: _measured(free_mib), scratch_sweeper=_no_sweep,
  )
  if starts:
    await admission
  else:
    with pytest.raises(AgentTurnDeferred, match="64 MiB must stay free"):
      await admission


@pytest.mark.asyncio
async def test_a_copy_is_admitted_when_storage_cannot_be_measured():
  facts = {"disk": {"available": False}}
  status = {"facts": facts, "pressure": assess_resource_pressure(facts)}
  await require_agent_turn_admission(
    "/data", copy_bytes=300 * MIB, status_reader=lambda _path: status,
    scratch_sweeper=_sweep_is_not_for_copies,
  )


@pytest.mark.asyncio
async def test_copies_that_start_together_are_measured_together():
  """The free space measured shows a copy only once it is made."""
  holds, admitted = TurnStartHolds(), []

  async def start():
    admitted.append(await require_agent_turn_admission(
      "/data", copy_bytes=100 * MIB, status_reader=lambda _path: _measured(742),
      scratch_sweeper=_sweep_is_not_for_copies, holds=holds,
    ))

  await start()
  await start()
  with pytest.raises(AgentTurnDeferred, match="other chats' copies being made now need about 200 MiB"):
    await start()
  # An ordinary turn copies nothing, so it never waits for others' copies.
  await require_agent_turn_admission(
    "/data", status_reader=lambda _path: _measured(742), scratch_sweeper=_no_sweep, holds=holds,
  )
  admitted[0].copied()
  await start()
