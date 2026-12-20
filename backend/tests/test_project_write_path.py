"""The project write path: one gate every file write goes through.

What these hold the gate to: no version Möbius has acknowledged becomes
unrecoverable because of a later write, a failed write, a folder delete or
the store's own cleanup; a browser save stays the strict compare-and-set it
always was; and two edits made from the same version combine line by line
when they touch different lines, with the newer one landing (and both kept)
when they do not.
"""

from __future__ import annotations

import hashlib
import os
import time
from pathlib import Path
from urllib.parse import urlsplit

import pytest

from app import models, project_mutations as pm, project_versions, project_writes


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


# -- files too large for a version: kept whole as a backup -----------------------

def _large_file(db, project_id, monkeypatch, mode=0o644):
  monkeypatch.setattr(project_versions, "MAX_VERSION_BYTES", 64)
  big = b"row,value\n" * 20
  target = _root(db, project_id) / "data" / "big.csv"
  target.parent.mkdir(exist_ok=True)
  target.write_bytes(big)
  os.chmod(target, mode)
  return target, big, hashlib.sha256(big).hexdigest()


def _original(db, project_id, path, *, nth=-1):
  """The large original a change row of ``path`` names (the latest by default)."""
  row = [row for row in _rows(db, project_id) if row.path == path][nth]
  return project_versions.original_for(project_id, txn_id=row.txn_id, path=row.path, revision=row.base_revision)


def _originals_kept(project_id):
  folder = project_versions._originals(project_id)
  return sorted(folder.iterdir()) if folder.is_dir() else []


def _on_another_volume(monkeypatch, free_bytes):
  from app import resource_pressure

  def other_volume(*_args, **_kwargs):
    raise OSError(18, "Invalid cross-device link")

  monkeypatch.setattr(os, "link", other_volume)
  monkeypatch.setattr(resource_pressure, "disk_status", lambda _data_dir: {
    "facts": {"free_bytes": free_bytes}, "pressure": {"state": "normal", "constrained_below_bytes": 100},
  })


def test_an_owner_upload_over_a_large_file_lands_and_keeps_the_original_to_restore(client, auth, db, monkeypatch):
  project_id = _project(client, auth)
  target, big, big_revision = _large_file(db, project_id, monkeypatch, mode=0o755)
  response = client.put(
    f"/api/projects/{project_id}/file-bytes?path=data/big.csv&force=true", headers=auth, content=b"small\n",
  )
  assert response.status_code == 200, response.text
  assert target.read_bytes() == b"small\n"
  [*_, last] = _rows(db, project_id)
  assert (last.kind, last.path, last.base_revision) == ("file_saved", "data/big.csv", big_revision)
  original = _original(db, project_id, "data/big.csv")
  assert original.read_bytes() == big and original.stat().st_mode & 0o777 == 0o755
  project_versions.restore_original(project_id, original, target)
  assert target.read_bytes() == big and target.stat().st_mode & 0o777 == 0o755
  assert target.stat().st_nlink == 1  # the original itself, linked to nothing else


def test_deleting_a_large_file_keeps_its_original_even_when_it_must_be_copied(client, auth, db, monkeypatch):
  project_id = _project(client, auth)
  target, big, big_revision = _large_file(db, project_id, monkeypatch)
  _on_another_volume(monkeypatch, free_bytes=10**9)
  response = client.delete(f"/api/projects/{project_id}/file?path=data/big.csv", headers=auth)
  assert response.status_code == 200, response.text
  assert not target.exists()
  assert _original(db, project_id, "data/big.csv").read_bytes() == big


def test_a_large_file_is_never_replaced_or_removed_without_room_for_its_backup(client, auth, db, monkeypatch):
  project_id = _project(client, auth)
  target, big, big_revision = _large_file(db, project_id, monkeypatch)
  _on_another_volume(monkeypatch, free_bytes=150)
  saved = client.put(
    f"/api/projects/{project_id}/file-bytes?path=data/big.csv&force=true", headers=auth, content=b"small\n",
  )
  removed = client.delete(f"/api/projects/{project_id}/file?path=data/big.csv", headers=auth)
  for response in (saved, removed):
    assert response.status_code == 409, response.text
    assert response.json()["detail"]["code"] == "no_room_for_backup"
  assert target.read_bytes() == big
  assert _originals_kept(project_id) == []
  assert not [row for row in _rows(db, project_id) if row.path == "data/big.csv"]


def test_a_failed_changeset_puts_a_replaced_large_file_back_exactly(client, auth, db, monkeypatch):
  project_id = _project(client, auth)
  target, big, big_revision = _large_file(db, project_id, monkeypatch)
  inode = target.stat().st_ino

  def unavailable(*_args, **_kwargs):
    raise RuntimeError("database unavailable")

  monkeypatch.setattr(project_writes, "_record", unavailable)
  with pytest.raises(RuntimeError):
    _apply(db, project_id, pm.Change(path="data/big.csv", content=b"small\n", base_revision=big_revision))
  assert target.read_bytes() == big and target.stat().st_ino == inode
  assert target.stat().st_nlink == 1 and _originals_kept(project_id) == []


def test_two_large_files_with_the_same_bytes_are_each_put_back_as_they_were(client, auth, db, monkeypatch):
  # Each keeps its own original: its own mode, and no link to the other or
  # to a backup, so editing one later leaves the other alone.
  project_id = _project(client, auth)
  first, big, big_revision = _large_file(db, project_id, monkeypatch, mode=0o755)
  second = first.with_name("copy.csv")
  second.write_bytes(big)
  os.chmod(second, 0o644)
  inodes = (first.stat().st_ino, second.stat().st_ino)

  def unavailable(*_args, **_kwargs):
    raise RuntimeError("database unavailable")

  monkeypatch.setattr(project_writes, "_record", unavailable)
  with pytest.raises(RuntimeError):
    _apply(db, project_id,
           pm.Change(path="data/big.csv", content=b"small\n", base_revision=big_revision),
           pm.Change(path="data/copy.csv", content=None, base_revision=big_revision))
  assert (first.stat().st_ino, second.stat().st_ino) == inodes
  assert [path.stat().st_mode & 0o777 for path in (first, second)] == [0o755, 0o644]
  assert first.stat().st_nlink == 1 and second.stat().st_nlink == 1
  with first.open("ab") as handle:
    handle.write(b"appended\n")
  assert second.read_bytes() == big


def test_each_change_names_its_own_large_original_among_files_with_the_same_bytes(client, auth, db, monkeypatch):
  # Two files with the same bytes but their own modes, each replaced by its
  # own change: each change row leads back to its own file's original.
  project_id = _project(client, auth)
  first, big, big_revision = _large_file(db, project_id, monkeypatch, mode=0o755)
  second = first.with_name("copy.csv")
  second.write_bytes(big)
  os.chmod(second, 0o644)
  _apply(db, project_id, pm.Change(path="data/big.csv", content=b"small\n", base_revision=big_revision))
  _apply(db, project_id, pm.Change(path="data/copy.csv", content=b"small too\n", base_revision=big_revision))
  originals = [_original(db, project_id, path) for path in ("data/big.csv", "data/copy.csv")]
  assert [original.stat().st_mode & 0o777 for original in originals] == [0o755, 0o644]
  assert all(original.read_bytes() == big for original in originals)
  project_versions.restore_original(project_id, originals[0], first)
  assert first.read_bytes() == big and first.stat().st_mode & 0o777 == 0o755


def test_no_room_for_one_large_backup_leaves_that_change_out_and_lands_the_rest(client, auth, db, monkeypatch):
  # Each backup decides at the moment it takes the space: the first copy
  # can use the room the second needed.
  project_id = _project(client, auth)
  first, big, big_revision = _large_file(db, project_id, monkeypatch)
  second = first.with_name("other.csv")
  second.write_bytes(big)
  _on_another_volume(monkeypatch, free_bytes=10**9)
  room = iter([True, False])
  monkeypatch.setattr(project_versions, "_room_to_copy", lambda _size: next(room))
  _txn, outcomes = _apply(
    db, project_id,
    pm.Change(path="data/big.csv", content=b"small\n", base_revision=big_revision),
    pm.Change(path="data/other.csv", content=b"small too\n", base_revision=big_revision),
    pm.Change(path="notes.txt", content=b"unrelated\n", base_revision=None),
  )
  assert [(o.path, o.result) for o in outcomes] == [
    ("data/big.csv", pm.APPLIED), ("data/other.csv", pm.NO_ROOM), ("notes.txt", pm.APPLIED)]
  assert first.read_bytes() == b"small\n" and second.read_bytes() == big
  assert (_root(db, project_id) / "notes.txt").read_bytes() == b"unrelated\n"
  assert _original(db, project_id, "data/big.csv").read_bytes() == big and len(_originals_kept(project_id)) == 1
  assert [row.path for row in _rows(db, project_id)][-2:] == ["data/big.csv", "notes.txt"]


def test_large_originals_are_swept_after_the_grace_even_when_a_change_names_them(client, auth, db, monkeypatch):
  project_id = _project(client, auth)
  target, _big, old_revision = _large_file(db, project_id, monkeypatch)
  _apply(db, project_id, pm.Change(path="data/big.csv", content=b"small\n", base_revision=old_revision))
  target.write_bytes(b"fresh,value\n" * 20)
  fresh_revision = hashlib.sha256(target.read_bytes()).hexdigest()
  _apply(db, project_id, pm.Change(path="data/big.csv", content=b"small again\n", base_revision=fresh_revision))
  long_ago = time.time() - project_versions.UNREFERENCED_GRACE_S - 60
  os.utime(_original(db, project_id, "data/big.csv", nth=-2).parent, (long_ago, long_ago))
  project_versions.sweep()
  assert _original(db, project_id, "data/big.csv", nth=-2) is None
  assert _original(db, project_id, "data/big.csv").read_bytes() == b"fresh,value\n" * 20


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


@pytest.mark.parametrize("grown", [b"old plus", b"old and still growing"])
def test_a_growing_file_is_kept_only_up_to_the_limit(tmp_path, monkeypatch, grown):
  import io
  monkeypatch.setattr(project_versions, "_store_root", lambda: tmp_path / "versions")
  target = tmp_path / "growing.txt"
  target.write_bytes(b"old")
  monkeypatch.setattr(project_versions, "MAX_VERSION_BYTES", 8)
  reads = []

  class Reader(io.BytesIO):
    def read(self, size=-1):
      reads.append(size)
      return super().read(size)

  original = Path.open

  def opened(path, *args, **kwargs):
    if path == target:
      return Reader(grown)
    return original(path, *args, **kwargs)

  monkeypatch.setattr(Path, "open", opened)
  revision = project_versions.keep_file("growing", target)
  assert revision == hashlib.sha256(grown).hexdigest()
  assert reads and all(0 < size <= 128 * 1024 for size in reads)
  expected = grown if len(grown) <= project_versions.MAX_VERSION_BYTES else None
  assert project_versions.read("growing", revision) == expected


def test_a_file_exactly_at_the_version_limit_is_kept(tmp_path, monkeypatch):
  monkeypatch.setattr(project_versions, "MAX_VERSION_BYTES", 4)
  monkeypatch.setattr(project_versions, "_store_root", lambda: tmp_path / "versions")
  target = tmp_path / "exact.txt"
  target.write_bytes(b"fits")
  revision = project_versions.keep_file("exact", target)
  assert project_versions.read("exact", revision) == b"fits"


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


@pytest.mark.parametrize("failure", ["stat", "remove"])
def test_failed_project_cleanup_is_not_counted_and_does_not_stop_the_sweep(
  client, tmp_path, monkeypatch, failure,
):
  import shutil
  monkeypatch.setattr(project_versions, "_store_root", lambda: tmp_path / "versions")
  first = project_versions._project_dir("first")
  revision = project_versions.keep("first", b"one")
  project_versions.keep("second", b"two")
  unreadable = project_versions._blob_path("first", revision)
  original_stat, original_remove = Path.stat, shutil.rmtree

  def stat(path, **kwargs):
    if path == unreadable:
      raise OSError("read failed")
    return original_stat(path, **kwargs)

  def remove(path, **kwargs):
    if path == first:
      if kwargs.get("ignore_errors"):
        return
      raise OSError("remove failed")
    return original_remove(path, **kwargs)

  if failure == "stat":
    monkeypatch.setattr(Path, "stat", stat)
  else:
    monkeypatch.setattr(shutil, "rmtree", remove)
  now = time.time() + project_versions.UNREFERENCED_GRACE_S + 60
  result = project_versions.sweep(now=now)
  assert result.removed_projects == 1
  assert first.exists()
  assert not project_versions._project_dir("second").exists()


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
