"""What a turn restores after its provider compacts context mid-turn.

A turn's start message carries the Goal brief, for a top-level chat the open
owner-request list and for a project's chat the project's rules; the
session's first message carried the installed skills. Provider-native
compaction inside a running turn can summarize them all away, so each
provider's post-compaction boundary takes them again, read fresh at that
moment. Skills, and the project's own instructions, memory and skills, come
back as file or folder names only: providers clip long hook context, and the
agent can read the files (`/api/skills` has the skills' descriptions).

- Claude: a ``SessionStart`` callback (source ``compact``) adds them to the
  very request that continues the compacted turn; ``PreCompact`` marks the
  need, and the next root ``PostToolUse`` result is the fallback boundary.
  A Claude helper-host turn (a subagent, for which the CLI runs no
  ``SessionStart`` hooks) uses ``PostToolUse`` only.
- Codex: a ``SessionStart`` command hook matching ``^compact$``
  (``scripts/codex_goal_brief_hook.py``), whose call is itself the signal.
  It is the only in-turn path: a hook Codex did not discover, or whose call
  failed, leaves the restore to the next turn start and ``owner_input`` list.

Each turn gets back only what its start gives. A delegated helper gets its
assignment brief: the owner's request list belongs to the top-level chat, and
a helper asks its parent instead. Neither a helper nor a confined agent is
given the skill list.
"""
from __future__ import annotations

import asyncio
import logging
from pathlib import Path

log = logging.getLogger(__name__)


class CompactionContextRefresh:
  """Carry one fresh copy of a turn's restorable context across compaction.

  Turn starts already carry it. Within a turn, a provider that compacts its
  context marks this stale, and the next supported provider boundary takes
  the current text once. Nothing is stored in the transcript and no model
  call is added. The loader opens its own short session: provider turns run
  after the request session is released.

  Delivery is exactly once per need: concurrent boundaries (parallel tool
  results) serialize, a failed load keeps the need for the next boundary, and
  a compaction during an in-flight load is a new need, never absorbed by it.
  """

  def __init__(self, load):
    self._load = load
    self._marked = 0
    self._delivered = 0
    self._lock = asyncio.Lock()

  @property
  def stale(self):
    return self._marked > self._delivered

  def mark_compacted(self):
    self._marked += 1

  async def take(self):
    if not self.stale:
      return ""
    async with self._lock:
      need = self._marked
      if need <= self._delivered:
        return ""
      try:
        text = await asyncio.to_thread(self._load)  # unsettled: read-only (loads the turn's context)
      except Exception:
        log.warning("Compaction context refresh failed; retrying at the next boundary",
                    exc_info=True)
        return ""
      # Empty text is a successful load: nothing is left to restore.
      self._delivered = need
    return text or ""


def compaction_context(db, chat_id, run_id, *, delegated, skills=False):
  """The skills, the project's rules, how the turn names its version of the
  project, the Goal brief and a top-level turn's open requests, now.

  The lead line names where each part is read whole, so a provider that
  clips hook context still points the agent at the full reads.
  """
  from app.chat_context import project_reminder
  from app.config import get_settings
  from app.goals import turn_goal_brief

  parts = []
  reads, naming = project_reminder(db, chat_id, get_settings().data_dir)
  if naming:
    # First: nothing the agent can read again says it.
    parts.append(naming)
    reads.append("how this turn names its version of the project follows")
  brief = turn_goal_brief(db, chat_id, run_id, delegated=delegated)
  if brief:
    parts.append(brief)
    # A helper re-reads its brief with read_goal; a coordinator's overview is
    # update_goal with no arguments (read_goal there only expands a task).
    reads.append("current Goal brief follows (" + (
      "read_goal re-reads it" if delegated else "update_goal with no arguments shows the plan"
    ) + ")")
  if not delegated:
    from app.owner_input_requests import build_open_requests_context
    # No "the owner wrote" framing: no owner message follows this text, and
    # the turn-start or steered copy that carried it was already acted on.
    requests = build_open_requests_context(db, chat_id)
    if requests:
      parts.append(requests)
      reads.append("open owner requests follow (owner_input with op list shows them)")
  if skills:
    from app.chat import AVAILABLE_SKILLS_CONTEXT_LIMIT
    from app.skills import installed_skill_files
    files = installed_skill_files(
      Path(get_settings().data_dir) / "shared" / "skills", limit=AVAILABLE_SKILLS_CONTEXT_LIMIT)
    if files:
      reads.append("installed skills, each read in full before its kind of work (GET /api/skills "
                   f"describes them): {files}")
  if not reads:
    return ""
  return "\n".join((f"Context was compacted; {'; '.join(reads)}.", "\n\n".join(parts))).rstrip()


def compaction_context_refresh(chat_id, run_id, *, delegated, skills=False):
  def load():
    from app.database import SessionLocal
    with SessionLocal() as db:
      return compaction_context(db, chat_id, run_id, delegated=delegated, skills=skills)
  return CompactionContextRefresh(load)
