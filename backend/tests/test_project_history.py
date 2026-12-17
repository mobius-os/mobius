"""A project file's earlier versions and the project's deleted files.

Every accepted version of a file is kept (``project_versions``); these hold
the routes that list, read and bring those versions back to what the
project's records say about them, and hold bringing one back to an ordinary
save: attributed to whoever does it, checked against what they last saw,
allowed only to people who may edit, and itself undoable.
"""

from __future__ import annotations

import hashlib
from pathlib import Path
from urllib.parse import urlsplit

from app import models, project_activity, project_mutations as pm, project_versions


def _rev(text: str) -> str:
  return hashlib.sha256(text.encode()).hexdigest()


V1 = _rev("v1\n")


def _project(client, auth, name="Shared"):
  response = client.post("/api/projects", headers=auth, json={"name": name, "template_id": "blank"})
  assert response.status_code == 200, response.text
  return response.json()["id"]


def _member(client, auth, project_id, name="Mo"):
  invite = client.post(f"/api/projects/{project_id}/invites", headers=auth, json={"invitee_name": name})
  assert invite.status_code == 200, invite.text
  secret = urlsplit(invite.json()["join_url"]).fragment
  redeemed = client.post("/api/projects/invites/redeem", json={"invite": secret, "display_name": name})
  assert redeemed.status_code == 200, redeemed.text
  return {"Authorization": f"Bearer {redeemed.json()['access_token']}"}


def _root(db, project_id) -> Path:
  from app.routes.projects import _project_root
  root = _project_root(db.get(models.Project, project_id))
  db.rollback()
  return root


def _save(client, headers, project_id, path, content, expected):
  response = client.put(
    f"/api/projects/{project_id}/file?path={path}", headers=headers,
    json={"content": content, "expected_revision": expected},
  )
  assert response.status_code == 200, response.text
  return response.json()["revision"]


def _versions(client, headers, project_id, path, **params):
  response = client.get(f"/api/projects/{project_id}/file/versions", headers=headers, params={"path": path, **params})
  assert response.status_code == 200, response.text
  return response.json()


def _restore(client, headers, project_id, path, revision, expected):
  return client.post(f"/api/projects/{project_id}/file/restore", headers=headers, json={
    "path": path, "revision": revision, "expected_revision": expected,
  })


def _deleted(client, headers, project_id):
  response = client.get(f"/api/projects/{project_id}/deleted-files", headers=headers)
  assert response.status_code == 200, response.text
  return response.json()["files"]


def _edited_by_two(client, auth, db):
  """notes.txt: v1 by the owner, v2 by Mo, v3 by the owner."""
  project_id = _project(client, auth)
  mo = _member(client, auth, project_id)
  _save(client, auth, project_id, "notes.txt", "v1\n", None)
  _save(client, mo, project_id, "notes.txt", "v2 from Mo\n", _rev("v1\n"))
  _save(client, auth, project_id, "notes.txt", "v3\n", _rev("v2 from Mo\n"))
  return project_id, mo, _root(db, project_id)


# -- listing a file's versions -------------------------------------------------------

def test_a_files_versions_say_who_made_each_when_and_how_it_ended(client, auth, db):
  project_id, _mo, _root_dir = _edited_by_two(client, auth, db)
  listed = _versions(client, auth, project_id, "notes.txt")
  assert listed["current_revision"] == _rev("v3\n")
  assert listed["truncated"] is False
  summary = [
    (v["revision"], v["display_name"], v["ended"], v["ended_by"], v["current"], v["kept"])
    for v in listed["versions"]
  ]
  owner = summary[0][1]
  assert summary == [
    (_rev("v3\n"), owner, None, None, True, True),
    (_rev("v2 from Mo\n"), "Mo", "edited", owner, False, True),
    (_rev("v1\n"), owner, "edited", "Mo", False, True),
  ]
  newest, middle, _oldest = listed["versions"]
  assert middle["actor_key"].startswith("member:") and newest["actor_key"] == "owner"
  assert middle["at"].endswith("+00:00") and middle["ended_at"] == newest["at"]


def test_a_version_the_log_never_saw_being_made_is_listed_as_what_the_next_save_replaced(client, auth, db):
  project_id = _project(client, auth)
  root = _root(db, project_id)
  (root / "notes.txt").write_text("written directly\n")
  _save(client, auth, project_id, "notes.txt", "saved\n", _rev("written directly\n"))
  [now, before] = _versions(client, auth, project_id, "notes.txt")["versions"]
  assert now["revision"] == _rev("saved\n") and now["current"]
  assert (before["revision"], before["display_name"], before["at"]) == (_rev("written directly\n"), None, None)
  assert (before["ended"], before["kept"]) == ("edited", True)


def test_a_version_replaced_in_a_clash_says_so_and_stays_listed_after_the_log_forgets_it(
  client, auth, db, monkeypatch,
):
  project_id = _project(client, auth)
  _save(client, auth, project_id, "notes.txt", "colour = red\n", None)
  _save(client, auth, project_id, "notes.txt", "colour = green\n", _rev("colour = red\n"))
  _txn, [outcome] = pm.apply_changes(
    project_id=project_id, root=_root(db, project_id), actor_key="member:1", display_name="Mo",
    changes=[pm.Change(path="notes.txt", content=b"colour = blue\n", base_revision=_rev("colour = red\n"))],
  )
  assert outcome.result == pm.CLASH
  ended = {v["revision"]: v["ended"] for v in _versions(client, auth, project_id, "notes.txt")["versions"]}
  assert ended == {_rev("colour = blue\n"): None, _rev("colour = green\n"): "clash", _rev("colour = red\n"): "edited"}

  # Later work elsewhere pushes this file's rows out of the bounded log.
  monkeypatch.setattr(project_activity, "PROJECT_CHANGE_LIMIT", 2)
  _save(client, auth, project_id, "other.txt", "a\n", None)
  _save(client, auth, project_id, "other.txt", "b\n", _rev("a\n"))
  assert not db.query(models.ProjectChange).filter_by(project_id=project_id, path="notes.txt").count()
  db.rollback()
  versions = _versions(client, auth, project_id, "notes.txt")["versions"]
  assert [(v["revision"], v["display_name"], v["ended"], v["ended_by"], v["current"], v["kept"]) for v in versions] == [
    (_rev("colour = blue\n"), "Mo", None, None, True, True),
    (_rev("colour = green\n"), versions[1]["display_name"], "clash", "Mo", False, True),
  ]


def test_a_renamed_files_versions_include_those_from_before_the_rename(client, auth, db):
  project_id = _project(client, auth)
  _save(client, auth, project_id, "draft.md", "one\n", None)
  moved = client.post(f"/api/projects/{project_id}/move", headers=auth, json={"from_path": "draft.md", "to_path": "docs/final.md"})
  assert moved.status_code == 200, moved.text
  _save(client, auth, project_id, "docs/final.md", "two\n", _rev("one\n"))
  versions = _versions(client, auth, project_id, "docs/final.md")["versions"]
  assert [(v["revision"], v["path"], v["ended"]) for v in versions] == [
    (_rev("two\n"), "docs/final.md", None), (_rev("one\n"), "draft.md", "edited"),
  ]
  # The old name now holds nothing of it: a new file there starts afresh.
  _save(client, auth, project_id, "draft.md", "unrelated\n", None)
  assert [v["revision"] for v in _versions(client, auth, project_id, "draft.md")["versions"]] == [_rev("unrelated\n")]


def test_a_version_no_longer_kept_is_listed_as_such_and_cannot_be_read_or_restored(client, auth, db):
  project_id, _mo, _root_dir = _edited_by_two(client, auth, db)
  blob = project_versions._blob_path(project_id, _rev("v1\n"))
  blob.unlink()
  oldest = _versions(client, auth, project_id, "notes.txt")["versions"][-1]
  assert (oldest["revision"], oldest["kept"]) == (_rev("v1\n"), False)
  read = client.get(f"/api/projects/{project_id}/file/versions/{V1}", headers=auth, params={"path": "notes.txt"})
  assert read.status_code == 410
  assert _restore(client, auth, project_id, "notes.txt", _rev("v1\n"), _rev("v3\n")).status_code == 410


def test_the_list_is_bounded_says_when_it_was_cut_and_goes_on_from_an_offset(client, auth, db):
  project_id, _mo, _root_dir = _edited_by_two(client, auth, db)
  listed = _versions(client, auth, project_id, "notes.txt", limit=2)
  assert len(listed["versions"]) == 2 and listed["truncated"] is True
  rest = _versions(client, auth, project_id, "notes.txt", limit=2, offset=2)
  assert [v["revision"] for v in rest["versions"]] == [_rev("v1\n")] and rest["truncated"] is False


# -- reading one version -------------------------------------------------------------

def test_reading_a_version_serves_it_like_the_file_but_only_from_that_files_history(client, auth, db):
  project_id, mo, _root_dir = _edited_by_two(client, auth, db)
  read = client.get(f"/api/projects/{project_id}/file/versions/{V1}", headers=mo, params={"path": "notes.txt"})
  assert read.status_code == 200, read.text
  assert read.json() == {"path": "notes.txt", "content": "v1\n", "mime_type": "text/plain", "revision": _rev("v1\n")}
  # A kept version is never served under a file whose history does not name it.
  _save(client, auth, project_id, "other.txt", "else\n", None)
  elsewhere = client.get(f"/api/projects/{project_id}/file/versions/{V1}", headers=mo, params={"path": "other.txt"})
  assert elsewhere.status_code == 404
  unknown = client.get(f"/api/projects/{project_id}/file/versions/{'0' * 64}", headers=mo, params={"path": "notes.txt"})
  assert unknown.status_code == 404


def test_a_binary_version_is_served_as_its_bytes(client, auth, db):
  project_id = _project(client, auth)
  root = _root(db, project_id)
  png = b"\x89PNG\r\n\x1a\n\x00\xff"
  (root / "pic.png").write_bytes(png)
  revision = hashlib.sha256(png).hexdigest()
  response = client.put(
    f"/api/projects/{project_id}/file-bytes?path=pic.png", headers={**auth, "If-Match": f'"{revision}"'},
    content=b"\x89PNG\r\n\x1a\nnew",
  )
  assert response.status_code == 200, response.text
  read = client.get(f"/api/projects/{project_id}/file/versions/{revision}", headers=auth, params={"path": "pic.png"})
  assert read.status_code == 200
  assert read.content == png and read.headers["content-type"] == "image/png"


# -- bringing a version back ---------------------------------------------------------

def test_restoring_a_version_is_a_save_by_whoever_restores_it_and_can_itself_be_undone(client, auth, db):
  project_id, mo, root = _edited_by_two(client, auth, db)
  restored = _restore(client, mo, project_id, "notes.txt", _rev("v1\n"), _rev("v3\n"))
  assert restored.status_code == 200, restored.text
  assert restored.json()["revision"] == _rev("v1\n")
  assert (root / "notes.txt").read_text() == "v1\n"
  last = db.query(models.ProjectChange).filter_by(project_id=project_id).order_by(models.ProjectChange.id.desc()).first()
  assert (last.kind, last.display_name, last.revision, last.base_revision) == (
    "file_saved", "Mo", _rev("v1\n"), _rev("v3\n"),
  )
  db.rollback()
  [now, replaced, *_] = _versions(client, auth, project_id, "notes.txt")["versions"]
  assert (now["revision"], now["display_name"], now["current"]) == (_rev("v1\n"), "Mo", True)
  assert (replaced["revision"], replaced["ended"], replaced["ended_by"]) == (_rev("v3\n"), "edited", "Mo")


def test_a_restore_from_a_stale_view_is_refused_and_changes_nothing(client, auth, db):
  project_id, mo, root = _edited_by_two(client, auth, db)
  stale = _restore(client, mo, project_id, "notes.txt", _rev("v1\n"), _rev("v2 from Mo\n"))
  assert stale.status_code == 409
  assert stale.json()["detail"]["code"] == "file_revision_conflict"
  assert stale.json()["detail"]["current_revision"] == _rev("v3\n")
  assert (root / "notes.txt").read_text() == "v3\n"


def test_a_restore_must_say_what_the_file_held_when_it_was_chosen(client, auth, db):
  project_id, _mo, _root_dir = _edited_by_two(client, auth, db)
  response = client.post(f"/api/projects/{project_id}/file/restore", headers=auth, json={
    "path": "notes.txt", "revision": _rev("v1\n"),
  })
  assert response.status_code == 422


def test_only_people_who_may_edit_can_restore_but_readers_can_look(client, auth, db):
  project_id, mo, root = _edited_by_two(client, auth, db)
  member = db.query(models.ProjectMember).filter_by(project_id=project_id).one()
  member.role = "viewer"
  db.commit()
  assert _versions(client, mo, project_id, "notes.txt")["versions"]
  refused = _restore(client, mo, project_id, "notes.txt", _rev("v1\n"), _rev("v3\n"))
  assert refused.status_code == 403
  assert (root / "notes.txt").read_text() == "v3\n"


def test_a_member_never_sees_what_was_removed_before_they_joined(client, auth, db):
  project_id = _project(client, auth)
  _save(client, auth, project_id, "notes.txt", "secret draft\n", None)
  _save(client, auth, project_id, "notes.txt", "clean\n", _rev("secret draft\n"))
  _save(client, auth, project_id, "private.txt", "mine\n", None)
  assert client.delete(f"/api/projects/{project_id}/file?path=private.txt", headers=auth).status_code == 200
  mo = _member(client, auth, project_id)
  _save(client, auth, project_id, "notes.txt", "after\n", _rev("clean\n"))

  # The version the file held when Mo joined, and every one since, are his to see.
  assert [v["revision"] for v in _versions(client, mo, project_id, "notes.txt")["versions"]] == [
    _rev("after\n"), _rev("clean\n"),
  ]
  assert _deleted(client, mo, project_id) == []
  hidden = _rev("secret draft\n")
  read = client.get(f"/api/projects/{project_id}/file/versions/{hidden}", headers=mo, params={"path": "notes.txt"})
  assert read.status_code == 404
  assert _restore(client, mo, project_id, "notes.txt", hidden, _rev("after\n")).status_code == 404
  assert _restore(client, mo, project_id, "private.txt", _rev("mine\n"), None).status_code == 404
  assert not (_root(db, project_id) / "private.txt").exists()
  # The owner still sees all of it.
  assert hidden in {v["revision"] for v in _versions(client, auth, project_id, "notes.txt")["versions"]}
  assert [f["path"] for f in _deleted(client, auth, project_id)] == ["private.txt"]


def test_another_projects_member_learns_nothing_of_this_projects_history(client, auth, db):
  project_id, _mo, _root_dir = _edited_by_two(client, auth, db)
  elsewhere = _project(client, auth, "Elsewhere")
  stranger = _member(client, auth, elsewhere, "Sam")
  for response in (
    client.get(f"/api/projects/{project_id}/file/versions", headers=stranger, params={"path": "notes.txt"}),
    client.get(f"/api/projects/{project_id}/deleted-files", headers=stranger),
    _restore(client, stranger, project_id, "notes.txt", _rev("v1\n"), _rev("v3\n")),
  ):
    assert response.status_code == 404


# -- recently deleted ----------------------------------------------------------------

def test_a_deleted_file_is_listed_with_what_it_held_and_comes_back_by_restoring_it(client, auth, db):
  project_id = _project(client, auth)
  mo = _member(client, auth, project_id)
  _save(client, auth, project_id, "notes.txt", "keep me\n", None)
  assert client.delete(f"/api/projects/{project_id}/file?path=notes.txt", headers=mo).status_code == 200
  [deleted] = _deleted(client, auth, project_id)
  assert (deleted["path"], deleted["revision"], deleted["deleted_by"], deleted["kept"]) == (
    "notes.txt", _rev("keep me\n"), "Mo", True,
  )
  [gone] = _versions(client, auth, project_id, "notes.txt")["versions"]
  assert (gone["ended"], gone["ended_by"], gone["current"]) == ("deleted", "Mo", False)

  restored = _restore(client, auth, project_id, "notes.txt", _rev("keep me\n"), None)
  assert restored.status_code == 200, restored.text
  assert (_root(db, project_id) / "notes.txt").read_text() == "keep me\n"
  assert _deleted(client, auth, project_id) == []


def test_bringing_back_a_deleted_file_never_replaces_a_new_file_at_its_name(client, auth, db):
  project_id = _project(client, auth)
  _save(client, auth, project_id, "notes.txt", "old\n", None)
  assert client.delete(f"/api/projects/{project_id}/file?path=notes.txt", headers=auth).status_code == 200
  (_root(db, project_id) / "notes.txt").write_text("new, not yet recorded\n")
  assert _deleted(client, auth, project_id) == []
  refused = _restore(client, auth, project_id, "notes.txt", _rev("old\n"), None)
  assert refused.status_code == 409
  assert (_root(db, project_id) / "notes.txt").read_text() == "new, not yet recorded\n"


def test_a_file_deleted_with_its_folder_is_listed_with_its_last_saved_version(client, auth, db):
  project_id = _project(client, auth)
  _save(client, auth, project_id, "site/index.html", "<p>hi</p>\n", None)
  _save(client, auth, project_id, "site/about.html", "<p>about</p>\n", None)
  _save(client, auth, project_id, "site/about.html", "<p>about us</p>\n", _rev("<p>about</p>\n"))
  assert client.delete(f"/api/projects/{project_id}/file?path=site", headers=auth).status_code == 200
  listed = {(f["path"], f["revision"]) for f in _deleted(client, auth, project_id)}
  assert listed == {("site/index.html", _rev("<p>hi</p>\n")), ("site/about.html", _rev("<p>about us</p>\n"))}
  restored = _restore(client, auth, project_id, "site/about.html", _rev("<p>about us</p>\n"), None)
  assert restored.status_code == 200, restored.text
  assert [f["path"] for f in _deleted(client, auth, project_id)] == ["site/index.html"]


def test_a_moved_or_recreated_file_is_not_listed_as_deleted(client, auth, db):
  project_id = _project(client, auth)
  _save(client, auth, project_id, "a.txt", "a\n", None)
  _save(client, auth, project_id, "b.txt", "b\n", None)
  assert client.delete(f"/api/projects/{project_id}/file?path=a.txt", headers=auth).status_code == 200
  _save(client, auth, project_id, "a.txt", "a again\n", None)
  moved = client.post(f"/api/projects/{project_id}/move", headers=auth, json={"from_path": "b.txt", "to_path": "c.txt"})
  assert moved.status_code == 200, moved.text
  assert _deleted(client, auth, project_id) == []
