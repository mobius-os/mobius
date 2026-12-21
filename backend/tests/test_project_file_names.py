"""The names a project's files and folders may be given (``routes/projects``):
nothing hidden in them, none that reads the same as one beside it, and no
file made of what reads as a folder."""

from __future__ import annotations

import unicodedata

import pytest

from app import models

NFC = unicodedata.normalize("NFC", "é.md")
NFD = unicodedata.normalize("NFD", "é.md")


def _project(client, auth):
  return client.post("/api/projects", headers=auth, json={"name": "Names", "template_id": "blank"}).json()["id"]


def _root(db, project_id):
  from app.routes.projects import _project_root
  return _project_root(db.get(models.Project, project_id))


def _write(client, auth, project, path, content="x"):
  return client.put(f"/api/projects/{project}/file", headers=auth, params={"path": path},
                    json={"content": content, "expected_revision": None})


@pytest.mark.parametrize("name", ["a\nb.md", "tab\there.md", "evil\u202egnp.md", "zero\u200bwidth.md", "bom\ufeff.md"])
def test_a_new_name_with_hidden_characters_is_refused_everywhere(client, auth, db, name):
  project = _project(client, auth)
  assert _write(client, auth, project, name).status_code == 400
  assert _write(client, auth, project, f"{name}/inside.md").status_code == 400
  assert client.post(f"/api/projects/{project}/folder", headers=auth, json={"path": name}).status_code == 400
  assert _write(client, auth, project, "plain.md").status_code == 200
  moved = client.post(f"/api/projects/{project}/move", headers=auth, json={"from_path": "plain.md", "to_path": name})
  assert moved.status_code == 400
  changeset = client.post(f"/api/projects/{project}/changeset", headers=auth, json={
    "txn_id": "txn-names-1", "changes": [{"path": name, "content": "eA=="}],
  })
  assert changeset.status_code == 400
  assert not (_root(db, project) / name).exists()


def test_emoji_and_scripts_that_need_joiners_are_still_names(client, auth):
  project = _project(client, auth)
  assert _write(client, auth, project, "\U0001F469\u200d\U0001F4BB notes.md").status_code == 200
  assert _write(client, auth, project, "\u0645\u06cc\u200c\u062e\u0648\u0627\u0647\u0645.md").status_code == 200


def test_a_name_that_reads_the_same_as_one_beside_it_is_refused(client, auth, db):
  project = _project(client, auth)
  assert _write(client, auth, project, NFC).status_code == 200
  refused = _write(client, auth, project, NFD)
  assert refused.status_code == 409
  assert NFC in refused.json()["detail"]
  assert client.post(f"/api/projects/{project}/folder", headers=auth, json={"path": NFD}).status_code == 409
  # In another folder it's a different file.
  assert _write(client, auth, project, f"other/{NFD}").status_code == 200
  # The same name, in the same form, is just the file again.
  current = client.get(f"/api/projects/{project}/file", headers=auth, params={"path": NFC}).json()["revision"]
  saved = client.put(f"/api/projects/{project}/file", headers=auth, params={"path": NFC},
                     json={"content": "y", "expected_revision": current})
  assert saved.status_code == 200, saved.text


def test_a_name_already_in_the_project_stays_usable_and_can_be_renamed_to_its_plain_form(client, auth, db):
  project = _project(client, auth)
  root = _root(db, project)
  # Made some other way (an agent, a copy, git).
  (root / NFD).write_text("old\n")
  (root / "odd\u200bname.md").write_text("old\n")
  assert client.get(f"/api/projects/{project}/file", headers=auth, params={"path": NFD}).status_code == 200
  assert client.delete(f"/api/projects/{project}/file", headers=auth, params={"path": "odd\u200bname.md"}).status_code == 200
  moved = client.post(f"/api/projects/{project}/move", headers=auth, json={"from_path": NFD, "to_path": NFC})
  assert moved.status_code == 200, moved.text
  assert (root / NFC).read_text() == "old\n"


def test_a_file_path_ending_in_a_slash_is_refused_not_made_a_file(client, auth, db):
  project = _project(client, auth)
  refused = _write(client, auth, project, "drafts/")
  assert refused.status_code == 400
  assert "New folder" in refused.json()["detail"]
  assert not (_root(db, project) / "drafts").exists()
  assert client.post(f"/api/projects/{project}/folder", headers=auth, json={"path": "drafts/"}).status_code == 200
  assert (_root(db, project) / "drafts").is_dir()
