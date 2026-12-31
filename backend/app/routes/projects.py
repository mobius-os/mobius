"""First-class owner Projects: persistence, templates, and confined files."""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import errno
import hashlib
import json
import logging
import mimetypes
import os
import re
import secrets
import shutil
import sqlite3
import time
import unicodedata
import subprocess
import uuid
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timedelta
from functools import partial
from pathlib import Path, PurePosixPath
from typing import Any, Literal
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import func, or_, text
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import Session, defer, object_session
from sqlalchemy.orm.attributes import flag_modified

from app import chat_writer
from app import (
  app_consent, app_contributions, auth, chat_queue, drawer_pins, fs_locks,
  github_auth, models,
  project_builders, project_member_storage, project_mutations, project_names, project_versions, project_writes, schemas,
  project_drawer, project_git, project_history, project_search, providers, questions, settled, workspace_files,
)
from app.broadcast import get_system_broadcast
from app.recovery_notifications import (
  complete_recovery_action,
  publish_recovery_notification,
  recovery_resource_generation,
  validate_recovery_action,
  stage_recovery_notification,
)
from app.chat import (
  _finish_run,
  bump_run_generation,
  is_chat_running,
  mark_chat_deleted,
  recover_chat_generation,
  stop_chat_for,
)
from app.config import get_settings
from app.database import get_db
from app.deps import (
  ProjectPrincipal, get_current_owner, get_current_owner_for_lifecycle_control,
  get_current_owner_for_full_access_control, get_current_owner_for_owner_input,
  get_project_principal, reject_cross_site, require_account_owner_control,
  resolve_project_principal,
)
from app.path_utils import validate_path_within_base
from app.storage_io import (
  BLOCK_BYTES, make_parent_folders, missing_parent_folders, require_existing_parent_folder, require_parent_folders,
  require_same_source,
)
from app.streaming import AnchoredFileResponse
from app.project_activity import append_project_change, project_change_view
from app.project_templates import LINKED_APP_GUIDANCE, linked_app_id
from app.theme import DEFAULT_THEME, shipped_palettes_css, theme_data
from app.project_retention import (
  PROJECT_LIFECYCLE_LOCK,
  RootStillAssembling,
  creation_staging_root,
  place_and_commit_new_root,
  serialize_project_lifecycle,
)
from app.timeutil import now_naive_utc, SOFT_DELETE_TTL


router = APIRouter(prefix="/api/projects", tags=["projects"])
log = logging.getLogger(__name__)

# Tail window returned by the build-log endpoint. The on-disk log is bounded
# separately by project_builders; this caps what a single read returns.
_LOG_TAIL_MAX = 64 * 1024
_PROJECT_SOURCE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_PROJECT_COLOR_RE = re.compile(r"^#[0-9a-fA-F]{6}$")
_GITHUB_REPO_RE = re.compile(
  r"^[A-Za-z0-9](?:[A-Za-z0-9_.-]{0,98}[A-Za-z0-9])?/"
  r"[A-Za-z0-9](?:[A-Za-z0-9_.-]{0,98}[A-Za-z0-9])?$"
)
_PROJECT_ROLES = {"viewer": 0, "editor": 1, "maintainer": 2, "owner": 3}
_PRESENCE_WINDOW = timedelta(seconds=75)
_INVITE_TTL = timedelta(days=7)
_WORK_CLAIM_TTL = timedelta(seconds=75)
_AGENT_WORK_CLAIM_TTL = timedelta(minutes=30)
_IMPORT_MAX_FILES = 500
_IMPORT_MAX_BYTES = 100 * 1024 * 1024
_IMPORT_RESERVED_PARTS = {
  ".git", ".hg", ".svn", "node_modules", "__pycache__", "artifacts",
}



class ProjectCreate(BaseModel):
  model_config = ConfigDict(extra="forbid")

  name: str = Field(default="Untitled project", min_length=1, max_length=256)
  template_id: str = Field(default="blank", min_length=1, max_length=128)
  recovery_request_id: str | None = Field(default=None, min_length=1, max_length=128)

  @field_validator("name")
  @classmethod
  def clean_name(cls, value: str) -> str:
    value = value.strip()
    if not value:
      raise ValueError("name must not be blank")
    return value


class ProjectPatch(BaseModel):
  model_config = ConfigDict(extra="forbid")

  name: str | None = Field(default=None, min_length=1, max_length=256)
  color: str | None = Field(default=None, max_length=7)
  pinned: bool | None = None
  pin_intent_client: str | None = Field(default=None, min_length=1, max_length=64)
  pin_intent_version: int | None = Field(default=None, ge=1)

  @field_validator("name")
  @classmethod
  def clean_name(cls, value: str | None) -> str | None:
    if value is None:
      return None
    value = value.strip()
    if not value:
      raise ValueError("name must not be blank")
    return value

  @field_validator("color")
  @classmethod
  def clean_color(cls, value: str | None) -> str | None:
    if value is None:
      return None
    value = value.strip().lower()
    if not _PROJECT_COLOR_RE.fullmatch(value):
      raise ValueError("color must be a six-digit hex color")
    return value


class GitHubImport(BaseModel):
  model_config = ConfigDict(extra="forbid")

  repository: str = Field(min_length=3, max_length=300)
  name: str | None = Field(default=None, max_length=256)
  recovery_request_id: str | None = Field(default=None, min_length=1, max_length=128)

  @field_validator("repository")
  @classmethod
  def clean_repository(cls, value: str) -> str:
    value = value.strip()
    value = re.sub(r"^https://github\.com/", "", value, flags=re.IGNORECASE)
    value = value.removesuffix(".git").strip("/")
    if not _GITHUB_REPO_RE.fullmatch(value):
      raise ValueError("repository must be owner/name or a GitHub URL")
    return value

  @field_validator("name")
  @classmethod
  def clean_import_name(cls, value: str | None) -> str | None:
    if value is None:
      return None
    value = value.strip()
    if not value:
      raise ValueError("name must not be blank")
    return value


class ProjectImport(BaseModel):
  """Add Project management to existing editable builder source."""

  model_config = ConfigDict(extra="forbid")

  kind: Literal["artifact", "app"]
  source_id: str = Field(min_length=1, max_length=128)
  # For an ``artifact``: the app whose declared creations hold it.
  catalog_app_id: int | None = Field(default=None, ge=1)
  name: str | None = Field(default=None, max_length=256)
  recovery_request_id: str | None = Field(default=None, min_length=1, max_length=128)

  @field_validator("source_id")
  @classmethod
  def clean_source_id(cls, value: str) -> str:
    value = value.strip()
    if not value:
      raise ValueError("source_id must not be blank")
    return value

  @field_validator("name")
  @classmethod
  def clean_project_name(cls, value: str | None) -> str | None:
    if value is None:
      return None
    value = value.strip()
    if not value:
      raise ValueError("name must not be blank")
    return value


class ProjectCommit(BaseModel):
  model_config = ConfigDict(extra="forbid")

  message: str = Field(min_length=1, max_length=500)
  expected_head: str | None = Field(default=None, min_length=1, max_length=64)

  @field_validator("message")
  @classmethod
  def clean_message(cls, value: str) -> str:
    value = value.strip()
    if not value:
      raise ValueError("message must not be blank")
    return value


class ProjectDiscard(BaseModel):
  model_config = ConfigDict(extra="forbid")

  # The changed files to take back to the last commit: the ones the owner
  # was shown. There is no "every change" form, so a file that changed after
  # the list was read is never discarded unseen.
  paths: list[str] = Field(min_length=1, max_length=1000)

  @field_validator("paths")
  @classmethod
  def bound_paths(cls, value: list[str]) -> list[str]:
    if any(not path or len(path) > 2048 for path in value):
      raise ValueError("each path must be 1 to 2048 characters")
    return value


class ProjectRemoteConnect(BaseModel):
  model_config = ConfigDict(extra="forbid")

  repository: str = Field(min_length=3, max_length=200)

  @field_validator("repository")
  @classmethod
  def clean_repository(cls, value: str) -> str:
    value = value.strip()
    value = re.sub(r"^https://github\.com/", "", value, flags=re.IGNORECASE)
    return value.removesuffix(".git").strip("/")


class ProjectRemoteAction(BaseModel):
  model_config = ConfigDict(extra="forbid")

  expected_head: str | None = Field(default=None, min_length=1, max_length=64)


class ProjectRemotePush(ProjectRemoteAction):
  confirmed: bool = False
  # The destination the owner saw in the confirmation (``repository`` and
  # ``push_branch``).
  expected_repository: str | None = Field(default=None, min_length=3, max_length=200)
  expected_push_branch: str | None = Field(default=None, min_length=1, max_length=255)


class ProjectChatCreate(BaseModel):
  model_config = ConfigDict(extra="forbid")

  title: str = Field(default="New chat", min_length=1, max_length=256)
  recovery_request_id: str | None = Field(default=None, min_length=1, max_length=128)
  # A client-minted chat id, as in POST /api/chats: the project opens New
  # chat's tab under it before this request answers, and a repeat of the
  # request returns the same chat.
  id: uuid.UUID | None = None

  @field_validator("title")
  @classmethod
  def clean_title(cls, value: str) -> str:
    value = value.strip()
    if not value:
      raise ValueError("title must not be blank")
    return value


class ProjectAgentMessageCreate(BaseModel):
  model_config = ConfigDict(extra="forbid")

  sender_chat_id: str = Field(min_length=1, max_length=64)
  recipients: list[str] = Field(default_factory=list, max_length=12)
  broadcast: bool = False
  body: str = Field(min_length=1, max_length=4000)

  @field_validator("body")
  @classmethod
  def clean_body(cls, value: str) -> str:
    value = value.strip()
    if not value:
      raise ValueError("body must not be blank")
    return value


class ProjectInviteCreate(BaseModel):
  model_config = ConfigDict(extra="forbid")

  invitee_name: str | None = Field(default=None, max_length=128)

  @field_validator("invitee_name")
  @classmethod
  def clean_invitee_name(cls, value: str | None) -> str | None:
    # A link's label is only a label (``ProjectInvite.kind``), and never reads
    # like a handle.
    return _clean_member_name(value).lstrip("@ ") or None if value is not None else None


class ProjectInviteRedeem(BaseModel):
  model_config = ConfigDict(extra="forbid")

  invite: str = Field(min_length=20, max_length=256)
  # Left out only for a member's own new link, which already says who they are.
  display_name: str | None = Field(default=None, min_length=1, max_length=128)

  @field_validator("display_name")
  @classmethod
  def clean_display_name(cls, value: str | None) -> str | None:
    if value is None:
      return None
    value = _clean_member_name(value)
    if not value:
      raise ValueError("display name must not be blank")
    return value


class ProjectInviteCheck(BaseModel):
  model_config = ConfigDict(extra="forbid")

  invite: str = Field(min_length=20, max_length=256)


# Characters that show nothing though Unicode files them under marks, letters
# or symbols, or has not assigned them, rather than under format characters:
# joiners and fillers (U+034F, Hangul, Khmer), variation selectors (Mongolian
# ones too), the blank Braille pattern, the places kept for more of them
# (U+2065, U+FFF0 to U+FFF8) and the tag block.
_BLANK_CHARACTERS = re.compile(
  "[\u034f\u115f\u1160\u17b4\u17b5\u180b-\u180f\u2065\u2800\u3164\ufe00-\ufe0f\uffa0\ufff0-\ufff8"
  "\U000e0000-\U000e0fff]"
)


def _clean_member_name(value: str) -> str:
  """A name as typed, without the invisible characters that make one name
  look like another (zero-width and direction marks, control characters,
  ``_BLANK_CHARACTERS``), with its spaces collapsed. They go first, so none
  keeps a letter apart from its accent."""
  value = _BLANK_CHARACTERS.sub("", value)
  value = "".join(ch for ch in value if unicodedata.category(ch) not in {"Cc", "Cf"})
  return " ".join(unicodedata.normalize("NFKC", value).split())


def _name_key(value: str | None) -> str:
  """What two names have in common when people would read them as the same:
  the clean name whatever its case, without a handle's @. Names saved before
  names were cleaned are compared by it too, and stay as they are."""
  return unicodedata.normalize("NFKC", _clean_member_name(value or "").casefold()).lstrip("@ ")


# Words that would make a link member's name read as someone else's role:
# "Sam (owner)", "Möbius", "Project agent".
_RESERVED_NAME_WORDS = {"owner", "mobius", "möbius", "admin", "administrator", "system", "assistant", "agent"}


def _member_name_refusal(db: Session, project_id: str, name: str, owner_names: list[str]) -> str | None:
  """Why a link member may not use ``name``, or None. The name is all others
  see of them beside their edits, chats and presence, so it may not pose as
  the owner (known by ``owner_names``), as someone invited by @handle, as
  Möbius, or as another member. The caller holds the database's write lock
  until the member is saved, so two guests never pass with one name."""
  if name.startswith("@"):
    return "Names can’t start with @. That marks people invited by their Möbius handle."
  words = set(re.findall(r"\w+", name.casefold()))
  if words & _RESERVED_NAME_WORDS or name.casefold() in {"you", "collaborator"}:
    return "That name could be mistaken for the project’s owner or for Möbius. Please use your own name."
  key = _name_key(name)
  if key in {_name_key(each) for each in owner_names} - {""}:
    return "That’s the project owner’s name. Please use your own name."
  # People invited by handle are shown as @handle.
  taken = db.query(models.ProjectMember.display_name).filter(
    models.ProjectMember.project_id == project_id,
    models.ProjectMember.revoked_at.is_(None),
  )
  if any(_name_key(row[0]) == key for row in taken):
    return (
      "Someone in this project already uses that name. If that’s you, ask the owner for a new link of your own: "
      "it brings back your place and your chats. Otherwise, please add something to tell you apart."
    )
  return None


OPENED_REVISION_HEADER = "X-Mobius-Opened-Revision"
EDITED_BY_HEADER = "X-Mobius-Edited-By"
TRANSACTION_HEADER = "X-Mobius-Transaction"


class FileWrite(BaseModel):
  model_config = ConfigDict(extra="forbid")

  content: str = Field(max_length=workspace_files.WRITE_MAX)
  # Normal writes must send this field: null means "create only if absent" and
  # a digest means "replace exactly the revision I opened." Owner automation
  # that truly intends to discard a concurrent revision must opt into force.
  expected_revision: str | None = Field(default=None, max_length=64)
  # Optional: the revision this text was typed on, when the writer took in
  # someone's newer save before saving. The server then checks the
  # combination itself (``project_mutations``).
  opened_revision: str | None = Field(default=None, max_length=64)

  @field_validator("expected_revision", "opened_revision")
  @classmethod
  def valid_revision(cls, value: str | None) -> str | None:
    if value is None:
      return None
    revision = workspace_files.parse_revision(value)
    if revision is None:
      raise ValueError("revisions must be SHA-256 digests")
    return revision


class ProjectWorkClaimWrite(BaseModel):
  model_config = ConfigDict(extra="forbid")

  path: str | None = Field(default=None, max_length=2048)
  summary: str = Field(min_length=1, max_length=300)
  chat_id: str | None = Field(default=None, min_length=1, max_length=64)

  @field_validator("path")
  @classmethod
  def clean_path(cls, value: str | None) -> str | None:
    value = value.strip().lstrip("/") if value is not None else None
    return value or None

  @field_validator("summary")
  @classmethod
  def clean_summary(cls, value: str) -> str:
    value = value.strip()
    if not value:
      raise ValueError("summary must not be blank")
    return value


class FolderCreate(BaseModel):
  model_config = ConfigDict(extra="forbid")

  path: str = Field(min_length=1, max_length=2048)


class PathMove(BaseModel):
  model_config = ConfigDict(extra="forbid")

  from_path: str = Field(min_length=1, max_length=2048)
  to_path: str = Field(min_length=1, max_length=2048)
  # False refuses a destination folder that is not there (409
  # ``parent_folder_missing``) instead of creating it.
  create_parents: bool = True
  # A move confirmed after ``parent_folder_missing`` sends back that answer's
  # ``source``: only the same item moves (``SourceChanged`` otherwise).
  expect_source: str | None = Field(default=None, min_length=1, max_length=128)


class ArtifactCreate(BaseModel):
  model_config = ConfigDict(extra="forbid")

  name: str = Field(min_length=1, max_length=256)
  builder: str = Field(min_length=1, max_length=64)
  source: str = Field(min_length=1, max_length=2048)
  # Optional caller-chosen id; otherwise derived from the name. Validated
  # against the slug charset before it is used as a path component.
  id: str | None = Field(default=None, min_length=1, max_length=64)
  # Finder builds may reuse a result, but never for another source or builder.
  reuse_source: bool = False

  @field_validator("name")
  @classmethod
  def clean_name(cls, value: str) -> str:
    value = value.strip()
    if not value:
      raise ValueError("name must not be blank")
    return value


def _project_response(
  project: models.Project, chats: list[models.Chat] | None = None,
) -> dict[str, Any]:
  # The same sharing state the project's chat list reports, so a screen that
  # starts from this response shows a shared chat as shared.
  shared: set[str] = set()
  session = object_session(project)
  if chats and session is not None:
    from app import project_guest_chats
    shared = project_guest_chats.owner_shared_ids(session, (chat.id for chat in chats))
  return {
    "id": project.id,
    "name": project.name,
    "color": project.color,
    "project_type": project.project_type,
    "chat_id": project.chat_id,
    "source_app_id": project.source_app_id,
    "template": project.template_snapshot_json or {},
    "artifacts": _project_artifacts_view(project),
    "created_at": project.created_at,
    "updated_at": project.updated_at,
    "last_opened_at": getattr(project, "last_opened_at", None),
    "pinned_at": getattr(project, "pinned_at", None),
    # Someone else is in it (``project_drawer``), for the owner's own list.
    "shared": bool(getattr(project, "shared", False)),
    "chats": [_project_chat_response(chat, str(chat.id) in shared) for chat in (chats or [])],
    # Its results rebuild by themselves after any saved change
    # (``project_autobuild``). A member's Möbius reaching an older host,
    # which never says so, asks for the builds after each save itself.
    "autobuild": True,
  }


def _project_chat_response(chat: models.Chat, shared: bool = False) -> dict[str, Any]:
  return {
    "id": chat.id,
    "title": chat.title,
    # An owner-chosen name marks a chat kept for later, so a project's New
    # chat never reopens it as a blank.
    "title_locked": bool(chat.title_locked),
    "has_messages": bool(chat.has_messages),
    "provider": chat.provider,
    "created_at": chat.created_at,
    "updated_at": chat.updated_at,
    "activity_at": chat.activity_at,
    "archived_at": chat.archived_at,
    # Shared with the project's members, who read it (project_guest_chats).
    "shared": shared,
  }


def _project_agent_response(db: Session, chat: models.Chat) -> dict[str, Any]:
  run = db.query(models.ChatRun).filter(
    models.ChatRun.chat_id == chat.id,
  ).order_by(models.ChatRun.started_at.desc()).first()
  return {
    **_project_chat_response(chat),
    "run": ({
      "id": run.id,
      "status": run.status,
      "provider": run.provider,
      "goal": run.goal_objective,
      "summary": run.goal_objective,
      "started_at": run.started_at,
      "ended_at": run.ended_at,
    } if run is not None else None),
  }


def _owner_project_chats(db: Session):
  """Live project chats as the owner sees them: a member's chats are theirs
  alone (``project_guest_chats``), so to her they do not exist. Every
  owner-facing project-chat query starts here."""
  from app import project_guest_chats
  return project_guest_chats.exclude(
    db.query(models.Chat).filter(models.Chat.deleted_at.is_(None))
  )


def _live_project_chat_rows(db: Session, project_id: str) -> list[models.Chat]:
  """The owner's own chats of the project, newest activity first."""
  return _owner_project_chats(db).filter(
    models.Chat.project_id == project_id,
  ).order_by(
    models.Chat.activity_at.desc(),
    models.Chat.updated_at.desc(),
    models.Chat.created_at.desc(),
  ).all()


def _live_project(db: Session, project_id: str) -> models.Project:
  project = db.query(models.Project).filter(
    models.Project.id == project_id,
    models.Project.deleted_at.is_(None),
  ).first()
  if project is None:
    raise HTTPException(404, "Project not found.")
  return project


def _project_for(
  db: Session,
  project_id: str,
  principal: ProjectPrincipal,
  minimum_role: str,
) -> models.Project:
  """Load one live Project and enforce its role at the owning boundary."""
  project = _live_project(db, project_id)
  if principal.is_owner:
    return project
  if principal.project_id != project.id:
    # A scoped collaborator must not learn whether another project exists.
    raise HTTPException(404, "Project not found.")
  if _PROJECT_ROLES.get(principal.role, -1) < _PROJECT_ROLES[minimum_role]:
    raise HTTPException(403, f"{minimum_role.capitalize()} access is required.")
  return project


def joined_at(db: Session, principal: ProjectPrincipal) -> datetime | None:
  """When a member joined, or None for the owner. What the project held, and
  what people were doing in it, before that is not theirs to see: it can be
  the very thing that was removed before they were invited. A route that
  shows more than the project as it is now holds what it shows to this."""
  if principal.is_owner:
    return None
  return db.query(models.ProjectMember.joined_at).filter(models.ProjectMember.id == principal.member_id).scalar()


def _invite_hash(secret: str) -> str:
  return hashlib.sha256(secret.encode("utf-8")).hexdigest()


def _presence_actor(principal: ProjectPrincipal) -> str:
  return f"member:{principal.member_id}" if principal.member_id else "owner"


def _is_room_agents_own_claim(request: Request, chat_id: str | None) -> bool:
  """Whether a locked-down project agent (``project_agent_access``) makes this
  request. Its key carries the owner's authority, so it may claim only as its
  own chat: never as a person or as another agent."""
  key = getattr(request.state, "agent_key", None)
  if key is None:
    return False
  if chat_id != key.chat:
    raise HTTPException(403, "An agent can claim work only for its own chat: send your CHAT_ID as chat_id.")
  return True


def _claim_view(row: models.ProjectWorkClaim) -> dict[str, Any]:
  return {
    "id": row.id,
    "actor_key": row.actor_key,
    "actor_kind": row.actor_kind,
    "display_name": row.display_name,
    "chat_id": row.chat_id,
    "path": row.path,
    "summary": row.summary,
    "updated_at": row.updated_at.isoformat() if row.updated_at else None,
    "expires_at": row.expires_at.isoformat() if row.expires_at else None,
  }


def _change_view(row: models.ProjectChange) -> dict[str, Any]:
  return project_change_view(row)


def _change_actor(principal: ProjectPrincipal) -> tuple[str, str]:
  return (
    _presence_actor(principal),
    principal.display_name or principal.owner.username or "Collaborator",
  )


def _record_project_change(
  db: Session,
  project: models.Project,
  principal: ProjectPrincipal,
  *,
  kind: str,
  path: str | None,
  prior_path: str | None = None,
  revision: str | None = None,
) -> models.ProjectChange:
  actor_key, display_name = _change_actor(principal)
  return append_project_change(
    db,
    project_id=project.id,
    kind=kind,
    path=path,
    prior_path=prior_path,
    revision=revision,
    actor_key=actor_key,
    display_name=display_name,
  )


def _publish_project_change(project_id: str, row: models.ProjectChange) -> None:
  get_system_broadcast().publish({
    "type": "project_file_changed",
    "projectId": str(project_id),
    "change": _change_view(row),
  })


_OWNER_LABEL_TTL = 600.0
_owner_labels: dict[int, tuple[float, str]] = {}


async def _owner_label(db: Session, owner: models.Owner) -> str:
  """How the owner appears to people in a project: their Möbius @handle when
  they have one, else the local username. Remembered for a few minutes,
  because the handle comes from the Möbius account service and People
  refreshes every few seconds."""
  cached = _owner_labels.get(owner.id)
  if cached and cached[0] > time.monotonic():
    return cached[1]
  return await _look_up_owner_label(db, owner)


async def _look_up_owner_label(db: Session, owner: models.Owner) -> str:
  """``_owner_label`` as the account service says it is now."""
  cached = _owner_labels.get(owner.id)
  try:
    from app.routes.identity import owner_handle
    handle = await owner_handle(db, owner)
    label = f"@{handle}" if handle else (owner.username or "Owner")
  except Exception:
    # The account service cannot be reached: the last answer it gave stands.
    handle = None
    label = cached[1] if cached else (owner.username or "Owner")
  _owner_labels[owner.id] = (time.monotonic() + (_OWNER_LABEL_TTL if handle else 60.0), label)
  return label


# How long someone joining waits for the owner's handle to be looked up.
_OWNER_LABEL_WAIT = 5.0


def _owner_names(owner_id: int) -> list[str]:
  """What the owner goes by in a project, for checking that a joining guest
  uses neither: their username and their @handle, looked up now because the
  one People remembers may be from before a rename. When the account service cannot say, the last handle it gave counts, and
  with none known since Möbius started only the username does: an outage there
  never keeps people out of a project. From a synchronous route, before it
  takes the write lock."""
  from anyio import from_thread
  from app.database import SessionLocal

  async def look_up() -> list[str]:
    with SessionLocal() as db:
      owner = db.get(models.Owner, owner_id)
      username = owner.username or ""
      try:
        label = await asyncio.wait_for(_look_up_owner_label(db, owner), _OWNER_LABEL_WAIT)
      except TimeoutError:
        label = (_owner_labels.get(owner_id) or (0.0, ""))[1]
      return [username, label]

  return from_thread.run(look_up)


def _project_collaboration_view(
  db: Session, project: models.Project, principal: ProjectPrincipal, owner_label: str | None = None,
) -> dict[str, Any]:
  now = now_naive_utc()
  online_since = now - _PRESENCE_WINDOW
  active_presence = {
    row.actor_key: row.last_seen_at
    for row in db.query(models.ProjectPresence).filter(
      models.ProjectPresence.project_id == project.id,
      models.ProjectPresence.last_seen_at >= online_since,
    ).all()
  }
  members = [{
    "id": "owner",
    "display_name": owner_label or principal.owner.username,
    "role": "owner",
    "joined_at": project.created_at,
    "online": "owner" in active_presence,
    "you": principal.is_owner,
  }]
  for member in db.query(models.ProjectMember).filter(
    models.ProjectMember.project_id == project.id,
    models.ProjectMember.revoked_at.is_(None),
  ).order_by(models.ProjectMember.joined_at.asc()).all():
    members.append({
      "id": member.id,
      "display_name": member.display_name,
      "role": member.role,
      "joined_at": member.joined_at,
      "by_link": _joined_by_link(member),
      "online": f"member:{member.id}" in active_presence,
      "you": member.id == principal.member_id,
    })
  payload: dict[str, Any] = {
    "role": principal.role,
    "member_id": principal.member_id,
    "members": members,
  }
  if principal.is_owner:
    from app import project_agent_access
    # Shared now, or since the owner last trusted it: see ``trust``.
    payload["confined"] = project_agent_access.is_confined(db, project)
    payload["invites"] = [{
      "id": invite.id,
      "invitee_name": invite.invitee_name,
      # Whose new link it is, for someone already in the project.
      "member_id": invite.accepted_member_id if invite.kind == "link" else None,
      "role": invite.role,
      "created_at": invite.created_at,
      "expires_at": invite.expires_at,
    } for invite in db.query(models.ProjectInvite).filter(
      models.ProjectInvite.project_id == project.id,
      models.ProjectInvite.revoked_at.is_(None),
      models.ProjectInvite.consumed_at.is_(None),
      models.ProjectInvite.expires_at > now,
    ).order_by(models.ProjectInvite.created_at.desc()).all()]
  return payload


def _project_root(project: models.Project) -> Path:
  data_root = Path(get_settings().data_dir).resolve()
  stored = Path(project.root_path)
  # Absolute values are accepted only as a rolling-upgrade compatibility path;
  # all new rows store a logical locator so moving the data volume preserves it.
  root = (stored if stored.is_absolute() else data_root / stored).resolve()
  try:
    root.relative_to(data_root)
  except ValueError as exc:
    raise HTTPException(500, "Project root is outside the data directory.") from exc
  return root


def _resolve_project_path(project: models.Project, path: str) -> tuple[Path, Path]:
  root = _project_root(project)
  try:
    target = workspace_files.resolve_path(
      root, path, hidden_dirs=workspace_files.GIT_METADATA_NAMES,
    )
  except workspace_files.InvalidWorkspacePath as exc:
    raise HTTPException(400, "Invalid project path.") from exc
  except workspace_files.UnavailableWorkspacePath as exc:
    raise HTTPException(403, "Path is not available in Projects.")
  return root, target



def _require_file_path(path: str) -> None:
  """A file's path names a file: one ending in / would make a file of what
  reads as a folder."""
  if path.endswith("/"):
    raise HTTPException(400, "A file name can’t end with /. To make a folder, use New folder.")


def _require_save_precondition(
  principal: ProjectPrincipal, force: bool, named_revision: bool, path: str,
) -> None:
  """A save is either a revision check or an owner force save — never both,
  never neither."""
  if force and not principal.is_owner:
    raise HTTPException(403, "Only the project owner can force a file save.")
  if force and named_revision:
    raise HTTPException(400, "Choose a revision check or an owner force save, not both.")
  if not force and not named_revision:
    raise workspace_files.revision_required(path)


# It promises nothing about what the files now hold: putting back what a
# failed write had written can itself need room (``project_writes._put_back``).
DISK_FULL = "This Möbius is out of disk space, so this could not be saved. Once some space is free, try again."


def is_disk_full(error: BaseException | None) -> bool:
  """Whether the data volume refused a write for room: its files, or the
  database."""
  if isinstance(error, OSError):
    return error.errno in (errno.ENOSPC, errno.EDQUOT)
  if isinstance(error, OperationalError):
    return getattr(error.orig, "sqlite_errorcode", None) == sqlite3.SQLITE_FULL
  return False


@contextlib.contextmanager
def _storage_refusals():
  """A write refused for room says why: a member's write past the room
  members are given (413, ``project_member_storage.StorageRefused``), or any write
  the full data volume refused, its files or the database (507), rather than
  an opaque server error."""
  try:
    yield
  except project_member_storage.StorageRefused as exc:
    raise HTTPException(413, {"code": exc.code, "message": exc.message}) from None
  except (OSError, OperationalError) as exc:
    if not is_disk_full(exc):
      raise
    raise HTTPException(507, {"code": "disk_full", "message": DISK_FULL}) from None


async def _folder_room(root: Path, actor: str, new: int) -> int:
  """The bytes ``new`` folders take, once ``actor`` may make them (413
  otherwise, ``project_member_storage.require_folder_room``)."""
  with _storage_refusals():
    await asyncio.to_thread(  # unsettled: read-only
      project_member_storage.require_folder_room, root, actor, new,
    )
  return new * BLOCK_BYTES


async def _save_project_file(
  db: Session,
  project: models.Project,
  principal: ProjectPrincipal,
  root: Path,
  target: Path,
  content: bytes,
  expected_revision: str | None,
  *,
  force: bool,
  opened_revision: str | None = None,
  author: str | None = None,
  txn_id: str | None = None,
) -> dict:
  """Save one file through the project's write path (``project_mutations``):
  checked against the revision the editor replaces (unless the owner forces
  it), the replaced version kept, and the change recorded. A save sent again
  under its own ``txn_id`` after it landed changes nothing: it is answered
  with what the file holds now."""
  path = target.relative_to(root).as_posix()
  actor, by = _change_actor(principal)
  async with fs_locks.source_dir_lock(str(root)):
    if txn_id and not force and target.is_file() and await asyncio.to_thread(  # unsettled: read-only (the change log)
      project_mutations.already_landed, project_id=str(project.id), path=path, actor_key=actor, txn_id=txn_id,
      base_revision=expected_revision, revision=project_versions.revision_of(content),
    ):
      now = target.read_bytes()
      return _saved(path, project_versions.revision_of(now), now if now != content else None)
    change = project_mutations.Change(
      path=path, content=content,
      base_revision=workspace_files.file_revision(target) if force else expected_revision,
      opened_revision=opened_revision,
      expected_revision=expected_revision, check_expected=not force,
    )
    try:
      with _storage_refusals():
        _txn, [outcome] = await settled.run_settled(
          project_mutations.apply_changes, project_id=str(project.id), root=root, changes=[change],
          actor_key=actor, display_name=author or by, txn_id=txn_id, check_names=True,
        )
    except project_mutations.ExpectedRevisionChanged as exc:
      raise HTTPException(status_code=409, detail={
        "code": "file_revision_conflict",
        "message": "This file changed elsewhere. Your draft was not overwritten.",
        "path": path, "expected_revision": exc.expected, "current_revision": exc.current,
        # Where the file is now, when it was renamed since it was opened.
        **({"current_path": exc.moved_to} if exc.moved_to else {}),
      }) from None
    except project_mutations.BaseMissing:
      raise HTTPException(status_code=409, detail={
        "code": "opened_revision_unavailable",
        "message": "Send the version this text was typed on, then save again.",
        "path": path, "opened_revision": opened_revision,
      }) from None
  if outcome.result == project_mutations.REFUSED:
    raise HTTPException(413, workspace_files.WRITE_TOO_LARGE)
  if outcome.result == project_mutations.BLOCKED:
    # A file where one of its folders goes keeps every route's answer
    # (400 ``parent_is_file``); a folder where the file goes is a conflict.
    require_parent_folders(target)
    raise HTTPException(status_code=409, detail={
      "code": "path_blocked", "path": path,
      "message": "A folder is where this file goes. Nothing was changed.",
    })
  if outcome.result == project_mutations.NO_ROOM:
    raise _no_room_for_backup(path)
  _publish_landed(db, project.id, [outcome])
  return _saved(outcome.path, outcome.revision, outcome.content)


def _saved(path: str, revision: str | None, content: bytes | None) -> dict:
  """A save's answer. ``content``: what the file holds now, when that is not
  what was sent (combined with edits the save had not seen, or changed again
  since a save now sent twice). ``not_text``: it holds something no text
  editor can go on from."""
  saved = {"ok": True, "path": path, "revision": revision}
  if content is not None:
    try:
      saved["content"] = content.decode("utf-8")
    except UnicodeDecodeError:
      saved["not_text"] = True
  return saved


def _no_room_for_backup(path: str) -> HTTPException:
  return HTTPException(status_code=409, detail={
    "code": "no_room_for_backup", "path": path,
    "message": "This large file is kept as a backup before it is replaced or removed, and there is not "
               "enough free space for that. Nothing was changed.",
  })


def _publish_landed(
  db: Session, project_id: str, outcomes: list[project_mutations.Outcome],
) -> None:
  """Tell open shells about every change row a changeset recorded."""
  _publish_change_rows(db, project_id, [
    change_id for outcome in outcomes
    for change_id in (outcome.move_change_id, outcome.change_id) if change_id is not None
  ])


def _publish_change_rows(db: Session, project_id: str, ids: list[int]) -> None:
  if not ids:
    return
  rows = db.query(models.ProjectChange).filter(
    models.ProjectChange.id.in_(ids),
  ).order_by(models.ProjectChange.id)
  for row in rows:
    _publish_project_change(project_id, row)


def _artifacts_root(root: Path) -> Path:
  """The reserved build-output area under a project root.

  Never resolved: a symlinked ``artifacts`` must not move the containment base
  along with the paths checked against it.
  """
  return root.resolve() / "artifacts"


def _within_artifacts(root: Path, path: Path) -> bool:
  """Whether a resolved path is the reserved artifacts area or inside it."""
  return path.resolve().is_relative_to(_artifacts_root(root))


def _refuse_artifact_symlink(root: Path, artifact_id: str, *parts: str) -> None:
  if project_builders.artifact_path_has_symlink(root, artifact_id, *parts):
    raise HTTPException(409, "Symbolic links are not available in the artifacts area.")


def _artifact_view(
  project: models.Project, root: Path, entry: dict[str, Any],
  source_fingerprint: str | None = None, *, source_scanned: bool = False,
) -> dict[str, Any]:
  """Owner-facing artifact row: registry fields plus reconciled/derived state.

  Lenient by construction — a hand-edited entry with a missing source or an
  unknown builder surfaces ``source_missing`` / a null builder rather than
  raising. ``status`` is reconciled against the live task registry so a stale
  ``building`` reads as ``error`` and a queued build reads as ``building``.
  """
  artifact_id = entry.get("id")
  builder = entry.get("builder")
  source = entry.get("source")
  artifact_type = project_builders.resolve_artifact_type(project, str(builder))
  output_rel = entry.get("output_rel")
  if not isinstance(output_rel, str):
    output_rel = ""
  log_rel = entry.get("log_rel")
  if not isinstance(log_rel, str):
    log_rel = ""
  source_exists = False
  if isinstance(source, str) and source:
    try:
      _source_root, source_path = _resolve_project_path(project, source)
      source_exists = source_path.is_file()
    except HTTPException:
      source_exists = False
  has_output = False
  try:
    output_path = (root / output_rel.lstrip("/")).resolve()
    if _within_artifacts(root, output_path) and output_path.is_file():
      has_output = True
  except (OSError, ValueError):
    has_output = False
  status = project_builders.effective_status(project.id, entry)
  built = has_output and status == "ok"
  # Only the per-project results listing fingerprints the tree; project
  # lists leave out_of_date false rather than walk every project.
  out_of_date = built and project_builders.is_out_of_date(entry, source_fingerprint)
  return {
    "id": artifact_id,
    "name": entry.get("name") or artifact_id,
    "builder": builder if artifact_type is not None else None,
    "type_name": entry.get("type_name"),
    "preview": entry.get("preview"),
    "source": source,
    "output_rel": output_rel,
    "log_rel": log_rel,
    "status": status,
    "updated_at": entry.get("updated_at"),
    "last_opened_at": getattr(project, "artifact_last_opened_at", {}).get(str(artifact_id)),
    "duration_ms": entry.get("duration_ms"),
    "has_output": has_output,
    "source_missing": not source_exists,
    "out_of_date": out_of_date,
    # Built, but whether it is current cannot be told: its build or this
    # scan could not fingerprint the whole tree. Rebuilding settles it.
    "freshness_unknown": bool(
      built and not out_of_date
      and project_builders.freshness_unknown(
        entry, source_fingerprint, scanned=source_scanned,
      )
    ),
  }


def _project_artifacts_view(project: models.Project) -> list[dict[str, Any]]:
  """Artifact rows for a project payload; never raises into the response."""
  try:
    root = _project_root(project)
  except HTTPException:
    return []
  return [
    _artifact_view(project, root, entry)
    for entry in project_builders.read_artifacts(project)
  ]


def _declared_previews_to_artifacts(
  snapshot: dict, root: Path,
) -> list[dict[str, Any]]:
  """Register only preview sources and builders declared by the template."""
  artifacts: list[dict[str, Any]] = []
  seen: set[str] = set()
  for preview in snapshot.get("previews") or []:
    if not isinstance(preview, dict):
      continue
    source = preview.get("source")
    builder = preview.get("builder")
    if not isinstance(source, str) or not source:
      continue
    if not isinstance(builder, str) or not builder:
      continue
    artifact_type = next((
      value for value in project_builders.template_artifact_types(snapshot)
      if value["id"] == builder
    ), None)
    if builder == "app":
      artifact_type = dict(project_builders.BUILTIN_ARTIFACT_TYPES["app"])
    if artifact_type is None:
      continue
    if not (root / source).is_file():
      continue
    artifact_id = project_builders.slug_artifact_id(
      str(preview.get("id") or preview.get("name") or builder),
    )
    if not project_builders.ARTIFACT_ID_RE.match(artifact_id) or artifact_id in seen:
      continue
    seen.add(artifact_id)
    artifacts.append(project_builders.new_artifact_entry(
      artifact_id,
      str(preview.get("name") or artifact_id),
      builder,
      source,
      artifact_type,
    ))
  return artifacts


def _resolve_output_principal(
  request: Request,
  db: Session = Depends(get_db),
) -> ProjectPrincipal:
  """Header-only auth for a confined artifact-output GET.

  The shell always fetches artifact output through the owner's Bearer header:
  pdfjs for a latex document, and for a website the shell fetches the built
  files and inlines them into a sandboxed ``srcDoc``. The owner token is never
  carried on the URL, so a sandboxed artifact's JS cannot read it from
  ``window.location``. App-scoped tokens are rejected (owner-only).
  """
  authorization = request.headers.get("Authorization", "")
  scheme, _, header_token = authorization.partition(" ")
  if scheme.lower() != "bearer" or not header_token:
    raise HTTPException(401, "Not authenticated.")
  return resolve_project_principal(header_token, db)


def _template_key(template: dict, app: models.App | None) -> str:
  if app is None:
    return str(template.get("id") or "blank")
  return f"{app.slug}:{template.get('id')}"


def _safe_template(template: dict, app: models.App | None = None) -> dict:
  return {
    "key": _template_key(template, app),
    "id": str(template.get("id") or "blank"),
    "kind": str(template.get("kind") or ("blank" if app is None else "")),
    "name": str(template.get("name") or "Blank project"),
    "description": str(template.get("description") or ""),
    "guidance": str(template.get("guidance") or ""),
    "skills": [str(value) for value in template.get("skills") or []],
    "dependencies": [str(value) for value in template.get("dependencies") or []],
    "previews": [
      {
        "id": str(value.get("id") or "preview"),
        "name": str(value.get("name") or "Preview"),
        "source": str(value.get("source") or ""),
        "builder": str(value.get("builder") or ""),
      }
      for value in template.get("previews") or []
      if isinstance(value, dict)
    ],
    "actions": [
      {
        "id": str(value.get("id") or "action"),
        "name": str(value.get("name") or "Run"),
        "prompt": str(value.get("prompt") or ""),
      }
      for value in template.get("actions") or []
      if isinstance(value, dict)
    ],
    "artifact_types": [
      {
        "id": str(value.get("id") or "artifact"),
        "name": str(value.get("name") or "Artifact"),
        "extensions": [
          str(extension) for extension in value.get("extensions") or []
        ],
        "preview": str(value.get("preview") or ""),
        "script": str(value.get("script") or ""),
        "output": str(value.get("output") or ""),
      }
      for value in template.get("artifact_types") or []
      if isinstance(value, dict)
    ],
    "files": dict(template.get("files") or {}),
    "source_app_id": app.id if app is not None else None,
    "source_app_name": app.name if app is not None else None,
    "source_app_version": app.version if app is not None else None,
  }


def _templates(db: Session) -> list[tuple[dict, models.App | None]]:
  from app.project_templates import CORE_TEMPLATES
  rows: list[tuple[dict, models.App | None]] = [(template, None) for template in CORE_TEMPLATES]
  apps = db.query(models.App).options(
    defer(models.App.jsx_source),
    defer(models.App.icon_png),
    defer(models.App.icon_override_png),
  ).filter(
    models.App.deleted_at.is_(None),
    models.App.project_templates_json.isnot(None),
  ).order_by(models.App.name, models.App.id).all()
  for app in apps:
    if app_consent.dormant(app):
      # Its project types run builder scripts, so they wait for the owner's
      # answer at first open like the rest of the app's access.
      continue
    for template in app.project_templates_json or []:
      if isinstance(template, dict):
        rows.append((template, app))
  return rows


def _template_by_id(db: Session, template_id: str) -> tuple[dict, models.App | None]:
  matches = [row for row in _templates(db) if _template_key(*row) == template_id]
  if not matches or matches[0][0].get("retired"):
    raise HTTPException(422, "That project type is not available for new projects.")
  return matches[0]


def _installed_template(
  db: Session, template_id: str,
) -> tuple[dict, models.App | None] | None:
  return next(
    (row for row in _templates(db) if _template_key(*row) == template_id),
    None,
  )


def _creation_apps(db: Session, app_id: int | None = None) -> list[tuple[models.App, dict[str, Any]]]:
  """Live apps whose creations declaration names a folder of editable sources."""
  query = db.query(models.App).options(
    defer(models.App.jsx_source),
    defer(models.App.icon_png),
    defer(models.App.icon_override_png),
  ).filter(models.App.deleted_at.is_(None))
  if app_id is not None:
    query = query.filter(models.App.id == app_id)
  found = []
  for app in query.order_by(models.App.id).all():
    creations = app_contributions.active(app)["creations"]
    if isinstance(creations, dict) and creations.get("sources"):
      found.append((app, creations))
  return found


def _creation_storage_root(app: models.App) -> Path:
  root = Path(get_settings().data_dir) / "apps" / str(app.id)
  if not root.is_dir() or root.is_symlink():
    raise HTTPException(409, "The app's storage is unavailable.")
  return root.resolve()


def _read_artifact_records(
  db: Session, app_id: int | None = None,
) -> list[tuple[models.App, dict[str, Any], Path, dict[str, Any]]]:
  """Creation records that can name builder source, newest first.

  Each app's records come only from its own storage, from the folder its
  accepted declaration names; a record is the app's data, never trusted.
  """
  rows: list[tuple[models.App, dict[str, Any], Path, dict[str, Any]]] = []
  for app, creations in _creation_apps(db, app_id):
    try:
      root = _creation_storage_root(app)
    except HTTPException:
      # One app's missing storage must not hide other usable work.
      continue
    catalog = root / creations["records"]
    if not catalog.is_dir() or catalog.is_symlink():
      continue
    for path in sorted(catalog.glob("*.json")):
      if path.is_symlink() or not path.is_file():
        continue
      try:
        if path.stat().st_size > 1024 * 1024:
          continue
        record = json.loads(path.read_text(encoding="utf-8"))
      except (OSError, UnicodeError, json.JSONDecodeError):
        continue
      if not isinstance(record, dict):
        continue
      artifact_id = str(record.get("id") or "")
      version = record.get("current_version")
      if (
        artifact_id != path.stem
        or not _PROJECT_SOURCE_ID_RE.fullmatch(artifact_id)
        or isinstance(version, bool)
        or not isinstance(version, int)
        or version < 1
      ):
        continue
      rows.append((app, creations, root, record))
  rows.sort(
    key=lambda item: str(item[3].get("updated_at") or item[3].get("created_at") or ""),
    reverse=True,
  )
  return rows


def _artifact_import_source(
  db: Session, app_id: int, artifact_id: str,
) -> tuple[models.App, dict[str, Any], Path, dict[str, Any]]:
  for row in _read_artifact_records(db, app_id):
    if row[3].get("id") == artifact_id:
      return row
  raise HTTPException(404, "Artifact not found.")


def _artifact_source_root(storage_root: Path, creations: dict[str, Any], artifact_id: str) -> Path | None:
  """The item's source folder, or None when links lead out of this app's storage or nowhere."""
  locator = storage_root / creations["sources"] / artifact_id
  try:
    root = locator.resolve()
  except (OSError, RuntimeError):  # a link that loops
    return None
  return None if locator.is_symlink() or not root.is_relative_to(storage_root) else root


def _linked_artifact_source(
  db: Session, storage_root: Path, creations: dict[str, Any], record: dict[str, Any],
) -> tuple[Path, dict, models.App | None]:
  """Resolve declared builder source in place; a rendered item is not provenance."""
  metadata = record.get("project_import")
  template_id = metadata.get("template_id") if isinstance(metadata, dict) else None
  if not isinstance(template_id, str) or not template_id:
    raise HTTPException(409, "This work has no identifiable builder source.")
  template_row = _installed_template(db, template_id)
  if template_row is None:
    raise HTTPException(409, "Install this work's builder before adding it to Projects.")
  root = _artifact_source_root(storage_root, creations, str(record["id"]))
  if root is None or not root.is_dir():
    raise HTTPException(409, "This work's editable source is unavailable.")
  files = metadata.get("files")
  if not isinstance(files, list) or not files:
    raise HTTPException(409, "This work has no declared editable source files.")
  if len(files) > _IMPORT_MAX_FILES:
    raise HTTPException(413, "This work declares too many source files.")
  total = 0
  for item in files:
    if not isinstance(item, dict):
      raise HTTPException(422, "Builder source metadata is invalid.")
    destination = str(item.get("path") or "")
    try:
      source = workspace_files.resolve_path(storage_root, str(item.get("storage_path") or ""))
      target = workspace_files.resolve_path(root, destination)
    except (workspace_files.InvalidWorkspacePath, workspace_files.UnavailableWorkspacePath) as exc:
      raise HTTPException(422, "Builder source metadata is invalid.") from exc
    if (source != target or not source.is_file()
        or any(part in _IMPORT_RESERVED_PARTS for part in Path(destination).parts)):
      raise HTTPException(409, "Builder sources must use the same paths in their existing source folder.")
    total += source.stat().st_size
    if total > _IMPORT_MAX_BYTES:
      raise HTTPException(413, "Builder sources are too large.")
  template, app = template_row
  return root, _safe_template(template, app), app


def _source_project(db: Session, kind: str, source_id: str) -> models.Project | None:
  """Return the Project that currently manages this source in place."""
  for project in db.query(models.Project).all():
    imported = (project.template_snapshot_json or {}).get("imported_from") or {}
    if (
      imported.get("management") == "linked"
      and imported.get("kind") == kind
      and str(imported.get("id")) == source_id
    ):
      return project
  return None


def _declared_source_project(db: Session, app: models.App) -> models.Project | None:
  """The live Project an app's manifest names as its editable source.

  A builder that generates an installed app from other source (Game Studio
  publishing a game) writes ``"source_project": "<project id>"`` into the app's
  mobius.json. Its folder is generated output that the next publish replaces,
  so the Project that owns the real source is where the work belongs. An id
  that names no live Project here (another instance, a deleted Project) is
  ignored and the app imports as ordinary app source.
  """
  locator = Path(app.source_dir) / "mobius.json"
  if locator.is_symlink() or not locator.is_file():
    return None
  try:
    manifest = json.loads(locator.read_text(encoding="utf-8"))
  except (OSError, UnicodeError, json.JSONDecodeError):
    return None
  project_id = manifest.get("source_project") if isinstance(manifest, dict) else None
  if not isinstance(project_id, str) or not project_id:
    return None
  project = db.get(models.Project, project_id)
  return project if project is not None and project.deleted_at is None else None


def _project_at_root(db: Session, root: Path) -> models.Project | None:
  return next((p for p in db.query(models.Project).all() if _project_root(p) == root), None)


def _app_import_files(app: models.App) -> list[tuple[Path, Path]]:
  source_locator = Path(app.source_dir)
  if source_locator.is_symlink():
    raise HTTPException(409, "App source is unavailable.")
  source_root = source_locator.resolve()
  if not source_root.is_dir():
    raise HTTPException(409, "App source is unavailable.")
  manifest_path = source_root / "mobius.json"
  candidates: set[str] = set()
  manifest: dict[str, Any] = {}
  if manifest_path.is_file() and not manifest_path.is_symlink():
    try:
      manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
      raise HTTPException(409, "The app manifest could not be read.") from exc
    candidates.add("mobius.json")
    for key in ("entry", "icon"):
      if isinstance(manifest.get(key), str):
        candidates.add(manifest[key])
    for value in manifest.get("source_files") or []:
      if isinstance(value, str):
        candidates.add(value)
    static_assets = manifest.get("static_assets") or {}
    values = (
      static_assets.values() if isinstance(static_assets, dict)
      else static_assets if isinstance(static_assets, list)
      else []
    )
    for value in values:
      if isinstance(value, str):
        candidates.add(value)
  else:
    for path in source_root.rglob("*"):
      if not path.is_file() or path.is_symlink():
        continue
      rel = path.relative_to(source_root)
      if any(part in _IMPORT_RESERVED_PARTS for part in rel.parts):
        continue
      candidates.add(rel.as_posix())
  for optional in ("README.md", "package.json", "package-lock.json"):
    if (source_root / optional).is_file():
      candidates.add(optional)

  if len(candidates) > _IMPORT_MAX_FILES:
    raise HTTPException(413, "This app has too many source files to import.")
  total = 0
  files: list[tuple[Path, Path]] = []
  for relative in sorted(candidates):
    try:
      source = validate_path_within_base(relative, source_root)
    except ValueError as exc:
      raise HTTPException(409, "The app manifest references an invalid source path.") from exc
    rel = Path(relative)
    if (
      any(part in _IMPORT_RESERVED_PARTS for part in rel.parts)
      or not source.is_file()
      or source.is_symlink()
    ):
      continue
    total += source.stat().st_size
    if total > _IMPORT_MAX_BYTES:
      raise HTTPException(413, "This app source is too large to import.")
    files.append((source, rel))
  if not any(target.name in ("index.jsx", "index.tsx") for _, target in files):
    raise HTTPException(409, "This app has no editable mini-app entry file.")
  return files


def _generic_app_template() -> dict[str, Any]:
  from app.project_templates import CORE_TEMPLATES
  snapshot = _safe_template(next(t for t in CORE_TEMPLATES if t["id"] == "app"))
  snapshot["files"] = {}
  return snapshot


def _new_chat(
  db: Session, *, chat_id: str, title: str, owner: models.Owner,
  project_id: str | None = None,
) -> models.Chat:
  # Provider follows the last-selected model (the single source of truth),
  # from the same single settings read as owner chat creation.
  provider, agent_settings = providers.snapshot_owner_chat_choice(
    get_settings().data_dir, owner.provider if owner else None,
  )
  return chat_writer.create_chat(
    id=chat_id,
    title=title,
    messages=[],
    provider=provider,
    agent_settings_json=agent_settings,
    auto_resume_on_limit=bool(owner.auto_resume_on_limit_default),
    # Restart continuation is an always-on platform invariant. The retired
    # owner toggle must not leak back in through project-created chats.
    auto_resume_on_restart=True,
    project_id=project_id,
  )


def _copy_template_files(root: Path, template: dict, app: models.App | None) -> None:
  files = template.get("files") or {}
  if not files:
    return
  from app.project_templates import TEMPLATE_ROOT
  app_root = Path(app.source_dir).resolve() if app is not None else TEMPLATE_ROOT.resolve()
  for destination, source in files.items():
    source_path = validate_path_within_base(source, app_root)
    if not source_path.is_file() or source_path.is_symlink():
      raise HTTPException(409, f"Project template file is unavailable: {source}")
    target = validate_path_within_base(destination, root)
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(source_path, target)


@router.get("/templates")
def list_project_templates(
  _: models.Owner = Depends(get_current_owner),
  db: Session = Depends(get_db),
):
  return [_safe_template(template, app) for template, app in _templates(db) if not template.get("retired")]


@router.get("")
def list_projects(
  _: models.Owner = Depends(get_current_owner),
  db: Session = Depends(get_db),
):
  rows = db.query(models.Project).filter(
    models.Project.deleted_at.is_(None),
  ).order_by(models.Project.updated_at.desc(), models.Project.created_at.desc()).all()
  project_ids = [row.id for row in rows]
  chats_by_project: dict[str, list[models.Chat]] = {
    project_id: [] for project_id in project_ids
  }
  if project_ids:
    chat_rows = _owner_project_chats(db).filter(
      models.Chat.project_id.in_(project_ids),
    ).order_by(
      models.Chat.activity_at.desc(),
      models.Chat.updated_at.desc(),
      models.Chat.created_at.desc(),
    ).all()
    for chat in chat_rows:
      chats_by_project.setdefault(str(chat.project_id), []).append(chat)
  project_drawer.annotate_projects(db, rows)
  return [
    _project_response(row, chats_by_project.get(str(row.id), [])) for row in rows
  ]


@router.post("", dependencies=[Depends(reject_cross_site)])
def create_project(
  body: ProjectCreate,
  _: models.Owner = Depends(get_current_owner),
  db: Session = Depends(get_db),
):
  with PROJECT_LIFECYCLE_LOCK:
    template, app = _template_by_id(db, body.template_id)
    if body.recovery_request_id:
      project_id = str(uuid.uuid5(
        uuid.NAMESPACE_URL, f"mobius:project:{body.recovery_request_id}",
      ))
      existing = db.query(models.Project).filter(models.Project.id == project_id).first()
      if existing is not None:
        if existing.deleted_at is not None:
          raise HTTPException(409, "Project was deleted.")
        return _project_response(existing)
    else:
      project_id = str(uuid.uuid4())

    root_locator = Path("projects") / project_id
    root = (Path(get_settings().data_dir) / root_locator).resolve()
    if root.exists():
      raise HTTPException(409, "Project root already exists.")
    with creation_staging_root(root) as staging:
      try:
        _copy_template_files(staging, template, app)
        snapshot = _safe_template(template, app)
        # Declared previews become buildable artifacts up front, so the file
        # grid, artifact list, and build button share one explicit registry.
        artifacts = _declared_previews_to_artifacts(snapshot, staging)
        project = models.Project(
          id=project_id,
          name=body.name,
          project_type=_template_key(template, app),
          root_path=root_locator.as_posix(),
          chat_id=None,
          source_app_id=app.id if app is not None else None,
          template_snapshot_json=snapshot,
          artifacts_json=artifacts or None,
        )
        db.add(project)
        place_and_commit_new_root(db, staging, root)
      except Exception:
        db.rollback()
        raise
  db.refresh(project)
  return _project_response(project)


@router.post("/import-github", dependencies=[Depends(reject_cross_site)])
def import_github_project(
  body: GitHubImport,
  _: models.Owner = Depends(get_current_owner),
  db: Session = Depends(get_db),
):
  """Clone one GitHub repository into a new project-owned workspace."""
  token = github_auth.get_token()
  if not token:
    raise HTTPException(409, "Connect GitHub before importing a repository.")
  if body.recovery_request_id:
    project_id = str(uuid.uuid5(
      uuid.NAMESPACE_URL, f"mobius:github-project:{body.recovery_request_id}",
    ))
  else:
    project_id = str(uuid.uuid4())
  root_locator = Path("projects") / project_id
  root = (Path(get_settings().data_dir) / root_locator).resolve()

  def existing_import() -> dict[str, Any] | None:
    existing = db.query(models.Project).filter(models.Project.id == project_id).first()
    if existing is None:
      return None
    if existing.deleted_at is not None:
      raise HTTPException(409, "Project was deleted.")
    return _project_response(existing, _live_project_chat_rows(db, existing.id))

  with PROJECT_LIFECYCLE_LOCK:
    existing = existing_import()
    if existing is not None:
      return existing
    if root.exists():
      raise HTTPException(409, "Project root already exists.")
  env = {
    **os.environ,
    "GH_TOKEN": token,
    "GIT_TERMINAL_PROMPT": "0",
    "LC_ALL": "C",
  }
  repository_url = f"https://github.com/{body.repository}"
  snapshot: dict[str, Any] = {
    "key": "github:repository",
    "id": "repository",
    "name": "GitHub repository",
    "description": f"Imported from {body.repository}",
    "guidance": (
      "Work inside this project root. Preview and test changes locally. "
      "The owner controls commits and any later publication."
    ),
    "skills": [],
    "dependencies": [],
    "previews": [],
    "actions": [],
    "artifact_types": [],
    "files": {},
    "repository": {"slug": body.repository, "url": repository_url},
    "source_app_id": None,
    "source_app_name": None,
    "source_app_version": None,
  }
  try:
    with creation_staging_root(root) as staging:
      # The clone can take minutes, so it runs outside PROJECT_LIFECYCLE_LOCK:
      # chat deletion and other retention callers wait on that lock.
      try:
        result = subprocess.run(
          ["gh", "repo", "clone", body.repository, str(staging), "--", "--depth=1"],
          stdin=subprocess.DEVNULL,
          capture_output=True,
          env=env,
          timeout=120,
          check=False,
        )
      except (OSError, subprocess.TimeoutExpired) as exc:
        raise HTTPException(502, "GitHub import did not finish in time.") from exc
      if result.returncode != 0:
        lines = result.stderr.decode("utf-8", "replace").strip().splitlines()
        detail = lines[-1][:300] if lines else "GitHub could not clone that repository."
        raise HTTPException(502, detail)
      with PROJECT_LIFECYCLE_LOCK:
        existing = existing_import()
        if existing is not None:
          return existing
        if root.exists():
          raise HTTPException(409, "Project root already exists.")
        try:
          artifacts = _declared_previews_to_artifacts(snapshot, staging)
          project = models.Project(
            id=project_id,
            name=body.name or body.repository.split("/", 1)[1],
            project_type="github:repository",
            root_path=root_locator.as_posix(),
            chat_id=None,
            source_app_id=None,
            template_snapshot_json=snapshot,
            artifacts_json=artifacts or None,
            github_repository=body.repository,
          )
          db.add(project)
          place_and_commit_new_root(db, staging, root)
        except Exception:
          db.rollback()
          raise
  except RootStillAssembling as exc:
    raise HTTPException(409, "This repository import is still in progress.") from exc
  db.refresh(project)
  return _project_response(project)


@router.get("/import-sources")
def list_project_import_sources(
  _: models.Owner = Depends(get_current_owner),
  db: Session = Depends(get_db),
):
  """Only identifiable builder outputs not already managed by a Project."""
  projects = db.query(models.Project).all()
  imported = {
    (str(meta.get("kind")), str(meta.get("id")))
    for project in projects
    if (meta := (project.template_snapshot_json or {}).get("imported_from"))
    and meta.get("management") == "linked"
  }
  roots = {_project_root(project) for project in projects}
  artifacts = []
  # A creation is already managed when a Project owns its source folder; ids
  # are only unique within one app, so the folder is the identity.
  for _catalog_app, creations, storage_root, record in _read_artifact_records(db):
    try:
      root, snapshot, _builder = _linked_artifact_source(db, storage_root, creations, record)
    except HTTPException:
      # Ineligible records do not hide unrelated, usable work.
      continue
    if root in roots:
      continue
    artifacts.append({
      "kind": "artifact", "id": str(record["id"]),
      "catalog_app_id": _catalog_app.id,
      "name": str(record.get("title") or "Untitled artifact"),
      "description": str(record.get("description") or ""),
      "current_version": int(record["current_version"]),
      "updated_at": record.get("updated_at") or record.get("created_at"),
      "chat_id": record.get("chat_id"), "project_type": snapshot["key"],
      "template_kind": snapshot["kind"],
    })

  apps = []
  app_rows = db.query(models.App).options(
    defer(models.App.jsx_source), defer(models.App.icon_png),
    defer(models.App.icon_override_png),
  ).filter(
    models.App.deleted_at.is_(None), models.App.manifest_url.is_(None),
  ).order_by(models.App.updated_at.desc(), models.App.id.desc()).all()
  for app in app_rows:
    if ("app", str(app.id)) in imported or _declared_source_project(db, app) is not None:
      continue
    try:
      root = _linked_app_root(app)
    except HTTPException:
      continue
    if root in roots:
      continue
    apps.append({
      "kind": "app", "id": str(app.id), "name": app.name,
      "description": app.description or "", "slug": app.slug,
      "updated_at": app.updated_at, "icon_url": f"/api/apps/{app.id}/icon",
      "project_type": "app",
    })
  return {"management": "linked", "artifacts": artifacts, "apps": apps}


def _linked_app_root(app: models.App) -> Path:
  """Recognize native local app source, never its private numeric data tree."""
  source = Path(app.source_dir)
  root = source.resolve()
  apps_root = (Path(get_settings().data_dir) / "apps").resolve()
  if (source.is_symlink() or root.parent != apps_root or root.name.isdecimal()
      or not root.is_dir()):
    raise HTTPException(409, "The app has no standalone source folder.")
  # The core App builder uses this same native manifest/JSX source format.
  _app_import_files(app)
  return root


@router.post("/import", dependencies=[Depends(reject_cross_site)])
async def import_project_source(
  body: ProjectImport,
  _: models.Owner = Depends(get_current_owner),
  db: Session = Depends(get_db),
):
  """Manage the existing source once; never copy, move, or delete its files."""
  async with fs_locks.install_uninstall_lock():
    if body.kind == "app":
      try:
        app_id = int(body.source_id)
      except ValueError as exc:
        raise HTTPException(422, "App source_id must be a number.") from exc
      app = db.get(models.App, app_id)
    else:
      if body.catalog_app_id is None:
        raise HTTPException(422, "Name the app that holds this work.")
      app = db.get(models.App, body.catalog_app_id)
    if app is None or app.deleted_at is not None:
      raise HTTPException(404, "The source app is no longer installed.")
    async with fs_locks.app_storage_lock(app.id), fs_locks.source_dir_lock(app.source_dir):
      return _import_project_source(body, db)


def _import_project_source(body: ProjectImport, db: Session):
  # The async caller owns the same lifecycle locks as Apply/uninstall. This
  # database/filesystem section has no await, so source ownership commits once.
  with PROJECT_LIFECYCLE_LOCK:
    # Generated output opens the Project that owns its source, even when an
    # earlier (possibly deleted) Project once managed the output folder itself.
    if body.kind == "app" and body.source_id.isdecimal():
      generated = db.get(models.App, int(body.source_id))
      if generated is not None and generated.deleted_at is None:
        if (owner_project := _declared_source_project(db, generated)) is not None:
          return _project_response(owner_project, _live_project_chat_rows(db, owner_project.id))
    if body.kind == "artifact":
      catalog_app, creations, storage_root, record = _artifact_import_source(
        db, int(body.catalog_app_id), body.source_id,
      )
      # The source folder is this work's identity: a Project that already
      # manages it is returned, before the builder source is checked again.
      source_root = _artifact_source_root(storage_root, creations, str(record["id"]))
      if source_root is not None and (existing := _project_at_root(db, source_root)):
        if existing.deleted_at is not None:
          raise HTTPException(409, "This work already has a deleted Project; recover it first.")
        return _project_response(existing, _live_project_chat_rows(db, existing.id))
    else:
      existing = _source_project(db, body.kind, body.source_id)
      if existing is not None:
        if existing.deleted_at is not None:
          raise HTTPException(409, "This work already has a deleted Project; recover it first.")
        return _project_response(existing, _live_project_chat_rows(db, existing.id))

    if body.kind == "artifact":
      root, snapshot, template_app = _linked_artifact_source(db, storage_root, creations, record)
      imported_from = {
        "kind": "artifact", "id": str(record["id"]), "app_id": catalog_app.id,
        "version": int(record["current_version"]),
        "title": str(record.get("title") or "Untitled artifact"),
        "management": "linked",
      }
      project_name = body.name or imported_from["title"]
    else:
      try:
        app_id = int(body.source_id)
      except ValueError as exc:
        raise HTTPException(422, "App source_id must be a number.") from exc
      source_app = db.query(models.App).options(
        defer(models.App.jsx_source), defer(models.App.icon_png),
        defer(models.App.icon_override_png),
      ).filter(
        models.App.id == app_id, models.App.deleted_at.is_(None),
        models.App.manifest_url.is_(None),
      ).first()
      if source_app is None:
        raise HTTPException(404, "Locally built app not found.")
      root = _linked_app_root(source_app)
      template_app = None
      snapshot = _generic_app_template()
      snapshot["guidance"] = LINKED_APP_GUIDANCE
      snapshot["previews"] = []
      imported_from = {
        "kind": "app", "id": str(source_app.id), "slug": source_app.slug,
        "name": source_app.name, "management": "linked",
      }
      project_name = body.name or source_app.name

    existing = _project_at_root(db, root)
    if existing is not None:
      if existing.deleted_at is not None:
        raise HTTPException(409, "This source belongs to a deleted Project; recover it first.")
      return _project_response(existing, _live_project_chat_rows(db, existing.id))
    snapshot["imported_from"] = imported_from
    project = models.Project(
      id=str(uuid.uuid4()), name=project_name,
      project_type=str(snapshot["key"]),
      root_path=root.relative_to(Path(get_settings().data_dir).resolve()).as_posix(),
      chat_id=None, source_app_id=template_app.id if template_app is not None else None,
      template_snapshot_json=snapshot,
      artifacts_json=_declared_previews_to_artifacts(snapshot, root) or None,
    )
    db.add(project)
    try:
      db.commit()
    except Exception:
      db.rollback()
      # Source pre-existed this operation and is never ours to clean up.
      raise
    db.refresh(project)
    # No chat moves in by itself, not even one that built this app: only the
    # owner files a chat in a project (``link_project_chat``).
    return _project_response(project)


def _open_invite(db: Session, secret: str) -> tuple[models.ProjectInvite, models.ProjectMember | None]:
  """The unused invitation ``secret`` opens here, with the member it belongs
  to when it is their own new link (``create_member_link``)."""
  invite = db.query(models.ProjectInvite).filter(
    models.ProjectInvite.token_hash == _invite_hash(secret),
    models.ProjectInvite.revoked_at.is_(None),
    models.ProjectInvite.consumed_at.is_(None),
    models.ProjectInvite.expires_at > now_naive_utc(),
  ).first()
  member = None
  if invite is not None and invite.accepted_member_id:
    member = db.get(models.ProjectMember, invite.accepted_member_id)
    if member is None or member.revoked_at is not None:
      invite = None
  # An invitation sent to an @handle is spent only by that person's own
  # Möbius (``project_handle_invites.redeem_handle_invite``), as them. One
  # from before invitations kept their kind may be either, whatever its
  # label looks like: it works here, as it always did, until it expires.
  if invite is None or invite.kind == "handle":
    raise HTTPException(
      410, "This link has expired or was already used. Each link works once: ask the project owner for a new one.",
    )
  return invite, member


@router.post("/invites/check", dependencies=[Depends(reject_cross_site)])
def check_project_invite(body: ProjectInviteCheck, db: Session = Depends(get_db)):
  """What a link opens, without spending it: ``member_name`` for the new link
  of someone already in the project, who is not asked for a name again."""
  invite, member = _open_invite(db, body.invite)
  _live_project(db, str(invite.project_id))
  return {"member_name": member.display_name if member is not None else None}


@router.post(
  "/invites/redeem", dependencies=[Depends(reject_cross_site)],
)
def redeem_project_invite(
  body: ProjectInviteRedeem,
  db: Session = Depends(get_db),
):
  """Atomically spend an invitation and mint one project-only session: a new
  member's, or for a member's own new link one more of theirs, with their
  name, chats and everything else as they left it. A refused name spends
  nothing: the guest picks another with the same link."""
  # Unknown secrets are refused before the lookup and the write lock.
  _open_invite(db, body.invite)
  owner_id = db.query(models.Owner.id).scalar()
  if owner_id is None:
    raise HTTPException(503, "The project owner is unavailable.")
  db.commit()
  owner_names = _owner_names(owner_id)
  db.execute(text("BEGIN IMMEDIATE"))
  try:
    # The invitation may have expired during the lookup or the wait for the lock.
    now = now_naive_utc()
    invite, member = _open_invite(db, body.invite)
    returning = member is not None
    project = _live_project(db, str(invite.project_id))
    if not returning:
      if body.display_name is None:
        raise HTTPException(422, "Please enter your name.")
      refusal = _member_name_refusal(db, str(project.id), body.display_name, owner_names)
      if refusal:
        raise HTTPException(422, refusal)
      member = models.ProjectMember(
        id=str(uuid.uuid4()),
        project_id=project.id,
        display_name=body.display_name,
        role=MEMBER_ROLE,
        token_epoch=0,
        joined_at=now,
      )
      db.add(member)
      db.flush()
    invite.consumed_at = now
    invite.accepted_member_id = member.id
    db.commit()
  except BaseException:
    db.rollback()
    raise
  owner = db.get(models.Owner, owner_id)
  # The project may have just become shared: the owner's agents lock down.
  from app import project_agent_access, project_feed
  project_agent_access.sharing_changed(str(project.id))
  project_feed.touch(str(project.id), "members")
  token = auth.create_project_collaborator_token(
    owner_username=owner.username,
    owner_epoch=owner.token_epoch,
    project_id=str(project.id),
    member_id=str(member.id),
    member_epoch=int(member.token_epoch or 0),
  )
  joined = {
    "access_token": token,
    "token_type": "bearer",
    "project": _project_response(project, []),
    "role": member.role,
    "member_id": member.id,
  }
  notify_member_change(db, owner, project, member, change="returned" if returning else "joined")
  return joined


@router.get("/{project_id}/collaboration")
async def get_project_collaboration(
  project_id: str,
  principal: ProjectPrincipal = Depends(get_project_principal),
  db: Session = Depends(get_db),
):
  project = _project_for(db, project_id, principal, "viewer")
  payload = _project_collaboration_view(db, project, principal, await _owner_label(db, principal.owner))
  from app import project_agent_access, project_scan
  # Said only where agents work in copies of their own, whose files past the
  # cap may never arrive (``agent_workspaces``).
  payload["file_cap"] = (
    project_scan.MAX_TRACKED_FILES
    if project_agent_access.is_confined(db, project)
    and await asyncio.to_thread(project_scan.over_file_cap, _project_root(project)) else None
  )
  return payload


@router.post(
  "/{project_id}/presence", status_code=204,
  dependencies=[Depends(reject_cross_site)],
)
def heartbeat_project_presence(
  project_id: str,
  principal: ProjectPrincipal = Depends(get_project_principal),
  db: Session = Depends(get_db),
):
  project = _project_for(db, project_id, principal, "viewer")
  actor_key = _presence_actor(principal)
  now = now_naive_utc()
  row = db.query(models.ProjectPresence).filter(
    models.ProjectPresence.project_id == project.id,
    models.ProjectPresence.actor_key == actor_key,
  ).first()
  if row is None:
    row = models.ProjectPresence(
      id=str(uuid.uuid4()), project_id=project.id, actor_key=actor_key,
      display_name=principal.display_name or "Collaborator",
      role=principal.role, last_seen_at=now,
    )
    db.add(row)
  else:
    row.display_name = principal.display_name or row.display_name
    row.role = principal.role
    row.last_seen_at = now
  db.query(models.ProjectPresence).filter(
    models.ProjectPresence.project_id == project.id,
    models.ProjectPresence.last_seen_at < now - timedelta(days=1),
  ).delete(synchronize_session=False)
  db.commit()
  return Response(status_code=204)


@router.get("/{project_id}/work-claims")
def list_project_work_claims(
  project_id: str,
  principal: ProjectPrincipal = Depends(get_project_principal),
  db: Session = Depends(get_db),
):
  project = _project_for(db, project_id, principal, "viewer")
  now = now_naive_utc()
  joined = joined_at(db, principal)
  rows = db.query(models.ProjectWorkClaim).filter(
    models.ProjectWorkClaim.project_id == project.id,
    models.ProjectWorkClaim.expires_at > now,
    *([models.ProjectWorkClaim.updated_at >= joined] if joined else []),
  ).order_by(models.ProjectWorkClaim.updated_at.desc()).limit(24).all()
  from app.agent_coordination import private_names_for
  private = private_names_for(
    db, "owner" if principal.is_owner else f"member:{principal.member_id}",
    [str(row.chat_id) for row in rows if row.chat_id],
  )
  return {"claims": [
    {**_claim_view(row), "display_name": private.get(str(row.chat_id), row.display_name)}
    for row in rows
  ]}


@router.put(
  "/{project_id}/work-claim", dependencies=[Depends(reject_cross_site)],
)
def put_project_work_claim(
  project_id: str,
  body: ProjectWorkClaimWrite,
  request: Request,
  principal: ProjectPrincipal = Depends(get_project_principal),
  db: Session = Depends(get_db),
):
  project = _project_for(db, project_id, principal, "viewer")
  now = now_naive_utc()
  # A member's agent claims for itself; to the owner, members' chats do not exist.
  own_claim = _is_room_agents_own_claim(request, body.chat_id)
  if body.chat_id is not None:
    if not principal.is_owner:
      raise HTTPException(403, "Only the owner can claim work for an agent.")
    chats = (
      db.query(models.Chat).filter(models.Chat.deleted_at.is_(None))
      if own_claim else _owner_project_chats(db)
    )
    chat = chats.filter(
      models.Chat.id == body.chat_id,
      models.Chat.project_id == project.id,
    ).first()
    if chat is None:
      raise HTTPException(404, "Project agent not found.")
    actor_key = f"agent:{chat.id}"
    actor_kind = "agent"
    display_name = chat.title or "Project agent"
    chat_id = str(chat.id)
  else:
    actor_key = _presence_actor(principal)
    actor_kind = "human"
    display_name = principal.display_name or principal.owner.username or "Collaborator"
    chat_id = None
    presence = db.query(models.ProjectPresence).filter(
      models.ProjectPresence.project_id == project.id,
      models.ProjectPresence.actor_key == actor_key,
    ).first()
    if presence is None:
      db.add(models.ProjectPresence(
        id=str(uuid.uuid4()), project_id=project.id, actor_key=actor_key,
        display_name=display_name, role=principal.role, last_seen_at=now,
      ))
    else:
      presence.display_name = display_name
      presence.role = principal.role
      presence.last_seen_at = now
  row = db.query(models.ProjectWorkClaim).filter(
    models.ProjectWorkClaim.project_id == project.id,
    models.ProjectWorkClaim.actor_key == actor_key,
  ).first()
  if row is None:
    row = models.ProjectWorkClaim(
      id=str(uuid.uuid4()), project_id=project.id, actor_key=actor_key,
      actor_kind=actor_kind, display_name=display_name, chat_id=chat_id,
      path=body.path, summary=body.summary, updated_at=now,
      expires_at=now + (
        _AGENT_WORK_CLAIM_TTL if actor_kind == "agent" else _WORK_CLAIM_TTL
      ),
    )
    db.add(row)
  else:
    row.actor_kind = actor_kind
    row.display_name = display_name
    row.chat_id = chat_id
    row.path = body.path
    row.summary = body.summary
    row.updated_at = now
    row.expires_at = now + (
      _AGENT_WORK_CLAIM_TTL if actor_kind == "agent" else _WORK_CLAIM_TTL
    )
  db.query(models.ProjectWorkClaim).filter(
    models.ProjectWorkClaim.project_id == project.id,
    models.ProjectWorkClaim.actor_key != actor_key,
    models.ProjectWorkClaim.expires_at <= now,
  ).delete(synchronize_session=False)
  db.commit()
  db.refresh(row)
  get_system_broadcast().publish({
    "type": "project_work_claim_changed",
    "projectId": str(project.id),
  })
  return _claim_view(row)


@router.delete(
  "/{project_id}/work-claim", status_code=204,
  dependencies=[Depends(reject_cross_site)],
)
def delete_project_work_claim(
  project_id: str,
  request: Request,
  chat_id: str | None = Query(default=None, max_length=64),
  principal: ProjectPrincipal = Depends(get_project_principal),
  db: Session = Depends(get_db),
):
  project = _project_for(db, project_id, principal, "viewer")
  _is_room_agents_own_claim(request, chat_id)
  if chat_id is not None:
    if not principal.is_owner:
      raise HTTPException(403, "Only the owner can release an agent claim.")
    actor_key = f"agent:{chat_id}"
  else:
    actor_key = _presence_actor(principal)
  db.query(models.ProjectWorkClaim).filter(
    models.ProjectWorkClaim.project_id == project.id,
    models.ProjectWorkClaim.actor_key == actor_key,
  ).delete(synchronize_session=False)
  db.commit()
  get_system_broadcast().publish({
    "type": "project_work_claim_changed",
    "projectId": str(project.id),
  })
  return Response(status_code=204)


@router.post(
  "/{project_id}/invites", dependencies=[Depends(reject_cross_site)],
)
def create_project_invite(
  project_id: str,
  body: ProjectInviteCreate,
  _: models.Owner = Depends(get_current_owner_for_lifecycle_control),
  db: Session = Depends(get_db),
):
  project = _live_project(db, project_id)
  return _issue_project_invite(db, project, body.invitee_name, kind="link")


def _joined_by_link(member: models.ProjectMember) -> bool:
  """Whether the member's only way in is a pass in their browser. Someone
  invited by @handle (named so before memberships kept the handle) comes back
  through their own Möbius."""
  return not member.handle and not member.display_name.startswith("@")


@router.post(
  "/{project_id}/members/{member_id}/link", dependencies=[Depends(reject_cross_site)],
)
def create_member_link(
  project_id: str,
  member_id: str,
  _: models.Owner = Depends(get_current_owner_for_lifecycle_control),
  db: Session = Depends(get_db),
):
  """A new one-use link for someone already in the project by link, whose
  browser lost its pass or who wants the project on another device. It opens
  the project as them; a browser where they are still signed in stays so.
  Only their newest link works."""
  project = _live_project(db, project_id)
  member = db.query(models.ProjectMember).filter(
    models.ProjectMember.id == member_id,
    models.ProjectMember.project_id == project_id,
    models.ProjectMember.revoked_at.is_(None),
  ).first()
  if member is None:
    raise HTTPException(404, "Project member not found.")
  if not _joined_by_link(member):
    raise HTTPException(409, "They open this project from their own Möbius, so they don’t need a link.")
  _revoke_member_links(db, member_id)
  return _issue_project_invite(db, project, member.display_name, kind="link", member=member)


def _revoke_member_links(db: Session, member_id: str) -> None:
  """Staged in the caller's transaction: the member's unused links stop working."""
  db.query(models.ProjectInvite).filter(
    models.ProjectInvite.accepted_member_id == member_id,
    models.ProjectInvite.kind == "link",
    models.ProjectInvite.consumed_at.is_(None),
    models.ProjectInvite.revoked_at.is_(None),
  ).update({models.ProjectInvite.revoked_at: now_naive_utc()}, synchronize_session=False)


# Everyone in a shared project is one kind of member, the owner's equal in
# the work: they edit, save versions, chat and see every agent and note. Only
# the owner deletes the project and decides who is in it. It is stored, and
# sent to another Möbius, as ``maintainer``, the member role every Möbius
# already knows (viewer and editor members were moved to it, migration
# 0129_one_member_role).
MEMBER_ROLE = "maintainer"


def _issue_project_invite(
  db: Session, project: models.Project, invitee_name: str | None,
  *, kind: Literal["link", "handle"], member: models.ProjectMember | None = None,
) -> dict[str, Any]:
  """Create and commit one single-use invitation; return it with its join URL.

  The plain secret exists only in the returned ``join_url``: the link
  invitation shows it to the owner, and a Möbius-handle invitation delivers it
  to the invitee's own Möbius. ``member``: whose new link it is
  (``create_member_link``).
  """
  active_count = db.query(models.ProjectInvite).filter(
    models.ProjectInvite.project_id == project.id,
    models.ProjectInvite.revoked_at.is_(None),
    models.ProjectInvite.consumed_at.is_(None),
    models.ProjectInvite.expires_at > now_naive_utc(),
  ).count()
  if active_count >= 50:
    raise HTTPException(409, "Revoke an unused invitation before creating another.")
  secret = secrets.token_urlsafe(32)
  now = now_naive_utc()
  invite = models.ProjectInvite(
    id=str(uuid.uuid4()), project_id=project.id,
    token_hash=_invite_hash(secret), kind=kind, invitee_name=invitee_name,
    role=MEMBER_ROLE, created_at=now, expires_at=now + _INVITE_TTL,
    accepted_member_id=member.id if member is not None else None,
  )
  db.add(invite)
  db.commit()
  from app import project_feed
  project_feed.touch(str(project.id), "members")
  return {
    "id": invite.id,
    "invitee_name": invite.invitee_name,
    "member_id": invite.accepted_member_id,
    "role": invite.role,
    "created_at": invite.created_at,
    "expires_at": invite.expires_at,
    # The secret stays in the fragment, so it never reaches access logs or a
    # Referer before the recipient deliberately exchanges it.
    "join_url": (
      get_settings().frontend_origin.rstrip("/")
      + "/project-invite#" + secret
    ),
  }


@router.delete(
  "/{project_id}/invites/{invite_id}", status_code=204,
  dependencies=[Depends(reject_cross_site)],
)
def revoke_project_invite(
  project_id: str,
  invite_id: str,
  _: models.Owner = Depends(get_current_owner_for_lifecycle_control),
  db: Session = Depends(get_db),
):
  _live_project(db, project_id)
  invite = db.query(models.ProjectInvite).filter(
    models.ProjectInvite.id == invite_id,
    models.ProjectInvite.project_id == project_id,
    models.ProjectInvite.revoked_at.is_(None),
    models.ProjectInvite.consumed_at.is_(None),
  ).first()
  if invite is None:
    raise HTTPException(404, "Invitation not found.")
  invite.revoked_at = now_naive_utc()
  # Every invitation still open to that @handle, not only the one shown.
  withdraw_handle_invites(db, project_id, invite.invitee_name)
  db.commit()
  from app import project_feed
  project_feed.touch(project_id, "members")
  return Response(status_code=204)


def withdraw_handle_invites(
  db: Session, project_id: str, invitee_name: str | None, *, before: datetime | None = None,
) -> int:
  """Staged in the caller's transaction: the unused invitations to one
  @handle stop working (``before``: only older ones). Returns how many. The
  names on links are not identities, so those are left alone."""
  if not (invitee_name or "").startswith("@"):
    return 0
  open_invites = db.query(models.ProjectInvite).filter(
    models.ProjectInvite.project_id == project_id,
    models.ProjectInvite.invitee_name == invitee_name,
    models.ProjectInvite.consumed_at.is_(None),
    models.ProjectInvite.revoked_at.is_(None),
  )
  if before is not None:
    open_invites = open_invites.filter(models.ProjectInvite.created_at < before)
  return open_invites.update({models.ProjectInvite.revoked_at: now_naive_utc()}, synchronize_session=False)


def live_handle_members(db: Session, project_id: str, handle: str | None):
  """The project's live memberships of one @handle, the newest first: one at
  most, except where someone accepted two invitations before the second
  replaced the place they already had."""
  return db.query(models.ProjectMember).filter(
    models.ProjectMember.project_id == project_id,
    models.ProjectMember.handle.isnot(None),
    models.ProjectMember.handle == handle,
    models.ProjectMember.revoked_at.is_(None),
  ).order_by(models.ProjectMember.joined_at.desc(), models.ProjectMember.id.desc())


def member_host(member: models.ProjectMember) -> str | None:
  """The Möbius a member joined from, once it has registered here as their
  relay (``project_agent_relay``). It is the member's own word: only an
  invitation delivered there shows that it is theirs."""
  return urlsplit(member.relay_url).netloc.lower() if member.relay_url else None


def other_places(db: Session, member: models.ProjectMember) -> set[str]:
  """The other live memberships of the same person: their @handle, from the
  same Möbius. Only for a member whose Möbius an invitation was delivered to
  (``member_host``)."""
  host = member_host(member)
  return {
    str(row.id) for row in live_handle_members(db, member.project_id, member.handle)
    if row.id != member.id and host is not None and member_host(row) == host
  }


def _retire_member_chats(member_id: str, *, removed: bool) -> None:
  """From a synchronous route: stop a member's running chats, whose agents
  edit the project. A removed member's private chats are deleted (nobody
  can reach them any more); the ones they shared stay readable."""
  from anyio import from_thread
  from app import agent_workspaces, project_guest_chats
  from app.database import SessionLocal
  from app.routes.chats import soft_delete_chat

  async def retire() -> None:
    with SessionLocal() as db:
      owner = db.query(models.Owner).first()
      rows = [(str(row.chat_id), row.shared_at) for row in project_guest_chats.chats_of(db, member_id)]
      try:
        for chat_id, shared_at in rows:
          if removed and shared_at is None:
            await soft_delete_chat(chat_id, owner, db)
          elif is_chat_running(chat_id):
            await stop_chat_for(chat_id)
      finally:
        if removed:
          # Nothing runs in these chats again: their agents' copies of the
          # project go now, however large and whatever they still held.
          await agent_workspaces.discard([chat_id for chat_id, _shared in rows])

  try:
    from_thread.run(retire)
  except Exception:
    log.exception("retiring member %s's chats failed", member_id)


def _open_link_invites(db: Session, project_id: str):
  """The project's unused invitations that anyone holding them may be able to
  use: all but those known to be sent to an @handle, which are that person's."""
  return db.query(models.ProjectInvite).filter(
    models.ProjectInvite.project_id == project_id,
    models.ProjectInvite.consumed_at.is_(None),
    models.ProjectInvite.revoked_at.is_(None),
    models.ProjectInvite.expires_at > now_naive_utc(),
    or_(models.ProjectInvite.kind.is_(None), models.ProjectInvite.kind != "handle"),
  )


def _unclear_invite(invite: models.ProjectInvite) -> bool:
  """An invitation from before they kept their kind, labelled like one sent
  to an @handle. A link could carry that label too, so nothing says which."""
  return invite.kind is None and (invite.invitee_name or "").startswith("@")


def _link_members(db: Session, project_id: str) -> list[models.ProjectMember]:
  """The people in the project who joined by link."""
  return db.query(models.ProjectMember).filter(
    models.ProjectMember.project_id == project_id,
    models.ProjectMember.revoked_at.is_(None),
    models.ProjectMember.handle.is_(None),
  ).all()


def _stage_end_link_access(db: Session, project_id: str) -> set[str]:
  """Recover a deleted project without the access it gave by link (the
  owner's choice, ``recover_project``): each link member is removed, as
  ``end_project_membership`` would (the owner's shares end with the last of
  them), and each unused invitation that is, or may be, a link is revoked.
  Staged in the caller's transaction, so no link session is valid again for
  a moment. Returns the ids of the removed members' private chats, which
  nobody can reach any more: they stay deleted, already stopped by the
  project's deletion. The ones they shared come back with the project."""
  ended_at = now_naive_utc()
  members = _link_members(db, project_id)
  for member in members:
    member.revoked_at = ended_at
    member.token_epoch += 1
  db.flush()
  from app import project_agent_access, project_guest_chats
  if members and not project_agent_access.is_shared(db, project_id):
    project_guest_chats.end_owner_sharing(db, project_id)
  _open_link_invites(db, project_id).update(
    {models.ProjectInvite.revoked_at: ended_at}, synchronize_session=False,
  )
  return {
    row.chat_id for row in db.query(models.ProjectGuestChat).filter(
      models.ProjectGuestChat.member_id.in_([member.id for member in members]),
      models.ProjectGuestChat.shared_at.is_(None),
    )
  }


@router.delete(
  "/{project_id}/members/{member_id}", status_code=204,
  dependencies=[Depends(reject_cross_site)],
)
def revoke_project_member(
  project_id: str,
  member_id: str,
  _: models.Owner = Depends(get_current_owner_for_lifecycle_control),
  db: Session = Depends(get_db),
):
  _live_project(db, project_id)
  member = db.query(models.ProjectMember).filter(
    models.ProjectMember.id == member_id,
    models.ProjectMember.project_id == project_id,
    models.ProjectMember.revoked_at.is_(None),
  ).first()
  if member is None:
    raise HTTPException(404, "Project member not found.")
  end_project_membership(db, project_id, member)
  return Response(status_code=204)


def _quoted(text: str, limit: int = 80) -> str:
  text = " ".join(str(text or "").split())
  return f"“{text if len(text) <= limit else text[:limit - 1] + '…'}”"


def notify_member_change(
  db: Session, owner: models.Owner, project: models.Project, member: models.ProjectMember,
  *, change: Literal["joined", "returned", "left"],
) -> None:
  """Tell the owner someone joined her project, came back with the new link
  she made them, or left it: nothing else tells her while she is elsewhere. A
  link member names themselves, so the name is quoted as theirs. A failed
  notice never undoes the change, and the guest's answer never waits for its
  delivery: a joining guest holds the only way in, already spent, and a
  leaving one gives up after a while."""
  name = f"@{member.handle}" if member.handle else _quoted(member.display_name)
  project_name = _quoted(project.name)
  title, body = {
    "joined": (
      f"{name} joined {project_name}" if member.handle else f"Someone joined {project_name} by link as {name}",
      "They can see and edit all its files. Your chats stay private unless you share them. "
      "See or remove people in the project’s Settings › People.",
    ),
    "returned": (
      f"{name} opened {project_name} with their new link",
      "Their name and chats are as they left them. If that wasn’t them, remove them in the project’s "
      "Settings › People.",
    ),
    "left": (
      f"{name} left {project_name}",
      "They no longer have access. Their shared chats stay in the project.",
    ),
  }[change]
  from app.push import notify_owner
  try:
    notify_owner(
      db, owner.id, title=title, body=body,
      source_type="system", source_id=str(member.id),
      target=f"/shell/?project={project.id}",
      tag=f"project-member-{change}:{member.id}", later=True,
    )
  except Exception:
    db.rollback()
    log.exception("telling the owner about member %s failed", member.id)


def end_project_membership(
  db: Session, project_id: str, member: models.ProjectMember, *, by_owner: bool = True,
) -> bool:
  """End one person's membership: the owner removed them, which also ends any
  other way in their @handle has (a second membership, an invitation not used
  yet), or they left (``project_member_access``), which ends only this one:
  a leave can arrive long after they left, and the owner may have invited them
  again since. With the last person gone, the chats the owner shared are
  private again, so whoever joins later is not shown them. False when it had already ended meanwhile, by another tab, the
  other of the two or their coming back: that one ended it, and said so. From
  a synchronous route."""
  places = {str(member.id)}
  if by_owner and member.handle:
    places |= {str(row.id) for row in live_handle_members(db, project_id, member.handle)}
    withdraw_handle_invites(db, project_id, f"@{member.handle}")
  ended = stage_end_places(db, places)
  _revoke_member_links(db, str(member.id))
  from app import project_agent_access, project_guest_chats
  if ended and not project_agent_access.is_shared(db, project_id):
    project_guest_chats.end_owner_sharing(db, project_id)
  db.commit()
  db.refresh(member)
  if not ended:
    return False
  places_ended(project_id, places)
  return True


def stage_end_places(db: Session, places: set[str]) -> int:
  """Staged in the caller's transaction: these memberships end. Every token
  one was ever given, renewals included, stops working at once
  (``deps.resolve_project_principal``). Returns how many were still live."""
  return db.query(models.ProjectMember).filter(
    models.ProjectMember.id.in_(places), models.ProjectMember.revoked_at.is_(None),
  ).update({
    models.ProjectMember.revoked_at: now_naive_utc(),
    models.ProjectMember.token_epoch: models.ProjectMember.token_epoch + 1,
  }, synchronize_session=False)


def places_ended(project_id: str, places: set[str]) -> None:
  """After ``stage_end_places`` is committed: what these members still had
  open closes. From a synchronous route."""
  # Their open change streams check access when woken, and close now; so
  # do their co-editing connections, told directly.
  from app import project_feed
  project_feed.wake(project_id)
  project_feed.touch(project_id, "members", "chats")
  from app.routes.project_documents import recheck_access
  recheck_access(project_id)
  # Their open chats end with their membership (deps.chat_embed_embedder_live).
  for place in places:
    _retire_member_chats(place, removed=True)
  # The project may have just become private. It stays confined until the
  # owner trusts it again (``trust_project``); its running turns keep theirs.
  from app import project_agent_access
  project_agent_access.sharing_changed(project_id)


@router.post(
  "/{project_id}/trust", status_code=204,
  dependencies=[Depends(reject_cross_site), Depends(require_account_owner_control)],
)
def trust_project(
  project_id: str,
  _: models.Owner = Depends(get_current_owner_for_lifecycle_control),
  db: Session = Depends(get_db),
):
  """The owner trusts a project that has been shared again: its agents get
  full access, and Möbius's Git reads its own settings, including any a
  member's agent wrote while it was shared."""
  from app import project_agent_access
  project = _live_project(db, project_id)
  try:
    project_agent_access.trust(db, project)
  except ValueError as exc:
    raise HTTPException(409, str(exc)) from exc
  return Response(status_code=204)


@router.get("/{project_id}/chats")
def list_project_chats(
  project_id: str,
  _: models.Owner = Depends(get_current_owner),
  db: Session = Depends(get_db),
):
  _live_project(db, project_id)
  rows = _live_project_chat_rows(db, project_id)
  from app import project_guest_chats
  shared = project_guest_chats.owner_shared_ids(db, (row.id for row in rows))
  return [_project_chat_response(row, row.id in shared) for row in rows]


class ProjectChatShareBody(BaseModel):
  shared: bool


@router.put("/{project_id}/chats/{chat_id}/sharing", dependencies=[Depends(reject_cross_site)])
def share_project_chat(
  project_id: str,
  chat_id: str,
  body: ProjectChatShareBody,
  _: models.Owner = Depends(get_current_owner),
  db: Session = Depends(get_db),
):
  """Share one of the owner's project chats with its members, who may then
  read it (only she writes in it), or stop sharing it."""
  project = _live_project(db, project_id)
  chat = _owner_project_chats(db).filter(
    models.Chat.id == chat_id,
    models.Chat.project_id == project.id,
  ).first()
  if chat is None:
    raise HTTPException(404, "Project chat not found.")
  from app import project_feed, project_guest_chats
  project_guest_chats.set_owner_shared(db, chat.id, body.shared)
  db.commit()
  # Every member's list gains or loses it.
  project_feed.touch(str(project.id), "chats")
  return _project_chat_response(chat, body.shared)


@router.get("/{project_id}/agents")
def list_project_agents(
  project_id: str,
  _: models.Owner = Depends(get_current_owner),
  db: Session = Depends(get_db),
):
  project = _live_project(db, project_id)
  return [
    _project_agent_response(db, chat)
    for chat in _live_project_chat_rows(db, project.id)
  ]


@router.get("/{project_id}/agent-network")
def project_agent_network(
  project_id: str,
  limit: int = Query(default=50, ge=1, le=100),
  principal: ProjectPrincipal = Depends(get_project_principal),
  db: Session = Depends(get_db),
):
  """Every agent working on the project, whose it is, and the notes between
  them. Another person's chat nobody shared appears only as "an agent of"
  them, without its title, Goal or notes, for the owner and members alike.
  It never carries a chat's conversation."""
  project = _project_for(db, project_id, principal, "viewer")
  # The project's own agents and notes only; the owner's instance-wide view
  # stays on her own Activity route.
  from app.agent_coordination import project_activity_snapshot
  viewer = "owner" if principal.is_owner else f"member:{principal.member_id}"
  return project_activity_snapshot(
    db, str(project.id), viewer=viewer, message_limit=limit,
  )


@router.get("/{project_id}/agent-messages")
def list_project_agent_messages(
  project_id: str,
  chat_id: str = Query(min_length=1, max_length=64),
  limit: int = Query(default=50, ge=1, le=100),
  _: models.Owner = Depends(get_current_owner),
  db: Session = Depends(get_db),
):
  project = _live_project(db, project_id)
  chat = _owner_project_chats(db).filter(
    models.Chat.id == chat_id,
    models.Chat.project_id == project.id,
  ).first()
  if chat is None:
    raise HTTPException(404, "Project chat not found.")
  from app.agent_coordination import scope_for_project, visible_peer_messages
  scope = scope_for_project(db, project.id, root_chat_id=chat.id)
  rows = visible_peer_messages(
    db, scope, chat_id=chat.id, limit=limit, inbox_only=False,
  )
  return [{
    "id": row["id"],
    "project_id": project.id,
    "sender_chat_id": row["sender_chat_id"],
    "recipient_chat_id": row["recipient_chat_id"],
    "broadcast": row["broadcast"],
    "body": row["body"],
    "created_at": row["created_at"],
    **{key: row[key] for key in ("truncated", "body_chars") if key in row},
  } for row in rows]


@router.post(
  "/{project_id}/agent-messages", dependencies=[Depends(reject_cross_site)],
)
def send_project_agent_message(
  project_id: str,
  body: ProjectAgentMessageCreate,
  owner: models.Owner = Depends(get_current_owner_for_lifecycle_control),
  db: Session = Depends(get_db),
):
  project = _live_project(db, project_id)
  project_chats = {
    str(chat.id): chat for chat in _live_project_chat_rows(db, project.id)
  }
  if body.sender_chat_id not in project_chats:
    raise HTTPException(404, "Sender is not a live chat in this project.")
  recipients = list(dict.fromkeys(body.recipients))
  if body.broadcast and recipients:
    raise HTTPException(400, "Choose a broadcast or specific recipients, not both.")
  if not body.broadcast and not recipients:
    raise HTTPException(400, "Choose at least one recipient or broadcast to the project.")
  if any(chat_id not in project_chats for chat_id in recipients):
    raise HTTPException(404, "A recipient is not a live chat in this project.")
  from app.agent_coordination import (
    scope_for_project, send_owner_scope_message,
  )
  scope = scope_for_project(db, project.id, root_chat_id=body.sender_chat_id)
  try:
    sent = send_owner_scope_message(
      db,
      scope,
      owner_id=owner.id,
      sender_chat_id=body.sender_chat_id,
      recipients=recipients,
      broadcast=body.broadcast,
      kind="note",
      body=body.body,
    )
  except ValueError as exc:
    raise HTTPException(422, str(exc)) from exc
  get_system_broadcast().publish({
    "type": "project_agent_message",
    "projectId": project.id,
    "senderChatId": body.sender_chat_id,
    "recipientChatIds": recipients,
    "broadcast": body.broadcast,
  })
  return [{
    "id": row["id"],
    "project_id": project.id,
    "sender_chat_id": row["sender_chat_id"],
    "recipient_chat_id": row["recipient_chat_id"],
    "broadcast": row["broadcast"],
    "body": row["body"],
    "created_at": row["created_at"],
  } for row in sent]


@router.post(
  "/{project_id}/chats", status_code=201,
  dependencies=[Depends(reject_cross_site)],
)
async def create_project_chat(
  project_id: str,
  body: ProjectChatCreate,
  owner: models.Owner = Depends(get_current_owner),
  db: Session = Depends(get_db),
):
  from app import project_guest_chats

  async with serialize_project_lifecycle(project_id):
    project = _live_project(db, project_id)
    chat_id = (
      str(uuid.uuid5(uuid.UUID(project.id), body.recovery_request_id))
      if body.recovery_request_id
      else str(body.id or uuid.uuid4())
    )
    db.rollback()
    async with chat_queue.get_transition_lock(chat_id):
      with PROJECT_LIFECYCLE_LOCK:
        project = _live_project(db, project_id)
        existing = db.get(models.Chat, chat_id)
        if existing is not None:
          if existing.deleted_at is not None:
            raise HTTPException(409, "Project chat was deleted.")
          # A member's own chat does not exist to the owner; only its id is taken.
          if existing.project_id != project.id or project_guest_chats.row(db, chat_id) is not None:
            raise HTTPException(409, "Chat identity is already in use.")
          return _project_chat_response(existing)
        chat = _new_chat(
          db, chat_id=chat_id, title=body.title, owner=owner,
          project_id=project.id,
        )
        db.add(chat)
        project.updated_at = now_naive_utc()
        try:
          db.commit()
        except IntegrityError:
          db.rollback()
          existing = db.get(models.Chat, chat_id)
          if existing is None or existing.project_id != project.id:
            raise
          return _project_chat_response(existing)
        db.refresh(chat)
  get_system_broadcast().publish({
    "type": "project_chat_created",
    "projectId": str(project.id),
    "chatId": str(chat.id),
  })
  return _project_chat_response(chat)


@router.put(
  "/{project_id}/chats/{chat_id}/link",
  dependencies=[Depends(reject_cross_site)],
)
async def link_project_chat(
  project_id: str,
  chat_id: str,
  _: models.Owner = Depends(get_current_owner),
):
  """File one of the owner's existing chats under this project.

  The chat becomes an ordinary project chat: it is listed with the project's
  chats, its next turn receives the project context, and deleting the project
  deletes it with the project (recoverable together). A chat already in
  another project moves here. A member's own chat is theirs, so it cannot be
  filed; a running chat keeps the project it started with until it stops.
  """
  async with serialize_project_lifecycle(project_id):
    async with chat_queue.get_transition_lock(chat_id):
      view, previous, moved = await settled.run_settled(_file_chat_in_project, project_id, chat_id)
  if moved:
    get_system_broadcast().publish({
      "type": "project_chat_linked",
      "projectId": str(project_id),
      "previousProjectId": str(previous) if previous else None,
      "chatId": str(chat_id),
    })
  return view


def _file_chat_in_project(project_id: str, chat_id: str) -> tuple[dict, str | None, bool]:
  """The transaction of ``link_project_chat``, off the event loop: the
  chat's response, the project it was in before, and whether it moved."""
  from app.database import SessionLocal

  with SessionLocal() as db, PROJECT_LIFECYCLE_LOCK:
    project = _live_project(db, project_id)
    chat = _owner_project_chats(db).filter(models.Chat.id == chat_id).first()
    if chat is None:
      raise HTTPException(404, "Chat not found.")
    previous = chat.project_id
    if previous == project.id:
      return _project_chat_response(chat), previous, False
    # As in ``unlink_project_chat``: a shared project's chats run in its
    # agent room and hold what members wrote, so they stay in it.
    from app import project_agent_access, project_guest_chats
    source = db.get(models.Project, previous) if previous else None
    if source is not None and project_agent_access.is_confined(db, source):
      raise HTTPException(409, "This chat's project is shared, so its chats stay in it.")
    if is_chat_running(chat_id):
      raise HTTPException(409, "The chat is working; stop it before moving it into the project.")
    # Sharing was a decision about the source project's members; the
    # destination's members see the chat only if the owner shares it there.
    was_shared = project_guest_chats.owner_shared(db, chat_id)
    project_guest_chats.set_owner_shared(db, chat_id, False)
    chat.project_id = project.id
    from app import project_knowledge
    project_knowledge.forget_history_of_filed_chat(
      db, Path(get_settings().data_dir), project, chat,
    )
    project.updated_at = now_naive_utc()
    db.commit()
    db.refresh(chat)
    if was_shared and previous:
      from app import project_feed
      project_feed.touch(str(previous), "chats")
    view = _project_chat_response(chat)
  project_agent_access.cancel_waits(project_id, chat_id)
  return view, previous, True


@router.delete(
  "/{project_id}/chats/{chat_id}/link", status_code=204,
  dependencies=[Depends(reject_cross_site)],
)
async def unlink_project_chat(
  project_id: str,
  chat_id: str,
  _: models.Owner = Depends(get_current_owner),
  db: Session = Depends(get_db),
):
  """Take one of the owner's chats out of this project; the chat is kept.

  It returns to her ordinary chats, its next turn runs without the project,
  and deleting the project no longer deletes it. A member's own chat is
  theirs, so to the owner it is not in the project. A turn in progress keeps the
  project it started with, so a running chat is refused until it stops. A
  shared (confined) project keeps all its chats.
  """
  async with serialize_project_lifecycle(project_id):
    db.rollback()
    async with chat_queue.get_transition_lock(chat_id):
      with PROJECT_LIFECYCLE_LOCK:
        project = _live_project(db, project_id)
        chat = _owner_project_chats(db).filter(
          models.Chat.id == chat_id,
          models.Chat.project_id == project.id,
        ).first()
        if chat is None:
          raise HTTPException(404, "Chat is not in this project.")
        # A shared project's chats run in its agent room, and their history
        # holds what members wrote; taking one out would resume that history
        # with the owner's full access. ``trust`` is the way out of the room.
        from app import project_agent_access
        if project_agent_access.is_confined(db, project):
          raise HTTPException(409, "This project is shared, so its chats stay in it.")
        if is_chat_running(chat_id):
          raise HTTPException(
            409, "The chat is working; stop it before taking it out of the project.",
          )
        chat.project_id = None
        project.updated_at = now_naive_utc()
        db.commit()
  return Response(status_code=204)


@router.get("/{project_id}")
def get_project(
  project_id: str,
  principal: ProjectPrincipal = Depends(get_project_principal),
  db: Session = Depends(get_db),
):
  project = _project_for(db, project_id, principal, "viewer")
  if principal.is_owner:
    project_drawer.annotate_projects(db, [project])
  chats = _live_project_chat_rows(db, project.id) if principal.is_owner else []
  return _project_response(project, chats)


@router.post(
  "/{project_id}/opened", status_code=204,
  dependencies=[Depends(reject_cross_site)],
)
def mark_project_opened(
  project_id: str,
  _: models.Owner = Depends(get_current_owner),
  db: Session = Depends(get_db),
):
  project = _live_project(db, project_id)
  project_drawer.mark_opened(db, project.id)
  db.commit()
  return Response(status_code=204)


@router.post(
  "/{project_id}/folder", dependencies=[Depends(reject_cross_site)],
)
async def create_project_folder(
  project_id: str,
  body: FolderCreate,
  principal: ProjectPrincipal = Depends(get_project_principal),
  db: Session = Depends(get_db),
):
  project = _project_for(db, project_id, principal, "editor")
  root, target = _resolve_project_path(project, body.path)
  if target == root:
    raise HTTPException(400, "The project root already exists.")
  async with fs_locks.source_dir_lock(str(root)):
    require_parent_folders(target)
    project_names.require_new_names(root, [(target.relative_to(root).as_posix(), None)])
    actor, _by = _change_actor(principal)
    room = await _folder_room(root, actor, 1 + len(missing_parent_folders(target)))
    with _storage_refusals(), project_member_storage.reserved(actor, room):
      try:
        target.mkdir(parents=True, exist_ok=False)
      except FileExistsError as exc:
        raise HTTPException(409, "A file or folder already uses that path.") from exc
  project.updated_at = now_naive_utc()
  change = _record_project_change(
    db, project, principal, kind="folder_created",
    path=target.relative_to(root).as_posix(),
  )
  db.commit()
  _publish_project_change(project.id, change)
  return {"ok": True, "path": target.relative_to(root).as_posix()}


@router.patch("/{project_id}", dependencies=[Depends(reject_cross_site)])
def patch_project(
  project_id: str,
  body: ProjectPatch,
  _: models.Owner = Depends(get_current_owner),
  db: Session = Depends(get_db),
):
  project = _live_project(db, project_id)
  if body.name is not None:
    project.name = body.name
  if "color" in body.model_fields_set:
    project.color = body.color
  try:
    if body.pinned is not None:
      with drawer_pins.serialized_write():
        superseded = drawer_pins.intent_is_superseded(
          body.pin_intent_client, body.pin_intent_version,
        )
        if not superseded:
          project_drawer.set_pinned(db, project.id, body.pinned)
        db.commit()
        if not superseded:
          drawer_pins.record_committed_intent(
            body.pin_intent_client, body.pin_intent_version,
          )
    else:
      db.commit()
  except IntegrityError as exc:
    db.rollback()
    raise HTTPException(409, "Project could not be updated.") from exc
  db.refresh(project)
  project_drawer.annotate_projects(db, [project])
  return _project_response(project, _live_project_chat_rows(db, project.id))


@router.delete(
  "/{project_id}", status_code=204, dependencies=[Depends(reject_cross_site)],
)
async def delete_project(
  project_id: str,
  owner: models.Owner = Depends(get_current_owner_for_full_access_control),
  db: Session = Depends(get_db),
):
  # The receipt is readable as soon as the tombstone commits. Recovery must
  # wait until tokenless child cleanup can no longer retire a restored run.
  async with serialize_project_lifecycle(project_id):
    project = _live_project(db, project_id)
    chats = db.query(models.Chat).filter(
      models.Chat.project_id == project.id,
      models.Chat.deleted_at.is_(None),
    ).all()
    chat_ids = [str(chat.id) for chat in chats]
    db.rollback()
    from app.delegations import (
      active_delegation_ids_for_chat,
      cancel_active_delegations_for_chat,
    )
    for chat_id in chat_ids:
      # Deleting a project stops its chats' delegated helpers, as deleting
      # each chat would; one that will not stop makes the delete retryable.
      if not await cancel_active_delegations_for_chat(db, chat_id):
        raise HTTPException(
          409, "Could not stop a project agent's delegated work yet; retry.",
        )
      db.rollback()
      if is_chat_running(chat_id):
        try:
          stopped, _ = await stop_chat_for(chat_id, db=db)
        except Exception:
          log.warning("Failed to stop project chat %s during delete", chat_id)
          stopped = False
        if not stopped:
          raise HTTPException(
            409, "Could not stop an active project agent; retry."
          )
    # One timestamp and one commit make the project and all currently-live chats
    # a recovery unit. Chats deleted earlier keep their own tombstone and are not
    # unexpectedly recovered with the project.
    # Create and delete share each chat's transition lock (see delete_chat).
    async with contextlib.AsyncExitStack() as transitions:
      for chat_id in sorted(chat_ids):
        await transitions.enter_async_context(
          chat_queue.get_transition_lock(chat_id),
        )
      with PROJECT_LIFECYCLE_LOCK:
        with drawer_pins.serialized_write():
          db.rollback()
          project = _live_project(db, project_id)
          chats = db.query(models.Chat).filter(
            models.Chat.project_id == project_id,
            models.Chat.deleted_at.is_(None),
          ).all()
          chat_ids = [str(chat.id) for chat in chats]
          # Delegated work that started while deletion was waiting must prevent
          # the tombstone; creation rechecks its parent under the same locks.
          if any(active_delegation_ids_for_chat(db, chat_id) for chat_id in chat_ids):
            raise HTTPException(
              409, "Delegated work started while deletion was waiting; retry.",
            )
          for chat_id in chat_ids:
            bump_run_generation(chat_id)
          deleted_at = now_naive_utc()
          project.deleted_at = deleted_at
          from app.shared_app_retention import stage_project_shared_app_delete
          stage_project_shared_app_delete(db, str(project.id), deleted_at)
          from app.chat_waits import stage_cancel_waits_for_chat
          from app.decision_cards import stage_delete_decisions
          from app.goal_dependencies import stage_retire_chat_dependencies
          for chat in chats:
            stage_delete_decisions(db, chat)
            stage_retire_chat_dependencies(db, chat.id)
            stage_cancel_waits_for_chat(db, chat.id)
            chat.deleted_at = deleted_at
          recovery_notification_id = stage_recovery_notification(
            db,
            owner_id=owner.id,
            resource_type="project",
            resource_id=str(project.id),
            resource_generation=recovery_resource_generation(
              "project", project.created_at,
            ),
            deleted_at=project.deleted_at,
            expires_at=project.deleted_at + SOFT_DELETE_TTL,
            resource_name=project.name or "Untitled project",
          )
          db.commit()
    from app import secure_inputs
    for chat_id in chat_ids:
      questions.cancel(chat_id)
      secure_inputs.cancel_chat(chat_id)
      mark_chat_deleted(chat_id)
      try:
        await _finish_run(chat_id, terminal_status="stopped")
      except Exception:
        log.exception(
          "Project %s was deleted but chat %s run cleanup failed",
          project_id, chat_id,
        )
      get_system_broadcast().publish(
        {"type": "chat_deleted", "chatId": chat_id}
      )
    get_system_broadcast().publish({
      "type": "project_deleted",
      "projectId": project_id,
      "chatIds": chat_ids,
    })
    publish_recovery_notification(recovery_notification_id)
    from app.routes.project_documents import recheck_access
    recheck_access(project_id)
  # Their agents' waiting key requests could only be answered on their cards.
  # Withdrawn together after the lifecycle gate, so a vault that hangs delays
  # this response by one vault timeout, never one per chat, and never holds
  # the gate; only requests made up to the deletion go (``forget_chat``).
  from app import key_vault
  await key_vault.forget_chats(chat_ids, deleted_at)
  return Response(status_code=204, headers={
    "X-Recovery-Notification-Id": recovery_notification_id,
  })


@router.post("/{project_id}/recover", dependencies=[Depends(reject_cross_site)])
async def recover_project(
  project_id: str,
  body: schemas.RecoveryRequest | None = None,
  # Whether the people who joined by link, and its unused invite links, come
  # back with it. A project that had any is not recovered until the owner
  # says (409 ``link_access_choice``): a link is a bearer pass, and bringing
  # it back silently would hand the project to whoever holds it.
  link_access: Literal["keep", "end"] | None = Query(default=None),
  owner: models.Owner = Depends(get_current_owner_for_full_access_control),
  db: Session = Depends(get_db),
):
  async with serialize_project_lifecycle(project_id):
    completed_at = None
    already_completed = False
    with PROJECT_LIFECYCLE_LOCK:
      with drawer_pins.serialized_write():
        db.rollback()
        project = db.query(models.Project).filter(
          models.Project.id == project_id,
        ).first()
        if project is None:
          raise HTTPException(404, "Project not found.")
        if body is not None:
          completed_at = validate_recovery_action(
            db, owner_id=owner.id, notification_id=body.notification_id,
            resource_type="project", resource_id=str(project_id),
            resource_generation=recovery_resource_generation(
              "project", project.created_at,
            ),
            deleted_at=project.deleted_at,
            link_access=link_access,
          )
          already_completed = completed_at is not None
        if already_completed:
          chats = _live_project_chat_rows(db, project.id)
        else:
          if project.deleted_at is None:
            raise HTTPException(404, "Project not found or not deleted.")
          if now_naive_utc() - project.deleted_at >= SOFT_DELETE_TTL:
            raise HTTPException(410, "Recovery window has expired.")
          if not _project_root(project).is_dir():
            raise HTTPException(409, "Project files are unavailable.")
          if link_access is None:
            link_members = _link_members(db, str(project.id))
            open_invites = _open_link_invites(db, str(project.id)).all()
            if link_members or open_invites:
              unclear = sum(map(_unclear_invite, open_invites))
              raise HTTPException(409, {
                "code": "link_access_choice",
                "message": "Choose whether the people who joined by link come back.",
                "link_members": len(link_members),
                "open_links": len(open_invites) - unclear,
                "unclear_invites": unclear,
              })
          deleted_at = project.deleted_at
          from app.shared_app_retention import stage_project_shared_app_recovery
          stage_project_shared_app_recovery(db, str(project.id), deleted_at)
          chats = db.query(models.Chat).filter(
            models.Chat.project_id == project.id,
            models.Chat.deleted_at == deleted_at,
          ).all()
          if link_access == "end":
            left_out = _stage_end_link_access(db, str(project.id))
            chats = [chat for chat in chats if chat.id not in left_out]
          project.deleted_at = None
          for chat in chats:
            chat.deleted_at = None
          if body is not None:
            completed_at = complete_recovery_action(
              db,
              owner_id=owner.id,
              notification_id=body.notification_id,
              resource_type="project",
              resource_id=str(project.id),
              resource_generation=recovery_resource_generation(
                "project", project.created_at,
              ),
              link_access=link_access,
            )
          db.commit()
    if link_access == "end":
      from app import project_feed
      project_feed.touch(str(project.id), "members", "chats")
    # Repeat these idempotent post-commit steps for a completed receipt. The
    # first request may have committed the database transaction and then lost
    # its response before the in-memory registry or live shell converged.
    for chat in chats:
      recover_chat_generation(chat.id)
      get_system_broadcast().publish(
        {"type": "chat_recovered", "chatId": str(chat.id)}
      )
    get_system_broadcast().publish({
      "type": "project_recovered",
      "projectId": str(project.id),
      "chatIds": [str(chat.id) for chat in chats],
    })
    # Members' chats come back with the project, but the owner is told only
    # of her own (the system stream leaves theirs out of the events too).
    response = _project_response(project, _live_project_chat_rows(db, project.id))
    if completed_at is not None:
      response["completed_at"] = completed_at
    return response


@router.get("/{project_id}/files")
def list_project_files(
  project_id: str,
  path: str = Query(default="", max_length=2048),
  recursive: bool = False,
  principal: ProjectPrincipal = Depends(get_project_principal),
  db: Session = Depends(get_db),
):
  """One folder's entries, or — with ``recursive`` — every file under it.

  The recursive form exists for whole-project features (the composer's
  @-mention file search); it returns files only, in breadth-first order, with
  the same entry shape and the same symlink/`artifacts/` exclusions as the
  flat listing, capped by the shared list limit.
  """
  project = _project_for(db, project_id, principal, "viewer")
  root, directory = _resolve_project_path(project, path)
  if not directory.exists():
    return {"path": path, "entries": [], "searchable": True}
  if not directory.is_dir():
    raise HTTPException(400, "Path is not a directory.")

  # `artifacts/` at the root is managed build output surfaced above the source
  # tree, not a second editable copy of the same result. Git review hides the
  # same folder, so the tree and the change list agree on what is source.
  # ``searchable``: this server also searches the project's text (``/search``
  # below), which a member's newer Möbius asks before relying on it.
  return {**workspace_files.list_entries(
    root, directory,
    path=path,
    recursive=recursive,
    hidden_dirs=workspace_files.GIT_METADATA_NAMES,
    hidden_root_dirs=project_git.PROJECT_VISIBILITY.hidden_root_dirs,
  ), "searchable": True}


@router.get("/{project_id}/search")
def search_project(
  project_id: str,
  q: str = Query(min_length=1, max_length=project_search.MAX_QUERY),
  cursor: str | None = Query(default=None, max_length=4200),
  principal: ProjectPrincipal = Depends(get_project_principal),
  db: Session = Depends(get_db),
):
  """One page of file names and lines of text matching ``q`` across every
  file the project shares (``project_search``); ``next`` asks for the rest."""
  project = _project_for(db, project_id, principal, "viewer")
  try:
    return project_search.search(_project_root(project), q, cursor)
  except project_search.BadCursor as exc:
    raise HTTPException(400, "That search can’t continue. Search again.") from exc


@router.get("/{project_id}/changes")
def list_project_changes(
  project_id: str,
  after: int | None = Query(default=None, ge=0),
  principal: ProjectPrincipal = Depends(get_project_principal),
  db: Session = Depends(get_db),
):
  """Return a reconnect cursor and path-only changes after it.

  Omitting ``after`` establishes a baseline without replaying project history.
  A cursor older than the bounded log receives the retained tail; clients treat
  a project-wide or truncated result as a full workspace refresh. The change
  stream (``project_change_stream``) pushes the same pages as they happen.
  """
  project = _project_for(db, project_id, principal, "viewer")
  return change_page(db, project, after, joined_at(db, principal))


def change_page(
  db: Session, project: models.Project, after: int | None, joined: datetime | None = None,
) -> dict[str, Any]:
  """The changes after a cursor, as the polling route and the change stream
  both serve them: at most 100, with the cursor to continue from and whether
  the client missed a pruned stretch. A member who ``joined`` gets none from
  before that (``joined_at``)."""
  latest = db.query(models.ProjectChange.id).filter(
    models.ProjectChange.project_id == project.id,
  ).order_by(models.ProjectChange.id.desc()).limit(1).scalar() or 0
  if after is None:
    return {"cursor": latest, "changes": [], "truncated": False}
  if joined is not None:
    after = max(after, db.query(func.max(models.ProjectChange.id)).filter(
      models.ProjectChange.project_id == project.id, models.ProjectChange.created_at < joined,
    ).scalar() or 0)
  oldest = db.query(models.ProjectChange.id).filter(
    models.ProjectChange.project_id == project.id,
  ).order_by(models.ProjectChange.id.asc()).limit(1).scalar()
  rows = db.query(models.ProjectChange).filter(
    models.ProjectChange.project_id == project.id,
    models.ProjectChange.id > after,
  ).order_by(models.ProjectChange.id.asc()).limit(101).all()
  # An explicit cursor older than the retained tail means the client missed a
  # pruned segment even when fewer than 101 current rows remain.
  truncated = len(rows) > 100 or (oldest is not None and after < oldest)
  rows = rows[:100]
  cursor = rows[-1].id if rows else max(after, latest)
  return {
    "cursor": cursor,
    "changes": [_change_view(row) for row in rows],
    "truncated": truncated,
  }


@router.get("/{project_id}/file")
def read_project_file(
  project_id: str,
  path: str = Query(min_length=1, max_length=2048),
  download: bool = False,
  principal: ProjectPrincipal = Depends(get_project_principal),
  db: Session = Depends(get_db),
):
  project = _project_for(db, project_id, principal, "viewer")
  root, target = _resolve_project_path(project, path)
  held = None
  if not download:
    from app import text_sessions
    # Whether the file's co-editing session holds typing it could not write
    # yet: an editor keeps its own typing on top unsaved until it is not.
    # Asked before the file is read: asked after, typing written in between
    # would be missing from this text with nothing held any more, which reads
    # as someone having removed it.
    held = text_sessions.held_now(project_id, target.relative_to(root).as_posix())
  try:
    payload, media_type = workspace_files.read_file(target, path)
  except FileNotFoundError as exc:
    raise HTTPException(404, "File not found.") from exc
  except OverflowError as exc:
    raise HTTPException(413, "File is too large to open in Projects.")
  if not download and payload is not None:
    payload["held"] = held
    return payload
  revision = workspace_files.file_revision(target)
  return FileResponse(
    target,
    media_type=media_type,
    filename=target.name if download else None,
    headers={"ETag": revision} if revision else None,
  )


@contextlib.contextmanager
def _project_git(db: Session, project: models.Project):
  """Möbius's Git in this project: the repository's own settings are
  untrusted while the project is confined (``project_git``), and a refusal is
  an owner-actionable 409."""
  from app import project_agent_access
  try:
    with project_git.untrusted_settings(
      project_agent_access.is_confined(db, project), repository=project.github_repository,
    ):
      yield
  except project_git.GitProjectError as exc:
    raise HTTPException(409, str(exc)) from exc


@dataclass(frozen=True)
class _HistoryReader:
  """Who is looking at a project's versions: the owner sees all of them, a
  member those made since they joined (``project_history.seen_from``)."""
  project: project_history.Recorded
  me: str
  owner_name: str
  since: str | None = None

  def view(self, version: project_history.Version) -> dict[str, Any]:
    authors = []
    for actor in (version.actor, *version.others):
      theirs = actor.key.startswith("member:")
      author = {
        "name": actor.name if theirs else self.owner_name,
        "you": actor.key == self.me if theirs else self.me == "owner",
        "agent": actor.is_agent,
      }
      if author not in authors:
        authors.append(author)
    return {
      "id": version.id, "title": version.title, "at": version.at, "authors": authors,
      "first": version.first, "undoes": version.undoes, "undone_by": version.undone_by,
      "file_count": len(version.files), "aside": list(version.aside[:3]), "aside_count": len(version.aside),
      "files": [dataclasses.asdict(file) for file in version.files[:project_history.FILES_LISTED]],
    }


async def _history_reader(
  db: Session, project_id: str, principal: ProjectPrincipal, minimum_role: str = "viewer",
) -> _HistoryReader | None:
  """None when Möbius does not keep the project's history (an app's own)."""
  _project_for(db, project_id, principal, minimum_role)
  project = await asyncio.to_thread(project_history.recorded_project, project_id)
  if project is None:
    return None
  if principal.is_owner:
    return _HistoryReader(project, "owner", project.owner.name)
  since = await project_history.admit(project_id, principal.member_id)
  if since is None:
    raise HTTPException(503, "Changes are not ready yet. Try again in a moment.")
  return _HistoryReader(project, _presence_actor(principal), await _owner_label(db, principal.owner), since)


async def _version_reader(
  db: Session, project_id: str, principal: ProjectPrincipal, minimum_role: str = "viewer",
) -> _HistoryReader:
  reader = await _history_reader(db, project_id, principal, minimum_role)
  if reader is None:
    raise HTTPException(409, "Möbius does not keep this project's history by itself.")
  return reader


@router.get("/{project_id}/history")
async def get_project_history(
  project_id: str,
  before: str | None = Query(default=None, max_length=64),
  principal: ProjectPrincipal = Depends(get_project_principal),
  db: Session = Depends(get_db),
):
  """The versions Möbius saved of this project by itself, newest first
  (``project_history``); ``recorded`` is False for one it does not keep, and
  ``paused`` says that new changes are not kept until there is room."""
  reader = await _history_reader(db, project_id, principal)
  if reader is None:
    return {"recorded": False, "paused": False, "versions": [], "more": False}
  await project_history.catch_up(reader.project)
  page = 50
  try:
    found = await asyncio.to_thread(
      project_history.versions, project_id, limit=page + 1, before=before, since=reader.since,
    )
  except project_history.NoSuchVersion:
    raise HTTPException(404, "That version is not in this project's history.") from None
  return {
    "recorded": True, "paused": await asyncio.to_thread(project_history.paused, project_id),
    "versions": [reader.view(version) for version in found[:page]], "more": len(found) > page,
  }


@router.get("/{project_id}/history/{version_id}")
async def get_project_version(
  project_id: str,
  version_id: str,
  principal: ProjectPrincipal = Depends(get_project_principal),
  db: Session = Depends(get_db),
):
  """One version, however old it is (an open tab shows it without the list)."""
  reader = await _version_reader(db, project_id, principal)
  try:
    return reader.view(await asyncio.to_thread(project_history.version, project_id, version_id, since=reader.since))
  except project_history.NoSuchVersion:
    raise HTTPException(404, "That version is not in this project's history.") from None


@router.get("/{project_id}/history/{version_id}/diff")
async def get_project_version_diff(
  project_id: str,
  version_id: str,
  path: str = Query(min_length=1, max_length=2048),
  principal: ProjectPrincipal = Depends(get_project_principal),
  db: Session = Depends(get_db),
):
  """What one version did to one file."""
  reader = await _version_reader(db, project_id, principal)
  try:
    return await asyncio.to_thread(project_history.file_diff, project_id, version_id, path, since=reader.since)
  except project_history.NoSuchVersion:
    raise HTTPException(404, "That version did not change this file.") from None


@router.post(
  "/{project_id}/history/{version_id}/undo", dependencies=[Depends(reject_cross_site)],
)
async def undo_project_version(
  project_id: str,
  version_id: str,
  principal: ProjectPrincipal = Depends(get_project_principal),
  db: Session = Depends(get_db),
):
  """Take one version's changes back, or with an undo's own id put them back.
  It lands through the project's write path as one changeset. ``changed`` is 0
  when there was nothing left to do; ``missed`` names files that could not be
  changed after all."""
  reader = await _version_reader(db, project_id, principal, "editor")
  project = reader.project
  try:
    with _storage_refusals():
      async with fs_locks.source_dir_lock(str(project.root)):
        undone = await settled.run_settled(
          project_history.undo, project, version_id, project_history.Actor(*_change_actor(principal)),
          since=reader.since,
        )
  except project_history.NoSuchVersion:
    raise HTTPException(404, "That version cannot be undone.") from None
  except project_mutations.AuthorMayNotWrite:
    raise HTTPException(403, "You can no longer edit this project. Nothing was changed.") from None
  except project_history.ChangedSince as exc:
    raise HTTPException(409, {
      "code": "changed_since", "paths": exc.paths, "titles": exc.titles, "taken": exc.taken,
      "message": "Later changes are in the way, so nothing was undone.",
    }) from None
  except project_history.NoRoom:
    raise HTTPException(507, {
      "code": "storage_low",
      "message": "Möbius is low on storage, so nothing was undone. Free up some space and try again.",
    }) from None
  _publish_landed(db, project.id, undone.outcomes)
  project_history.announce(project.id)
  return {
    "version": undone.version, "changed": len(undone.outcomes) - len(undone.missed), "missed": undone.missed,
  }


def _seen_files(
  db: Session, project: models.Project, principal: ProjectPrincipal,
) -> frozenset[tuple[str, str]] | None:
  """Every file the project held since a member joined, when the last commit
  is older than that and so may hold what was removed before; None when it may
  be compared with in full (``project_git.project_status``)."""
  joined = joined_at(db, principal)
  if joined is None or project_git.last_commit_at(_project_root(project)) >= joined:
    return None
  start = project_history.seen_from(str(project.id), principal.member_id)
  # Not settled yet, or a project whose history is an app's: only new files.
  return frozenset() if start is None else project_history.files_since(str(project.id), start)


@router.get("/{project_id}/git/status")
def get_project_git_status(
  project_id: str,
  principal: ProjectPrincipal = Depends(get_project_principal),
  db: Session = Depends(get_db),
):
  project = _project_for(db, project_id, principal, "viewer")
  root = _project_root(project)
  with _project_git(db, project):
    status = project_git.project_status(root, seen=_seen_files(db, project, principal))
    app_id = linked_app_id(project.template_snapshot_json)
    if app_id:
      app = db.get(models.App, app_id)
      status["app_build"] = (
        project_git.applied_source_status(root, app.source_commit, status)
        if app and Path(app.source_dir).resolve() == root.resolve()
        else {"state": "unknown"}
      )
  return status


def _member_edits(db: Session, project: models.Project) -> list[project_git.MemberEdit]:
  """What members, and the agents in their own chats, changed (the change log),
  wherever their files were moved since."""
  members = {f"member:{id}": str(name) for id, name in db.query(
    models.ProjectMember.id, models.ProjectMember.display_name,
  ).filter(models.ProjectMember.project_id == project.id)}
  if not members:
    return []
  edits: list[project_git.MemberEdit] = []
  moves: deque[tuple[str, str]] = deque()  # those made after the change at hand, in order
  for change in db.query(models.ProjectChange).filter(
    models.ProjectChange.project_id == project.id, models.ProjectChange.path.isnot(None),
    # An empty folder is nothing a commit holds; what others put in it is theirs.
    models.ProjectChange.kind != "folder_created",
  ).order_by(models.ProjectChange.id.desc()):
    path = change.path
    if change.kind != "path_deleted":
      for old, new in moves:
        if path == old or path.startswith(f"{old}/"):
          path = new + path[len(old):]
    if change.kind == "path_moved" and change.prior_path:
      moves.appendleft((change.prior_path, change.path))
    paths = tuple(name for name in (path, change.prior_path) if name)
    edits.extend(project_git.MemberEdit(members[key], paths, change.created_at)
                 for key in {change.actor_key, *(change.author_keys or ())} & members.keys())
  return edits


@router.post(
  "/{project_id}/git/init", dependencies=[Depends(reject_cross_site)],
)
async def initialize_project_git(
  project_id: str,
  principal: ProjectPrincipal = Depends(get_project_principal),
  db: Session = Depends(get_db),
):
  project = _project_for(db, project_id, principal, "maintainer")
  with _project_git(db, project):
    async with fs_locks.source_dir_lock(str(_project_root(project))):
      return await settled.run_settled(
        project_git.initialize_project, _project_root(project), _member_edits(db, project),
      )


@router.post(
  "/{project_id}/git/commit", dependencies=[Depends(reject_cross_site)],
)
async def commit_project_git(
  project_id: str,
  body: ProjectCommit,
  principal: ProjectPrincipal = Depends(get_project_principal),
  db: Session = Depends(get_db),
):
  project = _project_for(db, project_id, principal, "maintainer")
  with _project_git(db, project):
    async with fs_locks.source_dir_lock(str(_project_root(project))):
      return await settled.run_settled(
        project_git.commit_project, _project_root(project), body.message, body.expected_head,
        _member_edits(db, project),
      )


@router.post(
  "/{project_id}/git/discard", dependencies=[Depends(reject_cross_site)],
)
async def discard_project_git_changes(
  project_id: str,
  body: ProjectDiscard,
  owner: models.Owner = Depends(get_current_owner),
  db: Session = Depends(get_db),
):
  """Take the changed files in ``paths`` back to the last commit. It lands
  through the project's write path as one changeset, so open pages and live
  copies follow and what each file held stays in its versions
  (``project_versions``). Nothing is committed. Once files have landed the
  discard has happened: a later Git failure is reported with it, and the
  landed changes are published either way."""
  project = _live_project(db, project_id)
  root = _project_root(project)
  paths = [_resolve_project_path(project, path)[1].relative_to(root).as_posix() for path in body.paths]
  landed: _DiscardLanded | None = None
  try:
    with _project_git(db, project):
      async with fs_locks.source_dir_lock(str(root)):
        try:
          landed = await settled.run_settled(
            _discard_to_last_commit, str(project.id), root, paths,
            actor_key="owner", display_name=owner.username or "Owner",
          )
        except project_writes.ChangedMeanwhile:
          raise HTTPException(409, "A file changed while its changes were being discarded. Try again.") from None
        status = await settled.run_settled(project_git.project_status, root)
  finally:
    if landed is not None:
      _publish_landed(db, project.id, landed.outcomes)
  return {**status, "changed": landed.changed, "staging_error": landed.staging_error}


@dataclass(frozen=True)
class _DiscardLanded:
  """A discard whose files have landed. ``staging_error`` is set when Git's
  index could not be taken back afterwards: the files are back, but Git
  still lists them as staged."""
  changed: int
  outcomes: list[project_mutations.Outcome]
  staging_error: str | None = None


def _discard_to_last_commit(
  project_id: str, root: Path, paths: list[str], *, actor_key: str, display_name: str,
) -> _DiscardLanded:
  """The discard itself, under the caller's source lock: plan from Git, land
  the files as one changeset, then unstage them."""
  steps = project_git.discard_plan(root, paths, max_bytes=project_versions.MAX_VERSION_BYTES)
  changes = []
  for step in steps:
    if step.current is None and step.committed is None:
      continue  # a new file only Git's index still holds: unstaging drops it
    base = None
    if step.current is not None:
      # Kept first: should the file change again before it lands, the two
      # edits combine from this version rather than one replacing the other.
      base = project_versions.keep(project_id, step.current)
    changes.append(project_mutations.Change(
      path=step.path, content=step.committed, base_revision=base,
      executable=step.executable if step.committed is not None else None,
    ))
  _txn, outcomes = project_mutations.apply_changes(
    project_id=project_id, root=root, changes=changes, actor_key=actor_key, display_name=display_name,
  ) if changes else ("", [])
  staged = [step.path for step in steps if step.staged]
  try:
    if staged:
      project_git.unstage(root, staged)
  except project_git.GitProjectError:
    # Another Git process (an agent's add or commit) can hold the index.
    # Discarding the same files again only unstages them.
    return _DiscardLanded(len(steps), outcomes, (
      "Changes discarded, but Git's staging area could not be updated. "
      "Discard them again once other Git work in this project finishes."
    ))
  return _DiscardLanded(len(steps), outcomes)


@router.get("/{project_id}/git/diff")
def get_project_git_diff(
  project_id: str,
  path: str = Query(min_length=1, max_length=2048),
  principal: ProjectPrincipal = Depends(get_project_principal),
  db: Session = Depends(get_db),
):
  project = _project_for(db, project_id, principal, "viewer")
  root, target = _resolve_project_path(project, path)
  with _project_git(db, project):
    seen = _seen_files(db, project, principal)
    if not target.is_file():
      relative = target.relative_to(root).as_posix()
      deleted = any(row["path"] == relative and row["status"] == "deleted"
                    for row in project_git.project_status(root, seen=seen)["changes"])
      if not deleted:
        raise HTTPException(404, "File not found.")
    return project_git.project_file_diff(root, target, seen=seen)


@router.get("/{project_id}/git/remote")
def get_project_git_remote(
  project_id: str,
  _: models.Owner = Depends(get_current_owner),
  db: Session = Depends(get_db),
):
  project = _live_project(db, project_id)
  with _project_git(db, project):
    return {
      **project_git.project_remote_status(_project_root(project)),
      "github_connected": github_auth.get_token() is not None,
    }


@router.post(
  "/{project_id}/git/remote", dependencies=[Depends(reject_cross_site)],
)
async def connect_project_git_remote(
  project_id: str,
  body: ProjectRemoteConnect,
  _: models.Owner = Depends(get_current_owner),
  db: Session = Depends(get_db),
):
  project = _live_project(db, project_id)
  root = _project_root(project)

  def connect() -> dict:
    # The owner's choice, kept outside the project's folder: a confined
    # project's fetch and push reach only this repository.
    project.github_repository = project_git.connect_github_remote(
      root, body.repository, _member_edits(db, project),
    )
    db.commit()
    return project_git.project_remote_status(root)

  with _project_git(db, project):
    async with fs_locks.source_dir_lock(str(root)):
      status = await settled.run_settled(connect)
  return {**status, "github_connected": github_auth.get_token() is not None}


def _require_project_github_connection() -> None:
  if github_auth.get_token() is None:
    raise HTTPException(409, "Connect GitHub before synchronizing this project.")


@router.post(
  "/{project_id}/git/fetch", dependencies=[Depends(reject_cross_site)],
)
def fetch_project_git_remote(
  project_id: str,
  _: models.Owner = Depends(get_current_owner),
  db: Session = Depends(get_db),
):
  project = _live_project(db, project_id)
  _require_project_github_connection()
  with _project_git(db, project):
    return {
      **project_git.fetch_project(_project_root(project)),
      "github_connected": True,
    }


@router.post(
  "/{project_id}/git/pull", dependencies=[Depends(reject_cross_site)],
)
async def pull_project_git_remote(
  project_id: str,
  body: ProjectRemoteAction,
  owner: models.Owner = Depends(get_current_owner),
  db: Session = Depends(get_db),
):
  from app import project_knowledge
  project = _live_project(db, project_id)
  _require_project_github_connection()
  root = _project_root(project)
  with _project_git(db, project):
    async with fs_locks.source_dir_lock(str(root)):
      result = await settled.run_settled(
        project_git.pull_project, root, body.expected_head,
        before_replacing=partial(
          project_knowledge.forget_filed, Path(get_settings().data_dir), project.id,
        ),
      )
  project.updated_at = now_naive_utc()
  change = append_project_change(
    db,
    project_id=project.id,
    kind="git_pulled",
    path=None,
    actor_key="owner",
    display_name=owner.username or "Owner",
  )
  db.commit()
  _publish_project_change(project.id, change)
  return {**result, "github_connected": True}


@router.post(
  "/{project_id}/git/push",
  dependencies=[Depends(reject_cross_site), Depends(require_account_owner_control)],
)
def push_project_git_remote(
  project_id: str,
  body: ProjectRemotePush,
  _: models.Owner = Depends(get_current_owner_for_lifecycle_control),
  db: Session = Depends(get_db),
):
  project = _live_project(db, project_id)
  if body.confirmed is not True:
    raise HTTPException(400, "Confirm the reviewed commits before pushing.")
  _require_project_github_connection()
  with _project_git(db, project):
    return {
      **project_git.push_project(
        _project_root(project), body.expected_head, body.expected_push_branch,
        body.expected_repository,
      ),
      "github_connected": True,
    }


class ProjectGeneralMemory(BaseModel):
  model_config = ConfigDict(extra="forbid")

  enabled: bool


def _knowledge_view(
  db: Session, project: models.Project, *, for_owner: bool,
) -> dict[str, Any]:
  from app import general_memory, project_agent_access, project_knowledge
  knowledge = project_knowledge.read(
    Path(get_settings().data_dir), project, _project_root(project),
  )
  view = project_knowledge.view(knowledge)
  if for_owner:
    # What the owner's memory may be used for is theirs to see and set. A
    # locked-down project's agents never get it, whatever is chosen here.
    view["general_memory"] = {
      "enabled": general_memory.chosen(project.id),
      "locked": project_agent_access.is_confined(db, project),
    }
  return view


@router.get("/{project_id}/knowledge")
def get_project_knowledge(
  project_id: str,
  principal: ProjectPrincipal = Depends(get_project_principal),
  db: Session = Depends(get_db),
):
  """The project's instructions, skills, memory and references
  (``project_knowledge``). Content edits use the ordinary file endpoints;
  only the owner's review of an outside project is knowledge-specific."""
  project = _project_for(db, project_id, principal, "viewer")
  return _knowledge_view(db, project, for_owner=principal.is_owner)


@router.get("/{project_id}/knowledge/notes")
def get_project_notes(
  project_id: str,
  principal: ProjectPrincipal = Depends(get_project_principal),
  db: Session = Depends(get_db),
):
  """The project's shared memory as linked notes (``project_notes``), and the
  facts agents saved that are not filed into them yet. The notes' text is read
  and edited as ordinary project files. Facts left out of the notes are the
  owner's to see only: one may have been left out for being private."""
  from app import project_facts, project_filing, project_knowledge
  project = _project_for(db, project_id, principal, "viewer")
  member = None if principal.is_owner else db.get(models.ProjectMember, principal.member_id)
  waiting = project_facts.waiting(db, project.id, member)
  return {
    **project_knowledge.notes_view(project_knowledge.read(
      Path(get_settings().data_dir), project, _project_root(project),
    )),
    "waiting": [{"id": fact.id, "text": fact.text} for fact in waiting],
    "left_out": [
      {"id": fact.id, "text": fact.text, "why": fact.why}
      for fact in (project_facts.left_out(db, project.id) if principal.is_owner else ())
    ],
    "filing": project_filing.running(project.id),
    "filing_failed": project_filing.failed(db, project.id),
  }


@router.post(
  "/{project_id}/knowledge/review", dependencies=[Depends(reject_cross_site)],
)
def review_project_knowledge(
  project_id: str,
  _: models.Owner = Depends(get_current_owner_for_owner_input),
  db: Session = Depends(get_db),
):
  """The owner turns on an outside project's instructions and skills.

  Only the owner's own input counts: an agent's owner-scoped token must not
  approve instructions that would then steer that same agent."""
  from app import project_knowledge
  project = _live_project(db, project_id)
  project_knowledge.mark_reviewed(Path(get_settings().data_dir), project.id)
  return _knowledge_view(db, project, for_owner=True)


@router.put(
  "/{project_id}/knowledge/general-memory", dependencies=[Depends(reject_cross_site)],
)
def set_project_general_memory(
  project_id: str,
  body: ProjectGeneralMemory,
  _: models.Owner = Depends(get_current_owner_for_owner_input),
  db: Session = Depends(get_db),
):
  """The owner lets this project's agents use what Möbius knows from outside
  it, or not (``general_memory``). Their own input only: an agent told to work
  without it must not turn it back on."""
  from app import project_knowledge
  project = _live_project(db, project_id)
  project_knowledge.set_general_memory(
    Path(get_settings().data_dir), project.id, body.enabled,
  )
  return _knowledge_view(db, project, for_owner=True)


@router.put(
  "/{project_id}/file", dependencies=[Depends(reject_cross_site)],
)
async def write_project_file(
  project_id: str,
  body: FileWrite,
  request: Request,
  path: str = Query(min_length=1, max_length=2048),
  force: bool = Query(default=False),
  principal: ProjectPrincipal = Depends(get_project_principal),
  db: Session = Depends(get_db),
):
  project = _project_for(db, project_id, principal, "editor")
  _require_file_path(path)
  root, target = _resolve_project_path(project, path)
  if target == root:
    raise HTTPException(400, "A project root is not a file.")
  _require_save_precondition(
    principal, force, "expected_revision" in body.model_fields_set,
    target.relative_to(root).as_posix(),
  )
  return await _save_project_file(
    db, project, principal, root, target,
    workspace_files.encoded_text(body.content), body.expected_revision,
    force=force, opened_revision=body.opened_revision,
    author=_reported_author(request, principal), txn_id=_reported_transaction(request),
  )


@router.put(
  "/{project_id}/file-bytes", dependencies=[Depends(reject_cross_site)],
)
async def write_project_file_bytes(
  project_id: str,
  request: Request,
  path: str = Query(min_length=1, max_length=2048),
  force: bool = Query(default=False),
  principal: ProjectPrincipal = Depends(get_project_principal),
  db: Session = Depends(get_db),
):
  """Write an image/PDF/asset without coercing it through JSON text."""
  content = await workspace_files.read_write_body(request)
  project = _project_for(db, project_id, principal, "editor")
  _require_file_path(path)
  root, target = _resolve_project_path(project, path)
  if target == root:
    raise HTTPException(400, "A project root is not a file.")
  named, expected_revision = workspace_files.revision_precondition(request)
  _require_save_precondition(
    principal, force, named, target.relative_to(root).as_posix(),
  )
  return await _save_project_file(
    db, project, principal, root, target, content, expected_revision,
    force=force, opened_revision=_opened_revision_header(request),
    author=_reported_author(request, principal), txn_id=_reported_transaction(request),
  )


def _reported_transaction(request: Request) -> str | None:
  """``X-Mobius-Transaction``: the writer's own name for this one save, kept
  on its change row: a collaborator's Möbius can follow the change across
  both servers, and an editor that never heard back can send the same save
  again without landing it twice. Only an identifier; it grants nothing."""
  value = (request.headers.get(TRANSACTION_HEADER) or "").strip()
  return value if re.fullmatch(r"[A-Za-z0-9-]{8,64}", value) else None


def _opened_revision_header(request: Request) -> str | None:
  """``X-Mobius-Opened-Revision`` on a raw-body save: what it was typed on."""
  value = request.headers.get(OPENED_REVISION_HEADER)
  if value is None:
    return None
  revision = workspace_files.parse_revision(value)
  if revision is None:
    raise HTTPException(400, f"{OPENED_REVISION_HEADER} must contain a file revision.")
  return revision


def _reported_author(request: Request, principal: ProjectPrincipal) -> str | None:
  """A collaborator's own Möbius says when the edit it forwards was made by
  that person's assistant (``X-Mobius-Edited-By``: the assistant's name).
  It only qualifies the member's own name, so nobody can pass an edit off
  as someone else's."""
  if principal.is_owner:
    return None
  assistant = (request.headers.get(EDITED_BY_HEADER) or "").strip()[:80]
  if not assistant:
    return None
  return f"{principal.display_name or 'Collaborator'} (assistant: {assistant})"


class ChangesetEntry(BaseModel):
  model_config = ConfigDict(extra="forbid")

  path: str = Field(min_length=1, max_length=2048)
  # base64 of the new content; null removes the file.
  content: str | None = Field(default=None, max_length=(workspace_files.WRITE_MAX * 4) // 3 + 8)
  base_revision: str | None = Field(default=None, max_length=64)
  opened_revision: str | None = Field(default=None, max_length=64)
  # The file's path before this change when the change also renames it
  # (``path`` is its new name); it moves in the same transaction.
  from_path: str | None = Field(default=None, min_length=1, max_length=2048)


class ChangesetBody(BaseModel):
  model_config = ConfigDict(extra="forbid")

  txn_id: str = Field(pattern=r"^[A-Za-z0-9-]{8,64}$")
  changes: list[ChangesetEntry] = Field(min_length=1, max_length=200)


CHANGESET_MAX_BYTES = 24 * 1024 * 1024


@router.post("/{project_id}/changeset", dependencies=[Depends(reject_cross_site)])
async def apply_project_changeset(
  project_id: str,
  body: ChangesetBody,
  request: Request,
  principal: ProjectPrincipal = Depends(get_project_principal),
  db: Session = Depends(get_db),
):
  """Several files changed together, landed as one transaction through the
  project's write path (``project_mutations``), so nobody here ever sees
  part of it. Each entry names the version it was made from; edits made here
  meanwhile are combined, same-line edits recorded as clashes. Answers each
  file's outcome, with the combined content where it differs from what was
  sent."""
  import base64 as b64
  project = _project_for(db, project_id, principal, "editor")
  root = _project_root(project)
  changes, total = [], 0
  for entry in body.changes:
    _require_file_path(entry.path)
    _root, target = _resolve_project_path(project, entry.path)
    if target == root:
      raise HTTPException(400, "A project root is not a file.")
    content = None
    if entry.content is not None:
      try:
        content = b64.b64decode(entry.content, validate=True)
      except ValueError as exc:
        raise HTTPException(400, f"{entry.path}: content is not base64.") from exc
      total += len(content)
      if len(content) > workspace_files.WRITE_MAX or total > CHANGESET_MAX_BYTES:
        raise HTTPException(413, workspace_files.WRITE_TOO_LARGE)
    for revision in (entry.base_revision, entry.opened_revision):
      if revision is not None and workspace_files.parse_revision(revision) != revision:
        raise HTTPException(400, "Revisions must be SHA-256 digests.")
    from_path = None
    if entry.from_path is not None:
      if content is None:
        raise HTTPException(400, f"{entry.path}: a rename carries the file's content.")
      _root, source = _resolve_project_path(project, entry.from_path)
      if source == root:
        raise HTTPException(400, "A project root is not a file.")
      from_path = source.relative_to(root).as_posix()
    changes.append(project_mutations.Change(
      path=target.relative_to(root).as_posix(), content=content,
      base_revision=entry.base_revision, opened_revision=entry.opened_revision,
      from_path=from_path,
    ))
  actor, by = _change_actor(principal)
  try:
    with _storage_refusals():
      txn_id, outcomes = await project_mutations.apply_changeset(
        project_id=str(project.id), root=root, changes=changes, actor_key=actor,
        display_name=_reported_author(request, principal) or by, txn_id=body.txn_id,
        check_names=True,
      )
  except project_mutations.BaseMissing as exc:
    raise HTTPException(status_code=409, detail={
      "code": "opened_revision_unavailable",
      "message": "Send the version this change was made from, then send the changeset again.",
      "path": exc.path, "opened_revision": exc.revision,
    }) from None
  except project_mutations.PathReused as exc:
    raise HTTPException(status_code=409, detail={
      "code": "path_reused", "path": exc.path,
      "message": f"{exc.path} is used by more than one change in this changeset. Nothing was changed.",
    }) from None
  except project_mutations.MoveBlocked as exc:
    raise HTTPException(status_code=409, detail={
      "code": "move_blocked", "message": f"{exc.path} already exists. Nothing was changed.", "path": exc.path,
    }) from None
  except project_mutations.AuthorMayNotWrite:
    raise HTTPException(403, "You can no longer edit this project. Nothing was changed.") from None
  _publish_landed(db, project.id, outcomes)
  return {"txn_id": txn_id, "outcomes": [{
    "path": o.path, "result": o.result, "revision": o.revision,
    **({"moved_from": o.moved_from} if o.moved_from else {}),
    **({"content": b64.b64encode(o.content).decode("ascii")} if o.content is not None else {}),
  } for o in outcomes]}


@router.put(
  "/{project_id}/versions/{revision}", status_code=204, dependencies=[Depends(reject_cross_site)],
)
async def keep_project_version(
  project_id: str,
  revision: str,
  request: Request,
  principal: ProjectPrincipal = Depends(get_project_principal),
  db: Session = Depends(get_db),
):
  """Hand this server a file version it may not hold: the text a change was
  made from, when it is refused as ``opened_revision_unavailable``. The body
  must hash to ``revision``. It changes no file; an unused version is swept
  after the store's grace."""
  project = _project_for(db, project_id, principal, "editor")
  if workspace_files.parse_revision(revision) != revision:
    raise HTTPException(400, "revision must be a SHA-256 digest.")
  content = await workspace_files.read_write_body(request)
  if project_versions.revision_of(content) != revision:
    raise HTTPException(400, "The body is not that version.")
  # Kept outside the folder: a member's is counted with the versions members' saves kept.
  with _storage_refusals():
    await settled.run_settled(
      project_member_storage.keep_handed_over, str(project.id), _change_actor(principal)[0], content,
    )
  return Response(status_code=204)


@router.delete(
  "/{project_id}/file", dependencies=[Depends(reject_cross_site)],
)
async def delete_project_file(
  project_id: str,
  path: str = Query(min_length=1, max_length=2048),
  # Optional compare-and-delete: remove the file only while it is still this
  # revision (a writer deleting what it last saw).
  expected_revision: str | None = Query(default=None, max_length=72),
  principal: ProjectPrincipal = Depends(get_project_principal),
  db: Session = Depends(get_db),
):
  project = _project_for(db, project_id, principal, "editor")
  root, target = _resolve_project_path(project, path)
  if target == root:
    raise HTTPException(400, "The project root cannot be deleted.")
  path = target.relative_to(root).as_posix()
  expected = None
  if expected_revision is not None:
    expected = workspace_files.parse_revision(expected_revision)
    if expected is None:
      raise HTTPException(400, "expected_revision must be a file revision.")
  actor, by = _change_actor(principal)
  async with fs_locks.source_dir_lock(str(root)):
    # A member's role can change while their delete waits for the lock.
    if not await asyncio.to_thread(project_mutations.may_still_write, str(project.id), actor):  # unsettled: read-only (the author's current write standing)
      raise HTTPException(403, "You can no longer edit this project. Nothing was changed.")
    if target.is_file() or expected is not None:
      # One file goes through the write path: kept as a version, recorded.
      try:
        with _storage_refusals():
          _txn, outcomes = await settled.run_settled(
            project_mutations.apply_changes, project_id=str(project.id), root=root,
            changes=[project_mutations.Change(
              path=path, content=None, base_revision=expected or workspace_files.file_revision(target),
              expected_revision=expected, check_expected=expected is not None,
            )],
            actor_key=actor, display_name=by,
          )
      except project_mutations.ExpectedRevisionChanged as exc:
        raise HTTPException(status_code=409, detail={
          "code": "file_revision_conflict",
          "message": "This file changed elsewhere. Your draft was not overwritten.",
          "path": path, "expected_revision": exc.expected, "current_revision": exc.current,
          **({"current_path": exc.moved_to} if exc.moved_to else {}),
        }) from None
      if outcomes[0].result == project_mutations.NO_ROOM:
        raise _no_room_for_backup(path)
      _publish_landed(db, project.id, outcomes)
      return {"ok": True}
    if not target.is_dir():
      raise HTTPException(404, "File not found.")
    # Each file in the folder is kept and recorded through the write path,
    # in a worker thread: a large folder must not stall the event loop.
    try:
      with _storage_refusals():
        removal = await settled.run_settled(
          project_mutations.remove_folder, project_id=str(project.id), root=root, path=path,
          actor_key=actor, display_name=by,
        )
    except project_mutations.TooManyToKeep as exc:
      raise HTTPException(status_code=409, detail={
        "code": "too_many_to_keep",
        "message": f"{exc.path} holds {exc.count} files, more than a collaborator can delete at once "
                   f"({project_mutations.MEMBER_FOLDER_DELETE_MAX}) with a copy of each kept. "
                   "Delete smaller folders inside it, or ask the project owner to delete it. Nothing was changed.",
        "path": exc.path,
      }) from None
    finally:
      # What members added to every file the removal took (through the
      # write path or as a disposable entry) is given back; a file it left
      # keeps its count.
      project_member_storage.removed(str(project.id), root, path)
    if removal.remaining or removal.stranded:
      # Something in it changed or was added meanwhile, or could not be
      # removed: that stays, and so does the folder. Something put in place
      # of a dependency folder that could not be put back is kept on the
      # server and named. Only the files removed are published as removed.
      _publish_landed(db, project.id, removal.outcomes)
      removed = sum(outcome.result == project_mutations.APPLIED for outcome in removal.outcomes)
      held = (
        f"it still holds {', '.join(removal.remaining)}, which changed or appeared meanwhile or could not be removed"
        if removal.remaining else "the rest of it was removed"
      )
      kept = (
        f" {', '.join(removal.stranded)} appeared meanwhile and could not be put back where it was: "
        "it is kept on the server for 7 days."
        if removal.stranded else ""
      )
      raise HTTPException(status_code=409, detail={
        "code": "folder_partly_deleted",
        "message": f"{path} was only partly deleted: {removed} {'file' if removed == 1 else 'files'} in it "
                   f"{'was' if removed == 1 else 'were'} deleted, but {held}.{kept}",
        "path": path, "remaining": removal.remaining, "removed": removed, "stranded": removal.stranded,
      })
    # Recorded under the lock, so the direct-edit watcher
    # (``project_direct_edits``) never sees the removal unrecorded. The
    # broadcast names the folder once rather than every file in it.
    project.updated_at = now_naive_utc()
    change = _record_project_change(db, project, principal, kind="path_deleted", path=path)
    db.commit()
  _publish_project_change(project.id, change)
  return {"ok": True}


@router.post(
  "/{project_id}/move", dependencies=[Depends(reject_cross_site)],
)
async def move_project_path(
  project_id: str,
  body: PathMove,
  principal: ProjectPrincipal = Depends(get_project_principal),
  db: Session = Depends(get_db),
):
  """Rename or move one confined file or directory within a project.

  Both endpoints resolve through ``_resolve_project_path`` (confinement +
  symlink rejection). The guards refuse moving the root, a missing source, an
  occupied destination, a folder into its own descendant, a missing destination
  folder when ``create_parents`` is false, and any move touching
  the reserved ``artifacts/`` build-output area (managed by the artifact
  registry, not hand-moves). An ``os.replace`` failure maps to 409, never 500.
  """
  project = _project_for(db, project_id, principal, "editor")
  root, source = _resolve_project_path(project, body.from_path)
  _root, dest = _resolve_project_path(project, body.to_path)
  if source == root or dest == root:
    raise HTTPException(400, "The project root cannot be moved.")
  if dest == source or dest.is_relative_to(source):
    raise HTTPException(400, "Cannot move a path into itself or a descendant.")
  if _within_artifacts(root, source) or _within_artifacts(root, dest):
    raise HTTPException(409, "The artifacts area is managed by builds.")
  async with fs_locks.source_dir_lock(str(root)):
    require_same_source(source, body.expect_source)
    if not source.exists():
      raise HTTPException(404, "Source path not found.")
    if dest.exists():
      raise HTTPException(409, "A file or folder already uses the destination.")
    if source.is_file():
      _require_file_path(body.to_path)
    from_path = source.relative_to(root).as_posix()
    project_names.require_new_names(root, [(dest.relative_to(root).as_posix(), from_path)], frees=[from_path])
    actor, _by = _change_actor(principal)
    room = await _folder_room(root, actor, len(missing_parent_folders(dest)) if body.create_parents else 0)
    with _storage_refusals(), project_member_storage.reserved(actor, room), project_member_storage.moving(
      str(project.id), root, source.relative_to(root).as_posix(), dest.relative_to(root).as_posix(),
    ):
      if body.create_parents:
        make_parent_folders(dest)
      else:
        require_existing_parent_folder(dest, source=source)
      try:
        os.replace(source, dest)
      except OSError as exc:
        if exc.errno in (errno.ENOSPC, errno.EDQUOT):
          raise  # a full disk says so (``_storage_refusals``)
        raise HTTPException(409, "Could not move the path.") from exc
      try:
        revision = workspace_files.file_revision(dest)
      except OSError:
        revision = None  # moved, but unreadable: recorded with no known revision
      # Recorded under the lock, so the direct-edit watcher
      # (``project_direct_edits``) never sees the move unrecorded.
      project.updated_at = now_naive_utc()
      change = _record_project_change(
        db, project, principal, kind="path_moved",
        path=dest.relative_to(root).as_posix(),
        prior_path=source.relative_to(root).as_posix(),
        revision=revision,
      )
      db.commit()
  _publish_project_change(project.id, change)
  return {
    "ok": True,
    "from": source.relative_to(root).as_posix(),
    "to": dest.relative_to(root).as_posix(),
  }


@router.get("/{project_id}/theme")
def get_project_theme(
  project_id: str,
  principal: ProjectPrincipal = Depends(get_project_principal),
  db: Session = Depends(get_db),
):
  """Expose only the inherited theme to members, never shared storage or write access."""
  _project_for(db, project_id, principal, "viewer")
  return theme_data(get_settings().data_dir)


@router.get("/{project_id}/theme/source")
def get_project_theme_source(
  project_id: str,
  principal: ProjectPrincipal = Depends(get_project_principal),
  db: Session = Depends(get_db),
):
  """Inspect the saved stylesheet and the shipped defaults, unaugmented.

  No caller-supplied path: project membership grants only this theme resource,
  not access to shared storage. Keep absence distinct from an empty override.
  """
  _project_for(db, project_id, principal, "viewer")
  source = Path(get_settings().data_dir) / "shared" / "theme.css"
  files = []
  try:
    # A raw-bytes write can store theme.css that is not UTF-8; its undecodable
    # bytes show as U+FFFD rather than failing the request.
    content = source.read_bytes().decode("utf-8", errors="replace")
  except FileNotFoundError:
    pass
  else:
    files.append({"name": "theme.css", "content": content})
  files.append({"name": "palettes.css", "content": shipped_palettes_css()})
  files.append({"name": "default-theme.css", "content": DEFAULT_THEME})
  return {"files": files}


@router.get("/{project_id}/artifacts")
def list_project_artifacts(
  project_id: str,
  principal: ProjectPrincipal = Depends(get_project_principal),
  db: Session = Depends(get_db),
):
  """List a project's artifacts, reconciling live/stale build status."""
  project = _project_for(db, project_id, principal, "viewer")
  if principal.is_owner:
    project_drawer.annotate_projects(db, [project])
  root = _project_root(project)
  entries = project_builders.read_artifacts(project)
  # Only a known build fingerprint can be compared with the tree now.
  scanned = any(isinstance(entry.get("built_fingerprint"), str) for entry in entries)
  fingerprint = project_builders.source_fingerprint(root) if scanned else None
  return {
    "artifacts": [
      _artifact_view(project, root, entry, fingerprint, source_scanned=scanned)
      for entry in entries
    ],
  }


@router.post(
  "/{project_id}/artifacts/{artifact_id}/opened", status_code=204,
  dependencies=[Depends(reject_cross_site)],
)
def mark_project_artifact_opened(
  project_id: str,
  artifact_id: str,
  _: models.Owner = Depends(get_current_owner),
  db: Session = Depends(get_db),
):
  project = _live_project(db, project_id)
  if not any(
    str(entry.get("id")) == artifact_id
    for entry in project_builders.read_artifacts(project)
  ):
    raise HTTPException(404, "Artifact not found.")
  project_drawer.mark_artifact_opened(db, project.id, artifact_id)
  db.commit()
  return Response(status_code=204)


@router.post(
  "/{project_id}/artifacts", status_code=201,
  dependencies=[Depends(reject_cross_site)],
)
async def create_project_artifact(
  project_id: str,
  body: ArtifactCreate,
  response: Response,
  principal: ProjectPrincipal = Depends(get_project_principal),
  db: Session = Depends(get_db),
):
  """Register a buildable artifact (or reuse the matching result for a Finder build).

  Async so its ``artifacts_json`` read-update-commit is ordered on the single
  event loop against a concurrent build's status write — the loop runs this
  handler with no ``await`` between the read and the commit, so neither write is
  lost. Validates the builder and that the source resolves to a real project
  file before recording it.
  """
  project = _project_for(db, project_id, principal, "editor")
  root = _project_root(project)
  if body.builder == "app" and linked_app_id(project.template_snapshot_json):
    raise HTTPException(409, "This Project builds the installed app. The owner can use Build & update app.")
  artifact_type = project_builders.resolve_artifact_type(project, body.builder)
  if artifact_type is None:
    raise HTTPException(422, "Unknown builder.")
  _root, source_path = _resolve_project_path(project, body.source)
  if not source_path.is_file():
    raise HTTPException(422, "Source file does not exist.")
  source_rel = source_path.relative_to(root).as_posix()
  artifact_id = body.id or project_builders.slug_artifact_id(body.name)
  if not project_builders.ARTIFACT_ID_RE.match(artifact_id):
    raise HTTPException(422, "Invalid artifact id.")
  entries = project_builders.read_artifacts(project)
  by_id = {entry["id"]: entry for entry in entries}
  if body.reuse_source:
    preferred = by_id.get(artifact_id)
    matches = [
      entry for entry in entries
      if entry.get("source") == source_rel and entry.get("builder") == body.builder
    ]
    if matches:
      response.status_code = 200
      return _artifact_view(project, root, preferred if preferred in matches else matches[0])
    # A preferred ID is only a naming hint. Keep the existing binding intact.
    stem = artifact_id
    suffix_number = 2
    while artifact_id in by_id:
      suffix = f"-{suffix_number}"
      artifact_id = stem[:64 - len(suffix)] + suffix
      suffix_number += 1
  elif artifact_id in by_id:
    raise HTTPException(409, "An artifact with that id already exists.")
  if not principal.is_owner and len(entries) >= project_builders.MEMBER_RESULTS_MAX:
    raise HTTPException(409, {
      "code": "results_limit",
      "message": f"This project already has {len(entries)} results, the most collaborators can add. "
                 "Delete one you no longer need, or ask the project owner.",
    })
  _refuse_artifact_symlink(root, artifact_id, "output")
  entry = project_builders.new_artifact_entry(
    artifact_id, body.name, body.builder, source_rel, artifact_type,
  )
  entries.append(entry)
  project.artifacts_json = entries
  flag_modified(project, "artifacts_json")
  project.updated_at = now_naive_utc()
  db.commit()
  from app import project_feed
  project_feed.touch(str(project.id), "results")
  return _artifact_view(project, root, entry)


@router.delete(
  "/{project_id}/artifacts/{artifact_id}", status_code=204,
  dependencies=[Depends(reject_cross_site)],
)
async def delete_project_artifact(
  project_id: str,
  artifact_id: str,
  principal: ProjectPrincipal = Depends(get_project_principal),
  db: Session = Depends(get_db),
):
  """Remove an artifact entry and its on-disk ``artifacts/<id>/`` tree."""
  project = _project_for(db, project_id, principal, "editor")
  root = _project_root(project)
  if not project_builders.ARTIFACT_ID_RE.match(artifact_id):
    raise HTTPException(400, "Invalid artifact id.")
  if project_builders.is_build_live(project.id, artifact_id):
    raise HTTPException(409, "A build is in progress for this artifact.")
  entries = project_builders.read_artifacts(project)
  remaining = [entry for entry in entries if entry.get("id") != artifact_id]
  if len(remaining) == len(entries):
    raise HTTPException(404, "Artifact not found.")
  # Only a linked ``artifacts`` makes removal unsafe. Inside it, a linked
  # ``<id>`` or any link below it is removed as the link, never followed.
  try:
    artifacts_fd = project_builders.open_project_dir(root, "artifacts")
  except FileNotFoundError:
    artifacts_fd = None
  except OSError as exc:
    raise HTTPException(
      409, "The project's artifacts folder is a link to another place. "
      "Remove that link from the project, then delete this artifact again.",
    ) from exc
  if artifacts_fd is not None:
    try:
      project_builders.remove_entry(artifacts_fd, artifact_id)
    except OSError:
      log.warning("Could not remove artifact files for %s/%s", project.id, artifact_id)
    finally:
      os.close(artifacts_fd)
  project.artifacts_json = remaining or None
  flag_modified(project, "artifacts_json")
  project.updated_at = now_naive_utc()
  db.commit()
  from app import project_feed
  project_feed.touch(str(project.id), "results")
  return Response(status_code=204)


@router.post(
  "/{project_id}/artifacts/{artifact_id}/build",
  dependencies=[Depends(reject_cross_site)],
)
async def build_project_artifact(
  project_id: str,
  artifact_id: str,
  principal: ProjectPrincipal = Depends(get_project_principal),
  db: Session = Depends(get_db),
):
  """Start a build for one artifact.

  409 only when a LIVE build task already exists for this artifact; a stale
  ``building`` marker (no live task) is reconciled and a rebuild is allowed.
  Returns the artifact row, which now reports ``building`` because the task is
  registered before this returns.
  """
  project = _project_for(db, project_id, principal, "editor")
  root = _project_root(project)
  if not project_builders.ARTIFACT_ID_RE.match(artifact_id):
    raise HTTPException(400, "Invalid artifact id.")
  entry = next(
    (e for e in project_builders.read_artifacts(project)
     if e.get("id") == artifact_id),
    None,
  )
  if entry is None:
    raise HTTPException(404, "Artifact not found.")
  if project_builders.resolve_artifact_type(project, str(entry.get("builder"))) is None:
    raise HTTPException(422, "This artifact has an unknown builder.")
  source = entry.get("source")
  try:
    _source_root, source_path = _resolve_project_path(
      project, source if isinstance(source, str) else "",
    )
  except HTTPException:
    source_path = None
  if source_path is None or not source_path.is_file():
    raise HTTPException(422, "The artifact source file is missing.")
  if project_builders.is_build_live(project.id, artifact_id):
    raise HTTPException(409, "A build is already in progress.")
  _refuse_artifact_symlink(root, artifact_id, "output")
  project_builders.start_build(project.id, artifact_id)
  return _artifact_view(project, root, entry)


@router.get("/{project_id}/artifacts/{artifact_id}/log")
def read_project_artifact_log(
  project_id: str,
  artifact_id: str,
  principal: ProjectPrincipal = Depends(get_project_principal),
  db: Session = Depends(get_db),
):
  """Return the tail of an artifact's build log (capped ~64 KB)."""
  project = _project_for(db, project_id, principal, "viewer")
  root = _project_root(project)
  if not project_builders.ARTIFACT_ID_RE.match(artifact_id):
    raise HTTPException(400, "Invalid artifact id.")
  try:
    log_fd = project_builders.open_project_file(
      root, "artifacts", artifact_id, "build.log",
    )
  except OSError as exc:
    if exc.errno == errno.ELOOP:
      raise HTTPException(
        403, "Symbolic links are not available in the artifacts area.",
      ) from exc
    return {"log": "", "truncated": False}
  try:
    size = os.fstat(log_fd).st_size
    tail = os.pread(log_fd, _LOG_TAIL_MAX, max(0, size - _LOG_TAIL_MAX))
  finally:
    os.close(log_fd)
  return {
    "log": tail.decode("utf-8", errors="replace"), "truncated": size > _LOG_TAIL_MAX,
  }


@router.get("/{project_id}/artifacts/{artifact_id}/output/{path:path}")
def serve_project_artifact_output(
  project_id: str,
  artifact_id: str,
  path: str,
  principal: ProjectPrincipal = Depends(_resolve_output_principal),
  db: Session = Depends(get_db),
):
  """Stream a confined artifact-output file.

  A dedicated FileResponse with NO 10 MB read cap — a real thesis PDF or a
  multi-asset website is large by design. Confined to ``artifacts/<id>/output/``
  with symlink rejection. A website entry (any served HTML) gets a strict
  per-response CSP so the sandboxed iframe cannot reach the shell token.
  """
  project = _project_for(db, project_id, principal, "viewer")
  root = _project_root(project)
  if not project_builders.ARTIFACT_ID_RE.match(artifact_id):
    raise HTTPException(400, "Invalid artifact id.")
  if (artifact_id in (project.template_snapshot_json or {}).get("retired_app_previews", [])
      and not any(entry.get("id") == artifact_id for entry in project_builders.read_artifacts(project))):
    raise HTTPException(410, "This preview was replaced by the installed app. Open the app from its Project.")
  rel = (path or "").lstrip("/")
  if "\x00" in rel:
    raise HTTPException(400, "Invalid path.")
  parts = PurePosixPath(rel).parts
  if ".." in parts:
    raise HTTPException(400, "Invalid artifact output path.")
  # Walk without following links and serve the opened file: a path checked
  # first and opened later could be swapped for a link in between.
  try:
    file_fd = project_builders.open_project_file(
      root, "artifacts", artifact_id, "output", *parts,
    )
  except OSError as exc:
    if exc.errno == errno.ELOOP:
      raise HTTPException(403, "Symbolic links are not available in output.") from exc
    raise HTTPException(404, "Artifact output not found.") from exc
  media_type = mimetypes.guess_type(parts[-1])[0] or "application/octet-stream"
  # The shell never navigates here; it fetches these bytes with the owner's
  # Bearer header (pdfjs, or a sandboxed srcDoc it assembles itself). So the
  # response keeps main's inert default policy: opened as a document, a page's
  # scripts never run. main._SecurityHeadersMiddleware owns that header and
  # strips any CSP a route sets.
  # `no-cache` makes every reuse go back to the server, where only the shell's
  # Bearer fetch authenticates; a rebuild rewrites the same path, and a stored
  # copy must never open from the cache as a document.
  try:
    return AnchoredFileResponse(
      file_fd, media_type=media_type,
      headers={"Cache-Control": "private, no-cache"},
    )
  except Exception:
    os.close(file_fd)
    raise
