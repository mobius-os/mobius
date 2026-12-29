"""A project keeps its own history by itself (``project_history``)."""

import asyncio
import json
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


def _record(pid, root, by=YOU, title=None) -> str | None:
  """What a private project's files hold now, as one version ``by``."""
  project = project_history.Recorded(pid, root, YOU)
  made = project_history.record(project, turn_of=by, fallback=by, title=title)
  assert len(made) <= 1
  return made[0] if made else None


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
  assert _record(pid, root, YOU)
  assert _record(pid, root, YOU) is None
  (root / "index.html").write_text("two\nthree\n")
  _record(pid, root, YOU)
  (root / "index.html").rename(root / "home.html")
  _record(pid, root, YOU)
  (root / "a").write_text("a")
  (root / "b").write_text("b")
  _record(pid, root, Actor.agent("c1", "Order form"), title="Added\nan order\x00 form")
  listed = _listed(client, auth, pid)
  assert [version["title"] for version in listed] == [
    "Added an order form", "Renamed index.html to home.html", "Edited index.html", "The project so far",
  ]
  assert [version["first"] for version in listed] == [False, False, False, True]
  assert [version["authors"][0]["agent"] for version in listed] == [True, False, False, False]
  assert listed[2]["authors"][0]["you"] is True
  assert listed[2]["files"] == [{"path": "index.html", "status": "modified", "additions": 2, "deletions": 1}]
  older = client.get(f"/api/projects/{pid}/history?before={listed[2]['id']}", headers=auth).json()
  assert [version["title"] for version in older["versions"]] == ["The project so far"]
  diff = client.get(f"/api/projects/{pid}/history/{listed[2]['id']}/diff?path=index.html", headers=auth).json()
  assert "-one" in diff["patch"] and "+three" in diff["patch"] and diff["status"] == "modified"
  for unchanged in ("a", "never.txt"):
    missing = client.get(f"/api/projects/{pid}/history/{listed[2]['id']}/diff?path={unchanged}", headers=auth)
    assert missing.status_code == 404


def test_a_versions_diff_holds_the_whole_file_unless_it_is_large(client, auth, project, monkeypatch):
  pid, root = project
  lines = [f"line {number}" for number in range(100)]
  (root / "a.txt").write_text("\n".join(lines))
  _record(pid, root, YOU)
  (root / "a.txt").write_text("\n".join([*lines[:50], "new", *lines[50:]]))
  version = _record(pid, root, YOU)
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
  first = _record(pid, root, YOU)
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
  _record(pid, root, YOU)
  (root / "index.html").write_text("title\nmenu\norder\nfooter\n")
  (root / "order.html").write_text("form\n")
  (root / "old.txt").unlink()
  order = _record(pid, root, Actor.agent("c", "Orders"), title="Added orders")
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
  _record(pid, root, YOU)
  (root / "a.txt").write_text("a2\n")
  (root / "b.txt").write_text("b2\n-\n-\nend\n")
  both = _record(pid, root, YOU, title="Changed both")
  # Of the later work on that file, only what is on the same lines is named.
  for text, title in (("b2\n-\n-\nEND\n", "Changed the end"), ("b3\n-\n-\nEND\n", "Changed b again"),
                      ("b3\n-\n-\nend\n", "Changed the end back")):
    (root / "b.txt").write_text(text)
    _record(pid, root, YOU, title=title)
  refused = _undo(client, auth, pid, both)
  assert refused.status_code == 409
  assert refused.json()["detail"]["paths"] == ["b.txt"]
  assert refused.json()["detail"]["titles"] == ["Changed b again"]
  assert (root / "a.txt").read_text() == "a2\n" and (root / "b.txt").read_text() == "b3\n-\n-\nend\n"


def test_undoing_during_an_agents_turn_leaves_its_unfinished_work_credited_to_it(client, auth, db, project):
  pid, root = project
  (root / "a.txt").write_text("one\n")
  _record(pid, root, YOU)
  (root / "a.txt").write_text("two\n")
  second = _record(pid, root, YOU)
  chat = _chat(db, pid)

  async def run():
    async with project_history.turn(chat):
      (root / "b.txt").write_text("half\n")
      undone = await asyncio.to_thread(_undo, client, auth, pid, second)
      assert undone.status_code == 200, undone.text
  asyncio.run(run())
  listed = _listed(client, auth, pid)
  assert [(version["title"], version["authors"][0]["agent"]) for version in listed[:2]] == [
    ("Added b.txt", True), ("Undid: Edited a.txt", False),
  ]


def test_undo_refuses_the_first_version_and_ids_that_are_not_versions(client, auth, project):
  pid, root = project
  (root / "a.txt").write_text("a\n")
  first = _record(pid, root, YOU)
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
  assert [(version["title"], version["authors"][0]["agent"]) for version in listed] == [
    ("Edited 2 files", True), ("Added two files", True), ("The project so far", False),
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


# -- shared projects ----------------------------------------------------------------

def _join(client, auth, pid, name="Mia") -> dict:
  invite = client.post(f"/api/projects/{pid}/invites", headers=auth, json={"invitee_name": name}).json()
  joined = client.post("/api/projects/invites/redeem", json={
    "invite": invite["join_url"].split("#", 1)[1], "display_name": name,
  })
  assert joined.status_code == 200, joined.text
  asyncio.run(project_history._record_now(pid))  # as the server does when someone joins
  return {"Authorization": f"Bearer {joined.json()['access_token']}", "id": joined.json()["member_id"]}


def _bearer(who) -> dict:
  return {"Authorization": who["Authorization"]}


def _save(client, who, pid, path, content):
  now = client.get(f"/api/projects/{pid}/file?path={path}", headers=_bearer(who))
  saved = client.put(f"/api/projects/{pid}/file?path={path}", headers=_bearer(who), json={
    "content": content, "expected_revision": now.json()["revision"] if now.status_code == 200 else None,
  })
  assert saved.status_code == 200, saved.text


def _agent_writes(pid, root, chat, files):
  """What an agent's own copy publishes."""
  from app import project_mutations, project_versions
  project_mutations.apply_changes(project_id=pid, root=root, actor_key=f"agent:{chat}", display_name="Orders", builds=False, agents_turn=True, changes=[
    project_mutations.Change(
      path=path, content=content,
      base_revision=project_versions.keep(pid, (root / path).read_bytes()) if (root / path).exists() else None,
    ) for path, content in files.items()
  ])


def _by(version) -> list[str]:
  return [("you" if one["you"] else one["name"]) + ("'s agent" if one["agent"] else "") for one in version["authors"]]


def _quiet(pid):
  asyncio.run(project_history._record_now(pid))


def _summary(listed) -> list:
  return [(version["title"], _by(version), sorted(file["path"] for file in version["files"])) for version in listed]


def test_each_person_in_a_shared_project_gets_versions_of_their_own_work(client, auth, db, project):
  pid, root = project
  (root / "index.html").write_text("one\n")
  mia, zoe = _join(client, auth, pid), _join(client, auth, pid, "Zoe")
  _save(client, mia, pid, "menu.html", "menu\n")
  _save(client, auth, pid, "about.html", "about\n")
  _save(client, zoe, pid, "index.html", "two\n")
  _save(client, mia, pid, "index.html", "three\n")
  _quiet(pid)
  _quiet(pid)
  assert _summary(_listed(client, auth, pid)) == [
    ("Added menu.html", ["Mia"], ["menu.html"]),
    ("Edited index.html", ["Zoe", "Mia"], ["index.html"]),
    ("Added about.html", ["you"], ["about.html"]),
    ("The project so far", ["you"], ["index.html"]),
  ]
  # A folder moved, or a file changed outside Möbius, has its author too.
  (root / "pages").mkdir()
  (root / "pages" / "x.html").write_text("x\n")
  _quiet(pid)
  moved = client.post(f"/api/projects/{pid}/move", headers=_bearer(zoe), json={"from_path": "pages", "to_path": "site"})
  assert moved.status_code == 200, moved.text
  _quiet(pid)
  assert _summary(_listed(client, auth, pid))[:2] == [
    ("Renamed pages/x.html to site/x.html", ["Zoe"], ["pages/x.html", "site/x.html"]),
    ("Added pages/x.html", ["you"], ["pages/x.html"]),
  ]


def test_an_agents_turn_in_a_shared_project_holds_only_its_own_work(client, auth, db, project):
  pid, root = project
  (root / "index.html").write_text("one\n")
  mia = _join(client, auth, pid)
  chat, other = _chat(db, pid), _chat(db, pid, "Colors")

  async def run():
    async with project_history.turn(other):
      async with project_history.turn(chat):
        _agent_writes(pid, root, chat, {"order.html": b"form\n", "index.html": b"one\norder\n"})
        _agent_writes(pid, root, other, {"colors.css": b"red\n"})
        await asyncio.to_thread(_save, client, mia, pid, "mia.txt", "hi\n")
        project_history.name_turn(chat, "Added an order form")
        await project_history._record_now(pid)  # quiet: only people's work, never an agent's half
      _agent_writes(pid, root, other, {"colors.css": b"blue\n"})
      project_history.name_turn(other, "Made it blue")

  asyncio.run(run())
  assert _summary(_listed(client, auth, pid)) == [
    ("Made it blue", ["you's agent"], ["colors.css"]),
    ("Added an order form", ["you's agent"], ["index.html", "order.html"]),
    ("Added mia.txt", ["Mia"], ["mia.txt"]),
    ("The project so far", ["you"], ["index.html"]),
  ]
  assert project_history._working == {}
  seen = client.get(f"/api/projects/{pid}/history", headers=_bearer(mia))
  assert [_by(version) for version in seen.json()["versions"]][-1] == ["you"]
  assert "Order form" not in seen.text and chat not in seen.text  # the owner's chat stays hers


def test_a_member_sees_only_versions_made_since_they_joined(client, auth, db, project):
  pid, root = project
  (root / "a.txt").write_text("a\n")
  first = _record(pid, root, YOU)
  (root / "a.txt").write_text("secret plan\n")
  secret = _record(pid, root, YOU, title="Wrote the secret plan")
  (root / "a.txt").write_text("a\nb\n")  # not kept yet when she joins
  mia = _join(client, auth, pid)
  assert _listed(client, _bearer(mia), pid) == []
  hidden = _listed(client, auth, pid)[0]["id"]
  _save(client, mia, pid, "a.txt", "a\nb\nc\n")
  _quiet(pid)
  hers, = _listed(client, _bearer(mia), pid)
  assert (_by(hers), hers["first"]) == (["you"], False)
  for version in (first, secret, hidden):
    for url in (f"history/{version}", f"history/{version}/diff?path=a.txt", f"history?before={version}"):
      assert client.get(f"/api/projects/{pid}/{url}", headers=_bearer(mia)).status_code == 404, url
    assert _undo(client, _bearer(mia), pid, version).status_code == 404
  assert client.get(f"/api/projects/{pid}/history?before={hers['id']}", headers=_bearer(mia)).json()["versions"] == []
  diff = client.get(f"/api/projects/{pid}/history/{hers['id']}/diff?path=a.txt", headers=_bearer(mia)).json()
  assert "+c" in diff["patch"] and "secret" not in diff["patch"]

  # What the owner undoes from before is a change she sees, not its name.
  (root / "b.txt").write_text("b\n")
  _quiet(pid)
  zoe = _join(client, auth, pid, "Zoe")
  added = _listed(client, auth, pid)[0]["id"]
  undid = _undo(client, auth, pid, added).json()["version"]
  assert _undo(client, auth, pid, undid).status_code == 200
  titles = [(version["title"], version["undoes"]) for version in _listed(client, _bearer(zoe), pid)]
  assert titles == [("Put back an earlier change", undid), ("Undid an earlier change", None)]
  assert _listed(client, auth, pid)[0]["title"] == "Put back: Added b.txt"

  # Outsiders and people who left see nothing.
  assert client.get(f"/api/projects/{pid}/history").status_code in (401, 403)
  assert client.delete(f"/api/projects/{pid}/members/{mia['id']}", headers=auth).status_code == 204
  assert client.get(f"/api/projects/{pid}/history", headers=_bearer(mia)).status_code in (401, 403)


def test_a_member_undoes_a_version_and_leaves_others_unsaved_work_alone(client, auth, db, project):
  pid, root = project
  (root / "a.txt").write_text("one\ntwo\nthree\n")
  mia = _join(client, auth, pid)
  _save(client, auth, pid, "a.txt", "one\nTWO\nthree\n")
  _quiet(pid)
  version = _listed(client, _bearer(mia), pid)[0]["id"]
  _save(client, auth, pid, "a.txt", "one\nTWO\nthree\nfour\n")
  _save(client, auth, pid, "other.txt", "still typing\n")
  done = _undo(client, _bearer(mia), pid, version)
  assert done.status_code == 200, done.text
  assert (root / "a.txt").read_text() == "one\ntwo\nthree\nfour\n"
  assert _summary(_listed(client, auth, pid))[:2] == [
    ("Undid: Edited a.txt", ["Mia"], ["a.txt"]), ("Edited a.txt", ["you"], ["a.txt"]),
  ]
  _quiet(pid)
  assert _summary(_listed(client, auth, pid))[0] == ("Added other.txt", ["you"], ["other.txt"])


def test_an_empty_shared_project_and_a_lost_record_of_it(client, auth, db, project):
  pid, root = project
  mia = _join(client, auth, pid)
  assert _listed(client, _bearer(mia), pid) == []
  _save(client, mia, pid, "a.txt", "a\n")
  _quiet(pid)
  assert len(_listed(client, _bearer(mia), pid)) == 1
  # Losing where she started shows less, never more.
  project_history._shared_file(pid).unlink()
  assert _listed(client, _bearer(mia), pid) == []
  assert len(_listed(client, auth, pid)) == 1


def test_what_an_agents_own_copy_publishes_last_is_in_its_turns_version(client, auth, db, project, monkeypatch):
  """A whole turn (``chat.run_chat``) but for the model: the agent works in
  its own copy, and its last edits publish only once it is done. A member's
  own agent's work is the member's."""
  from app import agent_workspaces, chat as chat_mod
  pid, root = project
  (root / "index.html").write_text("one\n")
  mia = _join(client, auth, pid)
  mine, hers = _chat(db, pid), _chat(db, pid, "Mia's private plan")
  db.add(models.ProjectGuestChat(chat_id=hers, member_id=mia["id"]))
  db.commit()

  async def admitted(*_args, **_kwargs):
    return None, ()

  async def work(_messages, *, chat_id, **_kwargs):
    ws = agent_workspaces.active(chat_id)
    assert ws.folder != root
    name = "order.html" if chat_id == mine else "prices.html"
    (ws.folder / name).write_text("new\n")
    project_history.name_turn(chat_id, f"Added {name.split('.')[0]}")
    return chat_mod.chat_queue.TerminalDisposition.FAILED_LEAVE_MARKER

  monkeypatch.setattr(chat_mod, "_admit_run", admitted)
  monkeypatch.setattr(chat_mod, "_run_chat_impl", work)
  asyncio.run(chat_mod.run_chat([], chat_id=mine))
  asyncio.run(chat_mod.run_chat([], chat_id=hers))
  assert (root / "order.html").exists() and (root / "prices.html").exists()
  assert _summary(_listed(client, auth, pid))[:2] == [
    ("Added prices", ["Mia"], ["prices.html"]), ("Added order", ["you's agent"], ["order.html"]),
  ]


def test_a_change_larger_than_the_log_is_still_its_authors(client, auth, db, project, monkeypatch):
  from app import project_activity
  pid, root = project
  (root / "a.txt").write_text("a\n")
  _join(client, auth, pid)
  _save(client, auth, pid, "before.txt", "b\n")
  _quiet(pid)
  monkeypatch.setattr(project_activity, "PROJECT_CHANGE_LIMIT", 5)
  _agent_writes(pid, root, "c", {f"page-{number}.html": b"x\n" for number in range(12)})
  _quiet(pid)
  latest = _listed(client, auth, pid)[0]
  assert (_by(latest), latest["file_count"]) == (["you's agent"], 12)


def test_a_project_shared_in_the_middle_of_a_turn_credits_the_agent(client, auth, db, project):
  pid, root = project
  (root / "a.txt").write_text("a\n")
  chat = _chat(db, pid)

  async def run():
    async with project_history.turn(chat):
      (root / "b.txt").write_text("b\n")
      await asyncio.to_thread(_join, client, auth, pid)

  asyncio.run(run())
  assert _summary(_listed(client, auth, pid))[0] == ("Added b.txt", ["you's agent"], ["b.txt"])


def test_connecting_github_needs_no_versioning_step_and_sends_no_credentials(client, auth, db, project):
  pid, root = project
  (root / "index.html").write_text("hi\n")
  (root / ".env").write_text("KEY=secret\n")
  (root / "Secrets").mkdir()
  for name in (".ENV", "Server.PEM", "prod.Key", "Credentials.json", "Secrets.json", ".Env.local", "Secrets/id_RSA"):
    (root / name).write_text("secret\n")
  _record(pid, root, YOU)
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
  _record(pid, root, YOU)
  row = db.get(models.Project, pid)
  row.deleted_at = now_naive_utc() - SOFT_DELETE_TTL - timedelta(days=1)
  db.commit()
  assert purge_expired_project_tombstones(db) == [pid]
  assert not project_history.repository(pid).exists()


# -- files that only began or stopped being kept ----------------------------------------

def _version(client, auth, pid, version) -> dict:
  return client.get(f"/api/projects/{pid}/history/{version}", headers=auth).json()


def _files(version) -> dict:
  return {file["path"]: file["status"] for file in version["files"]}


def test_undoing_a_gitignore_change_leaves_the_files_it_took_in_or_left_out(client, auth, project):
  pid, root = project
  (root / "uploads").mkdir()
  (root / "uploads" / "photo.txt").write_text("photo\n")
  (root / ".gitignore").write_text("uploads/\n")
  _record(pid, root)
  (root / ".gitignore").write_text("build/\n")
  taken_in = _record(pid, root, Actor.agent("c", "Orders"), title="Kept the uploads")
  seen = _version(client, auth, pid, taken_in)
  assert (_files(seen), seen["aside"], seen["aside_count"]) == ({".gitignore": "modified"}, ["uploads/photo.txt"], 1)
  assert client.get(f"/api/projects/{pid}/history/{taken_in}/diff?path=uploads/photo.txt", headers=auth).status_code == 404
  assert _undo(client, auth, pid, taken_in).status_code == 200
  assert (root / ".gitignore").read_text() == "uploads/\n"
  assert (root / "uploads" / "photo.txt").read_text() == "photo\n"
  # Its own version says the same of the file, and nothing is left to keep.
  undid = _listed(client, auth, pid)[0]
  assert (_files(undid), undid["aside"]) == ({".gitignore": "modified"}, ["uploads/photo.txt"])
  assert _record(pid, root) is None

  # The other way round: ignored files stay on disk, and go on changing.
  (root / ".gitignore").write_text("build/\n")
  _record(pid, root)
  (root / "uploads" / "photo.txt").write_text("photo 2\n")
  edited = _record(pid, root)
  (root / ".gitignore").write_text("uploads/\n")
  left_out = _record(pid, root)
  (root / "uploads" / "photo.txt").write_text("photo 3\n")
  assert _files(_version(client, auth, pid, left_out)) == {".gitignore": "modified"}
  refused = _undo(client, auth, pid, edited)
  assert (refused.status_code, refused.json()["detail"]["titles"]) == (409, [])
  assert _undo(client, auth, pid, left_out).status_code == 200
  assert (root / "uploads" / "photo.txt").read_text() == "photo 3\n"


def test_in_a_project_past_the_file_limit_undo_brings_back_and_never_removes(client, auth, project, monkeypatch):
  from app import project_scan
  monkeypatch.setattr(project_scan, "MAX_TRACKED_FILES", 20)
  pid, root = project
  for number in range(25):
    (root / f"f{number:02}.txt").write_text(f"{number}\n")
  _record(pid, root)
  for number in range(10):
    (root / f"f{number:02}.txt").unlink()
  deleted = _record(pid, root, title="Deleted ten")
  seen = _version(client, auth, pid, deleted)
  assert _files(seen) == {f"f{number:02}.txt": "deleted" for number in range(10)}
  assert (seen["aside_count"], seen["aside"]) == (5, ["f20.txt", "f21.txt", "f22.txt"])
  assert _undo(client, auth, pid, deleted).status_code == 200
  assert sorted(path.name for path in root.glob("f*.txt")) == [f"f{number:02}.txt" for number in range(25)]
  # A rename past the limit: the old name comes back, and the new one stays.
  _record(pid, root)
  (root / "f00.txt").rename(root / "a00.txt")
  renamed = _record(pid, root)
  assert _undo(client, auth, pid, renamed).status_code == 200
  assert (root / "f00.txt").read_text() == (root / "a00.txt").read_text() == "0\n"


@pytest.mark.parametrize("before", ["too large", "a link", "unreadable"])
def test_a_file_that_could_not_be_kept_before_is_left_alone_by_undo(client, auth, project, monkeypatch, before):
  from app import project_scan
  monkeypatch.setattr(project_scan, "MAX_FILE_BYTES", 1000)
  pid, root = project
  (root / "index.html").write_text("one\n")
  target = root / "big.csv"
  if before == "a link":
    target.symlink_to("index.html")
  else:
    target.write_text("x" * (1200 if before == "too large" else 12))
  with monkeypatch.context() as patched:
    if before == "unreadable":
      real = project_scan.workspace_files.file_revision
      patched.setattr(project_scan.workspace_files, "file_revision", lambda path: None if path.name == "big.csv" else real(path))
    _record(pid, root)
  target.unlink()
  target.write_text("trimmed\n")
  (root / "index.html").write_text("two\n")
  version = _record(pid, root, Actor.agent("c", "Orders"))
  seen = _version(client, auth, pid, version)
  assert (_files(seen), seen["aside"]) == ({"index.html": "modified"}, ["big.csv"])
  assert _undo(client, auth, pid, version).status_code == 200
  assert target.read_text() == "trimmed\n" and (root / "index.html").read_text() == "one\n"
  # A change of only such a file has nothing to undo.
  (root / "big.csv").write_text("x" * 1200)
  _record(pid, root)
  target.write_text("trimmed again\n")
  alone = _record(pid, root)
  assert _version(client, auth, pid, alone)["title"] == "Changed which files are kept: big.csv"
  assert _undo(client, auth, pid, alone).status_code == 404


def test_losing_what_the_last_scan_saw_never_removes_a_file(client, auth, project):
  pid, root = project
  (root / "a.txt").write_text("a\n")
  _record(pid, root)
  project_history._seen_file(pid).unlink()
  (root / "a.txt").write_text("a2\n")
  (root / "b.txt").write_text("b\n")
  version = _record(pid, root)
  assert _undo(client, auth, pid, version).status_code == 200
  assert (root / "a.txt").read_text() == "a\n" and (root / "b.txt").exists()


@pytest.mark.parametrize("rule, hidden", [
  ("src/**.txt", "src/archive/note.txt"), ("src/a?**/note.txt", "src/abc/deeper/still/note.txt"),
])
def test_a_file_only_the_earlier_star_reading_hid_is_left_alone_by_undo(client, auth, project, monkeypatch, rule, hidden):
  from app import project_scan
  pid, root = project
  note = root / hidden
  note.parent.mkdir(parents=True)
  note.write_text("Lea's own\n")
  (root / ".gitignore").write_text(f"{rule}\n")
  (root / "index.html").write_text("one\n")
  with monkeypatch.context() as before:  # recorded before runs of stars were read as Git reads them
    now = project_scan.IgnoreRules.for_root
    before.setattr(project_scan.IgnoreRules, "for_root", lambda folder: now(folder, git_star_runs=False))
    _record(pid, root)
  saved = project_history._seen_file(pid)
  older = json.loads(saved.read_text())
  older.pop("git_star_runs", None)  # nor did it say how it read them
  saved.write_text(json.dumps(older))

  (root / "index.html").write_text("two\n")
  (root / "about.html").write_text("new\n")
  turn = _version(client, auth, pid, _record(pid, root, Actor.agent("c1", "Order form")))
  assert (_files(turn), turn["aside"]) == ({"about.html": "added", "index.html": "modified"}, [hidden])
  assert _undo(client, auth, pid, turn["id"]).status_code == 200
  assert note.read_text() == "Lea's own\n" and (root / "index.html").read_text() == "one\n"
  assert not (root / "about.html").exists()

  # What is made there from now on is a new file like any other.
  later = note.parent / "later" / "note.txt"
  later.parent.mkdir()
  later.write_text("made since\n")
  made = _version(client, auth, pid, _record(pid, root, Actor.agent("c1", "Order form")))
  assert (_files(made), made["aside"]) == ({later.relative_to(root).as_posix(): "added"}, [])


def test_what_a_members_gitignore_took_in_is_in_her_version(client, auth, project):
  pid, root = project
  (root / "photo.raw").write_text("photo\n")
  (root / ".gitignore").write_text("*.raw\n")
  mia = _join(client, auth, pid)
  _save(client, mia, pid, ".gitignore", "*.tmp\n")
  _quiet(pid)
  hers, = _listed(client, _bearer(mia), pid)
  assert (_by(hers), _files(hers), hers["aside"]) == (["you"], {".gitignore": "modified"}, ["photo.raw"])
  assert _undo(client, _bearer(mia), pid, hers["id"]).status_code == 200
  assert (root / "photo.raw").exists()


# -- undo is whole, or says what it left ------------------------------------------------

def test_undo_changes_nothing_when_something_else_has_the_name_of_a_file(client, auth, project):
  pid, root = project
  (root / "docs").mkdir()
  (root / "docs" / "a.txt").write_text("a\n")
  (root / "index.html").write_text("one\n")
  _record(pid, root)
  (root / "docs" / "a.txt").unlink()
  (root / "docs").rmdir()
  (root / "index.html").write_text("two\n")
  version = _record(pid, root)
  (root / "docs").write_text("a file now\n")
  refused = _undo(client, auth, pid, version)
  assert (refused.status_code, refused.json()["detail"]["taken"]) == (409, {"docs/a.txt": "docs"})
  assert (root / "index.html").read_text() == "two\n" and (root / "docs").read_text() == "a file now\n"
  assert _version(client, auth, pid, version)["undone_by"] is None


def test_an_undo_that_could_not_write_every_file_names_them_and_is_not_done(client, auth, project, monkeypatch):
  from dataclasses import replace
  from app import project_mutations
  pid, root = project
  for name in ("a.txt", "b.txt"):
    (root / name).write_text("one\n")
  _record(pid, root)
  for name in ("a.txt", "b.txt"):
    (root / name).write_text("two\n")
  version = _record(pid, root, title="Edited both")
  real = project_mutations.apply_changes

  def no_room_for_b(*, changes, **options):
    txn, outcomes = real(changes=[change for change in changes if change.path != "b.txt"], **options)
    return txn, [*outcomes, replace(outcomes[0], path="b.txt", result=project_mutations.NO_ROOM, change_id=None)]

  with monkeypatch.context() as patched:
    patched.setattr(project_mutations, "apply_changes", no_room_for_b)
    partly = _undo(client, auth, pid, version)
  assert (partly.status_code, partly.json()["changed"], partly.json()["missed"]) == (200, 1, ["b.txt"])
  listed = _listed(client, auth, pid)
  assert (listed[0]["title"], listed[0]["undoes"], listed[1]["undone_by"]) == ("Partly undid: Edited both", None, None)
  # Trying again finishes it; once more finds nothing left to do.
  assert _undo(client, auth, pid, version).json()["missed"] == []
  assert (root / "a.txt").read_text() == (root / "b.txt").read_text() == "one\n"
  assert _undo(client, auth, pid, version).json() == {"version": None, "changed": 0, "missed": []}


# -- room -----------------------------------------------------------------------------

def test_new_files_are_only_kept_when_they_fit_and_the_page_is_told(client, auth, project, monkeypatch):
  from app import project_mutations, project_versions
  pid, root = project
  (root / "a.txt").write_text("a\n")
  _record(pid, root)
  room = 1000
  monkeypatch.setattr(project_versions, "room_to_copy", lambda size: size <= room)
  (root / "big.bin").write_bytes(b"x" * 5000)
  (root / "a.txt").write_text("a2\n")
  before = project_history._size(project_history.repository(pid))
  _quiet(pid)
  page = client.get(f"/api/projects/{pid}/history", headers=auth).json()
  assert (page["paused"], len(page["versions"])) == (True, 1)
  assert project_history._size(project_history.repository(pid)) == before
  assert _undo(client, auth, pid, page["versions"][0]["id"]).status_code == 404
  room = 100_000
  _quiet(pid)
  page = client.get(f"/api/projects/{pid}/history", headers=auth).json()
  assert (page["paused"], _files(page["versions"][0])) == (False, {"a.txt": "modified", "big.bin": "added"})
  latest = page["versions"][0]["id"]
  room = -1
  refused = _undo(client, auth, pid, latest)
  assert (refused.status_code, refused.json()["detail"]["code"]) == (507, "storage_low")
  assert (root / "a.txt").read_text() == "a2\n"
  # Room that runs out while the files are written: what was undone is said so.
  room, real = 100_000, project_mutations.apply_changes

  def fills_the_disk(**options):
    nonlocal room
    done = real(**options)
    room = -1
    return done

  monkeypatch.setattr(project_mutations, "apply_changes", fills_the_disk)
  assert _undo(client, auth, pid, latest).json() == {"version": None, "changed": 2, "missed": []}
  assert (root / "a.txt").read_text() == "a\n"
  room = 100_000
  _quiet(pid)
  assert _files(_listed(client, auth, pid)[0]) == {"a.txt": "modified", "big.bin": "deleted"}


def test_a_history_past_its_limit_lets_its_oldest_versions_go(client, auth, db, project, monkeypatch):
  pid, root = project
  (root / "big.bin").write_bytes(os.urandom(20_000))
  (root / "a.txt").write_text("0\n")
  mia = _join(client, auth, pid)
  _save(client, mia, pid, "hers.txt", "hers\n")
  _quiet(pid)
  whole = project_history.recorded_project(pid)
  monkeypatch.setattr(project_history, "VERSIONS_KEPT", 3)
  versions = []
  for number in range(1, 7):
    if number == 6:
      monkeypatch.setattr(project_history, "HISTORY_MAX_BYTES", 50_000)
    (root / "big.bin").write_bytes(os.urandom(20_000))
    (root / "a.txt").write_text(f"{number}\n")
    versions += project_history.record(whole)
  assert project_history._size(project_history.repository(pid)) < 100_000
  listed = _listed(client, auth, pid)
  assert [version["id"] for version in listed] == versions[:1:-1]
  assert [(version["first"], version["title"]) for version in listed][-1] == (True, "The project so far")
  assert client.get(f"/api/projects/{pid}/history/{versions[0]}", headers=auth).status_code == 404
  # What is left can be read and undone, also by someone who joined before all of it.
  assert [version["id"] for version in _listed(client, _bearer(mia), pid)] == versions[:1:-1]
  diff = client.get(f"/api/projects/{pid}/history/{versions[-1]}/diff?path=a.txt", headers=auth).json()
  assert "-5" in diff["patch"] and "+6" in diff["patch"]
  assert _undo(client, _bearer(mia), pid, versions[-1]).status_code == 200
  assert (root / "a.txt").read_text() == "5\n"


# -- a private project ------------------------------------------------------------------

def test_what_the_owner_saves_during_an_agents_turn_is_her_own_version(client, auth, db, project):
  pid, root = project
  (root / "a.txt").write_text("a\n")
  (root / "both.txt").write_text("one\n")
  chat = _chat(db, pid)

  async def run():
    async with project_history.turn(chat):
      (root / "order.html").write_text("form\n")
      (root / "both.txt").write_text("one\nagent\n")
      await asyncio.to_thread(_save, client, auth, pid, "mine.txt", "mine\n")
      await asyncio.to_thread(_save, client, auth, pid, "mine.txt", "mine 2\n")
      await asyncio.to_thread(_save, client, auth, pid, "both.txt", "one\nagent\nmine\n")
      project_history.name_turn(chat, "Added an order form")

  asyncio.run(run())
  assert _summary(_listed(client, auth, pid))[:2] == [
    ("Added mine.txt", ["you"], ["mine.txt"]),
    ("Added an order form", ["you's agent", "you"], ["both.txt", "order.html"]),
  ]
  assert _undo(client, auth, pid, _listed(client, auth, pid)[1]["id"]).status_code == 200
  assert (root / "mine.txt").read_text() == "mine 2\n" and not (root / "order.html").exists()


def _during_a_turn(chat, title, *steps):
  """Each of ``steps`` in order, while the agent of ``chat`` works."""
  async def run():
    async with project_history.turn(chat):
      for step in steps:
        await asyncio.to_thread(step)
      project_history.name_turn(chat, title)
  asyncio.run(run())


def _move(client, auth, pid, old, new):
  moved = client.post(f"/api/projects/{pid}/move", headers=auth, json={"from_path": old, "to_path": new})
  assert moved.status_code == 200, moved.text


def test_an_agents_first_turn_in_a_blank_project_is_its_own_and_can_be_undone(client, auth, db, project):
  pid, root = project
  chat = _chat(db, pid)
  _during_a_turn(chat, "Built the bakery site", lambda: (root / "index.html").write_text("bread\n"))
  built, = _listed(client, auth, pid)
  assert _summary([built]) == [("Built the bakery site", ["you's agent"], ["index.html"])]
  assert built["first"] is False
  # The empty start before it is no version anyone can open.
  empty = subprocess.run(
    ["git", "--git-dir", str(project_history.repository(pid)), "rev-parse", f"{built['id']}^"],
    capture_output=True, check=True, text=True,
  ).stdout.strip()
  assert client.get(f"/api/projects/{pid}/history/{empty}", headers=auth).status_code == 404
  assert client.get(f"/api/projects/{pid}/history?before={built['id']}", headers=auth).json()["versions"] == []
  assert _undo(client, auth, pid, built["id"]).status_code == 200
  assert not (root / "index.html").exists()
  assert [version["title"] for version in _listed(client, auth, pid)] == [
    "Undid: Built the bakery site", "Built the bakery site",
  ]


def test_the_first_file_in_an_empty_shared_project_is_the_one_who_added_it(client, auth, db, project):
  pid, _root_folder = project
  mia = _join(client, auth, pid)
  _save(client, mia, pid, "menu.html", "menu\n")
  _quiet(pid)
  assert _summary(_listed(client, auth, pid)) == [("Added menu.html", ["Mia"], ["menu.html"])]
  own, = _listed(client, _bearer(mia), pid)
  assert (_by(own), own["first"]) == (["you"], False)


def test_what_an_agent_put_in_a_folder_the_owner_renames_stays_its_work(client, auth, db, project):
  pid, root = project
  (root / "docs").mkdir()
  (root / "docs" / "old.html").write_text("old\n")
  _record(pid, root)
  chat = _chat(db, pid)
  _during_a_turn(
    chat, "Wrote two pages",
    lambda: (root / "docs" / "new.html").write_text("new\n"),
    lambda: _move(client, auth, pid, "docs", "pages"),
    lambda: (root / "pages" / "later.html").write_text("later\n"),
  )
  renamed, pages, _first = _listed(client, auth, pid)
  assert _summary([renamed, pages]) == [
    ("Renamed docs/old.html to pages/old.html", ["you"], ["docs/old.html", "pages/old.html"]),
    ("Wrote two pages", ["you's agent", "you"], ["pages/later.html", "pages/new.html"]),
  ]
  assert _undo(client, auth, pid, renamed["id"]).status_code == 200
  assert (root / "pages" / "new.html").exists() and (root / "pages" / "later.html").exists()


@pytest.mark.parametrize("edit", ["before", "after", "both"])
def test_a_file_the_agent_edits_and_the_owner_renames_is_one_version_by_both(client, auth, db, project, edit):
  pid, root = project
  (root / "index.html").write_text("one\n")
  _record(pid, root)
  steps = [lambda: _move(client, auth, pid, "index.html", "home.html")]
  if edit != "after":
    steps.insert(0, lambda: (root / "index.html").write_text("one\nagent\n"))
  if edit != "before":
    steps.append(lambda: (root / "home.html").write_text("one\nagent\nmore\n"))
  _during_a_turn(_chat(db, pid), "Added a line", *steps)
  both, _first = _listed(client, auth, pid)
  assert _summary([both]) == [("Added a line", ["you's agent", "you"], ["home.html", "index.html"])]
  assert _undo(client, auth, pid, both["id"]).status_code == 200
  assert (root / "index.html").read_text() == "one\n" and not (root / "home.html").exists()


def test_what_the_owner_only_moves_or_deletes_during_a_turn_is_hers_alone(client, auth, db, project):
  pid, root = project
  for name in ("again.txt", "gone.txt", "index.html", "kept.txt", "taken.txt"):
    (root / name).write_text(f"{name}\n")
  _record(pid, root)
  def delete(path):
    assert client.delete(f"/api/projects/{pid}/file?path={path}", headers=auth).status_code in (200, 204)
  _during_a_turn(
    _chat(db, pid), "Wrote it again",
    lambda: _move(client, auth, pid, "index.html", "home.html"),
    lambda: _move(client, auth, pid, "home.html", "start.html"),
    lambda: _save(client, auth, pid, "start.html", "hers\n"),
    lambda: _move(client, auth, pid, "kept.txt", ".env"),  # its new name is never kept
    lambda: (delete("gone.txt"), delete("again.txt")),
    lambda: (root / "again.txt").write_text("the agent's\n"),
    # Something the agent deleted made room for what she moved there.
    lambda: (root / "taken.txt").unlink(),
    lambda: _save(client, auth, pid, "new.txt", "new\n"),
    lambda: _move(client, auth, pid, "new.txt", "taken.txt"),
  )
  hers, agents, _first = _listed(client, auth, pid)
  assert (_by(hers), sorted(_files(hers))) == (["you"], ["gone.txt", "index.html", "kept.txt", "start.html"])
  assert _summary([agents]) == [("Wrote it again", ["you's agent", "you"], ["again.txt", "taken.txt"])]


def test_a_file_moved_in_a_shared_project_keeps_who_wrote_it(client, auth, db, project):
  pid, root = project
  (root / "menu.html").write_text("one\n")
  mia, zoe = _join(client, auth, pid), _join(client, auth, pid, "Zoe")
  _save(client, mia, pid, "menu.html", "two\n")
  _move(client, _bearer(zoe), pid, "menu.html", "food.html")
  _quiet(pid)
  listed = _listed(client, auth, pid)
  assert (_by(listed[0]), sorted(_files(listed[0]))) == (["Mia", "Zoe"], ["food.html", "menu.html"])
  assert len(listed) == 2


def _delete(client, who, pid, path):
  gone = client.delete(f"/api/projects/{pid}/file?path={path}", headers=_bearer(who))
  assert gone.status_code == 200, gone.text


def test_undoing_a_delete_brings_back_what_was_written_just_before_it(client, auth, db, project):
  pid, root = project
  (root / "docs").mkdir()
  (root / "docs" / "menu.txt").write_text("old\n")
  (root / "index.html").write_text("old\n")
  mia = _join(client, auth, pid)
  _quiet(pid)
  _save(client, mia, pid, "index.html", "old\nMia's new line\n")
  _save(client, mia, pid, "docs/menu.txt", "old\nsoup\n")
  _save(client, mia, pid, "docs/new.txt", "never in a version\n")
  _save(client, mia, pid, "elsewhere.txt", "still being written\n")
  # Both before the quiet minute that makes Mia's work a version.
  _delete(client, auth, pid, "index.html")
  _delete(client, auth, pid, "docs")
  before_docs, before_index = _listed(client, auth, pid)[:2]
  assert (_by(before_index), sorted(_files(before_index))) == (["Mia"], ["index.html"])
  assert (_by(before_docs), sorted(_files(before_docs))) == (["Mia"], ["docs/menu.txt", "docs/new.txt"])
  _quiet(pid)
  deleted, = [version for version in _listed(client, auth, pid) if "deleted" in _files(version).values()]
  assert _undo(client, auth, pid, deleted["id"]).status_code == 200
  assert (root / "index.html").read_text() == "old\nMia's new line\n"
  assert (root / "docs" / "menu.txt").read_text() == "old\nsoup\n"
  assert (root / "docs" / "new.txt").read_text() == "never in a version\n"


def test_deleting_what_the_agent_at_work_just_wrote_keeps_it_as_the_agents(client, auth, db, project):
  pid, root = project
  (root / "index.html").write_text("one\n")
  _record(pid, root)
  _during_a_turn(
    _chat(db, pid), "Added a menu",
    lambda: (root / "menu.html").write_text("soup\n"),
    lambda: _delete(client, auth, pid, "menu.html"),
  )
  listed = _listed(client, auth, pid)
  deleted, written = listed[:2]
  assert (_by(written), _files(written)) == (["you's agent"], {"menu.html": "added"})
  assert _files(deleted) == {"menu.html": "deleted"}
  assert _undo(client, auth, pid, deleted["id"]).status_code == 200
  assert (root / "menu.html").read_text() == "soup\n"


def test_an_edit_the_agent_makes_after_the_owner_deletes_another_file_is_in_its_turn(client, auth, db, project):
  pid, root = project
  for name in ("index.html", "old.html"):
    (root / name).write_text("one\n")
  _record(pid, root)
  _during_a_turn(
    _chat(db, pid), "Added a line",
    lambda: _save(client, auth, pid, "index.html", "hers\n"),
    lambda: _delete(client, auth, pid, "old.html"),
    lambda: (root / "index.html").write_text("hers\nagent\n"),
  )
  turn = next(version for version in _listed(client, auth, pid) if version["title"] == "Added a line")
  assert (_by(turn), _files(turn)["index.html"]) == (["you's agent", "you"], "modified")
  assert _undo(client, auth, pid, turn["id"]).status_code == 200
  assert "agent" not in (root / "index.html").read_text()


@pytest.mark.parametrize("old, new, inside", [("a.txt", "b.txt", ""), ("docs", "pages", "/one.txt")])
@pytest.mark.parametrize("between", ["nothing", "another delete"])
def test_undoing_the_delete_of_what_was_just_renamed_brings_it_back_once(client, auth, project, old, new, inside, between):
  pid, root = project
  if inside:
    (root / old).mkdir()
  (root / f"{old}{inside}").write_text("one\n")
  (root / "other.txt").write_text("other\n")
  _record(pid, root)
  _move(client, auth, pid, old, new)
  if between == "another delete":
    _delete(client, auth, pid, "other.txt")
  _delete(client, auth, pid, new)
  _quiet(pid)
  deleted, renamed = [version for version in _listed(client, auth, pid) if f"{new}{inside}" in _files(version)]
  assert _files(renamed) == {f"{old}{inside}": "deleted", f"{new}{inside}": "added"}
  assert _undo(client, auth, pid, deleted["id"]).status_code == 200
  assert (root / f"{new}{inside}").read_text() == "one\n" and not (root / old).exists()


def test_deleting_a_renamed_file_leaves_someones_new_file_under_its_old_name_alone(client, auth, db, project):
  pid, root = project
  (root / "a.txt").write_text("one\n")
  mia = _join(client, auth, pid)
  _move(client, auth, pid, "a.txt", "b.txt")
  _save(client, mia, pid, "a.txt", "still being written\n")
  _delete(client, auth, pid, "b.txt")
  assert _files(_listed(client, auth, pid)[0]) == {"b.txt": "added"}


def test_an_undo_refused_after_a_rename_keeps_the_rename_in_one_version(client, auth, project):
  pid, root = project
  (root / "a.txt").write_text("one\n")
  _record(pid, root)
  (root / "a.txt").write_text("two\n")
  second = _record(pid, root)
  _move(client, auth, pid, "a.txt", "b.txt")
  assert _undo(client, auth, pid, second).status_code == 409
  _quiet(pid)
  assert _listed(client, auth, pid)[0]["title"] == "Renamed a.txt to b.txt"


def test_undoing_an_agents_delete_brings_back_what_someone_wrote_during_its_turn(client, auth, db, project):
  pid, root = project
  for name in ("draft.html", "menu.html"):
    (root / name).write_text("old\n")
  mia, chat = _join(client, auth, pid), _chat(db, pid)
  _during_a_turn(
    chat, "Removed two pages",
    lambda: _save(client, mia, pid, "menu.html", "old\nMia's new line\n"),
    lambda: _agent_writes(pid, root, chat, {"draft.html": b"half\n"}),
    lambda: _agent_writes(pid, root, chat, {"draft.html": None, "menu.html": None}),
  )
  # What the agent itself wrote and removed stays one step of its turn.
  turn, mias, _first = _listed(client, auth, pid)
  assert _summary([turn, mias]) == [
    ("Removed two pages", ["you's agent"], ["draft.html", "menu.html"]),
    ("Edited menu.html", ["Mia"], ["menu.html"]),
  ]
  assert _undo(client, auth, pid, turn["id"]).status_code == 200
  assert (root / "menu.html").read_text() == "old\nMia's new line\n"
  assert (root / "draft.html").read_text() == "old\n"


def test_who_wrote_what_is_not_kept_yet_is_still_read_from_an_older_file(client, auth, db, project):
  import json
  pid, root = project
  (root / "a.txt").write_text("one\n")
  mia = _join(client, auth, pid)
  _save(client, mia, pid, "a.txt", "two\n")
  _save(client, auth, pid, "b.txt", "b\n")
  _delete(client, auth, pid, "b.txt")  # leaves Mia's file waiting
  waiting = project_history._shared_file(pid)
  saved = json.loads(waiting.read_text())
  assert saved["pending"] == {"a.txt": [[f"member:{mia['id']}", "Mia"]]}
  del saved["holds"], saved["came_from"]
  waiting.write_text(json.dumps(saved))
  _quiet(pid)
  assert ("Edited a.txt", ["Mia"], ["a.txt"]) in _summary(_listed(client, auth, pid))


def test_a_delete_goes_through_when_its_version_cannot_be_made(client, auth, project, monkeypatch):
  pid, root = project
  (root / "a.txt").write_text("a\n")
  def broken(*_args, **_options):
    raise OSError("the history cannot be written")
  monkeypatch.setattr(project_history, "record", broken)
  _delete(client, auth, pid, "a.txt")
  assert not (root / "a.txt").exists()


# -- files undo cannot simply put back ------------------------------------------------------

@pytest.mark.parametrize("asks", ["undo", "delete", "delete folder"])
def test_a_member_removed_while_their_change_waits_changes_nothing(client, auth, db, project, asks):
  import httpx
  from app import fs_locks
  pid, root = project
  (root / "docs").mkdir()
  (root / "docs" / "a.txt").write_text("one\n")
  mia = _join(client, auth, pid)
  _save(client, mia, pid, "docs/a.txt", "two\n")
  _quiet(pid)
  version = _listed(client, _bearer(mia), pid)[0]["id"]
  method, address = {
    "undo": ("POST", f"history/{version}/undo"),
    "delete": ("DELETE", "file?path=docs/a.txt"),
    "delete folder": ("DELETE", "file?path=docs"),
  }[asks]

  async def run():
    lock = fs_locks.source_dir_lock(str(root))
    # One event loop for everything, as the server has.
    async with httpx.AsyncClient(transport=httpx.ASGITransport(client.app), base_url="http://testserver") as asked:
      async with lock:
        waiting = asyncio.create_task(asked.request(method, f"/api/projects/{pid}/{address}", headers=_bearer(mia)))
        while not lock._waiters and not waiting.done():
          await asyncio.sleep(0.01)
        removed = await asked.delete(f"/api/projects/{pid}/members/{mia['id']}", headers=auth)
        assert removed.status_code == 204
      return await waiting
  refused = asyncio.run(run())
  assert refused.status_code == 403, refused.text
  assert (root / "docs" / "a.txt").read_text() == "two\n"


def test_a_file_name_that_is_not_text_does_not_stop_the_history(client, auth, project):
  pid, root = project
  (root / "photos").mkdir()
  (root / "a.txt").write_text("one\n")
  _record(pid, root)
  odd = os.path.join(os.fsencode(root), b"photos", b"caf\xe9.jpg")
  Path(os.fsdecode(odd)).write_bytes(b"photo")
  (root / "a.txt").write_text("two\n")
  version = _record(pid, root)
  assert version and _files(_version(client, auth, pid, version)) == {"a.txt": "modified"}
  assert _undo(client, auth, pid, version).status_code == 200
  assert (root / "a.txt").read_text() == "one\n" and os.path.exists(odd)


def test_undo_says_what_is_in_the_way_when_a_file_became_a_folder(client, auth, project):
  pid, root = project
  (root / "docs").write_text("notes\n")
  _record(pid, root)
  (root / "docs").unlink()
  (root / "docs").mkdir()
  (root / "docs" / "a.txt").write_text("a\n")
  into_folder = _record(pid, root)
  refused = _undo(client, auth, pid, into_folder)
  assert (refused.status_code, refused.json()["detail"]["taken"]) == (409, {"docs": "docs"})
  (root / "docs").rename(root / "docs-old")
  assert _undo(client, auth, pid, into_folder).status_code == 200
  assert (root / "docs").read_text() == "notes\n"


def test_undo_says_what_is_in_the_way_when_a_folder_became_a_file_or_a_link(client, auth, project, tmp_path):
  pid, root = project
  (root / "docs").mkdir()
  (root / "docs" / "a.txt").write_text("a\n")
  _record(pid, root)
  (root / "docs" / "a.txt").write_text("b\n")
  edited = _record(pid, root)
  (root / "docs" / "a.txt").unlink()
  (root / "docs").rmdir()
  (root / "docs").write_text("a file now\n")
  into_file = _record(pid, root)
  assert _undo(client, auth, pid, edited).status_code == 409
  (root / "docs").unlink()
  (tmp_path / "a.txt").write_text("b\n")
  (root / "docs").symlink_to(tmp_path)
  for version in (edited, into_file):
    refused = _undo(client, auth, pid, version)
    assert refused.status_code == 409, refused.text
  assert refused.json()["detail"]["taken"]["docs/a.txt"] == "docs"
  assert (tmp_path / "a.txt").read_text() == "b\n"
  (root / "docs").unlink()
  assert _undo(client, auth, pid, into_file).status_code == 200
  assert (root / "docs" / "a.txt").read_text() == "b\n"


def test_changes_that_waited_for_room_are_kept_once_there_is_some(client, auth, project, monkeypatch):
  from app import project_versions
  pid, root = project
  (root / "a.txt").write_text("a\n")
  _record(pid, root)
  room = -1
  monkeypatch.setattr(project_versions, "room_to_copy", lambda size: size <= room)
  (root / "a.txt").write_text("b\n")
  _quiet(pid)
  page = client.get(f"/api/projects/{pid}/history", headers=auth).json()
  assert (page["paused"], len(page["versions"])) == (True, 1)
  room = 100_000  # nothing else happens to the project
  page = client.get(f"/api/projects/{pid}/history", headers=auth).json()
  assert (page["paused"], page["versions"][0]["title"]) == (False, "Edited a.txt")
