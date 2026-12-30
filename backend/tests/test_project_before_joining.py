"""What was removed from a project before someone was invited is not theirs
to see, wherever the project shows more than what it holds now
(``joined_at`` in routes/projects.py)."""

import asyncio
import json
import os
import shutil

import pytest

from app import agent_workspaces, models, project_git, project_versions
from app.agent_coordination import build_coordination_context_delivery
from app.chat_writer import create_chat
from tests.test_agent_workspaces import _git, _on_disk
from tests.test_project_history import _bearer, _join, _project, _quiet, _root, _save, project  # noqa: F401
from tests.test_text_sessions import _open, _push, _until, live  # noqa: F401

SECRET = "hunter2"
BEFORE = "2026-01-01T00:00:00Z"


def _get(client, headers, pid, page, **params):
  return client.get(f"/api/projects/{pid}/{page}", headers=headers, params=params)


def _secret_committed_then_removed(root):
  """The last commit holds a password in three ways; all of it is gone from
  the files by the time anyone is invited."""
  _git(root, "init", "-q", "-b", "main")
  (root / "notes.txt").write_text(f"password: {SECRET}\n")
  (root / f"{SECRET}.txt").write_text("a name can say it too\n")
  (root / "same.txt").write_text("same\n")
  (root / "gone later.txt").write_text("fine\n")
  _git(root, "add", "-A")
  _git(root, "commit", "-qm", f"login {SECRET}", when=BEFORE)
  (root / "notes.txt").write_text("nothing here\n")
  (root / f"{SECRET}.txt").unlink()


def test_the_changes_since_an_older_commit_hold_nothing_from_before_a_member_joined(client, auth, db, project):  # noqa: F811
  pid, root = project
  _secret_committed_then_removed(root)
  mia = _bearer(_join(client, auth, pid))
  # The owner's own view stays whole.
  assert {row["path"] for row in _get(client, auth, pid, "git/status").json()["changes"]} == {"notes.txt", f"{SECRET}.txt"}
  assert SECRET in _get(client, auth, pid, "git/diff", path="notes.txt").text

  status = _get(client, mia, pid, "git/status").json()
  assert (status["available"], status["changes"], status["counts"]) == (True, [], {})
  assert status["line_stats"]["deletions"] == 0
  assert _get(client, mia, pid, "git/diff", path="notes.txt").json()["status"] == "clean"
  assert _get(client, mia, pid, "git/diff", path=f"{SECRET}.txt").status_code == 404

  # Everything changed since she came is there, compared with the last commit.
  _save(client, auth, pid, "same.txt", "same\nand new\n")
  _save(client, auth, pid, "notes.txt", "nothing here\nstill\n")
  _save(client, auth, pid, "new.txt", "new\n")
  (root / "gone later.txt").unlink()
  _quiet(pid)
  answer = _get(client, mia, pid, "git/status")
  assert {row["path"]: row["status"] for row in answer.json()["changes"]} == {
    "same.txt": "modified", "new.txt": "untracked", "gone later.txt": "deleted",
  }
  assert SECRET not in answer.text
  assert "+and new" in _get(client, mia, pid, "git/diff", path="same.txt").json()["patch"]
  assert _get(client, mia, pid, "git/diff", path="notes.txt").json()["status"] == "clean"
  assert "-fine" in _get(client, mia, pid, "git/diff", path="gone later.txt").json()["patch"]

  # A commit made since holds nothing older, so all is compared with it.
  assert client.post(f"/api/projects/{pid}/git/commit", headers=mia, json={"message": "Tidy"}).status_code == 200
  _save(client, auth, pid, "notes.txt", "nothing here\nstill\nmore\n")
  assert "+more" in _get(client, mia, pid, "git/diff", path="notes.txt").json()["patch"]


def test_a_file_that_went_away_before_a_member_joined_keeps_its_name_to_itself(client, auth, db, project):  # noqa: F811
  """Also when its content is still in the project, under another name."""
  pid, root = project
  _git(root, "init", "-q", "-b", "main")
  (root / f"{SECRET}.txt").write_text("the plan\n")
  (root / f"empty {SECRET}.txt").write_text("")
  (root / "a.txt").write_text(f"{SECRET}\n")
  _git(root, "add", "-A")
  _git(root, "commit", "-qm", "Start", when=BEFORE)
  (root / f"{SECRET}.txt").rename(root / "plan.txt")
  (root / f"empty {SECRET}.txt").unlink()
  (root / "other.txt").write_text("")
  (root / "a.txt").write_text("nothing here\n")
  (root / "b.txt").write_text(f"{SECRET}\n")
  (root / f"staged {SECRET}.txt").write_text("never committed\n")
  _git(root, "add", f"staged {SECRET}.txt")
  (root / f"staged {SECRET}.txt").unlink()
  mia = _bearer(_join(client, auth, pid))
  gone = [f"{SECRET}.txt", f"empty {SECRET}.txt", f"staged {SECRET}.txt"]
  assert set(gone) < {row["path"] for row in _get(client, auth, pid, "git/status").json()["changes"]}

  answer = _get(client, mia, pid, "git/status")
  assert {row["path"] for row in answer.json()["changes"]} == {"plan.txt", "other.txt", "b.txt"}
  assert SECRET not in answer.text
  assert all(_get(client, mia, pid, "git/diff", path=path).status_code == 404 for path in gone)
  assert _get(client, mia, pid, "git/diff", path="a.txt").json()["status"] == "clean"

  # A file renamed since she came was hers to see under both names.
  (root / "same.txt").write_text("same\n")
  _git(root, "add", "same.txt")
  _git(root, "commit", "-qm", "Same", when=BEFORE)
  zoe = _bearer(_join(client, auth, pid, "Zoe"))
  (root / "same.txt").rename(root / "moved same.txt")
  _quiet(pid)
  changes = {row["path"]: row["status"] for row in _get(client, zoe, pid, "git/status").json()["changes"]}
  assert (changes["same.txt"], changes["moved same.txt"]) == ("deleted", "untracked")


def test_what_a_member_may_have_seen_is_told_apart_inside_a_larger_repository(tmp_path):
  _git(tmp_path, "init", "-q", "-b", "main")
  root = tmp_path / "inside"
  root.mkdir()
  for name in ("a.txt", "b.txt"):
    (root / name).write_text("same\n")
  _git(tmp_path, "add", "-A")
  _git(tmp_path, "commit", "-qm", "Start", when=BEFORE)
  held = _git(tmp_path, "rev-parse", "HEAD:inside/a.txt")
  for name in ("a.txt", "b.txt"):
    (root / name).unlink()
  status = project_git.project_status(root, seen=frozenset({("a.txt", held)}))
  assert [row["path"] for row in status["changes"]] == ["a.txt"]


def _members_chat(db, pid, member, name="mia"):
  chat = f"{name}-{pid[:8]}"
  db.add(create_chat(id=chat, title="Mia's chat", project_id=pid, messages=[]))
  db.flush()
  db.add(models.ProjectGuestChat(chat_id=chat, member_id=member["id"]))
  db.commit()
  return chat


def test_a_members_agent_starts_from_the_files_as_they_stand(client, auth, db, project):  # noqa: F811
  pid, root = project
  _secret_committed_then_removed(root)
  chat = _members_chat(db, pid, _join(client, auth, pid))
  ws = asyncio.run(agent_workspaces.prepare(chat))
  assert _git(ws.folder, "status", "--porcelain") == ""
  assert (ws.folder / "notes.txt").read_text() == "nothing here\n"
  objects = [line.split()[0] for line in _git(
    ws.folder, "cat-file", "--batch-all-objects", "--batch-check").splitlines()]
  assert all(SECRET not in _git(ws.folder, "cat-file", "-p", oid) for oid in objects)  # commits and names too


@pytest.mark.parametrize("kind", ["pictures", "small notes"])
def test_a_run_counts_the_first_commit_a_members_copy_gets(client, auth, db, project, kind):  # noqa: F811
  """It holds every file a second time, also those the project's own Git does
  not have: when the copy is made, and when one from before gets it later."""
  pid, root = project
  _git(root, "init", "-q", "-b", "main")
  _git(root, "commit", "-qm", "Start", "--allow-empty", when=BEFORE)
  for n in range(8 if kind == "pictures" else 300):
    file = root / f"part-{n % 7}" / f"{n}.bin"
    file.parent.mkdir(exist_ok=True)
    file.write_bytes(os.urandom(700_000 if kind == "pictures" else 90))
  mia = _join(client, auth, pid)
  store = project_versions._project_dir(pid)

  def prepare(chat):
    copy = agent_workspaces.folder_for(chat).parent
    before, counted = _on_disk(copy, store), agent_workspaces.bytes_to_copy(chat)
    ws = asyncio.run(agent_workspaces.prepare(chat))
    written = _on_disk(copy, store) - before
    assert written <= counted <= written * 1.15 + 300_000
    assert agent_workspaces.bytes_to_copy(chat) == 0
    return ws

  prepare(_members_chat(db, pid, mia, "first"))
  chat = _members_chat(db, pid, mia, "second")
  ws = prepare(chat)
  shutil.rmtree(ws.folder / ".git")
  _git(root, "clone", "-q", "--no-checkout", str(root), str(ws.meta / "older"))
  (ws.meta / "older" / ".git").rename(ws.folder / ".git")
  (ws.meta / "older").rmdir()
  identity = agent_workspaces._identity_path(ws)
  identity.write_text(json.dumps({**json.loads(identity.read_text()), "own_start": False}))
  prepare(chat)


def test_the_change_log_and_claims_start_when_a_member_joined(client, auth, db, project):  # noqa: F811
  pid, _root = project
  _save(client, auth, pid, f"fire {SECRET}.txt", "x\n")
  assert client.delete(f"/api/projects/{pid}/file", headers=auth, params={"path": f"fire {SECRET}.txt"}).status_code < 300
  claim = {"path": "a.txt", "summary": f"Planning to fire {SECRET}"}
  assert client.put(f"/api/projects/{pid}/work-claim", headers=auth, json=claim).status_code < 300
  assert SECRET in _get(client, auth, pid, "changes", after=0).text

  member = _join(client, auth, pid)
  mia = _bearer(member)
  assert _get(client, mia, pid, "changes", after=0).json()["changes"] == []
  assert _get(client, mia, pid, "work-claims").json()["claims"] == []
  with client.websocket_connect(f"/api/projects/{pid}/changes/stream") as ws:
    ws.send_text(json.dumps({"type": "hello", "token": mia["Authorization"].split()[1], "after": 0}))
    assert SECRET not in ws.receive_text()
  chat = _members_chat(db, pid, member)
  assert SECRET not in build_coordination_context_delivery(db, chat, None).text

  _save(client, auth, pid, "b.txt", "b\n")
  assert client.put(f"/api/projects/{pid}/work-claim", headers=auth,
                    json={"path": "b.txt", "summary": "Writing b"}).status_code < 300
  assert [row["path"] for row in _get(client, mia, pid, "changes", after=0).json()["changes"]] == ["b.txt"]
  assert [row["summary"] for row in _get(client, mia, pid, "work-claims").json()["claims"]] == ["Writing b"]
  assert "Writing b" in build_coordination_context_delivery(db, chat, None).text


def test_typing_removed_before_a_member_joined_is_not_sent_to_their_editor(live, auth, db):  # noqa: F811
  client = live
  pid = _project(client, auth)
  _join(client, auth, pid)  # typing together needs someone else in the project
  _save(client, auth, pid, "n.txt", "one\n")
  url = f"/api/projects/{pid}/document"
  owner_token = auth["Authorization"].split()[1]
  with client.websocket_connect(url) as owner:
    version = _open(owner, owner_token)["version"]
    for change in ([4, [0, SECRET]], [4, [len(SECRET)]]):
      _push(owner, version, change, "a")
      result = _until(owner, "push-result")
      assert result["ok"], result
      version = result["version"]
    zoe = _join(client, auth, pid, "Zoe")["Authorization"].split()[1]
    with client.websocket_connect(url) as hers:
      assert _open(hers, zoe)["text"] == "one\n"
      hers.send_text(json.dumps({"type": "pull", "version": 0}))
      while (answer := json.loads(hers.receive_text()))["type"] not in {"reset", "updates"}:
        pass
      assert (answer["type"], answer.get("text")) == ("reset", "one\n")
      # What is typed from here on she catches up on as usual.
      _push(owner, version, [4, [0, "two"]], "a")
      assert _until(owner, "push-result")["ok"]
      hers.send_text(json.dumps({"type": "pull", "version": version}))
      assert [update["changes"] for update in _until(hers, "updates")["updates"]] == [[4, [0, "two"]]]
