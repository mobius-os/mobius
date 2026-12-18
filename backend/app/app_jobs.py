"""Supervised lifecycle for manifest-declared app jobs.

Both cron and the run-now endpoint enter through ``app-job-runner.py``.  The
wrapper publishes a process-group lease before checking the live app row, so an
uninstall either sees and kills the group or wins first and makes the wrapper's
live check fail.  PID reuse is guarded by Linux ``/proc`` start ticks.
"""

from __future__ import annotations

import json
import logging
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

from app import settled
from app.config import get_settings

log = logging.getLogger(__name__)


_BAKED_RUNNER = Path("/app/scripts/app-job-runner.py")


def _live_runner() -> Path:
  return Path(__file__).resolve().parent.parent / "scripts" / "app-job-runner.py"


def runner_script() -> Path:
  live = _live_runner()
  if live.is_file():
    return live
  return _BAKED_RUNNER


def installed_runner_paths() -> frozenset[str]:
  """The two places the app-job runner can be installed: the live platform copy
  and the one baked into the image. A crontab line may name either."""
  return frozenset({str(_live_runner()), str(_BAKED_RUNNER)})


def runner_command(
  app_id: int, job_path: Path, *, wait_for_ready: bool = False,
) -> list[str]:
  """Build the common supervisor command for one app job.

  Bootstrap installs happen inside FastAPI's lifespan, before the server can
  answer the capability calls the supervisor makes.  Only that launch path
  needs to wait for the already-defined readiness contract; ordinary cron and
  manual jobs run against an already-serving backend.
  """
  command = [sys.executable, str(runner_script())]
  if wait_for_ready:
    command.append("--wait-for-ready")
  command.extend((str(app_id), str(job_path)))
  return command


def launch_app_job(
  app_id: int, job_path: Path, source_dir: Path, *, wait_for_ready: bool = False,
):
  """Launch the common wrapper detached from the API worker's pipes."""
  env = dict(os.environ)
  # The runner is also invoked by cron, so it cannot rely on the shell's
  # localhost default.  Every direct launch receives the same configured base
  # URL the backend itself uses.
  env["API_BASE_URL"] = get_settings().api_base_url
  return subprocess.Popen(
    runner_command(app_id, job_path, wait_for_ready=wait_for_ready),
    stdout=subprocess.DEVNULL,
    stderr=subprocess.DEVNULL,
    cwd=str(source_dir),
    env=env,
    close_fds=True,
    start_new_session=True,
  )


def _start_ticks(pid: int) -> int | None:
  try:
    # comm may contain spaces and ')'; the fields after the final ')' start at
    # process state (field 3), making starttime (field 22) index 19 here.
    tail = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
    return int(tail[19])
  except (OSError, ValueError, IndexError):
    return None


def terminate_app_jobs(app_id: int, *, grace_seconds: float = 5.0) -> int:
  """TERM/KILL every verified process group leased by ``app_id``."""
  leases = Path(get_settings().data_dir) / "run" / "app-jobs" / str(app_id)
  if not leases.is_dir():
    return 0
  verified: list[tuple[int, int, Path]] = []
  signalled = 0
  for lease in leases.glob("*.json"):
    try:
      value = json.loads(lease.read_text(encoding="utf-8"))
      pid = int(value["pid"])
      ticks = int(value["start_ticks"])
    except (OSError, ValueError, TypeError, KeyError):
      lease.unlink(missing_ok=True)
      continue
    if _start_ticks(pid) != ticks:
      lease.unlink(missing_ok=True)
      continue
    verified.append((pid, ticks, lease))
    try:
      os.killpg(pid, signal.SIGTERM)
      signalled += 1
    except ProcessLookupError:
      lease.unlink(missing_ok=True)
    except PermissionError:
      continue

  deadline = time.monotonic() + max(0.0, grace_seconds)
  while verified and time.monotonic() < deadline:
    still_running = []
    for pid, ticks, lease in verified:
      if lease.exists() and _start_ticks(pid) == ticks:
        still_running.append((pid, ticks, lease))
      else:
        lease.unlink(missing_ok=True)
    verified = still_running
    if verified:
      time.sleep(0.05)
  for pid, ticks, lease in verified:
    if _start_ticks(pid) != ticks:
      lease.unlink(missing_ok=True)
      continue
    try:
      os.killpg(pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
      pass
    lease.unlink(missing_ok=True)
  try:
    leases.rmdir()
  except OSError:
    pass
  return signalled


async def stop_jobs_with_revoked_credentials(app_id: int) -> None:
  """Stop the app's running jobs after a change that refuses their tokens.

  A job's app token names the app's ``token_nonce`` and the consent
  acceptance it was minted under (``app_consent.session_id``). An update that
  leaves the app awaiting review, a new acceptance, taking access back, or a
  data wipe (new nonce) makes the backend refuse that token from then on, yet
  a long-running job would keep retrying with it and hold the per-app run
  lock, so no fresh run could start until it gave up on its own. Ending it
  lets the next scheduled run mint a valid credential (or, while the app is
  dormant, wait for the owner's answer). Call it after the change commits,
  or before it when a live job could undo the change, as with a data wipe.
  Best effort: a failure is logged and the token's lifetime still bounds it.
  """
  try:
    await settled.run_settled(terminate_app_jobs, app_id)
  except Exception:
    log.exception("Could not stop app %s jobs after their credential was revoked", app_id)
