"""A project's past, read-only (``project_history``): each file's changes and
the versions they kept, so a deleted or earlier file can be written back."""

from datetime import timedelta
from urllib.parse import urlsplit

from app import models


def _project(client, auth, name="History"):
  response = client.post("/api/projects", headers=auth, json={"name": name, "template_id": "blank"})
  assert response.status_code == 200, response.text
  return response.json()


def _save(client, headers, project_id, path, content, expected):
  response = client.put(
    f"/api/projects/{project_id}/file?path={path}", headers=headers,
    json={"content": content, "expected_revision": expected},
  )
  return response


def _saved(client, headers, project_id, path, content, expected=None):
  response = _save(client, headers, project_id, path, content, expected)
  assert response.status_code == 200, response.text
  return response.json()["revision"]


def _delete(client, headers, project_id, path):
  response = client.delete(f"/api/projects/{project_id}/file?path={path}", headers=headers)
  assert response.status_code in (200, 204), response.text


def _history(client, headers, project_id, path=""):
  response = client.get(f"/api/projects/{project_id}/history", headers=headers, params={"path": path})
  assert response.status_code == 200, response.text
  return response.json()


def _version(client, headers, project_id, revision, path):
  return client.get(f"/api/projects/{project_id}/versions/{revision}", headers=headers, params={"path": path})


def _join(client, auth, project_id):
  invite = client.post(f"/api/projects/{project_id}/invites", headers=auth, json={"invitee_name": "Sam"})
  assert invite.status_code == 200, invite.text
  joined = client.post("/api/projects/invites/redeem", json={
    "invite": urlsplit(invite.json()["join_url"]).fragment, "display_name": "Sam",
  })
  assert joined.status_code == 200, joined.text
  return {"Authorization": f"Bearer {joined.json()['access_token']}"}


def _age_changes(db, project_id, by=timedelta(seconds=5)):
  """Move the project's changes so far clearly before anything after."""
  for row in db.query(models.ProjectChange).filter(models.ProjectChange.project_id == project_id):
    row.created_at -= by
    row.seen_at = row.seen_at and row.seen_at - by
  db.commit()


def test_a_deleted_file_comes_back_from_the_version_its_delete_names(client, auth):
  project = _project(client, auth)
  first = _saved(client, auth, project["id"], "notes.md", "first draft\n")
  _saved(client, auth, project["id"], "notes.md", "second draft\n", expected=first)
  _delete(client, auth, project["id"], "notes.md")

  changes = _history(client, auth, project["id"], "notes.md")["changes"]
  assert [row["kind"] for row in changes] == ["path_deleted", "file_saved", "file_saved"]
  deleted = changes[0]
  kept = _version(client, auth, project["id"], deleted["base_revision"], "notes.md")
  assert kept.status_code == 200 and kept.content == b"second draft\n"
  # An earlier version is there too, named by the save that replaced it.
  assert _version(client, auth, project["id"], changes[1]["base_revision"], "notes.md").content == b"first draft\n"

  # Bringing it back is an ordinary save of that version.
  _saved(client, auth, project["id"], "notes.md", kept.text)
  assert client.get(f"/api/projects/{project['id']}/file?path=notes.md", headers=auth).json()["content"] == "second draft\n"


def test_a_folders_history_lists_the_files_deleted_inside_it(client, auth):
  project = _project(client, auth)
  for name in ("a.txt", "b.txt"):
    _saved(client, auth, project["id"], f"docs/{name}", name)
    _delete(client, auth, project["id"], f"docs/{name}")
  _saved(client, auth, project["id"], "docsextra.txt", "not in the folder")

  rows = _history(client, auth, project["id"], "docs")["changes"]
  assert {row["path"] for row in rows} == {"docs/a.txt", "docs/b.txt"}
  assert {row["path"] for row in rows if row["kind"] == "path_deleted"} == {"docs/a.txt", "docs/b.txt"}


def test_bringing_back_an_older_version_never_overwrites_an_edit_made_since(client, auth):
  project = _project(client, auth)
  first = _saved(client, auth, project["id"], "plan.md", "v1\n")
  second = _saved(client, auth, project["id"], "plan.md", "v2\n", expected=first)
  guest = _join(client, auth, project["id"])
  _saved(client, guest, project["id"], "plan.md", "v3 by Sam\n", expected=second)

  # The owner restores v1 against the version she last saw: refused, v3 stays.
  old = _version(client, auth, project["id"], first, "plan.md").text
  assert _save(client, auth, project["id"], "plan.md", old, second).status_code == 409
  assert client.get(f"/api/projects/{project['id']}/file?path=plan.md", headers=auth).json()["content"] == "v3 by Sam\n"


def test_a_member_sees_only_what_happened_since_they_joined(client, auth, db):
  project = _project(client, auth)
  secret = _saved(client, auth, project["id"], "private.txt", "removed before sharing\n")
  _delete(client, auth, project["id"], "private.txt")
  _age_changes(db, project["id"])
  guest = _join(client, auth, project["id"])
  later = _saved(client, guest, project["id"], "shared.txt", "after joining\n")

  assert _history(client, guest, project["id"], "private.txt")["changes"] == []
  assert _version(client, guest, project["id"], secret, "private.txt").status_code == 404
  assert [row["path"] for row in _history(client, guest, project["id"])["changes"]] == ["shared.txt"]
  assert _version(client, guest, project["id"], later, "shared.txt").content == b"after joining\n"
  # The owner keeps the whole past.
  assert _version(client, auth, project["id"], secret, "private.txt").status_code == 200


def test_a_version_is_read_only_at_a_path_whose_change_names_it(client, auth):
  project = _project(client, auth)
  revision = _saved(client, auth, project["id"], "a.txt", "only in a\n")
  _saved(client, auth, project["id"], "b.txt", "b\n")
  assert _version(client, auth, project["id"], revision, "a.txt").status_code == 200
  assert _version(client, auth, project["id"], revision, "b.txt").status_code == 404
  assert _version(client, auth, project["id"], "0" * 64, "a.txt").status_code == 404
  assert _version(client, auth, project["id"], "not-a-revision", "a.txt").status_code == 400


def test_history_pages_newest_first(client, auth, db, monkeypatch):
  from app import project_history
  monkeypatch.setattr(project_history, "PAGE", 2)
  project = _project(client, auth)
  revision = None
  for n in range(3):
    revision = _saved(client, auth, project["id"], "log.txt", f"{n}\n", expected=revision)
  page = _history(client, auth, project["id"], "log.txt")
  assert len(page["changes"]) == 2 and page["before"] is not None
  rest = client.get(
    f"/api/projects/{project['id']}/history", headers=auth, params={"path": "log.txt", "before": page["before"]},
  ).json()
  assert len(rest["changes"]) == 1 and rest["before"] is None
  assert page["changes"][0]["id"] > page["changes"][1]["id"] > rest["changes"][0]["id"]


def test_a_watcher_row_proves_to_a_member_only_the_version_it_left(client, auth, db):
  """The direct-edit watcher names as replaced what it last saw, which may
  have been gone before the member joined: that is no evidence for them."""
  from app import project_versions
  from app.project_activity import append_project_change
  from app.project_direct_edits import DIRECT_ACTOR, DIRECT_NAME
  from app.timeutil import now_naive_utc
  project = _project(client, auth)
  pid = project["id"]
  unseen = project_versions.keep(pid, b"replaced before Sam joined\n")
  guest = _join(client, auth, pid)
  left = project_versions.keep(pid, b"what the watcher found\n")
  append_project_change(
    db, project_id=pid, kind="file_saved", path="edited.txt", revision=left, base_revision=unseen,
    actor_key=DIRECT_ACTOR, display_name=DIRECT_NAME, seen_at=now_naive_utc(),
  )
  db.commit()

  [row] = _history(client, guest, pid, "edited.txt")["changes"]
  assert row["revision"] == left and row["base_revision"] is None
  assert _version(client, guest, pid, left, "edited.txt").status_code == 200
  assert _version(client, guest, pid, unseen, "edited.txt").status_code == 404
  # The owner's own past is all hers.
  assert _history(client, auth, pid, "edited.txt")["changes"][0]["base_revision"] == unseen
  assert _version(client, auth, pid, unseen, "edited.txt").status_code == 200


def test_a_member_brings_back_a_file_from_before_they_joined_that_was_deleted_since(client, auth, db):
  project = _project(client, auth)
  pid = project["id"]
  _saved(client, auth, pid, "readme.md", "written before Sam joined\n")
  _age_changes(db, pid)
  guest = _join(client, auth, pid)
  _delete(client, guest, pid, "readme.md")

  [deleted] = _history(client, guest, pid, "readme.md")["changes"]
  assert deleted["kind"] == "path_deleted" and deleted["base_revision"]
  kept = _version(client, guest, pid, deleted["base_revision"], "readme.md")
  assert kept.status_code == 200 and kept.content == b"written before Sam joined\n"
  _saved(client, guest, pid, "readme.md", kept.text)


def _move(client, headers, project_id, source, dest):
  response = client.post(
    f"/api/projects/{project_id}/move", headers=headers, json={"from_path": source, "to_path": dest},
  )
  assert response.status_code == 200, response.text


def _restore(client, headers, project_id, path, revision, expected):
  return client.post(f"/api/projects/{project_id}/restore", headers=headers, json={
    "path": path, "revision": revision, "expected_revision": expected,
  })


def test_a_version_gone_before_a_member_joined_stays_hidden_when_its_change_lands_after(client, auth, db, monkeypatch):
  """The write path changes the disk before it records the change, and
  someone can join in between: the version it replaced was gone by then."""
  from app import project_writes
  from app.database import SessionLocal
  from app.timeutil import now_naive_utc
  project = _project(client, auth)
  pid = project["id"]
  gone = _saved(client, auth, pid, "key.txt", "replaced before Sam joined\n")
  removed = _saved(client, auth, pid, "note.txt", "deleted before Sam joined\n")
  _age_changes(db, pid)
  guest = _join(client, auth, pid)
  record = project_writes._record

  def join_first(*args, **kwargs):
    with SessionLocal() as other:
      other.query(models.ProjectMember).filter_by(project_id=pid).update({"joined_at": now_naive_utc()})
      other.commit()
    return record(*args, **kwargs)

  monkeypatch.setattr(project_writes, "_record", join_first)
  _saved(client, auth, pid, "key.txt", "new\n", expected=gone)
  _delete(client, auth, pid, "note.txt")
  monkeypatch.setattr(project_writes, "_record", record)

  assert gone not in str(_history(client, guest, pid)) and removed not in str(_history(client, guest, pid))
  assert _version(client, guest, pid, gone, "key.txt").status_code == 404
  assert _version(client, guest, pid, removed, "note.txt").status_code == 404
  assert _restore(client, guest, pid, "note.txt", removed, None).status_code == 404
  assert _version(client, auth, pid, gone, "key.txt").status_code == 200


def test_a_folders_history_tells_names_apart_by_case(client, auth):
  project = _project(client, auth)
  pid = project["id"]
  _saved(client, auth, pid, "Guide/a.txt", "upper\n")
  _saved(client, auth, pid, "guide/b.txt", "lower\n")
  _saved(client, auth, pid, "guide/c.txt", "moved out\n")
  _move(client, auth, pid, "guide/c.txt", "elsewhere.txt")
  assert {row["path"] for row in _history(client, auth, pid, "Guide")["changes"]} == {"Guide/a.txt"}
  assert {row["path"] for row in _history(client, auth, pid, "guide")["changes"]} == {
    "guide/b.txt", "guide/c.txt", "elsewhere.txt",
  }


def test_a_file_keeps_its_past_when_its_folder_is_renamed(client, auth):
  project = _project(client, auth)
  pid = project["id"]
  first = _saved(client, auth, pid, "guide/a.txt", "one\n")
  second = _saved(client, auth, pid, "guide/a.txt", "two\n", expected=first)
  _saved(client, auth, pid, "guide/other.txt", "not this file\n")
  _move(client, auth, pid, "guide", "manual")
  _move(client, auth, pid, "manual", "handbook")
  third = _saved(client, auth, pid, "handbook/a.txt", "three\n", expected=second)

  rows = _history(client, auth, pid, "handbook/a.txt")["changes"]
  assert [(row["kind"], row["path"]) for row in rows] == [
    ("file_saved", "handbook/a.txt"), ("path_moved", "handbook"), ("path_moved", "manual"),
    ("file_saved", "guide/a.txt"), ("file_saved", "guide/a.txt"),
  ]
  assert _version(client, auth, pid, first, "handbook/a.txt").content == b"one\n"
  # Its old name says where the file went.
  assert _history(client, auth, pid, "guide/a.txt")["changes"][0]["path"] == "manual"
  assert _restore(client, auth, pid, "handbook/a.txt", first, third).status_code == 200


def test_a_past_stops_where_an_older_name_was_another_files(client, auth):
  project = _project(client, auth)
  pid = project["id"]
  other = _saved(client, auth, pid, "guide/a.txt", "an unrelated file\n")
  _delete(client, auth, pid, "guide/a.txt")
  mine = _saved(client, auth, pid, "guide/a.txt", "the file that moved\n")
  _move(client, auth, pid, "guide", "manual")
  after = _saved(client, auth, pid, "guide/a.txt", "a later file at the old name\n")

  named = str(_history(client, auth, pid, "manual/a.txt"))
  assert mine in named and other not in named and after not in named
  assert _version(client, auth, pid, other, "manual/a.txt").status_code == 404
  assert _version(client, auth, pid, after, "manual/a.txt").status_code == 404
  assert _version(client, auth, pid, other, "guide/a.txt").status_code == 200


def test_a_restore_lands_only_over_what_was_there_when_it_was_chosen(client, auth):
  project = _project(client, auth)
  pid = project["id"]
  wanted = _saved(client, auth, pid, "plan.md", "the plan\n")
  _delete(client, auth, pid, "plan.md")
  chosen = _history(client, auth, pid, "plan.md")
  assert chosen["current_revision"] is None
  newer = _saved(client, auth, pid, "plan.md", "someone else's new plan\n")

  assert _restore(client, auth, pid, "plan.md", wanted, chosen["current_revision"]).status_code == 409
  assert _history(client, auth, pid, "plan.md")["current_revision"] == newer
  back = _restore(client, auth, pid, "plan.md", wanted, newer)
  assert back.status_code == 200 and back.json()["revision"] == wanted
  # What must be there is always named.
  assert client.post(f"/api/projects/{pid}/restore", headers=auth, json={"path": "plan.md", "revision": wanted}).status_code == 422


def test_restoring_needs_edit_access(client, auth, db):
  project = _project(client, auth)
  pid = project["id"]
  guest = _join(client, auth, pid)
  first = _saved(client, auth, pid, "a.txt", "one\n")
  second = _saved(client, auth, pid, "a.txt", "two\n", expected=first)
  db.query(models.ProjectMember).filter_by(project_id=pid).update({"role": "viewer"})
  db.commit()
  assert _restore(client, guest, pid, "a.txt", first, second).status_code == 403


def test_a_change_from_before_the_upgrade_proves_nothing_to_a_member(client, auth, db):
  """Such a row's time is when it was added, which can be after a member
  joined although the version it replaced was gone by then. Its kept
  versions stay the owner's; everything since the upgrade is told as usual."""
  project = _project(client, auth)
  pid = project["id"]
  guest = _join(client, auth, pid)
  early = _saved(client, auth, pid, "key.txt", "gone before Sam joined\n")
  replaced = _saved(client, auth, pid, "key.txt", "legacy\n", expected=early)
  _delete(client, auth, pid, "key.txt")
  # As an older version left them: added after Sam joined, no time of looking.
  db.query(models.ProjectChange).filter_by(project_id=pid).update({"seen_at": None})
  db.commit()

  for path in ("", "key.txt"):
    assert _history(client, guest, pid, path)["changes"] == []
  for revision in (early, replaced):
    assert _version(client, guest, pid, revision, "key.txt").status_code == 404
    assert _restore(client, guest, pid, "key.txt", revision, None).status_code == 404
    assert _version(client, auth, pid, revision, "key.txt").status_code == 200
  assert len(_history(client, auth, pid, "key.txt")["changes"]) == 3

  since = _saved(client, auth, pid, "key.txt", "after the upgrade\n")
  assert [row["revision"] for row in _history(client, guest, pid, "key.txt")["changes"]] == [since]
  assert _version(client, guest, pid, since, "key.txt").status_code == 200


def test_a_member_sees_folders_deleted_and_moved_since_they_joined(client, auth):
  project = _project(client, auth)
  pid = project["id"]
  guest = _join(client, auth, pid)
  for folder in ("old", "drafts"):
    _saved(client, auth, pid, f"{folder}/a.txt", folder)
  _delete(client, auth, pid, "old")
  _move(client, auth, pid, "drafts", "final")
  assert {(row["kind"], row["path"]) for row in _history(client, guest, pid)["changes"]} >= {
    ("path_deleted", "old"), ("path_moved", "final"),
  }


def test_a_file_from_a_folder_a_member_deleted_comes_back(client, auth):
  """Its own row names the version, beside the folder's, which names none."""
  pid = _project(client, auth)["id"]
  guest = _join(client, auth, pid)
  kept = _saved(client, auth, pid, "notes/a.txt", "one\n")
  _delete(client, guest, pid, "notes")
  rows = _history(client, guest, pid, "notes")["changes"]
  assert [(row["kind"], row["path"], row["base_revision"]) for row in rows[:2]] == [
    ("path_deleted", "notes", None), ("path_deleted", "notes/a.txt", kept),
  ]
  assert _restore(client, guest, pid, "notes/a.txt", kept, None).status_code == 200
  assert client.get(f"/api/projects/{pid}/file?path=notes/a.txt", headers=auth).json()["content"] == "one\n"


def test_a_member_demoted_while_their_restore_waits_changes_nothing(client, auth, db, monkeypatch):
  """Their role is read again once the project's files are theirs to write."""
  import contextlib
  from app import fs_locks
  from app.database import SessionLocal
  project = _project(client, auth)
  pid = project["id"]
  guest = _join(client, auth, pid)
  first = _saved(client, guest, pid, "a.txt", "one\n")
  second = _saved(client, guest, pid, "a.txt", "two\n", expected=first)
  real = fs_locks.source_dir_lock

  @contextlib.asynccontextmanager
  async def demoted_meanwhile(*args, **kwargs):
    async with real(*args, **kwargs) as held:
      with SessionLocal() as other:
        other.query(models.ProjectMember).filter_by(project_id=pid).update({"role": "viewer"})
        other.commit()
      yield held

  monkeypatch.setattr(fs_locks, "source_dir_lock", demoted_meanwhile)
  assert _restore(client, guest, pid, "a.txt", first, second).status_code == 403
  monkeypatch.setattr(fs_locks, "source_dir_lock", real)
  assert client.get(f"/api/projects/{pid}/file?path=a.txt", headers=auth).json()["content"] == "two\n"


def test_the_upgrade_marks_older_changes_as_having_no_time_of_looking(tmp_path):
  from sqlalchemy import create_engine, text
  from app import schema_migrations
  eng = create_engine(f"sqlite:///{tmp_path / 'older.db'}")
  try:
    with eng.begin() as conn:
      conn.execute(text("CREATE TABLE project_changes (id INTEGER, revision TEXT, created_at TIMESTAMP)"))
      conn.execute(text("INSERT INTO project_changes VALUES (1, 'kept', '2026-01-01 00:00:00')"))
    schema_migrations._add_project_change_evidence(eng)
    schema_migrations._add_project_change_evidence(eng)
    with eng.connect() as conn:
      assert conn.execute(text("SELECT revision, created_at, seen_at, base_path FROM project_changes")).one() == (
        "kept", "2026-01-01 00:00:00", None, None,
      )
  finally:
    eng.dispose()
