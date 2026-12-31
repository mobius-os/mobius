"""Private workspaces for the agents of shared projects.

In a confined project (``project_agent_access``: shared, or shared before and
not yet trusted again) whose agents may change files, each agent chat works in
its own copy of the project, never in the project folder:

    <data>/agent-workspaces/<chat id>/project   the agent's files (its cwd)
    <data>/agent-workspaces/<chat id>/meta      what Möbius knows about it

Isolation is enforced by the kernel, not by convention: the chat runs in the
project's agent room (``project_agent_access``) with ``project`` as its only
writable files, so the project folder, the kept-versions store, ``meta`` and
every other workspace stay out of the agent's reach. A shared project's
agents cannot start helpers, so nothing else ever works in a workspace.

The project folder changes only through the gateway (``project_mutations``):

- ``step`` publishes the workspace's changes since their bases as one
  transaction (a changeset credited to the agent), then takes in what
  others changed for every file the agent has not changed itself. It runs
  after every tool call (Claude's hook in-process, Codex's hook script via
  ``/api/project-agent/<chat>/notes``) and at the start and end of each run.
- While a run is active, a watcher on the workspace publishes writes from
  processes that keep running between tool calls (``_follow_background_writes``, a periodic scan).
  It only publishes: taking in waits for the next tool boundary, so it never
  changes a file under a running command.

Publishing is idempotent: each file's *base* is the version both sides last
agreed on (``meta/bases.json``); a file whose content the project already
holds lands as ``unchanged``. A crash between the gateway's commit and the
bases' update only makes the next step find the same content already there.
The gateway's own transaction recovery covers a crash inside a publication.

What a workspace publishes is exactly the set live copies sync
(``project_scan.included``: no dependencies, version control or credentials,
and nothing the project's .gitignore excludes); everything else in it
(``.env`` edits, ``node_modules``, ignored build output and logs) stays
private to the workspace. It starts as a copy of exactly those files, once
turn admission finds room for it (``bytes_to_copy``), with its own Git clone
(copied, never hard-linked), so destructive Git in it touches nobody else,
and the project's own history is out of the room's reach. A member's own
agent gets only the commits made since they joined (``_clone``). Idle
workspaces are reclaimed when the disk runs low (``reclaim_idle``); the next
run starts a fresh copy. What a member's agents keep on disk is bounded
(``member_agent_storage``), and goes once nobody can use their chats
(``discard``).

What a workspace shares has changed over time (``SHARING_RULE``). A copy made
under an earlier rule keeps the files that rule kept private to it out of the
project until the agent changes them (``_keep_earlier_private_files``), and
its proof that nothing was left unpublished counts only under the rule it was
made under.

The server itself works in a folder the agent controls, so it never follows
a link there (``read_file``, ``write_file``, ``remove_file``, ``move_file``).

Projects nobody else works on are left as they are: no workspace, no room.
A read-only room (a shared project on an app's source folder) needs none.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import functools
import json
import time
import logging
import os
import shutil
import subprocess
import weakref
from collections.abc import Collection, Iterable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import AsyncIterator, Callable

from app import (
  agent_folders, line_merge, member_agent_storage, project_autobuild, project_member_storage, project_scan,
  project_versions, project_writes, settled, storage_io, workspace_files,
)
from app.config import get_settings

log = logging.getLogger(__name__)

WORKSPACES_DIRNAME = "agent-workspaces"
BACKGROUND_PUBLISH_SECS = 3.0
# What a workspace shares (``project_scan.included``), as recorded in its
# ``workspace.json``: 1 (none recorded) left saved data, uploads, build output
# and databases private to the copy; 2 shares them as the project does, but
# skipped every folder the .gitignore matched through its contents
# (``assets/*``), with any file re-included in it (``!assets/logo.png``);
# 3 shares those files too; 4 reads runs of stars as Git does, so a rule like
# ``src/**.txt`` no longer hides files in subfolders (``src/a/note.txt``).
SHARING_RULE = 4
# What a new copy adds besides the project's own files, at most: its two outer
# folders, the eight files in ``meta`` before its agent starts, and what Git
# writes in a fresh clone (for a member's, also where its history begins).
_RECORD_FILES = 17
# What an empty Git folder with its first commit takes, at most: Git's sample
# hooks and settings, its folders, and the commit's own records.
_NEW_GIT_BLOCKS = 40


def workspaces_root() -> Path:
  return Path(get_settings().data_dir) / WORKSPACES_DIRNAME


def folder_for(chat_id: str) -> Path:
  """Where a chat's agent works in a shared project (see the module docstring)."""
  return workspaces_root() / chat_id / "project"


# One lock per chat, not per run: a stopped run still publishing and the next
# one work in the same copy.
_locks: weakref.WeakValueDictionary[str, asyncio.Lock] = weakref.WeakValueDictionary()


@dataclass
class Workspace:
  chat_id: str
  project_id: str
  root: Path          # the authoritative project folder
  folder: Path        # the agent's files
  meta: Path
  agent_name: str
  # Whose edits these are when the chat is a project member's own
  # (``project_guest_chats.member_of``); otherwise the agent's.
  author_key: str | None = None
  joined_at: datetime | None = None  # when that member joined
  lock: asyncio.Lock = field(init=False)
  project_cache: project_scan.RevisionCache = field(default_factory=project_scan.RevisionCache)
  workspace_cache: project_scan.RevisionCache = field(default_factory=project_scan.RevisionCache)
  kept_newer: list = field(default_factory=list)  # set by the last publish
  held_deletions: list = field(default_factory=list)  # set by the last publish (mass removal)
  too_large: list = field(default_factory=list)  # published files grown past the size limit (last publish)
  never_published: list = field(default_factory=list)  # files made here over the size limit (last publish)
  large_unsent: list = field(default_factory=list)  # changed here over it, where the project has its own version (last publish)
  unread: list = field(default_factory=list)  # files or folders the last publish's scan could not read
  partial: bool = False  # the last publish's scan stopped at the file cap
  no_room: str | None = None  # why the last publish was refused for room (a member's chat)
  over_room: str | None = None  # why what adds files here is stopped (``member_agent_storage``)
  reused: list = field(default_factory=list)  # names more than one change of the last publish wrote
  # The old names of the renames that last publish held back with its batch:
  # taking in keeps them as they are, so each is still a rename (``publish``).
  reused_moves: list = field(default_factory=list)
  unheld: list = field(default_factory=list)  # files the last publish left out: their base is not kept
  kept_private: list = field(default_factory=list)  # kept from an earlier sharing rule (last publish)
  shadowing: list = field(default_factory=list)  # of those, where the project has its own file (last take-in)
  large_behind: list = field(default_factory=list)  # files over the size limit on a side, maybe not current here (last take-in)
  told: set = field(default_factory=set)  # (kind, path) already said in this run's notes (``step_note``)
  # {old name: new name} of every rename in a batch the last publish held
  # back whole: one of them moves a file removed from the project meanwhile
  # to a name another file took (``held_by``). Taking in leaves all their
  # names alone (``_take_in``), so each is still a rename next time.
  held_moves: dict = field(default_factory=dict)
  held_by: str | None = None  # that taken name (``publish``)
  left_out: dict = field(default_factory=dict)  # files made here that are never shared: path -> why (last publish)
  # What the run's first step found, until the agent has read it in its first message (``opening_note``).
  opening: StepReport | None = None

  def __post_init__(self) -> None:
    self.lock = _locks.setdefault(self.chat_id, asyncio.Lock())

  @property
  def actor_key(self) -> str:
    return self.author_key or f"agent:{self.chat_id}"


@dataclass(frozen=True)
class StepReport:
  published: list = field(default_factory=list)   # project_mutations.Outcome
  incoming: list[str] = field(default_factory=list)
  waiting: list[str] = field(default_factory=list)  # changed on both sides; merged on the next publish
  # Written from an older version than the workspace held: others' newer
  # lines were kept (``_stale_bases``).
  kept_newer: list[str] = field(default_factory=list)
  # Removals held back because there were many at once (``_hold_mass_deletions``).
  held_deletions: list[str] = field(default_factory=list)
  removed_earlier: int = 0  # removals already published before the held ones
  # Files that publish but grew past the size limit: neither published nor removed.
  too_large: list[str] = field(default_factory=list)
  # Files made in this copy over the size limit: the project has none there.
  never_published: list[str] = field(default_factory=list)
  # Files over it that this copy changed, where the project keeps its own version.
  large_unsent: list[str] = field(default_factory=list)
  partial: bool = False  # the copy has more files than a scan follows
  # Not taken in: a link stands where the file or one of its folders should be.
  blocked: list[str] = field(default_factory=list)
  # Files or folders the scan could not read: neither published nor removed.
  unread: list[str] = field(default_factory=list)
  # A member's changes refused for room (``project_member_storage.StorageRefused``): what they were told.
  no_room: str | None = None
  # Nothing published: two changes of the publish need the same name, as when
  # a renamed or edited file was moved onto a name this copy also writes
  # (``project_mutations.PathReused``). It waits for the agent to free that name.
  reused: list[str] = field(default_factory=list)
  # Changed on both sides, but the version this copy's change was made from is
  # no longer kept (``project_mutations.BaseMissing``): left out until the
  # agent saves its text as a new file.
  unheld: list[str] = field(default_factory=list)
  # Files an earlier sharing rule kept private to this copy, still unpublished
  # (``_keep_earlier_private_files``), and those of them where the project
  # has a file of its own.
  kept_private: list[str] = field(default_factory=list)
  shadowing: list[str] = field(default_factory=list)
  # Project files that this copy may not hold as they are, because one side
  # is over the size limit: never brought in (``_large_behind``).
  large_behind: list[str] = field(default_factory=list)
  # The taken new name a rename's batch is held back for (``Workspace.held_by``).
  held_moves: list[str] = field(default_factory=list)
  # A member's agent has used the room it is given: what they are told.
  over_room: str | None = None
  out_of_time: bool = False  # taking in stopped at its time limit, maybe before every file
  # Files made in this copy that the project never holds, with why (``project_scan.left_out``).
  left_out: dict[str, str] = field(default_factory=dict)
  # Of ``incoming`` and ``waiting``, for the note (``_details``): who made each
  # change, as the note says it; which files are gone; and the newer edits that
  # replaced lines written by the person this agent works for (clash id ->
  # file, who).
  by: dict[str, str] = field(default_factory=dict)
  removed: frozenset[str] = frozenset()
  replaced: dict[str, tuple[str, str]] = field(default_factory=dict)
  # The copy's own combined publishes known when this was put together (``_combined_with``).
  own_txns: frozenset[str] = frozenset()
  fresh_copy: bool = False  # a chat that already had a turn starts this one in a new copy (``_begin_telling``)

  def note(self) -> str | None:
    from app import project_mutations as pm
    parts = []
    merged = [o.path for o in self.published if o.result == pm.MERGED]
    clashed = [o.path for o in self.published if o.result == pm.CLASH]
    kept = [o.path for o in self.published if o.result == pm.KEPT]
    refused = [o.path for o in self.published if o.result == pm.REFUSED]
    in_the_way = [o.path for o in self.published if o.result == pm.BLOCKED]
    no_room = [o.path for o in self.published if o.result == pm.NO_ROOM]
    followed = [f"{_quoted(o.path)} (was {_quoted(o.moved_from)})" for o in self.published
                if o.moved_from and o.result in (pm.APPLIED, pm.MERGED, pm.CLASH)]
    if self.fresh_copy:
      parts.append(
        "Your copy was made anew from the project's files as they are now. They may have changed since your last "
        "turn here: read them again before relying on what you read earlier. Anything that was never in the "
        "project, such as installed packages, is not in it."
      )
    if followed:
      parts.append(f"Renamed by others meanwhile, and your changes are in the renamed file: {_listed(followed)}.")
    if merged:
      parts.append(f"Combined with others' edits: {_names(merged)} (your workspace now has the combined text).")
    if clashed:
      parts.append(
        f"Same lines as someone else's edit: {_names(clashed)}. Yours stands and both versions are "
        "kept; the other person is told and can bring theirs back."
      )
    if kept:
      parts.append(f"Not removed, because someone edited them meanwhile: {_names(kept)}.")
    if refused:
      parts.append(f"Too large to publish: {_names(refused)}.")
    if in_the_way:
      parts.append(
        f"Not published, because the project has a folder where the file goes (or a file where one of its "
        f"folders goes): {_names(in_the_way)}. Your version stays in your copy; "
        "save it under another name, or ask the owner to clear the path."
      )
    if no_room:
      parts.append(
        f"Not published yet: {_names(no_room)} in the project is over the "
        f"{project_scan.MAX_FILE_BYTES // (1024 * 1024)} MB limit, and keeping a backup of it before your "
        "change replaces or removes it needs more free space than there is. Your change stays in your copy "
        "and publishes on a later step once there is room."
      )
    # A clash is already told above, and there yours did replace theirs.
    kept_newer = [path for path in self.kept_newer if path not in clashed]
    if kept_newer:
      parts.append(
        f"You wrote {_names(kept_newer)} from a version older than the one in your workspace; others' newer "
        "lines in it were kept alongside your changes. Read it again; if you meant to remove them, edit it again."
      )
    if self.held_moves:
      parts.append(
        f"Nothing was published: you renamed a file to {_names(self.held_moves)}, but someone removed that "
        "file from the project meanwhile and another file now has that name. Rename yours to a free name "
        "(or remove it) and your changes publish."
      )
    if self.held_deletions:
      earlier = f", after {self.removed_earlier} removed earlier in this chat" if self.removed_earlier else ""
      parts.append(
        f"Not removed yet: {len(self.held_deletions)} files ({_names(self.held_deletions)}){earlier}. "
        "Removing that many needs the owner's OK: call request_deletion_confirmation, then "
        "settle_deletions with its question_id after they answer. Everything else you changed was published."
      )
    if self.too_large:
      parts.append(
        f"Over the {project_scan.MAX_FILE_BYTES // (1024 * 1024)} MB limit, so neither published nor removed: "
        f"{_names(self.too_large)}. The project keeps its last published version."
      )
    if self.never_published:
      parts.append(
        f"Over the {project_scan.MAX_FILE_BYTES // (1024 * 1024)} MB limit, so only in your copy and never in the "
        f"project: {_names(self.never_published)}. Nobody else can see or open it there. Make it smaller or split it "
        "if the project needs it, and say in your reply which files did not reach the project."
      )
    if self.large_unsent:
      parts.append(
        f"Over the {project_scan.MAX_FILE_BYTES // (1024 * 1024)} MB limit, so your changes to them stay in your copy: "
        f"{_names(self.large_unsent)}. The project keeps its own version, which is what everyone else sees. Say in "
        "your reply which changes did not reach the project."
      )
    if self.over_room:
      parts.append(self.over_room)
    if self.no_room:
      parts.append(f"Nothing was published: {self.no_room} Your changes stay in your copy.")
    if self.reused:
      parts.append(
        f"Nothing was published: two of your changes need {_names(self.reused)}, because a file you renamed "
        "or edited was moved to that name in the project meanwhile. Your changes stay in your copy and wait. "
        f"Rename your own {_names(self.reused)} to a name the project does not use; then everything "
        "publishes together, and the project's file follows your change."
      )
    if self.unheld:
      parts.append(
        f"Not published: others changed {_names(self.unheld)} too, and the version you started from is no "
        "longer kept, so the two cannot be combined. Save your text under a new name and remove the old file: "
        "yours then publishes as a new file, and the project's version comes back into your copy. "
        "Everything else you changed is not held up by this."
      )
    if self.unread:
      what = "your copy's folder" if "" in self.unread else _names(self.unread)
      parts.append(
        f"Could not be read, so neither published nor removed: {what}. "
        "The project keeps its last published version; make them readable again to publish your changes."
      )
    if self.partial:
      parts.append(
        f"This project has more than {project_scan.MAX_TRACKED_FILES} files, more than Möbius follows: "
        "changes to files past that point may not publish, and none of them is removed from the project. "
        "Say so in your reply: files you add may never reach the project."
      )
    if self.kept_private:
      shadowing = (
        f" The project has a different file of its own at {_names(self.shadowing)}: compare before you "
        "change yours, since a change publishes over it." if self.shadowing else ""
      )
      parts.append(
        f"Kept in your copy only, as before this project shared data, upload and build folders, so not "
        f"published: {_names(self.kept_private)}. Changing one publishes it like a new file; remove the "
        f"ones nobody needs.{shadowing}"
      )
    if self.large_behind:
      parts.append(
        f"The project's current version is not brought into your copy, because it or yours is over the "
        f"{project_scan.MAX_FILE_BYTES // (1024 * 1024)} MB limit Möbius follows: {_names(self.large_behind)}. "
        "Yours may be missing, older or your own; a new chat in this project starts with the current version."
      )
    if self.blocked:
      parts.append(
        f"Not updated in your copy, because a link stands where the file or one of its folders should be: "
        f"{_names(self.blocked)}. Others' version stays in the project."
      )
    if self.left_out:
      why = {}
      for path, reason in self.left_out.items():
        why.setdefault(reason, []).append(path)
      parts.append(
        "Only in your copy, never in the project: "
        + "; ".join(f"{_names(paths)} ({reason})" for reason, paths in why.items())
        + ". Nobody else can see or open these there. Give one the others need, and that holds no secret, "
        "another name; and say in your reply what did not reach the project."
      )
    here = [self._named(path) for path in self.incoming if path not in self.removed]
    if here:
      parts.append(f"Others changed, now updated in your workspace: {_listed(here)}. Read them again before editing.")
    if self.removed:
      parts.append(f"Others removed, so also gone from your workspace: {_listed([self._named(path) for path in sorted(self.removed)])}.")
    if self.replaced:
      lost = list(dict.fromkeys(f"{_quoted(path)} (by {_quoted(who)})" for path, who in self.replaced.values()))
      parts.append(
        f"A newer edit replaced lines you or the person you work for wrote: {_listed(lost)}. Both versions are kept, "
        "and that person is asked whether to bring theirs back. Do not write yours over it again: check whether "
        "the file still does what you were asked, and say so if it does not."
      )
    if self.waiting:
      parts.append(
        f"Changed both by you and by others: {_listed([self._named(path) for path in self.waiting])}; "
        "they are combined when your changes publish."
      )
    if self.out_of_time:
      parts.append("Your copy may not have everything others changed yet. This is tried again after your next command.")
    return " ".join(parts) or None

  def _named(self, path: str) -> str:
    return f"{_quoted(path)} (by {self.by[path]})" if path in self.by else _quoted(path)


NAMES_SHOWN = 10


def _quoted(name: str) -> str:
  """A file's or person's name in a note. Other people choose those, so it
  stands in quotes it cannot end. One that is not text (a file's raw bytes)
  could not be sent to a model as it is."""
  return json.dumps(name.encode("utf-8", "replace").decode(), ensure_ascii=False)


def _names(paths: list[str]) -> str:
  return _listed([_quoted(path) for path in paths])


def _listed(items: list[str]) -> str:
  more = len(items) - NAMES_SHOWN
  return ", ".join(items[:NAMES_SHOWN]) + (f" and {more} more" if more > 0 else "")


_active: dict[str, Workspace] = {}


def active(chat_id: str) -> Workspace | None:
  """The workspace of a chat whose agent run is under way, if any."""
  return _active.get(chat_id)


def _shared_project(chat_id: str) -> tuple[str, Path, str, str | None, datetime | None] | None:
  """(project id, project folder, name and actor its edits are credited to,
  when that person joined if it is a member's own chat) when this chat's agent
  works in a project's edit room
  (``project_agent_access.role_for``), else None. A member's own chat's edits
  are theirs (``project_guest_chats``)."""
  from app import models, project_agent_access, project_guest_chats
  from app.database import SessionLocal
  from app.project_activity import PROJECT_AGENT
  from app.routes.projects import _project_root
  with SessionLocal() as db:
    chat = db.get(models.Chat, chat_id) if chat_id else None
    project = db.get(models.Project, chat.project_id) if chat is not None and chat.project_id else None
    if project is None or project.deleted_at is not None:
      return None
    role = project_agent_access.role_for(db, project)
    if role is None or role.spec.data != "write":
      return None
    member = project_guest_chats.member_of(db, chat.id)
    if member is not None:
      return str(project.id), _project_root(project), str(member.display_name), f"member:{member.id}", member.joined_at
    return str(project.id), _project_root(project), PROJECT_AGENT, None, None


# The server's own half-written files in a workspace (``write_file``); one a
# crash left behind is never published.
_TEMP_SUFFIX = ".mobius-tmp"


def _publishes(path: str, rules: project_scan.IgnoreRules) -> bool:
  return project_scan.included(path, rules) and not path.endswith(_TEMP_SUFFIX)


# -- the server's own reads and writes in a workspace -----------------------------
#
# The agent controls everything under ``ws.folder``, including which names are
# links. The server runs outside the room, so it never resolves a path there:
# it walks from the workspace's own folder one name at a time, refusing a link
# at every step (and at the final name), and acts relative to the folder it
# opened. A link where a folder or file should be means the agent changed that
# path; the caller treats it so (never follows it out of the workspace).

class AgentChanged(Exception):
  """The path is not a plain file under plain folders in the workspace."""


_DIR = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC


def _open_parent(folder: Path, path: str, *, create: bool) -> tuple[int, str]:
  """An open descriptor of ``path``'s folder inside ``folder``, and its last
  name. Raises AgentChanged on a link (or a non-folder) on the way, and
  FileNotFoundError for a missing folder unless ``create``."""
  parts = path.split("/")
  if any(part in ("", ".", "..") for part in parts):
    raise AgentChanged(path)
  fd = os.open(folder, _DIR)
  try:
    for name in parts[:-1]:
      try:
        child = os.open(name, _DIR, dir_fd=fd)
      except FileNotFoundError:
        if not create:
          raise
        with contextlib.suppress(FileExistsError):
          os.mkdir(name, 0o755, dir_fd=fd)
        try:
          child = os.open(name, _DIR, dir_fd=fd)
        except OSError as exc:
          raise AgentChanged(path) from exc
      except OSError as exc:  # ELOOP (a link) or ENOTDIR
        raise AgentChanged(path) from exc
      os.close(fd)
      fd = child
    return fd, parts[-1]
  except BaseException:
    os.close(fd)
    raise


def _kind(name: str, parent: int) -> str | None:
  """"file" for a plain file, "other" for anything else (a link, a
  folder), None when nothing is there."""
  import stat
  try:
    mode = os.stat(name, dir_fd=parent, follow_symlinks=False).st_mode
  except FileNotFoundError:
    return None
  return "file" if stat.S_ISREG(mode) else "other"


def read_file(folder: Path, path: str) -> tuple[bytes, bool]:
  """(content, executable) of a plain file in the workspace, at most the
  publish size limit. Opened without blocking, so a FIFO or device the agent
  put at the name is refused rather than waited on."""
  parent, name = _open_parent(folder, path, create=False)
  try:
    try:
      fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=parent)
    except OSError as exc:
      if isinstance(exc, FileNotFoundError):
        raise
      raise AgentChanged(path) from exc
  finally:
    os.close(parent)
  with os.fdopen(fd, "rb") as handle:
    import stat
    info = os.fstat(handle.fileno())
    if not stat.S_ISREG(info.st_mode):
      raise AgentChanged(path)
    limit = project_scan.MAX_FILE_BYTES
    content = handle.read(limit + 1)
    if len(content) > limit:
      raise AgentChanged(path)  # grew past the limit since the scan
    return content, bool(info.st_mode & 0o111)


class OutOfTime(Exception):
  """The time a step had to change the workspace is over (``_out_of_time``)."""


def _out_of_time(until: float | None) -> bool:
  """Whether ``until`` (``time.monotonic``, one clock for every process of
  this machine) has passed. From then on the agent's next command may be
  running, so a step replaces and removes nothing more."""
  return until is not None and time.monotonic() >= until


def write_file(folder: Path, path: str, content: bytes, *, mode: int = 0o644, until: float | None = None) -> None:
  """Replace (or create) a workspace file atomically, never through a link:
  a link at the name is replaced by the file, not followed. Nothing changes
  once ``until`` has passed (``OutOfTime``)."""
  import secrets
  parent, name = _open_parent(folder, path, create=True)
  try:
    temp = f".{secrets.token_hex(8)}{_TEMP_SUFFIX}"  # short: any valid name fits
    fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, mode, dir_fd=parent)
    try:
      with os.fdopen(fd, "wb") as handle:
        handle.write(content)
        os.fchmod(handle.fileno(), mode)
      if _out_of_time(until):
        raise OutOfTime(path)
      os.rename(temp, name, src_dir_fd=parent, dst_dir_fd=parent)
    except BaseException as exc:
      with contextlib.suppress(OSError):
        os.unlink(temp, dir_fd=parent)
      if isinstance(exc, IsADirectoryError):
        raise AgentChanged(path) from exc
      raise
  finally:
    os.close(parent)


def remove_file(folder: Path, path: str) -> None:
  """Remove a plain workspace file; a missing one is already gone."""
  try:
    parent, name = _open_parent(folder, path, create=False)
  except FileNotFoundError:
    return
  try:
    kind = _kind(name, parent)
    if kind == "other":
      raise AgentChanged(path)
    if kind == "file":
      os.unlink(name, dir_fd=parent)
  finally:
    os.close(parent)


def move_file(folder: Path, old: str, new: str) -> bool:
  """Rename a plain workspace file to a free name. False when there is
  nothing to move or the new name is taken."""
  try:
    source, old_name = _open_parent(folder, old, create=False)
  except FileNotFoundError:
    return False
  try:
    if _kind(old_name, source) != "file":
      return False
    target, new_name = _open_parent(folder, new, create=True)
    try:
      try:
        os.stat(new_name, dir_fd=target, follow_symlinks=False)
        return False
      except FileNotFoundError:
        pass
      os.rename(old_name, new_name, src_dir_fd=source, dst_dir_fd=target)
      return True
    finally:
      os.close(target)
  finally:
    os.close(source)


# -- seeding ----------------------------------------------------------------------

def _seed_files(root: Path, rules: project_scan.IgnoreRules) -> dict[str, int]:
  """The project files a workspace starts with (exactly what publishes, so
  no dependencies, credentials or links), each with its size in bytes."""
  import stat
  sizes: dict[str, int] = {}
  for current, dirs, files in os.walk(root, followlinks=False):
    relative = Path(current).relative_to(root).as_posix()

    def project_path(name: str) -> str:
      return name if relative == "." else f"{relative}/{name}"
    dirs[:] = [name for name in dirs if not os.path.islink(os.path.join(current, name))
               and project_scan.enters(project_path(name), rules)]
    for name in files:
      path = project_path(name)
      if not _publishes(path, rules):
        continue
      try:
        info = os.stat(os.path.join(current, name), follow_symlinks=False)
      except OSError:
        continue
      if stat.S_ISREG(info.st_mode):
        sizes[path] = info.st_size
  return sizes


def _tree_bytes(folder: Path) -> int:
  """The room a folder and everything in it takes on the volume."""
  total = 0
  for current, _dirs, files in os.walk(folder, followlinks=False):
    total += storage_io.BLOCK_BYTES
    for name in files:
      with contextlib.suppress(OSError):
        total += storage_io.on_volume(os.stat(os.path.join(current, name), follow_symlinks=False).st_size)
  return total


def starting_bytes(ws: Workspace) -> int:
  """What a copy made now would start with on the volume: the project's files
  that publish, and the Git this one was given (``_clone``)."""
  sizes = _seed_files(ws.root, project_scan.IgnoreRules.for_root(ws.root))
  given = int(_meta_json(ws, "git.json").get("bytes") or 0)
  return given + sum(storage_io.on_volume(size) for size in sizes.values())


def _seed(ws: Workspace) -> None:
  """Create the workspace: its own Git clone (when the project has one),
  then a copy of the project's files that publish over it, and the bases.
  Dependencies are not copied; the agent installs them in its copy when it
  needs them."""
  rules = project_scan.IgnoreRules.for_root(ws.root)
  paths = _seed_files(ws.root, rules)
  has_git = (ws.root / ".git").is_dir()
  ws.meta.mkdir(parents=True, exist_ok=True)
  if has_git:
    _clone(ws, ws.folder)
  else:
    ws.folder.mkdir(parents=True, exist_ok=True)
  large = {}
  for path in paths:
    # The agent has not run here yet, so plain paths are safe.
    source, target = ws.root / path, ws.folder / path
    target.parent.mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(FileNotFoundError):  # removed meanwhile
      copied_from = os.stat(source, follow_symlinks=False)
      shutil.copy2(source, target, follow_symlinks=False)  # a real copy: never a hard link
      if copied_from.st_size > project_scan.MAX_FILE_BYTES:
        large[path] = {"copy": _evidence(os.stat(target, follow_symlinks=False))}
        if _evidence(os.stat(source, follow_symlinks=False)) == _evidence(copied_from):
          large[path]["project"] = _evidence(copied_from)  # unchanged while it was copied
  if has_git:
    _match_index(ws)
  bases, executable = _agree_bases(ws)
  _write_bases(ws, bases)
  _write_executable(ws, executable, bases)
  _write_meta_json(ws, "as-copied.json", large)
  _write_identity(ws)


def _git(*args: str, check: bool = True, timeout: int = 300) -> int:
  return subprocess.run(["git", *args], check=check, capture_output=True, timeout=timeout,
                        stdin=subprocess.DEVNULL).returncode


def _clone(ws: Workspace, folder: Path) -> None:
  """The copy's own Git in ``folder``, nothing checked out. A member's agent
  gets the current branch's commits since the member joined: older commits and
  other branches can hold what was taken out before anyone was invited, and so
  can the latest one while no other was made since. Without any, their copy's
  history starts with the files as they stand (``_match_index``). Git ends the
  history at a merge that brings in an older commit, so commits made since then
  but before such a merge are left out too."""
  if ws.joined_at is None:
    # A local clone copies the objects and writes a fresh config, so nothing a
    # confined project's own settings name (hooks, filters, the file-system
    # monitor; project_git) runs here.
    _git("clone", "--quiet", "--no-hardlinks", "--no-checkout", str(ws.root), str(folder))
    return
  # Leaving commits out makes Git read the source's settings, so it reads
  # those of a clean repository that only borrows the project's objects.
  source = ws.meta / "history.git"
  shutil.rmtree(source, ignore_errors=True)
  _git("clone", "--quiet", "--bare", "--shared", "--no-tags", str(ws.root), str(source))
  recent = ["clone", "--quiet", "--no-local", "--no-checkout", "--single-branch", "--no-tags"]
  since = f"--shallow-since={ws.joined_at:%Y-%m-%dT%H:%M:%S}Z"
  if _git(*recent, since, str(source), str(folder), check=False):  # no commit since
    _, on_branch, branch = (source / "HEAD").read_text().strip().partition("ref: refs/heads/")
    _git("init", "--quiet", "-b", branch if on_branch else "main", str(folder))
  shutil.rmtree(source, ignore_errors=True)
  _write_meta_json(ws, "git.json", {"bytes": agent_folders.disk_bytes(folder)})


def _match_index(ws: Workspace, published: Iterable[str] = (".",)) -> None:
  """The copy's index as its last commit has it. A member's copy without one
  gets its first here, of the ``published`` files as they stand in it."""
  git = ("-C", str(ws.folder))
  if ws.joined_at is None or not _git(*git, "rev-parse", "--quiet", "--verify", "HEAD", check=False):
    _git(*git, "reset", "--quiet", check=False, timeout=120)
    return
  paths = "\0".join(path for path in published if (ws.folder / path).exists())
  subprocess.run(["git", "--literal-pathspecs", *git, "add", "--pathspec-from-file=-", "--pathspec-file-nul"],
                 input=os.fsencode(paths), capture_output=True, timeout=300)
  _git(*git, "-c", "user.name=Möbius", "-c", "user.email=owner@mobius.local", "-c", "commit.gpgSign=false",
       "commit", "--quiet", "--allow-empty", "--message", "The project when this copy was made", check=False)
  _write_meta_json(ws, "git.json", {"bytes": agent_folders.disk_bytes(ws.folder / ".git")})


def _forget_older_history(ws: Workspace) -> None:
  """Replace the Git of a member's copy made with the project's whole
  history. The files stay as they are; commits the agent made in it go."""
  fresh = ws.meta / "clone"
  shutil.rmtree(fresh, ignore_errors=True)
  if (ws.root / ".git").is_dir():
    _clone(ws, fresh)
  held = ws.folder / ".git"
  if held.is_dir() and not held.is_symlink():
    agent_folders.remove(held)
  elif os.path.lexists(held):
    held.unlink()
  if fresh.exists():
    os.rename(fresh / ".git", held)
    shutil.rmtree(fresh, ignore_errors=True)
    _match_index(ws, _read_bases(ws))
  # Only this changed: under which sharing rule its files were judged stays as
  # it was, so what an earlier rule kept private is still recognised.
  storage_io.atomic_write(_identity_path(ws), json.dumps({**_recorded(ws), "own_start": True}), mode=0o600)


def _evidence(info: os.stat_result) -> list[int]:
  """What shows a file is still the one it was: any write, mode change or
  replacement changes its inode or its change time, which nobody can set."""
  return [info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns, info.st_mode]


def _stat_file(folder: Path, path: str) -> os.stat_result | None:
  """A plain file's status in a workspace, never through a link; None when
  there is no plain file there."""
  import stat
  try:
    parent, name = _open_parent(folder, path, create=False)
  except (OSError, AgentChanged):
    return None
  try:
    info = os.stat(name, dir_fd=parent, follow_symlinks=False)
  except OSError:
    return None
  finally:
    os.close(parent)
  return info if stat.S_ISREG(info.st_mode) else None


def _agree_bases(ws: Workspace) -> tuple[dict[str, str], set[str]]:
  """Bases for a freshly seeded workspace, taken from the bytes actually
  copied (``ws.folder``) rather than a second scan of the shared project.
  A member's edit between the copy and here is then taken in on the first
  step instead of being published back as the agent's own change, and a file
  added to the project after the copy is taken in rather than read as a
  deletion. Oversized and excluded files are out of the scan, so they get no
  base, exactly as a later publish treats them. Returns the bases and the
  based files copied as executable."""
  rules = project_scan.IgnoreRules.for_root(ws.root)
  seen = _scan_published(ws.folder, rules, ws.workspace_cache)
  bases = {}
  for path, revision in seen.files.items():
    if project_versions.keep_file(ws.project_id, ws.folder / path) == revision:
      bases[path] = revision
  return bases, {path for path in bases if path in seen.executable}


def _bases_path(ws: Workspace) -> Path:
  return ws.meta / "bases.json"


def _read_bases(ws: Workspace) -> dict[str, str]:
  try:
    data = json.loads(_bases_path(ws).read_text())
    return {str(k): str(v) for k, v in data.items()} if isinstance(data, dict) else {}
  except (OSError, ValueError):
    return {}


def _write_bases(ws: Workspace, bases: dict[str, str]) -> None:
  storage_io.atomic_write(_bases_path(ws), json.dumps(bases, sort_keys=True), mode=0o600)


def _read_executable(ws: Workspace, bases: dict[str, str]) -> set[str]:
  """The based files agreed to be executable (their mode is part of what
  this workspace and the project agree on, like their content)."""
  paths = _meta_json(ws, "executable.json").get("paths") or []
  return {path for path in paths if path in bases}


def _write_executable(ws: Workspace, paths: set[str], bases: dict[str, str]) -> None:
  _write_meta_json(ws, "executable.json", {"paths": sorted(path for path in paths if path in bases)})


def _meta_json(ws: Workspace, name: str) -> dict:
  try:
    data = json.loads((ws.meta / name).read_text())
    return data if isinstance(data, dict) else {}
  except (OSError, ValueError):
    return {}


def _write_meta_json(ws: Workspace, name: str, data: dict) -> None:
  storage_io.atomic_write(ws.meta / name, json.dumps(data, sort_keys=True), mode=0o600)


def note_read(chat_id: str, path: str) -> None:
  """The agent read (or edited in place) a file: what it writes next is made
  on the version it holds now, not on an older one it remembered."""
  ws = active(chat_id)
  if ws is None:
    return
  try:
    rel = Path(path).resolve().relative_to(ws.folder.resolve()).as_posix() if Path(path).is_absolute() else path
  except ValueError:
    return
  reads = _meta_json(ws, "reads.json")
  reads[rel] = time.time()
  _write_meta_json(ws, "reads.json", reads)


def _stale_bases(ws: Workspace, bases: dict[str, str], local: dict[str, str]) -> dict[str, str]:
  """Files the agent wrote from the version it had before others' newer
  edit was taken in (and has not read since): their writes are made on
  that older version, so the gateway keeps the newer lines (or, where both
  changed the same lines, keeps both versions as a clash). A file it read
  or edited in place after taking the newer version in is a deliberate
  change, published as made on it. Returns path -> the older base."""
  taken, reads = _meta_json(ws, "taken.json"), _meta_json(ws, "reads.json")
  stale: dict[str, str] = {}
  for path, record in taken.items():
    mine, base = local.get(path), bases.get(path)
    if mine is None or base is None or mine == base or not isinstance(record, dict):
      continue
    if reads.get(path, 0) >= record.get("at", 0):
      continue  # seen since: deliberate
    prior = record.get("prior")
    before = project_versions.read(ws.project_id, prior) if prior else None
    newer = project_versions.read(ws.project_id, base)
    try:
      written, _executable = read_file(ws.folder, path)
    except (OSError, AgentChanged):
      continue
    if before is None or newer is None:
      continue
    if _undoes(before, newer, written):
      stale[path] = prior  # it undoes the newer edit it never saw
  return stale


def _contains(lines: list[bytes], block: list[bytes]) -> bool:
  size = len(block)
  return any(lines[start:start + size] == block for start in range(len(lines) - size + 1))


def _undoes(before: bytes, newer: bytes, written: bytes) -> bool:
  """Whether ``written`` takes back any part of the change from ``before``
  to ``newer``: a line that change wrote is not in it unchanged, or a block
  it removed is there again where it was (with its neighbouring lines). A
  write that keeps every part of the newer change was made on it, whatever
  else it changed."""
  import difflib
  old, new, mine = before.splitlines(True), newer.splitlines(True), written.splitlines(True)
  kept: set[int] = set()
  for tag, j1, j2, _k1, _k2 in difflib.SequenceMatcher(None, new, mine, autojunk=False).get_opcodes():
    if tag == "equal":
      kept.update(range(j1, j2))
  for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(None, old, new, autojunk=False).get_opcodes():
    if tag == "equal":
      continue
    if j2 > j1:
      if not kept.issuperset(range(j1, j2)):
        return True
    elif _contains(mine, old[max(i1 - 1, 0):i2 + 1]):
      return True
  return False


def _workspace_for(chat_id: str) -> Workspace | None:
  """The workspace the chat's runs use, made or not; None for a project
  nobody else works on (or a chat that is not a project's agent)."""
  found = _shared_project(chat_id)
  if found is None:
    return None
  project_id, root, name, author_key, joined_at = found
  base = workspaces_root() / chat_id
  return Workspace(
    chat_id, project_id, root.resolve(), folder_for(chat_id), base / "meta", name,
    author_key=author_key, joined_at=joined_at,
  )


def _needs_seeding(ws: Workspace) -> bool:
  return not ws.folder.exists() or _recorded_project(ws) != ws.project_id


def _make_copy(ws: Workspace) -> None:
  """A new copy, and what its agent is told of that: in one go, since the run
  that asked for the copy may be stopped before it is made."""
  _start_afresh(ws)
  _begin_telling(ws, fresh=True)


def _to_make_ready(ws: Workspace) -> Callable[[Workspace], None] | None:
  """What the copy still needs before an agent may work in it, if anything."""
  if _needs_seeding(ws):
    return _make_copy
  if ws.joined_at is not None and not _recorded(ws).get("own_start"):
    return _forget_older_history
  return None


@functools.lru_cache(maxsize=8)
def _counted(project_id: str) -> project_scan.RevisionCache:
  """What ``bytes_to_copy`` last read of a project: a run that waits for room
  asks again and again."""
  return project_scan.RevisionCache()


def _git_bytes(ws: Workspace, sizes: dict[str, int]) -> int:
  """At most what the copy's own Git takes (``_clone``) with files of these
  sizes in it: no more than the project's, except in a member's copy whose
  history starts with the files as they stand (``_match_index``)."""
  whole = _tree_bytes(ws.root / ".git")
  if ws.joined_at is None or not whole:
    return whole
  folders = {parent for path in sizes for parent in Path(path).parents}
  names = sum(len(os.fsencode(path)) + 80 for path in sizes)
  first_commit = (
    # Each file compressed, which can make it slightly larger.
    sum(storage_io.on_volume(size + size // 1000 + 64) for size in sizes.values())
    # Every folder's list of names, and the index of them all.
    + len(folders) * storage_io.BLOCK_BYTES + 2 * storage_io.on_volume(names)
    # Git spreads what it stores over up to 256 folders.
    + min(len(sizes) + len(folders) + 1, 256) * storage_io.BLOCK_BYTES
    + _NEW_GIT_BLOCKS * storage_io.BLOCK_BYTES
  )
  return max(whole, first_commit)


def bytes_to_copy(chat_id: str) -> int:
  """At most what the chat's next run puts on the volume before its agent
  starts. To make its own copy (``_seed``): the files and Git history copied,
  the versions of them this project does not keep yet, and what the copy
  records about them. To put a member's older copy right
  (``_forget_older_history``): its new Git. 0 when the copy is ready or none is
  needed. Turn admission
  holds it to the same free-space line as every other turn
  (``agent_admission``), so starting, retrying and Continue anyway all get
  one answer."""
  ws = _workspace_for(chat_id)
  to_make_ready = _to_make_ready(ws) if ws is not None else None
  if to_make_ready is None:
    return 0
  if to_make_ready is _forget_older_history:
    held = {path: _stat_file(ws.folder, path) for path in _read_bases(ws)}
    return _git_bytes(ws, {path: info.st_size for path, info in held.items() if info is not None})
  rules = project_scan.IgnoreRules.for_root(ws.root)
  sizes = _seed_files(ws.root, rules)
  kept = _scan_published(ws.root, rules, _counted(ws.project_id)).files
  folders = {parent for path in sizes for parent in Path(path).parents}
  records = 2 * sum(len(json.dumps(path)) + 80 for path in sizes)
  return (
    sum(storage_io.on_volume(size) for size in sizes.values())
    + len(folders) * storage_io.BLOCK_BYTES
    + _git_bytes(ws, sizes)
    + project_versions.keeping_bytes(
      ws.project_id, {revision: sizes[path] for path, revision in kept.items() if path in sizes})
    + storage_io.on_volume(records) + _RECORD_FILES * storage_io.BLOCK_BYTES
  )


# Copies being made, or put right (``_to_make_ready``), now, by chat. Stop
# frees a chat at once but its copy runs on, so the next message waits for that
# copy instead of starting a second one in the same folder.
_copying: dict[str, asyncio.Task[None]] = {}


async def copying_ended(chat_id: str) -> None:
  """Wait until no run of the chat is making its copy, whether that worked or
  not. A run asks before ``bytes_to_copy``, so a copy already being made is
  not counted, and paid for, a second time."""
  while (copy := _copying.get(chat_id)) is not None:
    await asyncio.wait([copy])


async def prepare(chat_id: str) -> Workspace | None:
  """The chat's workspace (``_workspace_for``), created on first use. The
  caller has admitted the room its copy takes (``bytes_to_copy``)."""
  ws = await asyncio.to_thread(_workspace_for, chat_id)
  if ws is None:
    return None
  while (make_ready := _to_make_ready(ws)) is not None:
    if chat_id in _copying:
      await copying_ended(chat_id)  # if that one failed, this run makes its own
      continue
    copy = _copying[chat_id] = asyncio.create_task(asyncio.to_thread(make_ready, ws))
    copy.add_done_callback(lambda _done: _copying.pop(chat_id, None))
    await asyncio.shield(copy)
  await asyncio.to_thread(_begin_telling, ws, fresh=False)
  return ws


def _identity_path(ws: Workspace) -> Path:
  return ws.meta / "workspace.json"


def _recorded(ws: Workspace) -> dict:
  try:
    data = json.loads(_identity_path(ws).read_text())
  except (OSError, ValueError):
    return {}
  return data if isinstance(data, dict) else {}


def _recorded_project(ws: Workspace) -> str | None:
  return _recorded(ws).get("project_id")


def _write_identity(ws: Workspace) -> None:
  storage_io.atomic_write(_identity_path(ws), json.dumps({
    "project_id": ws.project_id, "sharing_rule": SHARING_RULE,
    # Its Git holds nothing from before the member joined (``_clone``).
    "own_start": ws.joined_at is not None,
  }), mode=0o600)


def _shared_before(path: str, rule: int, rules: project_scan.IgnoreRules) -> bool:
  """Whether sharing rule ``rule`` published ``path``, a file the current
  rule publishes. ``rules`` is the .gitignore as that rule read it."""
  from app.routes import project_copies
  if rule < 2 and not project_copies.eligible(path, project_copies.EXCLUDED - {".mobius"}):
    return False
  if rules.ignores(path):
    return False
  # Before rule 3 a folder was skipped when the rules ignored a file in it,
  # so a file re-included there (``assets/*``, ``!assets/logo.png``) was not.
  parts = path.split("/")
  if rule < 3:
    return not any(rules.ignores("/".join(parts[:depth]) + "/x") for depth in range(1, len(parts)))
  return len(parts) < 2 or not rules.ignores("/".join(parts[:-1]), folder=True)


def _earlier_rules(ws: Workspace, rule: int) -> project_scan.IgnoreRules:
  """The project's .gitignore as sharing rule ``rule`` read it: before rule 4
  runs of stars were not read as Git reads them."""
  return project_scan.IgnoreRules.for_root(ws.root, git_star_runs=rule >= 4)


def _keep_earlier_private_files(ws: Workspace, seen: project_scan.Scan, rules: project_scan.IgnoreRules) -> None:
  """Bring a copy made under an earlier sharing rule up to the current one,
  from the scan its publish is about to use (``seen``, under ``rules``).

  Files that rule kept private to the copy (its saved data, uploads, build
  output) would otherwise publish, though nobody chose to share them, and
  possibly over a different file the project has at the same path. One the
  project holds exactly as it is (content and mode) gets that as its base,
  so it is taken as unchanged. Every other one stays private
  (``kept-private.json``: path -> the revision it holds) until the agent
  changes it, which publishes it like any new file, or removes it
  (``_still_private``); until then it keeps the copy from being reclaimed.

  The copy counts as brought up only once nothing of it is left unknown (a
  file or folder it could not read, or past the file cap): until then each
  publish classifies what it can read first, so nothing escapes unclassified.
  What the .gitignore hid then was not classified: the upgrade records those
  files and what each held (``_hidden_now``), so one is classified when it
  first shows (``_classify_files_hidden_at_upgrade``)."""
  rule = _recorded(ws).get("sharing_rule", 1)
  _hold_unless_shared_before(ws, seen, rules, {path: rule for path in seen.files})
  earlier = _earlier_rules(ws, rule)
  unknown = [path for path in _unread(seen, rules)
             if path in seen.unread_folders or not _shared_before(path, rule, earlier)]
  if seen.complete and not unknown:
    hidden = _hidden_now(ws, rules)
    if hidden["files"] or hidden["unread"] or not hidden["complete"]:
      upgrades = _meta_json(ws, "upgrades.json")
      upgrades["upgrades"] = [*(upgrades.get("upgrades") or []), {"from": rule, "to": SHARING_RULE, **hidden}]
      _write_meta_json(ws, "upgrades.json", upgrades)
    _write_identity(ws)


def _hides(path: str, rules: project_scan.IgnoreRules) -> bool:
  """Whether a scan under ``rules`` never reaches ``path``."""
  parts = path.split("/")
  return not _publishes(path, rules) or not all(
    project_scan.enters("/".join(parts[:depth]), rules) for depth in range(1, len(parts)))


def _hidden_now(ws: Workspace, rules: project_scan.IgnoreRules) -> dict:
  """The files in the copy that only the .gitignore (``rules``) keeps out of
  its scan, each with its revision, and what this look could not tell: files
  and folders it could not read, and whether it stopped at the file cap."""
  found = _scan_published(ws.folder, project_scan.IgnoreRules(), None)
  return {"files": {path: revision for path, revision in found.files.items() if _hides(path, rules)},
          "unread": sorted(found.unread), "complete": found.complete, "gitignore": rules.text}


def _classify_files_hidden_at_upgrade(ws: Workspace, seen: project_scan.Scan, rules: project_scan.IgnoreRules) -> None:
  """Classify, as the upgrade would have, each file the .gitignore hid when
  the copy was brought up to the current sharing rule (so the upgrade never
  saw it) and that now publishes for the first time: unchanged, it may be a
  draft the earlier rule still keeps private (``src/archive/`` dropped, and
  ``src/**.txt`` hid ``src/archive/note.txt`` as that rule read it). Each such
  path is classified once (``judged``), so an edit after it publishes.

  Only what the copy held then can be such a draft (``_hidden_now``). A file
  made or moved there since is new work and publishes: holding a moved one
  would publish only its removal. Where the upgrade could not look, a file
  its .gitignore hid may be a draft, unless it holds the text of a shared
  file now gone from its old path: that is the shared file, moved."""
  record = _meta_json(ws, "upgrades.json")
  if not record.get("upgrades"):
    return
  bases = _read_bases(ws)
  held = _meta_json(ws, "kept-private.json")
  judged = set(record.get("judged") or [])
  unseen = [path for path in seen.files if path not in bases and path not in held and path not in judged]
  if not unseen:
    return
  moved = {revision for path, revision in bases.items() if seen.gone(path)}
  hidden: dict[str, int] = {}
  for upgrade in record["upgrades"]:
    rule, reading = int(upgrade["from"]), int(upgrade["to"]) >= 4
    rules_then = project_scan.IgnoreRules(upgrade["gitignore"], git_star_runs=reading)
    then = project_scan.Scan(upgrade["files"], frozenset(), upgrade["complete"], frozenset(upgrade["unread"]))
    for path in unseen:
      if seen.files[path] in moved:
        continue
      if path in then.files:
        may_be_draft = then.files[path] == seen.files[path]
      else:
        may_be_draft = not then.gone(path) and _hides(path, rules_then)
      if may_be_draft:
        hidden[path] = min(rule, hidden.get(path, rule))
  if not hidden:
    return
  _hold_unless_shared_before(ws, seen, rules, hidden)
  record["judged"] = sorted(judged | set(hidden))
  _write_meta_json(ws, "upgrades.json", record)


def _hold_unless_shared_before(ws: Workspace, seen: project_scan.Scan, rules: project_scan.IgnoreRules,
                               made_under: dict[str, int]) -> None:
  """Of the files in ``made_under`` (path -> the sharing rule the copy was made
  under), hold each one that rule would not have published, unless the
  project has it exactly as it is (then that is its base)."""
  bases = _read_bases(ws)
  agreed = _read_executable(ws, bases)
  held = _meta_json(ws, "kept-private.json")
  earlier: dict[int, project_scan.IgnoreRules] = {}
  project = None
  for path, rule in made_under.items():
    if path in bases or path in held:
      continue
    if rule not in earlier:
      earlier[rule] = _earlier_rules(ws, rule)
    if _shared_before(path, rule, earlier[rule]):
      continue
    revision, executable = seen.files[path], path in seen.executable
    if project is None:
      project = _scan_published(ws.root, rules, ws.project_cache)
    if (project.files.get(path) == revision and (path in project.executable) == executable
        and _kept_as_base(ws, path, revision)):
      _agree(bases, agreed, path, (revision, executable))
    else:
      held[path] = revision
  _write_bases(ws, bases)
  _write_executable(ws, agreed, bases)
  _write_meta_json(ws, "kept-private.json", held)


def _kept_as_base(ws: Workspace, path: str, revision: str) -> bool:
  """Keep the copy's file as a version, so edits later made on it can be
  combined from it; False when it no longer holds ``revision``."""
  try:
    content, _executable = read_file(ws.folder, path)
  except (OSError, AgentChanged):
    return False
  return project_versions.revision_of(content) == revision and project_versions.keep(ws.project_id, content) == revision


def _still_private(ws: Workspace, seen: project_scan.Scan, rules: project_scan.IgnoreRules) -> dict[str, str]:
  """The files kept private from an earlier sharing rule that the agent has
  neither changed nor removed since (path -> revision). One the rules now
  exclude is out of the scan, not gone: it stays held until it is visible
  again and can be compared, so an ignore rule added and later dropped never
  turns it into a new file to publish."""
  held = _meta_json(ws, "kept-private.json")
  still = {path: revision for path, revision in held.items()
           if seen.files.get(path) == revision
           or (path not in seen.files and (not seen.gone(path) or not _publishes(path, rules)))}
  if still != held:
    _write_meta_json(ws, "kept-private.json", still)
  return still


def _start_afresh(ws: Workspace) -> None:
  """Seed a new workspace, or one left from something else under this id. A
  copy cut short (no space left) is removed: nothing else would reclaim it,
  and the next try needs its room."""
  _reset(ws)
  try:
    _seed(ws)
  except BaseException:
    _reset(ws)
    raise


def _reset(ws: Workspace) -> None:
  agent_folders.remove(ws.folder.parent)


# -- one step: publish, then take in ------------------------------------------------

def _scan_published(folder: Path, rules: project_scan.IgnoreRules, cache) -> project_scan.Scan:
  """What one scan sees of a folder's published files. A file it could not
  look at (over the size limit, unreadable, in a folder it could not list,
  or past the file cap of a partial scan) is unknown, never gone
  (``project_scan.Scan.gone``)."""
  scan = project_scan.scan(folder, rules, cache)
  return dataclasses.replace(scan, files={path: rev for path, rev in scan.files.items() if _publishes(path, rules)})


def _unread(seen: project_scan.Scan, rules: project_scan.IgnoreRules) -> list[str]:
  """What the scan could not read that would publish ("" for the whole
  folder). A folder counts whatever its name (``Scan.unread_folders``, as the
  walk saw it): the scan only lists folders that can hold project files, and
  one named like a credential file (``secrets/``) may still hold the agent's
  work. A file counts by its name, so never the server's own half-written
  files."""
  return sorted(path for path in seen.unread if path in seen.unread_folders or _publishes(path, rules))


def _large_unsent(ws: Workspace, seen: project_scan.Scan, bases: dict[str, str]) -> list[str]:
  """Files over the size limit that this copy made, or changed since it
  started with them: the project has them, if at all, as they were."""
  copied = _meta_json(ws, "as-copied.json")
  return sorted(path for path in seen.oversized
                if path not in bases and not _as_copied(ws, path, copied))


async def publish(ws: Workspace, *, builds: bool = False) -> list:
  """Publish the workspace's changes since their bases as one changeset:
  edits, new files, removals and renames (a file gone from one path with
  the same or a similar text at a new one moves, with its edits) all land together or not at all.
  Only a file the scan saw is missing is gone (``Scan.gone``): one it could
  not look at is unknown and never published as removed. A publish mid-turn
  refreshes everyone's screens but rebuilds no results (``builds``): the
  agent may be between two edits that belong together."""
  from app import project_mutations as pm
  rules = project_scan.IgnoreRules.for_root(ws.root)
  seen = await asyncio.to_thread(_scan_published, ws.folder, rules, ws.workspace_cache)
  if _recorded(ws).get("sharing_rule", 1) != SHARING_RULE:
    await asyncio.to_thread(_keep_earlier_private_files, ws, seen, rules)
  else:
    await asyncio.to_thread(_classify_files_hidden_at_upgrade, ws, seen, rules)
  bases = await asyncio.to_thread(_read_bases, ws)
  private = await asyncio.to_thread(_still_private, ws, seen, rules)
  ws.kept_private = sorted(private)
  local = {path: revision for path, revision in seen.files.items() if path not in private}
  ws.too_large = sorted(path for path in seen.oversized if path in bases)
  unsent = await asyncio.to_thread(_large_unsent, ws, seen, bases) if seen.oversized else []
  ws.large_unsent = [path for path in unsent if os.path.lexists(ws.root / path)]
  ws.never_published = [path for path in unsent if path not in ws.large_unsent]
  ws.no_room = None
  ws.reused, ws.reused_moves, ws.unheld = [], [], []
  ws.unread = _unread(seen, rules)
  ws.partial = not seen.complete
  ws.left_out = {
    **{path: project_scan.A_LINK for path in sorted(seen.links) if _publishes(path, rules)},
    **{path: why for path, why in sorted(seen.left_out.items()) if not path.endswith(_TEMP_SUFFIX)},
  }
  stale = await asyncio.to_thread(_stale_bases, ws, bases, local)
  # A base absent from the scan because a new ignore rule now excludes it
  # became ignored, not deleted (project_scan never deletes on exclusion):
  # stop tracking it, but publish no removal and leave the file in place.
  excluded = [path for path in bases if path not in local and not _publishes(path, rules)]
  if excluded:
    for path in excluded:
      bases.pop(path, None)
    await asyncio.to_thread(_write_bases, ws, bases)
  gone = {path: base for path, base in bases.items() if seen.gone(path)}
  new = {path: revision for path, revision in local.items() if path not in bases}
  renames = dict(await asyncio.to_thread(_rename_pairs, ws, gone, new)) if gone and new else {}
  modes = (await asyncio.to_thread(_read_executable, ws, bases), seen.executable)
  ws.held_moves, ws.held_by = {}, None
  batch_renames = dict(renames)
  while True:
    try:
      return await _publish_changes(ws, pm, bases, local, gone, stale, renames, modes, builds)
    except pm.PathReused as reused:
      # Planned against files moved meanwhile: splitting the renames into
      # removals and new files would land this copy's older files over the
      # newer ones. Nothing lands until the agent frees the name, and its
      # renames' old names (also of one split off below, since nothing
      # landed) are kept from taking in (``_take_in``): forgetting one would
      # publish its file later as a new one, not as the move.
      ws.reused, ws.reused_moves = [reused.path], sorted(batch_renames)
      return []
    except pm.MoveBlocked as taken:
      if taken.source_gone:
        # The renamed file was removed in the project meanwhile and another
        # file took the new name: there is nothing to move, and publishing
        # the new name as a new file would replace that other file. The
        # batch waits, every rename's two names kept from taking in
        # (``_take_in``): another of its renames may be the same case, its
        # base needed to tell so once this one has a free name.
        ws.held_moves, ws.held_by = batch_renames, taken.path
        return []
      # That new name is taken in the project meanwhile: its old file goes
      # and its new one comes as separate changes (combined with the one
      # there). Every other rename stays one move.
      fewer = {source: dest for source, dest in renames.items() if dest != taken.path}
      renames = fewer if len(fewer) < len(renames) else {}
    except pm.BaseMissing as missing:
      # Only that file waits for the agent (``StepReport.unheld``).
      if missing.path in ws.unheld:
        raise
      ws.unheld.append(missing.path)


async def _publish_changes(ws, pm, bases, local, gone, stale, renames: dict[str, str], modes, builds: bool) -> list:
  """``modes``: (the based files agreed executable, the files executable
  here). A file whose content or mode changed is published; the mode goes
  with it (``Change.executable``), so a chmod alone is a change too."""
  agreed_executable, executable_here = modes
  agreed_executable = set(agreed_executable)
  moved_to = set(renames.values())
  changes, sent, sent_executable = [], {}, {}
  for path in sorted(set(local) | set(gone)):
    mine, base = local.get(path), bases.get(path)
    same_mode = (path in executable_here) == (path in agreed_executable)
    if (mine == base and same_mode) or path in moved_to:
      continue
    dest = renames.get(path)
    source, path = (path, dest) if dest else (None, path)
    if path in ws.unheld:
      continue
    if dest:
      mine = local[dest]
    if mine is None:
      changes.append(pm.Change(path=path, content=None, base_revision=base))
      continue
    try:
      content, executable = await asyncio.to_thread(read_file, ws.folder, path)
    except (OSError, AgentChanged):
      continue
    if project_versions.revision_of(content) != mine:
      continue  # still being written; the next step sees it settled
    made_on = source or path
    changes.append(pm.Change(path=path, content=content, base_revision=stale.get(made_on, base),
                             executable=executable, from_path=source))
    sent[path], sent_executable[path] = mine, executable
  changes, ws.held_deletions, approved = _hold_mass_deletions(ws, changes, len(bases))
  removals = {change.path for change in changes if change.content is None and not change.from_path}
  if not changes:
    _record_removals(ws, [], approved, [])
    return []
  try:
    txn, outcomes = await pm.apply_changeset(
      project_id=ws.project_id, root=ws.root, changes=changes,
      actor_key=ws.actor_key, display_name=ws.agent_name, builds=builds, agents_turn=True,
    )
  except pm.AuthorMayNotWrite:
    # A member's chat whose member may no longer edit (demoted or removed
    # while it ran): their edits stay in this copy, unpublished.
    return []
  except project_member_storage.StorageRefused as exc:
    ws.no_room = exc.for_agent
    return []
  merged = [outcome.path for outcome in outcomes if outcome.result == pm.MERGED]
  if merged:
    # Until the agent hears of the combined text: which rows of its files are its own (``_combined_with``).
    combined = _meta_json(ws, "combined.json")
    _write_meta_json(ws, "combined.json", {**combined, **{path: [*combined.get(path, []), txn] for path in merged}})
  sources = {dest: source for source, dest in renames.items()}
  # A write that was not made (refused, in the way, no room) is still made on
  # the older version, so the next try keeps that base (and the newer lines
  # it never saw).
  not_made = (pm.REFUSED, pm.BLOCKED, pm.NO_ROOM)
  followed = {}  # old name -> new name, for files here that followed a rename made in the project
  for change, outcome in zip(changes, outcomes):
    if outcome.path in sources and outcome.result in (pm.APPLIED, pm.MERGED, pm.CLASH, pm.UNCHANGED):
      # Moved in the project as here: the old name is gone.
      bases.pop(sources[outcome.path], None)
    if outcome.moved_from and outcome.moved_from in sent:
      # Written to a file renamed since: it went to the renamed file (landed
      # or not); this workspace follows the rename (never through a link the
      # agent made).
      try:
        moved = await asyncio.to_thread(move_file, ws.folder, outcome.moved_from, outcome.path)
      except (OSError, AgentChanged):
        moved = False
      sent_revision = sent.pop(outcome.moved_from)
      sent_mode = sent_executable.pop(outcome.moved_from)
      if moved:
        sent[outcome.path], sent_executable[outcome.path] = sent_revision, sent_mode
        followed[outcome.moved_from] = outcome.path
      if outcome.result not in not_made:
        bases.pop(outcome.moved_from, None)
      elif moved and outcome.moved_from in bases:
        # Not written: the version this copy agreed on goes with the file,
        # so the retry is made on it, never sent as a new file.
        bases[outcome.path] = bases.pop(outcome.moved_from)
        if outcome.moved_from in agreed_executable:
          agreed_executable.discard(outcome.moved_from)
          agreed_executable.add(outcome.path)
    if outcome.result in (pm.APPLIED, pm.MERGED, pm.CLASH, pm.UNCHANGED):
      # What this workspace sent is now part of the project; a combined
      # result reaches the workspace when it next takes in.
      if outcome.path in sent:
        bases[outcome.path] = sent[outcome.path]
        # A removal that followed a rename onto a file sent beside it has no version.
        if change.content is not None and outcome.revision != sent[outcome.path]:
          await asyncio.to_thread(_keep_sent, ws, outcome.path, change.content)
        if sent_executable[outcome.path]:
          agreed_executable.add(outcome.path)
        else:
          agreed_executable.discard(outcome.path)
      else:
        bases.pop(outcome.path, None)
    elif outcome.result == pm.KEPT:
      # Their edit stands; taking in brings it back. A removal that followed a
      # rename forgets the name it removed, never the renamed file's base.
      bases.pop(outcome.moved_from or outcome.path, None)
  await asyncio.to_thread(_write_bases, ws, bases)
  await asyncio.to_thread(_write_executable, ws, agreed_executable, bases)
  _record_removals(
    ws, [o.path for o in outcomes if o.path in removals and o.result in (pm.APPLIED, pm.UNCHANGED)],
    approved, list(sent),
  )
  unlanded = {path for outcome in outcomes if outcome.result in not_made
              for path in (outcome.path, outcome.moved_from, sources.get(outcome.path)) if path}
  if sent:
    # Published: the next write of these files is made on what they hold now.
    taken = _meta_json(ws, "taken.json")
    for old, new in followed.items():
      if old in taken:
        taken[new] = taken.pop(old)  # the older version it was written from goes with it
    for path in list(sent) + list(renames):
      if path not in unlanded:
        taken.pop(path, None)
    _write_meta_json(ws, "taken.json", taken)
  ws.kept_newer = [outcome.path for outcome in outcomes if outcome.result not in not_made and (
    outcome.path in stale or outcome.moved_from in stale or sources.get(outcome.path) in stale)]
  return outcomes


def _keep_sent(ws: Workspace, path: str, content: bytes) -> None:
  """Keep the version this workspace sent when the project holds it only
  combined with others' edits, so no change row names it. It is the base of
  what the agent changes next in that file, and without it that change and
  every later one could not publish (``project_mutations.BaseMissing``)."""
  try:
    project_member_storage.keep_handed_over(ws.project_id, ws.actor_key, content)
  except (OSError, project_member_storage.StorageRefused):
    # What was sent is in the project all the same. The base is needed only if
    # the file changes again before the combined text is taken in.
    log.warning("could not keep %s as the workspace of chat %s sent it", path, ws.chat_id, exc_info=True)


RENAME_SIMILARITY = 0.5

# Removals reaching MASS_DELETE_MIN files that are at least MASS_DELETE_SHARE
# of the project, or MASS_DELETE_COUNT files whatever the share, wait for the
# owner: an honest `rm -rf` in the wrong folder, or a hidden instruction,
# should not empty a shared project. They are counted over the workspace's
# life until the owner's last OK (``removed.json``), so removing a few files
# at a time, step after step, reaches the same card. (Every removed version
# stays in project_versions either way.)
MASS_DELETE_MIN = 5
MASS_DELETE_SHARE = 0.25
MASS_DELETE_COUNT = 20


def deletion_digest(paths) -> str:
  import hashlib
  return hashlib.sha256("\n".join(sorted(paths)).encode()).hexdigest()


def _removed_before(ws: Workspace) -> set[str]:
  return set(_meta_json(ws, "removed.json").get("paths") or [])


def _hold_mass_deletions(ws: Workspace, changes: list, tracked: int) -> tuple[list, list[str], list[str]]:
  """(``changes`` without the removals that need the owner's OK, those held
  paths, the removals the owner already confirmed). ``tracked`` is the number
  of files this publish starts from."""
  removals = sorted(c.path for c in changes if c.content is None and not c.from_path)
  confirmed = set(_meta_json(ws, "confirmed-deletions.json").get("paths") or [])
  approved = [path for path in removals if path in confirmed]
  pending = [path for path in removals if path not in confirmed]
  earlier = _removed_before(ws) - set(pending)
  count = len(earlier) + len(pending)
  many = bool(pending) and (count >= MASS_DELETE_COUNT or (
    count >= MASS_DELETE_MIN and count >= MASS_DELETE_SHARE * max(tracked + len(earlier), 1)
  ))
  if not many:
    if _meta_json(ws, "held-deletions.json"):
      _write_meta_json(ws, "held-deletions.json", {})
    return changes, [], approved
  _write_meta_json(ws, "held-deletions.json", {
    "paths": pending, "digest": deletion_digest(pending), "earlier": len(earlier),
  })
  held = set(pending)
  return [c for c in changes if c.path not in held or c.content is not None], pending, approved


def _record_removals(ws: Workspace, removed: list[str], approved: list[str], republished: list[str]) -> None:
  """After a publish: the owner's OK covered exactly this one publish (so a
  confirmation never outlives its card, whether the removals went or the
  agent brought the files back), and the running count of removals goes on,
  starting over after an OK."""
  if _meta_json(ws, "confirmed-deletions.json"):
    _write_meta_json(ws, "confirmed-deletions.json", {})
  before = _removed_before(ws)
  after = (set() if approved else before) | set(removed)
  after -= set(approved) | set(republished)
  if after != before:
    _write_meta_json(ws, "removed.json", {"paths": sorted(after)})


def held_deletions(ws: Workspace) -> list[str]:
  return list(_meta_json(ws, "held-deletions.json").get("paths") or [])


def removed_earlier(ws: Workspace) -> int:
  """How many files this workspace already removed before the held ones."""
  return int(_meta_json(ws, "held-deletions.json").get("earlier") or 0)


def confirm_deletions(ws: Workspace, paths: list[str]) -> None:
  """The owner said yes: the next publish removes exactly these."""
  _write_meta_json(ws, "confirmed-deletions.json", {"paths": sorted(paths)})


def restore_held_deletions(ws: Workspace, paths: list[str]) -> list[str]:
  """The owner said keep them: put each back in the workspace as the version
  it was based on. Returns the paths restored. A path the agent has since
  put a file or folder at again (readable or not) is left alone, so keeping a
  removal never overwrites; a link left in its place is replaced, never
  written through (``write_file``), and one on the way leaves it alone."""
  bases = _read_bases(ws)
  restored = []
  for path in paths:
    if os.path.lexists(ws.folder / path) and not os.path.islink(ws.folder / path):
      continue
    revision = bases.get(path)
    content = project_versions.read(ws.project_id, revision) if revision else None
    if content is None:
      continue
    try:
      write_file(ws.folder, path, content)
    except (OSError, AgentChanged):
      continue
    restored.append(path)
  _write_meta_json(ws, "held-deletions.json", {})
  return restored


def _rename_pairs(ws: Workspace, gone: dict[str, str], new: dict[str, str]) -> list[tuple[str, str]]:
  """Which new files are renamed ones: the same text, else the most similar
  (at least ``RENAME_SIMILARITY`` of their lines, as git's rename detection
  does), each file used once."""
  import difflib
  pairs: list[tuple[str, str]] = []
  by_revision: dict[str, list[str]] = {}
  for path, revision in new.items():
    by_revision.setdefault(revision, []).append(path)
  left_gone, left_new = dict(gone), dict(new)
  for old, revision in sorted(gone.items()):
    exact = [path for path in by_revision.get(revision, []) if path in left_new]
    if len(exact) == 1:
      pairs.append((old, exact[0]))
      left_gone.pop(old)
      left_new.pop(exact[0])
  scored = []
  for old, revision in left_gone.items():
    before = project_versions.read(ws.project_id, revision)
    if before is None or not line_merge.is_text(before):
      continue
    for path in left_new:
      try:
        after, _executable = read_file(ws.folder, path)
      except (OSError, AgentChanged):
        continue
      if not line_merge.is_text(after):
        continue
      ratio = difflib.SequenceMatcher(None, before.splitlines(), after.splitlines(), autojunk=False).ratio()
      if ratio >= RENAME_SIMILARITY:
        scored.append((ratio, old, path))
  for _ratio, old, path in sorted(scored, reverse=True):
    if old in left_gone and path in left_new:
      pairs.append((old, path))
      left_gone.pop(old)
      left_new.pop(path)
  return pairs


def _take_in(ws: Workspace, until: float | None = None) -> tuple[list[str], list[str], list[str]]:
  """Bring others' changes into every file this workspace has not changed.
  Returns (taken in, waiting for the agent's own change to publish, blocked
  by a link the agent put where the file or a folder of it should be).
  Files not reached before ``until`` stay as they are, for a later step."""
  rules = project_scan.IgnoreRules.for_root(ws.root)
  bases = _read_bases(ws)
  agreed = _read_executable(ws, bases)

  def read_project() -> tuple[project_scan.Scan, dict[str, bytes]]:
    """The project's files and the content of every one whose content or
    mode changed, never part of a changeset (``project_writes.consistent``)."""
    found = _scan_published(ws.root, rules, ws.project_cache)
    contents = {}
    for path, revision in found.files.items():
      if revision != bases.get(path) or (path in found.executable) != (path in agreed):
        try:
          contents[path] = (ws.root / path).read_bytes()
        except OSError:
          continue
    return found, contents

  project_seen, contents = project_writes.consistent(ws.project_id, read_project)
  local_seen = _scan_published(ws.folder, rules, ws.workspace_cache)
  private = _meta_json(ws, "kept-private.json")
  copied = _meta_json(ws, "as-copied.json")
  ws.shadowing = sorted(path for path in private if path in project_seen.files)
  ws.large_behind = _large_behind(ws, project_seen, copied)
  # A held batch's renames keep their old names' bases (and, when one of
  # their files was removed in the project, both names as they are), so each
  # still publishes as a move once the agent frees the name (``publish``).
  held = set(ws.reused_moves) | set(ws.held_moves) | set(ws.held_moves.values())
  incoming, waiting, blocked = [], [], []
  # Each side's state of a file: (revision, executable), or None when absent.
  # A mode change is a change like an edit, in both directions.
  for path in sorted(set(project_seen.files) | set(bases)):
    if path in private:
      continue  # the agent's own, not published: the project's version is not taken over it
    if path in held:
      continue
    if _out_of_time(until):
      break
    theirs = _file_state(project_seen.files, project_seen.executable, path)
    base = _file_state(bases, agreed, path)
    mine = _file_state(local_seen.files, local_seen.executable, path)
    mine_known = mine is not None or local_seen.gone(path)
    if not mine_known and path in local_seen.oversized and theirs is not None and theirs != base:
      # The project's file is within the size limit again; this copy's is
      # not. A running process can still be writing this copy's file after
      # any check that it is untouched, so it is never replaced: the agent is
      # told, and a new chat starts with the project's version.
      ws.large_behind.append(path)
      continue
    if (theirs is None and not project_seen.gone(path)) or not mine_known:
      continue  # unknown on one side (too large, unreadable, or past a partial scan): never a removal
    if theirs == base:
      continue
    if mine == theirs:
      _agree(bases, agreed, path, theirs)
      continue
    if mine != base:
      waiting.append(path)
      continue
    try:
      if theirs is None:
        remove_file(ws.folder, path)
      else:
        revision, executable = theirs
        content = contents.get(path)
        if content is None or project_versions.revision_of(content) != revision:
          continue  # changing right now; the next step takes it in
        project_versions.keep(ws.project_id, content)
        write_file(ws.folder, path, content, mode=0o755 if executable else 0o644, until=until)
        if base is not None and base[0] != revision:
          # What the agent may still be working from: the version before this one.
          taken = _meta_json(ws, "taken.json")
          previous = taken.get(path) if isinstance(taken.get(path), dict) else None
          taken[path] = {"prior": (previous or {}).get("prior", base[0]), "at": time.time()}
          _write_meta_json(ws, "taken.json", taken)
      _agree(bases, agreed, path, theirs)
    except OutOfTime:
      break
    except AgentChanged:
      blocked.append(path)
      continue
    except OSError:
      log.warning("could not take %s into the workspace of chat %s", path, ws.chat_id, exc_info=True)
      continue
    incoming.append(path)
  ws.large_behind.sort()
  _write_bases(ws, bases)
  _write_executable(ws, agreed, bases)
  return incoming, waiting, blocked


def _large_behind(ws: Workspace, project_seen: project_scan.Scan, copied: dict) -> list[str]:
  """Project files over the size limit that this copy may not hold as they
  are. Size and time can match while the bytes differ, so only a file this
  copy started with, unchanged since on both sides (``as-copied.json``), is
  known to be current. Taking in never brings them: only a fresh copy
  starts with them."""
  behind = []
  for path in sorted(project_seen.oversized):
    try:
      theirs = os.stat(ws.root / path, follow_symlinks=False)
    except OSError:
      continue
    record = copied.get(path)
    unchanged = isinstance(record, dict) and record.get("project") == _evidence(theirs)
    if not (unchanged and _as_copied(ws, path, copied)):
      behind.append(path)
  return behind


def _file_state(files: dict[str, str], executable, path: str) -> tuple[str, bool] | None:
  revision = files.get(path)
  return None if revision is None else (revision, path in executable)


def _agree(bases: dict[str, str], agreed: set[str], path: str, state: tuple[str, bool] | None) -> None:
  """Record ``state`` as what the workspace and the project agree on."""
  if state is None:
    bases.pop(path, None)
    agreed.discard(path)
    return
  bases[path] = state[0]
  if state[1]:
    agreed.add(path)
  else:
    agreed.discard(path)


async def step(
  ws: Workspace, *, take_in: bool = True, builds: bool = False, until: float | None = None,
) -> StepReport:
  """Publish, then (between tool calls) take in. Serialized per workspace.
  ``until``: when the caller stops holding the agent's next command back, for
  one that cannot wait for the step's end; taking in stops there.
  ``builds``: the turn has settled, so what this publishes rebuilds the
  project's results (``publish``). Until then the turn holds the project's
  builds from before its first publish lands (``project_autobuild.hold``),
  so a build someone else queued never reads it half done."""
  turn = f"agent:{ws.chat_id}"
  async with ws.lock:
    ws.kept_newer = []
    began_hold = not builds and project_autobuild.hold(ws.project_id, turn)
    published = await publish(ws, builds=builds)
    if began_hold and not published:
      project_autobuild.settle(ws.project_id, turn)
    return await settled.run_settled(_finish_step, ws, published, take_in, until)


def _finish_step(ws: Workspace, published: list, take_in: bool, until: float | None) -> StepReport:
  """Take in, and save the news for the next note (``_keep_untold``) before
  anyone sees the report. All in one worker call: a turn stopped meanwhile
  would otherwise have files that changed under its agent and no word of it."""
  incoming, waiting, blocked = _take_in(ws, until) if take_in else ([], [], [])
  waiting = [path for path in waiting if path not in ws.unheld]
  held = list(ws.held_deletions)
  report = StepReport(
    published, incoming, waiting, list(ws.kept_newer), held, removed_earlier(ws) if held else 0,
    list(ws.too_large), list(ws.never_published), list(ws.large_unsent), ws.partial, blocked, unread=list(ws.unread),
    kept_private=list(ws.kept_private), shadowing=list(ws.shadowing) if take_in else [],
    large_behind=list(ws.large_behind) if take_in else [], no_room=ws.no_room, over_room=ws.over_room,
    reused=list(ws.reused), held_moves=[ws.held_by] if ws.held_by else [], unheld=list(ws.unheld),
    out_of_time=take_in and _out_of_time(until), left_out=dict(ws.left_out),
  )
  _keep_untold(ws, _with_untold(ws, report, "untold.json"), "untold.json")
  return report


async def step_note(chat_id: str, *, until: float | None = None) -> str | None:
  """For a tool hook: run the chat's workspace step (``until`` as in
  ``step``) and say what changed."""
  ws = active(chat_id)
  if ws is None:
    return None
  try:
    await opening_read(chat_id)  # it ran a command, so it has read its first message
    report = await step(ws, until=until)
  except Exception:
    log.exception("workspace step failed for chat %s", chat_id)
    return (
      "Your latest changes may not be published yet, and your copy may not have what others changed. "
      "This is tried again after your next command."
    )
  async with ws.lock:
    return await settled.run_settled(_note, ws, report, until)


# -- what the agent is told ----------------------------------------------------------
#
# A step finds its news once: what it takes in is agreed from then on. So the
# step itself saves it, in ``untold.json``, and it counts as told only when the
# agent read it: not when nobody asked the step for a note (a background
# publish), a hook stopped waiting for it or the turn ended first.
# ``opening.json`` holds the opening note the same way, apart from what came
# after it: reading one is not reading the other. ``told.json`` holds what
# would come up again at every step but is said once per chat. All are written
# under ``ws.lock``, in work that a stopped turn waits for (``settled``).

def _note(ws: Workspace, report: StepReport, until: float | None) -> str | None:
  news = _news(ws, report)
  if not _out_of_time(until):  # else the hook may have stopped waiting for it
    _mark_told(ws, news, "opening.json", "untold.json")
  return news.note()


def _news(ws: Workspace, report: StepReport) -> StepReport:
  """A step's report with the news the agent has not read, and without what it
  was told before. What steps save comes from there alone: another command's
  note may have said this step's by now."""
  told = _meta_json(ws, "told.json")
  report = dataclasses.replace(
    report, published=[o for o in report.published if not _said_by_no_later_step(o)],
    incoming=[], kept_newer=[],
  )
  report = _with_untold(ws, _with_untold(ws, report, "untold.json"), "opening.json")
  return dataclasses.replace(
    report, partial=report.partial and _PARTIAL not in ws.told,
    **{kind: [path for path in getattr(report, kind) if (kind, path) not in ws.told] for kind in _TOLD_PER_RUN},
    left_out={path: why for path, why in report.left_out.items() if path not in told.get("left_out", [])},
    **_details(ws, report, set(told.get("clashes", []))),
  )


def _with_untold(ws: Workspace, report: StepReport, kept: str) -> StepReport:
  """``report`` after the news that ``kept`` holds."""
  from app import project_mutations as pm
  untold = _meta_json(ws, kept)
  earlier = [
    pm.Outcome(path, result, None, moved_from=moved_from)
    for path, result, moved_from in untold.get("published", [])
  ]
  return dataclasses.replace(
    report,
    published=list({(o.path, o.result, o.moved_from): o for o in [*earlier, *report.published]}.values()),
    incoming=sorted({*untold.get("incoming", []), *report.incoming}),
    kept_newer=sorted({*untold.get("kept_newer", []), *report.kept_newer}),
    fresh_copy=report.fresh_copy or untold.get("fresh_copy", False),
  )


# What lasts from step to step and is said once per run (``Workspace.told``).
_TOLD_PER_RUN = ("kept_private", "shadowing", "large_behind", "never_published", "large_unsent")
_PARTIAL = ("partial", "")


def _said_by_no_later_step(outcome) -> bool:
  from app import project_mutations as pm
  return (outcome.result in (pm.MERGED, pm.CLASH, pm.KEPT)
          or (outcome.result == pm.APPLIED and bool(outcome.moved_from)))


def _keep_untold(ws: Workspace, news: StepReport, kept: str) -> None:
  """Save what no later step would find again in ``kept``."""
  untold = {
    "published": [[o.path, o.result, o.moved_from] for o in news.published if _said_by_no_later_step(o)],
    "incoming": news.incoming, "kept_newer": news.kept_newer,
    "fresh_copy": news.fresh_copy,
  }
  untold = {kind: value for kind, value in untold.items() if value}
  if untold != _meta_json(ws, kept):
    _write_meta_json(ws, kept, untold)


def _mark_told(ws: Workspace, news: StepReport, *kept: str) -> None:
  """The agent read ``news``, which ``kept`` held: none of it is said again."""
  ws.told.update((kind, path) for kind in _TOLD_PER_RUN for path in getattr(news, kind))
  if news.partial:
    ws.told.add(_PARTIAL)
  told = _meta_json(ws, "told.json")
  now = {
    # A file that is gone is news again when it comes back.
    "left_out": sorted(path for path in {*told.get("left_out", []), *news.left_out} if path in ws.left_out),
    "clashes": sorted({*told.get("clashes", []), *news.replaced}),
  }
  if now != told:
    _write_meta_json(ws, "told.json", now)
  for name in kept:
    if _meta_json(ws, name):
      _write_meta_json(ws, name, {})
  combined = _meta_json(ws, "combined.json")
  # One published since ``news`` was put together is still to be told.
  later = {
    path: [txn for txn in txns if path not in news.incoming or txn not in news.own_txns]
    for path, txns in combined.items()
  }
  if later != combined:
    _write_meta_json(ws, "combined.json", {path: txns for path, txns in later.items() if txns})


def _begin_telling(ws: Workspace, *, fresh: bool) -> None:
  """For a copy whose agent was told nothing yet: lines replaced before it was
  made are no news to it. That the copy is new is, when the chat already had a
  turn: its agent may go on from files it read before (``reclaim_idle``)."""
  from app import edit_clashes, transcript_rows
  from app.database import SessionLocal
  if (ws.meta / "told.json").exists():
    return
  with SessionLocal() as db:
    if fresh and transcript_rows.last_assistant(db, ws.chat_id) is not None:
      _write_meta_json(ws, "untold.json", {"fresh_copy": True})
    before = edit_clashes.unanswered(db, ws.project_id, edit_clashes.person_actor(ws.actor_key))
    _write_meta_json(ws, "told.json", {"clashes": [clash.id for clash in before]})


def _details(ws: Workspace, report: StepReport, told_clashes: set[str]) -> dict:
  """Who made the changes a note names, which of those files are gone, and
  whose edit replaced lines of the person this agent works for."""
  changed = [*report.incoming, *report.waiting]
  if not changed:
    return {}
  from app import edit_clashes, models
  from app.database import SessionLocal
  by, replaced = {}, {}
  ours = {txn for txns in _meta_json(ws, "combined.json").values() for txn in txns}
  with SessionLocal() as db:
    log = models.ProjectChange
    for path in changed[:2 * NAMES_SHOWN]:
      try:
        path.encode()
      except UnicodeEncodeError:
        continue  # a name that is not text: no change row holds it, and SQLite refuses to look for it
      row = db.query(log).filter(
        log.project_id == ws.project_id, (log.path == path) | (log.prior_path == path),
      ).order_by(log.id.desc()).first()
      if row is None:
        continue
      # Only the change that made the file what it is now, or took it away:
      # moving a folder logs no row for the files in it.
      try:
        now = workspace_files.file_revision(ws.root / path)
      except OSError:
        continue
      if now is not None:
        others = _combined_with(db, row, ours) if row.path == path and row.revision == now else None
        if others is not None:
          by[path] = _quoted(edit_clashes.author_name(db, others))
      elif row.kind == "path_deleted":
        by[path] = _quoted(edit_clashes.author_name(db, row))
      elif row.kind == "path_moved" and row.prior_path == path:
        by[path] = f"{_quoted(edit_clashes.author_name(db, row))}, now {_quoted(row.path)}"
    for clash in edit_clashes.unanswered(db, ws.project_id, edit_clashes.person_actor(ws.actor_key)):
      if clash.path in changed and clash.id not in told_clashes:
        replaced[clash.id] = (clash.path, edit_clashes.kept_by_name(db, clash))
  return {
    "by": by, "replaced": replaced, "own_txns": frozenset(ours),
    "removed": frozenset(path for path in report.incoming if not os.path.lexists(ws.folder / path)),
  }


def _combined_with(db, row, ours: set[str]):
  """The change of someone else's that ``row`` holds. A publish combined with
  their edit is logged as this agent's own, on top of theirs, so its
  transactions (``ours``) are stepped over; who made a row cannot tell, since
  a member and their own chat's agent are logged as one person."""
  log = type(row)
  while row is not None and row.txn_id in ours:
    path, revision = (row.prior_path, row.revision) if row.kind == "path_moved" else (row.path, row.base_revision)
    row = db.query(log).filter(
      log.project_id == row.project_id, log.id < row.id, log.path == path, log.revision == revision,
    ).order_by(log.id.desc()).first()
  return row


def _open_with(ws: Workspace, report: StepReport) -> StepReport:
  """What the run's first step found, kept until its agent has read it."""
  news = _news(ws, report)
  _keep_untold(ws, news, "opening.json")
  if _meta_json(ws, "untold.json"):
    _write_meta_json(ws, "untold.json", {})
  return news


def opening_note(chat_id: str) -> str | None:
  """What changed in the project since this chat's last run, for the agent's
  first message: before it reads or changes anything."""
  ws = active(chat_id)
  return ws.opening.note() if ws is not None and ws.opening is not None else None


async def opening_read(chat_id: str) -> None:
  """The agent got its first message, so also the opening note in it."""
  ws = active(chat_id)
  if ws is None or ws.opening is None:
    return
  async with ws.lock:
    opening, ws.opening = ws.opening, None
    if opening is not None:
      await settled.run_settled(_mark_told, ws, opening, "opening.json")


# -- a run's session ----------------------------------------------------------------

async def _follow_background_writes(ws: Workspace) -> None:
  """Publish writes made between tool calls (a process that keeps running).

  A periodic scan rather than a file-system watcher: a watcher follows links
  the agent leaves in its copy and would watch (and wake on) whatever they
  point at, while the scan never follows one, and its revision cache rereads
  only files whose size or time changed."""
  while True:
    await asyncio.sleep(BACKGROUND_PUBLISH_SECS)
    try:
      await step(ws, take_in=False)
    except Exception:
      log.exception("background publish failed for chat %s", ws.chat_id)


# Chats whose workspace a run is using, from before it is prepared until the
# run's last publish: reclaim never touches them.
_in_use: dict[str, int] = {}


def session_open(chat_id: str) -> bool:
  """Whether a run's workspace session for ``chat_id`` is open: from before
  it is prepared until after its final publish."""
  return _in_use.get(chat_id, 0) > 0


@contextlib.asynccontextmanager
async def session(chat_id: str, copied: Callable[[], None] = lambda: None) -> AsyncIterator[Workspace | None]:
  """Around one agent run: prepare the workspace (or nothing for a project
  only the owner works on), take in what changed since the last run, follow
  background writes, and publish what is left at the end. A shared project
  whose workspace cannot be prepared fails the run rather than letting the
  agent work in the project folder. ``copied`` is told once its copy takes no
  more room: it is made, was there already, or failed and was removed."""
  _in_use[chat_id] = _in_use.get(chat_id, 0) + 1  # before any await: reclaim_idle decides on the same loop
  try:
    try:
      ws = await prepare(chat_id)
    finally:
      copied()  # with no await first: a run that waited for the copy measures next (``copying_ended``)
    if ws is None:
      async with member_agent_storage.kept_within_room(chat_id, None):
        yield None
      return
    _active[chat_id] = ws
    with contextlib.suppress(OSError):
      _clean_marker(ws).unlink(missing_ok=True)
    watcher = asyncio.create_task(_follow_background_writes(ws), name=f"workspace-{chat_id}")
    try:
      async with member_agent_storage.kept_within_room(chat_id, ws):
        report = await step(ws)
        async with ws.lock:
          ws.opening = await settled.run_settled(_open_with, ws, report)
        yield ws
    finally:
      watcher.cancel()
      await asyncio.gather(watcher, return_exceptions=True)
      try:
        # The turn's last publish rebuilds results; were it to publish
        # nothing, the turn's ``agent_run_completed`` row still does. Only
        # after it lands does the turn release the builds it held.
        await step(ws, take_in=False, builds=True)
        if not await asyncio.to_thread(_holds_unpublished, ws) and _in_use[chat_id] == 1:
          _clean_marker(ws).write_text(str(SHARING_RULE))  # on this loop: a run starting now removes it
      except Exception:
        log.exception("final publish failed for chat %s", chat_id)
      if _in_use[chat_id] == 1:  # else the run that began meanwhile settles the builds they both hold
        project_autobuild.settle(ws.project_id, f"agent:{chat_id}")
      if _active.get(chat_id) is ws:  # not a run that began after this one was stopped
        _active.pop(chat_id)
      with contextlib.suppress(OSError):
        os.utime(_identity_path(ws))  # last used: reclaim_idle measures idleness from here
  finally:
    if _in_use.get(chat_id, 0) <= 1:
      _in_use.pop(chat_id, None)
      if chat_id in _discarding:
        await discard([chat_id])
    else:
      _in_use[chat_id] -= 1


_RECLAIMING = ".reclaiming-"


def _clean_marker(ws: Workspace) -> Path:
  """Written when a run ends with everything published, holding the sharing
  rule that judged it (``_proven_clean``)."""
  return ws.meta / "clean"


def _proven_clean(meta: Path) -> bool:
  """Whether a workspace's last run ended with everything published, judged
  under the current sharing rule. A proof made under an earlier rule counted
  the files that rule kept private as nothing to publish, so such a copy is
  kept until a run under this rule judges it again."""
  try:
    return (meta / "clean").read_text() == str(SHARING_RULE)
  except OSError:
    return False


def _as_copied(ws: Workspace, path: str, copied: dict) -> bool:
  """Whether a large file in the copy is still exactly the one seeding
  copied (``_evidence``): a data file the agent only read holds nothing the
  project lacks. Without that evidence it may hold the agent's work."""
  info = _stat_file(ws.folder, path)
  record = copied.get(path)
  return info is not None and isinstance(record, dict) and record.get("copy") == _evidence(info)


def _holds_unpublished(ws: Workspace) -> bool:
  """Whether the workspace holds something the project does not: a change not
  yet published (a mode change counts like an edit), a file past the file cap
  or too large to publish (unless still as copied), or removals still held
  for the owner's OK. Removals already published (``removed.json``, the
  running count toward the card) are in the project, so they do not keep a
  copy from being reclaimed — otherwise one ordinary deletion would pin a
  copy, and those are the large ones once the agent installs dependencies in
  them."""
  rules = project_scan.IgnoreRules.for_root(ws.root)
  seen = _scan_published(ws.folder, rules, ws.workspace_cache)
  if not seen.complete or _unread(seen, rules) or held_deletions(ws):
    return True
  copied = _meta_json(ws, "as-copied.json")
  if any(not _as_copied(ws, path, copied) for path in seen.oversized):
    return True
  bases = _read_bases(ws)
  agreed = _read_executable(ws, bases)
  return any(
    _file_state(seen.files, seen.executable, path) != _file_state(bases, agreed, path)
    for path in set(seen.files) | set(bases)
  )


# Copies to delete once the run still using them has ended (``discard``).
_discarding: set[str] = set()


async def discard(chat_ids: Collection[str]) -> None:
  """Delete the copies of chats nobody can use any more (a member who is no
  longer in the project, or deleted the chat), unpublished work included,
  with what their agents kept beside them (``member_agent_storage.release``):
  right away, or when the run still ending has published its last."""
  doomed, released = [], []
  for chat_id in chat_ids:
    if chat_id in _in_use:
      _discarding.add(chat_id)
      continue
    _discarding.discard(chat_id)
    doomed.append(_set_aside(workspaces_root() / chat_id))
    released.append(chat_id)
  await asyncio.to_thread(_remove, [folder for folder in doomed if folder is not None])
  for chat_id in released:
    await member_agent_storage.release(chat_id)


def _set_aside(folder: Path) -> Path | None:
  """Move a copy out of its chat's way before deleting it, so a run starting
  meanwhile finds none and seeds a fresh one. Called on the event loop, with
  no await since the ``_in_use`` check."""
  target = folder.with_name(f"{_RECLAIMING}{folder.name}-{time.time_ns()}")
  try:
    os.rename(folder, target)
  except OSError:
    return None
  return target


def _remove(folders: list[Path]) -> int:
  return sum(map(agent_folders.try_remove, folders))


async def reclaim_idle(idle_seconds: float, *, only: Collection[str] | None = None) -> int:
  """Remove workspaces no run has used for ``idle_seconds`` (the storage
  guard's reclaim, when the disk runs low), and only those whose last run
  ended with everything published (``_holds_unpublished``; the ``clean``
  marker). What stays private to such a workspace (installed dependencies,
  build output, its clone's own commits) is what a fresh copy rebuilds or
  never shared. ``only``: just these chats' copies. Returns the bytes freed."""
  root = workspaces_root()
  try:
    entries = list(os.scandir(root))
  except FileNotFoundError:
    return 0
  now = time.time()
  doomed: list[Path] = []
  for entry in entries:
    if only is not None and entry.name not in only:
      continue
    if entry.name.startswith(_RECLAIMING):
      doomed.append(Path(entry.path))  # left by an interrupted reclaim
      continue
    if entry.name in _in_use or not entry.is_dir(follow_symlinks=False):
      continue
    if not _proven_clean(Path(entry.path) / "meta"):
      continue  # holds unpublished work, a run never finished cleanly, or judged under an earlier rule
    try:
      used = os.stat(Path(entry.path) / "meta" / "workspace.json").st_mtime
    except OSError:
      used = 0.0
    if now - used < idle_seconds:
      continue
    target = _set_aside(Path(entry.path))
    if target is not None:
      doomed.append(target)
      member_agent_storage.forget(entry.name)
  return await asyncio.to_thread(_remove, doomed) if doomed else 0
