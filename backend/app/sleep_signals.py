"""What the instance is doing and what is coming, read without disturbing any of it.

The sleep meter's eyes. Nothing here takes a lock, starts a process or writes a
row; every read is of state the platform already keeps:

* live turns, shell and Connect connections, inbound project streams: process
  memory, read on the event loop that owns it (``capture_live_state``);
* running app jobs and builds: the kernel lock table, via ``instance_idle``;
* cron jobs an owner wrote by hand: children of the cron daemon in ``/proc``;
* chat waits and provider parks: indexed reads of the database;
* the automatic update and the crontab: their own saved state.

``collect_signals`` blocks (database, files, one rare ``crontab -l``), so the
caller runs it in a worker thread.
"""

from __future__ import annotations

import os
import re
import shlex
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from sqlalchemy.orm import Session

from app import app_cron, cron_next, cron_tz, instance_idle, models, platform_auto_update
from app.config import get_settings
from app.database import SessionLocal
from app.platform_auto_schedule import due_slot, next_slot
from app.run_state import running_chat_ids
from app.sleep_status import DueItem, SleepSignals

PROC_ROOT = Path("/proc")
# Reading the crontab starts ``crontab -l``; the schedule changes only when an
# app is applied, so a few minutes' staleness costs nothing.
CRONTAB_REFRESH_SECS = 10 * 60
_CRON_DAEMON_COMM = "cron"
# Supervised app jobs hold a lock instance_idle already reports.
_SHELLS = frozenset({"sh", "bash", "dash"})
_SCRIPT_INTERPRETERS = _SHELLS | {"python", "python3", "node"}
_JOB_COMMAND = re.compile(r"[./a-zA-Z0-9_][./a-zA-Z0-9_-]*")
_JOB_ENV_ASSIGNMENT = re.compile(r"[a-zA-Z_][a-zA-Z0-9_]*=")
_ARMED_WAKED_BY_BOOT = "platform_activation"


@dataclass(frozen=True)
class LiveState:
  """Facts held in the event loop's own memory, read there and handed over."""

  live_chat_ids: frozenset[str]
  client_streams: int  # system streams held open by a client page
  reporting_shells: int  # of those, shell pages (they report what they show)
  visible_app_tabs: int  # of those, showing an app, so certainly on screen
  connect_streams: int
  connect_commands: int
  change_streams: int  # inbound shared-project WebSockets


def capture_live_state() -> LiveState:
  """Read loop-owned memory. Call it on the event loop, never from a thread."""
  from app.broadcast import get_system_broadcast
  from app.routes import connect, project_change_stream
  from app.runner_registry import registry

  clients = get_system_broadcast().client_subscriptions()
  # A shell reports once as soon as its stream opens, even when it shows no app;
  # an installed app's own stream or an embedded chat never reports.
  shells = [sub for sub in clients if sub.visible_apps_sequence > 0]
  connect_activity = connect.live_activity()
  return LiveState(
    live_chat_ids=frozenset(registry.all_alive_chat_ids()),
    client_streams=len(clients),
    reporting_shells=len(shells),
    visible_app_tabs=sum(1 for sub in shells if sub.visible_app_ids),
    connect_streams=connect_activity["streams"],
    connect_commands=connect_activity["commands_in_flight"],
    change_streams=project_change_stream.open_stream_count(),
  )


class CrontabCache:
  """The crontab text, re-read at most every ``max_age_secs``; a failed read is
  retried at the next look rather than remembered."""

  def __init__(
    self,
    read: Callable[[], str | None] = app_cron.read_crontab,
    max_age_secs: float = CRONTAB_REFRESH_SECS,
    clock: Callable[[], float] = time.monotonic,
  ) -> None:
    self._read = read
    self._max_age = max_age_secs
    self._clock = clock
    self._text: str | None = None
    self._read_at = 0.0

  def text(self) -> str | None:
    now = self._clock()
    if self._text is None or now - self._read_at >= self._max_age:
      self._text = self._read()
      self._read_at = now
    return self._text


_crontab = CrontabCache()


def collect_signals(
  live: LiveState,
  now: datetime,
  since: datetime | None,
  crontab: CrontabCache | None = None,
) -> SleepSignals:
  """One look at the instance. ``since`` is the previous look, if any: a
  scheduled job that fired in between was busy even if it finished unseen."""
  lock_work, lock_schedule = _lock_table_reasons(live)
  with SessionLocal() as db:
    turn_rows = _durable_turn_reasons(db, live)
    waits = (_soonest_chat_wait(db, now), _soonest_chat_park(db))
    last_turn_end = _latest_turn_end(db, now)
  update_busy, update_due = _automatic_update(now)
  cron = _cron_reading((crontab or _crontab).text(), now, since, cron_daemon_started())
  raw_jobs = running_raw_cron_jobs()
  return SleepSignals(
    work_busy=(
      *lock_work, *turn_rows, *_connection_reasons(live), *update_busy,
      *cron.raw.busy, *(f"cron job running: {job}" for job in raw_jobs),
    ),
    schedule_busy=(*lock_schedule, *cron.app.busy),
    work_due=(*tuple(item for item in (*waits, update_due) if item is not None), *cron.raw.due),
    schedule_due=cron.app.due,
    facts=_facts(live, raw_jobs, cron.lines),
    last_turn_end=last_turn_end,
  )


def _lock_table_reasons(live: LiveState) -> tuple[tuple[str, ...], tuple[str, ...]]:
  work: list[str] = []
  schedule: list[str] = []
  reasons = instance_idle.busy_reasons(
    get_settings().data_dir, live_chat_ids=live.live_chat_ids,
  )
  for reason in reasons:
    # A held app-job lock is a cron run (or the owner's "run now"); turns,
    # builds and an unreadable lock table (a job cannot be ruled out) are work.
    (schedule if reason == "app job" else work).append(reason)
  return tuple(work), tuple(schedule)


def _durable_turn_reasons(db: Session, live: LiveState) -> tuple[str, ...]:
  """A turn the database records as running that the runner registry lacks."""
  if running_chat_ids(db) - live.live_chat_ids:
    return ("agent turn (database row only)",)
  return ()


def _latest_turn_end(db: Session, now: datetime) -> datetime | None:
  ended_at = models.ChatRun.ended_at
  last = db.query(ended_at).filter(ended_at <= now.replace(tzinfo=None)).order_by(
    ended_at.desc(),
  ).limit(1).scalar()
  return _as_utc(last) if last is not None else None


def _soonest_chat_wait(db: Session, now: datetime) -> DueItem | None:
  from app.chat_waits import has_automatically_resumable_wait

  if has_automatically_resumable_wait(db):
    return DueItem("chat wait", now, "resume owed")
  # A restart card is woken by the boot-ready event, not the clock. Its row still
  # polls on an interval as a safety net, which would pin the instance awake for
  # as long as the card goes unanswered.
  row = db.query(models.ChatWait.next_check_at, models.ChatWait.kind).filter(
    models.ChatWait.status == "armed",
    models.ChatWait.kind != _ARMED_WAKED_BY_BOOT,
  ).order_by(models.ChatWait.next_check_at.asc()).first()
  if row is None:
    return None
  return DueItem("chat wait", _as_utc(row.next_check_at), f"{row.kind} wait")


def _soonest_chat_park(db: Session) -> DueItem | None:
  row = db.query(models.ChatRun.parked_until, models.ChatRun.park_reason).filter(
    models.ChatRun.status.in_(models.CONTINUATION_RUN_STATUSES),
    models.ChatRun.parked_until.isnot(None),
  ).order_by(models.ChatRun.parked_until.asc()).first()
  if row is None:
    return None
  return DueItem("chat park", _as_utc(row.parked_until), row.park_reason or "park")


def _automatic_update(now: datetime) -> tuple[tuple[str, ...], DueItem | None]:
  state = platform_auto_update.read_state()
  schedule = state["schedule"]
  pending = state.get("pending")
  busy = (f"automatic update in progress: {pending['stage']}",) if pending else ()
  last_handled = platform_auto_update.parse_time(state.get("last_handled"))
  # A slot missed while the server was down still runs on return (due_slot).
  owed = due_slot(schedule, now, last_handled)
  slot = now if owed is not None else next_slot(schedule, now)
  if slot is None:
    return busy, None
  return busy, DueItem("automatic update", slot, "scheduled platform update")


def _connection_reasons(live: LiveState) -> tuple[str, ...]:
  counts = (
    ("open shell connections", live.client_streams),
    ("Connect streams", live.connect_streams),
    ("Connect commands in flight", live.connect_commands),
    ("shared-project change streams", live.change_streams),
  )
  return tuple(f"{label}: {count}" for label, count in counts if count)


def _facts(
  live: LiveState, raw_jobs: tuple[str, ...], crontab_lines: int,
) -> dict:
  return {
    "agent_turns": len(live.live_chat_ids),
    "shell": {
      "streams": live.client_streams,
      "reporting_shells": live.reporting_shells,
      "visible_app_tabs": live.visible_app_tabs,
      # The shell reports the apps it shows, not whether its page is visible, so
      # only visible_app_tabs is certain; an open stream may be a hidden tab.
      "visibility": "unknown",
    },
    "connect": {
      "streams": live.connect_streams,
      "commands_in_flight": live.connect_commands,
    },
    "federation": {
      "change_streams": live.change_streams,
    },
    "cron_jobs_running": list(raw_jobs),
    "crontab_lines": crontab_lines,
  }


# --- the crontab ---

@dataclass(frozen=True)
class _CronSignals:
  busy: tuple[str, ...] = ()
  due: tuple[DueItem, ...] = ()


@dataclass(frozen=True)
class _CronReading:
  raw: _CronSignals
  app: _CronSignals
  lines: int


def _cron_reading(
  text: str | None, now: datetime, since: datetime | None,
  cron_started: datetime | None = None,
) -> _CronReading:
  if text is None:
    # Without the crontab, neither verdict can rule out a job.
    return _CronReading(_CronSignals(("crontab unreadable",)), _CronSignals(), 0)
  zone = ZoneInfo(cron_tz.server_timezone_name())
  lines = cron_next.crontab_lines(text, zone, cron_started)
  raw = [line for line in lines if not line.managed_app_job]
  app = [line for line in lines if line.managed_app_job]
  return _CronReading(_cron_signals(raw, now, since), _cron_signals(app, now, since), len(lines))


def _cron_signals(lines: list[cron_next.CronLine], now: datetime, since: datetime | None) -> _CronSignals:
  unreadable = tuple(
    f"crontab line not understood: {line.label}" for line in lines if line.problem
  )
  fired = tuple(
    f"scheduled job ran since the last check: {line.label}"
    for line in lines if _fired_between(line, since, now)
  )
  soonest = _soonest_cron(lines, now)
  return _CronSignals((*unreadable, *fired), (soonest,) if soonest is not None else ())


def _fired_between(line: cron_next.CronLine, since: datetime | None, now: datetime) -> bool:
  if since is None:
    return False
  fire_at = line.next_fire(since)
  if fire_at is not None and fire_at <= now:
    return True
  started = line.cron_started
  if started is None or started <= since:
    return False
  # Cron was started or replaced between the looks. The running daemon's start
  # says nothing about what its predecessor ran, and that one's start is
  # unknown: it may have started in a repeated hour and run a fixed-time line
  # there. Count such a run before the current daemon took over.
  earlier = line.next_fire(since, repeated_hour_runs=True)
  return earlier is not None and earlier <= min(started, now)


def _soonest_cron(lines: list[cron_next.CronLine], now: datetime) -> DueItem | None:
  upcoming = [
    (fire_at, line) for line in lines
    if (fire_at := line.next_fire(now)) is not None
  ]
  if not upcoming:
    return None
  fire_at, line = min(upcoming, key=lambda pair: pair[0])
  return DueItem("cron job", fire_at, line.label)


# --- cron jobs the app-job runner did not start ---

def running_raw_cron_jobs(proc_root: Path = PROC_ROOT) -> tuple[str, ...]:
  """Labels of the jobs cron is running now that are not supervised app jobs.

  An owner's own crontab line takes no lock, so it leaves no trace but its
  place in the process tree: cron forks one process per job, which runs the
  job's shell. Supervised jobs are skipped because their lock already reports.
  """
  table = _process_table(proc_root)
  daemons = _cron_daemons(table)
  job_forks = {pid for pid, (parent, _) in table.items() if parent in daemons}
  shells = [pid for pid, (parent, _) in table.items() if parent in job_forks]
  commands = [_command_line(proc_root, pid) for pid in shells]
  return tuple(
    _job_label(argv) for argv in commands
    if argv and not app_cron.invokes_installed_runner(_cron_job_words(argv))
  )


def cron_daemon_started(proc_root: Path = PROC_ROOT) -> datetime | None:
  """When the running cron daemon started; ``None`` when that cannot be read.

  A daemon started after a clock was set back runs fixed-time jobs in the
  repeated hour (see ``cron_next.next_fire``). With several, the latest counts.
  """
  try:
    boot = next(
      int(line.split()[1]) for line in (proc_root / "stat").read_text().splitlines()
      if line.startswith("btime ")
    )
    ticks_per_second = os.sysconf("SC_CLK_TCK")
  except (OSError, StopIteration, ValueError, IndexError):
    return None
  starts = [
    started for pid in _cron_daemons(_process_table(proc_root))
    if (started := _start_ticks(proc_root, pid)) is not None
  ]
  if not starts:
    return None
  return datetime.fromtimestamp(boot + max(starts) / ticks_per_second, UTC)


def _cron_daemons(table: dict[int, tuple[int, str]]) -> set[int]:
  """The cron daemons: ``cron`` processes whose parent is not cron (a job fork)."""
  return {
    pid for pid, (parent, comm) in table.items()
    if comm == _CRON_DAEMON_COMM and table.get(parent, (0, ""))[1] != _CRON_DAEMON_COMM
  }


def _start_ticks(proc_root: Path, pid: int) -> int | None:
  """Field 22 of ``/proc/<pid>/stat``: clock ticks from boot to the process start."""
  try:
    stat = (proc_root / str(pid) / "stat").read_text()
  except OSError:
    return None
  fields = stat.rpartition(")")[2].split()  # fields from the third, the state
  return int(fields[19]) if len(fields) > 19 and fields[19].isdigit() else None


def _process_table(proc_root: Path) -> dict[int, tuple[int, str]]:
  """``{pid: (parent pid, command name)}`` for every process readable now."""
  table: dict[int, tuple[int, str]] = {}
  try:
    entries = [entry for entry in proc_root.iterdir() if entry.name.isdigit()]
  except OSError:
    return table
  for entry in entries:
    try:
      stat = (entry / "stat").read_text()
    except OSError:
      continue  # it ended while we looked
    # "pid (name) S ppid ...": the name may hold spaces and brackets.
    head, _, tail = stat.rpartition(")")
    fields = tail.split()
    if len(fields) > 1 and fields[1].isdigit():
      table[int(entry.name)] = (int(fields[1]), head.partition("(")[2])
  return table


def _command_line(proc_root: Path, pid: int) -> list[str]:
  try:
    raw = (proc_root / str(pid) / "cmdline").read_bytes()
  except OSError:
    return []
  return [word for word in raw.decode(errors="replace").split("\0") if word]


def _cron_job_words(argv: list[str]) -> list[str]:
  if len(argv) < 3 or Path(argv[0]).name not in _SHELLS or argv[1] != "-c":
    return argv
  try:
    return shlex.split(argv[2], comments=True)
  except ValueError:
    return []


def _job_label(argv: list[str]) -> str:
  """Label only the executable or a literal script operand, never arguments."""
  words = _cron_job_words(argv)
  command = next((i for i, word in enumerate(words) if not _JOB_ENV_ASSIGNMENT.match(word)), None)
  if command is None:
    return "unknown job"
  executable = words[command]
  name = Path(executable).name
  if name in {"env", "nohup"}:
    return "unknown job"
  if name in _SCRIPT_INTERPRETERS:
    # Flags can consume inline source or values; only a direct script path
    # is unambiguous. Never scan past the first operand.
    script = words[command + 1:command + 2]
    executable = script[0] if script and script[0].startswith("/") else ""
  if not _JOB_COMMAND.fullmatch(executable) or not Path(executable).name:
    return "unknown job"
  return "/".join(Path(executable).parts[-2:])


def _as_utc(naive_utc: datetime) -> datetime:
  return naive_utc.replace(tzinfo=UTC)
