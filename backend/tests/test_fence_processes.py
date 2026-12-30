"""A room sees its own processes and nothing of any other: the kernel shows
every command line in a container to all of it, and an agent's command can hold
what its private chat is about."""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import threading
from pathlib import Path

import pytest

FENCE = Path(__file__).resolve().parent.parent / "scripts" / "mobius_fence.py"


def _fence():
  spec = importlib.util.spec_from_file_location("fence_under_test", FENCE)
  fence = importlib.util.module_from_spec(spec)
  spec.loader.exec_module(fence)
  return fence


@pytest.fixture
def private_command():
  process = subprocess.Popen(
    [sys.executable, "-c", "print(flush=True); input()", "selling-the-shop"],
    stdin=subprocess.PIPE, stdout=subprocess.PIPE,
  )
  process.stdout.readline()  # started, and from now on idle
  yield process.pid
  process.kill()
  process.wait()


def test_the_supervisor_opens_only_named_details_of_the_rooms_own_processes(private_command):
  # This process stands in for the supervisor, and its child for the room.
  fence, here = _fence(), os.getpid()

  def read(name, caller=private_command):
    fd = fence._open_process_file(name, caller, here)
    if fd is None:
      return None
    with os.fdopen(fd, "rb") as handle:
      return handle.read()

  assert b"selling-the-shop" in read("/proc/self/cmdline")
  assert b"selling-the-shop" in read(f"/proc/{private_command}/cmdline")
  assert read("/proc/thread-self/comm") == read(f"/proc/self/task/{private_command}/comm") == read("/proc/self/comm")
  assert read("/proc/mounts") == read("/proc/self/mounts")
  outside = os.getppid()
  for name in (
    f"/proc/{outside}/cmdline", f"/proc/{outside}/task/{outside}/comm", f"/proc/{here}/cmdline",
    # The supervisor has no walls, so it never follows a name out of the folder.
    "/proc/self/root/etc/passwd", "/proc/self/cwd/mounts", "/proc/self/fd/0", "/proc/self/mem", "/proc/self/task/../stat",
    f"/proc/self/../{outside}/cmdline", f"/proc/self/task/{private_command}/cwd/stat", "/proc", "/proc/", "/proc/self",
  ):
    assert read(name) is None, name


def test_a_thread_reading_proc_self_gets_its_process(private_command):
  fence, seen = _fence(), {}

  def read():
    with os.fdopen(fence._open_process_file("/proc/self/stat", threading.get_native_id(), 1)) as handle:
      seen["self"] = int(handle.read().split()[0])

  thread = threading.Thread(target=read)
  thread.start()
  thread.join()
  assert seen["self"] == os.getpid()


_LOOKS_AROUND = """
import json, os, subprocess, sys
outside = int(sys.argv[1])
def read(path):
  try:
    with open(path, "rb") as handle:
      return handle.read().decode()
  except OSError as exc:
    return type(exc).__name__
def read_in(folder, name):
  folder = os.open(folder, os.O_PATH)
  try:
    with open(os.open(name, os.O_RDONLY, dir_fd=folder), "rb") as handle:
      return handle.read().decode()
  except OSError as exc:
    return type(exc).__name__
def read_from(folder, name):
  os.chdir(folder)
  try:
    return read(name)
  finally:
    os.chdir("/")
child = subprocess.Popen(["sleep", "60"])
# Its shell is gone at once, as an agent's is after "nohup something &".
left = int(subprocess.run(["bash", "-c", "sleep 61 >/dev/null 2>&1 & echo $!"], capture_output=True, text=True).stdout)
seen = {
  "outside": [read(f"/proc/{outside}/{name}") for name in ("cmdline", "comm", "stat", "environ", f"task/{outside}/cmdline")],
  "through a folder": [read_in(f"/proc/{outside}", "cmdline"), read_in("/proc", f"{outside}/cmdline"),
                       read_from("/proc", f"{outside}/cmdline")],
  "all": [read(f"/proc/{pid}/cmdline") for pid in os.listdir("/proc") if pid.isdigit()],
  "self": read("/proc/self/cmdline"),
  "child": read(f"/proc/{child.pid}/cmdline"),
  "own through a folder": [read_in("/proc/self", "cmdline"), read_in(f"/proc/{child.pid}/task", f"{child.pid}/cmdline"),
                           read_from("/proc/self", "cmdline")],
  "left": read(f"/proc/{left}/cmdline"),
  "system": bool(read("/proc/meminfo")),
  "pipes": subprocess.run(["bash", "-c", "cat <(echo through a pipe)"], capture_output=True, text=True).stdout,
  "ps": subprocess.run(["ps", "axww", "-o", "args="], capture_output=True, text=True).stdout,
}
child.kill()
os.kill(left, 9)
print(json.dumps(seen))
"""


@pytest.mark.skipif(not _fence().availability()["available"], reason="host cannot build rooms")
@pytest.mark.parametrize("limits", [["--guest-limits"], []])
def test_a_room_never_sees_a_command_running_outside_it(tmp_path, private_command, limits):
  (tmp_path / "look.py").write_text(_LOOKS_AROUND)
  room = subprocess.run(
    [sys.executable, str(FENCE), "--home", str(tmp_path), *limits, "--",
     sys.executable, str(tmp_path / "look.py"), str(private_command)],
    capture_output=True, text=True, timeout=60,
  )
  assert room.returncode == 0, room.stderr
  seen = json.loads(room.stdout)
  assert set(seen["outside"] + seen["through a folder"]) == {"PermissionError"}
  assert "selling-the-shop" not in json.dumps([seen["all"], seen["ps"]])
  # Its own processes, and what programs need from /proc, still work.
  assert "look.py" in seen["self"] and "look.py" in seen["ps"] and seen["child"].startswith("sleep")
  assert seen["left"].startswith("sleep") and "sleep 61" in seen["ps"]
  # Newer versions of ps open the folder first.
  assert seen["own through a folder"] == [seen["self"], seen["child"], seen["self"]]
  assert seen["system"] and seen["pipes"] == "through a pipe\n"


@pytest.mark.skipif(not _fence().availability()["available"], reason="host cannot build rooms")
def test_the_systems_entries_are_held_open_for_the_room(tmp_path):
  """The kernel forgets the wall on an entry nobody holds, some minutes in."""
  with subprocess.Popen(
    [sys.executable, str(FENCE), "--home", str(tmp_path), "--", "bash", "-c", "echo; read"],
    stdin=subprocess.PIPE, stdout=subprocess.PIPE,
  ) as room:
    room.stdout.readline()  # the program runs
    held = {os.readlink(entry) for entry in Path(f"/proc/{room.pid}/fd").iterdir()}
    room.stdin.close()
  assert {"/proc/meminfo", "/proc/cpuinfo", "/proc/stat", "/proc/uptime", "/proc/sys"} <= held


_POINTS_NOWHERE = """
import ctypes, errno, os, socket
libc = ctypes.CDLL(None, use_errno=True)
def error(call, *args):
  return errno.errorcode[ctypes.get_errno()] if call(*args) < 0 else None
nowhere = ctypes.c_void_p(-1)
sock = socket.socket()
print(error(libc.open, nowhere, os.O_RDONLY), *{error(libc.connect, sock.fileno(), nowhere, 16) for _ in range(5)})
print(open(__file__).readline() == "\\n")
"""


@pytest.mark.skipif(not _fence().availability()["available"], reason="host cannot build rooms")
def test_a_call_with_an_invalid_address_fails_alone(tmp_path):
  """Nobody would answer the room's next calls if it ended the one who does."""
  (tmp_path / "nowhere.py").write_text(_POINTS_NOWHERE)
  room = subprocess.run(
    [sys.executable, str(FENCE), "--home", str(tmp_path), "--", sys.executable, str(tmp_path / "nowhere.py")],
    capture_output=True, text=True, timeout=30,
  )
  assert room.stdout.splitlines() == ["EFAULT EACCES", "True"], room.stderr
