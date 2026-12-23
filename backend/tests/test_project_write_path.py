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

@pytest.mark.parametrize(("other", "blocked"), [
  ({"from_path": "b.txt", "path": "new.txt"}, "new.txt"),
  ({"from_path": "a.txt", "path": "another.txt"}, "a.txt"),
  ({"path": "new.txt"}, "new.txt"),
  ({"path": "a.txt"}, "a.txt"),
])
def test_one_batch_cannot_reuse_either_name_of_a_move(client, auth, db, other, blocked):
  project_id = _project(client, auth)
  root = _root(db, project_id)
  _save(client, auth, project_id, "a.txt", "a", None)
  _save(client, auth, project_id, "b.txt", "b", None)
  before = len(_rows(db, project_id))
  response = client.post(f"/api/projects/{project_id}/changeset", headers=auth, json={
    "txn_id": "move-overlap",
    "changes": [
      {"path": "extra.txt", "content": "ZQ=="},
      {"from_path": "a.txt", "path": "new.txt", "content": "YQ==", "base_revision": _rev("a")},
      {**other, "content": "Yg=="},
    ],
  })
  assert response.status_code == 409, response.text
  assert response.json()["detail"]["code"] == "path_reused"
  assert response.json()["detail"]["path"] == blocked
  assert "more than one change" in response.json()["detail"]["message"]
  assert len(_rows(db, project_id)) == before
  assert (root / "a.txt").read_bytes() == b"a"
  assert (root / "b.txt").read_bytes() == b"b"
  assert not any((root / p).exists() for p in ("extra.txt", "new.txt", "another.txt"))


@pytest.mark.parametrize("changes", [
  [{"path": "new/child.txt", "content": "Yw=="},
   {"from_path": "a.txt", "path": "new", "content": "YQ==", "base_revision": _rev("a")}],
  [{"from_path": "a.txt", "path": "new", "content": "YQ==", "base_revision": _rev("a")},
   {"path": "new/child.txt", "content": "Yw=="}],
  [{"path": "new/child.txt", "content": "Yw=="}, {"path": "new", "content": "Yg=="}],
])
def test_one_batch_cannot_write_a_file_where_another_change_puts_a_folder(client, auth, db, changes):
  project_id = _project(client, auth)
  root = _root(db, project_id)
  _save(client, auth, project_id, "a.txt", "a", None)
  before = len(_rows(db, project_id))
  response = client.post(f"/api/projects/{project_id}/changeset", headers=auth, json={
    "txn_id": "file-and-folder", "changes": changes,
  })
  assert response.status_code == 409, response.text
  assert response.json()["detail"]["code"] == "path_reused"
  assert response.json()["detail"]["path"] == "new"
  assert len(_rows(db, project_id)) == before
  assert (root / "a.txt").read_bytes() == b"a"
  assert not os.path.lexists(root / "new")  # no folder left behind to block a retry


def test_disjoint_moves_in_one_batch_still_land(client, auth, db):
  project_id = _project(client, auth)
  root = _root(db, project_id)
  for name in ("a", "b"):
    _save(client, auth, project_id, name, name, None)
  _apply(db, project_id, *(pm.Change(path=f"{name}.txt", from_path=name, base_revision=_rev(name),
                                    content=name.encode()) for name in ("a", "b")))
  for name in ("a", "b"):
    assert not (root / name).exists()
    assert (root / f"{name}.txt").read_text() == name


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
  monkeypatch.setattr(project_versions, "links_into_store", lambda _source: False)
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


def test_a_member_change_left_out_for_want_of_room_counts_as_never_made(client, auth, db, monkeypatch):
  """What members added is settled on the writes that landed: a removal or
  replacement left out (no room to keep the large file it replaces) keeps
  the file's count, while the rest count as usual."""
  project_id, mo, root = _shared_file(client, auth, db, "one\n")
  _disk_room(monkeypatch, True)
  _save(client, mo, project_id, "mine.csv", "m" * 200, None)
  _save(client, mo, project_id, "also.csv", "a" * 200, None)
  assert _counted(project_id) == {"mine.csv": 200, "also.csv": 200}
  monkeypatch.setattr(project_versions, "MAX_VERSION_BYTES", 64)
  _on_another_volume(monkeypatch, free_bytes=10**9)
  monkeypatch.setattr(project_versions, "_room_to_copy", lambda _size: False)
  _txn, outcomes = _apply(
    db, project_id,
    pm.Change(path="mine.csv", content=None, base_revision=_rev("m" * 200)),
    pm.Change(path="also.csv", content=b"a" * 20, base_revision=_rev("a" * 200)),
    pm.Change(path="added.txt", content=b"n" * 30, base_revision=None),
    actor=f"member:{_member_id(db, project_id)}", name="Mo",
  )
  assert [(o.path, o.result) for o in outcomes] == [
    ("mine.csv", pm.NO_ROOM), ("also.csv", pm.NO_ROOM), ("added.txt", pm.APPLIED)]
  assert (root / "mine.csv").exists() and (root / "also.csv").read_bytes() == b"a" * 200
  assert _counted(project_id) == {"mine.csv": 200, "also.csv": 200, "added.txt": 30}


def test_a_removal_left_out_for_want_of_backup_room_frees_nothing_at_admission(client, auth, db, monkeypatch):
  """Admission counts only the writes the plan makes: a member's removal
  left out because there is no room to keep the large file it removes
  frees nothing, so what it would have freed cannot let the rest in."""
  project_id, mo, root = _shared_file(client, auth, db, "one\n")
  _disk_room(monkeypatch, True)
  _save(client, mo, project_id, "mine.csv", "m" * 200, None)
  _save(client, mo, project_id, "also.csv", "a" * 200, None)
  monkeypatch.setattr(project_member_storage, "MEMBER_PROJECT_MAX_BYTES", 430)
  monkeypatch.setattr(project_versions, "MAX_VERSION_BYTES", 64)
  _on_another_volume(monkeypatch, free_bytes=10**9)
  monkeypatch.setattr(project_versions, "_room_to_copy", lambda _size: False)
  member = f"member:{_member_id(db, project_id)}"
  changes = (
    pm.Change(path="mine.csv", content=None, base_revision=_rev("m" * 200)),
    pm.Change(path="new.txt", content=b"n" * 40, base_revision=None),
  )
  with pytest.raises(project_member_storage.StorageRefused) as refused:
    _apply(db, project_id, *changes, actor=member, name="Mo")
  assert refused.value.code == "project_storage_limit"
  assert (root / "mine.csv").exists() and not (root / "new.txt").exists()
  assert _counted(project_id) == {"mine.csv": 200, "also.csv": 200}
  # With room to keep its backup, the removal frees its room, and the
  # changeset lands within the limit.
  monkeypatch.setattr(project_versions, "_room_to_copy", lambda _size: True)
  _txn, outcomes = _apply(db, project_id, *changes, actor=member, name="Mo")
  assert [(o.path, o.result) for o in outcomes] == [("mine.csv", pm.APPLIED), ("new.txt", pm.APPLIED)]
  assert _counted(project_id) == {"also.csv": 200, "new.txt": 40}
  assert _original(db, project_id, "mine.csv").read_bytes() == b"m" * 200


def test_a_member_change_reserves_the_backup_copy_of_a_large_file_it_replaces(client, auth, db, monkeypatch):
  """A large original kept as a copy (the store is on another volume) is
  part of what admission reserves: a member's change whose copy would take
  the volume into the reserve is refused whole, before anything is kept
  or written, even where the volume's own low-space line has room."""
  project_id, mo, root = _shared_file(client, auth, db, "one\n")
  _disk_room(monkeypatch, True)
  _save(client, mo, project_id, "mine.csv", "m" * 200_000, None)
  monkeypatch.setattr(project_versions, "MAX_VERSION_BYTES", 64)
  _on_another_volume(monkeypatch, free_bytes=10**9)
  asked: list[int] = []
  monkeypatch.setattr(project_member_storage, "has_room_for", lambda needed: (asked.append(needed), needed < 100_000)[1])
  with pytest.raises(project_member_storage.StorageRefused) as refused:
    _apply(db, project_id, pm.Change(path="mine.csv", content=b"s" * 10, base_revision=_rev("m" * 200_000)),
           actor=f"member:{_member_id(db, project_id)}", name="Mo")
  assert refused.value.code == "storage_low"
  assert asked and asked[-1] >= 200_000
  assert (root / "mine.csv").read_text() == "m" * 200_000
  assert _originals_kept(project_id) == []
  assert _counted(project_id) == {"mine.csv": 200_000}


def test_a_member_change_whose_planned_backup_link_fails_is_refused_whole_and_copies_nothing(client, auth, db, monkeypatch):
  """On the store's volume a member's plan keeps a large original as a
  link, which takes no room. Should the link fail as it lands, no copy
  admission never counted is made in its place: the whole changeset is
  refused before any file changes."""
  project_id, mo, root = _shared_file(client, auth, db, "one\n")
  _disk_room(monkeypatch, True)
  _save(client, mo, project_id, "mine.csv", "m" * 200, None)
  monkeypatch.setattr(project_versions, "MAX_VERSION_BYTES", 64)

  def too_many_links(*_args, **_kwargs):
    raise OSError(31, "Too many links")

  monkeypatch.setattr(os, "link", too_many_links)
  copies: list[int] = []
  monkeypatch.setattr(project_versions, "_room_to_copy", lambda size: (copies.append(size), True)[1])
  recorded = len(_rows(db, project_id))
  with pytest.raises(project_member_storage.StorageRefused) as refused:
    _apply(db, project_id,
           pm.Change(path="mine.csv", content=None, base_revision=_rev("m" * 200)),
           pm.Change(path="new.txt", content=b"n" * 20, base_revision=None),
           actor=f"member:{_member_id(db, project_id)}", name="Mo")
  assert refused.value.code == "storage_low"
  assert copies == []
  assert (root / "mine.csv").read_text() == "m" * 200 and not (root / "new.txt").exists()
  assert _originals_kept(project_id) == []
  assert _counted(project_id) == {"mine.csv": 200}
  assert len(_rows(db, project_id)) == recorded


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


@pytest.mark.parametrize("damage", ["truncated", "wrong content"])
def test_keeping_again_repairs_a_damaged_rollback_copy(client, auth, db, monkeypatch, damage):
  import zlib
  project_id = _project(client, auth)
  root = _root(db, project_id)
  revision = _save(client, auth, project_id, "notes.txt", "old\n", None)
  blob = project_versions._blob_path(project_id, revision)
  blob.write_bytes(blob.read_bytes()[:-2] if damage == "truncated" else zlib.compress(b"other\n"))
  assert project_versions.read(project_id, revision) is None

  def fail_record(*args):
    raise RuntimeError("record failed")

  monkeypatch.setattr(project_writes, "_record", fail_record)
  with pytest.raises(RuntimeError, match="record failed"):
    _apply(db, project_id, pm.Change("notes.txt", b"new\n", revision))
  assert (root / "notes.txt").read_bytes() == b"old\n"
  assert project_versions.read(project_id, revision) == b"old\n"


@pytest.mark.parametrize("damage", ["inflates past the limit", "stored copy past the limit"])
def test_an_oversized_damaged_copy_is_checked_within_one_version_of_memory(client, auth, monkeypatch, damage):
  import tracemalloc
  import zlib
  monkeypatch.setattr(project_versions, "MAX_VERSION_BYTES", 64 * 1024)
  project_id = _project(client, auth)
  revision = project_versions.keep(project_id, b"old\n")
  blob = project_versions._blob_path(project_id, revision)
  if damage == "inflates past the limit":
    blob.write_bytes(zlib.compress(bytes(32 * 1024 * 1024), 9))
  else:
    blob.write_bytes(os.urandom(8 * 1024 * 1024))

  tracemalloc.start()
  try:
    assert project_versions.keep(project_id, b"old\n") == revision
    peak = tracemalloc.get_traced_memory()[1]
  finally:
    tracemalloc.stop()
  assert peak < 1024 * 1024
  assert project_versions.read(project_id, revision) == b"old\n"


@pytest.mark.parametrize("size", ["empty", "largest"])
def test_keeping_a_healthy_version_again_reuses_its_copy(client, auth, monkeypatch, size):
  monkeypatch.setattr(project_versions, "MAX_VERSION_BYTES", 64 * 1024)
  project_id = _project(client, auth)
  content = b"" if size == "empty" else os.urandom(project_versions.MAX_VERSION_BYTES)
  revision = project_versions.keep(project_id, content)

  def no_rewrite(*args, **kwargs):
    raise AssertionError("a healthy copy was written again")

  monkeypatch.setattr(project_versions.storage_io, "atomic_write", no_rewrite)
  assert project_versions.keep(project_id, content) == revision
  assert project_versions.read(project_id, revision) == content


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


def test_members_keep_a_fixed_reserve_free_above_the_volumes_critical_line(monkeypatch):
  from types import SimpleNamespace

  from app import resource_pressure

  mib = 1024 * 1024
  total = 8800 * mib

  def disk(free):
    return lambda _path: SimpleNamespace(free=free, total=total)

  critical = resource_pressure.disk_critical_below_bytes(total)
  # A twentieth of the volume, the line below which every new agent turn of
  # the owner's waits.
  assert critical == total // 20
  assert project_member_storage.MEMBER_DISK_RESERVE_BYTES == 256 * mib
  line = critical + 256 * mib
  assert project_member_storage.has_room_for(10 * mib, disk_usage=disk(line + 10 * mib))
  assert not project_member_storage.has_room_for(10 * mib + 1, disk_usage=disk(line + 10 * mib))
  # 600 MB free is above the critical line yet within the reserve over it:
  # members filling it would stop her agents.
  assert not project_member_storage.has_room_for(100 * mib, disk_usage=disk(600 * mib))
  # 800 MB free is below the constrained line (a tenth), yet members may
  # still add to it.
  assert project_member_storage.has_room_for(50 * mib, disk_usage=disk(800 * mib))

  def unreadable(_path):
    raise OSError("statvfs failed")

  assert project_member_storage.has_room_for(10 * mib, disk_usage=unreadable)


def _versions_counted(project_id) -> int:
  from app.config import get_settings
  path = Path(get_settings().data_dir) / "project-knowledge" / project_id / "member-versions.json"
  return sum(size for _at, size in json.loads(path.read_text())) if path.exists() else 0


def test_the_versions_a_members_saves_keep_are_counted_and_refused_past_their_limit(client, auth, db, monkeypatch):
  project_id, mo, root = _shared_file(client, auth, db, "one\n")
  _disk_room(monkeypatch, True)
  # Rewriting one file never adds to what members hold, but every save keeps
  # the version it writes.
  revision = None
  for letter in "abc":
    _save(client, mo, project_id, "a.txt", letter * 400, revision)
    revision = _rev(letter * 400)
  assert sum(_counted(project_id).values()) == 400
  three = _versions_counted(project_id)
  assert three >= 3 * 400
  monkeypatch.setattr(project_member_storage, "MEMBER_VERSIONS_MAX_BYTES", three + three // 2)
  for letter in "defghijk":
    response = client.put(
      f"/api/projects/{project_id}/file?path=a.txt", headers=mo,
      json={"content": letter * 400, "expected_revision": revision},
    )
    if response.status_code != 200:
      break
    revision = _rev(letter * 400)
  assert response.status_code == 413
  assert response.json()["detail"]["code"] == "project_storage_limit"
  assert "earlier versions" in response.json()["detail"]["message"]
  assert (root / "a.txt").read_text() != letter * 400
  counted = _versions_counted(project_id)
  assert counted <= three + three // 2
  # A removal still lands, so members can always make room.
  removed = client.delete(f"/api/projects/{project_id}/file?path=a.txt", headers=mo)
  assert removed.status_code == 200, removed.text
  # The owner is held to neither limit, and her saves are not counted.
  _save(client, auth, project_id, "a.txt", "o" * 2000, None)
  _save(client, auth, project_id, "a.txt", "p" * 2000, _rev("o" * 2000))
  assert _versions_counted(project_id) == counted


def test_versions_a_member_hands_over_are_counted_and_refused_past_their_limit(client, auth, db, monkeypatch):
  project_id, mo, _root = _shared_file(client, auth, db, "one\n")
  _disk_room(monkeypatch, True)
  first = client.put(f"/api/projects/{project_id}/versions/{_rev('v' * 1000)}", headers=mo, content=b"v" * 1000)
  assert first.status_code == 204, first.text
  one = _versions_counted(project_id)
  assert one >= 1000
  monkeypatch.setattr(project_member_storage, "MEMBER_VERSIONS_MAX_BYTES", one * 2 + one // 2)
  # Handing over one kept already keeps nothing more.
  again = client.put(f"/api/projects/{project_id}/versions/{_rev('v' * 1000)}", headers=mo, content=b"v" * 1000)
  assert again.status_code == 204, again.text
  assert _versions_counted(project_id) == one
  for letter in "wxyz":
    response = client.put(
      f"/api/projects/{project_id}/versions/{_rev(letter * 1000)}", headers=mo, content=letter.encode() * 1000,
    )
    if response.status_code != 204:
      break
  assert response.status_code == 413
  assert response.json()["detail"]["code"] == "project_storage_limit"
  assert project_versions.read(project_id, _rev(letter * 1000)) is None
  # Hers are never counted.
  owner = client.put(f"/api/projects/{project_id}/versions/{_rev('o' * 5000)}", headers=auth, content=b"o" * 5000)
  assert owner.status_code == 204, owner.text


def test_versions_kept_longer_ago_than_the_store_holds_them_no_longer_count(client, auth, db, monkeypatch):
  project_id, mo, _root = _shared_file(client, auth, db, "one\n")
  _disk_room(monkeypatch, True)
  _save(client, mo, project_id, "a.txt", "a" * 600, None)
  monkeypatch.setattr(project_member_storage, "MEMBER_VERSIONS_MAX_BYTES", _versions_counted(project_id) + 100)
  assert client.put(
    f"/api/projects/{project_id}/file?path=b.txt", headers=mo,
    json={"content": "b" * 1000, "expected_revision": None},
  ).status_code == 413
  later = time.time() + project_versions.UNREFERENCED_GRACE_S + 60
  monkeypatch.setattr(project_member_storage.time, "time", lambda: later)
  _save(client, mo, project_id, "b.txt", "b" * 1000, None)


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
  # Room for one block each of a new file, its kept version and the store
  # folder that version may need, and for each count two (as admitted, then
  # as settled) and the project's state folder.
  free_above_reserve = 9 * block
  monkeypatch.setattr(project_member_storage, "has_room_for", lambda needed: needed <= free_above_reserve)
  assert client.put(
    f"/api/projects/{project_id}/file?path=new.txt", headers=mo,
    json={"content": "y" * (4 * block + 1), "expected_revision": None},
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
  unless already kept, and the count itself. A removal of a kept file
  needs room for the count alone, written once."""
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
  # A file saved through the write path is kept already: its removal only gives its count back.
  asked.clear()
  assert client.delete(f"/api/projects/{project_id}/file?path=a.txt", headers=mo).status_code == 200
  assert asked == [storage_io.on_volume(counts)]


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


def _free(monkeypatch, above_critical: int):
  """The volume has this much free above its critical line."""
  room = above_critical - project_member_storage.MEMBER_DISK_RESERVE_BYTES
  monkeypatch.setattr(project_member_storage, "room_above_reserve", lambda **_kwargs: room)


def test_a_removal_lands_in_the_reserve_and_stops_at_the_critical_line(client, auth, db, monkeypatch):
  """Within the reserve nothing can be added, but a removal that first keeps
  what it removes still lands, down to the critical line and not past it."""
  project_id, mo, root = _shared_file(client, auth, db, "one\n")
  for name in ("a.bin", "b.bin"):
    (root / name).write_bytes(os.urandom(20_000))  # never kept: a removal keeps it first
  _free(monkeypatch, 1024 * 1024)
  added = client.put(f"/api/projects/{project_id}/file?path=new.txt", headers=mo,
                     json={"content": "new", "expected_revision": None})
  assert added.status_code == 413 and added.json()["detail"]["code"] == "storage_low"
  removed = client.delete(f"/api/projects/{project_id}/file?path=a.bin", headers=mo)
  assert removed.status_code == 200, removed.text
  assert not (root / "a.bin").exists()
  _free(monkeypatch, 10_000)
  refused = client.delete(f"/api/projects/{project_id}/file?path=b.bin", headers=mo)
  assert refused.status_code == 413 and refused.json()["detail"]["code"] == "storage_low"
  assert (root / "b.bin").exists()
  assert project_member_storage._reserved == 0


def test_giving_a_count_back_is_held_to_the_critical_line_too(client, auth, db, monkeypatch):
  """Removing a kept file frees its blocks, but first the count file is
  written anew beside the old one: a long one takes several blocks."""
  project_id, mo, root = _shared_file(client, auth, db, "one\n")
  _free(monkeypatch, 10**12)
  _save(client, mo, project_id, "small.txt", "tiny", None)
  counts = _counted(project_id)
  for n in range(600):
    name = f"{n:03}-{'x' * 40}.txt"
    (root / name).write_text("1")
    counts[name] = 1
  project_member_storage._store(project_id, counts)
  # The new file, whole, before the old one goes.
  taken = storage_io.on_volume(len(json.dumps(counts, sort_keys=True)))
  assert taken > 4 * storage_io.BLOCK_BYTES
  _free(monkeypatch, taken - 1)
  refused = client.delete(f"/api/projects/{project_id}/file?path=small.txt", headers=mo)
  assert refused.status_code == 413 and refused.json()["detail"]["code"] == "storage_low"
  assert (root / "small.txt").exists() and _counted(project_id) == counts
  _free(monkeypatch, taken)
  held: list[int] = []
  give_back = project_member_storage._give_back
  monkeypatch.setattr(project_member_storage, "_give_back",
                      lambda *args: (held.append(project_member_storage._reserved), give_back(*args)))
  assert client.delete(f"/api/projects/{project_id}/file?path=small.txt", headers=mo).status_code == 200
  assert held == [taken]
  assert "small.txt" not in _counted(project_id)
  assert project_member_storage._reserved == 0


@pytest.mark.parametrize("planned, found", [
  pytest.param(b"one\n", b"edited directly", id="small"), pytest.param(b"one\n", b"L" * 5000, id="small-to-large"),
  pytest.param(b"L" * 6000, b"edited directly", id="large-to-small"), pytest.param(b"L" * 6000, b"M" * 5000, id="large"),
  pytest.param(None, b"new here", id="none"),
])
def test_an_edit_made_between_plan_and_backup_leaves_nothing_uncounted(client, auth, db, monkeypatch, planned, found):
  """A direct editor changes the file after a member's save was planned: the
  save is not made, the edit stays, and the store took nothing of it."""
  project_id, _mo, root = _shared_file(client, auth, db, "one\n")
  _disk_room(monkeypatch, True)
  monkeypatch.setattr(project_versions, "MAX_VERSION_BYTES", 2000)
  target = root / "file.bin"
  if planned is not None:
    target.write_bytes(planned)
  write = project_writes.Write(
    project_id=project_id, root=root, path="file.bin", content=b"theirs",
    actor_key=f"member:{_member_id(db, project_id)}", display_name="Mo",
  )
  before = _versions_counted(project_id)
  landing = project_writes.plan([write])
  with pytest.raises(project_writes.ChangedMeanwhile):
    with project_member_storage.counted(project_id, root, write.actor_key, landing) as count:
      target.write_bytes(found)
      count.report(project_writes.land_many(landing))
  assert target.read_bytes() == found
  assert project_versions.read(project_id, project_versions.revision_of(found)) is None
  assert project_versions.originals_held(project_id) == {}
  assert _versions_counted(project_id) == before


@pytest.mark.parametrize("copied", [False, True])
def test_a_large_original_a_member_replaces_counts_while_the_store_holds_it(client, auth, db, monkeypatch, copied):
  """A link takes no new room, yet once the file is replaced the store is
  all that holds those bytes: it counts like a copy."""
  project_id, mo, root = _shared_file(client, auth, db, "one\n")
  _disk_room(monkeypatch, True)
  monkeypatch.setattr(project_versions, "MAX_VERSION_BYTES", 64)
  if copied:
    _on_another_volume(monkeypatch, free_bytes=10**9)
  (root / "big.bin").write_bytes(os.urandom(50_000))
  member = f"member:{_member_id(db, project_id)}"
  before = _versions_counted(project_id)
  base = project_versions.workspace_files.file_revision(root / "big.bin")
  _apply(db, project_id, pm.Change(path="big.bin", content=b"small", base_revision=base), actor=member, name="Mo")
  assert (root / "big.bin").read_bytes() == b"small"
  assert _versions_counted(project_id) - before >= 50_000
  # Past the limit, replacing another is refused; removing it still lands.
  monkeypatch.setattr(project_member_storage, "MEMBER_VERSIONS_MAX_BYTES", _versions_counted(project_id) + 20_000)
  (root / "next.bin").write_bytes(os.urandom(50_000))
  base = project_versions.workspace_files.file_revision(root / "next.bin")
  with pytest.raises(project_member_storage.StorageRefused):
    _apply(db, project_id, pm.Change(path="next.bin", content=b"small", base_revision=base), actor=member, name="Mo")
  assert len((root / "next.bin").read_bytes()) == 50_000
  assert client.delete(f"/api/projects/{project_id}/file?path=next.bin", headers=mo).status_code == 200


def test_what_a_failed_change_leaves_in_the_store_stays_counted(client, auth, db, monkeypatch):
  """A change whose record fails puts its files back, but the store keeps the
  large original and the versions it took: they count, and nothing else."""
  project_id, _mo, root = _shared_file(client, auth, db, "one\n")
  _disk_room(monkeypatch, True)
  monkeypatch.setattr(project_versions, "MAX_VERSION_BYTES", 64)
  (root / "big.bin").write_bytes(os.urandom(50_000))
  member = f"member:{_member_id(db, project_id)}"
  before = _versions_counted(project_id)
  base = project_versions.workspace_files.file_revision(root / "big.bin")

  def fail(*_args, **_kwargs):
    raise RuntimeError("no record")

  monkeypatch.setattr(project_writes, "_record", fail)
  with pytest.raises(RuntimeError):
    _apply(db, project_id, pm.Change(path="big.bin", content=b"small", base_revision=base), actor=member, name="Mo")
  assert len((root / "big.bin").read_bytes()) == 50_000
  held = sum(project_versions.originals_held(project_id).values())
  versions = project_versions.keeping_bytes("another", {_rev("small"): 5}) - 2 * storage_io.BLOCK_BYTES
  counted = _versions_counted(project_id) - before
  assert held <= counted <= held + versions + 3 * storage_io.BLOCK_BYTES


def test_two_handing_over_the_same_version_at_once_pay_for_it_once(client, auth, db, monkeypatch):
  """The second waits for the first and finds the version kept, rather than
  being refused for room the same bytes would take twice. Other projects are
  not kept waiting."""
  import threading
  project_id, _mo, _root_ = _shared_file(client, auth, db, "one\n")
  _disk_room(monkeypatch, True)
  content = os.urandom(5000)
  revision = project_versions.revision_of(content)
  one = project_versions.keeping_bytes(project_id, {revision: len(content)})
  before = _versions_counted(project_id)
  monkeypatch.setattr(project_member_storage, "MEMBER_VERSIONS_MAX_BYTES", before + one + one // 2)
  original_keep = project_versions.keep
  keeping, go = threading.Event(), threading.Event()

  def slow_keep(kept_project, kept):
    if kept_project == project_id:
      keeping.set()
      assert go.wait(10)
    return original_keep(kept_project, kept)

  monkeypatch.setattr(project_versions, "keep", slow_keep)
  failures: list[BaseException] = []

  def hand_over():
    try:
      project_member_storage.keep_handed_over(project_id, "member:mo", content)
    except BaseException as exc:  # noqa: BLE001 - reported below
      failures.append(exc)

  first, second = threading.Thread(target=hand_over), threading.Thread(target=hand_over)
  first.start()
  assert keeping.wait(10)
  second.start()
  project_member_storage.keep_handed_over("elsewhere", "member:mo", b"other project")
  second.join(0.2)
  assert second.is_alive() and not failures
  go.set()
  first.join(10)
  second.join(10)
  assert failures == []
  assert _versions_counted(project_id) - before == one


def test_the_counts_and_their_new_folder_are_part_of_what_a_change_is_admitted_for(client, auth, db, monkeypatch):
  """With exactly the room a handed-over version takes, but none for the
  count of it, it is refused before anything is written."""
  from app import project_knowledge
  from app.config import get_settings
  project_id, _mo, _root_ = _shared_file(client, auth, db, "one\n")
  state = project_knowledge.state_dir(Path(get_settings().data_dir), "fresh")
  assert not state.exists()
  content = os.urandom(5000)
  version = project_versions.keeping_bytes("fresh", {project_versions.revision_of(content): len(content)})
  asked: list[int] = []
  monkeypatch.setattr(project_member_storage, "has_room_for", lambda needed: (asked.append(needed), needed <= version)[1])
  with pytest.raises(project_member_storage.StorageRefused):
    project_member_storage.keep_handed_over("fresh", "member:mo", content)
  assert not state.exists()
  assert asked[-1] >= version + 3 * storage_io.BLOCK_BYTES  # its folder, and the count twice
  monkeypatch.setattr(project_member_storage, "has_room_for", lambda needed: needed <= asked[0])
  project_member_storage.keep_handed_over("fresh", "member:mo", content)
  assert project_versions.read("fresh", project_versions.revision_of(content)) == content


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


def test_a_member_save_refused_for_room_counts_no_versions(client, auth, db, monkeypatch):
  project_id, mo, _root = _shared_file(client, auth, db, "one\n")
  _disk_room(monkeypatch, False)
  for _ in range(3):
    refused = client.put(
      f"/api/projects/{project_id}/file?path=notes.txt", headers=mo,
      json={"content": "two\n", "expected_revision": _rev("one\n")},
    )
    assert refused.json()["detail"]["code"] == "storage_low"
  assert _versions_counted(project_id) == 0


def test_a_member_change_that_fails_counts_only_the_versions_it_kept(client, auth, db, monkeypatch):
  project_id, mo, root = _shared_file(client, auth, db, "one\n")
  _disk_room(monkeypatch, True)

  def fails(*_args, **_kwargs):
    raise OSError(errno.EIO, "disk failed")

  monkeypatch.setattr(project_writes, "land_many", fails)
  with pytest.raises(OSError):
    pm.apply_changes(
      project_id=project_id, root=root, actor_key=f"member:{_member_id(db, project_id)}", display_name="Mo",
      changes=[pm.Change(path="notes.txt", content=b"two\n", base_revision=_rev("one\n"))],
    )
  assert _versions_counted(project_id) == 0
