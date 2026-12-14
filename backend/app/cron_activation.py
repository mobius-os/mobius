"""When a zone-local daily schedule became active, kept apart from its claims.

The runner's per-date claim says which local dates already ran. It cannot say
whether the schedule was active at an occurrence: a schedule removed and
restored later keeps yesterday's claim, and one ticking since before a restart
has none. Catch-up needs the question "was this schedule live then?", so the
moment it became live is recorded beside the durable declaration, in the
platform-owned schedule directory (``app-schedules/<app id>/``).

Registration records it, unchanged re-registration (boot replay, a repeated
apply) keeps it, a different schedule or one removed and restored gets a new
one, and the runner records one for a schedule it meets with none (declared
before this record existed). Stdlib only: the every-minute gate loads it.
"""

import json
import os
import tempfile
from datetime import datetime, timezone
from pathlib import Path

SCHEDULES_DIRNAME = "app-schedules"
_ACTIVATION_FILE = "wall-clock-activation.json"


def _minute(moment: datetime) -> datetime:
  return moment.astimezone(timezone.utc).replace(second=0, microsecond=0)


def activation(state_dir: Path, tz_name: str, zone_cron: str) -> datetime | None:
  """The recorded activation of exactly this schedule, or ``None``."""
  try:
    value = json.loads((state_dir / _ACTIVATION_FILE).read_text(encoding="utf-8"))
    if value["timezone"] != tz_name or value["zone_cron"] != zone_cron:
      return None
    return datetime.fromisoformat(value["activated_at"]).astimezone(timezone.utc)
  except (OSError, ValueError, TypeError, KeyError, AttributeError):
    return None


def ensure_activation(
  state_dir: Path,
  tz_name: str,
  zone_cron: str,
  now: datetime,
) -> datetime:
  """The activation of this schedule, recording ``now`` when it has none.

  Minute precision: a schedule met in its own occurrence minute still owns
  that occurrence.
  """
  recorded = activation(state_dir, tz_name, zone_cron)
  if recorded is not None:
    return recorded
  moment = _minute(now)
  state_dir.mkdir(parents=True, exist_ok=True)
  fd, tmp = tempfile.mkstemp(dir=str(state_dir), prefix=".activation-", suffix=".tmp")
  try:
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
      json.dump({
        "schema": 1,
        "timezone": tz_name,
        "zone_cron": zone_cron,
        "activated_at": moment.isoformat(),
      }, handle, sort_keys=True)
    os.replace(tmp, state_dir / _ACTIVATION_FILE)
  except BaseException:
    try:
      os.unlink(tmp)
    except OSError:
      pass
    raise
  return moment


def clear_activation(state_dir: Path) -> None:
  """The schedule is no longer declared: the next one starts afresh."""
  (state_dir / _ACTIVATION_FILE).unlink(missing_ok=True)
