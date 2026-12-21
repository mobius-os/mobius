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
  project = _project(client, auth)
  pid = project["id"]
  unseen = project_versions.keep(pid, b"replaced before Sam joined\n")
  guest = _join(client, auth, pid)
  left = project_versions.keep(pid, b"what the watcher found\n")
  append_project_change(
    db, project_id=pid, kind="file_saved", path="edited.txt", revision=left, base_revision=unseen,
    actor_key=DIRECT_ACTOR, display_name=DIRECT_NAME,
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
