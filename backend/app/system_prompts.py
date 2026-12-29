"""Capture immutable, provider-neutral per-chat prompts.

The resulting snapshot is the shared behavioral constitution handed to every
provider identically; keeping that base identical is what preserves consistent
behavior no matter which provider backs a chat. A provider runner MAY append its
own small, provider-authored behavioral register on top of that shared base — a
narrow, deliberate exception (see the concise register in ``claude_sdk_runner``)
— but it must not otherwise substitute or replace the shared constitution, and
beyond that register it adds only the permission, tool, and runtime metadata its
transport requires.

An app opts into this privileged surface by declaring a root-level
``system_prompt`` markdown file in its manifest.  The installer stores only the
validated basename. At chat start, composition reads each fragment from the
app's accepted Git revision (``source_commit``), never the editable worktree,
and stores the exact result as a content-addressed snapshot. Installation,
update, explicit apply, and soft-uninstall therefore affect chats started
afterwards; an unapplied or half-written edit affects none, and an
already-started chat keeps the prompt it began with.

Möbius is single-owner software: installing an app is the trust decision.  This
module does not invent a second allowlist that can drift from the owner's app
catalog.  Fragments are instructions, so manifests and the install UI should
continue to make the declaration visible.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Callable

from sqlalchemy.orm import Session
from sqlalchemy.exc import IntegrityError

from app import app_consent, app_git, models
from app.config import get_settings

log = logging.getLogger("moebius.chat")
_MAX_FRAGMENT_BYTES = 256 * 1024


def _read_safe_fragment(
  source_dir: str | None,
  source_commit: str | None,
  basename: str | None,
) -> str | None:
  """Read one confined fragment from the app's accepted revision, or None."""
  if not source_dir or not basename or not isinstance(basename, str):
    return None
  if not source_commit:
    return None
  if (
    not basename.endswith(".md")
    or basename == ".md"
    or Path(basename).name != basename
    or basename.startswith(".")
    or ".." in basename
  ):
    return None
  source = Path(source_dir)
  try:
    apps_root = (Path(get_settings().data_dir) / "apps").resolve(strict=True)
    # Installed source trees are immediate, real directories below apps/.  A
    # corrupt row or post-install symlink must not point composition at some
    # other repository.
    if source.is_symlink():
      return None
    resolved_source = source.resolve(strict=True)
    if resolved_source.parent != apps_root or not resolved_source.is_dir():
      return None
  except (OSError, RuntimeError):
    return None
  raw = app_git.read_committed_file(
    resolved_source, source_commit, basename, max_bytes=_MAX_FRAGMENT_BYTES,
  )
  if raw is None:
    return None
  try:
    fragment = raw.decode("utf-8").strip()
  except UnicodeError:
    return None
  return fragment or None


@dataclass(frozen=True)
class FragmentSource:
  """Plain row values a fragment is read from, safe to hand to a thread."""

  app_id: int
  slug: str
  source_dir: str | None
  source_commit: str | None
  basename: str | None
  # Left out because general memory is off for the chat's project.
  withheld: bool = False


def fragment_sources(
  db: Session, *, general_memory: bool = True,
) -> tuple[FragmentSource, ...]:
  """Live installed apps that declare a fragment, in stable id order; without
  ``general_memory``, the app that owns it is marked withheld."""
  from app.general_memory import provided_by
  rows = (
    db.query(models.App)
    .filter(
      models.App.deleted_at.is_(None),
      models.App.system_prompt_file.isnot(None),
    )
    .order_by(models.App.id.asc())
    .all()
  )
  # A Store app's instructions reach agents only after the owner accepted it.
  return tuple(
    FragmentSource(
      app.id, app.slug, app.source_dir, app.source_commit, app.system_prompt_file,
      withheld=not general_memory and provided_by(app.capability_contract),
    )
    for app in rows
    if not app_consent.dormant(app)
  )


_WITHHELD = "left out while general memory is off for this chat's project -->"


def _withheld_line(source: FragmentSource) -> str:
  """What stands in a prompt for a withheld fragment, so that the chat can
  still get it once general memory is on (``_with_general_memory``)."""
  return f"<!-- installed app: {source.slug}; {_WITHHELD}"


def compose_from_sources(base: str, sources: tuple[FragmentSource, ...]) -> str:
  """Append each readable fragment; reads Git but never the database."""
  fragments: list[str] = []
  for source in sources:
    if source.withheld:
      fragments.append(_withheld_line(source))
      continue
    fragment = _read_safe_fragment(
      source.source_dir, source.source_commit, source.basename,
    )
    if fragment is None:
      log.warning("invalid system-prompt fragment row for app id=%s", source.app_id)
      continue
    source_label = str(Path(source.source_dir).resolve())
    fragments.append(
      f"<!-- installed app: {source.slug}; "
      f"source_dir: {source_label} -->\n{fragment}"
    )
  if not fragments:
    return base
  return base.rstrip() + "\n\n" + "\n\n".join(fragments) + "\n"


def compose_system_prompt(
  base: str, db: Session, *, general_memory: bool = True,
) -> str:
  """Append prompt fragments from live installed apps in stable id order.

  Missing or unreadable fragments are skipped rather than taking chat down.
  When no live app contributes a readable fragment, the return value is exactly
  ``base`` so landing the mechanism is behavior-neutral.
  """
  return compose_from_sources(base, fragment_sources(db, general_memory=general_memory))


async def compose_system_prompt_off_loop(
  base: str, db: Session, *, general_memory: bool = True,
) -> str:
  """``compose_system_prompt`` with its per-app Git reads in a worker thread.

  The database is read on the caller's loop, so the session never crosses
  threads; a cancelled caller leaves only a read-only thread behind.
  """
  sources = fragment_sources(db, general_memory=general_memory)
  return await asyncio.to_thread(compose_from_sources, base, sources)


def read_prompt_snapshot(chat: models.Chat, db: Session) -> str | None:
  """Return the immutable prompt already selected for ``chat``, if any."""
  snapshot_id = chat.system_prompt_snapshot_id
  if not snapshot_id:
    return None
  row = db.get(models.SystemPromptSnapshot, snapshot_id)
  if row is None:
    # Recomposition here would silently change an established chat's
    # instructions. Treat a broken reference as durable-state corruption.
    raise RuntimeError(
      f"missing system prompt snapshot {snapshot_id} for chat {chat.id}"
    )
  content = row.content
  if hashlib.sha256(content.encode("utf-8")).hexdigest() != snapshot_id:
    raise RuntimeError(
      f"corrupt system prompt snapshot {snapshot_id} for chat {chat.id}"
    )
  return content


def _with_general_memory(prompt: str, chat: models.Chat, db: Session) -> str:
  """A started chat's prompt, with the instructions that were left out while
  general memory was off put in their place once it is on for the chat.

  The one change an established prompt gets: the owner turned the switch, or
  moved the chat, and nothing else would tell its agent to use general memory.
  Turning it off again leaves the prompt alone; every turn says so then."""
  from app.general_memory import withheld_project
  if _WITHHELD not in prompt or withheld_project(db, chat) is not None:
    return prompt
  for source in fragment_sources(db, general_memory=False):
    line = _withheld_line(source)
    if source.withheld and line in prompt:
      fragment = compose_from_sources("", (replace(source, withheld=False),)).strip()
      if fragment:
        prompt = prompt.replace(line, fragment, 1)
  return prompt


def prompt_for_chat(
  chat: models.Chat,
  base: str,
  db: Session,
  *,
  persist: bool,
  composed: str | None = None,
) -> str:
  """Return a chat-stable prompt, capturing live app fragments once.

  Empty/unstarted chats have no snapshot yet. ``persist=False`` is a read-only
  preview for observability; the first real turn passes ``persist=True`` and
  records the exact composed bytes before invoking a provider. A caller that
  composed ``base`` already (off its event loop) passes the result as
  ``composed``; an existing snapshot still wins over it. That one changes only
  when general memory comes on for the chat (``_with_general_memory``).
  """
  existing = read_prompt_snapshot(chat, db)
  if existing is not None:
    composed = _with_general_memory(existing, chat, db)
    if composed == existing:
      return existing
  elif composed is None:
    from app.general_memory import withheld_project
    composed = compose_system_prompt(
      base, db, general_memory=withheld_project(db, chat) is None,
    )
  if not persist:
    return composed
  digest = hashlib.sha256(composed.encode("utf-8")).hexdigest()
  if db.get(models.SystemPromptSnapshot, digest) is None:
    try:
      # Different chats can start concurrently with identical prompt bytes.
      # A SAVEPOINT contains the unique-key race without rolling back the chat
      # turn's outer transaction; the winner's row is then reused below.
      with db.begin_nested():
        db.add(models.SystemPromptSnapshot(id=digest, content=composed))
        db.flush()
    except IntegrityError:
      pass
  row = db.get(models.SystemPromptSnapshot, digest)
  if row is None or row.content != composed:
    raise RuntimeError("could not persist immutable system prompt snapshot")
  chat.system_prompt_snapshot_id = digest
  db.flush()
  return composed


def exact_prompt_for_chat(
  chat: models.Chat,
  content: str,
  db: Session,
  *,
  persist: bool,
) -> str:
  """Capture an exact policy prompt without installed-app composition.

  Delegated child chats intentionally receive neither the owner constitution nor
  installed-app fragments. They still need the same immutable,
  content-addressed snapshot semantics as ordinary chats, so this is the narrow
  shared primitive beneath that policy rather than a parallel prompt store.
  """
  existing = read_prompt_snapshot(chat, db)
  if existing is not None:
    return existing
  if not persist:
    return content
  digest = hashlib.sha256(content.encode("utf-8")).hexdigest()
  if db.get(models.SystemPromptSnapshot, digest) is None:
    try:
      with db.begin_nested():
        db.add(models.SystemPromptSnapshot(id=digest, content=content))
        db.flush()
    except IntegrityError:
      pass
  row = db.get(models.SystemPromptSnapshot, digest)
  if row is None or row.content != content:
    raise RuntimeError("could not persist exact system prompt snapshot")
  chat.system_prompt_snapshot_id = digest
  db.flush()
  return content


def backfill_started_chat_prompt_snapshots(
  db: Session,
  base_for_chat: Callable[[models.Chat], str],
) -> int:
  """Freeze the effective prompt for chats started before this schema landed.

  New chats snapshot inside the turn transition. During the rollout only,
  established rows initially have a NULL snapshot; capturing them at boot
  prevents a later app install/uninstall from changing those existing chats
  before their next message. Empty drafts deliberately remain live previews.

  It runs on every boot, so keep the filter and order served by the partial
  index ``ix_chats_prompt_unsnapshotted`` (migration 0121) rather than a scan
  of every chat row.
  """
  run_chat_ids = {
    row[0]
    for row in db.query(models.ChatRun.chat_id).distinct().all()
  }
  rows = (
    db.query(models.Chat)
    .filter(models.Chat.system_prompt_snapshot_id.is_(None))
    .order_by(models.Chat.created_at.asc(), models.Chat.id.asc())
    .all()
  )
  captured = 0
  for chat in rows:
    started = bool(
      chat.has_messages
      or chat.pending_messages
      or chat.session_id
      or chat.id in run_chat_ids
    )
    if not started:
      continue
    prompt_for_chat(chat, base_for_chat(chat), db, persist=True)
    captured += 1
  return captured
