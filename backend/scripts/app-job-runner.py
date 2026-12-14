#!/usr/bin/env python3
"""Run one app job under a revocable process-group lease."""

from __future__ import annotations

import fcntl
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import uuid
from datetime import date, datetime, timezone
from pathlib import Path

_SCRIPT_DIR = Path(__file__).resolve().parent
_BACKEND_DIR = _SCRIPT_DIR.parent
if str(_BACKEND_DIR) not in sys.path:
  sys.path.insert(0, str(_BACKEND_DIR))
# The every-minute wall-clock gate answers "not due" for most invocations, so
# only the stdlib-only schedule module loads up front. The app modules that pull
# in FastAPI load once a job really runs (see _execute_job and _job_command).
from app import cron_activation, cron_tz


DATA_DIR = Path(os.environ.get("DATA_DIR", "/data"))
API_BASE_URL = os.environ.get("API_BASE_URL", "http://localhost:8000")
TOKEN_FILE = DATA_DIR / "service-token.txt"

# Cron discards this supervisor's stdout, so every FAILURE must leave
# a durable line — a silent early exit (bad path, dead token, missing
# job-context) is otherwise indistinguishable from a job that never
# fired. Successes stay silent: every-minute jobs would bury the
# failures under thousands of ok-lines a day. Self-rotates because
# cron never restarts the container for us.
SUPERVISOR_LOG = DATA_DIR / "cron-logs" / "app-jobs.log"
SUPERVISOR_LOG_CAP = 2 * 1024 * 1024
READY_WAIT_SECONDS = 90


class _AwaitingApproval(Exception):
  """The app is dormant until the owner answers its permission request."""
WALL_CLOCK_STATE_DIR = DATA_DIR / "run" / "app-wall-clock"
# Platform-owned declarations; the activation record sits beside each one.
SCHEDULES_DIR = DATA_DIR / cron_activation.SCHEDULES_DIRNAME


def _log(app_id: object, message: str) -> None:
  stamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
  try:
    SUPERVISOR_LOG.parent.mkdir(parents=True, exist_ok=True)
    try:
      if SUPERVISOR_LOG.stat().st_size > SUPERVISOR_LOG_CAP:
        SUPERVISOR_LOG.replace(SUPERVISOR_LOG.with_suffix(".log.1"))
    except OSError:
      pass
    with SUPERVISOR_LOG.open("a", encoding="utf-8") as handle:
      handle.write(f"[{stamp}] app={app_id} {message}\n")
  except OSError:
    pass


def _start_ticks(pid: int) -> int:
  tail = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
  return int(tail[19])


def _wait_for_ready(
  app_id: int, timeout_seconds: int = READY_WAIT_SECONDS,
) -> str | None:
  """Wait for both the backend and a usable scoped app credential.

  First-install jobs can start during FastAPI lifespan or before first-owner
  setup has written the service credential. Readiness is not useful until the
  runner can mint the token required by every subsequent check, so one bounded
  loop owns both startup dependencies.
  """
  deadline = time.monotonic() + max(0, timeout_seconds)
  while True:
    try:
      request = urllib.request.Request(f"{API_BASE_URL}/api/ready")
      with urllib.request.urlopen(request, timeout=2) as response:
        if response.status == 200:
          token = _mint_app_token(app_id)
          if token:
            return token
    except _AwaitingApproval:
      raise
    except Exception:
      pass
    remaining = deadline - time.monotonic()
    if remaining <= 0:
      return None
    time.sleep(min(1, remaining))


def _atomic_json(path: Path, value: dict) -> None:
  path.parent.mkdir(parents=True, exist_ok=True)
  fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".lease-", suffix=".tmp")
  try:
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
      json.dump(value, handle, sort_keys=True)
      handle.flush()
      os.fsync(handle.fileno())
    os.replace(tmp, path)
  except BaseException:
    try:
      os.unlink(tmp)
    except OSError:
      pass
    raise


def _acquire_app_run_lock(app_id: int):
  """Take the one nonblocking execution slot owned by ``app_id``.

  Cron and the run-now endpoint both enter through this process, so this lock
  prevents a slow job from multiplying at the next schedule tick. The empty
  lock file stays in ``/data/run`` after release: unlinking it could let a new
  process lock a different inode while another process still holds this one.
  Closing the returned handle releases the lock.
  """
  lock_dir = DATA_DIR / "run" / "app-job-locks"
  lock_dir.mkdir(parents=True, exist_ok=True)
  handle = (lock_dir / f"{app_id}.lock").open("a", encoding="utf-8")
  try:
    fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
  except BlockingIOError:
    handle.close()
    return None
  return handle


def _claimed_local_date(state_path: Path, schedule: dict) -> date | None:
  """The last local date claimed under exactly this schedule, if any.

  No state, unreadable state, or state kept for another job, zone or cron
  all count as none: the gate is seeing this schedule for the first time.
  """
  try:
    state = json.loads(state_path.read_text(encoding="utf-8"))
    claimed = date.fromisoformat(state.pop("local_date"))
  except (OSError, ValueError, TypeError, KeyError, AttributeError):
    return None
  return claimed if state == schedule else None


def _claim_wall_clock_run(
  app_id: int,
  job: Path,
  tz_name: str,
  zone_cron: str,
  now: datetime | None = None,
) -> bool:
  """Atomically claim the due wall-clock occurrence, once per local date.

  cron invokes this gate every minute, but a restart or a late wake can cover
  an occurrence's own minute, so an occurrence stays claimable until
  CATCH_UP_LIMIT later. The durable per-date state is what keeps the repeated
  hour at a fall-back transition, the catch-up minutes after an on-time run,
  and concurrent cron processes from launching a schedule twice for one date.

  An occurrence is claimed only if the schedule was already active at it
  (``cron_activation``): a schedule met for the first time after its
  occurrence (a fresh install, an edited job, zone or cron, one removed and
  restored) settles that date without running, so a new schedule never fires a
  burst of runs nobody asked for. Its own occurrence minute still runs, and so
  does every later day it misses. A schedule whose per-date state predates the
  activation record counts as active since the date it last ran.
  """
  now = now or datetime.now(timezone.utc)
  due_date = cron_tz.due_wall_clock_date(
    zone_cron, tz_name, now=now, late_limit=cron_tz.CATCH_UP_LIMIT,
  )
  if due_date is None:
    return False
  schedule = {
    "schema": 1,
    "app_id": app_id,
    "job": str(job),
    "timezone": tz_name,
    "zone_cron": zone_cron,
  }
  WALL_CLOCK_STATE_DIR.mkdir(parents=True, exist_ok=True)
  lock_path = WALL_CLOCK_STATE_DIR / f"{app_id}.lock"
  state_path = WALL_CLOCK_STATE_DIR / f"{app_id}.json"
  with lock_path.open("a", encoding="utf-8") as lock:
    fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
    claimed = _claimed_local_date(state_path, schedule)
    if claimed is not None and claimed >= due_date:
      return False
    state_dir = SCHEDULES_DIR / str(app_id)
    active_since = cron_activation.activation(
      state_dir, job.name, tz_name, zone_cron,
    )
    if active_since is None and claimed is not None:
      # State written before the activation record existed.
      active_since = cron_tz.wall_clock_occurrence(claimed, zone_cron, tz_name)
    if active_since is None:
      active_since = cron_activation.ensure_activation(
        state_dir, job.name, tz_name, zone_cron, now,
      )
    occurrence = cron_tz.wall_clock_occurrence(due_date, zone_cron, tz_name)
    _atomic_json(state_path, {**schedule, "local_date": due_date.isoformat()})
    return occurrence >= active_since


def _app_is_live(app_id: int, token: str | None = None) -> bool:
  token = (token or os.environ.get("APP_TOKEN", "")).strip()
  if not token:
    return False
  try:
    request = urllib.request.Request(
      f"{API_BASE_URL}/api/apps/{app_id}",
      headers={"Authorization": f"Bearer {token}"},
    )
    with urllib.request.urlopen(request, timeout=10) as response:
      return response.status == 200
  except Exception:
    return False


def _job_context(app_id: int, token: str) -> dict | None:
  try:
    request = urllib.request.Request(
      f"{API_BASE_URL}/api/apps/{app_id}/job-context",
      headers={"Authorization": f"Bearer {token}"},
    )
    with urllib.request.urlopen(request, timeout=10) as response:
      value = json.load(response)
    return value if isinstance(value, dict) else None
  except Exception:
    return None


def _job_matches_context(resolved: Path, context: dict) -> bool:
  """Bind a scheduled script to the exact app whose authority it receives.

  Missing, malformed, or mismatched identity fails closed before the app token
  reaches a child process. During a platform-update window, an older backend
  may omit ``source_dir``; skipping that run is safer than retaining a
  permanent compatibility path around this capability boundary.
  """
  source_dir = context.get("source_dir")
  if not isinstance(source_dir, str) or not source_dir:
    return False
  try:
    expected = Path(source_dir).resolve(strict=True)
  except (OSError, RuntimeError):
    return False
  return expected == resolved.parent


def _runtime_job(app_id: int, locator: Path, context: dict) -> Path | None:
  """Resolve the stable cron locator to one accepted tree for this entire run."""
  if not _job_matches_context(locator, context):
    return None
  runtime = context.get("runtime_dir")
  if not isinstance(runtime, str) or not runtime:
    return None
  try:
    root = Path(runtime).resolve(strict=True)
    expected_parent = (DATA_DIR / "app-runtime" / str(app_id)).resolve()
    if root.parent != expected_parent or not re.fullmatch(r"[0-9a-f]{64}", root.name):
      return None
    job = root / locator.name
    if job.is_symlink() or not job.is_file():
      return None
    return job
  except (OSError, RuntimeError):
    return None


def _mint_app_token(app_id: int) -> str | None:
  """Exchange the owner service credential for one short-lived app token."""
  try:
    owner_token = TOKEN_FILE.read_text(encoding="utf-8").strip()
    body = json.dumps({"app_id": app_id}).encode("utf-8")
    request = urllib.request.Request(
      f"{API_BASE_URL}/api/auth/app-job-token",
      data=body,
      method="POST",
      headers={
        "Authorization": f"Bearer {owner_token}",
        "Content-Type": "application/json",
      },
    )
    with urllib.request.urlopen(request, timeout=10) as response:
      value = json.load(response)
    token = value.get("token") if isinstance(value, dict) else None
    return token.strip() if isinstance(token, str) and token.strip() else None
  except urllib.error.HTTPError as exc:
    if exc.code == 409 and b"consent_required" in exc.read():
      raise _AwaitingApproval from exc
    return None
  except Exception:
    return None


def _emit_cron_outcome(
  app_id: int,
  job: Path,
  exit_code: int,
  duration_ms: int,
) -> None:
  """Best-effort scheduled-run telemetry through the owner-authenticated API."""
  try:
    owner_token = TOKEN_FILE.read_text(encoding="utf-8").strip()
    if not owner_token:
      raise ValueError("empty service token")
    body = json.dumps({
      "ev": "cron_outcome",
      "app_id": app_id,
      "job": job.name,
      "exit_code": exit_code,
      "duration_ms": max(0, duration_ms),
    }).encode("utf-8")
    request = urllib.request.Request(
      f"{API_BASE_URL}/api/admin/activity/emit",
      data=body,
      method="POST",
      headers={
        "Authorization": f"Bearer {owner_token}",
        "Content-Type": "application/json",
      },
    )
    with urllib.request.urlopen(request, timeout=5):
      pass
  except Exception as exc:
    _log(app_id, f"activity emit failed for {job.name}: {exc!r}")


def _job_env(app_token: str) -> dict[str, str]:
  """Allowlist job environment; never inherit owner/service credentials."""
  allowed = {
    "PATH", "LANG", "LC_ALL", "TZ", "HOME",
    "DATA_DIR", "API_BASE_URL", "CLAUDE_CONFIG_DIR", "CODEX_HOME",
  }
  env = {
    key: value for key, value in os.environ.items()
    if key in allowed
  }
  env["DATA_DIR"] = str(DATA_DIR)
  env["API_BASE_URL"] = API_BASE_URL
  env["APP_TOKEN"] = app_token
  return env


def _job_command(job: Path, app_id: int, python_env: Path | None) -> list[str]:
  """Build the command declared by a job's shebang.

  Job packages own their runtime choice. The platform only validates that
  declaration and passes the app id; it does not guess an interpreter from a
  filename, executable bit, or historical Bash convention. A Python shebang in
  an app that declares a Python lock runs with that app's own environment.
  """
  from app import app_python_env
  from app.manifest_contract import job_interpreter
  with job.open("rb") as script:
    interpreter = job_interpreter(script.read(257))
  interpreter = app_python_env.job_command_interpreter(interpreter, python_env)
  return [*interpreter, str(job), str(app_id)]


def _reclaim_job_file_cache(app_id: int) -> None:
  """Release file pages the finished job left cached.

  Jobs run git, gh, and provider tools outside any chat turn, so the
  settled-turn cleanup never sees them, and on a metered host their cached
  pages stay billable memory. Optional work: a failure is logged and never
  changes the job's exit status.
  """
  try:
    from app.file_cache import reclaim_background_work_cache
    reclaim_background_work_cache(DATA_DIR)
  except Exception as exc:
    _log(app_id, f"file cache advice failed: {exc!r}")


def _execute_job(
  app_id: int,
  resolved: Path,
  *,
  wait_for_ready: bool,
  scheduled: bool,
  run_lock_fd: int,
) -> int:
  """Execute one already-validated job."""
  from app import app_python_env
  from app.manifest_contract import ManifestContractError
  from app.process_groups import RUN_MARKER_ENV, run_marker
  from app.resource_pressure import disk_is_critical
  # API launches already create a session; cron launches do not.
  try:
    if os.getsid(0) != os.getpid():
      os.setsid()
  except OSError:
    _log(app_id, "failed: setsid")
    return 3
  pid = os.getpid()
  lease = (
    DATA_DIR / "run" / "app-jobs" / str(app_id) / f"{uuid.uuid4().hex}.json"
  )
  lease_value = {
    "schema": 1,
    "app_id": app_id,
    "pid": pid,
    "start_ticks": _start_ticks(pid),
    "job": str(resolved),
  }
  _atomic_json(lease, lease_value)
  try:
    try:
      app_token = (
        _wait_for_ready(app_id)
        if wait_for_ready
        else _mint_app_token(app_id)
      )
    except _AwaitingApproval:
      _log(app_id, "skipped: waiting for owner approval")
      return 4
    if not app_token:
      _log(app_id, "failed: timed out waiting for backend and app credential")
      return 4
    # Publication-before-check closes uninstall races: if uninstall already
    # won, this fails; if it follows, it sees and terminates this process group.
    if not _app_is_live(app_id, app_token):
      # _app_is_live folds timeouts and backend errors into False, so
      # this line covers outages too — don't read it as proof of
      # uninstall without checking the backend was up at this stamp.
      _log(app_id, "skipped: app not live (uninstalled/tombstoned) or backend unreachable")
      return 4
    if disk_is_critical(DATA_DIR):
      # The storage guard is pausing work so the data volume does not fill;
      # a job started now would only be stopped again within a second.
      _log(app_id, "skipped: storage is critically low; runs again at its next schedule")
      return 4
    context = _job_context(app_id, app_token)
    if context is None:
      _log(app_id, "failed: job-context fetch")
      return 4
    runtime_job = _runtime_job(app_id, resolved, context)
    if runtime_job is None:
      _log(app_id, f"rejected: no accepted job belongs to app: {resolved}")
      return 4
    # Pin the path once. A later Apply cannot redirect this job's cwd or its
    # relative imports into a newer revision part way through execution.
    lease_value["runtime_dir"] = str(runtime_job.parent)
    _atomic_json(lease, lease_value)
    child_env = _job_env(app_token)
    job_state = DATA_DIR / "apps" / str(app_id) / "job-state"
    job_state.mkdir(parents=True, exist_ok=True)
    child_env["APP_JOB_STATE_DIR"] = str(job_state)
    try:
      # Every job of a declaring app needs its env: a Bash job's `python3`
      # resolves to it through PATH.
      python_env = app_python_env.resolve_env(DATA_DIR, app_id, runtime_job.parent)
    except app_python_env.PythonEnvUnavailable as exc:
      _log(app_id, f"failed: {runtime_job.name}: {exc}")
      return 4
    child_env = app_python_env.activated_environment(child_env, python_env)
    # The run marker names this job's processes, so the storage guard stops a
    # job that keeps writing once the volume is critical (see
    # process_groups.stop_agent_commands), exactly as it stops agent commands.
    child_env[RUN_MARKER_ENV] = run_marker(f"app-job:{app_id}:{uuid.uuid4().hex}")
    try:
      command = _job_command(runtime_job, app_id, python_env)
    except (OSError, ManifestContractError) as exc:
      _log(app_id, f"rejected: invalid job declaration {runtime_job}: {exc}")
      return 4
    # Uninstall sends TERM to this entire process group. Keep the supervisor
    # alive to retain its lease while a TERM-ignoring child needs the existing
    # KILL fallback; exec resets the child's caught handler to the default.
    previous_sigterm = signal.signal(signal.SIGTERM, lambda *_args: None)
    try:
      started = time.monotonic()
      child = subprocess.Popen(
        command,
        cwd=str(runtime_job.parent),
        env=child_env,
        # If the supervisor crashes, the actual job keeps the single-flight
        # lock until it and any inheriting descendants exit.
        pass_fds=(run_lock_fd,),
      )
      rc = child.wait()
      duration_ms = int((time.monotonic() - started) * 1000)
    finally:
      signal.signal(signal.SIGTERM, previous_sigterm)
    if scheduled:
      _emit_cron_outcome(app_id, resolved, rc, duration_ms)
    if rc != 0:
      _log(app_id, f"job exited rc={rc}: {resolved}")
    _reclaim_job_file_cache(app_id)
    return rc
  finally:
    lease.unlink(missing_ok=True)
    try:
      lease.parent.rmdir()
    except OSError:
      pass


def run() -> int:
  argv = sys.argv[1:]
  wait_for_ready = argv[:1] == ["--wait-for-ready"]
  if wait_for_ready:
    argv = argv[1:]
  scheduled = argv[:1] == ["--scheduled"]
  if scheduled:
    argv = argv[1:]
  wall_clock = None
  if argv[:1] == ["--wall-clock"]:
    if len(argv) < 3:
      _log("?", "rejected: incomplete wall-clock argv")
      return 2
    wall_clock = (argv[1], argv[2])
    argv = argv[3:]
  if len(argv) != 2 or not re.fullmatch(r"[0-9]+", argv[0]):
    _log(argv[0] if argv else "?", "rejected: bad argv")
    return 2
  app_id = int(argv[0])
  job = Path(argv[1])
  if job.is_symlink():
    _log(app_id, f"rejected: symlinked job {job}")
    return 2
  try:
    apps_root = (DATA_DIR / "apps").resolve(strict=True)
    resolved = job.parent.resolve(strict=True) / job.name
  except (OSError, RuntimeError):
    _log(app_id, f"rejected: unresolvable job {job}")
    return 2
  if (
    resolved.parent.parent != apps_root
    or job.name in ("", ".", "..")
  ):
    _log(app_id, f"rejected: job outside apps root {resolved}")
    return 2
  if wall_clock is not None:
    tz_name, zone_cron = wall_clock
    try:
      if not _claim_wall_clock_run(app_id, resolved, tz_name, zone_cron):
        return 0
    except (OSError, ValueError) as exc:
      _log(app_id, f"rejected: invalid wall-clock schedule ({exc})")
      return 2

  run_lock = _acquire_app_run_lock(app_id)
  if run_lock is None:
    _log(app_id, "skipped: another job for this app is still running")
    return 0
  try:
    return _execute_job(
      app_id,
      resolved,
      wait_for_ready=wait_for_ready,
      scheduled=scheduled,
      run_lock_fd=run_lock.fileno(),
    )
  finally:
    run_lock.close()


if __name__ == "__main__":
  try:
    raise SystemExit(run())
  except SystemExit:
    raise
  except BaseException as exc:
    # A crash in the supervisor itself (lease publication, /proc read,
    # Popen) must not die silently under cron. Outside the child-wait window,
    # SIGTERM keeps its default action; _execute_job ignores it only while it
    # must retain the lease through uninstall's TERM/KILL process-group grace.
    _log(sys.argv[1] if len(sys.argv) > 1 else "?", f"crashed: {exc!r}")
    raise
