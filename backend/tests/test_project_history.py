"""A project's History: one list of changes, each of which can be undone.

These hold how changes become History entries as they land (one person's
typing in one file, one agent run, also one in a project only the owner works
on, one multi-file save, one direct-edit scan, a rename or a folder delete),
that History outlives the bounded change log and keeps the versions it names,
what a member may see, and undo: all of a change's chosen files back in one
transaction, never over an edit made since.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import uuid
from datetime import timedelta
from pathlib import Path
from urllib.parse import urlsplit

import pytest

from app import (
  agent_workspaces, models, project_activity, project_direct_edits, project_history, project_versions,
  project_writes,
)
from app.routes import project_history as history_routes
from app.timeutil import now_naive_utc


def _rev(text: str | bytes) -> str:
  return hashlib.sha256(text.encode() if isinstance(text, str) else text).hexdigest()


def _project(client, auth, name="Shared"):
  response = client.post("/api/projects", headers=auth, json={"name": name, "template_id": "blank"})
  assert response.status_code == 200, response.text
  return response.json()["id"]


def _member(client, auth, project_id, name="Mo"):
  invite = client.post(f"/api/projects/{project_id}/invites", headers=auth, json={"invitee_name": name})
  assert invite.status_code == 200, invite.text
  redeemed = client.post("/api/projects/invites/redeem", json={
    "invite": urlsplit(invite.json()["join_url"]).fragment, "display_name": name,
  })
  assert redeemed.status_code == 200, redeemed.text
  body = redeemed.json()
  return {"Authorization": f"Bearer {body['access_token']}"}, body["member_id"]


def _root(db, project_id) -> Path:
  from app.routes.projects import _project_root
  db.expire_all()
  root = _project_root(db.get(models.Project, project_id))
  db.rollback()
  return root


def _save(client, headers, project_id, path, content, expected):
  response = client.put(
    f"/api/projects/{project_id}/file", params={"path": path}, headers=headers,
    json={"content": content, "expected_revision": expected},
  )
  assert response.status_code == 200, response.text
  return response.json()["revision"]


def _changeset(client, headers, project_id, changes, extra_headers=None):
  """``changes``: path -> (content or None to remove, base revision)."""
  response = client.post(
    f"/api/projects/{project_id}/changeset", headers={**headers, **(extra_headers or {})},
    json={"txn_id": str(uuid.uuid4()), "changes": [
      {"path": path, "base_revision": base,
       "content": None if content is None else base64.b64encode(
         content if isinstance(content, bytes) else content.encode()).decode()}
      for path, (content, base) in changes.items()
    ]},
  )
  assert response.status_code == 200, response.text


def _history(client, headers, project_id, **params):
  response = client.get(f"/api/projects/{project_id}/history", headers=headers, params=params)
  assert response.status_code == 200, response.text
  return response.json()["entries"]


def _change(client, headers, project_id, entry_id):
  response = client.get(f"/api/projects/{project_id}/history/{entry_id}", headers=headers)
  assert response.status_code == 200, response.text
  return response.json()


def _undo(client, headers, project_id, entry, paths=None):
  """Undo ``paths`` (all of the change's files by default) as the change
  shows them now."""
  files = {f["path"]: f["after_revision"] for f in entry["files"] if not f["folder"]}
  paths = list(files) if paths is None else paths
  return client.post(f"/api/projects/{project_id}/history/{entry['id']}/undo", headers=headers, json={
    "paths": paths, "expected": {path: files[path] for path in paths},
  })


def _summary(entries):
  return [(e["display_name"], e["status"], e["path"], e["file_count"]) for e in entries]


@pytest.fixture
def clock(monkeypatch):
  """When changes land, moved on by hand (ahead of everyone's joining)."""
  now = [now_naive_utc() + timedelta(hours=1)]
  monkeypatch.setattr(project_writes, "now_naive_utc", lambda: now[0])

  def move_on(minutes: float) -> None:
    now[0] += timedelta(minutes=minutes)
  return move_on


# -- what one change is --------------------------------------------------------------

def test_one_persons_typing_in_one_file_is_one_change_until_they_pause(client, auth, db, clock):
  project_id = _project(client, auth)
  v1 = _save(client, auth, project_id, "faq.md", "one\n", None)
  clock(2)
  v2 = _save(client, auth, project_id, "faq.md", "one\ntwo\n", v1)
  clock(4)
  v3 = _save(client, auth, project_id, "faq.md", "one\ntwo\nthree\n", v2)
  [typed] = _history(client, auth, project_id)
  assert (typed["status"], typed["path"], typed["file_count"], typed["agent_of"]) == ("added", "faq.md", 1, None)
  assert typed["first_at"] < typed["last_at"]
  [file] = _change(client, auth, project_id, typed["id"])["files"]
  assert (file["before_revision"], file["after_revision"]) == (None, v3)

  clock(6)  # a pause longer than TYPING_GAP
  _save(client, auth, project_id, "faq.md", "one\ntwo\nthree\nfour\n", v3)
  newer, older = _history(client, auth, project_id)
  assert older["id"] == typed["id"] and newer["status"] == "modified"
  [file] = _change(client, auth, project_id, newer["id"])["files"]
  assert file["before_revision"] == v3


def test_steady_typing_starts_a_new_change_after_half_an_hour(client, auth, db, clock):
  project_id = _project(client, auth)
  revision = None
  for minute in range(0, 36, 4):
    revision = _save(client, auth, project_id, "notes.md", f"at {minute}\n", revision)
    clock(4)
  later, first = _history(client, auth, project_id)
  assert first["status"] == "added" and later["status"] == "modified"


def test_another_save_of_the_file_in_between_separates_changes_but_other_files_do_not(client, auth, db, clock):
  project_id = _project(client, auth)
  mo, _member_id = _member(client, auth, project_id)
  v1 = _save(client, auth, project_id, "a.md", "one\n", None)
  clock(1)
  v2 = _save(client, mo, project_id, "a.md", "one\nMo\n", v1)
  clock(1)
  v3 = _save(client, auth, project_id, "a.md", "one\nMo\nowner\n", v2)
  clock(1)
  _save(client, auth, project_id, "b.md", "other\n", None)
  clock(1)
  _save(client, auth, project_id, "a.md", "one\nMo\nowner again\n", v3)
  entries = _history(client, auth, project_id)
  owner = entries[0]["display_name"]
  assert _summary(entries) == [
    (owner, "modified", "a.md", 1),  # the owner's later saves of a.md, one change
    (owner, "added", "b.md", 1),
    ("Mo", "modified", "a.md", 1),
    (owner, "added", "a.md", 1),
  ]
  [file] = _change(client, auth, project_id, entries[0]["id"])["files"]
  assert file["before_revision"] == v2


def test_a_multi_file_save_is_one_change_that_later_typing_does_not_join(client, auth, db, clock):
  project_id = _project(client, auth)
  _changeset(client, auth, project_id, {"a.md": ("a\n", None), "b.md": ("b\n", None)})
  clock(1)
  _save(client, auth, project_id, "a.md", "a2\n", _rev("a\n"))
  typed, together = _history(client, auth, project_id)
  assert (together["file_count"], together["status"], together["path"]) == (2, None, "a.md")
  assert (typed["file_count"], typed["status"]) == (1, "modified")


def test_a_change_never_grows_past_someone_joining(client, auth, db):
  project_id = _project(client, auth)
  v1 = _save(client, auth, project_id, "a.md", "before\n", None)
  mo, _member_id = _member(client, auth, project_id)
  _save(client, auth, project_id, "a.md", "after\n", v1)
  assert [e["status"] for e in _history(client, auth, project_id)] == ["modified", "added"]
  [since] = _history(client, mo, project_id)
  [file] = _change(client, mo, project_id, since["id"])["files"]
  assert file["before_revision"] == v1  # what the file held when Mo joined


# -- agents ----------------------------------------------------------------------------

def _agent_chat(db, project_id, title, member_id=None):
  from app.chat_writer import create_chat
  chat_id = f"chat-{uuid.uuid4().hex[:12]}"
  db.add(create_chat(id=chat_id, title=title, project_id=project_id, messages=[]))
  if member_id is not None:
    db.add(models.ProjectGuestChat(chat_id=chat_id, member_id=member_id))
  db.commit()
  return chat_id


def _run(chat_id):
  ws = asyncio.run(agent_workspaces.prepare(chat_id))
  assert ws is not None
  return ws


def _step(ws):
  asyncio.run(agent_workspaces.step(ws))


def test_an_agent_run_is_one_change_however_many_steps_and_files(client, auth, db):
  project_id = _project(client, auth)
  _member(client, auth, project_id)
  _save(client, auth, project_id, "pricing.md", "Pick a plan.\n", None)
  chat_id = _agent_chat(db, project_id, "Pricing pass")
  ws = _run(chat_id)
  (ws.folder / "pricing.md").write_text("Three plans.\n")
  _step(ws)
  (ws.folder / "faq.md").write_text("# Questions\n")
  _step(ws)
  (ws.folder / "pricing.md").write_text("Three plans, monthly.\n")
  _step(ws)
  [run, _saved] = _history(client, auth, project_id)
  assert (run["actor_key"], run["display_name"], run["agent_of"]) == (f"agent:{chat_id}", "Pricing pass", "owner")
  assert run["file_count"] == 2
  files = {f["path"]: f for f in _change(client, auth, project_id, run["id"])["files"]}
  assert files["pricing.md"]["before_revision"] == _rev("Pick a plan.\n")
  assert files["pricing.md"]["after_revision"] == _rev("Three plans, monthly.\n")
  assert files["faq.md"]["status"] == "added"

  ws = _run(chat_id)  # the next run is the next change
  (ws.folder / "faq.md").write_text("# FAQ\n")
  _step(ws)
  assert [e["file_count"] for e in _history(client, auth, project_id)] == [1, 2, 1]


def test_a_members_agent_is_told_apart_from_the_member(client, auth, db):
  project_id = _project(client, auth)
  mo, member_id = _member(client, auth, project_id, "Ana")
  _save(client, mo, project_id, "notes.md", "by hand\n", None)
  ws = _run(_agent_chat(db, project_id, "Ana's chat", member_id=member_id))
  (ws.folder / "plan.md").write_text("by the agent\n")
  _step(ws)
  agent, person = _history(client, mo, project_id)
  assert (person["actor_key"], person["display_name"], person["agent_of"]) == (f"member:{member_id}", "Ana", None)
  assert (agent["actor_key"], agent["display_name"], agent["agent_of"]) == (
    f"member:{member_id}", "Ana", f"member:{member_id}")


def test_an_agent_run_restarts_its_change_after_someone_else_edits_its_file(client, auth, db):
  project_id = _project(client, auth)
  mo, _member_id = _member(client, auth, project_id)
  _save(client, auth, project_id, "a.md", "one\n", None)
  ws = _run(_agent_chat(db, project_id, "Agent"))
  (ws.folder / "a.md").write_text("one\nagent\n")
  _step(ws)
  _save(client, mo, project_id, "a.md", "zero\none\nagent\n", _rev("one\nagent\n"))
  _step(ws)  # takes Mo's edit in
  (ws.folder / "a.md").write_text("zero\none\nagent\nagain\n")
  _step(ws)
  agent_again, by_mo, agent_first, _saved = _history(client, auth, project_id)
  assert by_mo["display_name"] == "Mo" and agent_again["agent_of"] == agent_first["agent_of"] == "owner"
  [file] = _change(client, auth, project_id, agent_again["id"])["files"]
  assert file["before_revision"] == _rev("zero\none\nagent\n")


def test_an_edit_an_assistant_forwarded_for_a_member_is_their_agents(client, auth, db):
  project_id = _project(client, auth)
  mo, member_id = _member(client, auth, project_id, "Ana")
  _changeset(client, mo, project_id, {"a.md": ("a\n", None)}, {"X-Mobius-Edited-By": "Claude"})
  [entry] = _history(client, auth, project_id)
  assert (entry["actor_key"], entry["agent_of"]) == (f"member:{member_id}", f"member:{member_id}")


def test_a_member_knows_the_owners_agent_by_its_chats_name_only_once_she_shares_it(client, auth, db):
  project_id = _project(client, auth)
  mo, _member_id = _member(client, auth, project_id)
  v1 = _save(client, mo, project_id, "a.md", "one\n", None)
  chat_id = _agent_chat(db, project_id, "Plan the surprise party")
  ws = _run(chat_id)
  (ws.folder / "a.md").write_text("one\nagent\n")
  _step(ws)
  assert _history(client, auth, project_id)[0]["display_name"] == "Plan the surprise party"
  [agent, by_mo] = _history(client, mo, project_id)
  assert (agent["display_name"], agent["agent_of"]) == ("an agent of the owner", "owner")
  assert _change(client, mo, project_id, agent["id"])["display_name"] == "an agent of the owner"
  [file] = _change(client, mo, project_id, by_mo["id"])["files"]
  assert file["before_revision"] is None and file["after_revision"] == v1
  assert file["changed_since"]["display_name"] == "an agent of the owner"
  undone = _undo(client, auth, project_id, _change(client, auth, project_id, agent["id"]))
  assert undone.status_code == 200, undone.text
  assert _history(client, mo, project_id)[0]["undid"]["display_name"] == "an agent of the owner"

  db.add(models.ProjectSharedChat(chat_id=chat_id))
  db.commit()
  assert _history(client, mo, project_id)[1]["display_name"] == "Plan the surprise party"


# -- direct edits, renames, folders ---------------------------------------------------

def test_the_direct_edits_of_one_scan_are_one_change(client, auth, db):
  project_id = _project(client, auth)
  _member(client, auth, project_id)
  v1 = _save(client, auth, project_id, "a.md", "one\n", None)
  root = _root(db, project_id)
  watch = project_direct_edits._Watch(project_id, root)
  project_direct_edits.take_baseline(watch)
  (root / "a.md").write_text("one\ndirect\n")
  (root / "b.md").write_text("new\n")
  assert asyncio.run(project_direct_edits.scan_once(watch, quiet=True)) == 2
  direct, _saved = _history(client, auth, project_id)
  assert (direct["display_name"], direct["file_count"]) == (project_direct_edits.DIRECT_NAME, 2)
  files = {f["path"]: f for f in _change(client, auth, project_id, direct["id"])["files"]}
  assert (files["a.md"]["status"], files["a.md"]["before_revision"]) == ("modified", v1)
  assert files["b.md"]["status"] == "added"


def test_the_owners_direct_edits_of_a_file_are_apart_from_her_typing_in_the_browser(client, auth, db):
  project_id = _project(client, auth)
  _member(client, auth, project_id)
  _save(client, auth, project_id, "a.md", "one\n", None)
  root = _root(db, project_id)
  watch = project_direct_edits._Watch(project_id, root)
  project_direct_edits.take_baseline(watch)
  for text in ("one\ntwo\n", "one\ntwo\nthree\n"):
    (root / "a.md").write_text(text)
    assert asyncio.run(project_direct_edits.scan_once(watch, quiet=True)) == 1
  direct, typed = _history(client, auth, project_id)
  assert direct["display_name"] == project_direct_edits.DIRECT_NAME
  assert project_direct_edits.DIRECT_NAME not in typed["display_name"]
  [file] = _change(client, auth, project_id, direct["id"])["files"]
  assert (file["before_revision"], file["after_revision"]) == (_rev("one\n"), _rev("one\ntwo\nthree\n"))


def test_a_direct_edit_starts_from_a_save_that_landed_since_the_last_scan(client, auth, db):
  project_id = _project(client, auth)
  mo, _member_id = _member(client, auth, project_id)
  v1 = _save(client, auth, project_id, "a.md", "one\n", None)
  root = _root(db, project_id)
  watch = project_direct_edits._Watch(project_id, root)
  project_direct_edits.take_baseline(watch)
  v2 = _save(client, mo, project_id, "a.md", "one\nMo\n", v1)  # not scanned yet
  (root / "a.md").write_text("one\nMo\ndirect\n")
  assert asyncio.run(project_direct_edits.scan_once(watch, quiet=True)) == 1
  direct = _change(client, auth, project_id, _history(client, auth, project_id)[0]["id"])
  [file] = direct["files"]
  assert (direct["display_name"], file["before_revision"]) == (project_direct_edits.DIRECT_NAME, v2)
  # Undoing the direct edit leaves Mo's save in place.
  assert _undo(client, auth, project_id, direct).status_code == 200
  assert (root / "a.md").read_text() == "one\nMo\n"


def test_a_run_moving_a_file_onto_a_name_it_removed_keeps_one_row_per_name(client, auth, db):
  project_id = _project(client, auth)
  x, y = _rev("x\n"), _rev("y\n")
  run, other_run = (project_history.Origin(agent_of="owner", group_key=f"run:c:{n}") for n in (1, 2))

  def record(*changes, origin=run):
    entry = project_history.record(
      db, project_id, list(changes), actor_key="agent:c", display_name="Agent", at=now_naive_utc(), origin=origin,
    )
    db.commit()
    return entry

  first = record(project_history.FileChange(path="x.md", before=x, after=None, change_id=1))
  assert record(project_history.FileChange(path="x.md", prior_path="y.md", before=y, after=y, change_id=2)) == first
  rows = db.query(models.ProjectHistoryFile).filter_by(entry_id=first)
  assert {(r.path, r.status, r.before_revision, r.after_revision) for r in rows} == {
    ("x.md", "modified", x, y), ("y.md", "deleted", y, None)}

  # Onto a name someone else filled after the run left it: a new change.
  second = record(project_history.FileChange(path="z.md", before=None, after=x, change_id=3), origin=other_run)
  record(project_history.FileChange(path="z.md", before=x, after=None, change_id=4), origin=project_history.Origin())
  record(project_history.FileChange(path="z.md", before=None, after=y, change_id=5), origin=project_history.Origin())
  moved = record(project_history.FileChange(path="z.md", prior_path="w.md", before=y, after=y, change_id=6),
                 origin=other_run)
  assert moved != second
  db.rollback()


def test_a_renamed_files_history_follows_it_and_undo_moves_it_back(client, auth, db):
  project_id = _project(client, auth)
  _save(client, auth, project_id, "docs/a.md", "a\n", None)
  assert client.post(f"/api/projects/{project_id}/move", headers=auth,
                     json={"from_path": "docs/a.md", "to_path": "docs/b.md"}).status_code == 200
  assert client.post(f"/api/projects/{project_id}/move", headers=auth,
                     json={"from_path": "docs", "to_path": "notes"}).status_code == 200
  folder, renamed, added = _history(client, auth, project_id)
  assert (folder["status"], folder["folder"], folder["prior_path"], folder["path"]) == (
    "renamed", True, "docs", "notes")
  assert (renamed["status"], renamed["prior_path"], renamed["path"]) == ("renamed", "docs/a.md", "docs/b.md")
  assert [e["id"] for e in _history(client, auth, project_id, path="notes/b.md")] == [
    folder["id"], renamed["id"], added["id"]]
  # Another file at the old name has a history of its own.
  _save(client, auth, project_id, "docs/a.md", "another\n", None)
  assert len(_history(client, auth, project_id, path="docs/a.md")) == 1

  root = _root(db, project_id)
  assert client.post(f"/api/projects/{project_id}/move", headers=auth,
                     json={"from_path": "notes/b.md", "to_path": "notes/c.md"}).status_code == 200
  latest = _change(client, auth, project_id, _history(client, auth, project_id)[0]["id"])
  response = _undo(client, auth, project_id, latest)
  assert response.status_code == 200, response.text
  assert (root / "notes" / "b.md").read_text() == "a\n" and not (root / "notes" / "c.md").exists()
  # A folder rename is listed but not undone from History.
  [row] = _change(client, auth, project_id, folder["id"])["files"]
  assert row["undoable"] is False


def test_a_deleted_folder_lists_the_files_history_knew_and_undo_brings_them_back(client, auth, db):
  project_id = _project(client, auth)
  _save(client, auth, project_id, "notes/a.md", "a\n", None)
  _save(client, auth, project_id, "notes/sub/b.md", "b\n", None)
  _save(client, auth, project_id, "notes/gone.md", "gone\n", None)
  assert client.delete(f"/api/projects/{project_id}/file", headers=auth,
                       params={"path": "notes/gone.md"}).status_code == 200
  # Changed since without a record (as an agent does in a project only its
  # owner works on): History no longer knows what it holds, so leaves it out
  # rather than offering an older version.
  _save(client, auth, project_id, "notes/stale.md", "saved\n", None)
  (_root(db, project_id) / "notes" / "stale.md").write_text("written directly\n")
  assert client.delete(f"/api/projects/{project_id}/file", headers=auth, params={"path": "notes"}).status_code == 200
  deleted = _history(client, auth, project_id)[0]
  assert (deleted["status"], deleted["folder"], deleted["path"], deleted["file_count"]) == (
    "deleted", True, "notes", 2)
  change = _change(client, auth, project_id, deleted["id"])
  assert {(f["path"], f["status"], f["undoable"]) for f in change["files"]} == {
    ("notes", "deleted", False), ("notes/a.md", "deleted", True), ("notes/sub/b.md", "deleted", True)}
  response = _undo(client, auth, project_id, change)
  assert response.status_code == 200, response.text
  root = _root(db, project_id)
  assert (root / "notes" / "a.md").read_text() == "a\n" and (root / "notes" / "sub" / "b.md").read_text() == "b\n"
  assert not (root / "notes" / "gone.md").exists()


# -- the owner's agent in a project of her own -----------------------------------------

@pytest.fixture
def solo_runs():
  """Runs of the owner's agent in projects nobody else works on, followed
  from scratch for each test."""
  yield
  project_direct_edits._agent_watches.clear()
  project_direct_edits._agent_caches.clear()


def _solo_run(project_id, chat_id, *steps):
  """One run of the agent in ``chat_id``: each step changes the folder (or
  does anything else a tool might), then the step is looked at."""
  async def run():
    async with agent_workspaces.session(chat_id) as ws:
      assert ws is None  # no copy: the agent writes the folder itself
      for step in steps:
        await asyncio.to_thread(step)
        await project_direct_edits.agent_step(project_id, chat_id)
  asyncio.run(run())


def test_the_owners_agent_run_in_her_own_project_is_one_change(client, auth, db, solo_runs):
  project_id = _project(client, auth, "Mine")
  v1 = _save(client, auth, project_id, "notes.md", "one\n", None)
  root = _root(db, project_id)
  (root / "old.md").write_text("old\n")  # never through Möbius: no version of it is kept
  chat_id = _agent_chat(db, project_id, "Tidy the notes")

  def first():
    (root / "notes.md").write_text("one\ntwo\n")
    (root / "new.md").write_text("new\n")

  def second():
    (root / "old.md").unlink()
    (root / "notes.md").write_text("one\ntwo\nthree\n")

  _solo_run(project_id, chat_id, first, second)
  run, _saved = _history(client, auth, project_id)
  assert (run["actor_key"], run["display_name"], run["agent_of"]) == (f"agent:{chat_id}", "Tidy the notes", "owner")
  files = {f["path"]: f for f in _change(client, auth, project_id, run["id"])["files"]}
  assert {path: f["status"] for path, f in files.items()} == {
    "new.md": "added", "notes.md": "modified", "old.md": "deleted",
  }
  assert (files["notes.md"]["before_revision"], files["notes.md"]["after_revision"]) == (
    v1, _rev("one\ntwo\nthree\n"),
  )
  # Nothing was copied up front: a version from before that was never kept is
  # named, and undo leaves it out.
  assert files["notes.md"]["undoable"] and files["new.md"]["undoable"]
  assert (files["old.md"]["before_revision"], files["old.md"]["undoable"]) == (_rev("old\n"), False)
  assert _undo(client, auth, project_id, _change(client, auth, project_id, run["id"]), ["notes.md", "new.md"]).status_code == 200
  assert (root / "notes.md").read_text() == "one\n" and not (root / "new.md").exists()

  _solo_run(project_id, chat_id, lambda: (root / "notes.md").write_text("again\n"))
  assert [e["file_count"] for e in _history(client, auth, project_id)] == [1, 2, 3, 1]
  assert not project_direct_edits._agent_watches  # followed only while it runs


def test_her_own_saves_and_edits_between_runs_are_never_her_agents(client, auth, db, solo_runs):
  project_id = _project(client, auth, "Mine")
  root = _root(db, project_id)
  (root / "draft.md").write_text("hers\n")  # before any run
  chat_id = _agent_chat(db, project_id, "Project agent")

  def step():
    (root / "agent.md").write_text("the agent's\n")
    _save(client, auth, project_id, "saved.md", "saved in the browser\n", None)

  _solo_run(project_id, chat_id, step)
  (root / "draft.md").write_text("hers, edited between runs\n")
  _solo_run(project_id, chat_id, lambda: (root / "agent.md").write_text("the agent's, again\n"))

  second, first, saved = _history(client, auth, project_id)
  assert (saved["actor_key"], saved["path"]) == ("owner", "saved.md")
  assert first["agent_of"] == second["agent_of"] == "owner"
  assert [f["path"] for f in _change(client, auth, project_id, first["id"])["files"]] == ["agent.md"]
  [file] = _change(client, auth, project_id, second["id"])["files"]
  assert (file["path"], file["before_revision"]) == ("agent.md", _rev("the agent's\n"))


def test_a_files_version_from_before_the_run_comes_from_the_last_commit(client, auth, db, solo_runs):
  import subprocess
  project_id = _project(client, auth, "Mine")
  root = _root(db, project_id)
  (root / "plan.md").write_text("committed\n")
  (root / "todo.md").write_text("committed\n")
  git = ["git", "-C", str(root), "-c", "user.name=T", "-c", "user.email=t@example.com"]
  subprocess.run([*git, "init", "-q"], check=True)
  subprocess.run([*git, "add", "plan.md", "todo.md"], check=True)
  subprocess.run([*git, "commit", "-qm", "start"], check=True)
  (root / "todo.md").write_text("changed since the commit\n")
  chat_id = _agent_chat(db, project_id, "Project agent")

  def step():
    (root / "plan.md").write_text("the agent's plan\n")
    (root / "todo.md").write_text("the agent's list\n")

  _solo_run(project_id, chat_id, step)
  [run] = _history(client, auth, project_id)
  change = _change(client, auth, project_id, run["id"])
  files = {f["path"]: f for f in change["files"]}
  assert files["plan.md"]["undoable"] and files["plan.md"]["kept"]
  assert not files["todo.md"]["kept"]  # the commit does not hold what it held before
  assert _undo(client, auth, project_id, change, ["plan.md"]).status_code == 200
  assert (root / "plan.md").read_text() == "committed\n"


def test_a_runs_steps_refresh_screens_and_its_end_rebuilds_results(client, auth, db, solo_runs, monkeypatch):
  from app import project_feed
  rebuilt = []
  monkeypatch.setattr(project_feed, "_source_changed", rebuilt.append)
  monkeypatch.setattr(project_feed, "_deliver", lambda callback, *args: callback(*args))
  project_id = _project(client, auth, "Mine")
  root = _root(db, project_id)
  chat_id = _agent_chat(db, project_id, "Project agent")

  async def run():
    async with agent_workspaces.session(chat_id):
      (root / "index.html").write_text("<h1>Half done</h1>\n")
      await project_direct_edits.agent_step(project_id, chat_id)
      assert rebuilt == []
      (root / "index.html").write_text("<h1>Done</h1>\n")  # its last step, not looked at yet
  asyncio.run(run())
  assert rebuilt == [project_id]
  [run_entry] = _history(client, auth, project_id)
  [file] = _change(client, auth, project_id, run_entry["id"])["files"]
  assert file["after_revision"] == _rev("<h1>Done</h1>\n")


def test_over_the_file_cap_a_run_only_refreshes_screens(client, auth, db, solo_runs, monkeypatch):
  from app import project_scan, project_watch
  monkeypatch.setattr(project_scan, "MAX_TRACKED_FILES", 2)
  project_watch.reset_for_tests()
  project_id = _project(client, auth, "Big")
  root = _root(db, project_id)
  for name in ("a.md", "b.md", "c.md"):
    (root / name).write_text("x\n")
  chat_id = _agent_chat(db, project_id, "Project agent")

  async def run():
    async with agent_workspaces.session(chat_id):
      (root / "a.md").write_text("edited\n")
      assert await project_direct_edits.agent_step(project_id, chat_id) is False
      await project_watch._look(project_id, chat_id)
  try:
    asyncio.run(run())
  finally:
    project_watch.reset_for_tests()
  assert _history(client, auth, project_id) == []
  db.expire_all()
  assert db.query(models.ProjectChange).filter_by(project_id=project_id, kind="agent_edited").count() == 1


def test_a_project_walking_too_many_ignored_files_only_refreshes_screens(client, auth, db, solo_runs, monkeypatch):
  from app import project_scan
  monkeypatch.setattr(project_scan, "MAX_WALKED", 4)
  project_id = _project(client, auth, "Logs")
  root = _root(db, project_id)
  (root / ".gitignore").write_text("*.log\n")
  for index in range(5):
    (root / f"{index}.log").write_text("x\n")  # never project files, still walked
  chat_id = _agent_chat(db, project_id, "Project agent")

  async def run():
    async with agent_workspaces.session(chat_id):
      (root / "a.md").write_text("edited\n")
      assert await project_direct_edits.agent_step(project_id, chat_id) is False
  asyncio.run(run())
  assert _history(client, auth, project_id) == []


def test_a_run_joining_one_under_way_starts_after_its_baseline(client, auth, db, solo_runs, monkeypatch):
  import time
  taking = project_direct_edits.take_baseline
  monkeypatch.setattr(project_direct_edits, "take_baseline", lambda watch: (time.sleep(0.3), taking(watch)))
  project_id = _project(client, auth, "Mine")
  root = _root(db, project_id)
  first, second = (_agent_chat(db, project_id, title) for title in ("First", "Second"))
  joined = asyncio.Event()

  async def first_run():
    async with project_direct_edits.owner_agent_run(first):
      await joined.wait()

  async def second_run():
    await asyncio.sleep(0.05)  # once the first run is taking the baseline
    async with project_direct_edits.owner_agent_run(second):
      (root / "second.md").write_text("the second run's\n")
      await project_direct_edits.agent_step(project_id, second)
    joined.set()

  async def both():
    await asyncio.gather(first_run(), second_run())
  asyncio.run(both())
  [entry] = _history(client, auth, project_id)
  assert entry["actor_key"] == f"agent:{second}"
  assert [f["path"] for f in _change(client, auth, project_id, entry["id"])["files"]] == ["second.md"]


def test_a_stopped_run_still_records_its_last_edits_and_is_followed_no_more(client, auth, db, solo_runs, monkeypatch):
  project_id = _project(client, auth, "Mine")
  root = _root(db, project_id)
  chat_id = _agent_chat(db, project_id, "Project agent")

  async def run():
    async with agent_workspaces.session(chat_id):
      (root / "half.md").write_text("half done\n")
      await asyncio.sleep(3600)  # stopped here

  async def stop():
    task = asyncio.ensure_future(run())
    await asyncio.sleep(0.2)
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
  asyncio.run(stop())
  [entry] = _history(client, auth, project_id)
  assert [f["path"] for f in _change(client, auth, project_id, entry["id"])["files"]] == ["half.md"]
  assert not project_direct_edits._agent_watches

  # Stopped again during its last scan: nothing is recorded then, but the
  # watch still goes, so edits between runs never reach the next one's entry.
  scanning = asyncio.Event()

  async def stuck_scan(*_args, **_kwargs):
    scanning.set()
    await asyncio.sleep(3600)
  monkeypatch.setattr(project_direct_edits, "_scan_logged", stuck_scan)

  async def stop_twice():
    async def run_again():
      async with agent_workspaces.session(chat_id):
        await asyncio.sleep(3600)
    task = asyncio.ensure_future(run_again())
    await asyncio.sleep(0.2)
    task.cancel()
    await scanning.wait()
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
  asyncio.run(stop_twice())
  assert not project_direct_edits._agent_watches


def test_an_agent_in_a_shared_project_is_never_followed_in_the_folder(client, auth, db, solo_runs):
  project_id = _project(client, auth)
  _member(client, auth, project_id)
  chat_id = _agent_chat(db, project_id, "Project agent")

  async def run():
    async with project_direct_edits.owner_agent_run(chat_id):
      assert not project_direct_edits._agent_watches
      assert await project_direct_edits.agent_step(project_id, chat_id) is False
  asyncio.run(run())


# -- keeping History -------------------------------------------------------------------

def test_history_outlives_the_change_log_and_keeps_the_versions_it_names(client, auth, db, monkeypatch):
  monkeypatch.setattr(project_activity, "PROJECT_CHANGE_LIMIT", 2)
  monkeypatch.setattr(project_history, "ENTRY_LIMIT", 3)
  project_id = _project(client, auth)
  for name in "abcde":
    _save(client, auth, project_id, f"{name}.md", f"{name}\n", None)
  assert [e["path"] for e in _history(client, auth, project_id)] == ["e.md", "d.md", "c.md"]
  db.expire_all()
  assert db.query(models.ProjectHistoryFile).filter_by(project_id=project_id).count() == 3
  assert db.query(models.ProjectChange).filter_by(project_id=project_id).count() == 2
  referenced = project_versions.referenced_revisions(db, project_id)
  db.rollback()
  assert _rev("c\n") in referenced and _rev("a\n") not in referenced


# -- opening a change ------------------------------------------------------------------

def test_opening_a_change_shows_each_file_and_its_diff(client, auth, db, monkeypatch):
  project_id = _project(client, auth)
  _changeset(client, auth, project_id, {
    "a.md": ("one\ntwo\nthree\n", None), "gone.md": ("bye\n", None), "logo.bin": (b"\x00\x01", None)})
  _changeset(client, auth, project_id, {
    "a.md": ("one\nTWO\nthree\n", _rev("one\ntwo\nthree\n")), "new.md": ("hello\n", None),
    "gone.md": (None, _rev("bye\n")), "logo.bin": (b"\x00\x02", _rev(b"\x00\x01")),
  })
  entry = _change(client, auth, project_id, _history(client, auth, project_id)[0]["id"])
  files = {f["path"]: f for f in entry["files"]}
  assert {path: f["status"] for path, f in files.items()} == {
    "a.md": "modified", "new.md": "added", "gone.md": "deleted", "logo.bin": "modified"}
  assert "-two\n+TWO\n" in files["a.md"]["patch"]
  assert (files["a.md"]["additions"], files["a.md"]["deletions"]) == (1, 1)
  assert "new file mode" in files["new.md"]["patch"] and "+++ b/new.md" in files["new.md"]["patch"]
  assert "deleted file mode" in files["gone.md"]["patch"] and "-bye" in files["gone.md"]["patch"]
  assert files["logo.bin"]["binary"] is True and files["logo.bin"]["patch"] == ""
  assert all(f["undoable"] and f["kept"] and f["changed_since"] is None for f in files.values())

  monkeypatch.setattr(history_routes, "DIFF_SIDE_MAX", 8)
  files = {f["path"]: f for f in _change(client, auth, project_id, entry["id"])["files"]}
  assert files["a.md"]["truncated"] is True and files["a.md"]["patch"] == ""


def test_reading_a_version_for_a_diff_stops_at_its_limit(client, auth, db):
  project_id = _project(client, auth)
  content = b"x" * 5000
  revision = project_versions.keep(project_id, content)
  assert project_versions.read_at_most(project_id, revision, 5000) == content
  assert project_versions.read_at_most(project_id, revision, 4999) is None


# -- undo ------------------------------------------------------------------------------

def _three_file_change(client, auth, project_id):
  _changeset(client, auth, project_id, {"a.md": ("a\n", None), "c.md": ("c\n", None)})
  _changeset(client, auth, project_id, {
    "a.md": ("a2\n", _rev("a\n")), "b.md": ("b\n", None), "c.md": (None, _rev("c\n"))})
  return _change(client, auth, project_id, _history(client, auth, project_id)[0]["id"])


def test_undo_takes_every_file_of_a_change_back_as_one_change_by_whoever_undoes_it(client, auth, db):
  project_id = _project(client, auth)
  mo, member_id = _member(client, auth, project_id)
  change = _three_file_change(client, auth, project_id)
  response = _undo(client, mo, project_id, change)
  assert response.status_code == 200, response.text
  root = _root(db, project_id)
  assert (root / "a.md").read_text() == "a\n" and not (root / "b.md").exists() and (root / "c.md").read_text() == "c\n"
  undo = _history(client, auth, project_id)[0]
  assert response.json()["entry_id"] == undo["id"]
  assert (undo["actor_key"], undo["undo_of"], undo["file_count"]) == (f"member:{member_id}", change["id"], 3)
  assert undo["undid"]["actor_key"] == "owner"
  # Undone, the change's files have all changed since: it cannot be undone twice.
  again = _change(client, auth, project_id, change["id"])
  assert {f["changed_since"]["entry_id"] for f in again["files"]} == {undo["id"]}
  assert not any(f["undoable"] for f in again["files"])
  assert _undo(client, auth, project_id, again).status_code == 409
  # And the undo itself can be undone.
  assert _undo(client, auth, project_id, _change(client, auth, project_id, undo["id"])).status_code == 200
  assert (root / "a.md").read_text() == "a2\n" and (root / "b.md").exists() and not (root / "c.md").exists()


def test_a_file_changed_since_is_named_and_nothing_is_undone_until_the_person_leaves_it_out(client, auth, db):
  project_id = _project(client, auth)
  mo, _member_id = _member(client, auth, project_id)
  change = _three_file_change(client, auth, project_id)
  _save(client, mo, project_id, "a.md", "a2\nMo\n", _rev("a2\n"))
  seen = _change(client, auth, project_id, change["id"])
  files = {f["path"]: f for f in seen["files"]}
  assert files["a.md"]["changed_since"]["display_name"] == "Mo" and not files["a.md"]["undoable"]
  assert files["b.md"]["undoable"] and files["c.md"]["undoable"]

  refused = _undo(client, auth, project_id, seen)
  assert refused.status_code == 409
  assert refused.json()["detail"]["code"] == "changed_since" and refused.json()["detail"]["paths"] == ["a.md"]
  root = _root(db, project_id)
  assert (root / "b.md").exists() and not (root / "c.md").exists()

  assert _undo(client, auth, project_id, seen, ["b.md", "c.md"]).status_code == 200
  assert (root / "a.md").read_text() == "a2\nMo\n" and not (root / "b.md").exists() and (root / "c.md").exists()


def test_a_change_that_grew_since_it_was_seen_is_not_undone(client, auth, db):
  project_id = _project(client, auth)
  v1 = _save(client, auth, project_id, "a.md", "one\n", None)
  v2 = _save(client, auth, project_id, "a.md", "one\ntwo\n", v1)
  seen = _change(client, auth, project_id, _history(client, auth, project_id)[0]["id"])
  _save(client, auth, project_id, "a.md", "one\ntwo\nthree\n", v2)  # the same change, grown
  response = _undo(client, auth, project_id, seen)
  assert response.status_code == 409 and response.json()["detail"]["paths"] == ["a.md"]
  assert (_root(db, project_id) / "a.md").read_text() == "one\ntwo\nthree\n"


def test_an_edit_landing_while_the_undo_runs_refuses_all_of_it(client, auth, db):
  project_id = _project(client, auth)
  change = _three_file_change(client, auth, project_id)
  root = _root(db, project_id)
  (root / "b.md").write_text("written meanwhile\n")  # not in History yet
  response = _undo(client, auth, project_id, change)
  assert response.status_code == 409
  assert response.json()["detail"]["code"] == "file_revision_conflict"
  assert response.json()["detail"]["path"] == "b.md"
  assert (root / "a.md").read_text() == "a2\n" and not (root / "c.md").exists()


def test_a_version_no_longer_kept_counts_as_changed_since(client, auth, db, clock):
  project_id = _project(client, auth)
  v1 = _save(client, auth, project_id, "a.md", "one\n", None)
  clock(10)
  _save(client, auth, project_id, "a.md", "two\n", v1)
  entry_id = _history(client, auth, project_id)[0]["id"]
  project_versions._blob_path(project_id, v1).unlink()
  seen = _change(client, auth, project_id, entry_id)
  [file] = seen["files"]
  assert (file["kept"], file["undoable"], file["changed_since"]) == (False, False, None)
  assert _undo(client, auth, project_id, seen).status_code == 409
  assert (_root(db, project_id) / "a.md").read_text() == "two\n"


def test_undoing_a_delete_brings_the_file_back_and_never_over_a_new_one(client, auth, db):
  project_id = _project(client, auth)
  _save(client, auth, project_id, "a.md", "keep me\n", None)
  assert client.delete(f"/api/projects/{project_id}/file", headers=auth, params={"path": "a.md"}).status_code == 200
  deleted = _change(client, auth, project_id, _history(client, auth, project_id)[0]["id"])
  assert deleted["status"] == "deleted"
  _save(client, auth, project_id, "a.md", "new file\n", None)
  assert _undo(client, auth, project_id, deleted).status_code == 409
  assert client.delete(f"/api/projects/{project_id}/file", headers=auth, params={"path": "a.md"}).status_code == 200
  # Changed since all the same: History never says it is safe.
  assert _undo(client, auth, project_id, deleted).status_code == 409
  latest = _change(client, auth, project_id, _history(client, auth, project_id)[0]["id"])
  assert _undo(client, auth, project_id, latest).status_code == 200
  assert (_root(db, project_id) / "a.md").read_text() == "new file\n"


def test_undo_past_what_one_changeset_may_carry_is_refused_whole(client, auth, db, monkeypatch):
  project_id = _project(client, auth)
  change = _three_file_change(client, auth, project_id)
  monkeypatch.setattr(history_routes, "CHANGESET_MAX_BYTES", 3)
  assert _undo(client, auth, project_id, change).status_code == 413
  root = _root(db, project_id)
  assert (root / "a.md").read_text() == "a2\n" and (root / "b.md").exists() and not (root / "c.md").exists()


def test_undo_says_what_each_file_held_and_names_only_the_changes_files(client, auth, db):
  project_id = _project(client, auth)
  change = _three_file_change(client, auth, project_id)
  url = f"/api/projects/{project_id}/history/{change['id']}/undo"
  assert client.post(url, headers=auth, json={"paths": ["a.md"], "expected": {}}).status_code == 400
  assert client.post(url, headers=auth, json={"paths": ["zzz.md"], "expected": {"zzz.md": None}}).status_code == 404


# -- who sees what ---------------------------------------------------------------------

def test_a_member_never_sees_or_undoes_what_happened_before_they_joined(client, auth, db):
  project_id = _project(client, auth)
  secret = _save(client, auth, project_id, "notes.md", "secret draft\n", None)
  clean = _save(client, auth, project_id, "notes.md", "clean\n", secret)
  _save(client, auth, project_id, "private.md", "mine\n", None)
  assert client.delete(f"/api/projects/{project_id}/file", headers=auth, params={"path": "private.md"}).status_code == 200
  before = _history(client, auth, project_id)
  mo, _member_id = _member(client, auth, project_id)
  _save(client, auth, project_id, "notes.md", "after\n", clean)

  [seen] = _history(client, mo, project_id)
  assert _history(client, mo, project_id, path="notes.md") == [seen]
  [file] = _change(client, mo, project_id, seen["id"])["files"]
  assert "secret" not in file["patch"] and file["before_revision"] == clean
  for entry in before:
    assert client.get(f"/api/projects/{project_id}/history/{entry['id']}", headers=mo).status_code == 404
    refused = client.post(f"/api/projects/{project_id}/history/{entry['id']}/undo", headers=mo,
                          json={"paths": [entry["path"]], "expected": {entry["path"]: None}})
    assert refused.status_code == 404
  assert not (_root(db, project_id) / "private.md").exists()
  # The owner sees all of it.
  assert len(_history(client, auth, project_id)) == len(before) + 1


def test_readers_may_look_but_not_undo_and_other_projects_learn_nothing(client, auth, db):
  project_id = _project(client, auth)
  mo, member_id = _member(client, auth, project_id)
  change = _three_file_change(client, auth, project_id)
  member = db.get(models.ProjectMember, member_id)
  member.role = "viewer"
  db.commit()
  assert _history(client, mo, project_id) and _change(client, mo, project_id, change["id"])
  assert _undo(client, mo, project_id, change).status_code == 403
  stranger, _stranger_id = _member(client, auth, _project(client, auth, "Elsewhere"), "Sam")
  for response in (
    client.get(f"/api/projects/{project_id}/history", headers=stranger),
    client.get(f"/api/projects/{project_id}/history/{change['id']}", headers=stranger),
    _undo(client, stranger, project_id, change),
  ):
    assert response.status_code == 404
  assert (_root(db, project_id) / "b.md").exists()


def test_the_list_is_paged(client, auth, db):
  project_id = _project(client, auth)
  for name in "abc":
    _save(client, auth, project_id, f"{name}.md", "x\n", None)
  response = client.get(f"/api/projects/{project_id}/history", headers=auth, params={"limit": 2, "offset": 1})
  assert [e["path"] for e in response.json()["entries"]] == ["b.md", "a.md"]
  assert response.json()["truncated"] is False
  assert client.get(f"/api/projects/{project_id}/history", headers=auth,
                    params={"limit": 1}).json()["truncated"] is True
