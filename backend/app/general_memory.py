"""Whether a chat's agent may use the owner's general memory.

General memory is everything Möbius knows from outside a project: the graph of
the installed app that owns shared memory (``memory_provider``) and the
summaries of the owner's recent chats. The owner can turn it off for one
project; that project's agents then work from its own knowledge alone.

The choice lives in the project's owner-private state
(``project_knowledge.load_state``), outside the files members and agents edit.
It reaches agents in four ways, all decided here:

* new chats leave the memory app's instructions out of their prompt snapshot
  until it is on (``system_prompts``) and get only this project's recent-chat
  summaries;
* chats elsewhere get no summaries of this project's chats
  (``chat_context.recent_chat_summary_order``);
* the project's knowledge block says so every turn, because a chat that began
  before the change keeps its prompt (``project_knowledge.agent_block``);
* the memory app's tools refuse the call (``routes/app_tools``). They stay in
  the tool list, which providers may read before any chat is known.

A project agent has the owner's full access unless the project is shared, so
this withholds general memory and says not to look for it; it is not a wall.
A shared project's agents run in rooms that never had general memory
(``project_agent_access``), whatever the choice here says.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from sqlalchemy.orm import Session

from app import models, project_knowledge
from app.config import get_settings
from app.memory_provider import SHARED_MEMORY_PROVIDER_TIER, shared_memory_level

REFUSAL = (
  "General memory is off for this project, so this tool is not available here. "
  "Work from the project's own knowledge. The owner can turn general memory on "
  "in the project's Settings > Memory."
)


def chosen(project_id: str) -> bool:
  """The owner's choice for one project; on until they turn it off."""
  return project_knowledge.general_memory_on(
    project_knowledge.load_state(Path(get_settings().data_dir), project_id),
  )


def withheld_project(db: Session, chat: models.Chat | None) -> str | None:
  """The project whose choice keeps general memory from this chat, or None.

  A helper works for the chat that started it, so it follows that chat's
  project, however many helpers are in between."""
  seen: set[str] = set()
  while chat is not None and chat.id not in seen:
    if chat.project_id:
      return None if chosen(chat.project_id) else chat.project_id
    seen.add(chat.id)
    row = db.query(models.Delegation.parent_chat_id).filter(
      models.Delegation.child_chat_id == chat.id,
    ).first()
    chat = db.get(models.Chat, row[0]) if row is not None else None
  return None


def chats_kept_inside(db: Session) -> set[str]:
  """The chats whose summaries other work does not get: those of projects
  without general memory, by the owner's choice or because they are shared,
  and the helpers those chats started, which are not filed in the project."""
  from app.project_agent_access import is_confined
  projects = [
    project.id for project in db.query(models.Project)
    if not chosen(project.id) or is_confined(db, project)
  ]
  found = {row.id for row in db.query(models.Chat.id).filter(
    models.Chat.project_id.in_(projects),
  )}
  started = found
  while started:
    started = {row.id for row in db.query(models.Chat.id).join(
      models.Delegation, models.Delegation.child_chat_id == models.Chat.id,
    ).filter(
      models.Delegation.parent_chat_id.in_(started), models.Chat.project_id.is_(None),
    )} - found
    found |= started
  return found


def provided_by(contract: Any) -> bool:
  """Whether an app with this accepted contract owns the general memory."""
  return shared_memory_level(contract) == SHARED_MEMORY_PROVIDER_TIER
