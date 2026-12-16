import fcntl
import os

import pytest

from app import instance_idle
from app.instance_idle import PROC_LOCKS, busy_reasons, held_flock_identities

needs_lock_table = pytest.mark.skipif(
  not PROC_LOCKS.exists(), reason="the kernel lock table is not mounted",
)

LOCK_TABLE = """\
1: FLOCK  ADVISORY  WRITE 251936 e6:1bd0:1474569 0 EOF
2: -> FLOCK  ADVISORY  WRITE 251937 e6:1bd0:1474569 0 EOF
3: POSIX  ADVISORY  READ 251615 e6:1bd0:4340 0 EOF
4: OFDLCK ADVISORY  WRITE -1 fe:10:129785910 0 26843545599
5: FLOCK  ADVISORY  READ 251615 e6:1bd0:4340 0 EOF
6: FLOCK  ADVISORY  WRITE 1 not-an-identity 0 EOF
"""


def test_lock_table_lists_each_held_flock_once_and_ignores_other_lock_kinds(tmp_path):
  table = tmp_path / "locks"
  table.write_text(LOCK_TABLE)

  assert held_flock_identities(table) == {(0xE6, 0x1BD0, 1474569), (0xE6, 0x1BD0, 4340)}
  assert held_flock_identities(tmp_path / "absent") is None


def _hold(path):
  path.parent.mkdir(parents=True, exist_ok=True)
  fd = os.open(path, os.O_CREAT | os.O_RDWR)
  fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
  return fd


@needs_lock_table
def test_a_quiet_instance_is_idle(tmp_path):
  (tmp_path / "run" / "app-job-locks").mkdir(parents=True)
  (tmp_path / "run" / "app-job-locks" / "7.lock").write_text("")
  (tmp_path / "run" / "build.lock").write_text("")

  assert busy_reasons(tmp_path, live_chat_ids=()) == ()


@needs_lock_table
def test_a_live_agent_turn_makes_the_instance_busy(tmp_path):
  assert busy_reasons(tmp_path, live_chat_ids={"chat-1"}) == ("agent turn",)


@needs_lock_table
def test_a_running_build_or_app_job_is_seen_through_the_lock_it_holds(tmp_path):
  build = _hold(tmp_path / "run" / "build.lock")
  job = _hold(tmp_path / "run" / "app-job-locks" / "7.lock")
  try:
    assert busy_reasons(tmp_path, live_chat_ids=()) == ("build", "app job")
  finally:
    os.close(build)
    os.close(job)

  assert busy_reasons(tmp_path, live_chat_ids=()) == ()


@needs_lock_table
def test_asking_never_takes_the_slot_a_job_runner_wants_without_waiting(tmp_path):
  """The job runner skips its run when its non-blocking lock attempt fails, so a
  probe that held the lock, even for an instant, could cost a scheduled run."""
  lock_file = tmp_path / "run" / "app-job-locks" / "7.lock"
  lock_file.parent.mkdir(parents=True)
  lock_file.write_text("")

  busy_reasons(tmp_path, live_chat_ids=())

  runner = os.open(lock_file, os.O_RDWR)
  try:
    fcntl.flock(runner, fcntl.LOCK_EX | fcntl.LOCK_NB)
  finally:
    os.close(runner)


def test_an_unreadable_lock_table_counts_as_busy_because_a_job_cannot_be_ruled_out(
  tmp_path, monkeypatch,
):
  monkeypatch.setattr(instance_idle, "held_flock_identities", lambda: None)

  assert busy_reasons(tmp_path, live_chat_ids=()) == ("lock table unreadable",)
