"""How far a project's AI agents reach: app agent access (``agent_roles``)
for Projects, decided by whether the project is shared.

  private ... the owner's agent has full access, as in any of their chats
  confined .. (anyone else is a member, or has been since the owner last
              trusted the project) every agent chat runs locked down: an
              Edit room on the project's files, with the web, questions to
              the owner and package installs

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

A confined project's builds run in a room too (``project_builders``): its
files and the provider's script read-only, a scratch output, the download
exit below as its only network, and the guest limits. An app Apply from a
linked app's project still runs as the backend user, so an agent in a shared
project on an app's source folder can read it but not change it, and Apply
publishes members' edits there only once the owner has seen and confirmed
them (``app_source_review``).

``packages`` is a Projects-only tool, not one of the app tools
(``agent_roles.TOOLS``): an app cannot declare it. It gives the room a second
door, the logged exit that reaches public HTTPS sites only
(``egress_proxy``), points package managers at it, and lets the agent's copy
hold links, which package managers make (``agent_workspaces`` never follows
or publishes one).

A member's own chat (``project_guest_chats``) also runs with lower CPU and
I/O priority and is the first the kernel stops when memory runs out
(``mobius_fence --guest-limits``): the member's agent runs on the owner's
server.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Collection
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from app import transcript_rows
from app.agent_roles import ROOM_HOST, AgentRole, Room, tools_prompt, web_sentence

log = logging.getLogger(__name__)

PACKAGES = "packages"
# Every agent chat of a shared project: the project's files, the web,
# questions to the owner and package installs; nothing else.
SHARED_ROLE = AgentRole("edit", ("ask", PACKAGES, "web"), "")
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
  owner trusts it again."""
  return confined_since(db, project) is not None


def confined_since(db: Any, project: Any) -> Any:
  """When the project became confined (naive UTC), or None while it is not:
  its first member's arrival. A membership that ended before the owner last
  trusted the project no longer counts."""
  from sqlalchemy import func, or_
  from app import models
  query = db.query(func.min(models.ProjectMember.joined_at)).filter(
    models.ProjectMember.project_id == str(project.id),
  )
  if project.trusted_at is not None:
    query = query.filter(or_(
      models.ProjectMember.revoked_at.is_(None),
      models.ProjectMember.revoked_at >= project.trusted_at,
    ))
  return query.scalar()


def _room_access(db: Any, chat: Any) -> str | None:
  """Identifies the stretch of sharing a chat's agent is confined under: its
  project and when that became shared, or None while its agent has the
  owner's whole reach. A chat an app opened runs in the app's room instead."""
  from app import models
  if chat.project_id is None or chat.created_by_app_id is not None:
    return None
  since = confined_since(db, db.get(models.Project, chat.project_id))
  return None if since is None else f"{chat.project_id}@{since.isoformat()}"


def room_project_id(db: Any, chat_id: str) -> str | None:
  """The project in whose room the chat's agent runs now, or None while it has
  the owner's whole reach. A helper's own chat belongs to no project."""
  from app import models
  # Asked for every wait, helper and note: never load the chat itself, only the
  # project whose room it runs in (``_room_access``).
  project = db.query(models.Project).join(
    models.Chat, models.Chat.project_id == models.Project.id,
  ).filter(models.Chat.id == chat_id, models.Chat.created_by_app_id.is_(None)).first()
  return str(project.id) if project is not None and is_confined(db, project) else None


def holds_background_results(db: Any, chat_id: str) -> bool:
  """Whether results of the chat's helpers, waits and Goal dependencies are
  kept from its agent for now, because it runs in a shared project's room.

  A room can start none of them, so whatever is owed there was asked for by an
  agent with the owner's whole reach, before the project was shared or the chat
  was added to it, and may hold what only that agent could read. Each result
  stays owed on its own row and reaches the chat once the owner trusts the
  project again (``trust``)."""
  return room_project_id(db, chat_id) is not None


def cancel_waits(project_id: str, chat_id: str | None = None) -> None:
  """Cancel the waits still running in a confined project's chats, or in one of
  them: each keeps running a check, with the owner's whole reach, for a result
  ``holds_background_results`` keeps from the chat. A Restart card's own wait
  stays with its card. For a synchronous caller off the event loop; one that
  cannot be cancelled is logged, and its result is still held."""
  from app import models
  from app.chat_waits import cancel_wait
  from app.database import SessionLocal
  with SessionLocal() as db:
    project = db.get(models.Project, project_id)
    if project is None or not is_confined(db, project):
      return
    query = db.query(models.ChatWait).join(
      models.Chat, models.Chat.id == models.ChatWait.chat_id,
    ).filter(
      models.Chat.project_id == project_id,
      models.Chat.created_by_app_id.is_(None),
      models.ChatWait.status == "armed",
      models.ChatWait.kind != "platform_activation",
    )
    if chat_id is not None:
      query = query.filter(models.Chat.id == chat_id)
    for wait in query.all():
      try:
        cancel_wait(db, wait)
      except Exception:
        log.exception("a wait of shared project %s could not be cancelled", project_id)


def unseen_messages(db: Any, chat: Any, total: int) -> int:
  """How many of a chat's first messages its agent in the project's room never
  got, of ``total`` transcript rows: 0 unless its project is confined.

  A room starts without the earlier conversation, because that may hold what
  an agent read with the owner's whole reach (``chat.py``): what was said
  before the project was shared or the chat was added to it, or what a branch
  copied. The chat's first turn in the room saves where that ended
  (``start_in_room``); until then the agent has been given none of it. A
  reply stopped by the sharing can be saved late, above that turn's own
  message, so the place is that message rather than the number saved."""
  access = _room_access(db, chat)
  if access is None:
    return 0
  start = chat.room_start or {}
  if start.get("access") != access:
    return total
  cid = start.get("cid")
  asked = transcript_rows.client_message_seq(db, chat, cid) if cid else None
  return min(start["rows"] if asked is None else asked, total)


def runs_before_room(db: Any, chat: Any) -> set[str]:
  """The chat's runs from before its first one in the room. A reply of theirs
  saved late can also land below that place."""
  from app import models
  first = db.get(models.ChatRun, (chat.room_start or {}).get("run") or "")
  if first is None:
    return set()
  return {run_id for (run_id,) in db.query(models.ChatRun.id).filter(
    models.ChatRun.chat_id == chat.id, models.ChatRun.id != first.id,
    models.ChatRun.started_at <= first.started_at,
  )}


def room_runs(db: Any, chat_id: str) -> Any | None:
  """Selects a chat's runs in the project's room; None while its agent has
  the owner's whole reach. The room's agent may know only what these asked:
  before its first turn there is saved it asked nothing."""
  from sqlalchemy import false, or_, select
  from app import models
  chat = db.query(
    models.Chat.id, models.Chat.project_id, models.Chat.created_by_app_id, models.Chat.room_start,
  ).filter(models.Chat.id == chat_id).first()
  access = None if chat is None else _room_access(db, chat)
  if access is None:
    return None
  first = _first_room_run(db, chat) if (chat.room_start or {}).get("access") == access else None
  runs = select(models.ChatRun.id).where(models.ChatRun.chat_id == chat.id)
  if first is None:
    return runs.where(false())
  return runs.where(or_(
    models.ChatRun.id == first.id, models.ChatRun.started_at > first.started_at,
  ))


def _first_room_run(db: Any, chat: Any) -> Any | None:
  """The run that entered the room. A place saved by the 0144 migration does
  not name it, but starts at its message or its reply."""
  from app import models
  from app.chat_message_identity import assistant_message_run_id
  start = chat.room_start
  if start.get("run"):
    return db.get(models.ChatRun, start["run"])
  for seq in (start["rows"], start["rows"] + 1):
    row = transcript_rows.at(db, chat.id, seq) or {}
    if row.get("role") == "assistant":
      run_id = assistant_message_run_id(row.get("id"))
      return db.get(models.ChatRun, run_id) if run_id else None
  return None


def place_in_room(
  db: Any, chat: Any, run_id: str, earlier: int, cid: str | None,
) -> dict[str, Any] | None:
  """Where run ``run_id`` enters the project's room: at its own message
  ``cid``, with ``earlier`` transcript rows before it when the turn was
  saved; None once the chat has a place there. ``cid`` comes from the writer
  because a late reply can move those rows at any time after that."""
  access = _room_access(db, chat)
  if access is None or (chat.room_start or {}).get("access") == access:
    return None
  return {"access": access, "rows": earlier, "run": run_id, "cid": cid}


def start_in_room(
  db: Any, chat_id: str, run_id: str, project_id: str, place: dict[str, Any] | None,
) -> None:
  """Run ``run_id``'s agent is about to start in the project's room: at
  ``place`` (``place_in_room``) when it is the chat's first since the project
  was shared, or since the chat was added to it."""
  from app import models
  db.query(models.ChatRun).filter(models.ChatRun.id == run_id).update(
    {models.ChatRun.room_project_id: project_id}, synchronize_session=False)
  chat = db.get(models.Chat, chat_id) if place is not None else None
  if chat is not None and _room_access(db, chat) == place["access"]:
    chat.room_start = place
  db.commit()


def trust(db: Any, project: Any) -> None:
  """The owner trusts a private project's files and Git settings again:
  its agents get full access and Möbius's Git reads its settings. Whatever a
  member or their agent wrote while it was shared, including ``.git`` and the
  instructions, skills and memory agents follow (``project_knowledge``), is
  trusted from now on: the owner is told so where they choose this."""
  from app.timeutil import now_naive_utc
  if is_shared(db, project.id):
    raise ValueError("Remove everyone else from this project before trusting it again.")
  project.trusted_at = now_naive_utc()
  db.commit()
  sharing_changed(str(project.id))


def room_access(db: Any, chat_id: str) -> str | None:
  """``_room_access`` of the chat with this id, without loading its messages."""
  from app import models
  chat = db.query(models.Chat.project_id, models.Chat.created_by_app_id).filter(
    models.Chat.id == chat_id,
  ).first()
  return None if chat is None else _room_access(db, chat)


def role_for(db: Any, project: Any) -> AgentRole | None:
  """The role a project's agents run confined by: None (full access) unless
  the project is confined."""
  if project is None or not is_confined(db, project):
    return None
  return SHARED_APP_SOURCE_ROLE if _on_app_source(db, project) else SHARED_ROLE


def _on_app_source(db: Any, project: Any) -> bool:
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
  trusted it again: stop its turns running under the other access, and
  cancel a shared project's waits (``cancel_waits``). A turn that cannot be
  stopped is still held to the new access by its key from its next request (a
  locked-down one), or ends with its turn (a full-access one)."""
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
  # Once no turn with full access is left to start another.
  try:
    cancel_waits(project_id)
  except Exception:
    log.exception("cancelling project %s's waits after a sharing change failed", project_id)


def system_prompt(
  role: AgentRole, *, project_name: str, room: Room, custom: str | None,
  member: str | None = None, unseen: bool = False,
) -> str:
  """The whole system prompt of a confined project agent. Like an app's room
  agent it gets no constitution, recent chats or Memory, only its reach. The
  project's own context (instructions, knowledge, failed builds) comes with
  each message instead (``chat``), as in a private project: a provider keeps
  the prompt a session started with, so there it would never change. ``member``
  names the project member whose own chat this is (``project_guest_chats``);
  ``unseen`` says the chat has messages this agent never got
  (``unseen_messages``)."""
  reach = {
    "read": f"You can read this project's files in {room.data}, but not change them.",
    "write": f"You can read and change this project's files in {room.data}.",
    None: "You work in an empty folder and have no access to the owner's data.",
  }[role.spec.data]
  prompt = (
    f'You are an AI agent working in the Möbius project "{project_name}", with '
    f"{role.spec.label} access. Other people work on this project too. {reach} "
    f"{web_sentence(room)} The owner's other projects, apps, accounts and "
    "everything else are blocked by the system. "
    + (
      "You can install packages and download files from public websites "
      "over HTTPS (npm, pip and similar use the proxy already set); every "
      "download is recorded. "
      if PACKAGES in role.tools else "You cannot install packages. "
    )
    + tools_prompt(role, room)
    + "\n\nA message may carry this chat's Goal, started with /goal. Work until "
    "its whole outcome is done and checked, then finish it with update_goal "
    "(complete, or cancel when the person calls it off). A turn that ends "
    "with the Goal still open and no question waiting is taken as interrupted. "
    "No skill needs reading for this."
  )
  if unseen:
    prompt += (
      "\n\nThis chat began before you joined it. The person still sees its "
      "earlier messages, but you were not given them, because the project was "
      "shared. When they refer to something you cannot find, say so and "
      "ask for what you need instead of guessing."
    )
  if member:
    prompt += (
      f"\n\nYou are talking with {member}, a member of this project, in their "
      "own chat; the project's owner does not read it. Your questions and "
      f"approval requests go to {member}."
    )
  if custom:
    prompt += "\n\nThis chat's own instructions follow.\n\n" + custom.strip()
  return prompt


# --- the project's room ----------------------------------------------------------

# What package managers need to use the download door. Only https goes through
# it (the proxy refuses plain http), so the room's own http door to Möbius,
# the model gateway included, is never sent there.
_PROXY_ENV = ("HTTPS_PROXY", "https_proxy", "NO_PROXY", "no_proxy")

# Set in an editing project agent's room: it works in its own copy.
PROJECT_COPY_ENV = "MOBIUS_PROJECT_COPY"


@dataclass(frozen=True)
class ProjectRoom(Room):
  """An app room (``agent_roles.Room``) whose files are a project's, plus the
  download door when its agents have ``packages``. One that may change them
  works in its own copy (``PROJECT_COPY_ENV``) and asks before that copy
  removes many files at once (``deletion_cards``). A member's own chat runs
  with the fence's guest limits (``guest``)."""

  door: tuple[str, int] | None = None
  guest: bool = False

  @classmethod
  def for_project(
    cls, role: AgentRole, *, uploads: Path, guest: bool = False, **kwargs: Any,
  ) -> "ProjectRoom":
    """``for_run`` plus the download door (starting the exit, so call it
    off the event loop), with the folder of the files its agent was given
    (``room_files.open_folder``) for the chat's uploads."""
    from app import egress_proxy
    room = cls.for_run(role, **kwargs)
    door = egress_proxy.address() if PACKAGES in role.tools else None
    room = cls(**{**room.__dict__, "door": door, "guest": guest, "uploads": uploads})
    room._full_mark.unlink(missing_ok=True)  # an earlier turn's
    return room

  @property
  def _full_mark(self) -> Path:
    return self.config / "guest-rooms-full"

  @property
  def refused_for_fullness(self) -> bool:
    """Whether this turn's room refused a process because every guest room
    together had reached its share of the container. The room's supervisor
    says so, in the folder the agent can only read."""
    return self._full_mark.exists()

  @property
  def works_in_copy(self) -> bool:
    return self.role.spec.data == "write"

  @property
  def control_tools(self) -> tuple[str, ...]:
    from app.platform_tools import PEER_TOOL_NAMES, UPDATE_GOAL_TOOL_NAME
    # Every agent in the project knows the others and leaves them notes. Its
    # person can give any chat a Goal (/goal), which only the agent can finish.
    tools = tuple(dict.fromkeys((*super().control_tools, *PEER_TOOL_NAMES, UPDATE_GOAL_TOOL_NAME)))
    if self.works_in_copy:
      from app.platform_tools import DELETION_TOOL_NAMES, REMEMBER_FOR_PROJECT_TOOL_NAME
      tools = (*tools, *DELETION_TOOL_NAMES, REMEMBER_FOR_PROJECT_TOOL_NAME)
    return tools

  def fence_args(self) -> list[str]:
    args = super().fence_args()
    extra: list[str] = []
    if self.works_in_copy:
      extra += ["--keep-env", PROJECT_COPY_ENV]
    if self.door is not None:
      if self.data is not None and self.works_in_copy:
        # The agent's own copy (agent_workspaces): Möbius never follows a
        # link there, and package managers make them.
        at = next(i for i in range(len(args) - 1)
                  if args[i] == "--rw" and args[i + 1] == str(self.data))
        args[at] = "--rw-links"
      extra += ["--door", f"{self.door[0]}:{self.door[1]}"]
      for name in _PROXY_ENV:
        extra += ["--keep-env", name]
    if self.guest:
      extra += ["--guest-limits", "--full-mark", str(self._full_mark)]
    return [*args[:-1], *extra, "--"] if extra else args

  def env(self, key: str) -> dict[str, str]:
    """An editing agent's own copy is marked, so Codex's tool hook asks for
    what changed after each step (``routes/project_agent``) only there."""
    env = super().env(key)
    if self.works_in_copy:
      env[PROJECT_COPY_ENV] = "1"
    if self.door is not None:
      proxy = f"http://{self.door[0]}:{self.door[1]}"
      direct = f"{ROOM_HOST},127.0.0.1,localhost"
      env.update({"HTTPS_PROXY": proxy, "https_proxy": proxy,
                  "NO_PROXY": direct, "no_proxy": direct})
    return env


def room_routes(key: Any, chat: str) -> list[tuple[frozenset[str], str]]:
  """What a project room's key (``agent_roles.AgentKey``) may call beyond an
  app room's, given the run's own chat as a regex. An agent that may change
  files works in its own copy: Codex's tool hook publishes it and hears of
  others' changes (``routes/project_agent``), the agent says which file it is
  working on (a work claim, ``routes/projects``: its own chat's only), and it
  asks before the copy removes many files at once (``deletion_cards``). It also
  saves facts for the project's memory (``project_facts``)."""
  from app.agent_roles import ROLES
  role = ROLES.get(key.role)
  if role is None:
    return []
  # Every agent in the project, whoever's, keeps its own chat's Goal
  # (``routes/goal_plans``), sees the others working on the project and leaves
  # them notes (the peer tools, ``agent_coordination``).
  every_agent = [
    (frozenset({"POST"}), rf"/api/chats/{chat}/goal/update"),
    (frozenset({"GET"}), r"/api/agent-coordination/room"),
    (frozenset({"POST"}), r"/api/agent-coordination/messages"),
    (frozenset({"GET"}), r"/api/agent-coordination/messages/[^/]+"),
  ]
  if role.data != "write":
    return every_agent
  return [
    *every_agent,
    (frozenset({"GET"}), rf"/api/project-agent/{chat}/notes"),
    (frozenset({"PUT", "DELETE"}), rf"/api/projects/{re.escape(key.project)}/work-claim"),
    (frozenset({"POST"}), r"/api/agent/project-facts"),
    (frozenset({"POST"}), rf"/api/chats/{chat}/deletion-confirmation(/[^/]+/settle)?"),
  ]
