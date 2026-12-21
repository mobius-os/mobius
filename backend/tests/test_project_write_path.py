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
import shutil
import tempfile
import time
from pathlib import Path
from urllib.parse import urlsplit

import pytest

from app import models, project_mutations as pm, project_versions, project_writes


def _rev(text: str) -> str:
  return hashlib.sha256(text.encode()).hexdigest()


def _rev_bytes(content: bytes) -> str:
  return hashlib.sha256(content).hexdigest()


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


def test_deleting_a_folder_keeps_every_file_in_it_and_records_each_removal(client, auth, db):
  """A folder delete is a changeset of file deletes: each file (including
  ones written directly, never through a route) is kept and named by its
  ``path_deleted`` row, so the version store holds it like a single delete.
  Only a reinstalled dependency tree is removed without keeping a copy."""
  project_id, mo, root = _shared_file(client, auth, db)
  (root / "web" / "pages").mkdir(parents=True)
  (root / "web" / "node_modules" / "dep").mkdir(parents=True)
  (root / "web" / "index.html").write_text("<p>hi</p>\n")
  (root / "web" / "pages" / "about.md").write_text("written directly\n")
  (root / "web" / "node_modules" / "dep" / "index.js").write_text("module.exports = 1\n")
  response = client.delete(f"/api/projects/{project_id}/file?path=web", headers=mo)
  assert response.status_code == 200, response.text
  assert not (root / "web").exists()
  rows = _rows(db, project_id)
  deleted = {row.path: row.base_revision for row in rows if row.kind == "path_deleted"}
  assert deleted["web/index.html"] == _rev("<p>hi</p>\n")
  assert deleted["web/pages/about.md"] == _rev("written directly\n")
  assert "web" in deleted and (rows[-1].kind, rows[-1].path) == ("path_deleted", "web")
  assert project_versions.read(project_id, _rev("<p>hi</p>\n")) == b"<p>hi</p>\n"
  assert project_versions.read(project_id, _rev("written directly\n")) == b"written directly\n"
  assert project_versions.read(project_id, _rev("module.exports = 1\n")) is None


def test_a_folder_delete_runs_off_the_event_loop(client, auth, db, monkeypatch):
  import asyncio
  project_id, mo, root = _shared_file(client, auth, db)
  (root / "web").mkdir()
  (root / "web" / "index.html").write_text("<p>hi</p>\n")
  on_loop = []
  real = pm.remove_folder

  def spy(**kwargs):
    try:
      asyncio.get_running_loop()
      on_loop.append(True)
    except RuntimeError:
      on_loop.append(False)
    return real(**kwargs)

  monkeypatch.setattr(pm, "remove_folder", spy)
  response = client.delete(f"/api/projects/{project_id}/file?path=web", headers=mo)
  assert response.status_code == 200, response.text
  assert on_loop == [False]


def test_a_member_folder_delete_keeps_a_file_too_large_for_a_version_whole(client, auth, db, monkeypatch):
  """A file too large for a version goes with its folder, kept whole as a
  backup its change row names, so nothing a member deletes is lost."""
  project_id, mo, root = _shared_file(client, auth, db)
  (root / "media").mkdir()
  (root / "media" / "notes.md").write_text("small\n")
  (root / "media" / "clip.bin").write_bytes(b"x" * 64)
  monkeypatch.setattr(project_versions, "MAX_VERSION_BYTES", 32)
  response = client.delete(f"/api/projects/{project_id}/file?path=media", headers=mo)
  assert response.status_code == 200, response.text
  assert not (root / "media").exists()
  assert project_versions.read(project_id, _rev("small\n")) == b"small\n"
  assert _original(db, project_id, "media/clip.bin").read_bytes() == b"x" * 64


def test_a_member_folder_delete_leaves_a_file_there_is_no_room_to_keep_and_removes_the_rest(
  client, auth, db, monkeypatch,
):
  project_id, mo, root = _shared_file(client, auth, db)
  (root / "media").mkdir()
  (root / "media" / "notes.md").write_text("small\n")
  (root / "media" / "clip.bin").write_bytes(b"x" * 64)
  monkeypatch.setattr(project_versions, "MAX_VERSION_BYTES", 32)
  _on_another_volume(monkeypatch, free_bytes=10**9)
  monkeypatch.setattr(project_versions, "_room_to_copy", lambda _size: False)
  response = client.delete(f"/api/projects/{project_id}/file?path=media", headers=mo)
  assert response.status_code == 409, response.text
  detail = response.json()["detail"]
  assert (detail["code"], detail["remaining"], detail["removed"]) == ("folder_partly_deleted", ["media/clip.bin"], 1)
  assert not (root / "media" / "notes.md").exists()
  assert (root / "media" / "clip.bin").read_bytes() == b"x" * 64
  assert _originals_kept(project_id) == []


def test_the_owner_may_delete_a_folder_holding_a_file_too_large_to_keep(client, auth, db, monkeypatch):
  project_id, _mo, root = _shared_file(client, auth, db)
  (root / "media").mkdir()
  (root / "media" / "notes.md").write_text("small\n")
  (root / "media" / "clip.bin").write_bytes(b"x" * 64)
  monkeypatch.setattr(project_versions, "MAX_VERSION_BYTES", 32)
  response = client.delete(f"/api/projects/{project_id}/file?path=media", headers=auth)
  assert response.status_code == 200, response.text
  assert not (root / "media").exists()
  assert project_versions.read(project_id, _rev("small\n")) == b"small\n"


def test_a_save_that_would_combine_into_more_than_a_version_is_refused_and_changes_nothing(
  client, auth, db, monkeypatch,
):
  """Combined with what was added to the file since, a save larger than any
  version is refused, as content that large alone is, rather than failing
  to keep what it would write."""
  project_id, _mo, root = _shared_file(client, auth, db, "one\ntwo\n")
  grown = b"one\ntwo\n" + b"x" * 64 + b"\n"
  (root / "notes.txt").write_bytes(grown)  # added to directly
  monkeypatch.setattr(project_versions, "MAX_VERSION_BYTES", 32)
  _txn, [outcome] = _apply(db, project_id, pm.Change(
    path="notes.txt", content=b"one\nTWO\n", base_revision=_rev("one\ntwo\n"),
  ))
  assert outcome.result == pm.REFUSED
  assert (root / "notes.txt").read_bytes() == grown


def test_a_member_may_delete_or_replace_a_file_too_large_for_a_version_and_it_is_kept_whole(
  client, auth, db, monkeypatch,
):
  project_id, mo, root = _shared_file(client, auth, db)
  (root / "clip.bin").write_bytes(b"x" * 64)
  (root / "other.bin").write_bytes(b"z" * 64)
  monkeypatch.setattr(project_versions, "MAX_VERSION_BYTES", 32)
  replaced = client.put(
    f"/api/projects/{project_id}/file?path=clip.bin", headers=mo,
    json={"content": "y", "expected_revision": hashlib.sha256(b"x" * 64).hexdigest()},
  )
  assert replaced.status_code == 200, replaced.text
  deleted = client.delete(f"/api/projects/{project_id}/file?path=other.bin", headers=mo)
  assert deleted.status_code == 200, deleted.text
  assert (root / "clip.bin").read_bytes() == b"y" and not (root / "other.bin").exists()
  assert _original(db, project_id, "clip.bin").read_bytes() == b"x" * 64
  assert _original(db, project_id, "other.bin").read_bytes() == b"z" * 64


def test_a_member_brings_back_an_edit_over_a_file_too_large_for_a_version_and_it_is_kept_whole(
  client, auth, db, monkeypatch,
):
  from app import edit_clashes
  project_id, mo, root = _shared_file(client, auth, db, "colour = red\n")
  _save(client, mo, project_id, "notes.txt", "colour = green\n", _rev("colour = red\n"))
  _txn, [outcome] = _apply(db, project_id, pm.Change(
    path="notes.txt", content=b"colour = blue\n", base_revision=_rev("colour = red\n"),
  ))
  assert outcome.result == pm.CLASH
  clash = db.query(models.ProjectEditClash).filter_by(project_id=project_id).one()
  clash.state = edit_clashes.REPLACED
  db.commit()
  (root / "notes.txt").write_bytes(b"x" * 64)  # since grown past a version, directly
  monkeypatch.setattr(project_versions, "MAX_VERSION_BYTES", 32)
  response = client.post(f"/api/projects/{project_id}/clashes/{clash.id}", headers=mo, json={"action": "restore"})
  assert response.status_code == 200, response.text
  assert (root / "notes.txt").read_bytes() == b"colour = green\n"
  assert _original(db, project_id, "notes.txt").read_bytes() == b"x" * 64


def test_a_write_whose_file_grew_past_a_version_after_the_decision_changes_nothing_and_keeps_no_backup(
  client, auth, db, monkeypatch,
):
  """A write lands only over the version its decision saw: a file grown
  past what a version holds in between (only a direct write can) stops it
  before anything changes, and the whole copy kept of it is dropped."""
  project_id, mo, root = _shared_file(client, auth, db, "small\n")
  monkeypatch.setattr(project_versions, "MAX_VERSION_BYTES", 32)
  real = project_writes.land_many

  def grow_then_land(writes, *args, **kwargs):
    (root / "notes.txt").write_bytes(b"x" * 64)
    return real(writes, *args, **kwargs)

  monkeypatch.setattr(project_writes, "land_many", grow_then_land)
  requests = (
    lambda: client.delete(f"/api/projects/{project_id}/file?path=notes.txt", headers=mo),
    lambda: client.put(f"/api/projects/{project_id}/file?path=notes.txt", headers=mo,
                       json={"content": "mine\n", "expected_revision": _rev("small\n")}),
  )
  for send in requests:
    (root / "notes.txt").write_text("small\n")
    response = send()
    assert response.status_code == 409, response.text
    assert response.json()["detail"]["code"] == "changed_meanwhile"
    assert (root / "notes.txt").read_bytes() == b"x" * 64
    assert _originals_kept(project_id) == []


def test_a_failed_owner_delete_puts_back_a_file_too_large_to_keep_with_its_mode(client, auth, db, monkeypatch):
  """A file too large to keep has no version to put back from, so it is set
  aside until the changeset settles; every file put back keeps its mode."""
  project_id, _mo, root = _shared_file(client, auth, db)
  (root / "media").mkdir()
  (root / "media" / "clip.bin").write_bytes(b"x" * 64)
  (root / "media" / "run.sh").write_text("echo hi\n")
  (root / "media" / "run.sh").chmod(0o755)
  monkeypatch.setattr(project_versions, "MAX_VERSION_BYTES", 32)

  def fail(*_args, **_kwargs):
    raise RuntimeError("recording failed")

  monkeypatch.setattr(project_writes, "_record", fail)
  with pytest.raises(RuntimeError):
    pm.remove_folder(project_id=project_id, root=root, path="media", actor_key="owner", display_name="Owner")
  assert (root / "media" / "clip.bin").read_bytes() == b"x" * 64
  assert (root / "media" / "run.sh").read_text() == "echo hi\n"
  assert (root / "media" / "run.sh").stat().st_mode & 0o777 == 0o755
  assert not any((project_versions._project_dir(project_id) / project_versions.ASIDE_DIRNAME).glob("*"))


def _replace_directly(path: Path, content: bytes, mode: int = 0o644) -> None:
  """A direct write (an editor or a terminal): a new file renamed into place."""
  temp = path.with_name(f".{path.name}.direct")
  temp.write_bytes(content)
  temp.chmod(mode)
  os.replace(temp, path)


def _edit_in_place(path: Path, content: bytes) -> None:
  """A direct write into the file itself: the same file (device and inode),
  new bytes."""
  with open(path, "r+b") as handle:
    handle.truncate(0)
    handle.write(content)


@pytest.mark.parametrize("edit", ["replaced", "in_place"])
@pytest.mark.parametrize("oversized", [True, False])
def test_a_failed_save_whose_file_a_later_edit_took_reports_the_original_and_keeps_it(
  client, auth, db, monkeypatch, oversized, edit,
):
  """Undo puts back the original only where the file it wrote still
  stands, unchanged: the same file with the bytes it wrote. A later direct
  edit there, a new file renamed into place or the same file written in
  place, stays, and then the original cannot go back: the changeset fails as
  ``RollbackIncomplete`` and the original is kept (a file too large for a
  version, among the large originals; else in the store), never
  discarded."""
  project_id, _mo, root = _shared_file(client, auth, db)
  original = b"x" * 64 if oversized else b"the original\n"
  (root / "clip.bin").write_bytes(original)
  if oversized:
    monkeypatch.setattr(project_versions, "MAX_VERSION_BYTES", 32)

  def edit_directly_and_fail(*_args, **_kwargs):
    if edit == "replaced":
      _replace_directly(root / "clip.bin", b"a later edit\n")
    else:
      _edit_in_place(root / "clip.bin", b"a later edit\n")
    raise RuntimeError("recording failed")

  monkeypatch.setattr(project_writes, "_record", edit_directly_and_fail)
  with pytest.raises(project_writes.RollbackIncomplete) as failed:
    _apply(db, project_id, pm.Change(path="clip.bin", content=b"the save\n", base_revision=_rev_bytes(original)))
  assert failed.value.paths == ["clip.bin"]
  assert (root / "clip.bin").read_bytes() == b"a later edit\n"
  if oversized:
    kept = [folder / project_versions.ORIGINAL_NAME for folder in _originals_kept(project_id)]
    assert [path.read_bytes() for path in kept] == [original]
  else:
    assert project_versions.read(project_id, _rev_bytes(original)) == original


def test_a_failed_move_leaves_a_distinct_file_with_the_same_bytes_at_its_destination(client, auth, db, monkeypatch):
  """What undo takes back is the very file the attempt wrote, not any file
  with the same bytes: another one put at the destination since, here with
  other permissions, stays."""
  project_id, _mo, root = _shared_file(client, auth, db)
  (root / "a.md").write_text("same\n")

  def copy_directly_and_fail(*_args, **_kwargs):
    _replace_directly(root / "b.md", b"same\n", mode=0o755)
    raise RuntimeError("recording failed")

  monkeypatch.setattr(project_writes, "_record", copy_directly_and_fail)
  with pytest.raises(RuntimeError, match="recording failed"):
    _apply(db, project_id, pm.Change(path="b.md", content=b"same\n", base_revision=_rev("same\n"), from_path="a.md"))
  assert (root / "a.md").read_text() == "same\n"
  assert (root / "b.md").read_text() == "same\n"
  assert (root / "b.md").stat().st_mode & 0o777 == 0o755


def test_a_member_may_not_delete_a_folder_of_more_files_than_the_log_can_name(client, auth, db, monkeypatch):
  project_id, mo, root = _shared_file(client, auth, db)
  for name in ("a.md", "b.md", "c.md"):
    (root / "notes" / name).parent.mkdir(exist_ok=True)
    (root / "notes" / name).write_text(f"{name}\n")
  monkeypatch.setattr(pm, "MEMBER_FOLDER_DELETE_MAX", 2)
  before = len(_rows(db, project_id))
  response = client.delete(f"/api/projects/{project_id}/file?path=notes", headers=mo)
  assert response.status_code == 409, response.text
  assert response.json()["detail"]["code"] == "too_many_to_keep"
  assert sorted(p.name for p in (root / "notes").iterdir()) == ["a.md", "b.md", "c.md"]
  assert len(_rows(db, project_id)) == before
  # The owner's delete of the same folder keeps a copy of each.
  assert client.delete(f"/api/projects/{project_id}/file?path=notes", headers=auth).status_code == 200
  assert not (root / "notes").exists()
  assert project_versions.read(project_id, _rev("c.md\n")) == b"c.md\n"


def test_a_folder_delete_keeps_a_file_named_like_a_dependency_folder(client, auth, db):
  """The dependency exception is for folders: a regular file called
  ``node_modules`` or ``venv`` is kept and recorded like any other."""
  project_id, mo, root = _shared_file(client, auth, db)
  (root / "docs").mkdir()
  (root / "docs" / "venv").write_text("how to set up a venv\n")
  response = client.delete(f"/api/projects/{project_id}/file?path=docs", headers=mo)
  assert response.status_code == 200, response.text
  assert not (root / "docs").exists()
  deleted = {row.path: row.base_revision for row in _rows(db, project_id) if row.kind == "path_deleted"}
  assert deleted["docs/venv"] == _rev("how to set up a venv\n")
  assert project_versions.read(project_id, _rev("how to set up a venv\n")) == b"how to set up a venv\n"


def test_a_file_added_while_a_folder_is_deleted_stays_and_the_answer_says_so(client, auth, db, monkeypatch):
  """Only what the scan sorted is removed: a file that appears after it
  (only a direct write can) stays with its folder, and the answer names it
  instead of reporting the folder deleted."""
  project_id, mo, root = _shared_file(client, auth, db)
  (root / "web").mkdir()
  (root / "web" / "index.html").write_text("<p>hi</p>\n")
  real = pm.apply_changes

  def apply_then_add(**kwargs):
    landed = real(**kwargs)
    (root / "web" / "new.md").write_text("written meanwhile\n")
    return landed

  monkeypatch.setattr(pm, "apply_changes", apply_then_add)
  response = client.delete(f"/api/projects/{project_id}/file?path=web", headers=mo)
  assert response.status_code == 409, response.text
  detail = response.json()["detail"]
  assert (detail["code"], detail["remaining"], detail["removed"]) == ("folder_partly_deleted", ["web/new.md"], 1)
  assert "web/new.md" in detail["message"]
  assert (root / "web" / "new.md").read_text() == "written meanwhile\n"
  assert not (root / "web" / "index.html").exists()
  rows = _rows(db, project_id)
  assert [row.path for row in rows if row.kind == "path_deleted"] == ["web/index.html"]


def _edit_once_after_keeping(monkeypatch, target: Path, text: str) -> None:
  """A direct write to ``target`` right after the write path kept its copy
  (and before it removes it): what an agent or the terminal can do, since
  neither takes the project's locks."""
  real = project_versions.keep_file
  done = []

  def keep_then_edit(project_id, path):
    kept = real(project_id, path)
    if path == target and not done:
      done.append(True)
      target.write_text(text)
    return kept

  monkeypatch.setattr(project_versions, "keep_file", keep_then_edit)


def test_a_folder_delete_never_removes_an_edit_made_after_its_copy_was_kept(client, auth, db, monkeypatch):
  """What a delete removes is the version it kept: an edit landing in
  between stays, untouched, with its folder, and the answer says so."""
  project_id, mo, root = _shared_file(client, auth, db)
  (root / "web").mkdir()
  (root / "web" / "index.html").write_text("<p>hi</p>\n")
  (root / "web" / "notes.md").write_text("first\n")
  _edit_once_after_keeping(monkeypatch, root / "web" / "notes.md", "edited meanwhile\n")
  response = client.delete(f"/api/projects/{project_id}/file?path=web", headers=mo)
  assert response.status_code == 409, response.text
  detail = response.json()["detail"]
  assert (detail["code"], detail["remaining"], detail["removed"]) == ("folder_partly_deleted", ["web/notes.md"], 1)
  assert (root / "web" / "notes.md").read_text() == "edited meanwhile\n"
  assert not (root / "web" / "index.html").exists()
  assert [row.path for row in _rows(db, project_id) if row.kind == "path_deleted"] == ["web/index.html"]


def test_a_file_delete_never_removes_an_edit_made_after_its_copy_was_kept(client, auth, db, monkeypatch):
  project_id, mo, root = _shared_file(client, auth, db, "first\n")
  _edit_once_after_keeping(monkeypatch, root / "notes.txt", "edited meanwhile\n")
  before = len(_rows(db, project_id))
  response = client.delete(f"/api/projects/{project_id}/file?path=notes.txt", headers=mo)
  assert response.status_code == 409, response.text
  assert response.json()["detail"]["code"] == "changed_meanwhile"
  assert (root / "notes.txt").read_text() == "edited meanwhile\n"
  assert len(_rows(db, project_id)) == before


def test_a_member_folder_delete_leaves_a_file_that_grew_after_the_scan_and_removes_the_rest(
  client, auth, db, monkeypatch,
):
  """A file changed after the scan, here grown past a version, is left out
  and stays; the other files and the dependency folders go."""
  project_id, mo, root = _shared_file(client, auth, db)
  (root / "web" / "node_modules" / "dep").mkdir(parents=True)
  (root / "web" / "index.html").write_text("<p>hi</p>\n")
  (root / "web" / "clip.txt").write_text("small\n")
  (root / "web" / "node_modules" / "dep" / "index.js").write_text("module.exports = 1\n")
  monkeypatch.setattr(project_versions, "MAX_VERSION_BYTES", 32)
  real = pm.apply_changes

  def grow_then_apply(**kwargs):
    (root / "web" / "clip.txt").write_bytes(b"x" * 64)  # after the scan, before the decision
    return real(**kwargs)

  monkeypatch.setattr(pm, "apply_changes", grow_then_apply)
  response = client.delete(f"/api/projects/{project_id}/file?path=web", headers=mo)
  assert response.status_code == 409, response.text
  assert response.json()["detail"]["remaining"] == ["web/clip.txt"]
  assert (root / "web" / "clip.txt").read_bytes() == b"x" * 64
  assert not (root / "web" / "index.html").exists() and not (root / "web" / "node_modules").exists()


def _attempt_files(project_id) -> list[Path]:
  """What write attempts left in their folders beside the store."""
  aside = project_versions._project_dir(project_id) / project_versions.ASIDE_DIRNAME
  return [path for path in aside.rglob("*") if path.is_file()]


@pytest.mark.parametrize("newcomer", ["folder", "file"])
def test_a_failed_delete_never_puts_an_original_back_over_what_took_its_place(
  client, auth, db, monkeypatch, caplog, newcomer,
):
  """When a changeset fails and something took a removed file's place
  meanwhile (a folder, or a file written directly), rollback leaves that
  newcomer as it is. The original is not thrown away either: it stays in
  the attempt's folder, named in the log, until the store's sweep removes
  it after the grace, and the failure says the rollback was incomplete."""
  project_id, _mo, root = _shared_file(client, auth, db)
  (root / "media").mkdir()
  (root / "media" / "clip.bin").write_bytes(b"x" * 64)
  monkeypatch.setattr(project_versions, "MAX_VERSION_BYTES", 32)

  def take_the_name_and_fail(*_args, **_kwargs):
    if newcomer == "folder":
      (root / "media" / "clip.bin").mkdir()
    else:
      (root / "media" / "clip.bin").write_text("written meanwhile\n")
    raise RuntimeError("recording failed")

  monkeypatch.setattr(project_writes, "_record", take_the_name_and_fail)
  with pytest.raises(project_writes.RollbackIncomplete) as failed:
    pm.remove_folder(project_id=project_id, root=root, path="media", actor_key="owner", display_name="Owner")
  assert failed.value.paths == ["media/clip.bin"]
  if newcomer == "file":
    assert (root / "media" / "clip.bin").read_text() == "written meanwhile\n"
  else:
    assert (root / "media" / "clip.bin").is_dir()
  [kept] = _attempt_files(project_id)
  assert kept.read_bytes() == b"x" * 64
  assert str(kept.parent) in caplog.text
  project_versions.sweep()
  assert kept.read_bytes() == b"x" * 64
  project_versions.sweep(now=time.time() + project_versions.UNREFERENCED_GRACE_S + 60)
  assert not kept.exists()


def test_a_folder_delete_whose_rollback_is_incomplete_is_not_started_again(client, auth, db, monkeypatch):
  """A changeset that met an edit while landing is normally started again;
  one that could not be wholly put back is reported as it is instead, with
  what took the original's place left standing."""
  project_id, mo, root = _shared_file(client, auth, db)
  (root / "web").mkdir()
  (root / "web" / "a.md").write_text("a\n")
  (root / "web" / "b.md").write_text("b\n")
  real_take = project_versions.Attempt.take
  taken = []

  # Whichever file the scan found first: the folder's order is the file
  # system's.
  def take_then_interfere(self, path):
    slot = real_take(self, path)
    taken.append(path.name)
    if len(taken) == 1:
      path.write_text(f"{path.stem} written meanwhile\n")  # takes the removed file's name
      other = root / "web" / ({"a.md", "b.md"} - {path.name}).pop()
      other.write_text(f"{other.stem} edited meanwhile\n")  # and the next removal is stale
    return slot

  monkeypatch.setattr(project_versions.Attempt, "take", take_then_interfere)
  before = len(_rows(db, project_id))
  response = client.delete(f"/api/projects/{project_id}/file?path=web", headers=mo)
  assert response.status_code == 409, response.text
  first, second = taken[0].removesuffix(".md"), taken[1].removesuffix(".md")
  assert (response.json()["detail"]["code"], response.json()["detail"]["paths"]) == ("rollback_incomplete", [f"web/{first}.md"])
  assert sorted(taken) == ["a.md", "b.md"]  # one attempt only
  assert (root / "web" / f"{first}.md").read_text() == f"{first} written meanwhile\n"
  assert (root / "web" / f"{second}.md").read_text() == f"{second} edited meanwhile\n"
  assert [path.read_text() for path in _attempt_files(project_id)] == [f"{first}\n"]
  assert len(_rows(db, project_id)) == before


def test_a_later_attempt_never_discards_what_an_earlier_one_could_not_put_back(client, auth, db, monkeypatch):
  """Each attempt has its own folder, even when a request is retried with
  the same changeset id: a later attempt that succeeds cleans up only what
  it took, never the original an earlier attempt still holds."""
  project_id, _mo, root = _shared_file(client, auth, db)
  (root / "old.md").write_text("only copy\n")
  (root / "other.md").write_text("other\n")
  real_record = project_writes._record

  def take_the_name_and_fail(*_args, **_kwargs):
    (root / "old.md").mkdir()
    raise RuntimeError("recording failed")

  monkeypatch.setattr(project_writes, "_record", take_the_name_and_fail)
  with pytest.raises(project_writes.RollbackIncomplete):
    pm.apply_changes(
      project_id=project_id, root=root, actor_key="owner", display_name="Owner", txn_id="one-request",
      changes=[pm.Change(path="old.md", content=None, base_revision=_rev("only copy\n"))],
    )
  monkeypatch.setattr(project_writes, "_record", real_record)
  pm.apply_changes(
    project_id=project_id, root=root, actor_key="owner", display_name="Owner", txn_id="one-request",
    changes=[pm.Change(path="other.md", content=None, base_revision=_rev("other\n"))],
  )
  assert not (root / "other.md").exists()
  assert [path.read_text() for path in _attempt_files(project_id)] == ["only copy\n"]


def test_a_delete_never_removes_a_newer_file_than_the_one_it_decided_on(client, auth, db, monkeypatch):
  """The version a removal was decided on travels to the write: a file
  edited between the decision and the write (only a direct write can) is
  neither kept-and-removed nor recorded; it stays as it is."""
  project_id, mo, root = _shared_file(client, auth, db, "first\n")
  real = project_writes.land_many

  def edit_then_land(writes, *args, **kwargs):
    (root / "notes.txt").write_text("edited meanwhile\n")
    return real(writes, *args, **kwargs)

  monkeypatch.setattr(project_writes, "land_many", edit_then_land)
  before = len(_rows(db, project_id))
  response = client.delete(f"/api/projects/{project_id}/file?path=notes.txt", headers=mo)
  assert response.status_code == 409, response.text
  assert response.json()["detail"]["code"] == "changed_meanwhile"
  assert (root / "notes.txt").read_text() == "edited meanwhile\n"
  assert len(_rows(db, project_id)) == before


def test_a_delete_never_removes_a_folder_put_in_place_of_the_file_it_decided_on(client, auth, db, monkeypatch):
  """A removal acts only on the regular file it was decided on: a folder
  put at that path after its copy was kept goes back untouched, with
  everything in it, and nothing is recorded."""
  project_id, mo, root = _shared_file(client, auth, db, "first\n")
  real = project_versions.keep_file

  def keep_then_swap(project, path):
    kept = real(project, path)
    if path == root / "notes.txt" and path.is_file():
      path.unlink()
      path.mkdir()
      (path / "inside.md").write_text("not a copy anywhere\n")
    return kept

  monkeypatch.setattr(project_versions, "keep_file", keep_then_swap)
  before = len(_rows(db, project_id))
  response = client.delete(f"/api/projects/{project_id}/file?path=notes.txt", headers=mo)
  assert response.status_code == 409, response.text
  assert response.json()["detail"]["code"] == "changed_meanwhile"
  assert (root / "notes.txt" / "inside.md").read_text() == "not a copy anywhere\n"
  assert len(_rows(db, project_id)) == before
  assert _attempt_files(project_id) == []


def test_a_failed_move_never_removes_a_file_it_did_not_write_at_its_new_name(client, auth, db, monkeypatch):
  """Rollback undoes only what landed: a move stopped at its old path
  (edited meanwhile) never wrote its new name, so a file written there
  directly in between stays."""
  project_id, _mo, root = _shared_file(client, auth, db, "first\n")
  real = project_versions.keep_file

  def keep_then_interfere(project, path):
    kept = real(project, path)
    if path == root / "notes.txt" and not (root / "renamed.txt").exists():
      (root / "renamed.txt").write_text("written directly\n")
      path.write_text("edited meanwhile\n")
    return kept

  monkeypatch.setattr(project_versions, "keep_file", keep_then_interfere)
  with pytest.raises(project_writes.ChangedMeanwhile):
    pm.apply_changes(
      project_id=project_id, root=root, actor_key="owner", display_name="Owner",
      changes=[pm.Change(path="renamed.txt", content=b"first\n", base_revision=_rev("first\n"),
                         from_path="notes.txt")],
    )
  assert (root / "renamed.txt").read_text() == "written directly\n"
  assert (root / "notes.txt").read_text() == "edited meanwhile\n"


def test_a_folder_delete_never_removes_a_file_put_in_place_of_a_dependency_folder(client, auth, db, monkeypatch):
  """A dependency folder is removed without copies only while it is the
  folder the scan found: a file put at its path since stays, and the
  answer says the folder was only partly deleted."""
  project_id, mo, root = _shared_file(client, auth, db)
  (root / "web" / "node_modules" / "dep").mkdir(parents=True)
  (root / "web" / "index.html").write_text("<p>hi</p>\n")
  real = pm._remove_files

  def remove_then_swap(*args, **kwargs):
    removed = real(*args, **kwargs)
    shutil.rmtree(root / "web" / "node_modules")
    (root / "web" / "node_modules").write_text("written meanwhile\n")
    return removed

  monkeypatch.setattr(pm, "_remove_files", remove_then_swap)
  response = client.delete(f"/api/projects/{project_id}/file?path=web", headers=mo)
  assert response.status_code == 409, response.text
  detail = response.json()["detail"]
  assert (detail["code"], detail["remaining"]) == ("folder_partly_deleted", ["web/node_modules"])
  assert (root / "web" / "node_modules").read_text() == "written meanwhile\n"
  assert not (root / "web" / "index.html").exists()


@pytest.mark.parametrize("selected", ["web/node_modules", "web/node_modules/dep"])
def test_a_selected_dependency_folder_a_file_took_the_place_of_before_the_scan_stays(
  client, auth, db, monkeypatch, selected,
):
  """Between the route's check that the path is a folder and the scan, a
  file takes the selected dependency folder's place: the scan sees a file,
  not the folder approved for removal, and leaves it, reporting it."""
  project_id, _mo, root = _shared_file(client, auth, db)
  (root / "web" / "node_modules" / "dep").mkdir(parents=True)
  (root / "web" / "node_modules" / "dep" / "index.js").write_text("module.exports = 1\n")
  real = pm._scan_folder

  def swap_then_scan(scan_root, folder):
    shutil.rmtree(folder)
    folder.write_text("written meanwhile\n")
    return real(scan_root, folder)

  monkeypatch.setattr(pm, "_scan_folder", swap_then_scan)
  response = client.delete(f"/api/projects/{project_id}/file?path={selected}", headers=auth)
  assert response.status_code == 409, response.text
  detail = response.json()["detail"]
  assert (detail["code"], detail["remaining"]) == ("folder_partly_deleted", [selected])
  assert (root / selected).read_text() == "written meanwhile\n"


def test_a_listed_dependency_folder_a_file_took_the_place_of_before_its_look_stays(client, auth, db, monkeypatch):
  """A dependency folder inside the deleted folder, listed as a folder, is a
  file by the time the scan looks at it: it stays, untouched and reported,
  while the rest of the folder goes."""
  project_id, mo, root = _shared_file(client, auth, db)
  (root / "web" / "node_modules" / "dep").mkdir(parents=True)
  (root / "web" / "index.html").write_text("<p>hi</p>\n")
  real_walk = os.walk
  swapped = []

  def walk_then_swap(top, *args, **kwargs):
    for at, dirs, files in real_walk(top, *args, **kwargs):
      if Path(at) == root / "web" and "node_modules" in dirs and not swapped:
        shutil.rmtree(root / "web" / "node_modules")
        (root / "web" / "node_modules").write_text("written meanwhile\n")
        swapped.append(True)
      yield at, dirs, files

  monkeypatch.setattr(pm.os, "walk", walk_then_swap)
  response = client.delete(f"/api/projects/{project_id}/file?path=web", headers=mo)
  assert swapped
  assert response.status_code == 409, response.text
  detail = response.json()["detail"]
  assert (detail["code"], detail["remaining"]) == ("folder_partly_deleted", ["web/node_modules"])
  assert (root / "web" / "node_modules").read_text() == "written meanwhile\n"
  assert not (root / "web" / "index.html").exists()


@pytest.mark.parametrize("failure", ["raises", "path_taken"])
def test_a_file_put_in_place_of_a_dependency_folder_that_cannot_go_back_is_kept_and_named(
  client, auth, db, monkeypatch, failure,
):
  """A file put at a dependency folder's path after the scan is taken by the
  delete, and must go back. When it cannot (the move fails, or something
  took the path again), it is never discarded with the dependency folders
  the delete was approved to remove: it stays on the server, the answer
  names it, and the removals that landed are still reported."""
  project_id, mo, root = _shared_file(client, auth, db)
  (root / "web" / "node_modules" / "dep").mkdir(parents=True)
  (root / "web" / ".venv").mkdir(parents=True)
  (root / "web" / ".venv" / "lib.py").write_text("x = 1\n")
  (root / "web" / "index.html").write_text("<p>hi</p>\n")
  real = pm._remove_files

  def remove_then_swap(*args, **kwargs):
    removed = real(*args, **kwargs)
    shutil.rmtree(root / "web" / "node_modules")
    (root / "web" / "node_modules").write_text("written meanwhile\n")
    return removed

  def put_back_fails(self, slot, path):
    if failure == "raises":
      raise OSError(5, "Input/output error")
    return False

  monkeypatch.setattr(pm, "_remove_files", remove_then_swap)
  monkeypatch.setattr(project_versions.Attempt, "put_back", put_back_fails)
  response = client.delete(f"/api/projects/{project_id}/file?path=web", headers=mo)
  assert response.status_code == 409, response.text
  detail = response.json()["detail"]
  assert detail["code"] == "folder_partly_deleted"
  assert detail["stranded"] == ["web/node_modules"]
  assert "web/node_modules" in detail["message"] and "kept on the server" in detail["message"]
  assert detail["removed"] == 1
  assert not (root / "web" / "index.html").exists()
  # The approved dependency folder is gone; the only copy of the newcomer is kept.
  assert not (root / "web" / ".venv").exists()
  kept = [path for path in (project_versions._project_dir(project_id) / project_versions.ASIDE_DIRNAME).rglob("*")
          if path.is_file() and path.read_text() == "written meanwhile\n"]
  assert len(kept) == 1
  assert not any(path.name == "lib.py" for path in kept[0].parent.rglob("*"))


def test_a_member_folder_delete_leaves_a_file_that_grew_after_the_decision_and_removes_the_rest(
  client, auth, db, monkeypatch,
):
  """A file that grows past a version after the removals were decided,
  before the write, stops that attempt with nothing changed; the next one
  leaves it out, and the rest goes. No whole copy of it is left behind."""
  project_id, mo, root = _shared_file(client, auth, db)
  (root / "web" / "node_modules" / "dep").mkdir(parents=True)
  (root / "web" / "index.html").write_text("<p>hi</p>\n")
  (root / "web" / "clip.txt").write_text("small\n")
  (root / "web" / "node_modules" / "dep" / "index.js").write_text("module.exports = 1\n")
  monkeypatch.setattr(project_versions, "MAX_VERSION_BYTES", 32)
  real = project_writes.land_many

  def grow_then_land(writes, *args, **kwargs):
    (root / "web" / "clip.txt").write_bytes(b"x" * 64)
    return real(writes, *args, **kwargs)

  monkeypatch.setattr(project_writes, "land_many", grow_then_land)
  response = client.delete(f"/api/projects/{project_id}/file?path=web", headers=mo)
  assert response.status_code == 409, response.text
  assert response.json()["detail"]["remaining"] == ["web/clip.txt"]
  assert (root / "web" / "clip.txt").read_bytes() == b"x" * 64
  assert not (root / "web" / "index.html").exists() and not (root / "web" / "node_modules").exists()
  assert _originals_kept(project_id) == []


@pytest.mark.parametrize("selected", ["web/node_modules", "web/node_modules/dep"])
def test_a_dependency_folder_selected_itself_is_removed_without_copies_or_a_count(
  client, auth, db, monkeypatch, selected,
):
  project_id, mo, root = _shared_file(client, auth, db)
  dep = root / "web" / "node_modules" / "dep"
  dep.mkdir(parents=True)
  for name in ("a.js", "b.js", "c.js"):
    (dep / name).write_text(f"// {name}\n")
  monkeypatch.setattr(pm, "MEMBER_FOLDER_DELETE_MAX", 2)
  response = client.delete(f"/api/projects/{project_id}/file?path={selected}", headers=mo)
  assert response.status_code == 200, response.text
  assert not (root / selected).exists()
  assert project_versions.read(project_id, _rev("// a.js\n")) is None
  rows = _rows(db, project_id)
  assert [row.path for row in rows if row.kind == "path_deleted"] == [selected]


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


@pytest.fixture
def other_filesystem(tmp_path):
  """A folder on another filesystem than the projects (a real one: renames
  between them fail with ``EXDEV``), for the version store."""
  for base in (Path("/dev/shm"), Path(tempfile.gettempdir()), Path("/tmp")):
    try:
      if base.is_dir() and os.access(base, os.W_OK) and base.stat().st_dev != tmp_path.stat().st_dev:
        folder = Path(tempfile.mkdtemp(dir=base, prefix="store-"))
        break
    except OSError:
      continue
  else:
    pytest.skip("no second filesystem to keep the store on")
  yield folder
  shutil.rmtree(folder, ignore_errors=True)


def _store_on(monkeypatch, folder: Path, root: Path) -> None:
  from app import resource_pressure
  if folder.stat().st_dev == root.stat().st_dev:
    pytest.skip("the projects are on the store's other filesystem")
  monkeypatch.setattr(project_versions, "_store_root", lambda: folder)
  monkeypatch.setattr(resource_pressure, "disk_status", lambda _data_dir: {
    "facts": {"free_bytes": 10**9}, "pressure": {"state": "normal", "constrained_below_bytes": 100},
  })


def _fail_recording(monkeypatch):
  def unavailable(*_args, **_kwargs):
    raise RuntimeError("database unavailable")

  monkeypatch.setattr(project_writes, "_record", unavailable)


@pytest.mark.parametrize("large", [True, False])
def test_a_failed_overwrite_puts_the_original_back_when_the_store_is_on_another_filesystem(
    client, auth, db, monkeypatch, other_filesystem, large):
  # Both ways across: the file the attempt published is taken back on the
  # project's filesystem, and the original (a large one copied into the
  # store, or a small one's kept version) comes back from the store's.
  project_id = _project(client, auth)
  if large:
    target, original, revision = _large_file(db, project_id, monkeypatch, mode=0o755)
  else:
    target = _root(db, project_id) / "data" / "run.sh"
    target.parent.mkdir(exist_ok=True)
    original = b"echo hi\n"
    target.write_bytes(original)
    target.chmod(0o755)
    revision = _rev_bytes(original)
  _store_on(monkeypatch, other_filesystem, target)
  _fail_recording(monkeypatch)
  with pytest.raises(RuntimeError, match="database unavailable"):
    _apply(db, project_id, pm.Change(path=f"data/{target.name}", content=b"small\n", base_revision=revision))
  assert target.read_bytes() == original and target.stat().st_mode & 0o777 == 0o755
  assert sorted(os.listdir(target.parent)) == [target.name]  # nothing left beside it
  assert _originals_kept(project_id) == []
  assert not any((project_versions._project_dir(project_id) / project_versions.ASIDE_DIRNAME).glob("*"))


@pytest.mark.parametrize("change", ["delete", "move"])
def test_a_failed_delete_or_move_puts_the_file_back_when_the_store_is_on_another_filesystem(
    client, auth, db, monkeypatch, other_filesystem, change):
  project_id, _mo, root = _shared_file(client, auth, db)
  source = root / "notes.txt"
  source.chmod(0o755)
  text = source.read_bytes()
  _store_on(monkeypatch, other_filesystem, root)
  _fail_recording(monkeypatch)
  moved = pm.Change(path="moved.txt", content=text, base_revision=_rev_bytes(text), from_path="notes.txt") \
    if change == "move" else pm.Change(path="notes.txt", content=None, base_revision=_rev_bytes(text))
  with pytest.raises(RuntimeError, match="database unavailable"):
    _apply(db, project_id, moved)
  assert source.read_bytes() == text and source.stat().st_mode & 0o777 == 0o755
  assert not (root / "moved.txt").exists()
  assert not [name for name in os.listdir(root) if name.endswith(".tmp")]


def _names_taken_beside(monkeypatch, target: Path) -> Path:
  """Someone else's file holds the first temp name a copy beside ``target``
  would use: the next random name ``tempfile`` offers there."""
  import tempfile as tempfile_module
  theirs = target.with_name(f".{target.name}.aaaaaaaa.tmp")
  theirs.write_bytes(b"someone else's\n")
  random_names = tempfile_module._get_candidate_names()

  def names():
    # The temp file tries the taken name first; the rest are random, as usual.
    yield "aaaaaaaa"
    yield from random_names

  monkeypatch.setattr(tempfile_module, "_get_candidate_names", names)
  return theirs


def _held(project_id) -> list[Path]:
  """What write attempts hold on the projects' volume when the store is on
  another one: in the hidden folder at the top of the data folder."""
  from app.config import get_settings
  holding = Path(get_settings().data_dir).resolve() / project_versions.HOLDING_DIRNAME / project_id
  return [path for path in holding.rglob("*") if path.is_file()]


def test_a_copy_put_back_across_filesystems_is_made_in_the_attempts_own_folder(
    client, auth, db, monkeypatch, other_filesystem):
  # The rollback's copy of the original (from the store's filesystem) is
  # made in the attempt's own folder on the project's filesystem, never
  # beside the file, and moves in from there.
  project_id = _project(client, auth)
  root = _root(db, project_id)
  target = root / "data" / "run.sh"
  target.parent.mkdir(exist_ok=True)
  target.write_bytes(b"echo hi\n")
  _store_on(monkeypatch, other_filesystem, target)
  moved_in, real = [], project_versions._rename_without_replacing

  def watch(source, dest):
    moved_in.append(Path(source))
    return real(source, dest)

  monkeypatch.setattr(project_versions, "_rename_without_replacing", watch)
  _fail_recording(monkeypatch)
  with pytest.raises(RuntimeError, match="database unavailable"):
    _apply(db, project_id, pm.Change(path="data/run.sh", content=b"small\n", base_revision=_rev_bytes(b"echo hi\n")))
  assert target.read_bytes() == b"echo hi\n"
  assert sorted(os.listdir(target.parent)) == [target.name]
  assert moved_in and all(root not in source.parents for source in moved_in)
  assert _held(project_id) == []


def test_a_large_original_restored_across_filesystems_never_writes_into_a_file_it_did_not_create(
    client, auth, db, monkeypatch, other_filesystem):
  project_id = _project(client, auth)
  target, big, revision = _large_file(db, project_id, monkeypatch, mode=0o755)
  _store_on(monkeypatch, other_filesystem, target)
  _apply(db, project_id, pm.Change(path="data/big.csv", content=b"small\n", base_revision=revision))
  original = _original(db, project_id, "data/big.csv")
  theirs = _names_taken_beside(monkeypatch, target)
  project_versions.restore_original(project_id, original, target)
  assert target.read_bytes() == big and target.stat().st_mode & 0o777 == 0o755
  assert theirs.read_bytes() == b"someone else's\n"
  assert original.read_bytes() == big  # on another volume, the backup stays


def test_an_original_that_cannot_go_back_is_held_outside_the_project_through_renames_until_swept(
    client, auth, db, monkeypatch, other_filesystem):
  # A delete whose file could not go back (something took its name) holds
  # the original in its own folder on the project's filesystem, outside the
  # project: renaming the folder it came from changes nothing. The sweep
  # removes it after the grace, and when that removal fails, the next
  # sweep tries again.
  project_id, _mo, root = _shared_file(client, auth, db)
  (root / "media").mkdir()
  (root / "media" / "clip.bin").write_bytes(b"x" * 64)
  _store_on(monkeypatch, other_filesystem, root)

  def take_the_name_and_fail(*_args, **_kwargs):
    (root / "media" / "clip.bin").write_text("written meanwhile\n")
    raise RuntimeError("recording failed")

  monkeypatch.setattr(project_writes, "_record", take_the_name_and_fail)
  with pytest.raises(project_writes.RollbackIncomplete):
    _apply(db, project_id, pm.Change(path="media/clip.bin", content=None, base_revision=_rev_bytes(b"x" * 64)))
  [kept] = _held(project_id)
  assert kept.read_bytes() == b"x" * 64
  assert sorted(path.name for path in (root / "media").iterdir()) == ["clip.bin"]
  (root / "media").rename(root / "assets")
  project_versions.sweep()
  assert kept.read_bytes() == b"x" * 64  # within the grace
  later = time.time() + project_versions.UNREFERENCED_GRACE_S + 60
  real, failures = shutil.rmtree, []

  def fail_once(path, *args, **kwargs):
    if not failures and Path(path).parent.name == project_id:
      failures.append(path)
      raise PermissionError("busy")
    return real(path, *args, **kwargs)

  monkeypatch.setattr(project_versions.shutil, "rmtree", fail_once)
  project_versions.sweep(now=later)
  assert failures and kept.read_bytes() == b"x" * 64  # not removed: tried again next time
  project_versions.sweep(now=later)
  assert not kept.exists() and _held(project_id) == []
  assert (root / "assets" / "clip.bin").read_text() == "written meanwhile\n"


@pytest.mark.parametrize("store", ["same filesystem", "another filesystem"])
@pytest.mark.parametrize("change", ["delete", "move"])
def test_a_check_that_fails_after_a_file_was_taken_puts_it_back(
    client, auth, db, monkeypatch, request, store, change):
  # Once a delete or move has taken a file, everything after it (here: the
  # check of what was taken) failing puts the file back where it was.
  project_id, _mo, root = _shared_file(client, auth, db)
  source = root / "notes.txt"
  text = source.read_bytes()
  if store == "another filesystem":
    _store_on(monkeypatch, request.getfixturevalue("other_filesystem"), root)
  real = project_writes.workspace_files.file_revision

  def unreadable_when_taken(path, *args, **kwargs):
    if root not in Path(path).parents:
      raise OSError(5, "Input/output error", str(path))
    return real(path, *args, **kwargs)

  monkeypatch.setattr(project_writes.workspace_files, "file_revision", unreadable_when_taken)
  moved = pm.Change(path="moved.txt", content=text, base_revision=_rev_bytes(text), from_path="notes.txt") \
    if change == "move" else pm.Change(path="notes.txt", content=None, base_revision=_rev_bytes(text))
  with pytest.raises(OSError, match="Input/output error"):
    _apply(db, project_id, moved)
  assert source.read_bytes() == text and not (root / "moved.txt").exists()
  assert _held(project_id) == []
  assert not list((project_versions._project_dir(project_id) / project_versions.ASIDE_DIRNAME).rglob("*.txt"))


def test_a_file_on_a_volume_with_no_room_outside_the_project_is_never_moved(client, auth, db, monkeypatch):
  # The project's folder is a volume of its own: the only place on it is
  # inside the project, so nothing there is moved for a delete (it fails,
  # and changes nothing) or a folder delete (what it would take stays).
  project_id, _mo, root = _shared_file(client, auth, db)
  (root / "web").mkdir()
  (root / "web" / "link").symlink_to("../notes.txt")
  real = project_versions._device

  def own_volume(path):
    found = Path(os.path.realpath(path))
    return -1 if found == root or root in found.parents else real(path)

  monkeypatch.setattr(project_versions, "_device", own_volume)
  text = (root / "notes.txt").read_bytes()
  with pytest.raises(OSError, match="no place outside the project"):
    _apply(db, project_id, pm.Change(path="notes.txt", content=None, base_revision=_rev_bytes(text)))
  assert (root / "notes.txt").read_bytes() == text
  removal = pm.remove_folder(project_id=project_id, root=root, path="web", actor_key="owner", display_name="Owner")
  assert removal.remaining == ["web/link"] and removal.stranded == []
  assert os.readlink(root / "web" / "link") == "../notes.txt"
  assert not [name for name in os.listdir(root) if name.startswith(".project")]


@pytest.mark.parametrize("change", ["overwrite", "create", "move", "large overwrite"])
def test_a_write_on_a_volume_with_no_room_outside_the_project_is_refused_before_it_changes_anything(
    client, auth, db, monkeypatch, other_filesystem, change):
  # The project's folder is a volume of its own and the store is on another:
  # nothing the attempt published there could be taken back, so a save, a
  # new file or a move is refused before anything is written, and so never
  # left in place by a failed record.
  project_id, _mo, root = _shared_file(client, auth, db)
  if change == "large overwrite":
    target, before, revision = _large_file(db, project_id, monkeypatch)
    path = target.relative_to(root).as_posix()
  else:
    target, path = root / "notes.txt", "notes.txt"
    before = target.read_bytes()
    revision = _rev_bytes(before)
  _store_on(monkeypatch, other_filesystem, root)
  real = project_versions._device

  def own_volume(folder):
    found = Path(os.path.realpath(folder))
    return -1 if found == root or root in found.parents else real(folder)

  monkeypatch.setattr(project_versions, "_device", own_volume)
  _fail_recording(monkeypatch)
  rows = len(_rows(db, project_id))
  changes = {
    "overwrite": pm.Change(path=path, content=b"replacement\n", base_revision=revision),
    "large overwrite": pm.Change(path=path, content=b"replacement\n", base_revision=revision),
    "create": pm.Change(path="new/fresh.txt", content=b"fresh\n", base_revision=None),
    "move": pm.Change(path="moved.txt", content=before, base_revision=revision, from_path=path),
  }
  with pytest.raises(OSError, match="no place outside the project"):
    _apply(db, project_id, changes[change])
  assert target.read_bytes() == before
  assert not (root / "new").exists() and not (root / "moved.txt").exists()
  assert len(_rows(db, project_id)) == rows
  assert _originals_kept(project_id) == []
  assert not [name for name in os.listdir(target.parent) if name.endswith(".tmp")]


@pytest.mark.parametrize("change", ["overwrite", "create", "move", "large overwrite"])
def test_a_write_on_a_mount_a_rename_cannot_leave_is_refused_before_it_changes_anything(
    client, auth, db, monkeypatch, change):
  # The project's folder is a separate mount of the store's filesystem (a
  # bind mount): the same device, yet no rename crosses it. Only a real
  # rename shows that, so the attempt makes one before anything changes,
  # and the change is refused with nothing written.
  project_id, _mo, root = _shared_file(client, auth, db)
  if change == "large overwrite":
    target, before, revision = _large_file(db, project_id, monkeypatch)
    path = target.relative_to(root).as_posix()
  else:
    target, path = root / "notes.txt", "notes.txt"
    before = target.read_bytes()
    revision = _rev_bytes(before)
  real = os.rename

  def inside(name):
    found = Path(os.path.realpath(name))
    return found == root or root in found.parents

  def across_the_mount(source, dest, *args, **kwargs):
    if inside(source) != inside(Path(dest).parent):
      raise OSError(18, "Invalid cross-device link", str(dest))
    return real(source, dest, *args, **kwargs)

  monkeypatch.setattr(os, "rename", across_the_mount)
  _fail_recording(monkeypatch)
  rows = len(_rows(db, project_id))
  changes = {
    "overwrite": pm.Change(path=path, content=b"replacement\n", base_revision=revision),
    "large overwrite": pm.Change(path=path, content=b"replacement\n", base_revision=revision),
    "create": pm.Change(path="new/fresh.txt", content=b"fresh\n", base_revision=None),
    "move": pm.Change(path="moved.txt", content=before, base_revision=revision, from_path=path),
  }
  with pytest.raises(OSError, match="no place outside the project"):
    _apply(db, project_id, changes[change])
  assert target.read_bytes() == before
  assert not (root / "new").exists() and not (root / "moved.txt").exists()
  assert len(_rows(db, project_id)) == rows
  assert _originals_kept(project_id) == []
  assert not [name for name in os.listdir(target.parent) if name.endswith(".tmp")]
  assert not [name for name in os.listdir(root) if name.endswith(".tmp")]


def test_deletes_and_moves_land_when_the_store_is_on_another_filesystem(
    client, auth, db, monkeypatch, other_filesystem):
  project_id, _mo, root = _shared_file(client, auth, db)
  (root / "old.md").write_text("old\n")
  (root / "web").mkdir()
  (root / "web" / "a.md").write_text("a\n")
  (root / "web" / "link").symlink_to("a.md")
  _store_on(monkeypatch, other_filesystem, root)
  _apply(db, project_id,
         pm.Change(path="notes.txt", content=None, base_revision=_rev("line 1\nline 2\nline 3\n")),
         pm.Change(path="new.md", content=b"old\n", base_revision=_rev("old\n"), from_path="old.md"))
  pm.remove_folder(project_id=project_id, root=root, path="web", actor_key="owner", display_name="Owner")
  assert not (root / "notes.txt").exists() and not (root / "old.md").exists()
  assert (root / "new.md").read_text() == "old\n"
  assert not os.path.lexists(root / "web")
  assert not [name for name in os.listdir(root) if name.endswith(".tmp")]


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


def test_a_sweep_goes_on_when_a_set_aside_folder_disappears_while_it_runs(client, auth, db, monkeypatch):
  """A changeset that settles removes its set-aside folder without the
  store's lock: a sweep that listed it carries on with the rest."""
  import shutil
  project_id = _project(client, auth)
  orphan = project_versions.keep(project_id, b"orphan\n")
  long_ago = time.time() - project_versions.UNREFERENCED_GRACE_S - 60
  os.utime(project_versions._blob_path(project_id, orphan), (long_ago, long_ago))
  aside = project_versions._project_dir(project_id) / project_versions.ASIDE_DIRNAME
  for txn in ("old-a", "old-b"):
    (aside / txn).mkdir(parents=True)
    os.utime(aside / txn, (long_ago, long_ago))
  real = shutil.rmtree

  def settle_everything_else_too(path, *args, **kwargs):
    if Path(path).parent == aside:
      real(aside, ignore_errors=True)  # the other changeset settled meanwhile
      return None
    return real(path, *args, **kwargs)

  monkeypatch.setattr(project_versions.shutil, "rmtree", settle_everything_else_too)
  assert project_versions.sweep().removed == 1
  assert project_versions.read(project_id, orphan) is None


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
