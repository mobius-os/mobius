"""A private project keeps its own history by itself (``project_history``)."""

import asyncio
import os
import subprocess
from pathlib import Path

import pytest

from app import models, project_git, project_history
from app.project_history import Actor

YOU = Actor("owner", "Lea")


def _project(client, auth) -> str:
  made = client.post("/api/projects", headers=auth, json={"name": "Bakery"})
  assert made.status_code in (200, 201), made.text
  return made.json()["id"]


def _root(db, pid) -> Path:
  return Path(os.environ["DATA_DIR"]) / db.get(models.Project, pid).root_path


@pytest.fixture
def project(client, auth, db):
  pid = _project(client, auth)
  yield pid, _root(db, pid)
  project_history.forget(pid)


def _listed(client, auth, pid) -> list[dict]:
  answer = client.get(f"/api/projects/{pid}/history", headers=auth)
  assert answer.status_code == 200, answer.text
  assert answer.json()["recorded"] is True
  return answer.json()["versions"]


def _undo(client, auth, pid, version):
  return client.post(f"/api/projects/{pid}/history/{version}/undo", headers=auth)


def _chat(db, pid, title="Order form") -> str:
  chat = models.Chat(id=f"chat-{os.urandom(6).hex()}", title=title, project_id=pid)
  db.add(chat)
  db.commit()
  return chat.id


def test_a_version_names_what_changed_and_an_unchanged_project_gets_none(client, auth, project):
  pid, root = project
  (root / "index.html").write_text("one\n")
  assert project_history.record(pid, root, YOU)
  assert project_history.record(pid, root, YOU) is None
  (root / "index.html").write_text("two\nthree\n")
  project_history.record(pid, root, YOU)
  (root / "index.html").rename(root / "home.html")
  project_history.record(pid, root, YOU)
  (root / "a").write_text("a")
  (root / "b").write_text("b")
  project_history.record(pid, root, Actor.agent("c1", "Order form"), title="Added\nan order\x00 form")
  listed = _listed(client, auth, pid)
  assert [version["title"] for version in listed] == [
    "Added an order form", "Renamed index.html to home.html", "Edited index.html", "The project so far",
  ]
  assert [version["first"] for version in listed] == [False, False, False, True]
  assert (listed[0]["chat_id"], listed[0]["actor_name"], listed[2]["actor_key"]) == ("c1", "Order form", "owner")
  assert listed[2]["files"] == [{"path": "index.html", "status": "modified", "additions": 2, "deletions": 1}]
  older = client.get(f"/api/projects/{pid}/history?before={listed[2]['id']}", headers=auth).json()
  assert [version["title"] for version in older["versions"]] == ["The project so far"]
  diff = client.get(f"/api/projects/{pid}/history/{listed[2]['id']}/diff?path=index.html", headers=auth).json()
  assert "-one" in diff["patch"] and "+three" in diff["patch"] and diff["status"] == "modified"


def test_a_versions_diff_holds_the_whole_file_unless_it_is_large(client, auth, project, monkeypatch):
  pid, root = project
  lines = [f"line {number}" for number in range(100)]
  (root / "a.txt").write_text("\n".join(lines))
  project_history.record(pid, root, YOU)
  (root / "a.txt").write_text("\n".join([*lines[:50], "new", *lines[50:]]))
  version = project_history.record(pid, root, YOU)
  whole = project_history.file_diff(pid, version, "a.txt")
  assert whole["whole"] and " line 0\n" in whole["patch"] and " line 98\n" in whole["patch"]
  monkeypatch.setattr(project_history, "WHOLE_FILE_MAX_BYTES", 100)
  near = project_history.file_diff(pid, version, "a.txt")
  assert not near["whole"] and "+new\n" in near["patch"] and " line 0\n" not in near["patch"]


def test_versions_hold_no_credentials_and_leave_the_projects_own_git_alone(client, auth, project):
  pid, root = project
  subprocess.run(["git", "init", "-q", "-b", "work", str(root)], check=True)
  (root / ".gitattributes").write_text("* text=auto\n*.md filter=evil\n")
  (root / ".gitignore").write_text("build/\n")
  for path, content in {
    "notes.md": b"a\r\n", "logo.bin": bytes(range(256)), "sub dir/ž\n.txt".replace("\n", ""): b"x",
    ".env": b"KEY=secret", "key.pem": b"secret", "build/out.js": b"x",
  }.items():
    (root / path).parent.mkdir(exist_ok=True)
    (root / path).write_bytes(content)
  first = project_history.record(pid, root, YOU)
  version, = _listed(client, auth, pid)
  assert {file["path"] for file in version["files"]} == {
    ".gitattributes", ".gitignore", "notes.md", "logo.bin", "sub dir/ž.txt",
  }
  repo = project_history.repository(pid)
  kept = subprocess.run(["git", "--git-dir", str(repo), "show", f"{first}:notes.md"], capture_output=True, check=True)
  assert kept.stdout == b"a\r\n"  # byte for byte, whatever .gitattributes asks
  own = subprocess.run(["git", "-C", str(root), "log"], capture_output=True)
  assert own.returncode != 0  # no commit appeared in the project's own repository


def test_undo_takes_back_every_file_of_one_version_and_keeps_later_work(client, auth, project):
  pid, root = project
  (root / "index.html").write_text("title\nmenu\nfooter\n")
  (root / "old.txt").write_text("old\n")
  project_history.record(pid, root, YOU)
  (root / "index.html").write_text("title\nmenu\norder\nfooter\n")
  (root / "order.html").write_text("form\n")
  (root / "old.txt").unlink()
  order = project_history.record(pid, root, Actor.agent("c", "Orders"), title="Added orders")
  (root / "index.html").write_text("TITLE\nmenu\norder\nfooter\n")
  done = _undo(client, auth, pid, order)
  assert done.status_code == 200, done.text
  assert (root / "index.html").read_text() == "TITLE\nmenu\nfooter\n"
  assert not (root / "order.html").exists() and (root / "old.txt").read_text() == "old\n"
  undid, edit, undone, _first = _listed(client, auth, pid)
  assert (undid["title"], undid["undoes"], edit["title"]) == ("Undid: Added orders", order, "Edited index.html")
  assert undone["undone_by"] == undid["id"] and undid["undone_by"] is None
  assert _undo(client, auth, pid, undid["id"]).status_code == 200
  assert (root / "index.html").read_text() == "TITLE\nmenu\norder\nfooter\n"
  assert (root / "order.html").read_text() == "form\n" and not (root / "old.txt").exists()
  back, undid, _edit, undone, _first = _listed(client, auth, pid)
  assert back["title"] == "Put back: Added orders"
  assert undid["undone_by"] == back["id"] and undone["undone_by"] is None


def test_undo_changes_nothing_when_later_work_is_on_the_same_lines(client, auth, project):
  pid, root = project
  (root / "a.txt").write_text("a\n")
  (root / "b.txt").write_text("b\n-\n-\nend\n")
  project_history.record(pid, root, YOU)
  (root / "a.txt").write_text("a2\n")
  (root / "b.txt").write_text("b2\n-\n-\nend\n")
  both = project_history.record(pid, root, YOU, title="Changed both")
  # Of the later work on that file, only what is on the same lines is named.
  for text, title in (("b2\n-\n-\nEND\n", "Changed the end"), ("b3\n-\n-\nEND\n", "Changed b again"),
                      ("b3\n-\n-\nend\n", "Changed the end back")):
    (root / "b.txt").write_text(text)
    project_history.record(pid, root, YOU, title=title)
  refused = _undo(client, auth, pid, both)
  assert refused.status_code == 409
  assert refused.json()["detail"]["paths"] == ["b.txt"]
  assert refused.json()["detail"]["titles"] == ["Changed b again"]
  assert (root / "a.txt").read_text() == "a2\n" and (root / "b.txt").read_text() == "b3\n-\n-\nend\n"


def test_undo_refuses_the_first_version_and_ids_that_are_not_versions(client, auth, project):
  pid, root = project
  (root / "a.txt").write_text("a\n")
  first = project_history.record(pid, root, YOU)
  for version in (first, "0" * 40, "main", "--help"):
    assert _undo(client, auth, pid, version).status_code == 404
  assert client.get(f"/api/projects/{pid}/history/{first}", headers=auth).json()["title"] == "The project so far"
  assert client.get(f"/api/projects/{pid}/history/{'0' * 40}", headers=auth).status_code == 404
  assert (root / "a.txt").exists()


def test_a_turn_is_one_version_apart_from_what_people_changed_before_it(client, auth, db, project):
  pid, root = project
  chat = _chat(db, pid)
  (root / "a.txt").write_text("mine\n")

  async def run(title):
    async with project_history.turn(chat):
      (root / "b.txt").write_text(f"{title}\n")
      (root / "c.txt").write_text(f"{title}\n")
      project_history._start(pid)  # people's quiet time never records half a turn
      await asyncio.sleep(0)
      if title:
        project_history.name_turn(chat, title)

  asyncio.run(run("Added two files"))
  asyncio.run(run(None))
  listed = _listed(client, auth, pid)
  assert [(version["title"], version["actor_key"]) for version in listed] == [
    ("Edited 2 files", f"agent:{chat}"), ("Added two files", f"agent:{chat}"), ("The project so far", "owner"),
  ]


def test_a_failed_recording_never_reaches_the_turn_and_is_made_up_next_time(client, auth, db, project, monkeypatch):
  pid, root = project
  chat = _chat(db, pid)
  real = project_history.record
  monkeypatch.setattr(project_history, "record", lambda *_a, **_k: (_ for _ in ()).throw(OSError("disk")))

  async def run():
    async with project_history.turn(chat):
      (root / "a.txt").write_text("a\n")

  asyncio.run(run())
  monkeypatch.setattr(project_history, "record", real)
  (project_history.repository(pid)).mkdir(parents=True)
  (project_history.repository(pid) / "index.lock").write_text("")  # a process killed while writing
  asyncio.run(run())
  assert [file["path"] for file in _listed(client, auth, pid)[0]["files"]] == ["a.txt"]


def test_a_shared_project_and_someone_else_get_no_history(client, auth, db, project):
  pid, root = project
  (root / "a.txt").write_text("a\n")
  project_history.record(pid, root, YOU)
  assert client.get(f"/api/projects/{pid}/history").status_code in (401, 403)
  invite = client.post(f"/api/projects/{pid}/invites", headers=auth, json={}).json()
  joined = client.post("/api/projects/invites/redeem", json={
    "invite": invite["join_url"].split("#", 1)[1], "display_name": "Mia",
  })
  member = {"Authorization": f"Bearer {joined.json()['access_token']}"}
  assert client.get(f"/api/projects/{pid}/history", headers=member).status_code in (401, 403)
  assert client.get(f"/api/projects/{pid}/history", headers=auth).json()["recorded"] is False


def test_connecting_github_needs_no_versioning_step_and_sends_no_credentials(client, auth, db, project):
  pid, root = project
  (root / "index.html").write_text("hi\n")
  (root / ".env").write_text("KEY=secret\n")
  project_history.record(pid, root, YOU)
  refused = client.post(f"/api/projects/{pid}/git/remote", headers=auth, json={"repository": "not a repository"})
  assert refused.status_code in (409, 422) and not (root / ".git").exists()
  connected = client.post(f"/api/projects/{pid}/git/remote", headers=auth, json={"repository": "lea/bakery"})
  assert connected.status_code == 200, connected.text
  assert connected.json()["ahead"] == 1 and connected.json()["dirty"] is False
  files = subprocess.run(["git", "-C", str(root), "ls-files"], capture_output=True, text=True, check=True).stdout
  assert files.split() == ["index.html"]
  assert project_git.project_status(root)["changes"] == []


def test_an_agent_names_its_turn_in_its_chat_note(monkeypatch):
  from app.silent_chat_note import split_notes
  from app.routes.chat_continuity import CheckpointBody
  block = split_notes(
    'Done.\n[[mobius:chat-note]]\n{"project_change": "Added an order form"}\n[[/mobius:chat-note]]\n', final=True,
  ).blocks[0]
  assert CheckpointBody.model_validate(block.fields).project_change == "Added an order form"


def test_a_purged_project_takes_its_history_along(client, auth, db, project):
  from datetime import timedelta
  from app.project_retention import purge_expired_project_tombstones
  from app.timeutil import SOFT_DELETE_TTL, now_naive_utc
  pid, root = project
  (root / "a.txt").write_text("a\n")
  project_history.record(pid, root, YOU)
  row = db.get(models.Project, pid)
  row.deleted_at = now_naive_utc() - SOFT_DELETE_TTL - timedelta(days=1)
  db.commit()
  assert purge_expired_project_tombstones(db) == [pid]
  assert not project_history.repository(pid).exists()
