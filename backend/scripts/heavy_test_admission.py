#!/usr/bin/env python3
"""Size local test runs to the memory actually free, one heavy run at a time.

``scripts/wt-pytest.sh`` and ``scripts/wt-npm.sh`` call this before starting a
suite. Every test run starts only below the background memory line, the line
at which helper and scheduled agent turns stop starting.

A focused run (backend: explicit test files and no ``-n``; frontend: a test
script that does not fan out over ``MOBIUS_TEST_CONCURRENCY``, or ``exec``/``x``
running ``node --test``) takes no lock, so several run side by side. It
starts when one worker's estimate fits under the line; otherwise it waits like
a heavy run and is refused with exit 75. When memory cannot be measured it
starts at once.

A new run takes seconds to grow to its estimate, so measured memory alone
would let runs that start together all see the same free room. Every admitted
run is therefore recorded with its estimate (``StartingRuns``), and what it has
not used yet counts as taken while it starts. After that, or once the wrapper
process that owns the run (``$MOBIUS_TEST_RUN_PID``) has ended, only measured
memory decides. npm runs in one worktree take turns, so such a run waits for its
turn (the lock on descriptor ``$MOBIUS_TEST_TURN_FD``) before it is measured and
recorded: one still queued uses nothing, and must hold no room.

Every other run is heavy and must

1. hold the container-wide heavy-run lock, so only one full or multi-worker
   suite runs at a time across all chats and worktrees; and
2. fit its workers into the cgroup's headroom: the memory limit minus the
   unreclaimable working set (``cgroup_memory_snapshot``, the definition
   resource pressure uses) minus a reserve kept free for the owner's own
   requests, minus what runs still starting may grow by.

The worker count is ``min(requested or CPU quota, headroom // per-worker
estimate)``, so a larger machine runs wider suites and a busy one runs
narrower ones. Nothing here is a fixed concurrency limit. When not even one
worker fits, or another heavy run holds the lock, the run waits up to
``MOBIUS_HEAVY_TEST_WAIT`` seconds and is then refused with exit 75.

``MOBIUS_TEST_WORKERS=<n>`` is the explicit override for a human on a
dedicated machine: it skips the memory measurement (focused runs then start at
once) but a heavy run still takes the lock.

Independently of admission, no single process of a test run may outgrow
``PROCESS_DATA_LIMIT_BYTES``: the kernel refuses it more memory, so a runaway
test fails by itself ("allocation failed") instead of filling the container
until the OOM killer picks a victim.

``npm-runs-tests -- <npm arguments>`` admits nothing: it prints ``yes`` or
``no``, for ``wt-npm.sh`` to know whether a command runs tests.
"""

from __future__ import annotations

import argparse
import fcntl
import json
import math
import os
import re
import resource
import sys
import time
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path

MIB = 1024 * 1024
GIB = 1024 * MIB

# Peak RSS of one backend xdist worker over the full suite, measured on a
# 10 GiB container (each worker imports the whole app and keeps a private
# SQLite database and tmp tree).
BACKEND_XDIST_WORKER_BYTES = 650 * MIB
# A frontend `node --test` worker running a lib test needs about 100 MB, but one
# mounting the app in Chromium reaches about 970 MB, its dev server and browser
# together. Every concurrent frontend suite mixes both kinds and any slot may
# draw a mounted file, so that figure is the honest per-slot estimate.
FRONTEND_TEST_WORKER_BYTES = 1000 * MIB

# The most private writable memory one process of a test run may map
# (RLIMIT_DATA). It counts address space, not use: a `node --test` child maps
# about 2 GiB before its first test (V8 and its loader thread) and 3 GiB at the
# 1 GB a mounted test uses, so this leaves a test about 3 GiB of real memory.
PROCESS_DATA_LIMIT_BYTES = 5 * GIB

# How long an admitted run holds the part of its estimate it does not use yet.
# On a busy container a mounted test takes about a minute to reach its peak; a
# run still below its estimate by then (a plain lib test uses a tenth of it)
# must not keep free memory from others.
STARTING_SECONDS = 90

# Heavy test runs are background work: they may grow only up to the same line
# at which helper and scheduled agent turns stop starting, so the owner's
# reserve above it stays free. That line comes from this tool's own checkout.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.resource_pressure import background_memory_line_bytes  # noqa: E402

WORKERS_OVERRIDE_ENV = "MOBIUS_TEST_WORKERS"
WAIT_ENV = "MOBIUS_HEAVY_TEST_WAIT"
RUN_PID_ENV = "MOBIUS_TEST_RUN_PID"
TURN_FD_ENV = "MOBIUS_TEST_TURN_FD"
# Long enough for a focused run ahead to finish, since a refusal costs an agent
# another call, but short of the two minutes many agent shells give a command,
# so a refusal still arrives with its reason.
DEFAULT_WAIT_SECONDS = 90
POLL_SECONDS = 5

EXIT_REFUSED = 75  # EX_TEMPFAIL: nothing is wrong with the tests; retry later.


class Refused(Exception):
  """The run must not start now; the message says why and what to do."""


@dataclass(frozen=True)
class Capacity:
  """What this container can give a test run right now."""

  cpu_workers: int
  limit_bytes: int | None = None
  working_set_bytes: int | None = None
  # What runs still starting may grow by (``StartingRuns.owed_bytes``).
  owed_bytes: int = 0

  @property
  def headroom_bytes(self) -> int | None:
    if self.limit_bytes is None or self.working_set_bytes is None:
      return None
    line = background_memory_line_bytes(self.limit_bytes)
    return max(0, line - self.working_set_bytes - self.owed_bytes)


@dataclass(frozen=True)
class WorkerPlan:
  workers: int
  reason: str


def _gib(value: int) -> str:
  return f"{value / GIB:.1f} GiB"


def cpu_quota_workers(cpu_max: str | None, cpu_count: int) -> int:
  """Whole CPUs granted by cgroup v2 ``cpu.max`` ("<quota> <period>" or "max")."""
  fields = (cpu_max or "").split()
  if len(fields) == 2 and fields[0] != "max":
    try:
      quota, period = int(fields[0]), int(fields[1])
    except ValueError:
      quota = period = 0
    if quota > 0 and period > 0:
      return max(1, min(cpu_count, math.ceil(quota / period)))
  return max(1, cpu_count)


def plan_workers(
  requested: int | None, capacity: Capacity, per_worker_bytes: int
) -> WorkerPlan:
  """Choose how many workers fit: never more than asked for, CPU, or memory."""
  if requested:
    ceiling, ceiling_reason = requested, f"{requested} requested"
  else:
    ceiling, ceiling_reason = capacity.cpu_workers, f"CPU quota {capacity.cpu_workers}"
  headroom = capacity.headroom_bytes
  if headroom is None:
    return WorkerPlan(ceiling, f"{ceiling_reason}; memory limit unknown")
  fit = headroom // per_worker_bytes
  workers = min(ceiling, fit)
  limit = capacity.limit_bytes or 0
  owed = f" - {_gib(capacity.owed_bytes)} for runs still starting" if capacity.owed_bytes else ""
  reason = (
    f"background line {_gib(background_memory_line_bytes(limit))} of {_gib(limit)}"
    f" - in use {_gib(capacity.working_set_bytes or 0)}{owed} = {_gib(headroom)} free,"
    f" {per_worker_bytes // MIB} MiB per worker fits {fit}; {ceiling_reason}"
  )
  return WorkerPlan(workers, reason)


def _read(path: Path) -> str | None:
  try:
    return path.read_text()
  except OSError:
    return None


def _meminfo_capacity() -> tuple[int | None, int | None]:
  fields: dict[str, int] = {}
  for line in (_read(Path("/proc/meminfo")) or "").splitlines():
    key, _, rest = line.partition(":")
    parts = rest.split()
    if parts and parts[0].isdigit():
      fields[key] = int(parts[0]) * 1024
  total, available = fields.get("MemTotal"), fields.get("MemAvailable")
  if total is None or available is None:
    return None, None
  return total, total - available


def measure_capacity() -> Capacity:
  # The same working-set definition resource pressure uses, from this tool's
  # own checkout; the checkout under test is only classified, never imported.
  from app.memory_observability import _cgroup_dir, cgroup_memory_snapshot

  snapshot = cgroup_memory_snapshot()
  limit, working_set = snapshot.get("limit_bytes"), snapshot.get("working_set_bytes")
  if limit is None:
    # No cgroup limit (a developer host): the machine itself is the bound.
    limit, working_set = _meminfo_capacity()
  try:
    cpu_count = len(os.sched_getaffinity(0))
  except AttributeError:
    cpu_count = os.cpu_count() or 1
  cpu = cpu_quota_workers(_read(_cgroup_dir() / "cpu.max"), cpu_count)
  return Capacity(cpu_workers=cpu, limit_bytes=limit, working_set_bytes=working_set)


# --- runs still starting --------------------------------------------------


def _process_table() -> dict[int, tuple[int, str]]:
  """Every running process's parent and start time, or nothing where /proc is
  absent. One that has exited keeps its entry until its parent collects it."""
  table = {}
  for entry in Path("/proc").glob("[0-9]*"):
    # The command name is parenthesised and may itself hold spaces or ")".
    fields = (_read(entry / "stat") or "").rpartition(")")[2].split()
    if len(fields) > 19 and fields[0] not in "ZX":
      table[int(entry.name)] = (int(fields[1]), fields[19])
  return table


def _anonymous_bytes(pid: int) -> int:
  match = re.search(r"^RssAnon:\s+(\d+) kB", _read(Path(f"/proc/{pid}/status")) or "", re.MULTILINE)
  return int(match[1]) * 1024 if match else 0


def _tree_anonymous_bytes(root: int, table: dict[int, tuple[int, str]]) -> int:
  """Anonymous memory of a process and everything it started. Private memory is
  what the working set gains from a run; shared file pages are not its own."""
  children: dict[int, list[int]] = {}
  for pid, (parent, _start) in table.items():
    children.setdefault(parent, []).append(pid)
  total, pending = 0, [root]
  while pending:
    pid = pending.pop()
    total += _anonymous_bytes(pid)
    pending.extend(children.get(pid, ()))
  return total


class StartingRuns:
  """The container's test runs still starting, and the memory each may take.

  One file per run, named by its wrapper's pid and start time, written when the
  run is admitted and holding its estimate. It is dropped once the run has had
  ``STARTING_SECONDS`` to grow, or its process is gone (or its pid belongs to
  another process), so nothing has to clean up after a crash. ``exclusive``
  spans one measurement and the record it leads to, so two runs can never be
  admitted into the same free room.
  """

  def __init__(self, directory: Path) -> None:
    self._directory = directory

  @contextmanager
  def exclusive(self):
    self._directory.mkdir(parents=True, exist_ok=True)
    with open(self._directory / "lock", "a") as lock:
      fcntl.flock(lock, fcntl.LOCK_EX)
      yield

  def owed_bytes(self) -> int:
    """What the starting runs were promised and have not used yet."""
    table = _process_table()
    owed = 0
    for record in self._directory.glob("*-*"):
      pid, _, start = record.name.partition("-")
      started = time.time() - record.stat().st_mtime > STARTING_SECONDS
      if started or table.get(int(pid), (0, ""))[1] != start:
        record.unlink(missing_ok=True)
        continue
      owed += max(0, int(_read(record) or 0) - _tree_anonymous_bytes(int(pid), table))
    return owed

  def record(self, pid: int, promised_bytes: int) -> None:
    process = _process_table().get(pid)
    if process is not None:
      (self._directory / f"{pid}-{process[1]}").write_text(str(promised_bytes))


def starting_runs_directory() -> Path:
  """Beside the heavy-run lock: the same runs share both."""
  lock = os.environ.get("MOBIUS_HEAVY_TEST_LOCK") or "/tmp/mobius-heavy-tests.lock"
  return Path(f"{lock}.runs")


def _from_wrapper(name: str) -> int | None:
  """A number the wrapper passes; absent when one from an older checkout, or a
  test, calls this tool."""
  raw = os.environ.get(name, "")
  return int(raw) if raw.isdigit() else None


def limit_run_processes(pid: int) -> None:
  """Cap each process of a run; what the wrapper starts next inherits it."""
  if not hasattr(resource, "prlimit"):
    return  # Not Linux: a developer's own machine, with no container to protect.
  try:
    _soft, hard = resource.prlimit(pid, resource.RLIMIT_DATA)
    limit = PROCESS_DATA_LIMIT_BYTES
    if hard != resource.RLIM_INFINITY:
      limit = min(limit, hard)
    resource.prlimit(pid, resource.RLIMIT_DATA, (limit, hard))
  except OSError as error:
    # A sandbox may refuse it; the run itself is still fine.
    print(f"test-admission: no per-process memory ceiling ({error})", file=sys.stderr)


# --- backend pytest -------------------------------------------------------

def split_pytest_workers(args: list[str]) -> tuple[str | None, list[str]]:
  """Remove xdist's -n/--numprocesses from args; return its value and the rest."""
  value: str | None = None
  rest: list[str] = []
  index = 0
  while index < len(args):
    arg = args[index]
    if arg in ("-n", "--numprocesses"):
      if index + 1 < len(args):
        value = args[index + 1]
      index += 2
      continue
    if arg.startswith("--numprocesses="):
      value = arg.partition("=")[2]
    elif arg.startswith("-n") and len(arg) > 2:
      value = arg[2:]
    else:
      rest.append(arg)
    index += 1
  return value, rest


def requested_workers(value: str | None) -> int | None:
  """0 or absent means in-process; None means "as many as fit"."""
  if value is None:
    return 0
  if value in ("auto", "logical"):
    return None
  try:
    return max(0, int(value))
  except ValueError:
    raise Refused(f"wt-pytest: unrecognised -n value {value!r}") from None


def targets_only_files(args: list[str], backend_dir: Path) -> bool:
  """True when the run names test files or nodes, so it does not collect everything."""
  found = False
  for arg in args:
    if arg.startswith("-"):
      continue
    path = backend_dir / arg.split("::", 1)[0]
    if path.is_file():
      found = True
    elif path.is_dir():
      return False
  return found


@dataclass(frozen=True)
class PytestRun:
  heavy: bool
  args: list[str]
  # 0: in-process; None: as many as fit; n: at most n xdist workers.
  requested: int | None


def classify_pytest(args: list[str], backend_dir: Path) -> PytestRun:
  value, rest = split_pytest_workers(args)
  requested = requested_workers(value)
  multi_worker = requested is None or requested > 1
  heavy = multi_worker or not targets_only_files(rest, backend_dir)
  # A focused run keeps its arguments exactly; a heavy one gets -n rewritten.
  return PytestRun(heavy=heavy, args=rest if heavy else args, requested=requested)


# --- frontend npm ---------------------------------------------------------

_CHAINED_SCRIPT = re.compile(r"npm run(?:-script)?(?:\s+-\w+)*\s+([\w:.-]+)")


_NPM_TEST = ("test", "t", "tst")
_NPM_RUN = ("run", "run-script", "rum", "urn")
_NPM_EXEC = ("exec", "x")


def _from_first_word(args: list[str], known) -> list[str]:
  """``args`` without the options before its first word. The word after an
  option may be its value, as in ``--loglevel error``, so it counts as the
  first word only when it is a known one."""
  may_be_value = False
  for index, arg in enumerate(args):
    if arg.startswith("-"):
      may_be_value = "=" not in arg
    elif may_be_value and arg not in known:
      may_be_value = False
    else:
      return args[index:]
  return []


def _npm_command(args: list[str]) -> list[str]:
  return _from_first_word(args, (*_NPM_TEST, *_NPM_RUN, *_NPM_EXEC))


def npm_scripts(frontend_dir: Path) -> dict[str, str]:
  try:
    return json.loads((frontend_dir / "package.json").read_text()).get("scripts", {})
  except (OSError, ValueError):
    return {}


def npm_script_name(args: list[str], scripts: dict[str, str]) -> str | None:
  args = _npm_command(args)
  if not args:
    return None
  if args[0] in _NPM_TEST:
    return "test"
  if args[0] in _NPM_RUN:
    # With no script known there, the first word is still the one npm is asked for.
    words = _from_first_word(args[1:], scripts) or _from_first_word(args[1:], args)
    return words[0] if words else None
  return None


def npm_script_is_concurrent(name: str | None, scripts: dict[str, str]) -> bool:
  """A script is a concurrent suite when it, or a script it chains, fans out
  over MOBIUS_TEST_CONCURRENCY. The variable is the declaration, so a new
  suite needs no list here."""
  seen: set[str] = set()
  pending = [name] if name else []
  while pending:
    current = pending.pop()
    if current in seen or current not in scripts:
      continue
    seen.add(current)
    body = scripts[current]
    if "MOBIUS_TEST_CONCURRENCY" in body:
      return True
    pending.extend(_CHAINED_SCRIPT.findall(body))
  return False


# --- admission ------------------------------------------------------------


def acquire_heavy_lock(
  lock_fd: int, *, wait_seconds: float, clock=time.monotonic, sleep=time.sleep,
) -> None:
  """Take the container-wide heavy-run lock on lock_fd, waiting at most wait_seconds.

  The wrappers open the lock file (``$MOBIUS_HEAVY_TEST_LOCK``, default
  ``/tmp/mobius-heavy-tests.lock``: the one cgroup's shared scratch, never the
  data volume) and pass its descriptor. The flock belongs to that open file description, so it outlives
  this process and is held until the wrapper and the pytest or npm process it
  starts have exited. Their workers do not keep it: Python's subprocess and
  Node's child_process close inherited descriptors.
  """
  deadline = clock() + wait_seconds
  announced = False
  while True:
    try:
      fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
      return
    except BlockingIOError:
      pass
    if clock() >= deadline:
      raise Refused(
        "another heavy test run is active.\n"
        "  Only one full or multi-worker suite runs at a time in this container."
        " Run focused test files now, retry when it finishes, or use the hosted"
        " pull-request checks for the full suite."
      )
    if not announced:
      print(
        f"heavy-test: waiting up to {int(wait_seconds)}s for another heavy test run",
        file=sys.stderr,
      )
      announced = True
    sleep(min(POLL_SECONDS, max(0.0, deadline - clock())))


def admit_workers(
  requested: int | None, per_worker_bytes: int, *, measure, wait_seconds: float,
  clock=time.monotonic, sleep=time.sleep,
) -> WorkerPlan:
  """Wait for the run's turn, then (bounded) until at least one worker fits;
  record the run as starting and return the plan. The turn stays taken: like the
  heavy lock, it belongs to the wrapper's open file."""
  override = os.environ.get(WORKERS_OVERRIDE_ENV, "").strip()
  if override:
    try:
      workers = max(1, int(override))
    except ValueError:
      raise Refused(f"{WORKERS_OVERRIDE_ENV} must be a whole number, not {override!r}") from None
    return WorkerPlan(workers, f"{WORKERS_OVERRIDE_ENV}={workers} (memory not measured)")
  starting = StartingRuns(starting_runs_directory())
  run_pid, turn_fd = _from_wrapper(RUN_PID_ENV), _from_wrapper(TURN_FD_ENV)

  def turn(operation: int) -> None:
    if turn_fd is not None:
      fcntl.flock(turn_fd, operation)

  turn(fcntl.LOCK_EX)
  deadline = clock() + wait_seconds
  announced = False
  while True:
    with starting.exclusive():
      capacity = replace(measure(), owed_bytes=starting.owed_bytes())
      plan = plan_workers(requested, capacity, per_worker_bytes)
      if plan.workers >= 1:
        if run_pid is not None:
          starting.record(run_pid, plan.workers * per_worker_bytes)
        return plan
    if clock() >= deadline:
      raise Refused(
        "free RAM below the background line is under one test worker"
        f" ({per_worker_bytes // MIB} MiB).\n"
        f"  {plan.reason}.\n"
        "  Retry after other work finishes, or use the hosted pull-request checks."
      )
    if not announced:
      print(
        f"test-admission: waiting up to {int(wait_seconds)}s for RAM to fall"
        " below the background line",
        file=sys.stderr,
      )
      announced = True
    # Waiting for room must not keep the worktree from a command that needs none.
    turn(fcntl.LOCK_UN)
    sleep(min(POLL_SECONDS, max(0.0, deadline - clock())))
    turn(fcntl.LOCK_EX)


def _wait_seconds() -> float:
  raw = os.environ.get(WAIT_ENV, "").strip()
  try:
    return max(0.0, float(raw)) if raw else DEFAULT_WAIT_SECONDS
  except ValueError:
    return DEFAULT_WAIT_SECONDS


def _admit_heavy(lock_fd: int) -> float:
  """Take the lock; return how much of the wait is left for memory."""
  wait = _wait_seconds()
  started = time.monotonic()
  acquire_heavy_lock(lock_fd, wait_seconds=wait)
  return max(0.0, wait - (time.monotonic() - started))


def admit_focused(per_worker_bytes: int, *, measure) -> None:
  """Start a focused run once one worker fits; it never takes the heavy lock."""
  admit_workers(1, per_worker_bytes, measure=measure, wait_seconds=_wait_seconds())


def npm_runs_tests(args: list[str], scripts: dict[str, str]) -> bool:
  """A test script, or ``exec``/``x`` running ``node --test`` directly (the
  platform update's local change tests run that way)."""
  name = npm_script_name(args, scripts)
  if name is not None:
    return name == "test" or name.startswith("test:")
  args = _npm_command(args)
  if not args or args[0] not in _NPM_EXEC:
    return False
  command = args[args.index("--") + 1:] if "--" in args else args[1:]
  return bool(command) and command[0] == "node" and "--test" in command


def main(argv: list[str], *, measure=measure_capacity) -> int:
  if argv[:2] == ["npm-runs-tests", "--"]:
    scripts = npm_scripts(Path(__file__).resolve().parents[2] / "frontend")
    print("yes" if npm_runs_tests(argv[2:], scripts) else "no")
    return 0
  parser = argparse.ArgumentParser(description=__doc__)
  parser.add_argument("runner", choices=("pytest", "npm"))
  parser.add_argument("--lock-fd", type=int, required=True)
  parser.add_argument("--backend-dir", type=Path, help="pytest: the backend under test")
  parser.add_argument("--frontend-dir", type=Path, help="npm: the frontend under test")
  # Everything after the first "--" belongs to pytest or npm, untouched.
  split = argv.index("--") if "--" in argv else len(argv)
  options = parser.parse_args(argv[:split])
  args = argv[split + 1:]
  label = f"wt-{options.runner}"
  if options.runner == "pytest" and options.backend_dir is None:
    parser.error("pytest needs --backend-dir")
  if options.runner == "npm" and options.frontend_dir is None:
    parser.error("npm needs --frontend-dir")
  run_pid = _from_wrapper(RUN_PID_ENV)
  scripts = npm_scripts(options.frontend_dir) if options.runner == "npm" else {}
  if run_pid is not None and (options.runner == "pytest" or npm_runs_tests(args, scripts)):
    limit_run_processes(run_pid)
  try:
    if options.runner == "pytest":
      run = classify_pytest(args, options.backend_dir)
      out = run.args
      if run.heavy:
        remaining = _admit_heavy(options.lock_fd)
        plan = admit_workers(
          run.requested if run.requested != 0 else 1,
          BACKEND_XDIST_WORKER_BYTES, measure=measure, wait_seconds=remaining,
        )
        if run.requested == 0:
          print(f"{label}: heavy run, in-process ({plan.reason})", file=sys.stderr)
        else:
          out = [*run.args, "-n", str(plan.workers)]
          print(f"{label}: running {plan.workers} xdist workers ({plan.reason})", file=sys.stderr)
      else:
        admit_focused(BACKEND_XDIST_WORKER_BYTES, measure=measure)
      sys.stdout.write("".join(f"{arg}\0" for arg in out))
      return 0

    if npm_script_is_concurrent(npm_script_name(args, scripts), scripts):
      remaining = _admit_heavy(options.lock_fd)
      plan = admit_workers(None, FRONTEND_TEST_WORKER_BYTES, measure=measure, wait_seconds=remaining)
      print(f"{label}: test concurrency {plan.workers} ({plan.reason})", file=sys.stderr)
      sys.stdout.write(str(plan.workers))
    elif npm_runs_tests(args, scripts):
      admit_focused(FRONTEND_TEST_WORKER_BYTES, measure=measure)
    return 0
  except Refused as refusal:
    print(f"{label}: refusing to start: {refusal}", file=sys.stderr)
    return EXIT_REFUSED


if __name__ == "__main__":
  sys.exit(main(sys.argv[1:]))
