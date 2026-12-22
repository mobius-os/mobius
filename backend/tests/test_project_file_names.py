"""The names a project's files and folders may be given (``project_names``):
nothing hidden in them, none that reads the same as one beside it, and no
file made of what reads as a folder."""

from __future__ import annotations

import base64
import unicodedata

import pytest

from app import models, workspace_files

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
  assert refused.json()["detail"]["code"] == "name_reads_the_same"
  assert NFC in refused.json()["detail"]["message"]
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


HIDDEN = "odd\u200bname.md"


def _b64(text):
  return base64.b64encode(text.encode()).decode()


def _changeset(client, auth, project, *changes, txn="txn-names-1"):
  return client.post(f"/api/projects/{project}/changeset", headers=auth, json={"txn_id": txn, "changes": [
    {**change, **({"content": _b64(change["content"])} if change.get("content") is not None else {})}
    for change in changes
  ]})


def _move(client, auth, project, source, dest, **more):
  return client.post(f"/api/projects/{project}/move", headers=auth, json={"from_path": source, "to_path": dest, **more})


def test_every_folder_a_path_would_make_is_checked(client, auth, db):
  project = _project(client, auth)
  root = _root(db, project)
  assert _write(client, auth, project, "plain.md").status_code == 200
  deep = "new/bad\u200bfolder/file.md"
  assert _write(client, auth, project, deep).status_code == 400
  assert _write(client, auth, project, f"new/sub/{HIDDEN}").status_code == 400
  assert client.put(f"/api/projects/{project}/file-bytes", headers={**auth, "If-None-Match": "*"},
                    params={"path": deep}, content=b"x").status_code == 400
  assert client.post(f"/api/projects/{project}/folder", headers=auth, json={"path": "new/bad\u200bfolder"}).status_code == 400
  assert _move(client, auth, project, "plain.md", deep, create_parents=True).status_code == 400
  assert _changeset(client, auth, project, {"path": deep, "content": "x"}).status_code == 400
  assert not (root / "new").exists()
  assert (root / "plain.md").exists()


def test_a_changeset_cannot_bring_two_names_that_read_the_same(client, auth, db):
  project = _project(client, auth)
  root = _root(db, project)
  both = _changeset(client, auth, project, {"path": NFC, "content": "a"}, {"path": NFD, "content": "b"})
  assert both.status_code == 409
  folders = _changeset(
    client, auth, project,
    {"path": f"{NFC}/one.md", "content": "a"}, {"path": f"{NFD}/two.md", "content": "b"},
  )
  assert folders.status_code == 409
  assert not (root / NFC).exists() and not (root / NFD).exists()


def test_a_write_waiting_its_turn_sees_the_name_made_meanwhile(client, auth, db):
  """The name is checked once the write has the project's lock, not before."""
  from app import fs_locks
  project = _project(client, auth)
  root = _root(db, project)
  real = fs_locks.source_dir_lock

  class Taken:
    """The lock's last holder made the other spelling just before letting go."""
    def __init__(self, key):
      self.lock = real(key)

    async def __aenter__(self):
      await self.lock.__aenter__()
      (root / NFC).write_text("theirs\n")

    async def __aexit__(self, *exc):
      return await self.lock.__aexit__(*exc)

  with pytest.MonkeyPatch.context() as patch:
    patch.setattr(fs_locks, "source_dir_lock", Taken)
    assert _write(client, auth, project, NFD).status_code == 409
    assert client.post(f"/api/projects/{project}/folder", headers=auth, json={"path": NFD}).status_code == 409
    assert _changeset(client, auth, project, {"path": NFD, "content": "x"}).status_code == 409
  assert not (root / NFD).exists()


def test_a_changeset_can_rename_a_file_to_its_plain_form_and_later_edits_follow(client, auth, db):
  project = _project(client, auth)
  root = _root(db, project)
  assert _write(client, auth, project, NFD, "old\n").status_code == 200
  base = client.get(f"/api/projects/{project}/file", headers=auth, params={"path": NFD}).json()["revision"]
  renamed = _changeset(client, auth, project, {
    "path": NFC, "from_path": NFD, "content": "old\n", "base_revision": base,
  })
  assert renamed.status_code == 200, renamed.text
  assert not (root / NFD).exists()
  # An edit made on the old spelling goes to the file where it is now.
  edited = _changeset(client, auth, project, {"path": NFD, "content": "new\n", "base_revision": base}, txn="txn-names-2")
  assert edited.status_code == 200, edited.text
  assert edited.json()["outcomes"][0]["path"] == NFC
  assert (root / NFC).read_text() == "new\n"
  assert not (root / NFD).exists()
  # A removal and a new file, as Git describes the same rename.
  now = client.get(f"/api/projects/{project}/file", headers=auth, params={"path": NFC}).json()["revision"]
  back = _changeset(client, auth, project, {"path": NFC, "content": None, "base_revision": now},
                    {"path": NFD, "content": "new\n"}, txn="txn-names-3")
  assert back.status_code == 200, back.text
  assert (root / NFD).exists() and not (root / NFC).exists()


def test_a_removal_that_does_not_happen_frees_no_name(client, auth, db):
  project = _project(client, auth)
  root = _root(db, project)
  assert _write(client, auth, project, NFC, "theirs\n").status_code == 200
  kept = _changeset(client, auth, project, {"path": NFC, "content": None, "base_revision": "0" * 64},
                    {"path": NFD, "content": "mine\n"})
  assert kept.status_code == 409
  assert (root / NFC).read_text() == "theirs\n"


@pytest.mark.parametrize("by_member", [True, False])
def test_a_removal_with_no_room_to_back_up_frees_no_name(client, auth, db, monkeypatch, by_member):
  """The file it would remove is too large for a version and cannot be
  copied, so it stays: a new file that reads the same would stand beside it."""
  from app import project_versions
  from tests.test_project_write_path import _on_another_volume, _originals_kept, _shared_file
  project, member, root = _shared_file(client, auth, db, "one\n")
  (root / NFC).write_text("m" * 200)
  base = client.get(f"/api/projects/{project}/file", headers=auth, params={"path": NFC}).json()["revision"]
  monkeypatch.setattr(project_versions, "MAX_VERSION_BYTES", 64)
  _on_another_volume(monkeypatch, free_bytes=10**9)
  monkeypatch.setattr(project_versions, "_room_to_copy", lambda _size: False)
  as_whom = member if by_member else auth
  changes = {"path": NFC, "content": None, "base_revision": base}, {"path": NFD, "content": "mine\n"}
  refused = _changeset(client, as_whom, project, *changes, {"path": "beside.md", "content": "too\n"})
  assert refused.status_code == 409 and refused.json()["detail"]["code"] == "name_reads_the_same"
  assert (root / NFC).read_text() == "m" * 200
  assert not (root / NFD).exists() and not (root / "beside.md").exists() and _originals_kept(project) == []
  # With room for the copy it is an ordinary rename to the other form.
  monkeypatch.setattr(project_versions, "_room_to_copy", lambda _size: True)
  assert _changeset(client, as_whom, project, *changes, txn="txn-names-2").status_code == 200
  assert (root / NFD).read_text() == "mine\n" and not (root / NFC).exists()


@pytest.mark.parametrize("blank", [" ", "\t"])
def test_a_file_already_named_with_only_spaces_stays_usable(client, auth, db, blank):
  project = _project(client, auth)
  root = _root(db, project)
  (root / "docs").mkdir()
  for path in (f"docs/{blank}", "plain.md"):
    (root / path).write_text("old\n")

  def revision(path):
    return workspace_files.file_revision(root / path)

  def save(path, content, expected):
    return client.put(f"/api/projects/{project}/file", headers=auth, params={"path": path},
                      json={"content": content, "expected_revision": expected})

  path = f"docs/{blank}"
  assert save(path, "text\n", revision(path)).status_code == 200
  as_bytes = client.put(f"/api/projects/{project}/file-bytes", headers={**auth, "If-Match": f'"{revision(path)}"'},
                        params={"path": path}, content=b"bytes\n")
  assert as_bytes.status_code == 200, as_bytes.text
  assert _move(client, auth, project, path, f"notes/{blank}", create_parents=True).status_code == 200
  path = f"notes/{blank}"
  assert (root / path).read_text() == "bytes\n"
  # A new name of only spaces, or a path that names a folder, is still refused.
  assert save(f"new/{blank}", "x", None).status_code == 400
  assert _move(client, auth, project, "plain.md", f"new/{blank}", create_parents=True).status_code == 400
  assert save("new/", "x", None).status_code == 400
  assert _changeset(client, auth, project, {"path": "new/", "content": "x"}).status_code == 400
  assert not (root / "new").exists()
  edit = {"path": path, "content": "again\n", "base_revision": revision(path)}
  assert _changeset(client, auth, project, edit, txn="txn-names-2").status_code == 200
  gone = {"path": path, "content": None, "base_revision": revision(path)}
  assert _changeset(client, auth, project, gone, txn="txn-names-3").status_code == 200
  assert not (root / path).exists()


def test_moving_without_renaming_keeps_a_name_as_it_is(client, auth, db):
  project = _project(client, auth)
  root = _root(db, project)
  (root / HIDDEN).write_text("old\n")
  (root / "odd\tfolder").mkdir()
  assert _move(client, auth, project, HIDDEN, f"notes/{HIDDEN}", create_parents=True).status_code == 200
  assert _move(client, auth, project, "odd\tfolder", "notes/odd\tfolder").status_code == 200
  assert (root / "notes" / HIDDEN).read_text() == "old\n"
  revision = client.get(f"/api/projects/{project}/file", headers=auth, params={"path": f"notes/{HIDDEN}"}).json()["revision"]
  back = _changeset(client, auth, project, {
    "path": HIDDEN, "from_path": f"notes/{HIDDEN}", "content": "old\n", "base_revision": revision,
  })
  assert back.status_code == 200, back.text
  # A new folder on the way, a new hidden name, or a look-alike there still counts.
  assert _move(client, auth, project, HIDDEN, f"bad\u200b/{HIDDEN}", create_parents=True).status_code == 400
  assert _move(client, auth, project, HIDDEN, "other\u200bname.md").status_code == 400
  (root / NFD).write_text("a\n")
  (root / "notes" / NFC).write_text("b\n")
  assert _move(client, auth, project, NFD, f"notes/{NFD}").status_code == 409


def _bring_back(client, auth, project, path):
  history = client.get(f"/api/projects/{project}/history", headers=auth, params={"path": path}).json()
  return client.post(f"/api/projects/{project}/restore", headers=auth, json={
    "path": path, "revision": history["changes"][0]["base_revision"], "expected_revision": history["current_revision"],
  })


def test_a_deleted_file_comes_back_under_the_name_it_had(client, auth, db):
  project = _project(client, auth)
  root = _root(db, project)
  path = "odd\u200bfolder/odd\u200bname.md"
  (root / path).parent.mkdir()
  (root / path).write_text("old\n")
  assert client.delete(f"/api/projects/{project}/file", headers=auth, params={"path": path}).status_code == 200
  (root / path).parent.rmdir()
  back = _bring_back(client, auth, project, path)
  assert back.status_code == 200, back.text
  assert (root / path).read_text() == "old\n"


def test_a_deleted_file_does_not_come_back_beside_one_that_reads_the_same(client, auth, db):
  project = _project(client, auth)
  assert _write(client, auth, project, NFD, "first\n").status_code == 200
  assert client.delete(f"/api/projects/{project}/file", headers=auth, params={"path": NFD}).status_code == 200
  assert _write(client, auth, project, NFC, "second\n").status_code == 200
  refused = _bring_back(client, auth, project, NFD)
  assert refused.status_code == 409
  assert refused.json()["detail"]["code"] == "name_reads_the_same"
  assert not (_root(db, project) / NFD).exists()
