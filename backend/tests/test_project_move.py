"""Confined rename/move for project files and directories."""

import os
import time
from pathlib import Path

from app import models


def _make_project(client, auth, name="Movable"):
  created = client.post(
    "/api/projects", headers=auth, json={"name": name, "template_id": "blank"},
  )
  assert created.status_code == 200, created.text
  return created.json()


def _write_file(client, auth, project, path, content):
  saved = client.put(
    f"/api/projects/{project['id']}/file?path={path}",
    headers=auth, json={"content": content, "expected_revision": None},
  )
  assert saved.status_code == 200, saved.text


def test_move_renames_a_file(client, auth):
  project = _make_project(client, auth)
  _write_file(client, auth, project, "a.txt", "hello")
  moved = client.post(
    f"/api/projects/{project['id']}/move", headers=auth,
    json={"from_path": "a.txt", "to_path": "b.txt"},
  )
  assert moved.status_code == 200, moved.text
  assert moved.json()["to"] == "b.txt"
  assert client.get(
    f"/api/projects/{project['id']}/file?path=b.txt", headers=auth,
  ).json()["content"] == "hello"
  assert client.get(
    f"/api/projects/{project['id']}/file?path=a.txt", headers=auth,
  ).status_code == 404


def test_move_into_a_subdirectory_creates_parents(client, auth):
  project = _make_project(client, auth)
  _write_file(client, auth, project, "a.txt", "hi")
  moved = client.post(
    f"/api/projects/{project['id']}/move", headers=auth,
    json={"from_path": "a.txt", "to_path": "nested/deep/a.txt"},
  )
  assert moved.status_code == 200, moved.text
  assert client.get(
    f"/api/projects/{project['id']}/file?path=nested/deep/a.txt", headers=auth,
  ).json()["content"] == "hi"


def test_move_that_may_not_create_folders_refuses_a_renamed_destination(client, auth, db):
  # Move… offers folders from a list read earlier: one renamed since must not
  # come back empty-handed as a recreated folder.
  project = _make_project(client, auth)
  _write_file(client, auth, project, "a.txt", "hi")
  _write_file(client, auth, project, "docs/intro.md", "intro")
  renamed = client.post(
    f"/api/projects/{project['id']}/move", headers=auth,
    json={"from_path": "docs", "to_path": "guides"},
  )
  assert renamed.status_code == 200, renamed.text
  root = Path(os.environ["DATA_DIR"]) / db.get(models.Project, project["id"]).root_path

  stale = client.post(
    f"/api/projects/{project['id']}/move", headers=auth,
    json={"from_path": "a.txt", "to_path": "docs/a.txt", "create_parents": False},
  )
  assert stale.status_code == 409
  assert stale.json()["detail"]["code"] == "parent_folder_missing"
  assert not (root / "docs").exists()
  assert (root / "a.txt").read_text() == "hi"

  # An existing folder, even an empty one, is a destination without asking.
  (root / "empty").mkdir()
  moved = client.post(
    f"/api/projects/{project['id']}/move", headers=auth,
    json={"from_path": "a.txt", "to_path": "empty/a.txt", "create_parents": False},
  )
  assert moved.status_code == 200, moved.text
  assert (root / "empty" / "a.txt").read_text() == "hi"


def test_confirmed_move_moves_only_the_item_it_asked_about(client, auth, db):
  # The question about a missing folder names the item that was to move; the
  # confirmation carries that back, and another item put at the old path in
  # between is left alone, with no folder made.
  project = _make_project(client, auth)
  _write_file(client, auth, project, "a.txt", "original")
  root = Path(os.environ["DATA_DIR"]) / db.get(models.Project, project["id"]).root_path
  base = f"/api/projects/{project['id']}/move"

  asked = client.post(base, headers=auth, json={
    "from_path": "a.txt", "to_path": "docs/a.txt", "create_parents": False,
  })
  assert asked.status_code == 409
  source = asked.json()["detail"]["source"]
  assert isinstance(source, str) and source

  (root / "a.txt").rename(root / "kept.txt")
  (root / "a.txt").write_text("replacement")
  swapped = client.post(base, headers=auth, json={
    "from_path": "a.txt", "to_path": "docs/a.txt", "expect_source": source,
  })
  assert swapped.status_code == 409
  assert swapped.json()["detail"]["code"] == "source_changed"
  assert (root / "a.txt").read_text() == "replacement"
  assert (root / "kept.txt").read_text() == "original"
  assert not (root / "docs").exists()

  # The item asked about, still there, moves on confirmation.
  asked = client.post(base, headers=auth, json={
    "from_path": "kept.txt", "to_path": "docs/kept.txt", "create_parents": False,
  })
  confirmed = client.post(base, headers=auth, json={
    "from_path": "kept.txt", "to_path": "docs/kept.txt",
    "expect_source": asked.json()["detail"]["source"],
  })
  assert confirmed.status_code == 200, confirmed.text
  assert (root / "docs" / "kept.txt").read_text() == "original"


def test_confirmed_move_refuses_an_item_changed_where_it_stands(client, auth, db):
  # The same inode can come back for another item (the filesystem reuses a
  # freed one); an item changed in place keeps it too. Either way the
  # confirmation moves nothing, and asking again finds the item as it is.
  project = _make_project(client, auth)
  _write_file(client, auth, project, "a.txt", "original")
  _write_file(client, auth, project, "notes/one.md", "one")
  root = Path(os.environ["DATA_DIR"]) / db.get(models.Project, project["id"]).root_path
  base = f"/api/projects/{project['id']}/move"
  for source, destination, change in (
    ("a.txt", "docs/a.txt", lambda: (root / "a.txt").write_text("edited in place")),
    ("notes", "archive/notes", lambda: (root / "notes" / "two.md").write_text("two")),
  ):
    inode = (root / source).stat().st_ino
    asked = client.post(base, headers=auth, json={
      "from_path": source, "to_path": destination, "create_parents": False,
    })
    assert asked.status_code == 409
    time.sleep(0.01)
    change()
    assert (root / source).stat().st_ino == inode
    stale = client.post(base, headers=auth, json={
      "from_path": source, "to_path": destination, "expect_source": asked.json()["detail"]["source"],
    })
    assert stale.status_code == 409
    assert stale.json()["detail"]["code"] == "source_changed"
    assert (root / source).exists() and not (root / destination).parent.exists()
    again = client.post(base, headers=auth, json={
      "from_path": source, "to_path": destination, "create_parents": False,
    })
    confirmed = client.post(base, headers=auth, json={
      "from_path": source, "to_path": destination, "expect_source": again.json()["detail"]["source"],
    })
    assert confirmed.status_code == 200, confirmed.text
    assert (root / destination).exists()


def test_confirmed_folder_move_refuses_a_folder_swapped_in(client, auth, db):
  project = _make_project(client, auth)
  _write_file(client, auth, project, "notes/one.md", "one")
  root = Path(os.environ["DATA_DIR"]) / db.get(models.Project, project["id"]).root_path
  base = f"/api/projects/{project['id']}/move"
  asked = client.post(base, headers=auth, json={
    "from_path": "notes", "to_path": "archive/notes", "create_parents": False,
  })
  source = asked.json()["detail"]["source"]
  (root / "notes").rename(root / "old-notes")
  (root / "notes").mkdir()
  swapped = client.post(base, headers=auth, json={
    "from_path": "notes", "to_path": "archive/notes", "expect_source": source,
  })
  assert swapped.status_code == 409
  assert swapped.json()["detail"]["code"] == "source_changed"
  assert (root / "notes").is_dir() and (root / "old-notes" / "one.md").is_file()
  assert not (root / "archive").exists()

  # A confirmation whose item is gone moves nothing either.
  (root / "notes").rmdir()
  gone = client.post(base, headers=auth, json={
    "from_path": "notes", "to_path": "archive/notes", "expect_source": source,
  })
  assert gone.status_code == 409
  assert gone.json()["detail"]["code"] == "source_changed"
  assert not (root / "archive").exists()


def test_save_after_remote_move_conflicts_instead_of_recreating_source(client, auth):
  project = _make_project(client, auth)
  created = client.put(
    f"/api/projects/{project['id']}/file?path=a.txt",
    headers=auth,
    json={"content": "opened", "expected_revision": None},
  )
  revision = created.json()["revision"]
  moved = client.post(
    f"/api/projects/{project['id']}/move", headers=auth,
    json={"from_path": "a.txt", "to_path": "b.txt"},
  )
  assert moved.status_code == 200, moved.text

  stale_save = client.put(
    f"/api/projects/{project['id']}/file?path=a.txt", headers=auth,
    json={"content": "draft", "expected_revision": revision},
  )
  assert stale_save.status_code == 409
  assert stale_save.json()["detail"]["code"] == "file_revision_conflict"
  assert client.get(
    f"/api/projects/{project['id']}/file?path=a.txt", headers=auth,
  ).status_code == 404


def test_move_missing_source_is_404(client, auth):
  project = _make_project(client, auth)
  response = client.post(
    f"/api/projects/{project['id']}/move", headers=auth,
    json={"from_path": "ghost.txt", "to_path": "b.txt"},
  )
  assert response.status_code == 404


def test_move_onto_existing_destination_is_409(client, auth):
  project = _make_project(client, auth)
  _write_file(client, auth, project, "a.txt", "one")
  _write_file(client, auth, project, "b.txt", "two")
  response = client.post(
    f"/api/projects/{project['id']}/move", headers=auth,
    json={"from_path": "a.txt", "to_path": "b.txt"},
  )
  assert response.status_code == 409
  # Neither file was disturbed.
  assert client.get(
    f"/api/projects/{project['id']}/file?path=a.txt", headers=auth,
  ).json()["content"] == "one"
  assert client.get(
    f"/api/projects/{project['id']}/file?path=b.txt", headers=auth,
  ).json()["content"] == "two"


def test_move_a_folder_into_its_own_descendant_is_rejected(client, auth):
  project = _make_project(client, auth)
  _write_file(client, auth, project, "d/x.txt", "content")
  response = client.post(
    f"/api/projects/{project['id']}/move", headers=auth,
    json={"from_path": "d", "to_path": "d/sub"},
  )
  assert response.status_code == 400
  assert client.get(
    f"/api/projects/{project['id']}/file?path=d/x.txt", headers=auth,
  ).status_code == 200


def test_move_touching_reserved_artifacts_area_is_rejected(client, auth):
  project = _make_project(client, auth)
  _write_file(client, auth, project, "a.txt", "hi")
  into_artifacts = client.post(
    f"/api/projects/{project['id']}/move", headers=auth,
    json={"from_path": "a.txt", "to_path": "artifacts/a.txt"},
  )
  assert into_artifacts.status_code == 409
  # A move OUT of the artifacts area is refused too.
  _write_file(client, auth, project, "artifacts/keep.txt", "managed")
  out_of_artifacts = client.post(
    f"/api/projects/{project['id']}/move", headers=auth,
    json={"from_path": "artifacts/keep.txt", "to_path": "keep.txt"},
  )
  assert out_of_artifacts.status_code == 409


def test_move_through_a_symlink_cannot_escape_the_project(client, auth, db):
  project = _make_project(client, auth)
  _write_file(client, auth, project, "inside.txt", "safe")
  row = db.get(models.Project, project["id"])
  root = Path(os.environ["DATA_DIR"]) / row.root_path
  outside = Path(os.environ["DATA_DIR"]) / "outside-move-target"
  outside.mkdir()
  (root / "escape").symlink_to(outside, target_is_directory=True)

  response = client.post(
    f"/api/projects/{project['id']}/move", headers=auth,
    json={"from_path": "inside.txt", "to_path": "escape/leaked.txt"},
  )
  assert response.status_code in (400, 403)
  assert not (outside / "leaked.txt").exists()
  assert (root / "inside.txt").read_text() == "safe"


def test_move_rejects_moving_the_project_root(client, auth):
  project = _make_project(client, auth)
  response = client.post(
    f"/api/projects/{project['id']}/move", headers=auth,
    json={"from_path": "/", "to_path": "elsewhere"},
  )
  assert response.status_code == 400
