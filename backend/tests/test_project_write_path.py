"""The project write path: one gate every file write goes through.

What these hold the gate to: no version Möbius has acknowledged becomes
unrecoverable because of a later write, a failed write, a folder delete or
the store's own cleanup; a browser save stays the strict compare-and-set it
always was; and two edits made from the same version combine line by line
when they touch different lines, with the newer one landing (and both kept)
when they do not.
"""

from __future__ import annotations

import asyncio
import errno
import hashlib
import json
import os
import time
from pathlib import Path
from urllib.parse import urlsplit

import pytest

from app import models, project_member_storage, project_mutations as pm, project_versions, project_writes, storage_io


def _rev(text: str) -> str:
  return hashlib.sha256(text.encode()).hexdigest()


def _project(client, auth, name="Shared"):
  response = client.post("/api/projects", headers=auth, json={"name": name, "template_id": "blank"})
  assert response.status_code == 200, response.text
  return response.json()["id"]


def _member(client, auth, project_id, name="Mo"):
  invite = client.post(
    f"/api/projects/{project_id}/invites", headers=auth,
    json={"invitee_name": name},
  )
  assert invite.status_code == 200, invite.text
  secret = urlsplit(invite.json()["join_url"]).fragment
  redeemed = client.post("/api/projects/invites/redeem", json={"invite": secret, "display_name": name})
  assert redeemed.status_code == 200, redeemed.text
  return {"Authorization": f"Bearer {redeemed.json()['access_token']}"}


def _root(db, project_id) -> Path:
  from app.routes.projects import _project_root
  return _project_root(db.get(models.Project, project_id))


def _save(client, headers, project_id, path, content, expected):
  response = client.put(
    f"/api/projects/{project_id}/file?path={path}", headers=headers,
    json={"content": content, "expected_revision": expected},
  )
  assert response.status_code == 200, response.text
  return response.json()["revision"]


def _rows(db, project_id):
  rows = db.query(models.ProjectChange).filter_by(project_id=project_id).order_by(models.ProjectChange.id).all()
  db.rollback()
  return rows


def _shared_file(client, auth, db, text="line 1\nline 2\nline 3\n"):
  project_id = _project(client, auth)
  mo = _member(client, auth, project_id)
  _save(client, auth, project_id, "notes.txt", text, None)
  return project_id, mo, _root(db, project_id)


def _apply(db, project_id, *changes, actor="owner", name="Owner"):
  return pm.apply_changes(
    project_id=project_id, root=_root(db, project_id), changes=list(changes),
    actor_key=actor, display_name=name,
  )


# -- browser saves stay a strict compare-and-set -------------------------------------

def test_a_save_and_the_version_it_replaced_are_kept_before_it_is_acknowledged(client, auth, db):
  project_id, mo, root = _shared_file(client, auth, db, "first\n")
  # Written directly (no route recorded it), then replaced by a collaborator.
  (root / "notes.txt").write_text("written directly\n")
  revision = _save(client, mo, project_id, "notes.txt", "mo's version\n", _rev("written directly\n"))
  assert project_versions.read(project_id, revision) == b"mo's version\n"
  assert project_versions.read(project_id, _rev("written directly\n")) == b"written directly\n"
  [*_, last] = _rows(db, project_id)
  assert (last.revision, last.base_revision) == (revision, _rev("written directly\n"))
  assert last.txn_id


def test_a_stale_save_is_refused_and_changes_nothing(client, auth, db):
  project_id, mo, root = _shared_file(client, auth, db, "one\n")
  _save(client, auth, project_id, "notes.txt", "two\n", _rev("one\n"))
  stale = client.put(
    f"/api/projects/{project_id}/file?path=notes.txt", headers=mo,
    json={"content": "mine\n", "expected_revision": _rev("one\n")},
  )
  assert stale.status_code == 409
  assert stale.json()["detail"] == {
    "code": "file_revision_conflict",
    "message": "This file changed elsewhere. Your draft was not overwritten.",
    "path": "notes.txt", "expected_revision": _rev("one\n"), "current_revision": _rev("two\n"),
  }
  assert (root / "notes.txt").read_text() == "two\n"


def test_a_save_after_a_rename_is_refused_and_says_where_the_file_went(client, auth, db):
  project_id, mo, root = _shared_file(client, auth, db, "opened\n")
  moved = client.post(
    f"/api/projects/{project_id}/move", headers=auth, json={"from_path": "notes.txt", "to_path": "docs/notes.txt"},
  )
  assert moved.status_code == 200, moved.text
  stale = client.put(
    f"/api/projects/{project_id}/file?path=notes.txt", headers=mo,
    json={"content": "draft\n", "expected_revision": _rev("opened\n")},
  )
  assert stale.status_code == 409
  assert stale.json()["detail"]["current_path"] == "docs/notes.txt"
  assert not (root / "notes.txt").exists()
  assert (root / "docs" / "notes.txt").read_text() == "opened\n"


def test_saving_the_same_content_again_records_nothing(client, auth, db):
  project_id, _mo, _root_dir = _shared_file(client, auth, db, "same\n")
  before = len(_rows(db, project_id))
  assert _save(client, auth, project_id, "notes.txt", "same\n", _rev("same\n")) == _rev("same\n")
  assert len(_rows(db, project_id)) == before


def test_an_owner_force_save_keeps_the_version_it_discards(client, auth, db):
  project_id, _mo, root = _shared_file(client, auth, db, "theirs\n")
  response = client.put(
    f"/api/projects/{project_id}/file?path=notes.txt&force=true", headers=auth,
    json={"content": "forced\n"},
  )
  assert response.status_code == 200, response.text
  assert (root / "notes.txt").read_text() == "forced\n"
  assert project_versions.read(project_id, _rev("theirs\n")) == b"theirs\n"


def test_a_save_fails_before_changing_anything_when_the_store_cannot_keep(client, auth, db, monkeypatch):
  project_id, mo, root = _shared_file(client, auth, db, "kept\n")

  def unavailable(*_args, **_kwargs):
    raise OSError("store unavailable")

  monkeypatch.setattr(project_versions, "keep", unavailable)
  with pytest.raises(OSError):
    client.put(f"/api/projects/{project_id}/file?path=notes.txt", headers=mo, json={
      "content": "lost?\n", "expected_revision": _rev("kept\n"),
    })
  assert (root / "notes.txt").read_text() == "kept\n"


# -- deletes -------------------------------------------------------------------------

def test_deleting_a_file_keeps_it_and_records_what_it_replaced(client, auth, db):
  project_id, mo, root = _shared_file(client, auth, db, "doomed\n")
  response = client.delete(f"/api/projects/{project_id}/file?path=notes.txt", headers=mo)
  assert response.status_code == 200, response.text
  assert not (root / "notes.txt").exists()
  [*_, last] = _rows(db, project_id)
  assert (last.kind, last.path, last.base_revision) == ("path_deleted", "notes.txt", _rev("doomed\n"))
  assert project_versions.read(project_id, _rev("doomed\n")) == b"doomed\n"


def test_deleting_a_folder_removes_it_at_once_and_records_one_change(client, auth, db):
  """A folder delete keeps nothing: kept versions serve combining and
  rollback of files that still exist, and copying a dependency tree would hold
  the project's lock and spend disk on a delete."""
  project_id, mo, root = _shared_file(client, auth, db)
  (root / "web" / "node_modules" / "dep").mkdir(parents=True)
  (root / "web" / "index.html").write_text("<p>hi</p>\n")
  (root / "web" / "node_modules" / "dep" / "index.js").write_text("module.exports = 1\n")
  response = client.delete(f"/api/projects/{project_id}/file?path=web", headers=mo)
  assert response.status_code == 200, response.text
  assert not (root / "web").exists()
  [*_, last] = _rows(db, project_id)
  assert (last.kind, last.path) == ("path_deleted", "web")
  assert project_versions.read(project_id, _rev("module.exports = 1\n")) is None


# -- the gate's rule for edits made from an older version ----------------------------

def test_edits_to_different_lines_combine(client, auth, db):
  project_id, _mo, root = _shared_file(client, auth, db, "a\nb\nc\n")
  _save(client, auth, project_id, "notes.txt", "A\nb\nc\n", _rev("a\nb\nc\n"))
  _txn, [outcome] = _apply(db, project_id, pm.Change(
    path="notes.txt", content=b"a\nb\nC\n", base_revision=_rev("a\nb\nc\n"),
  ), actor="member:1", name="Mo")
  assert outcome.result == pm.MERGED
  assert (root / "notes.txt").read_text() == "A\nb\nC\n"
  assert outcome.content == b"A\nb\nC\n"


def test_edits_to_the_same_lines_land_the_newer_and_keep_both(client, auth, db):
  project_id, _mo, root = _shared_file(client, auth, db, "colour = red\n")
  _save(client, auth, project_id, "notes.txt", "colour = green\n", _rev("colour = red\n"))
  _txn, [outcome] = _apply(db, project_id, pm.Change(
    path="notes.txt", content=b"colour = blue\n", base_revision=_rev("colour = red\n"),
  ), actor="member:1", name="Mo")
  assert outcome.result == pm.CLASH
  assert (root / "notes.txt").read_text() == "colour = blue\n"
  for text in ("colour = red\n", "colour = green\n", "colour = blue\n"):
    assert project_versions.read(project_id, _rev(text)) == text.encode()


def test_removing_a_file_someone_edited_since_keeps_their_edit(client, auth, db):
  project_id, _mo, root = _shared_file(client, auth, db, "v1\n")
  _save(client, auth, project_id, "notes.txt", "v2\n", _rev("v1\n"))
  _txn, [outcome] = _apply(db, project_id, pm.Change(
    path="notes.txt", content=None, base_revision=_rev("v1\n"),
  ), actor="member:1", name="Mo")
  assert outcome.result == pm.KEPT
  assert (root / "notes.txt").read_text() == "v2\n"


def test_an_edit_of_a_file_someone_removed_brings_it_back(client, auth, db):
  project_id, _mo, root = _shared_file(client, auth, db, "v1\n")
  assert client.delete(f"/api/projects/{project_id}/file?path=notes.txt", headers=auth).status_code == 200
  _txn, [outcome] = _apply(db, project_id, pm.Change(
    path="notes.txt", content=b"v1 edited\n", base_revision=_rev("v1\n"),
  ), actor="member:1", name="Mo")
  assert outcome.result == pm.APPLIED
  assert (root / "notes.txt").read_text() == "v1 edited\n"


def test_an_edit_made_before_a_rename_lands_on_the_renamed_file(client, auth, db):
  project_id, _mo, root = _shared_file(client, auth, db, "v1\n")
  moved = client.post(
    f"/api/projects/{project_id}/move", headers=auth, json={"from_path": "notes.txt", "to_path": "renamed.txt"},
  )
  assert moved.status_code == 200, moved.text
  _txn, [outcome] = _apply(db, project_id, pm.Change(
    path="notes.txt", content=b"v2\n", base_revision=_rev("v1\n"),
  ), actor="member:1", name="Mo")
  assert (outcome.path, outcome.moved_from) == ("renamed.txt", "notes.txt")
  assert (root / "renamed.txt").read_text() == "v2\n"
  assert not (root / "notes.txt").exists()


def test_a_repeated_change_is_harmless(client, auth, db):
  project_id, _mo, _root_dir = _shared_file(client, auth, db, "v1\n")
  change = pm.Change(path="notes.txt", content=b"v2\n", base_revision=_rev("v1\n"))
  _apply(db, project_id, change)
  before = len(_rows(db, project_id))
  _txn, [outcome] = _apply(db, project_id, change)
  assert outcome.result == pm.UNCHANGED
  assert len(_rows(db, project_id)) == before


# -- a changeset lands whole or not at all -------------------------------------------

def test_the_files_of_one_changeset_share_one_transaction(client, auth, db):
  project_id = _project(client, auth)
  txn, outcomes = _apply(
    db, project_id,
    pm.Change(path="a.txt", content=b"a\n", base_revision=None),
    pm.Change(path="b.txt", content=b"b\n", base_revision=None),
  )
  assert [outcome.result for outcome in outcomes] == [pm.APPLIED, pm.APPLIED]
  rows = [row for row in _rows(db, project_id) if row.path in ("a.txt", "b.txt")]
  assert {row.txn_id for row in rows} == {txn}


def test_a_changeset_whose_record_fails_puts_every_file_back(client, auth, db, monkeypatch):
  project_id = _project(client, auth)
  _apply(db, project_id, pm.Change(path="a.txt", content=b"a1\n", base_revision=None))
  root = _root(db, project_id)
  real = project_writes._record
  calls = {"n": 0}

  def fail_second(*args, **kwargs):
    calls["n"] += 1
    if calls["n"] == 2:
      raise RuntimeError("database unavailable")
    return real(*args, **kwargs)

  monkeypatch.setattr(project_writes, "_record", fail_second)
  with pytest.raises(RuntimeError):
    _apply(
      db, project_id,
      pm.Change(path="a.txt", content=b"a2\n", base_revision=_rev("a1\n")),
      pm.Change(path="b.txt", content=b"b\n", base_revision=None),
    )
  assert (root / "a.txt").read_text() == "a1\n"
  assert not (root / "b.txt").exists()


# -- the version store ---------------------------------------------------------------

def test_kept_versions_survive_losing_the_repository(client, auth, db):
  project_id, mo, root = _shared_file(client, auth, db, "v1\n")
  _save(client, mo, project_id, "notes.txt", "v2\n", _rev("v1\n"))
  _save(client, auth, project_id, "notes.txt", "v3\n", _rev("v2\n"))
  for path in root.rglob("*"):
    if path.is_file():
      path.unlink()
  for text in ("v1\n", "v2\n", "v3\n"):
    assert project_versions.read(project_id, _rev(text)) == text.encode()


def test_a_damaged_kept_version_is_never_served_as_the_version_it_names(client, auth):
  project_id = _project(client, auth)
  revision = project_versions.keep(project_id, b"original\n")
  import zlib
  project_versions._blob_path(project_id, revision).write_bytes(zlib.compress(b"tampered\n"))
  assert project_versions.read(project_id, revision) is None


def test_sweep_keeps_named_and_recent_versions_and_removes_old_orphans(client, auth, db):
  project_id, _mo, _root_dir = _shared_file(client, auth, db, "named\n")
  orphan_old = project_versions.keep(project_id, b"orphan old\n")
  orphan_new = project_versions.keep(project_id, b"orphan new\n")
  named = _rev("named\n")
  long_ago = time.time() - project_versions.UNREFERENCED_GRACE_S - 60
  for revision in (orphan_old, named):
    os.utime(project_versions._blob_path(project_id, revision), (long_ago, long_ago))
  # An interrupted keep leaves a temp file behind; it names nothing.
  temp = project_versions._blob_path(project_id, orphan_old).parent / ".x.abcd1234.tmp"
  temp.write_bytes(b"partial")
  os.utime(temp, (long_ago, long_ago))
  result = project_versions.sweep()
  assert result.removed == 2
  assert project_versions.read(project_id, orphan_old) is None
  assert not temp.exists()
  assert project_versions.read(project_id, orphan_new) == b"orphan new\n"
  assert project_versions.read(project_id, named) == b"named\n"


def test_a_version_named_only_as_a_replaced_base_outlives_the_grace(client, auth, db):
  project_id, _mo, _root_dir = _shared_file(client, auth, db, "base\n")
  _save(client, auth, project_id, "notes.txt", "next\n", _rev("base\n"))
  long_ago = time.time() - project_versions.UNREFERENCED_GRACE_S - 60
  os.utime(project_versions._blob_path(project_id, _rev("base\n")), (long_ago, long_ago))
  project_versions.sweep()
  assert project_versions.read(project_id, _rev("base\n")) == b"base\n"


def test_keeping_a_version_again_restarts_its_grace(client, auth):
  project_id = _project(client, auth)
  revision = project_versions.keep(project_id, b"reused\n")
  long_ago = time.time() - project_versions.UNREFERENCED_GRACE_S - 60
  os.utime(project_versions._blob_path(project_id, revision), (long_ago, long_ago))
  project_versions.keep(project_id, b"reused\n")
  project_versions.sweep()
  assert project_versions.read(project_id, revision) == b"reused\n"


def test_versions_of_a_project_deleted_past_recovery_are_removed_after_the_grace(client, auth, db):
  project_id = _project(client, auth)
  revision = project_versions.keep(project_id, b"gone\n")
  folder = project_versions._project_dir(project_id)
  long_ago = time.time() - project_versions.UNREFERENCED_GRACE_S - 60
  db.query(models.ProjectChange).filter_by(project_id=project_id).delete()
  db.query(models.Project).filter_by(id=project_id).delete()
  db.commit()
  assert project_versions.sweep().removed_projects == 0  # still within the grace
  os.utime(project_versions._blob_path(project_id, revision), (long_ago, long_ago))
  assert project_versions.sweep().removed_projects == 1
  assert not folder.exists()


# -- members' writes stay within the room they are given -----------------------------

def _disk_room(monkeypatch, room: bool):
  monkeypatch.setattr(project_member_storage, "has_room_for", lambda _needed: room)


def _member_id(db, project_id) -> str:
  member = db.query(models.ProjectMember).filter_by(project_id=project_id).one()
  db.rollback()
  return member.id


def _counted(project_id) -> dict:
  from app.config import get_settings
  path = Path(get_settings().data_dir) / "project-knowledge" / project_id / "member-bytes.json"
  return json.loads(path.read_text()) if path.exists() else {}


def test_a_member_is_refused_past_the_limit_of_what_members_added(client, auth, db, monkeypatch):
  project_id, mo, root = _shared_file(client, auth, db, "x" * 400 + "\n")
  _disk_room(monkeypatch, True)
  monkeypatch.setattr(project_member_storage, "MEMBER_PROJECT_MAX_BYTES", 300)
  _save(client, mo, project_id, "a.txt", "y" * 200, None)
  refused = client.put(
    f"/api/projects/{project_id}/file?path=big.txt", headers=mo,
    json={"content": "y" * 200, "expected_revision": None},
  )
  assert refused.status_code == 413
  assert refused.json()["detail"]["code"] == "project_storage_limit"
  assert "Collaborators have added" in refused.json()["detail"]["message"]
  assert not (root / "big.txt").exists()
  assert not [row for row in _rows(db, project_id) if row.path == "big.txt"]
  # A changeset is refused whole.
  changeset = client.post(f"/api/projects/{project_id}/changeset", headers=mo, json={
    "txn_id": "txn-limit-1", "changes": [{"path": "big.txt", "content": "eXl5" * 70}],
  })
  assert changeset.status_code == 413
  assert not (root / "big.txt").exists()
  # Within the limit, and anything that frees room, still lands.
  _save(client, mo, project_id, "small.txt", "y" * 100, None)
  _save(client, mo, project_id, "a.txt", "y" * 50, _rev("y" * 200))
  # The owner is not held to it.
  _save(client, auth, project_id, "big.txt", "y" * 2000, None)
  assert (root / "big.txt").read_text() == "y" * 2000


def test_the_owners_own_files_never_count_against_members(client, auth, db, monkeypatch):
  project_id, mo, root = _shared_file(client, auth, db, "x" * 5000 + "\n")
  _disk_room(monkeypatch, True)
  monkeypatch.setattr(project_member_storage, "MEMBER_PROJECT_MAX_BYTES", 300)
  # Her project is far past the limit, and her agents' writes do not count either.
  pm.apply_changes(
    project_id=project_id, root=root, actor_key="agent:helper", display_name="Agent",
    changes=[pm.Change(path="data.bin", content=b"z" * 5000, base_revision=None)],
  )
  # A member's edit of her file counts only what it adds.
  _save(client, mo, project_id, "notes.txt", "x" * 5000 + "\n" + "m" * 100, _rev("x" * 5000 + "\n"))
  _save(client, mo, project_id, "mine.txt", "y" * 150, None)
  assert sum(_counted(project_id).values()) == 250
  refused = client.put(
    f"/api/projects/{project_id}/file?path=more.txt", headers=mo,
    json={"content": "y" * 100, "expected_revision": None},
  )
  assert refused.status_code == 413
  # Shrinking her file takes members' additions off first.
  _save(client, mo, project_id, "notes.txt", "x" * 10, _rev("x" * 5000 + "\n" + "m" * 100))
  _save(client, mo, project_id, "more.txt", "y" * 100, None)


def test_what_members_added_is_stored_and_given_back_when_files_go(client, auth, db, monkeypatch):
  project_id, mo, root = _shared_file(client, auth, db, "one\n")
  _disk_room(monkeypatch, True)
  monkeypatch.setattr(project_member_storage, "MEMBER_PROJECT_MAX_BYTES", 300)
  _save(client, mo, project_id, "a.txt", "y" * 200, None)
  # Kept on disk, not in memory, so a restart keeps it.
  assert _counted(project_id) == {"a.txt": 200}
  # A move takes the count along.
  moved = client.post(f"/api/projects/{project_id}/move", headers=mo, json={"from_path": "a.txt", "to_path": "d/a.txt"})
  assert moved.status_code == 200, moved.text
  assert _counted(project_id) == {"d/a.txt": 200}
  assert client.put(
    f"/api/projects/{project_id}/file?path=b.txt", headers=mo,
    json={"content": "y" * 200, "expected_revision": None},
  ).status_code == 413
  # The member's removal gives the room back.
  assert client.delete(f"/api/projects/{project_id}/file?path=d/a.txt", headers=mo).status_code == 200
  assert _counted(project_id) == {}
  _save(client, mo, project_id, "b.txt", "y" * 200, None)
  # So does the owner's, by any route (here her agent, straight in the folder).
  (root / "b.txt").unlink()
  _save(client, mo, project_id, "c.txt", "y" * 200, None)
  assert _counted(project_id) == {"c.txt": 200}


def test_a_project_already_over_the_limit_still_takes_a_members_removal(client, auth, db, monkeypatch):
  project_id, mo, root = _shared_file(client, auth, db, "one\n")
  _disk_room(monkeypatch, True)
  _save(client, mo, project_id, "a.txt", "y" * 400, None)
  _save(client, mo, project_id, "b.txt", "y" * 400, None)
  monkeypatch.setattr(project_member_storage, "MEMBER_PROJECT_MAX_BYTES", 10)
  _save(client, mo, project_id, "a.txt", "z" * 400, _rev("y" * 400))
  removed = client.delete(f"/api/projects/{project_id}/file?path=b.txt", headers=mo)
  assert removed.status_code == 200, removed.text
  assert not (root / "b.txt").exists()


def test_members_keep_a_fixed_reserve_free_not_the_volumes_constrained_line(monkeypatch):
  from types import SimpleNamespace

  def disk(free):
    return lambda _path: SimpleNamespace(free=free)

  mib = 1024 * 1024
  assert project_member_storage.MEMBER_DISK_RESERVE_BYTES == 256 * mib
  assert project_member_storage.has_room_for(10 * mib, disk_usage=disk(266 * mib))
  assert not project_member_storage.has_room_for(10 * mib + 1, disk_usage=disk(266 * mib))
  # An 8.8 GB volume with 600 MB free is below its constrained line (a tenth),
  # yet members may still add to it.
  assert project_member_storage.has_room_for(100 * mib, disk_usage=disk(600 * mib))

  def unreadable(_path):
    raise OSError("statvfs failed")

  assert project_member_storage.has_room_for(10 * mib, disk_usage=unreadable)


def test_while_the_disk_is_low_a_member_write_is_refused_and_the_owners_lands(client, auth, db, monkeypatch):
  project_id, mo, root = _shared_file(client, auth, db, "one\n")
  _disk_room(monkeypatch, False)
  refused = client.put(
    f"/api/projects/{project_id}/file?path=notes.txt", headers=mo,
    json={"content": "two\n", "expected_revision": _rev("one\n")},
  )
  assert refused.status_code == 413
  assert refused.json()["detail"]["code"] == "storage_low"
  assert (root / "notes.txt").read_text() == "one\n"
  # Handing over a version is refused too: it is kept on the same disk.
  version = client.put(f"/api/projects/{project_id}/versions/{_rev('orphan')}", headers=mo, content=b"orphan")
  assert version.status_code == 413
  assert project_versions.read(project_id, _rev("orphan")) is None
  assert client.delete(f"/api/projects/{project_id}/file?path=notes.txt", headers=mo).status_code == 200
  _save(client, auth, project_id, "notes.txt", "owner's\n", None)


def test_a_members_typing_refused_for_room_stays_in_the_session(client, auth, db, monkeypatch):
  from app import text_sessions
  project_id, _mo, root = _shared_file(client, auth, db, "one\n")
  member = db.query(models.ProjectMember).filter_by(project_id=project_id).one()
  db.rollback()
  session = text_sessions.Session(
    project_id=project_id, root=root, path="notes.txt", text="one\ntwo\n", version=1,
    checkpoint_revision=_rev("one\n"), checkpoint_version=0, log_from=0,
    authors={f"member:{member.id}": ["Mo", 1]},
  )
  _disk_room(monkeypatch, False)
  asyncio.run(text_sessions._write_checkpoint(session))
  assert (root / "notes.txt").read_text() == "one\n"
  assert session.checkpoint_revision == _rev("one\n")
  assert session.held["code"] == "storage_low"
  assert session.authors  # still pending


def test_a_full_disk_answers_with_a_clear_error_and_puts_the_file_back(client, auth, db, monkeypatch):
  project_id, mo, root = _shared_file(client, auth, db, "one\n")
  _disk_room(monkeypatch, True)

  def full(*_args, **_kwargs):
    raise OSError(errno.ENOSPC, "No space left on device")

  monkeypatch.setattr(project_writes, "_record", full)
  for headers in (auth, mo):
    refused = client.put(
      f"/api/projects/{project_id}/file?path=notes.txt", headers=headers,
      json={"content": "two\n", "expected_revision": _rev("one\n")},
    )
    assert refused.status_code == 507
    assert refused.json()["detail"]["code"] == "disk_full"
    assert "out of disk space" in refused.json()["detail"]["message"]
  assert (root / "notes.txt").read_text() == "one\n"


def test_a_full_database_answers_as_a_full_disk_and_promises_nothing_it_cannot_confirm(client, auth, db, monkeypatch):
  """SQLite refusing the change row (``SQLITE_FULL``) is a full disk too. The
  answer does not claim nothing was saved: putting the file back can itself
  fail for room."""
  import sqlite3
  from sqlalchemy.exc import OperationalError
  project_id, mo, root = _shared_file(client, auth, db, "one\n")
  _disk_room(monkeypatch, True)

  def database_full(*_args, **_kwargs):
    error = sqlite3.OperationalError("database or disk is full")
    error.sqlite_errorcode = sqlite3.SQLITE_FULL
    raise OperationalError("INSERT INTO project_changes", {}, error)

  def no_room_to_put_back(*_args, **_kwargs):
    raise OSError(errno.ENOSPC, "No space left on device")

  monkeypatch.setattr(project_writes, "_record", database_full)
  refused = client.put(
    f"/api/projects/{project_id}/file?path=notes.txt", headers=mo,
    json={"content": "two\n", "expected_revision": _rev("one\n")},
  )
  assert refused.status_code == 507, refused.text
  assert refused.json()["detail"]["code"] == "disk_full"
  assert "nothing was saved" not in refused.json()["detail"]["message"]
  assert (root / "notes.txt").read_text() == "one\n"
  # Put back cannot allocate either: still the same honest answer, not a 500.
  monkeypatch.setattr(project_writes.storage_io, "atomic_write", no_room_to_put_back)
  monkeypatch.setattr(project_writes, "_expose", lambda write, target, source: target.write_bytes(write.content))
  refused = client.put(
    f"/api/projects/{project_id}/file?path=notes.txt", headers=mo,
    json={"content": "two\n", "expected_revision": _rev("one\n")},
  )
  assert refused.status_code == 507, refused.text
  assert "could not be saved" in refused.json()["detail"]["message"]


def test_a_changeset_cannot_wipe_what_members_added_by_rewriting_a_file_within_it(client, auth, db, monkeypatch):
  import base64
  project_id, mo, root = _shared_file(client, auth, db, "one\n")
  _disk_room(monkeypatch, True)
  _save(client, mo, project_id, "a.txt", "y" * 200, None)
  # Removed (or shrunk) and written again in one changeset: the file holds
  # as much as before, and so does the count.
  for txn, first in (("txn-rewrite-1", None), ("txn-rewrite-2", base64.b64encode(b"y").decode())):
    current = (root / "a.txt").read_text()
    landed = client.post(f"/api/projects/{project_id}/changeset", headers=mo, json={"txn_id": txn, "changes": [
      {"path": "a.txt", "content": first, "base_revision": _rev(current)},
      {"path": "a.txt", "content": base64.b64encode(txn.encode() * 20).decode(), "base_revision": _rev(current)},
    ]})
    assert landed.status_code == 200, landed.text
    assert _counted(project_id) == {"a.txt": (root / "a.txt").stat().st_size}


def test_a_members_edit_brought_back_after_a_clash_is_counted(client, auth, db, monkeypatch):
  from app import edit_clashes
  base = "one\ntwo\nthree\n"
  project_id, mo, root = _shared_file(client, auth, db, base)
  _disk_room(monkeypatch, True)
  monkeypatch.setattr(project_member_storage, "MEMBER_PROJECT_MAX_BYTES", 150)
  mine = "one\n" + "m" * 100 + "\nthree\n"
  _save(client, mo, project_id, "notes.txt", mine, _rev(base))
  # The owner's agent writes the same line from the older version: its edit
  # lands as the newer one of a clash, and the member's bytes go with it.
  _apply(db, project_id, pm.Change(path="notes.txt", content=b"one\nTWO\nthree\n", base_revision=_rev(base)),
         actor="agent:helper", name="Agent")
  assert sum(_counted(project_id).values()) <= len("one\nTWO\nthree\n")
  _save(client, mo, project_id, "b.txt", "y" * 100, None)
  [clash] = db.query(models.ProjectEditClash).filter_by(project_id=project_id).all()
  clash.state = edit_clashes.REPLACED
  db.commit()
  # Bringing the member's edit back adds its 100 bytes again: past the limit.
  refused = client.post(f"/api/projects/{project_id}/clashes/{clash.id}", headers=mo, json={"action": "restore"})
  assert refused.status_code == 413, refused.text
  assert refused.json()["detail"]["code"] == "project_storage_limit"
  assert (root / "notes.txt").read_text() == "one\nTWO\nthree\n"
  assert client.delete(f"/api/projects/{project_id}/file?path=b.txt", headers=mo).status_code == 200
  restored = client.post(f"/api/projects/{project_id}/clashes/{clash.id}", headers=mo, json={"action": "restore"})
  assert restored.status_code == 200, restored.text
  assert (root / "notes.txt").read_text() == mine
  assert sum(_counted(project_id).values()) >= 100


def test_a_failed_change_leaves_every_members_count_as_it_was(client, auth, db, monkeypatch):
  """The count moves with the change: what a change adds is charged before
  it lands and what it frees only once it has, so a removal, growth or move
  that fails gives no member's bytes away."""
  project_id, mo, root = _shared_file(client, auth, db, "one\n")
  _disk_room(monkeypatch, True)
  _save(client, mo, project_id, "a.txt", "y" * 200, None)
  assert _counted(project_id) == {"a.txt": 200}

  def fail(*_args, **_kwargs):
    raise RuntimeError("recording failed")

  monkeypatch.setattr(project_writes, "_record", fail)
  stores = []
  real_store = project_member_storage._store
  monkeypatch.setattr(project_member_storage, "_store", lambda *args: (stores.append(args[1]), real_store(*args)))
  with pytest.raises(RuntimeError):
    _apply(db, project_id, pm.Change(path="a.txt", content=None, base_revision=_rev("y" * 200)),
           actor=f"member:{_member_id(db, project_id)}", name="Mo")
  # A removal stores nothing before it lands.
  assert stores == []
  assert (root / "a.txt").exists() and _counted(project_id) == {"a.txt": 200}
  with pytest.raises(RuntimeError):
    _apply(db, project_id, pm.Change(path="a.txt", content=b"y" * 300, base_revision=_rev("y" * 200)),
           actor=f"member:{_member_id(db, project_id)}", name="Mo")
  assert _counted(project_id) == {"a.txt": 200}
  monkeypatch.undo()
  _disk_room(monkeypatch, True)
  # A move whose record fails after the file moved: the count is where the file is.
  from app.routes import projects as project_routes
  monkeypatch.setattr(project_routes, "_record_project_change", fail)
  with pytest.raises(RuntimeError):
    client.post(f"/api/projects/{project_id}/move", headers=mo, json={"from_path": "a.txt", "to_path": "b.txt"})
  assert (root / "b.txt").exists()
  assert project_member_storage._as_files_stand(root, project_member_storage._stored(project_id)) == {"b.txt": 200}


def test_member_writes_landing_together_share_one_free_space_budget(client, auth, db, monkeypatch):
  """Admission holds what a write puts on the volume (the file and its kept
  versions) until it has landed, across every project: two writes cannot
  each pass on the same free space."""
  project_id, mo, root = _shared_file(client, auth, db, "one\n")
  block = storage_io.BLOCK_BYTES
  # Room for one block each of a new file, its kept version, the count and
  # the store folder that version may need.
  free_above_reserve = 4 * block
  monkeypatch.setattr(project_member_storage, "has_room_for", lambda needed: needed <= free_above_reserve)
  assert client.put(
    f"/api/projects/{project_id}/file?path=new.txt", headers=mo,
    json={"content": "y" * (2 * block + 1), "expected_revision": None},
  ).status_code == 413
  _save(client, mo, project_id, "new.txt", "y" * (block - 100), None)
  with project_member_storage.reserved("member:other", 600):
    with pytest.raises(project_member_storage.StorageRefused):
      with project_member_storage.reserved("member:another", free_above_reserve - 500):
        pass
    with project_member_storage.reserved("owner", 10_000_000):
      pass  # the owner is not held to it
  with project_member_storage.reserved("member:another", free_above_reserve - 500):
    pass
  assert project_member_storage._reserved == 0


def test_admission_holds_every_byte_landing_puts_on_the_volume(client, auth, db, monkeypatch):
  """What a member's write is admitted for covers the file, its version
  compressed (which can be larger than the file), the version it replaces
  unless already kept, and the count itself. A removal of a kept file needs
  no room, so members can still make some on a full disk."""
  import zlib
  project_id, mo, root = _shared_file(client, auth, db, "one\n")
  asked: list[int] = []
  monkeypatch.setattr(project_member_storage, "has_room_for", lambda needed: (asked.append(needed), True)[1])
  noise = os.urandom(20_000)
  assert project_versions.kept_bytes_at_most(len(noise)) >= len(zlib.compress(noise, 6))
  _save(client, mo, project_id, "a.txt", "y" * 20_000, None)
  counts = len(json.dumps({"a.txt": 20_000}))
  assert asked[-1] >= 2 * 20_000 + counts
  # The owner's file written straight into the folder was never kept: removing
  # it keeps it first, and that is held too.
  (root / "direct.txt").write_bytes(b"d" * 30_000)
  asked.clear()
  assert client.delete(f"/api/projects/{project_id}/file?path=direct.txt", headers=mo).status_code == 200
  assert asked and asked[-1] >= 30_000
  # A file saved through the write path is kept already: its removal asks for nothing.
  asked.clear()
  assert client.delete(f"/api/projects/{project_id}/file?path=a.txt", headers=mo).status_code == 200
  assert asked == []


def _on_volume(project_id: str, root: Path) -> dict[Path, int]:
  """What each of the project's files, kept versions and folders takes on the volume."""
  taken: dict[Path, int] = {}
  for top in (root, project_versions._project_dir(project_id)):
    for folder, folders, files in os.walk(top):
      taken.update({Path(folder) / name: storage_io.BLOCK_BYTES for name in folders})
      taken.update({Path(folder) / name: storage_io.on_volume(os.lstat(Path(folder) / name).st_size) for name in files})
  return taken


def _added(before: dict[Path, int], after: dict[Path, int]) -> int:
  """What landing added to the volume before freeing anything: every new
  or grown file and folder."""
  return sum(size for path, size in after.items() if size > before.get(path, 0))


def test_admission_reserves_what_the_landing_plan_puts_on_the_volume(client, auth, db, monkeypatch):
  """Admission reserves the write path's own plan, not an estimate beside
  it: every version landing keeps (an empty file's too), each file in whole
  and each folder it makes. What a member's changeset was admitted for is
  never less than what landing it adds to the volume."""
  project_id, mo, root = _shared_file(client, auth, db, "one\n")
  asked: list[int] = []
  monkeypatch.setattr(project_member_storage, "has_room_for", lambda needed: (asked.append(needed), True)[1])
  member = f"member:{_member_id(db, project_id)}"
  # Written straight into the folder, so never kept: landing keeps both.
  (root / "empty.txt").write_bytes(b"")
  (root / "direct.txt").write_bytes(os.urandom(6000))
  cases = [
    [pm.Change(path="empty.txt", content=b"filled", base_revision=_rev(""))],
    [pm.Change(path="direct.txt", content=None, base_revision=project_versions.revision_of((root / "direct.txt").read_bytes()))],
    [pm.Change(path="a/b/c/new.txt", content=os.urandom(5000), base_revision=None),
     pm.Change(path="a/b/other.txt", content=b"", base_revision=None)],
  ]
  for changes in cases:
    before = _on_volume(project_id, root)
    asked.clear()
    _apply(db, project_id, *changes, actor=member, name="Mo")
    added = _added(before, _on_volume(project_id, root))
    assert added > 0 and asked and asked[-1] >= added, changes
  # The empty file's version is part of the plan.
  assert project_versions.read(project_id, _rev("")) == b""


def test_a_change_whose_put_back_fails_keeps_the_charge_for_what_the_file_holds(client, auth, db, monkeypatch):
  """When a failed change cannot put a file back, the file keeps what the
  member wrote, and so does the count: it is never given back for bytes
  still on disk."""
  project_id, mo, root = _shared_file(client, auth, db, "one\n")
  _disk_room(monkeypatch, True)
  _save(client, mo, project_id, "a.txt", "y" * 200, None)

  def fail(*_args, **_kwargs):
    raise OSError(errno.ENOSPC, "No space left on device")

  monkeypatch.setattr(project_writes, "_record", fail)
  monkeypatch.setattr(project_writes.project_versions, "read", lambda *_args: None)  # nothing to put back
  member = f"member:{_member_id(db, project_id)}"
  with pytest.raises(OSError):
    _apply(db, project_id, pm.Change(path="a.txt", content=b"y" * 300, base_revision=_rev("y" * 200)),
           pm.Change(path="new.txt", content=b"n" * 50, base_revision=None), actor=member, name="Mo")
  assert (root / "a.txt").stat().st_size == 300
  # The new file was removed again: only the file left changed keeps its charge.
  assert not (root / "new.txt").exists()
  assert _counted(project_id) == {"a.txt": 300}


def test_a_move_into_a_path_whose_old_count_was_left_behind_keeps_the_moved_files_count(client, auth, db, monkeypatch):
  """A count left for a file removed outside the write path cannot take the
  place of the file moved there: counts are read as the files stand first."""
  project_id, mo, root = _shared_file(client, auth, db, "one\n")
  _disk_room(monkeypatch, True)
  _save(client, mo, project_id, "a.txt", "y" * 100, None)
  _save(client, mo, project_id, "b.txt", "z", None)
  (root / "b.txt").unlink()  # straight from the folder: its count stays stored
  assert _counted(project_id) == {"a.txt": 100, "b.txt": 1}
  moved = client.post(f"/api/projects/{project_id}/move", headers=mo, json={"from_path": "a.txt", "to_path": "b.txt"})
  assert moved.status_code == 200, moved.text
  assert _counted(project_id) == {"b.txt": 100}
  # A folder moved onto a path that once held counted files, too.
  _save(client, mo, project_id, "d/x.txt", "y" * 100, None)
  _save(client, mo, project_id, "e/x.txt", "z", None)
  (root / "e" / "x.txt").unlink()
  (root / "e").rmdir()
  moved = client.post(f"/api/projects/{project_id}/move", headers=mo, json={"from_path": "d", "to_path": "e"})
  assert moved.status_code == 200, moved.text
  assert _counted(project_id) == {"b.txt": 100, "e/x.txt": 100}


def test_a_move_the_full_disk_refuses_says_so(client, auth, db, monkeypatch):
  project_id, _mo, root = _shared_file(client, auth, db, "one\n")
  real_replace = os.replace

  def full(source, dest):
    if Path(source).name == "notes.txt":
      raise OSError(errno.ENOSPC, "No space left on device")
    return real_replace(source, dest)

  monkeypatch.setattr(os, "replace", full)
  refused = client.post(f"/api/projects/{project_id}/move", headers=auth, json={"from_path": "notes.txt", "to_path": "b.txt"})
  assert refused.status_code == 507, refused.text
  assert refused.json()["detail"]["code"] == "disk_full"
  assert (root / "notes.txt").exists()



def test_removing_a_folder_gives_back_what_members_added_in_it(client, auth, db, monkeypatch):
  """A folder removed whole retires the counts of the files in it, so a
  file the owner later puts at one of those paths starts uncounted."""
  project_id, mo, root = _shared_file(client, auth, db, "one\n")
  _disk_room(monkeypatch, True)
  _save(client, mo, project_id, "d/x.txt", "y" * 100, None)
  _save(client, mo, project_id, "keep.txt", "z" * 10, None)
  assert client.delete(f"/api/projects/{project_id}/file?path=d", headers=auth).status_code == 200
  assert _counted(project_id) == {"keep.txt": 10}
  (root / "d").mkdir()
  (root / "d" / "x.txt").write_text("the owner's own file\n")
  assert project_member_storage._as_files_stand(root, project_member_storage._stored(project_id)) == {"keep.txt": 10}
