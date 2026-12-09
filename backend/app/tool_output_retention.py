"""Owner-configurable retention for the full text of large tool outputs.

A large tool result is reduced on the event funnel to a bounded head+tail
excerpt that stays in the transcript forever; only its complete text lives in
``tool_outputs`` for lazy expansion (see ``models.ToolOutput``). That side
table grows with every long command and is usually the largest part of the
database, while a chat nobody has touched for weeks rarely needs more than the
excerpt. This sweep releases the complete text of such idle chats. The chat
keeps its excerpt, the shell says the full output is no longer kept, and the
compaction briefing already tells agents to report an unavailable original.

What is never released here:

- anything in a chat written to, sent to, or run within the retention window,
  or holding a nonterminal run;
- pinned chats (the owner marked them as worth keeping);
- soft-deleted chats, which stay fully recoverable until
  ``chat_retention.purge_expired_chat_tombstones`` removes them, their
  outputs included;
- complete edit diffs (``edit-diff-*``): they are the record of what a chat
  changed and back the chat-changes view and Contribute's path detection.

The window is the owner's choice: ``tool_output_retention_days`` in
``/data/shared/agent-settings.json`` takes a positive number of days or
``"forever"``. An unrecognised value keeps everything, because a typo must not
delete owner data.

Deleting rows frees SQLite pages for reuse; the database file itself shrinks
only after a VACUUM (or incremental_vacuum when auto_vacuum=INCREMENTAL), which
this sweep never runs.
"""

from __future__ import annotations

import json
import logging
import time
from collections import defaultdict
from datetime import datetime, timedelta
from pathlib import Path
from typing import Callable

from sqlalchemy import and_, delete, or_, select
from sqlalchemy.orm import Session

from app import models
from app.timeutil import now_naive_utc


log = logging.getLogger("mobius.tool_output_retention")

RETENTION_SETTING_KEY = "tool_output_retention_days"
KEEP_FOREVER = "forever"
# Idle for a month means no owner message, no agent run and no row write in
# that chat for 30 days. The excerpt (head, tail and final receipt line) stays,
# so this trades only the middle of long outputs in dormant chats.
DEFAULT_RETENTION_DAYS = 30

# A batch is one short write transaction. Rows average tens of KB but can be
# megabytes, and SQLite walks each row's overflow chain while deleting it, so
# keep batches small and yield between them to the chat writer.
BATCH_ROWS = 32
BATCH_PAUSE_SECS = 0.2
# One pass releases at most this many rows; a backlog continues next pass.
MAX_ROWS_PER_PASS = 2000

# The key prefix ``tool_edit_preview.edit_diff_sidecar_id`` gives every
# complete edit diff.
_EDIT_DIFF_PREFIX = "edit-diff-"


def configured_retention_days(agent_settings: dict) -> int | None:
  """Return the retention window in days, or None to keep every output."""
  value = agent_settings.get(RETENTION_SETTING_KEY, DEFAULT_RETENTION_DAYS)
  if value == KEEP_FOREVER:
    return None
  if isinstance(value, int) and not isinstance(value, bool) and value > 0:
    return value
  log.warning(
    "ignoring unrecognised %s=%r; keeping every tool output",
    RETENTION_SETTING_KEY, value,
  )
  return None


def _idle_chat_ids(cutoff: datetime):
  """Chats with no activity since ``cutoff`` whose outputs may be released.

  Every column here is in ``ix_chats_drawer_v2``, so SQLite answers it from
  that covering index without touching the transcript mirror in each row.
  A NULL timestamp never compares older than the cutoff, so it keeps the chat.
  """
  return select(models.Chat.id).where(
    models.Chat.deleted_at.is_(None),
    models.Chat.pinned_at.is_(None),
    models.Chat.updated_at < cutoff,
    or_(models.Chat.activity_at.is_(None), models.Chat.activity_at < cutoff),
    ~models.Chat.id.in_(
      select(models.ChatRun.chat_id).where(
        models.ChatRun.status.in_(models.NONTERMINAL_RUN_STATUSES),
      )
    ),
  )


def _releasable(cutoff: datetime):
  return and_(
    models.ToolOutput.chat_id.in_(_idle_chat_ids(cutoff)),
    ~models.ToolOutput.tool_use_id.startswith(_EDIT_DIFF_PREFIX),
  )


def release_idle_chat_tool_outputs(
  session_factory: Callable[[], Session],
  *,
  retention_days: int | None,
  now: datetime | None = None,
  batch_rows: int = BATCH_ROWS,
  max_rows: int = MAX_ROWS_PER_PASS,
  pause_secs: float = BATCH_PAUSE_SECS,
) -> dict:
  """Release complete tool outputs of chats idle beyond the retention window.

  Runs off the request path in bounded batches: each batch reads at most
  ``batch_rows`` keys (from the primary-key index, never the payload) and
  deletes them in its own short transaction. The DELETE repeats the
  eligibility test, so a chat that becomes active between the read and the
  write keeps its outputs, and a row written after the cutoff is never
  released. Returns ``status`` (``kept_forever``, ``done`` or ``backlog``),
  ``released`` rows and ``batches``.
  """
  if retention_days is None:
    return {"status": "kept_forever", "released": 0, "batches": 0}
  cutoff = (now or now_naive_utc()) - timedelta(days=retention_days)
  released = 0
  batches = 0
  after: tuple[str, str] = ("", "")
  while released < max_rows:
    limit = min(batch_rows, max_rows - released)
    with session_factory() as db:
      keys = db.execute(
        select(models.ToolOutput.chat_id, models.ToolOutput.tool_use_id)
        .where(
          _releasable(cutoff),
          or_(
            models.ToolOutput.chat_id > after[0],
            and_(
              models.ToolOutput.chat_id == after[0],
              models.ToolOutput.tool_use_id > after[1],
            ),
          ),
        )
        .order_by(models.ToolOutput.chat_id, models.ToolOutput.tool_use_id)
        .limit(limit)
      ).all()
      if not keys:
        return {"status": "done", "released": released, "batches": batches}
      after = tuple(keys[-1])
      by_chat: dict[str, list[str]] = defaultdict(list)
      for chat_id, tool_use_id in keys:
        by_chat[chat_id].append(tool_use_id)
      for chat_id, tool_use_ids in by_chat.items():
        result = db.execute(
          delete(models.ToolOutput)
          .where(
            models.ToolOutput.chat_id == chat_id,
            models.ToolOutput.tool_use_id.in_(tool_use_ids),
            models.ToolOutput.created_at < cutoff,
            _releasable(cutoff),
          )
          .execution_options(synchronize_session=False)
        )
        released += max(result.rowcount or 0, 0)
      db.commit()
    batches += 1
    if len(keys) < limit:
      return {"status": "done", "released": released, "batches": batches}
    if pause_secs:
      time.sleep(pause_secs)
  return {"status": "backlog", "released": released, "batches": batches}


def _owner_retention_days(data_dir: str) -> int | None:
  """The owner's window, or None (keep everything) when it cannot be read.

  The shared settings loader treats an unreadable file as empty, which here
  would mean the default window: a syntax slip in a file whose owner chose
  "forever" must keep everything instead.
  """
  path = Path(data_dir) / "shared" / "agent-settings.json"
  try:
    settings = json.loads(path.read_text(encoding="utf-8"))
  except FileNotFoundError:
    settings = {}
  except (OSError, ValueError):
    settings = None
  if not isinstance(settings, dict):
    log.warning("cannot read %s; keeping every tool output", path)
    return None
  return configured_retention_days(settings)


def sweep_tool_output_retention(data_dir: str) -> dict:
  """One periodic pass under the owner's configured retention window."""
  from app.database import SessionLocal

  return release_idle_chat_tool_outputs(
    SessionLocal, retention_days=_owner_retention_days(data_dir),
  )
