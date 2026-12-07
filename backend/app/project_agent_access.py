"""How far a project's AI agents reach: app agent access (``agent_roles``)
for Projects, decided by whether the project is shared.

  private ... the owner's agent has full access, as in any of their chats
  confined .. (anyone else is a member, or has been since the owner last
              trusted the project) every agent chat runs locked down: an
              Edit room on the project's files, with the web and questions
              to the owner

Members' edits are files the owner's agent then reads, so in a shared
project a hidden instruction in one could otherwise steer an agent that
holds the owner's whole Möbius. A locked-down chat runs each turn in the app
agent's room (``agent_roles.Room``, ``ProjectRoom``) with its own copy of the
project as its files (``agent_workspaces``: what it changes there reaches the
project through the write path after every tool call; a read-only room reads
the project's folder),
the Agent Gateway as its only way to its model, and a key
(``agent_roles.AgentKey`` with ``project``) that is the owner's run-bound
agent bearer narrowed to the room's allow-list. A project has no app
credential, so the key names the project, and it stops working the moment
the project's access differs from its grant (``deps``). When a project
becomes confined or is trusted again, its running agent turns that started
under the other access are stopped.

A room never writes the project's own ``.git`` folder: an editing agent
commits only in its copy, and members cannot reach it through the file API.
Rooms could write it before agents had copies, and what they wrote stays. So
Möbius's own Git, which runs in that folder, never starts a program the
repository's settings name in a confined project (``project_git``), and a
project stays confined until its owner, with it private again, explicitly
trusts its files and Git settings (``trust``).

Not covered yet: the project's builds, and an app Apply from a linked app's
project, still run as the backend user on files the agent (or a member)
wrote. Running them, and app Git, in rooms follows app jobs and services, the
next step named in #2154; until then an agent in a shared project on an app's
source folder can read it but not change it.
"""

from __future__ import annotations

import logging
from typing import Any

from dataclasses import dataclass

from app.agent_roles import AgentRole, Room, tools_prompt, web_sentence

log = logging.getLogger(__name__)

# Every agent chat of a shared project: the project's files, the web and
# questions to the owner; nothing else.
SHARED_ROLE = AgentRole("edit", ("ask", "web"), "")
# A shared project on an installed app's source folder reads it only: Möbius's
# app Git (Apply, updates, rebuild checks; ``app_git``) runs in that folder as
# the backend user with the repository's own settings, so an agent that could
# write its ``.git`` could start a program there. Members edit it as usual.
SHARED_APP_SOURCE_ROLE = AgentRole("read", ("ask", "web"), "")


def is_shared(db: Any, project_id: str) -> bool:
  """Whether anyone besides the owner is a member of the project now."""
  from app import models
  return db.query(models.ProjectMember.id).filter(
    models.ProjectMember.project_id == str(project_id),
    models.ProjectMember.revoked_at.is_(None),
  ).first() is not None


def is_confined(db: Any, project: Any) -> bool:
  """Whether the project's agents run in rooms and its Git distrusts the
  repository's own settings: while it is shared, and afterwards until the
  owner trusts it again. A membership that ended before the owner last
  trusted the project no longer counts."""
  from sqlalchemy import or_
  from app import models
  query = db.query(models.ProjectMember.id).filter(
    models.ProjectMember.project_id == str(project.id),
  )
  if project.trusted_at is not None:
    query = query.filter(or_(
      models.ProjectMember.revoked_at.is_(None),
      models.ProjectMember.revoked_at >= project.trusted_at,
    ))
  return query.first() is not None


def trust(db: Any, project: Any) -> None:
  """The owner trusts a private project's files and Git settings again:
  its agents get full access and Möbius's Git reads its settings. Whatever a
  member's agent wrote while it was shared, including ``.git``, is trusted
  from now on."""
  from app.timeutil import now_naive_utc
  if is_shared(db, project.id):
    raise ValueError("Remove everyone else from this project before trusting it again.")
  project.trusted_at = now_naive_utc()
  db.commit()
  sharing_changed(str(project.id))


def role_for(db: Any, project: Any) -> AgentRole | None:
  """The role a project's agents run confined by: None (full access) unless
  the project is confined."""
  if project is None or not is_confined(db, project):
    return None
  return SHARED_APP_SOURCE_ROLE if _on_app_source(db, project) else SHARED_ROLE


def _on_app_source(db: Any, project: Any) -> bool:
  from pathlib import Path
  from app import models
  from app.routes.projects import _project_root
  root = _project_root(project).resolve()
  return any(
    Path(source).resolve() == root
    for (source,) in db.query(models.App.source_dir).filter(
      models.App.deleted_at.is_(None), models.App.source_dir.isnot(None),
    )
  )


def grant(db: Any, project: Any) -> str | None:
  """What a project's agents may run with now (``agent_roles._run_grants``),
  or None for a deleted project."""
  if project is None or getattr(project, "deleted_at", None) is not None:
    return None
  role = role_for(db, project)
  return f"project:{role.grant if role else 'admin'}"


async def stop_runs_outside_grant(db: Any, project_id: str) -> bool:
  """Stop the project's agent turns that started under the other access.
  Returns False when a turn could not be stopped."""
  from app import models
  from app.agent_roles import stop_runs_not_under

  def current(state_db: Any, _chat_id: str) -> str | None:
    return grant(state_db, state_db.get(models.Project, project_id))

  return await stop_runs_not_under(db, models.Chat.project_id == project_id, current)


def sharing_changed(project_id: str) -> None:
  """For a synchronous route that just changed who shares a project, or
  trusted it again: stop its turns running under the other access. A turn
  that cannot be stopped is still held to the new access by its key from its
  next request (a locked-down one), or ends with its turn (a full-access
  one)."""
  from anyio import from_thread
  from app.database import SessionLocal

  async def stop() -> bool:
    with SessionLocal() as db:
      return await stop_runs_outside_grant(db, project_id)

  try:
    if not from_thread.run(stop):
      log.warning("a running chat of project %s could not be stopped", project_id)
  except Exception:
    log.exception("stopping project %s's chats after a sharing change failed", project_id)


def system_prompt(
  role: AgentRole, *, project_name: str, room: Room, context: str, custom: str | None,
  member: str | None = None,
) -> str:
  """The whole system prompt of a confined project agent. Like an app's room
  agent it gets no constitution, recent chats or Memory, only its reach and
  the project's own context (instructions, knowledge). ``member`` names the
  project member whose own chat this is (``project_guest_chats``)."""
  reach = {
    "read": f"You can read this project's files in {room.data}, but not change them.",
    "write": f"You can read and change this project's files in {room.data}.",
    None: "You work in an empty folder and have no access to the owner's data.",
  }[role.spec.data]
  prompt = (
    f'You are an AI agent working in the Möbius project "{project_name}", with '
    f"{role.spec.label} access. Other people work on this project too. {reach} "
    f"{web_sentence(room)} The owner's other projects, apps, accounts and "
    "everything else are blocked by the system. You cannot install packages. "
    + tools_prompt(role, room)
  )
  if member:
    prompt += (
      f"\n\nYou are talking with {member}, a member of this project, in their "
      "own chat; the project's owner does not read it. Your questions and "
      f"approval requests go to {member}."
    )
  if context and role.spec.data is not None:
    prompt += "\n\n" + context.strip()
  if custom:
    prompt += "\n\nThis chat's own instructions follow.\n\n" + custom.strip()
  return prompt


# Set in an editing project agent's room: it works in its own copy.
PROJECT_COPY_ENV = "MOBIUS_PROJECT_COPY"


@dataclass(frozen=True)
class ProjectRoom(Room):
  """An app room (``agent_roles.Room``) whose files are a project's. One that
  may change them also asks the owner before its agent's copy removes many
  files at once (``deletion_cards``)."""

  @property
  def control_tools(self) -> tuple[str, ...]:
    tools = super().control_tools
    if self.role.spec.data == "write":
      from app.platform_tools import DELETION_TOOL_NAMES
      tools = (*tools, *DELETION_TOOL_NAMES)
    return tools

  def fence_args(self) -> list[str]:
    args = super().fence_args()
    if self.role.spec.data != "write":
      return args
    return [*args[:-1], "--keep-env", PROJECT_COPY_ENV, "--"]

  def env(self, key: str) -> dict[str, str]:
    """An editing agent's own copy is marked, so Codex's tool hook asks for
    what changed after each step (``routes/project_agent``) only there."""
    env = super().env(key)
    if self.role.spec.data == "write":
      env[PROJECT_COPY_ENV] = "1"
    return env


def room_routes(key: Any, chat: str) -> list[tuple[frozenset[str], str]]:
  """What a project room's key (``agent_roles.AgentKey``) may call beyond an
  app room's, given the run's own chat as a regex. An agent that may change
  files works in its own copy: Codex's tool hook publishes it and hears of
  others' changes (``routes/project_agent``), and the agent asks before the
  copy removes many files at once (``deletion_cards``)."""
  from app.agent_roles import ROLES
  role = ROLES.get(key.role)
  if role is None or role.data != "write":
    return []
  return [
    (frozenset({"GET"}), rf"/api/project-agent/{chat}/notes"),
    (frozenset({"POST"}), rf"/api/chats/{chat}/deletion-confirmation(/[^/]+/settle)?"),
  ]
