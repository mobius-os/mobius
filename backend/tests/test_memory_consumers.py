"""Memory per chat, and the owner's Stop that frees one chat's share."""

import asyncio
import os
import shutil
import subprocess
import sys
import time
from uuid import uuid4

import pytest

from app import memory_consumers

# Spawns a worker that drops CHAT_ID, as a tool can, then waits. The trailing
# "pytest" argument makes this tree read as a test run.
_RUNNER = (
  "import os, subprocess, sys, time\n"
  "env = {k: v for k, v in os.environ.items() if k != 'CHAT_ID'}\n"
  "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'], env=env)\n"
  "time.sleep(60)\n"
)


# How long a freshly started process may take to show up in /proc. A loaded
# CI runner can take well over 5 s to exec one; the tests still fail if it
# never appears.
_START_TIMEOUT = 30


def _environ(pid):
  try:
    with open(f"/proc/{pid}/environ", "rb") as handle:
      return handle.read()
  except OSError:
    return b""


def _children(pid):
  try:
    with open(f"/proc/{pid}/task/{pid}/children") as handle:
      return [int(child) for child in handle.read().split()]
  except OSError:
    return []


def _spawn(chat_id, argv, *, detached=False):
  env = dict(os.environ)
  env.pop("CHAT_ID", None)
  if chat_id:
    env["CHAT_ID"] = chat_id
  proc = subprocess.Popen(argv, env=env, start_new_session=detached)
  deadline = time.monotonic() + _START_TIMEOUT
  while not (_environ(proc.pid) and b"CHAT_ID" in _environ(proc.pid)
             or not chat_id and _environ(proc.pid)):
    assert time.monotonic() < deadline, "process never showed its environment"
    time.sleep(0.01)
  return proc


def _orphan(argv):
  """Start argv untagged and re-parented away from this test process, which
  may itself carry an agent's CHAT_ID; returns its pid once it has exec'd."""
  started = subprocess.run(
    ["sh", "-c", 'env -u CHAT_ID "$@" >/dev/null 2>&1 & echo $!', "sh", *argv],
    capture_output=True, text=True, check=True,
  )
  pid = int(started.stdout)
  deadline = time.monotonic() + _START_TIMEOUT
  while True:
    try:
      with open(f"/proc/{pid}/cmdline", "rb") as handle:
        if handle.read().split(b"\0", 1)[0] == argv[0].encode():
          return pid
    except OSError:
      pass
    assert time.monotonic() < deadline, "orphan never started"
    time.sleep(0.01)


def _test_run(chat_id, *, detached=False):
  """A pytest-like tree: a runner and one worker without CHAT_ID."""
  runner = _spawn(chat_id, [sys.executable, "-c", _RUNNER, "pytest"], detached=detached)
  deadline = time.monotonic() + _START_TIMEOUT
  while not _children(runner.pid) or not _environ(_children(runner.pid)[0]):
    assert time.monotonic() < deadline, "worker never started"
    time.sleep(0.01)
  return runner, _children(runner.pid)[0]


def _alive(pid):
  try:
    with open(f"/proc/{pid}/stat") as handle:
      return handle.read().rsplit(") ", 1)[1].split()[0] not in ("Z", "X")
  except OSError:
    return False


def _end(*procs):
  for proc in procs:
    proc.kill()
    proc.wait()


def test_a_test_run_and_its_untagged_worker_are_grouped_under_their_chat(db, chat):
  runner, worker = _test_run(chat.id)
  try:
    report = memory_consumers.memory_consumers(db)
    row = next(row for row in report["chats"] if row["chat_id"] == chat.id)
    assert row["title"] == "Test chat"
    assert row["is_helper"] is False and row["parent_chat_id"] is None
    assert row["stoppable"] is True
    assert row["process_count"] == 2
    assert row["top"]["label"] == "Test run"
    assert row["top"]["process_count"] == 2
    assert row["bytes"] > 0
    pids = {pid for pid, _ in memory_consumers.chat_processes(chat.id)}
    assert pids == {runner.pid, worker}
  finally:
    os.kill(worker, 9)
    _end(runner)


def test_a_helper_names_its_parent(db, chat):
  from app import chat_writer, models
  helper = chat_writer.create_chat(id=str(uuid4()), title="Helper", messages=[])
  db.add(helper)
  db.flush()
  db.add(models.Delegation(
    id=uuid4().hex, parent_chat_id=chat.id, parent_root_run_id="run",
    task_key="k", child_chat_id=helper.id, provider="claude", scope="write",
    cwd="/data", prompt_sha256="0" * 64,
  ))
  db.commit()
  proc = _spawn(helper.id, ["sleep", "60"])
  try:
    row = next(
      row for row in memory_consumers.memory_consumers(db)["chats"]
      if row["chat_id"] == helper.id
    )
    assert row["is_helper"] is True and row["parent_chat_id"] == chat.id
  finally:
    _end(proc)


def test_untagged_processes_count_as_moebius_and_cannot_be_stopped(db, chat):
  stranger = _orphan(["sleep", "60"])
  try:
    owners = memory_consumers._attribute(
      memory_consumers._process_table(memory_consumers.PROC_ROOT, measure=False),
    )
    assert owners[stranger][0] is None  # no chat's processes include it
    report = memory_consumers.memory_consumers(db)
    assert report["services"]["title"] == "Möbius and services"
    assert report["services"]["stoppable"] is False
    assert report["services"]["process_count"] >= 2  # the server and the stranger
    assert all(row["chat_id"] for row in report["chats"])
    assert "memory" in report and "limit_bytes" in report["memory"]
    assert stranger not in {pid for pid, _ in memory_consumers.chat_processes(chat.id)}
  finally:
    os.kill(stranger, 9)


def test_stop_ends_a_detached_command_an_earlier_turn_left_behind(db, chat, monkeypatch):
  """No turn is running, so chat Stop alone would find nothing; the detached
  test run still carries the chat's CHAT_ID and is ended."""
  from app import chat as chat_module
  called = []

  async def no_stop(*args, **kwargs):
    called.append(args)

  monkeypatch.setattr(chat_module, "stop_chat_for", no_stop)
  monkeypatch.setattr(memory_consumers, "STOP_GRACE_SECONDS", 0.5)
  runner, worker = _test_run(chat.id, detached=True)
  other_chat = _spawn(str(uuid4()), ["sleep", "60"], detached=True)
  stranger = _spawn(None, ["sleep", "60"], detached=True)
  try:
    result = asyncio.run(memory_consumers.stop_chat_processes(chat.id, db))
    assert result["processes_ended"] == 2
    assert result["turn_stopped"] is False
    assert called == []  # nothing was running, so no turn Stop
    runner.wait(timeout=5)
    deadline = time.monotonic() + 5
    while _alive(worker):
      assert time.monotonic() < deadline, "worker survived the stop"
      time.sleep(0.02)
    assert other_chat.poll() is None
    assert stranger.poll() is None
  finally:
    if _alive(worker):
      os.kill(worker, 9)
    _end(runner, other_chat, stranger)


def test_stop_runs_the_ordinary_chat_stop_for_a_running_turn(db, chat, monkeypatch):
  from app import chat as chat_module
  calls = []

  async def fake_stop(chat_id, db=None, **kwargs):
    calls.append((chat_id, kwargs.get("actor")))
    return chat_module.ChatStopOutcome(True)

  monkeypatch.setattr(chat_module, "is_chat_running", lambda chat_id: chat_id == chat.id)
  monkeypatch.setattr(chat_module, "stop_chat_for", fake_stop)
  result = asyncio.run(memory_consumers.stop_chat_processes(chat.id, db))
  assert calls == [(chat.id, "owner")]
  assert result["turn_stopped"] is True
  assert result["browser_closed"] is False  # a running turn owns its browser


def test_stop_route_is_owner_input_only_and_refuses_unknown_chats(client, auth, chat):
  from app import auth as auth_module
  missing = client.post(f"/api/memory/consumers/{uuid4()}/stop", headers=auth)
  assert missing.status_code == 404
  agent = auth_module.create_agent_token(chat.id, "test", 0)
  refused = client.post(
    f"/api/memory/consumers/{chat.id}/stop",
    headers={"Authorization": f"Bearer {agent}"},
  )
  assert refused.status_code == 403
  listed = client.get("/api/memory/consumers", headers=auth)
  assert listed.status_code == 200
  assert listed.json()["services"]["stoppable"] is False


def test_a_deleted_chats_leftover_work_can_still_be_stopped(client, auth, db, chat, monkeypatch):
  """Deleting a chat keeps its row, so a test run it left behind is listed
  and stoppable; work tagged with an id that has no chat row is listed but
  offers no Stop, and the route refuses it before scanning anything."""
  from app.timeutil import now_naive_utc
  monkeypatch.setattr(memory_consumers, "STOP_GRACE_SECONDS", 0.5)
  chat.deleted_at = now_naive_utc()
  db.commit()
  leftover = _spawn(chat.id, ["sleep", "60"], detached=True)
  unknown = str(uuid4())
  stray = _spawn(unknown, ["sleep", "60"], detached=True)
  try:
    rows = {row["chat_id"]: row for row in memory_consumers.memory_consumers(db)["chats"]}
    assert rows[chat.id]["stoppable"] is True
    assert rows[unknown]["stoppable"] is False

    scanned = []
    real_scan = memory_consumers.chat_processes
    monkeypatch.setattr(
      memory_consumers, "chat_processes",
      lambda chat_id, **kw: scanned.append(chat_id) or real_scan(chat_id, **kw),
    )
    assert client.post(f"/api/memory/consumers/{unknown}/stop", headers=auth).status_code == 404
    assert scanned == [] and stray.poll() is None

    stopped = client.post(f"/api/memory/consumers/{chat.id}/stop", headers=auth)
    assert stopped.status_code == 200
    assert stopped.json()["processes_ended"] == 1
    leftover.wait(timeout=5)
  finally:
    _end(leftover, stray)


@pytest.mark.parametrize(("argv", "kind"), [
  (["python3", "-m", "pytest", "-n", "8"], "Test run"),
  (["/usr/bin/pytest", "tests/x.py"], "Test run"),
  (["node", "/w/node_modules/.bin/vitest", "run"], "Test run"),
  (["/opt/chrome/chrome --type=renderer --secret=abc"], "Browser"),
  # Its comm is truncated to "agent-browser-l"; argv0 still names it.
  (["/usr/lib/node_modules/agent-browser/bin/agent-browser-linux-x64"], "Browser"),
  (["agent-browser-linux-arm64", "--session", "s"], "Browser"),
  (["node", "/w/node_modules/vite/bin/vite.js", "build"], "Build"),
  (["/usr/local/bin/claude", "--print"], "Agent"),
  (["curl", "-H", "Authorization: Bearer secret"], "Command"),
])
def test_process_kinds_are_fixed_words_never_arguments(argv, kind):
  assert memory_consumers._kind(argv) == kind


def test_stop_spares_the_chats_agent_browser_daemon(chat, tmp_path):
  """The daemon's truncated comm once read as an ordinary command, so Stop
  killed a running turn's browser; the browser has its own exact cleanup."""
  daemon = tmp_path / "agent-browser-linux-x64"
  daemon.symlink_to(shutil.which("sleep"))
  proc = _spawn(chat.id, [str(daemon), "60"])
  try:
    with open(f"/proc/{proc.pid}/comm") as handle:
      assert handle.read().strip() == "agent-browser-l"
    assert proc.pid not in {pid for pid, _ in memory_consumers.chat_processes(chat.id)}
  finally:
    _end(proc)
