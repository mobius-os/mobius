"""Same-lines clashes in a shared project: recording them and the one note.

Every change reaches a shared project at once and a clash never holds
anyone up: the newer edit is already the project's file when its clash is
recorded (``record_clash``, or ``project_writes`` for a write that lands as
one). Both edits are kept in the file's versions (``project_versions``) and
the clash row, so either can be brought back; nothing is committed for
anyone.

A clash is ``replaced`` when it is recorded: the newer edit stands and one
small note goes only to the person whose edit was replaced. "Bring mine
back" (``bring_back``) lands their version as a new edit, and then whoever's
edit that replaces gets the same note (``restored``); "OK" (``dismiss``)
closes it (``dismissed``). An unanswered note fades after
``NOTE_FADES_AFTER``; there are no reminders.

Callers: the project's write path (``project_mutations``, ``project_writes``),
a live copy's clash report (``routes.live_copy_source``), and the note routes
(``routes.project_clashes``).
"""

from __future__ import annotations

import hashlib
import logging
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from sqlalchemy.orm import Session

from app import file_checks, fs_locks, models, project_versions, settled, workspace_files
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


def last_edit(db: Session, project_id: str, path: str, target: Path | None) -> tuple[str, str, datetime]:
  """Who made a project file's current version and when: (actor, name, time).

  Read from the change log; a file with no recorded change is the owner's,
  dated by its modification time."""
  row = db.query(models.ProjectChange).filter(
    models.ProjectChange.project_id == project_id, models.ProjectChange.path == path,
  ).order_by(models.ProjectChange.id.desc()).first()
  if row is not None:
    actor = person_actor(row.actor_key)
    if str(row.actor_key).startswith("agent:"):
      return actor, f"{_owner_name(db)}’s assistant", row.created_at
    return actor, str(row.display_name or "Someone"), row.created_at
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
  problem: str = "",
) -> str | None:
  """Record a same-lines clash whose newer edit is already the project's file.

  The caller holds the project's source lock. Both edits are kept in
  ``project_versions`` and the clash row, and the person whose edit was
  replaced is told. Returns the clash id, or None when both edits are one
  person's (the newer simply stands). A write that has yet to land as
  such a newer edit records its clash through ``project_writes`` instead, so
  the write and the clash are recovered together."""
  for edit in (older, newer):
    # Kept even when both are one person's (no clash then: the newer stands).
    project_versions.keep(project_id, edit.content)
  if older.actor == newer.actor:
    return None
  with SessionLocal() as db:
    row = clash_row(project_id=project_id, path=path, base=base, older=older, newer=newer)
    db.add(row)
    if problem:
      db.add(models.ProjectEditClashProblem(clash_id=row.id, problem=problem[:1000]))
    db.commit()
    tell_replaced_person(db, row)
    return row.id


def clash_row(
  *, project_id: str, path: str, base: bytes | None, older: Edit, newer: Edit,
  state: str = REPLACED, thing: str = "", kept_choice: str = "", replaced_choice: str = "",
) -> models.ProjectEditClash:
  """A clash record, not yet added to a session."""
  return models.ProjectEditClash(
    id=str(uuid.uuid4()), project_id=project_id, path=path, state=state,
    base_content=base, kept_content=newer.content,
    kept_revision=hashlib.sha256(newer.content).hexdigest(),
    replaced_content=older.content,
    kept_actor=newer.actor, kept_by=newer.by[:256], kept_at=newer.at,
    replaced_actor=older.actor, replaced_by=older.by[:256], replaced_at=older.at,
    thing=thing, kept_choice=kept_choice, replaced_choice=replaced_choice,
    resolved_at=None,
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
    by = f"{_owner_name(db)}’s assistant" if str(row.actor_key).startswith("agent:") else str(row.display_name or "Someone")
    return person_actor(row.actor_key), by, row.created_at


def clash_for(
  project_id: str, path: str, current: str, ours: bytes, landed: bytes, base: str | None,
  actor_key: str, problem: str | None,
):
  """The clash a write that replaces someone's lines lands as, or None.

  A clash is recorded where a person's edit was replaced by someone else's.
  On a live copy the replaced edit may be someone's on the shared project (a
  ``remote:`` actor): the change row's typed-on revision carries it there,
  and that project records it."""
  from app import project_writes
  older = replaced_person(project_id, path, current)
  if not _is_person(older[0]) or older[0] == person_actor(actor_key):
    return None
  return project_writes.ClashSpec(older=older, base_revision=base, problem=problem or "")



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

def note_title(row: models.ProjectEditClash) -> str:
  if row.kept_choice == "deleted":
    return f"{row.path} was deleted after your edit"
  if row.kept_choice == "unplaced":
    return f"Your edit to {row.path} was kept aside"
  return f"Your {row.thing or 'edit'} in {row.path} was replaced"


def note_line(row: models.ProjectEditClash) -> str:
  if row.kept_choice == "deleted":
    return f"{row.kept_by} deleted it after your edit. Your edit is kept; bring it back if you want it."
  if row.kept_choice == "unplaced":
    return ("It was made on a file that could not be told apart from another with the same name, "
            "so it was not applied. Your edit is kept; bring it back to put it there.")
  change = f" to {row.kept_choice}" if row.kept_choice else ""
  yours = f"your {row.replaced_choice}" if row.replaced_choice else "your edit"
  return f"{row.kept_by} changed it{change} after {yours}. Both are kept in the file’s versions."


def tell_replaced_person(db: Session, row: models.ProjectEditClash) -> None:
  """The one push of a note, and only for the owner of this Möbius. A
  collaborator sees the note in the project (their own Möbius pushes it when
  their live copy fetches it); nobody else is told anything."""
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
  link = db.get(models.ProjectEditClashTxn, row.id)
  if link is None:
    return False
  siblings = [clash_id for (clash_id,) in db.query(models.ProjectEditClashTxn.clash_id).filter(
    models.ProjectEditClashTxn.txn_id == link.txn_id, models.ProjectEditClashTxn.clash_id != row.id,
  )]
  return bool(siblings) and db.query(models.Notification.id).filter(
    models.Notification.source_id.in_(siblings),
  ).first() is not None



def open_notes(db: Session, project_id: str, actor: str) -> list[models.ProjectEditClash]:
  """The person's unanswered notes that have not faded yet, oldest first."""
  clash = models.ProjectEditClash
  return db.query(clash).filter(
    clash.project_id == project_id,
    clash.state == REPLACED,
    clash.replaced_actor == actor,
    clash.created_at > now_naive_utc() - NOTE_FADES_AFTER,
  ).order_by(clash.created_at.asc()).limit(20).all()


def _iso(value: datetime | None) -> str | None:
  return value.replace(tzinfo=UTC).isoformat() if value is not None else None


def note_view(row: models.ProjectEditClash) -> dict[str, Any]:
  return {
    "id": row.id,
    "path": row.path,
    "thing": row.thing,
    "kept_by": row.kept_by,
    "kept_choice": row.kept_choice,
    "replaced_choice": row.replaced_choice,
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


async def bring_back(project_id: str, root: Path, clash_id: str, actor: str, by: str) -> list[int]:
  """Put the replaced edit back as a new edit by its author; returns the
  change rows it recorded (none when the file already holds it).

  Where the file still holds the newer edit (or changed since only on other
  lines), it is written straight away and the person whose edit that
  replaces gets the same small note. Where someone changed the same lines
  again since, it lands as the newer edit of a clash of its own."""
  with SessionLocal() as db:
    row = _own_note(db, project_id, clash_id, actor)
    path, mine = row.path, bytes(row.replaced_content)
    kept = bytes(row.kept_content) if row.kept_content is not None else None
    note = {
      "base": bytes(row.base_content) if row.base_content is not None else None,
      "thing": row.thing, "kept_choice": row.replaced_choice, "replaced_choice": row.kept_choice,
    }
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
      merged = (await settled.run_settled(file_checks.combine, path, kept, current, mine, root=root)).content \
        if kept is not None else None
      written, lands_as_clash = (merged, False) if merged is not None else (mine, True)
    replaced_actor, replaced_by, replaced_at = await settled.run_settled(_last_edit, project_id, path, target)
    if written is None:
      await settled.run_settled(_mark_restored, clash_id)
      return []
    # The write, the settled note and any clash or note it causes are one
    # recoverable operation (see project_writes).
    from app import project_writes
    older = (replaced_actor, replaced_by, replaced_at)
    if lands_as_clash:
      # A clash of its own: the version it replaces, then this one.
      spec, spec_base = project_writes.ClashSpec(
        older=older, base_revision=_revision(kept),
      ), kept
    elif current is not None and _is_person(replaced_actor) and replaced_actor != actor:
      spec, spec_base = project_writes.ClashSpec(
        older=older, base_revision=_revision(note["base"]), state=REPLACED,
        thing=note["thing"], kept_choice=note["kept_choice"], replaced_choice=note["replaced_choice"],
      ), note["base"]
    else:
      spec, spec_base = None, None
    landed = await settled.run_settled(project_writes.land, project_writes.Write(
      project_id=project_id, root=root, path=path, content=written, actor_key=actor,
      display_name=by, clash=spec, clash_base=spec_base, restores_clash_id=clash_id,
    ))
  return [change_id for change_id in (landed.move_change_id, landed.change_id) if change_id is not None]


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
