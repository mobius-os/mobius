"""A guest room's processes and threads: counted against a small budget given
here, refused past it without touching anything outside the room, and ended
when the room's program exits.

The room runs for real (``scripts/mobius_fence.py``: seccomp, the supervisor,
the task count), minus its Landlock walls, which need Linux 6.12 or later; the
last test runs a complete room, with its walls, where the host can build one.
Every program here also caps its own forks, whatever the room allows.

The room's doors are here too, since they share its supervisor. This runs in an
ordinary container, whose own filter refuses what the kernel would allow there.
"""

from __future__ import annotations

import importlib.util
import json
import os
import signal
import socket
import socketserver
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

FENCE = Path(__file__).resolve().parent.parent / "scripts" / "mobius_fence.py"
HARD_CAP = 64


def _fence():
  spec = importlib.util.spec_from_file_location("fence_under_test", FENCE)
  fence = importlib.util.module_from_spec(spec)
  spec.loader.exec_module(fence)
  return fence


pytestmark = pytest.mark.skipif(
  not _fence().availability()["seccomp"], reason="libseccomp is not installed"
)

_HARNESS = """
import importlib.util, json, os, sys, time
fence_path, config, options, home, *command = sys.argv[1:]
spec = importlib.util.spec_from_file_location("fence", fence_path)
fence = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fence)
fence.landlock_abi = lambda: fence.MIN_LANDLOCK_ABI
fence._apply_walls = lambda **_: None
config, options = json.loads(config), json.loads(options)
made = []
fence.GuestTasks.for_container = classmethod(lambda cls: made.append(cls(**config)) or made[-1])
admit, answers = fence.GuestTasks.admit, []
def slowed(self):
  answers.append(1)
  if len(answers) <= options.get("slow_answers", 0):
    time.sleep(0.3)
  return admit(self)
fence.GuestTasks.admit = slowed
if options.get("held_door"):
  # One worker holds the first connect() until the program has finished.
  fence.CONNECT_WORKERS, fence.CONNECT_QUEUE = 1, 2
  parse = fence._parse_sockaddr
  def held(raw):
    open(home + "/held", "w").close()
    deadline = time.monotonic() + 20
    while not os.path.exists(home + "/release") and time.monotonic() < deadline:
      time.sleep(0.02)
    return parse(raw)
  fence._parse_sockaddr = held
if options.get("unkillable"):
  fence.os.kill = lambda *_: None
fence.GUEST_END_SECONDS = options.get("end_seconds", fence.GUEST_END_SECONDS)
code = fence.run_in_room(
  command, home=home, guest_limits=options.get("guest", True),
  doors={tuple(d) for d in options.get("doors", [])}, full_mark=options.get("full_mark"),
)
if made:
  open(home + "/counted", "w").write(f"{made[0].counted} {len(answers)}")
sys.exit(code)
"""

_FORKER = f"""
import errno, os, sys, time
HARD_CAP = {HARD_CAP}
home = sys.argv[1]

def fork_until_refused():
  children, refusal = [], None
  while len(children) < HARD_CAP:
    r, w = os.pipe()
    try:
      pid = os.fork()
    except OSError as exc:
      os.close(r); os.close(w)
      refusal = errno.errorcode[exc.errno]
      break
    if pid == 0:
      for _, held in children:
        os.close(held)
      os.close(w)
      os.read(r, 1)
      os._exit(0)
    os.close(r)
    children.append((pid, w))
  return children, refusal

def release(children):
  for pid, w in children:
    os.close(w)
    os.waitpid(pid, 0)

first, refusal = fork_until_refused()
open(home + "/full", "w").write("")
deadline = time.monotonic() + 30
while not os.path.exists(home + "/go") and time.monotonic() < deadline:
  time.sleep(0.02)
release(first)
time.sleep(0.3)
again, _ = fork_until_refused()
release(again)
print(len(first), refusal, len(again))
"""

_LEAVER = """
import os, sys
home = sys.argv[1]
middle = os.fork()
if middle == 0:
  os.setsid()
  stray = os.fork()
  if stray == 0:
    quiet = os.open(os.devnull, os.O_RDWR)
    for stream in (0, 1, 2):
      os.dup2(quiet, stream)
    os.execve("/bin/sleep", ["sleep", "300"], {})
  open(home + "/stray", "w").write(str(stray))
  os._exit(0)
os.waitpid(middle, 0)
"""

_WORKLOAD = """
import subprocess, sys, threading
THREADED = "import threading\\n" \\
  "ts = [threading.Thread(target=sum, args=(range(10000),)) for _ in range(4)]\\n" \\
  "[t.start() for t in ts]; [t.join() for t in ts]"
for _ in range(5):
  procs = [subprocess.Popen([sys.executable, "-I", "-c", THREADED]) for _ in range(8)]
  assert all(p.wait() == 0 for p in procs)
for _ in range(30):
  ts = [threading.Thread(target=sum, args=(range(1000),)) for _ in range(10)]
  [t.start() for t in ts]; [t.join() for t in ts]
print("done")
"""


# glibc's fork() blocks signals while it waits, so this calls clone() itself.
_INTERRUPTED = """
import ctypes, os, platform, signal
clone = {"x86_64": 56, "aarch64": 220}[platform.machine()]
libc = ctypes.CDLL(None, use_errno=True)
signal.signal(signal.SIGALRM, lambda *_: None)
signal.setitimer(signal.ITIMER_REAL, 0.05, 0.05)
done = tries = 0
while done < 3 and tries < 1000:  # most tries are withdrawn and create nothing
  tries += 1
  pid = libc.syscall(clone, signal.SIGCHLD, 0, 0, 0, 0)
  if pid == 0:
    os._exit(0)
  if pid > 0:
    os.waitpid(pid, 0)
    done += 1
signal.setitimer(signal.ITIMER_REAL, 0)
print(done)
"""

_FORK_BEHIND_A_HELD_DOOR = """
import errno, os, signal, socket, sys, threading, time
home, results = sys.argv[1], []

def connect():
  # A child can exit while fork() still blocks signals in the parent (glibc
  # does), and its SIGCHLD then goes to a thread waiting here. The wait
  # restarts connect() as a new request, refused while the withdrawn one still
  # holds its place in the queue; only the forking thread may take it.
  signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGCHLD})
  results.append(socket.socket().connect_ex(("127.0.0.1", 9)))

def until(ready):
  while not ready():
    time.sleep(0.02)

threading.Thread(target=connect, daemon=True).start()
until(lambda: os.path.exists(home + "/held"))
for _ in range(8):  # two of these may wait; the room refuses the rest
  threading.Thread(target=connect, daemon=True).start()
until(lambda: len(results) >= 6)
for _ in range(5):
  pid = os.fork()
  if pid == 0:
    os._exit(0)
  os.waitpid(pid, 0)
print(len(results), {errno.errorcode[r] for r in results})
open(home + "/release", "w").close()
"""


def _room(tmp_path, program, *, budget, cap_level=None, line=None, **options):
  home = tmp_path / "home"
  home.mkdir(exist_ok=True)
  (tmp_path / "program.py").write_text(program)
  (tmp_path / "harness.py").write_text(_HARNESS)
  config = json.dumps({"budget": budget, "cap_level": cap_level, "line": line})
  return home, subprocess.Popen(
    [sys.executable, "-I", str(tmp_path / "harness.py"), str(FENCE), config,
     json.dumps(options), str(home), sys.executable, "-I", str(tmp_path / "program.py"),
     str(home)],
    stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, start_new_session=True,
  )


@pytest.fixture
def start_room(tmp_path):
  rooms = []

  def start(program, **options):
    home, room = _room(tmp_path, program, **options)
    rooms.append(room)
    return home, room

  yield start
  for room in rooms:
    if room.poll() is None:
      os.killpg(room.pid, signal.SIGKILL)
    room.communicate()


def _wait_for(path: Path, room: subprocess.Popen) -> None:
  deadline = time.monotonic() + 30
  while not path.exists():
    assert room.poll() is None, room.communicate()
    assert time.monotonic() < deadline, "the room never filled"
    time.sleep(0.02)


def test_forks_past_the_budget_are_refused_and_the_rest_of_the_system_is_untouched(start_room):
  home, room = start_room(_FORKER, budget=16)
  _wait_for(home / "full", room)
  # The room is full: outside it, processes and threads still start.
  assert subprocess.run(["/bin/true"]).returncode == 0
  (home / "go").write_text("")
  out, err = room.communicate(timeout=60)
  assert room.returncode == 0, err
  # The program itself is one of the sixteen; once its children exit, a
  # recount frees their places again.
  assert out.split() == ["15", "EAGAIN", "15"]


def test_no_guest_room_starts_a_task_once_the_container_is_at_the_line(tmp_path, start_room):
  cgroup = tmp_path / "cgroup"
  cgroup.mkdir()
  (cgroup / "pids.current").write_text("900\n")
  mark = tmp_path / "full-mark"
  home, room = start_room(_FORKER, budget=16, cap_level=str(cgroup), line=500, full_mark=str(mark))
  _wait_for(home / "full", room)
  assert mark.exists()
  (cgroup / "pids.current").write_text("100\n")
  (home / "go").write_text("")
  out, err = room.communicate(timeout=60)
  assert room.returncode == 0, err
  assert out.split() == ["0", "EAGAIN", "15"]


def test_a_room_that_filled_itself_does_not_blame_the_container(tmp_path, start_room):
  """Waiting would not help it: only this program's own processes are in the way."""
  mark = tmp_path / "full-mark"
  home, room = start_room(_FORKER, budget=16, full_mark=str(mark))
  _wait_for(home / "full", room)
  (home / "go").write_text("")
  out, err = room.communicate(timeout=60)
  assert out.split() == ["15", "EAGAIN", "15"], err
  assert not mark.exists()


def test_ordinary_processes_and_threads_run_and_reuse_their_places(start_room):
  # 500 starts in all, never more than 41 at once, against a budget of 64.
  _, room = start_room(_WORKLOAD, budget=64)
  out, err = room.communicate(timeout=120)
  assert (room.returncode, out.strip()) == (0, "done"), err


def test_what_the_room_left_running_ends_with_it_and_nothing_else(start_room):
  outside = subprocess.Popen(["/bin/sleep", "60"])
  try:
    home, room = start_room(_LEAVER, budget=16)
    _, err = room.communicate(timeout=60)
    assert room.returncode == 0, err
    # Its own session and an empty environment (no run marker) do not help.
    stray = int((home / "stray").read_text())
    assert not Path(f"/proc/{stray}").exists()
    assert outside.poll() is None
  finally:
    outside.kill()
    outside.wait()


def test_a_door_that_never_answers_holds_up_neither_forks_nor_the_supervisor(start_room):
  # Every fork finishes while the connect() is still held, and the connects
  # past the short queue are refused instead of piling up outside the room.
  _, room = start_room(_FORK_BEHIND_A_HELD_DOOR, budget=16, doors=[["127.0.0.1", 9]],
                       held_door=True)
  out, err = room.communicate(timeout=60)
  assert room.returncode == 0, err
  assert out.strip() == "6 {'EAGAIN'}"


_CLIENTS = """
import asyncio, errno, json, os, socket, sys
port, shut = map(int, open(sys.argv[1] + "/ports").read().split())
said = {}

def echo(sock):
  sock.sendall(b"hello")
  return sock.recv(5).decode()

with socket.socket() as plain:
  before = plain.fileno()
  plain.connect(("127.0.0.1", port))
  said["blocking"] = [echo(plain), plain.fileno() == before, os.get_blocking(before),
                      os.get_inheritable(before), plain.getpeername() == ("127.0.0.1", port)]

with socket.socket() as kept:
  kept.setblocking(False)
  kept.set_inheritable(True)
  kept.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
  connected = kept.connect_ex(("127.0.0.1", port)) in (0, errno.EINPROGRESS)
  said["flags"] = [connected, os.get_blocking(kept.fileno()), os.get_inheritable(kept.fileno()),
                   kept.getsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY) != 0]

async def stream():
  reader, writer = await asyncio.open_connection("127.0.0.1", port)
  writer.write(b"hello")
  said["event loop"] = (await reader.readexactly(5)).decode()
  writer.close()
asyncio.run(stream())

def attempt(sock, *address):
  return errno.errorcode.get(sock.connect_ex(address), "connected")

with socket.socket() as retried:
  said["nothing listens"] = attempt(retried, "127.0.0.1", shut)
  said["retried"] = [attempt(retried, "127.0.0.1", port), echo(retried)]
with socket.socket() as other:
  said["same port, other host"] = attempt(other, "127.0.0.2", port)
  said["same host, other port"] = attempt(other, "127.0.0.1", 1)

with open(sys.argv[1] + "/file", "w") as handle, socket.socket() as gone:
  os.dup2(handle.fileno(), gone.fileno())
  said["not a socket"] = attempt(gone, "127.0.0.1", port)
print(json.dumps(said))
"""

_CLIENTS_SAY = {
  "blocking": ["hello", True, True, False, True],
  "flags": [True, False, True, True],
  "event loop": "hello",
  "nothing listens": "ECONNREFUSED",
  "retried": ["connected", "hello"],
  "same port, other host": "EACCES",
  "same host, other port": "EACCES",
  "not a socket": "ENOTSOCK",
}


@pytest.fixture
def echo_ports(tmp_path):
  """An echo server's port, and one where nothing listens."""
  class Echo(socketserver.BaseRequestHandler):
    def handle(self):
      while data := self.request.recv(64):
        self.request.sendall(data)

  home = tmp_path / "home"
  home.mkdir()
  with (socketserver.ThreadingTCPServer(("0.0.0.0", 0), Echo) as server,
        socket.socket() as reserved):
    reserved.bind(("127.0.0.1", 0))  # held, never listening
    ports = server.server_address[1], reserved.getsockname()[1]
    (home / "ports").write_text("%d %d" % ports)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield ports
    server.shutdown()


def test_programs_connect_through_a_door_and_nowhere_else(start_room, echo_ports):
  # The echo server answers on every local address, so only the room refuses.
  _, room = start_room(_CLIENTS, budget=16, doors=[["127.0.0.1", port] for port in echo_ports])
  out, err = room.communicate(timeout=60)
  assert room.returncode == 0, err
  assert json.loads(out) == _CLIENTS_SAY


def test_a_start_withdrawn_by_a_signal_is_not_counted(start_room):
  # The supervisor answers the first three starts slowly, so the program's
  # timer withdraws them; each restart asks again.
  home, room = start_room(_INTERRUPTED, budget=16, slow_answers=3)
  out, err = room.communicate(timeout=60)
  assert room.returncode == 0, err
  counted, answered = map(int, (home / "counted").read_text().split())
  assert out.strip() == "3"
  # The three slow ones always miss the timer. A signal can also make the
  # kernel restart a start already let through, which then counts again.
  assert 1 + 3 <= counted <= 1 + answered - 3


def test_the_room_ends_even_if_a_leftover_will_not(start_room):
  # The leftover outlives this wait by far, so only the deadline ends the room.
  home, room = start_room(_LEAVER, budget=16, unkillable=True, end_seconds=0.5)
  try:
    _, err = room.communicate(timeout=60)
    assert room.returncode == 0, err
  finally:
    stray = int((home / "stray").read_text())
    if b"sleep" in Path(f"/proc/{stray}/cmdline").read_bytes():
      os.kill(stray, signal.SIGKILL)


_LIMITS = """
import os, resource
mine = resource.getrlimit(resource.RLIMIT_NPROC)
resource.setrlimit(resource.RLIMIT_NPROC, mine)
theirs = resource.prlimit(os.getppid(), resource.RLIMIT_NOFILE)
try:
  resource.prlimit(os.getppid(), resource.RLIMIT_NOFILE, theirs)
  print("changed")
except PermissionError:
  print("refused")
"""


def test_the_room_sets_its_own_limits_but_not_another_processs(start_room):
  # Its parent here is the supervisor; the server shares the same user too.
  _, room = start_room(_LIMITS, budget=16)
  out, err = room.communicate(timeout=60)
  assert (room.returncode, out.strip()) == (0, "refused"), err


# Each call names its target by id. Outside the room there is only a sleeping
# process this test started (in its own group), the supervisor and the room's
# own group, which holds it, and a user id with no processes, so a refusal that
# went missing there would answer ESRCH rather than change anything.
_SCHEDULING = """
import ctypes, errno, json, os, platform, sys, threading
home = sys.argv[1]
outside = int(open(home + "/outside").read())
setpriority, ioprio_set, sched_setattr = {
  "x86_64": (141, 251, 314), "aarch64": (140, 30, 274)}[platform.machine()]
libc = ctypes.CDLL(None, use_errno=True)
cpus = os.sched_getaffinity(0)
UNUSED_USER, IDLE_IO = 4000000, 3 << 13

def raw(number, *args):
  if libc.syscall(number, *args) < 0:
    raise OSError(ctypes.get_errno(), "")

class Attr(ctypes.Structure):
  _fields_ = [("size", ctypes.c_uint32), ("policy", ctypes.c_uint32),
              ("flags", ctypes.c_uint64), ("nice", ctypes.c_int32),
              ("priority", ctypes.c_uint32), ("rest", ctypes.c_uint64 * 3)]

def calls(target):
  return {
    "setpriority": lambda: os.setpriority(os.PRIO_PROCESS, target, 19),
    "ioprio_set": lambda: raw(ioprio_set, 1, target, IDLE_IO),
    "sched_setaffinity": lambda: os.sched_setaffinity(target, cpus),
    "sched_setscheduler": lambda: os.sched_setscheduler(target, os.SCHED_IDLE, os.sched_param(0)),
    "sched_setparam": lambda: os.sched_setparam(target, os.sched_param(0)),
    "sched_setattr": lambda: raw(sched_setattr, target, ctypes.byref(Attr(48, os.SCHED_IDLE, 0, 19)), 0),
  }

def groups(group):
  return {
    "setpriority group": lambda: os.setpriority(os.PRIO_PGRP, group, 19),
    "ioprio_set group": lambda: raw(ioprio_set, 2, group, IDLE_IO),
  }

def each(table):
  result = {}
  for name, fn in table.items():
    try:
      fn()
      result[name] = "ok"
    except OSError as exc:
      result[name] = errno.errorcode[exc.errno]
  return result

# A second thread tries the calls on itself by id while the first waits.
held, own = threading.Event(), {}
def second():
  own.update(each(calls(threading.get_native_id())))
  held.wait()
worker = threading.Thread(target=second)
worker.start()
while not own:
  pass
r, w = os.pipe()
child = os.fork()
if child == 0:
  os.close(w)
  os.read(r, 1)
  os._exit(0)
os.close(r)
os.setpgid(child, child)
result = {
  "outside": each({**calls(outside), **groups(outside)}),
  "its parent": each(calls(os.getppid())),
  "own group": each(groups(0)),
  "every process of a user": each({
    "setpriority user": lambda: os.setpriority(os.PRIO_USER, UNUSED_USER, 19),
    "ioprio_set user": lambda: raw(ioprio_set, 3, UNUSED_USER, IDLE_IO),
  }),
  "another of its threads": each(calls(worker.native_id)),
  "its child": each({**calls(child), **groups(child)}),
  "a thread naming itself": own,
  "itself": each(calls(threading.get_native_id())),
  "itself as 0": each(calls(0)),
  # The kernel reads these ids as 32-bit ints, so high bits change nothing.
  "high bits": each({
    "outside": lambda: raw(setpriority, ctypes.c_long(0), ctypes.c_long(1 << 32 | outside), 19),
    "itself": lambda: raw(setpriority, ctypes.c_long(0), ctypes.c_long(1 << 32), 19),
  }),
}
held.set()
os.close(w)
os.waitpid(child, 0)
print(json.dumps(result))
"""

_SINGLES = ["setpriority", "ioprio_set", "sched_setaffinity", "sched_setscheduler",
            "sched_setparam", "sched_setattr"]
_GROUPS = ["setpriority group", "ioprio_set group"]


@pytest.mark.parametrize("guest", [True, False])
def test_a_room_reschedules_only_the_calling_thread(tmp_path, start_room, guest):
  # Any other id, even the room's own child or thread, could pass to another
  # process between the check and the call; the caller, blocked in it, cannot.
  outside = subprocess.Popen(["/bin/sleep", "60"], start_new_session=True)
  try:
    (tmp_path / "home").mkdir()
    (tmp_path / "home" / "outside").write_text(str(outside.pid))
    _, room = start_room(_SCHEDULING, budget=16, guest=guest)
    out, err = room.communicate(timeout=60)
    assert room.returncode == 0, err
    result = json.loads(out)
    refused = dict.fromkeys(_SINGLES, "EPERM")
    assert result["outside"] == result["its child"] == {
      **refused, **dict.fromkeys(_GROUPS, "EPERM")}
    assert result["its parent"] == result["another of its threads"] == refused
    assert result["own group"] == dict.fromkeys(_GROUPS, "EPERM")
    assert result["every process of a user"] == {
      "setpriority user": "EPERM", "ioprio_set user": "EPERM"}
    allowed = dict.fromkeys(_SINGLES, "ok")
    assert result["itself"] == result["itself as 0"] == result["a thread naming itself"] == allowed
    assert result["high bits"] == {"outside": "EPERM", "itself": "ok"}
    # The outside process kept its priority and scheduling.
    assert os.getpriority(os.PRIO_PROCESS, outside.pid) == os.getpriority(os.PRIO_PROCESS, 0)
    assert os.sched_getscheduler(outside.pid) == os.SCHED_OTHER
  finally:
    outside.kill()
    outside.wait()


@pytest.mark.skipif(not _fence().availability()["available"], reason="host cannot build rooms")
def test_a_full_guest_room_connects_runs_ordinary_work_and_ends_its_leftovers(tmp_path, echo_ports):
  # With its walls and the container's own budget, as members' chats run.
  home = tmp_path / "home"
  doors = [arg for port in echo_ports for arg in ("--door", f"127.0.0.1:{port}")]

  def run(program):
    (home / "program.py").write_text(program)
    return subprocess.run(
      [sys.executable, "-I", str(FENCE), "--home", str(home), *doors, "--guest-limits", "--",
       sys.executable, "-I", str(home / "program.py"), str(home)],
      capture_output=True, text=True, timeout=120,
    )

  clients = run(_CLIENTS)
  assert clients.returncode == 0, clients.stderr
  assert json.loads(clients.stdout) == _CLIENTS_SAY
  work = run(_WORKLOAD)
  assert (work.returncode, work.stdout.strip()) == (0, "done"), work.stderr
  left = run(_LEAVER)
  assert left.returncode == 0, left.stderr
  assert not Path(f"/proc/{int((home / 'stray').read_text())}").exists()
