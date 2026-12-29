"""Same-lines clashes in a shared project: recording them and the one note.

Every change reaches a shared project at once and a clash never holds
anyone up: the newer edit is already the project's file when its clash is
recorded (``record_clash``, or ``project_writes`` for a write that lands as
one). Every version a clash names is kept in the file's versions
(``project_versions``), so either edit can be brought back; nothing is
committed for anyone. The one exception is co-edited typing the write path
refused because the file grew too large to keep a version of
(``record_unwritten``): the file as it stands is named, not kept.

A clash is ``replaced`` when it is recorded: the newer edit stands and one
small note goes only to the person whose edit was replaced. "Bring mine
back" (``bring_back``) lands their version as a new edit, and then whoever's
edit that replaces gets the same note (``restored``); "OK" (``dismiss``)
closes it (``dismissed``). An unanswered note fades after
``NOTE_FADES_AFTER``; there are no reminders.

Callers: the project's write path (``project_mutations``, ``project_writes``),
a direct write to a shared project's folder (``project_direct_edits``), and
the note routes (``routes.project_clashes``).
"""

from __future__ import annotations

import difflib
import functools
import hashlib
import logging
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from sqlalchemy.orm import Query, Session

from app import file_checks, fs_locks, line_merge, models, project_knowledge, project_versions, settled, workspace_files
from app.database import SessionLocal
from app.timeutil import now_naive_utc

log = logging.getLogger(__name__)


NOTE_FADES_AFTER = timedelta(days=7)

REPLACED = "replaced"
RESTORED = "restored"
DISMISSED = "dismissed"


@dataclass(frozen=True)
class Edit:
  """One person's version of a file and when they made it."""
  actor: str  # "owner" (the owner and her agents) or "member:<id>"
  by: str
  at: datetime
  content: bytes


def person_actor(actor_key: str | None) -> str:
  """The person behind a change-log actor: the owner's agents act for her."""
  actor = str(actor_key or "owner")
  return "owner" if actor.startswith("agent:") else actor


def _is_person(actor: str) -> bool:
  return actor == "owner" or actor.startswith("member:")


def _owner_name(db: Session) -> str:
  owner = db.query(models.Owner).first()
  return (owner.username if owner is not None and owner.username else "") or "The owner"


def _assistant_name(db: Session) -> str:
  return f"{_owner_name(db)}’s assistant"


def shown_name(db: Session, actor_key: str | None, display_name: str | None) -> str:
  """Who made a change, as anyone in the project may be told: never the title
  of the owner's chat an agent made it in."""
  if str(actor_key).startswith("agent:"):
    return _assistant_name(db)
  return str(display_name or "Someone")


def author_name(db: Session, row: models.ProjectChange) -> str:
  return shown_name(db, row.actor_key, row.display_name)


def kept_by_name(db: Session, row: models.ProjectEditClash) -> str:
  """Who made the newer edit, as the replaced person may be told. An older row
  can hold the title of the owner's chat, and nothing in it tells that from
  the owner's own name, so it names the owner."""
  if row.kept_actor != "owner" or row.kept_by == _assistant_name(db):
    return row.kept_by
  return _owner_name(db)


def last_edit(db: Session, project_id: str, path: str, target: Path | None) -> tuple[str, str, datetime]:
  """Who made a project file's current version and when: (actor, name, time).

  Read from the change log; a file with no recorded change is the owner's,
  dated by its modification time."""
  row = db.query(models.ProjectChange).filter(
    models.ProjectChange.project_id == project_id, models.ProjectChange.path == path,
  ).order_by(models.ProjectChange.id.desc()).first()
  if row is not None:
    return person_actor(row.actor_key), author_name(db, row), row.created_at
  at = now_naive_utc()
  try:
    if target is not None and target.is_file():
      at = datetime.fromtimestamp(target.stat().st_mtime, UTC).replace(tzinfo=None)
  except OSError:
    pass
  return "owner", _owner_name(db), at



# -- recording a clash -------------------------------------------------------------

def record_clash(
  *, project_id: str, root: Path, path: str, base: bytes | None, older: Edit, newer: Edit,
) -> str | None:
  """Record a same-lines clash whose newer edit is already the project's file.

  The caller holds the project's source lock. Every version is kept in
  ``project_versions``, and the person whose edit was
  replaced is told. Returns the clash id, or None when both edits are one
  person's (the newer simply stands). A write that has yet to land as
  such a newer edit records its clash through ``project_writes`` instead, so
  the write and the clash are recovered together."""
  for content in (older.content, newer.content, base):
    # Kept even when both are one person's (no clash then: the newer stands).
    if content is not None:
      project_versions.keep(project_id, content)
  if older.actor == newer.actor:
    return None
  with SessionLocal() as db:
    row = clash_row(project_id=project_id, path=path, base_revision=_revision(base), older=older, newer=newer)
    db.add(row)
    db.commit()
    tell_replaced_person(db, row)
    return row.id


def record_unwritten(
  *, project_id: str, root: Path, path: str, base_revision: str | None, content: bytes,
  authors: list[tuple[str, str]],
) -> None:
  """Record co-edited typing the write path refused (``text_sessions``): the
  file grew too large to keep a version of since, by a direct write, so a
  member's typing may not replace it. The file stands as the newer edit, the
  owner's (only a direct write makes such a file), and is named but not
  kept. The typing (``content``) is kept, and each person who typed it
  (``authors``: change-log actor, name) gets the note, from which it can be
  brought back once the file allows."""
  project_versions.keep(project_id, content)
  target = project_file(root, path)
  kept_revision = workspace_files.file_revision(target) if target is not None else None
  at = now_naive_utc()
  txn_id = str(uuid.uuid4())
  with SessionLocal() as db:
    newer = Edit("owner", _owner_name(db), at, b"")
    people: dict[str, str] = {}
    for key, name in authors:
      people.setdefault(person_actor(key), name)
    rows = []
    for actor, name in people.items():
      row = clash_row(
        project_id=project_id, path=path, base_revision=base_revision,
        older=Edit(actor, name, at, content), newer=newer, txn_id=txn_id,
      )
      row.kept_revision = kept_revision
      db.add(row)
      rows.append(row)
    db.commit()
    for row in rows:
      tell_replaced_person(db, row)


def clash_row(
  *, project_id: str, path: str, base_revision: str | None, older: Edit, newer: Edit,
  txn_id: str | None = None,
) -> models.ProjectEditClash:
  """A clash record, not yet added to a session. The caller keeps every
  version it names in ``project_versions``."""
  return models.ProjectEditClash(
    id=str(uuid.uuid4()), project_id=project_id, path=path, state=REPLACED,
    base_revision=base_revision, kept_revision=_revision(newer.content),
    replaced_revision=_revision(older.content),
    kept_actor=newer.actor, kept_by=newer.by[:256], kept_at=newer.at,
    replaced_actor=older.actor, replaced_by=older.by[:256], replaced_at=older.at,
    txn_id=txn_id, resolved_at=None,
  )



def replaced_person(project_id: str, path: str, revision: str) -> tuple[str, str, datetime]:
  """Whose edit a write replaces: (actor, name, time) of the person who saved
  the replaced revision (the owner, for a file no change row explains)."""
  with SessionLocal() as db:
    row = db.query(models.ProjectChange).filter(
      models.ProjectChange.project_id == project_id, models.ProjectChange.path == path,
      models.ProjectChange.revision == revision,
    ).order_by(models.ProjectChange.id.desc()).first()
    if row is None:
      return ("owner", _owner_name(db), now_naive_utc())
    return person_actor(row.actor_key), author_name(db, row), row.created_at


def clash_for(
  project_id: str, path: str, current: str, ours: bytes, landed: bytes, base: str | None,
  actor_key: str,
):
  """The clash a write that replaces someone's lines lands as, or None.

  A clash is recorded where a person's edit was replaced by someone else's."""
  from app import project_writes
  older = replaced_person(project_id, path, current)
  if not _is_person(older[0]) or older[0] == person_actor(actor_key):
    return None
  return project_writes.ClashSpec(older=older, base_revision=base)



# -- the project's files ------------------------------------------------------------

def project_file(root: Path, path: str) -> Path | None:
  try:
    return workspace_files.resolve_path(root, path, hidden_dirs=workspace_files.GIT_METADATA_NAMES)
  except (workspace_files.InvalidWorkspacePath, workspace_files.UnavailableWorkspacePath):
    return None


def read_file(target: Path) -> bytes | None:
  try:
    return target.read_bytes() if target.is_file() else None
  except OSError:
    return None




# -- the replaced person's note -----------------------------------------------------

# The project's own pages in Settings are named as they are there.
_PAGE_NAMES = {project_knowledge.INSTRUCTIONS: "Instructions", project_knowledge.MEMORY: "Memory"}


def note_title(row: models.ProjectEditClash) -> str:
  return f"Your edit in {_PAGE_NAMES.get(row.path, row.path)} was replaced"


def note_line(row: models.ProjectEditClash) -> str:
  return f"{row.kept_by} changed it after your edit. Both are kept in the file’s versions."


def tell_replaced_person(db: Session, row: models.ProjectEditClash) -> None:
  """The one push of a note, and only for the owner of this Möbius. A
  collaborator sees the note in the project; nobody else is told
  anything."""
  if row.replaced_actor != "owner":
    return
  owner = db.query(models.Owner).first()
  if owner is None:
    return
  if _told_for_transaction(db, row):
    return  # one push per multi-file change; its other notes are in the project
  from app.push import notify_owner
  try:
    notify_owner(
      db, owner.id, title=note_title(row), body=note_line(row),
      source_type="system", source_id=row.id,
      target=f"/shell/?project={row.project_id}", tag=f"project-clash:{row.id}",
    )
  except Exception:
    log.exception("could not send the replaced-edit note %s", row.id)


def _told_for_transaction(db: Session, row: models.ProjectEditClash) -> bool:
  """Whether the owner was already pushed a note from the same change."""
  if not row.txn_id:
    return False
  clash = models.ProjectEditClash
  siblings = [clash_id for (clash_id,) in db.query(clash.id).filter(
    clash.txn_id == row.txn_id, clash.id != row.id,
  )]
  return bool(siblings) and db.query(models.Notification.id).filter(
    models.Notification.source_id.in_(siblings),
  ).first() is not None



def unanswered(db: Session, project_id: str, actor: str) -> Query:
  """The person's unanswered notes that have not faded yet, oldest first."""
  clash = models.ProjectEditClash
  return db.query(clash).filter(
    clash.project_id == project_id,
    clash.state == REPLACED,
    clash.replaced_actor == actor,
    clash.created_at > now_naive_utc() - NOTE_FADES_AFTER,
  ).order_by(clash.created_at.asc())


def open_notes(db: Session, project_id: str, actor: str) -> list[models.ProjectEditClash]:
  """The notes shown to a person at once."""
  return unanswered(db, project_id, actor).limit(20).all()


def _iso(value: datetime | None) -> str | None:
  return value.replace(tzinfo=UTC).isoformat() if value is not None else None


# How much a note quotes, and how many lines are worth comparing for that.
_QUOTE_PLACES = 20
_QUOTE_CHARS = 1000
_QUOTE_MAX_LINES = 2000


def _brought_back(path: str, base: bytes | None, kept: bytes | None, mine: bytes) -> bytes:
  """The newer edit with the lines it replaced put back; the whole replaced
  version when the two cannot be compared, or would together break a file or
  be too large."""
  if base is None or kept is None:
    return mine
  merged = line_merge.bring_back(base, kept, mine)
  if merged is None or len(merged) > project_versions.MAX_VERSION_BYTES:
    return mine
  if not file_checks.reads(path, merged) and file_checks.reads(path, mine):
    return mine
  return merged


@functools.lru_cache(maxsize=128)  # versions never change, and open notes are read every few seconds
def _replaced_text(project_id: str, path: str, base: str | None, replaced: str, kept: str) -> dict[str, Any] | None:
  """What "Bring mine back" would change in the newer edit: the ``places``,
  each with the person's lines (``mine``) and what stands there instead
  (``theirs``), and whether some of it is ``cut``. None when a version is not
  kept or not text, or is too long to compare."""
  before, now, mine = (project_versions.read(project_id, revision) if revision else None for revision in (base, kept, replaced))
  if now is None or mine is None or not (line_merge.is_text(now) and line_merge.is_text(mine)):
    return None
  if max(version.count(b"\n") for version in (before or b"", now, mine)) > _QUOTE_MAX_LINES:
    return None
  back, stands = (version.decode("utf-8").splitlines() for version in (_brought_back(path, before, now, mine), now))
  places = [
    {"mine": "\n".join(back[i1:i2]).strip("\n"), "theirs": "\n".join(stands[j1:j2]).strip("\n")}
    for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(None, back, stands).get_opcodes() if tag != "equal"
  ]
  places = [place for place in places if place["mine"].strip() or place["theirs"].strip()]  # not mere blank lines
  if not places:
    return None
  shown = [{side: text[:_QUOTE_CHARS] for side, text in place.items()} for place in places[:_QUOTE_PLACES]]
  return {"places": shown, "cut": shown != places}


def note_view(db: Session, row: models.ProjectEditClash) -> dict[str, Any]:
  return {
    "id": row.id,
    "path": row.path,
    "text": _replaced_text(
      str(row.project_id), row.path, row.base_revision, row.replaced_revision, row.kept_revision,
    ),
    "kept_by": kept_by_name(db, row),
    "kept_at": _iso(row.kept_at),
    "replaced_at": _iso(row.replaced_at),
    "created_at": _iso(row.created_at),
  }


class NoteGone(Exception):
  """The note was answered already, faded, or is not this person's."""


def dismiss(db: Session, project_id: str, clash_id: str, actor: str) -> None:
  row = _own_note(db, project_id, clash_id, actor)
  row.state, row.resolved_at = DISMISSED, now_naive_utc()
  db.commit()


def _own_note(db: Session, project_id: str, clash_id: str, actor: str) -> models.ProjectEditClash:
  row = db.get(models.ProjectEditClash, clash_id)
  if row is None or str(row.project_id) != str(project_id) or row.replaced_actor != actor:
    raise NoteGone("That note was not found.")
  if row.state != REPLACED:
    raise NoteGone("That note was already answered.")
  return row


def _replaces_lines(before: bytes, after: bytes) -> bool:
  if not (line_merge.is_text(before) and line_merge.is_text(after)):
    return True
  matcher = difflib.SequenceMatcher(None, before.splitlines(), after.splitlines())
  return any(tag in ("replace", "delete") for tag, *_span in matcher.get_opcodes())


async def bring_back(project_id: str, root: Path, clash_id: str, actor: str, by: str) -> list[int]:
  """Put the replaced lines back as a new edit by their author; returns the
  change rows it recorded (none when the file already holds them). What the
  newer edit changed elsewhere stays.

  Where the file still holds the newer edit (or changed since only on other
  lines), it is written straight away and the person whose lines that
  replaces gets the same small note. Where someone changed the same lines
  again since, it lands as the newer edit of a clash of its own."""
  with SessionLocal() as db:
    row = _own_note(db, project_id, clash_id, actor)
    path, base_revision = row.path, row.base_revision
    mine = project_versions.read(project_id, row.replaced_revision)
    kept = project_versions.read(project_id, row.kept_revision)
    base = project_versions.read(project_id, base_revision) if base_revision else None
  if mine is None:
    raise NoteGone("That edit is no longer kept.")
  mine = await settled.run_settled(_brought_back, path, base, kept, mine)
  target = project_file(root, path)
  if target is None:
    raise NoteGone("That file can no longer be changed here.")
  async with fs_locks.source_dir_lock(str(root)):
    current = await settled.run_settled(read_file, target)
    if current == mine:
      written, lands_as_clash = None, False
    elif current is None or current == kept:
      written, lands_as_clash = mine, False
    else:
      merged = await settled.run_settled(file_checks.combine, path, kept, current, mine) \
        if kept is not None else None
      written, lands_as_clash = (merged, False) if merged is not None else (
        await settled.run_settled(_brought_back, path, kept, current, mine), True)
      if written == current:
        written = None
    replaced_actor, replaced_by, replaced_at = await settled.run_settled(_last_edit, project_id, path, target)
    if written is None:
      await settled.run_settled(_mark_restored, clash_id)
      return []
    # The write, the settled note and any clash or note it causes are one
    # recoverable operation (see project_writes).
    from app import project_writes
    older = (replaced_actor, replaced_by, replaced_at)
    if current is not None and not _replaces_lines(current, written):
      spec = None  # it only adds lines: nobody's edit is replaced
    elif lands_as_clash:
      # A clash of its own: the version it replaces, then this one. Both
      # count from where the first two edits began, so every line this one
      # replaces is among those the other person can bring back.
      spec = project_writes.ClashSpec(older=older, base_revision=base_revision)
    elif current is not None and _is_person(replaced_actor) and replaced_actor != actor:
      spec = project_writes.ClashSpec(older=older, base_revision=base_revision)
    else:
      spec = None
    write = project_writes.Write(
      project_id=project_id, root=root, path=path, content=written, actor_key=actor,
      display_name=by, replaces=_revision(current), clash=spec, restores_clash_id=clash_id,
    )
    landed = await settled.run_settled(_land_counted, write)
  return [change_id for change_id in (landed.move_change_id, landed.change_id) if change_id is not None]


def _land_counted(write):
  """Land a brought-back edit. A member's is held to the room members are
  given, as any of their writes is (``project_member_storage.counted``).
  Raises ``NoRoomToKeep`` when there is no room to keep the large file it
  replaces."""
  from app import project_member_storage, project_versions, project_writes
  landing = project_writes.plan([write])
  with project_member_storage.counted(write.project_id, write.root, write.actor_key, landing) as count:
    [landed] = count.report(project_writes.land_many(landing))
  if landed is None:
    raise project_versions.NoRoomToKeep(f"no room to keep {write.path} before it is replaced")
  return landed


def _revision(content: bytes | None) -> str | None:
  return hashlib.sha256(content).hexdigest() if content is not None else None


def _last_edit(project_id: str, path: str, target: Path) -> tuple[str, str, datetime]:
  with SessionLocal() as db:
    return last_edit(db, project_id, path, target)


def _mark_restored(clash_id: str) -> None:
  """The file already holds the replaced edit again: the note just ends."""
  with SessionLocal() as db:
    row = db.get(models.ProjectEditClash, clash_id)
    row.state, row.resolved_at = RESTORED, now_naive_utc()
    db.commit()
