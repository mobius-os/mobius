"""Owner agents in shared projects: their own copies publishing through the gateway."""

from __future__ import annotations

import asyncio
import json
import hashlib
import os
import shutil
import subprocess
import time
from pathlib import Path
from urllib.parse import urlsplit

import pytest

from app import agent_scratch, agent_workspaces, models, project_mutations as pm, project_versions, project_writes


def _rev(text: str) -> str:
  return hashlib.sha256(text.encode()).hexdigest()


def _project(client, auth, *, shared=True, files=None):
  project = client.post("/api/projects", headers=auth, json={"name": "Team", "template_id": "blank"}).json()["id"]
  for path, text in (files or {"app.py": "one\ntwo\nthree\nfour\nfive\n", "README.md": "# Team\n"}).items():
    assert client.put(f"/api/projects/{project}/file?path={path}", headers=auth,
                      json={"content": text, "expected_revision": None}).status_code == 200
  member_headers = None
  if shared:
    invite = client.post(f"/api/projects/{project}/invites", headers=auth,
                         json={"invitee_name": "Mo"}).json()
    body = client.post("/api/projects/invites/redeem", json={
      "invite": urlsplit(invite["join_url"]).fragment, "display_name": "Mo"}).json()
    member_headers = {"Authorization": f"Bearer {body['access_token']}"}
  return project, member_headers


def _agent_chat(db, project, chat_id, title):
  from app.chat_writer import create_chat
  db.add(create_chat(id=chat_id, title=title, project_id=project, messages=[]))
  db.commit()


def _root(db, project) -> Path:
  from app.routes.projects import _project_root
  db.expire_all()
  return _project_root(db.get(models.Project, project))


def _ws(db, project, chat_id, title="Agent"):
  chat_id = f"{chat_id}-{project[:8]}"  # chat ids are unique, as in real use
  _agent_chat(db, project, chat_id, title)
  ws = asyncio.run(agent_workspaces.prepare(chat_id))
  assert ws is not None
  return ws


def _step(ws, **kwargs):
  return asyncio.run(agent_workspaces.step(ws, **kwargs))


def _rows(db, project):
  db.expire_all()
  rows = db.query(models.ProjectChange).filter_by(project_id=project).order_by(models.ProjectChange.id).all()
  db.rollback()
  return rows


def _clashes(db, project):
  db.expire_all()
  rows = db.query(models.ProjectEditClash).filter_by(project_id=project).all()
  db.rollback()
  return rows


# -- the gateway ---------------------------------------------------------------------

def test_a_changeset_lands_as_one_transaction_with_one_id_on_every_row(client, auth, db):
  project, _mo = _project(client, auth)
  root = _root(db, project)
  txn, outcomes = pm.apply_changes(
    project_id=project, root=root, actor_key="owner", display_name="test",
    changes=[
      pm.Change("app.py", b"ONE\ntwo\nthree\nfour\nfive\n", _rev("one\ntwo\nthree\nfour\nfive\n")),
      pm.Change("new/file.txt", b"new\n", None),
      pm.Change("README.md", None, _rev("# Team\n")),
    ],
  )
  assert [o.result for o in outcomes] == [pm.APPLIED, pm.APPLIED, pm.APPLIED]
  rows = [r for r in _rows(db, project) if r.txn_id == txn]
  assert sorted((r.kind, r.path) for r in rows) == [
    ("file_saved", "app.py"), ("file_saved", "new/file.txt"), ("path_deleted", "README.md")]
  assert not (root / "README.md").exists()


def test_the_same_change_twice_is_a_no_op(client, auth, db):
  project, _mo = _project(client, auth)
  root = _root(db, project)
  change = pm.Change("app.py", b"changed\n", _rev("one\ntwo\nthree\nfour\nfive\n"))
  pm.apply_changes(project_id=project, root=root, changes=[change], actor_key="owner", display_name="test")
  before = len(_rows(db, project))
  _txn, [again] = pm.apply_changes(project_id=project, root=root, changes=[change], actor_key="owner", display_name="test")
  assert again.result == pm.UNCHANGED and len(_rows(db, project)) == before


def test_removing_a_file_someone_edited_since_keeps_their_edit(client, auth, db):
  project, mo = _project(client, auth)
  root = _root(db, project)
  assert client.put(f"/api/projects/{project}/file?path=README.md", headers=mo, json={
    "content": "# Team, by Mo\n", "expected_revision": _rev("# Team\n"), "opened_revision": _rev("# Team\n"),
  }).status_code == 200
  _txn, [outcome] = pm.apply_changes(
    project_id=project, root=root, actor_key="owner", display_name="test",
    changes=[pm.Change("README.md", None, _rev("# Team\n"))],
  )
  assert outcome.result == pm.KEPT and (root / "README.md").read_text() == "# Team, by Mo\n"


def test_a_change_whose_base_is_not_held_asks_for_it(client, auth, db):
  project, _mo = _project(client, auth)
  with pytest.raises(pm.BaseMissing):
    pm.apply_changes(
      project_id=project, root=_root(db, project), actor_key="owner", display_name="test",
      changes=[pm.Change("app.py", b"x\n", _rev("never seen\n"))],
    )


def test_a_save_over_a_folder_is_refused_with_its_reason_and_changes_nothing(client, auth, db):
  project, _mo = _project(client, auth)
  root = _root(db, project)
  (root / "site").mkdir()
  (root / "site/index.html").write_text("<p/>\n")
  response = client.put(f"/api/projects/{project}/file?path=site&force=true", headers=auth,
                        json={"content": "a file\n"})
  assert response.status_code == 409 and response.json()["detail"]["code"] == "path_blocked"
  assert (root / "site/index.html").read_text() == "<p/>\n"


def test_a_multi_file_publication_that_fails_part_way_changes_nothing(client, auth, db, monkeypatch):
  project, _mo = _project(client, auth)
  root = _root(db, project)

  def broken(*args, **kwargs):
    raise RuntimeError("database is unavailable")

  real_record = project_writes._record
  monkeypatch.setattr(project_writes, "_record", broken)
  with pytest.raises(RuntimeError):
    pm.apply_changes(project_id=project, root=root, actor_key="owner", display_name="test", txn_id="txn-fail",
                     changes=[pm.Change("a.txt", b"a\n", None), pm.Change("b.txt", b"b\n", None)])
  monkeypatch.setattr(project_writes, "_record", real_record)
  assert not [r for r in _rows(db, project) if r.txn_id == "txn-fail"]  # nobody saw half of it
  assert not (root / "a.txt").exists() and not (root / "b.txt").exists()


# -- workspaces ------------------------------------------------------------------------

def test_a_project_only_the_owner_works_on_gets_no_workspace(client, auth, db):
  project, _mo = _project(client, auth, shared=False)
  _agent_chat(db, project, f"solo-{project[:8]}", "Solo")
  assert asyncio.run(agent_workspaces.prepare(f"solo-{project[:8]}")) is None


def test_a_workspace_is_a_real_copy_with_its_own_history(client, auth, db):
  project, _mo = _project(client, auth)
  root = _root(db, project)
  assert client.post(f"/api/projects/{project}/git/init", headers=auth).status_code == 200
  (root / "local-only.log").write_text("log\n")
  ws = _ws(db, project, "agent-a")
  assert (ws.folder / "app.py").read_text() == (root / "app.py").read_text()
  assert (ws.folder / "local-only.log").exists()
  for name in ("app.py", "README.md"):
    mine, theirs = os.stat(ws.folder / name), os.stat(root / name)
    assert mine.st_ino != theirs.st_ino and mine.st_nlink == 1  # copied, never hard-linked
  assert (ws.folder / ".git").is_dir() and (ws.folder / ".git").resolve() != (root / ".git").resolve()
  head = subprocess.run(["git", "-C", str(root), "rev-parse", "HEAD"], capture_output=True, text=True).stdout
  assert subprocess.run(["git", "-C", str(ws.folder), "rev-parse", "HEAD"], capture_output=True, text=True).stdout == head


def test_two_agents_editing_unrelated_files_both_land_without_anyone_merging(client, auth, db):
  project, _mo = _project(client, auth)
  root = _root(db, project)
  a, b = _ws(db, project, "agent-a", "Claude"), _ws(db, project, "agent-b", "Codex")
  (a.folder / "app.py").write_text("one\ntwo\nthree\nfour\nfive\n# backend auth by A\n")
  (b.folder / "README.md").write_text("# Team\nFrontend auth by B\n")
  _step(a)
  _step(b)
  assert (root / "app.py").read_text().endswith("# backend auth by A\n")
  assert (root / "README.md").read_text() == "# Team\nFrontend auth by B\n"
  _step(a)
  assert (a.folder / "README.md").read_text() == "# Team\nFrontend auth by B\n"  # taken in
  credit = {(r.path, r.actor_key, r.display_name) for r in _rows(db, project) if r.actor_key.startswith("agent:")}
  assert credit == {("app.py", a.actor_key, "Project agent"), ("README.md", b.actor_key, "Project agent")}
  assert _clashes(db, project) == []


def test_two_agents_editing_different_sections_of_one_file_are_combined(client, auth, db):
  project, _mo = _project(client, auth)
  root = _root(db, project)
  a, b = _ws(db, project, "agent-a"), _ws(db, project, "agent-b")
  (a.folder / "app.py").write_text("ONE by A\ntwo\nthree\nfour\nfive\n")
  (b.folder / "app.py").write_text("one\ntwo\nthree\nfour\nFIVE by B\n")
  _step(a)
  report = _step(b)
  assert [o.result for o in report.published] == [pm.MERGED]
  assert (root / "app.py").read_text() == "ONE by A\ntwo\nthree\nfour\nFIVE by B\n"
  assert (b.folder / "app.py").read_text() == "ONE by A\ntwo\nthree\nfour\nFIVE by B\n"
  assert "Combined" in report.note()
  assert _clashes(db, project) == []


def test_two_agents_editing_the_same_lines_keep_both_versions_and_record_the_clash(client, auth, db):
  project, mo = _project(client, auth)
  root = _root(db, project)
  a = _ws(db, project, "agent-a", "Claude")
  # Mo (a person) edits line two; then the agent, from its older copy, too.
  assert client.put(f"/api/projects/{project}/file?path=app.py", headers=mo, json={
    "content": "one\ntwo by Mo\nthree\nfour\nfive\n",
    "expected_revision": _rev("one\ntwo\nthree\nfour\nfive\n"),
    "opened_revision": _rev("one\ntwo\nthree\nfour\nfive\n"),
  }).status_code == 200
  (a.folder / "app.py").write_text("one\ntwo by agent\nthree\nfour\nfive\n")
  report = _step(a)
  assert [o.result for o in report.published] == [pm.CLASH]
  assert (root / "app.py").read_text() == "one\ntwo by agent\nthree\nfour\nfive\n"
  [clash] = _clashes(db, project)
  assert project_versions.read(project, clash.replaced_revision) == b"one\ntwo by Mo\nthree\nfour\nfive\n"
  assert clash.replaced_actor.startswith("member:")
  assert project_versions.read(project, _rev("one\ntwo by Mo\nthree\nfour\nfive\n")) is not None
  assert "Same lines" in report.note()


def test_a_long_command_writing_in_one_workspace_cannot_overwrite_what_another_publishes(client, auth, db):
  """Agent A runs a formatter that rewrites app.py over time; meanwhile agent
  B publishes an edit of app.py. A's command only ever touches A's copy; when
  A publishes, B's edit is combined in, not overwritten."""
  project, _mo = _project(client, auth)
  root = _root(db, project)
  a, b = _ws(db, project, "agent-a"), _ws(db, project, "agent-b")
  formatter = subprocess.Popen(
    ["bash", "-c", (
      f"for i in 1 2 3; do printf 'one\\ntwo\\nthree\\nfour\\nfive\\n# formatted pass %s\\n' $i > {a.folder}/app.py; sleep 0.2; done"
    )],
  )
  (b.folder / "app.py").write_text("one by B\ntwo\nthree\nfour\nfive\n")
  _step(b)
  assert (root / "app.py").read_text() == "one by B\ntwo\nthree\nfour\nfive\n"
  assert formatter.wait(timeout=20) == 0
  assert (root / "app.py").read_text() == "one by B\ntwo\nthree\nfour\nfive\n"  # untouched by the command
  _step(a)
  assert (root / "app.py").read_text() == "one by B\ntwo\nthree\nfour\nfive\n# formatted pass 3\n"


def test_incoming_changes_reach_files_the_agent_has_not_changed_and_wait_for_the_others(client, auth, db):
  project, mo = _project(client, auth)
  a = _ws(db, project, "agent-a")
  for path, old, new in (("README.md", "# Team\n", "# Team by Mo\n"),
                         ("app.py", "one\ntwo\nthree\nfour\nfive\n", "one\ntwo\nthree\nfour\nfive by Mo\n")):
    assert client.put(f"/api/projects/{project}/file?path={path}", headers=mo, json={
      "content": new, "expected_revision": _rev(old), "opened_revision": _rev(old)}).status_code == 200
  # The agent is in the middle of editing app.py when the step runs.
  (a.folder / "app.py").write_text("one by agent\ntwo\nthree\nfour\nfive\n")
  report = asyncio.run(agent_workspaces.step(a, take_in=False))
  assert [o.result for o in report.published] == [pm.MERGED]
  report = _step(a)
  assert report.incoming == ["README.md", "app.py"]
  assert (a.folder / "README.md").read_text() == "# Team by Mo\n"
  assert (a.folder / "app.py").read_text() == "one by agent\ntwo\nthree\nfour\nfive by Mo\n"
  assert "Read them again" in report.note()


def test_publication_is_idempotent_across_a_lost_bookkeeping_write(client, auth, db, monkeypatch):
  project, _mo = _project(client, auth)
  a = _ws(db, project, "agent-a")
  (a.folder / "app.py").write_text("published once\n")
  real = agent_workspaces._write_bases
  calls = {"n": 0}

  def lose_first(ws, bases, *rest):
    calls["n"] += 1
    if calls["n"] == 1:
      raise OSError("crash before the bases were saved")
    real(ws, bases, *rest)

  monkeypatch.setattr(agent_workspaces, "_write_bases", lose_first)
  with pytest.raises(OSError):
    _step(a)
  monkeypatch.setattr(agent_workspaces, "_write_bases", real)
  before = len(_rows(db, project))
  report = _step(a)
  assert [o.result for o in report.published] == [pm.UNCHANGED]
  assert len(_rows(db, project)) == before
  assert len([r for r in _rows(db, project) if r.revision == _rev("published once\n")]) == 1


def test_a_background_process_writing_after_its_tool_call_is_published(client, auth, db):
  project, _mo = _project(client, auth)
  root = _root(db, project)
  chat_id = f"agent-bg-{project[:8]}"
  _agent_chat(db, project, chat_id, "Agent")

  async def run():
    async with agent_workspaces.session(chat_id) as ws:
      subprocess.Popen(["bash", "-c", f"sleep 0.5; echo generated > {ws.folder}/gen.txt"])
      deadline = time.monotonic() + 20
      while time.monotonic() < deadline and not (root / "gen.txt").exists():
        await asyncio.sleep(0.2)

  asyncio.run(run())
  assert (root / "gen.txt").read_text() == "generated\n"
  [row] = [r for r in _rows(db, project) if r.path == "gen.txt"]
  assert row.actor_key == f"agent:{chat_id}"


# -- isolation (the room itself is tested in test_project_agent_access) -----------------

def _run(ws, script: str) -> int:
  return subprocess.run(["bash", "-c", script], cwd=ws.folder, capture_output=True, timeout=60).returncode


def test_destructive_git_in_a_workspace_touches_nobody_else(client, auth, db):
  project, _mo = _project(client, auth)
  root = _root(db, project)
  assert client.post(f"/api/projects/{project}/git/init", headers=auth).status_code == 200
  a, b = _ws(db, project, "agent-a"), _ws(db, project, "agent-b")
  history = subprocess.run(["git", "-C", str(root), "log", "--format=%H"], capture_output=True, text=True).stdout
  assert _run(a, (
    f"cd {a.folder} && git reset -q --hard && git branch -m wrecked && git reflog expire --expire=now --all "
    "&& git gc -q --prune=now && rm -rf .git"
  )) == 0
  assert not (a.folder / ".git").exists()
  assert subprocess.run(["git", "-C", str(root), "log", "--format=%H"], capture_output=True, text=True).stdout == history
  assert subprocess.run(["git", "-C", str(b.folder), "log", "--format=%H"], capture_output=True, text=True).stdout == history


def test_removing_many_files_at_once_waits_for_the_owner_and_everything_else_publishes(client, auth, db):
  files = {f"f{i}.txt": f"file {i}\n" for i in range(8)}
  project, _mo = _project(client, auth, files=files)
  root = _root(db, project)
  ws = _ws(db, project, "agent-rm")
  for i in range(6):
    (ws.folder / f"f{i}.txt").unlink()
  (ws.folder / "f7.txt").write_text("edited\n")
  report = _step(ws)
  held = [f"f{i}.txt" for i in range(6)]
  assert report.held_deletions == held and "request_deletion_confirmation" in report.note()
  assert all((root / path).exists() for path in held)
  assert (root / "f7.txt").read_text() == "edited\n"  # the rest still published
  assert _step(ws).held_deletions == held              # stays held, step after step
  agent_workspaces.confirm_deletions(ws, held)
  assert _step(ws).held_deletions == []
  assert not any((root / path).exists() for path in held)


def test_keeping_held_removals_puts_the_files_back_in_the_workspace(client, auth, db):
  files = {f"f{i}.txt": f"file {i}\n" for i in range(6)}
  project, _mo = _project(client, auth, files=files)
  root = _root(db, project)
  ws = _ws(db, project, "agent-keep")
  for i in range(5):
    (ws.folder / f"f{i}.txt").unlink()
  assert len(_step(ws).held_deletions) == 5
  restored = agent_workspaces.restore_held_deletions(ws, agent_workspaces.held_deletions(ws))
  assert sorted(restored) == [f"f{i}.txt" for i in range(5)]
  assert (ws.folder / "f0.txt").read_text() == "file 0\n"
  report = _step(ws)
  assert report.held_deletions == [] and all((root / f"f{i}.txt").exists() for i in range(6))


def test_removing_a_few_files_publishes_as_before(client, auth, db):
  files = {f"f{i}.txt": f"file {i}\n" for i in range(8)}
  project, _mo = _project(client, auth, files=files)
  root = _root(db, project)
  ws = _ws(db, project, "agent-few")
  for i in range(2):
    (ws.folder / f"f{i}.txt").unlink()
  assert _step(ws).held_deletions == []
  assert not (root / "f0.txt").exists() and not (root / "f1.txt").exists()


def test_a_chat_purged_past_recovery_takes_its_copy_with_it(client, auth, db):
  from app.chat_retention import _purge_chat_storage
  project, _mo = _project(client, auth)
  kept, gone = _ws(db, project, "agent-kept"), _ws(db, project, "agent-gone")
  _purge_chat_storage(gone.chat_id)
  assert kept.folder.exists() and not gone.folder.parent.exists()


# -- an agent always continues from the latest authoritative version ------------------

FILE = "one\ntwo\nthree\nfour\nfive\n"


def test_after_combining_the_publishing_agents_workspace_holds_the_combined_file(client, auth, db):
  """Claude publishes first; Codex publishes an edit of another section and
  the gateway combines them. Before Codex's next tool call (the step that
  follows this one) its workspace already holds the combined file, and the
  next step has nothing left to publish."""
  project, _mo = _project(client, auth)
  root = _root(db, project)
  claude, codex = _ws(db, project, "claude", "Claude"), _ws(db, project, "codex", "Codex")
  (claude.folder / "app.py").write_text("ONE by Claude\ntwo\nthree\nfour\nfive\n")
  (codex.folder / "app.py").write_text("one\ntwo\nthree\nfour\nFIVE by Codex\n")
  _step(claude)
  report = _step(codex)
  combined = "ONE by Claude\ntwo\nthree\nfour\nFIVE by Codex\n"
  assert [(o.path, o.result) for o in report.published] == [("app.py", pm.MERGED)]
  assert (root / "app.py").read_text() == combined
  assert (codex.folder / "app.py").read_text() == combined
  assert _step(codex).published == []  # converged: nothing republished
  assert _step(claude).incoming == ["app.py"] and (claude.folder / "app.py").read_text() == combined


def test_after_a_clash_the_other_persons_brought_back_edit_reaches_the_workspace(client, auth, db):
  from app import edit_clashes
  project, mo = _project(client, auth)
  claude = _ws(db, project, "claude", "Claude")
  assert client.put(f"/api/projects/{project}/file?path=app.py", headers=mo, json={
    "content": "one\ntwo by Mo\nthree\nfour\nfive\n", "expected_revision": _rev(FILE), "opened_revision": _rev(FILE),
  }).status_code == 200
  (claude.folder / "app.py").write_text("one\ntwo by Claude\nthree\nfour\nfive\n")
  _step(claude)
  [clash] = _clashes(db, project)
  db.query(models.ProjectEditClash).filter_by(id=clash.id).update({"state": edit_clashes.REPLACED})
  db.commit()
  assert client.post(f"/api/projects/{project}/clashes/{clash.id}", headers=mo, json={"action": "restore"}).status_code == 200
  report = _step(claude)
  assert report.incoming == ["app.py"]
  assert (claude.folder / "app.py").read_text() == "one\ntwo by Mo\nthree\nfour\nfive\n"


def test_a_background_publish_is_followed_by_the_combined_file_at_the_next_tool_boundary(client, auth, db):
  """The watcher publishes between tool calls without touching the files a
  running command may be writing; the combined result arrives at the step
  after the next tool call."""
  project, _mo = _project(client, auth)
  claude, codex = _ws(db, project, "claude"), _ws(db, project, "codex")
  (claude.folder / "app.py").write_text("ONE by Claude\ntwo\nthree\nfour\nfive\n")
  _step(claude)
  (codex.folder / "app.py").write_text("one\ntwo\nthree\nfour\nFIVE by Codex\n")
  background = asyncio.run(agent_workspaces.step(codex, take_in=False))
  assert [o.result for o in background.published] == [pm.MERGED]
  assert (codex.folder / "app.py").read_text() == "one\ntwo\nthree\nfour\nFIVE by Codex\n"  # untouched mid-command
  boundary = _step(codex)
  assert boundary.incoming == ["app.py"]
  assert (codex.folder / "app.py").read_text() == "ONE by Claude\ntwo\nthree\nfour\nFIVE by Codex\n"


@pytest.mark.parametrize("members_agent", [False, True])
def test_a_file_changed_again_before_the_combined_text_is_taken_in_still_publishes(client, auth, db, members_agent):
  """A command writes a file twice while the watcher publishes, and someone
  else's edit was combined with the first write."""
  project, mo = _project(client, auth)
  member = db.query(models.ProjectMember).filter_by(project_id=project).one().id
  db.rollback()
  agent = _ws(db, project, "agent")
  if members_agent:
    agent.author_key = f"member:{member}"
  assert client.put(f"/api/projects/{project}/file?path=app.py", headers=mo, json={
    "content": FILE.replace("five", "five by Mo"), "expected_revision": _rev(FILE), "opened_revision": _rev(FILE),
  }).status_code == 200
  for line in ("ONE", "ONE again"):
    (agent.folder / "app.py").write_text(FILE.replace("one", line))
    [outcome] = _step(agent, take_in=False).published
    assert outcome.result == pm.MERGED
  (agent.folder / "later.md").write_text("later\n")
  _step(agent)
  combined = FILE.replace("one", "ONE again").replace("five", "five by Mo")
  assert (_root(db, project) / "app.py").read_text() == (agent.folder / "app.py").read_text() == combined
  assert (_root(db, project) / "later.md").read_text() == "later\n"
  assert _clashes(db, project) == []


def test_a_file_someone_renamed_meanwhile_still_publishes_when_changed_again(client, auth, db):
  project, mo = _project(client, auth)
  agent = _ws(db, project, "agent-renamed")
  assert client.put(f"/api/projects/{project}/file?path=app.py", headers=mo, json={
    "content": FILE.replace("five", "five by Mo"), "expected_revision": _rev(FILE), "opened_revision": _rev(FILE),
  }).status_code == 200
  assert client.post(f"/api/projects/{project}/move", headers=mo, json={
    "from_path": "app.py", "to_path": "main.py"}).status_code == 200
  (agent.folder / "app.py").write_text(FILE.replace("one", "ONE"))
  _step(agent, take_in=False)
  (agent.folder / "main.py").write_text(FILE.replace("one", "ONE again"))  # its copy followed the rename
  _step(agent, take_in=False)
  assert (_root(db, project) / "main.py").read_text() == FILE.replace("one", "ONE again").replace("five", "five by Mo")


@pytest.mark.parametrize("members_agent", [False, True])
def test_a_file_replaced_by_one_under_the_name_someone_renamed_it_to_publishes(client, auth, db, members_agent):
  """The agent removes a file and writes an unrelated one under the name the
  project's file was renamed to meanwhile: the removal follows the rename onto
  the path of the new file."""
  project, mo = _project(client, auth)
  member = db.query(models.ProjectMember).filter_by(project_id=project).one().id
  db.rollback()
  agent = _ws(db, project, "agent-replaced")
  if members_agent:
    agent.author_key = f"member:{member}"
  assert client.post(f"/api/projects/{project}/move", headers=mo, json={
    "from_path": "app.py", "to_path": "main.py"}).status_code == 200
  (agent.folder / "app.py").unlink()
  (agent.folder / "main.py").write_text("something else entirely\n")
  _step(agent)
  assert not (_root(db, project) / "app.py").exists()
  assert (_root(db, project) / "main.py").read_text() == "something else entirely\n"
  (agent.folder / "main.py").write_text("something else again\n")
  _step(agent)
  assert (_root(db, project) / "main.py").read_text() == (agent.folder / "main.py").read_text() == "something else again\n"


def test_a_file_changed_on_both_sides_since_the_last_publish_is_reported_not_silently_stale(client, auth, db):
  project, mo = _project(client, auth)
  claude = _ws(db, project, "claude")
  assert client.put(f"/api/projects/{project}/file?path=app.py", headers=mo, json={
    "content": "one\ntwo\nthree\nfour\nfive by Mo\n", "expected_revision": _rev(FILE), "opened_revision": _rev(FILE),
  }).status_code == 200
  # The agent's command changed the file after this step's publish ran.
  (claude.folder / "app.py").write_text("one by Claude\ntwo\nthree\nfour\nfive\n")
  incoming, waiting, _blocked = agent_workspaces._take_in(claude)
  assert incoming == [] and waiting == ["app.py"]
  note = agent_workspaces.StepReport(waiting=waiting).note()
  assert "app.py" in note and "combined when your changes publish" in note
  # ...and the very next step publishes, combines and brings the result in.
  report = _step(claude)
  assert (claude.folder / "app.py").read_text() == "one by Claude\ntwo\nthree\nfour\nfive by Mo\n"
  assert report.waiting == []


def _owner(db, project, *changes):
  return pm.apply_changes(project_id=project, root=_root(db, project), changes=list(changes),
                          actor_key="owner", display_name="Owner")


def test_a_rename_into_a_name_taken_after_its_file_was_removed_waits_and_says_so(client, auth, db):
  """The agent renames old.txt (unedited) and d.txt; meanwhile the owner
  removes old.txt and creates another new.txt. Publishing the agent's new.txt
  as a new file would replace hers, so the whole batch waits, naming the
  taken name, until the agent picks another one."""
  project, _mo = _project(client, auth, files={"old.txt": "old\n", "d.txt": "d\n"})
  root = _root(db, project)
  claude = _ws(db, project, "claude")
  (claude.folder / "old.txt").rename(claude.folder / "new.txt")
  (claude.folder / "d.txt").rename(claude.folder / "e.txt")
  _owner(db, project, pm.Change("old.txt", None, _rev("old\n")), pm.Change("new.txt", b"theirs\n", None))
  for _ in range(2):  # still held at the next step: taking in left the rename alone
    report = _step(claude)
    assert report.published == [] and report.held_moves == ["new.txt"]
    assert "new.txt" in report.note() and report.waiting == []
    assert (root / "new.txt").read_text() == "theirs\n"
    assert (root / "d.txt").exists() and not (root / "e.txt").exists()
    assert (claude.folder / "new.txt").read_text() == "old\n"
  assert _clashes(db, project) == []
  (claude.folder / "new.txt").rename(claude.folder / "kept.txt")
  report = _step(claude)
  assert report.held_moves == [] and "renamed a file" not in (report.note() or "")
  assert (root / "kept.txt").read_text() == "old\n" and (root / "new.txt").read_text() == "theirs\n"
  assert (root / "e.txt").read_text() == "d\n" and not (root / "d.txt").exists()
  assert any(row.kind == "path_moved" and row.path == "e.txt" for row in _rows(db, project))
  assert (claude.folder / "new.txt").read_text() == "theirs\n"  # hers, taken in
  assert _clashes(db, project) == []


def test_every_rename_of_a_held_batch_keeps_its_names_until_it_publishes(client, auth, db):
  """Two unedited renames, both files removed by the owner and both new names
  taken. Publishing names one taken name at a time; renaming just that one
  to a free name leaves the batch held on the other, never sent as a new
  file replacing hers, until it too has a free name."""
  project, _mo = _project(client, auth, files={"a.txt": "a\n", "c.txt": "c\n"})
  root = _root(db, project)
  claude = _ws(db, project, "claude")
  (claude.folder / "a.txt").rename(claude.folder / "b.txt")
  (claude.folder / "c.txt").rename(claude.folder / "d.txt")
  _owner(db, project, pm.Change("a.txt", None, _rev("a\n")), pm.Change("c.txt", None, _rev("c\n")),
         pm.Change("b.txt", b"bee\n", None), pm.Change("d.txt", b"dee\n", None))
  freed = {"b.txt": "b2.txt", "d.txt": "d2.txt"}
  report = _step(claude)
  assert report.published == [] and len(report.held_moves) == 1
  first = report.held_moves[0]
  assert _step(claude).held_moves == [first]  # taking in kept both renames
  (claude.folder / first).rename(claude.folder / freed[first])
  report = _step(claude)
  second = next(name for name in freed if name != first)
  assert report.published == [] and report.held_moves == [second]
  assert (root / "b.txt").read_text() == "bee\n" and (root / "d.txt").read_text() == "dee\n"
  assert not (root / freed[first]).exists()
  (claude.folder / second).rename(claude.folder / freed[second])
  report = _step(claude)
  assert report.held_moves == []
  assert (root / "b2.txt").read_text() == "a\n" and (root / "d2.txt").read_text() == "c\n"
  assert (root / "b.txt").read_text() == "bee\n" and (root / "d.txt").read_text() == "dee\n"
  assert (claude.folder / "b.txt").read_text() == "bee\n" and (claude.folder / "d.txt").read_text() == "dee\n"
  assert _clashes(db, project) == []


def test_a_held_rename_is_not_undone_by_another_renames_taken_name_in_the_batch(client, auth, db):
  """A rename to a name taken while its file is still there publishes apart
  (the old file goes, the new one combines with the one there); that must not
  turn the batch's held rename into a new file replacing someone's."""
  project, _mo = _project(client, auth, files={"a.txt": "a\n", "old.txt": "old\n"})
  root = _root(db, project)
  claude = _ws(db, project, "claude")
  (claude.folder / "a.txt").rename(claude.folder / "b.txt")
  (claude.folder / "old.txt").rename(claude.folder / "new.txt")
  _owner(db, project, pm.Change("b.txt", b"bee\n", None), pm.Change("old.txt", None, _rev("old\n")),
         pm.Change("new.txt", b"theirs\n", None))
  report = _step(claude)
  assert report.published == [] and report.held_moves == ["new.txt"]
  assert (root / "new.txt").read_text() == "theirs\n" and (root / "b.txt").read_text() == "bee\n"
  assert (root / "a.txt").read_text() == "a\n"
  assert _clashes(db, project) == []


def test_a_rename_to_a_taken_name_publishes_apart_and_the_others_still_move(client, auth, db):
  project, _mo = _project(client, auth, files={"a.txt": "a\n", "d.txt": "d\n"})
  root = _root(db, project)
  claude = _ws(db, project, "claude")
  (claude.folder / "a.txt").rename(claude.folder / "b.txt")
  (claude.folder / "d.txt").rename(claude.folder / "e.txt")
  _owner(db, project, pm.Change("b.txt", b"bee\n", None))
  report = _step(claude)
  assert report.published
  assert not (root / "a.txt").exists() and not (root / "d.txt").exists()
  assert (root / "e.txt").read_text() == "d\n"
  moves = [row.path for row in _rows(db, project) if row.kind == "path_moved"]
  assert moves == ["e.txt"]


def test_a_step_out_of_time_never_replaces_what_the_next_command_saved(client, auth, db, monkeypatch):
  """The step was accepted and found the file untouched, but its time ends
  before it replaces it: the agent's next command has saved the file since."""
  project, mo = _project(client, auth)
  codex = _ws(db, project, "codex")
  assert client.put(f"/api/projects/{project}/file?path=app.py", headers=mo, json={
    "content": "one\ntwo\nthree\nfour\nfive by Mo\n", "expected_revision": _rev(FILE), "opened_revision": _rev(FILE),
  }).status_code == 200
  assert client.put(f"/api/projects/{project}/file?path=later.md", headers=mo, json={
    "content": "also Mo\n", "expected_revision": None,
  }).status_code == 200
  until, keep = time.monotonic() + 60, project_versions.keep

  def paused(*args):
    # Between the scan and the replacement.
    monkeypatch.setattr(agent_workspaces, "_out_of_time", lambda given: given == until)
    (codex.folder / "app.py").write_text("one by Codex\ntwo\nthree\nfour\nfive\n")
    return keep(*args)

  monkeypatch.setattr(project_versions, "keep", paused)
  late = _step(codex, until=until)
  monkeypatch.undo()
  assert late.incoming == [] and "tried again after your next command" in late.note()
  assert (codex.folder / "app.py").read_text() == "one by Codex\ntwo\nthree\nfour\nfive\n"
  assert sorted(path.name for path in codex.folder.iterdir()) == ["README.md", "app.py"]  # nor anything half-written
  # The step after that command publishes its edit and brings in Mo's.
  report = _step(codex, until=time.monotonic() + 60)
  assert report.incoming == ["app.py", "later.md"] and not report.out_of_time
  assert (codex.folder / "app.py").read_text() == "one by Codex\ntwo\nthree\nfour\nfive by Mo\n"


# -- Codex hears of others' changes through its tool hook ------------------------------

def test_a_step_reached_after_its_hook_gave_up_publishes_but_changes_nothing_here(client, auth, db, monkeypatch):
  from app import auth as auth_module
  project, mo = _project(client, auth)
  codex = _ws(db, project, "codex")
  monkeypatch.setitem(agent_workspaces._active, codex.chat_id, codex)
  owner = db.query(models.Owner).first()
  token = auth_module.create_agent_token(codex.chat_id, owner.username, token_epoch=owner.token_epoch)
  assert client.put(f"/api/projects/{project}/file?path=app.py", headers=mo, json={
    "content": "one\ntwo\nthree\nfour\nfive by Mo\n", "expected_revision": _rev(FILE), "opened_revision": _rev(FILE),
  }).status_code == 200
  (codex.folder / "mine.md").write_text("by Codex\n")

  def ask(until):
    answer = client.get(f"/api/project-agent/{codex.chat_id}/notes?until={until!r}",
                        headers={"Authorization": f"Bearer {token}"})
    assert answer.status_code == 200
    return answer.json()["note"]

  assert "tried again after your next command" in ask(time.monotonic())
  assert (_root(db, project) / "mine.md").read_text() == "by Codex\n"
  assert (codex.folder / "app.py").read_text() == FILE
  assert 'Others changed, now updated in your workspace: "app.py" (by "Mo")' in ask(time.monotonic() + 60)
  assert (codex.folder / "app.py").read_text().endswith("five by Mo\n")


def test_a_refused_write_from_an_older_version_never_overwrites_the_newer_edit_when_retried(
    client, auth, db, monkeypatch):
  project, mo = _project(client, auth)
  root = _root(db, project)
  claude = _ws(db, project, "claude-retry")
  newer = "ONE by Mo\ntwo\nthree\nfour\nfive\n"
  assert client.put(f"/api/projects/{project}/file?path=app.py", headers=mo, json={
    "content": newer, "expected_revision": _rev(FILE), "opened_revision": _rev(FILE),
  }).status_code == 200
  _step(claude)  # takes Mo's edit in
  # Written from the version the agent had before (it never read Mo's): the
  # two edits fit alone but not together.
  monkeypatch.setattr(project_versions, "MAX_VERSION_BYTES", 36)
  (claude.folder / "app.py").write_text("one\ntwo\nthree\nfour\nFIVE by Claude\n")
  for _ in range(2):  # the retry is still made on the older version
    report = _step(claude)
    assert [o.result for o in report.published] == [pm.REFUSED]
    assert report.kept_newer == []
    assert (root / "app.py").read_text() == newer
  monkeypatch.setattr(project_versions, "MAX_VERSION_BYTES", 64)
  report = _step(claude)
  assert [o.result for o in report.published] == [pm.MERGED]
  assert (root / "app.py").read_text() == "ONE by Mo\ntwo\nthree\nfour\nFIVE by Claude\n"


def test_a_refused_write_to_a_file_renamed_since_is_retried_on_the_older_version(client, auth, db, monkeypatch):
  # The draft follows the rename here, and so do the version this copy agreed
  # on and the older one it was written from: the retry is refused again
  # rather than sent as a new file that replaces the owner's newer line.
  project, _mo = _project(client, auth)
  root = _root(db, project)
  claude = _ws(db, project, "claude-renamed-retry")
  newer = "ONE by the owner\ntwo\nthree\nfour\nfive\n"
  assert client.put(f"/api/projects/{project}/file?path=app.py", headers=auth, json={
    "content": newer, "expected_revision": _rev(FILE), "opened_revision": _rev(FILE),
  }).status_code == 200
  _step(claude)  # takes the owner's edit in
  assert client.post(f"/api/projects/{project}/move", headers=auth,
                     json={"from_path": "app.py", "to_path": "main.py"}).status_code == 200
  # Each edit fits alone (37 and 34 bytes); together they do not (47).
  monkeypatch.setattr(project_versions, "MAX_VERSION_BYTES", 43)
  (claude.folder / "app.py").write_text("one\ntwo\nthree\nfour\nFIVE by Claude\n")
  for _ in range(2):
    report = _step(claude)
    assert [o.result for o in report.published] == [pm.REFUSED]
    assert report.kept_newer == []
    assert (root / "main.py").read_text() == newer
    assert (claude.folder / "main.py").exists() and not (claude.folder / "app.py").exists()
  monkeypatch.setattr(project_versions, "MAX_VERSION_BYTES", 64)
  report = _step(claude)
  assert [o.result for o in report.published] == [pm.MERGED]
  assert (root / "main.py").read_text() == "ONE by the owner\ntwo\nthree\nfour\nFIVE by Claude\n"
  assert not (root / "app.py").exists()


def test_the_note_endpoint_answers_only_the_agents_own_chat(client, auth, db):
  """Notes come from the agent's own copy (agent_workspaces.step_note); a chat
  with none has nothing to be told."""
  from app import auth as auth_module
  owner = db.query(models.Owner).first()
  token = auth_module.create_agent_token("codex-chat", owner.username, token_epoch=owner.token_epoch)
  headers = {"Authorization": f"Bearer {token}"}
  assert client.get("/api/project-agent/someone-else/notes?until=0", headers=headers).status_code == 403
  mine = client.get("/api/project-agent/codex-chat/notes?until=0", headers=headers)
  assert mine.status_code == 200 and mine.json() == {"note": None}
  # A plain owner token is not an agent run.
  assert client.get("/api/project-agent/codex-chat/notes?until=0", headers=auth).status_code == 403


def test_the_codex_hook_prints_the_note_as_added_context(monkeypatch):
  import importlib.util
  import io
  import sys
  from pathlib import Path
  script = Path(__file__).resolve().parents[1] / "scripts" / "codex_owner_card_hook.py"
  spec = importlib.util.spec_from_file_location("codex_owner_card_hook_under_test", script)
  module = importlib.util.module_from_spec(spec)
  spec.loader.exec_module(module)
  monkeypatch.setenv("CHAT_ID", "codex-chat")
  monkeypatch.setenv("MOBIUS_PROJECT_COPY", "1")  # set in an editing project room
  calls = []

  def fake_call(method, path, payload=None, *, timeout):
    calls.append((method, path, timeout))
    return {"note": "Others changed n.txt (Mo)."}

  monkeypatch.setattr(module, "_agent_api_call", fake_call)
  monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps({
    "hook_event_name": "PostToolUse", "session_id": "s", "tool_name": "apply_patch", "tool_response": "ok",
  })))
  out = io.StringIO()
  monkeypatch.setattr(sys, "stdout", out)
  module.main()
  printed = json.loads(out.getvalue().strip().splitlines()[-1])
  assert printed == {"hookSpecificOutput": {"hookEventName": "PostToolUse", "additionalContext": "Others changed n.txt (Mo)."}}
  [(method, path, timeout)] = calls
  assert (method, path) == ("GET", f"/api/project-agent/codex-chat/notes?until={module.STEP_UNTIL!r}")
  # The hook waits past the step's end, and Codex waits past the hook's.
  from app import codex_sdk_runner
  codex_waits = int(codex_sdk_runner._codex_owner_card_hook_override().split("timeout=")[1].split("}")[0])
  assert module.STEP_UNTIL < time.monotonic() + timeout < module.STEP_UNTIL + codex_waits - module.STEP_SECS - 1


def test_the_codex_hook_says_when_the_step_was_not_confirmed(monkeypatch, capsys):
  import importlib.util
  import io
  import sys
  script = Path(__file__).resolve().parents[1] / "scripts" / "codex_owner_card_hook.py"
  spec = importlib.util.spec_from_file_location("codex_owner_card_hook_late", script)
  module = importlib.util.module_from_spec(spec)
  spec.loader.exec_module(module)
  monkeypatch.setenv("CHAT_ID", "codex-chat")
  monkeypatch.setenv("MOBIUS_PROJECT_COPY", "1")

  def late(*_args, **_kwargs):
    raise TimeoutError("timed out")

  monkeypatch.setattr(module, "_agent_api_call", late)
  monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps({
    "hook_event_name": "PostToolUse", "session_id": "s", "tool_name": "Bash", "tool_response": "ok",
  })))
  module.main()
  said = json.loads(capsys.readouterr().out)["hookSpecificOutput"]["additionalContext"]
  assert said == module.STEP_UNCONFIRMED


def test_the_codex_hook_asks_nothing_outside_a_project_copy(monkeypatch):
  import importlib.util
  import io
  import sys
  script = Path(__file__).resolve().parents[1] / "scripts" / "codex_owner_card_hook.py"
  spec = importlib.util.spec_from_file_location("codex_owner_card_hook_plain", script)
  module = importlib.util.module_from_spec(spec)
  spec.loader.exec_module(module)
  monkeypatch.setenv("CHAT_ID", "codex-chat")
  monkeypatch.delenv("MOBIUS_PROJECT_COPY", raising=False)
  calls = []
  monkeypatch.setattr(module, "_agent_api_call", lambda *args, **kwargs: calls.append(args))
  monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps({
    "hook_event_name": "PostToolUse", "session_id": "s", "tool_name": "apply_patch", "tool_response": "ok",
  })))
  out = io.StringIO()
  monkeypatch.setattr(sys, "stdout", out)
  module.main()
  assert calls == [] and out.getvalue().strip() == "{}"


# -- the server never follows a link the agent made in its copy ---------------------

def test_taking_in_never_writes_through_a_folder_the_agent_linked_elsewhere(client, auth, db, tmp_path):
  project, mo = _project(client, auth)
  root = _root(db, project)
  ws = _ws(db, project, "agent-link")
  outside = tmp_path / "outside"
  outside.mkdir()
  (ws.folder / "plugins").symlink_to(outside)
  assert client.put(f"/api/projects/{project}/file?path=plugins/evil.py", headers=mo,
                    json={"content": "print('hi')\n", "expected_revision": None}).status_code == 200
  report = _step(ws)
  assert list(outside.iterdir()) == []
  assert report.blocked == ["plugins/evil.py"] and "a link stands where" in report.note()
  assert (root / "plugins" / "evil.py").read_text() == "print('hi')\n"  # the member's file stays


def test_keeping_held_removals_never_writes_through_a_link_the_agent_left_in_their_place(client, auth, db, tmp_path):
  files = {f"f{i}.txt": f"file {i}\n" for i in range(6)}
  project, _mo = _project(client, auth, files=files)
  ws = _ws(db, project, "agent-keep-link")
  target = tmp_path / "precious.txt"
  target.write_text("precious\n")
  for i in range(5):
    (ws.folder / f"f{i}.txt").unlink()
  (ws.folder / "f0.txt").symlink_to(target)
  assert len(_step(ws).held_deletions) == 5
  restored = agent_workspaces.restore_held_deletions(ws, agent_workspaces.held_deletions(ws))
  assert target.read_text() == "precious\n"
  assert sorted(restored) == [f"f{i}.txt" for i in range(5)]
  # The link itself is replaced by the kept file, never written through.
  assert not (ws.folder / "f0.txt").is_symlink() and (ws.folder / "f0.txt").read_text() == "file 0\n"


def test_workspace_file_operations_refuse_links_on_the_way_and_at_the_name(tmp_path):
  folder, outside = tmp_path / "ws", tmp_path / "outside"
  folder.mkdir()
  outside.mkdir()
  (outside / "victim.txt").write_text("victim\n")
  (folder / "dir").symlink_to(outside)
  (folder / "name.txt").symlink_to(outside / "victim.txt")
  for operation in (
    lambda: agent_workspaces.write_file(folder, "dir/victim.txt", b"x"),
    lambda: agent_workspaces.read_file(folder, "dir/victim.txt"),
    lambda: agent_workspaces.read_file(folder, "name.txt"),
    lambda: agent_workspaces.remove_file(folder, "dir/victim.txt"),
    lambda: agent_workspaces.write_file(folder, "../outside/victim.txt", b"x"),
  ):
    with pytest.raises(agent_workspaces.AgentChanged):
      operation()
  (folder / "real.txt").write_text("real\n")
  assert not agent_workspaces.move_file(folder, "real.txt", "name.txt")  # taken: never replaced
  assert agent_workspaces.move_file(folder, "real.txt", "sub/moved.txt")
  with pytest.raises(agent_workspaces.AgentChanged):
    agent_workspaces.move_file(folder, "sub/moved.txt", "dir/moved.txt")
  agent_workspaces.write_file(folder, "name.txt", b"replaced\n")  # the link is replaced, not followed
  assert (outside / "victim.txt").read_text() == "victim\n"
  assert not (folder / "name.txt").is_symlink() and (folder / "name.txt").read_text() == "replaced\n"
  assert sorted(p.name for p in outside.iterdir()) == ["victim.txt"]


# -- a file the scan cannot see is unknown, never removed -----------------------------

def test_a_partial_scan_never_publishes_a_removal_or_removes_from_the_copy(client, auth, db, monkeypatch):
  from app import project_scan
  files = {f"f{i}.txt": f"file {i}\n" for i in range(8)}
  project, mo = _project(client, auth, files=files)
  root = _root(db, project)
  ws = _ws(db, project, "agent-partial")
  monkeypatch.setattr(project_scan, "MAX_TRACKED_FILES", 6)
  (ws.folder / "a_new.txt").write_text("new\n")
  report = _step(ws)
  assert all((root / name).exists() for name in files)
  assert not any(o.result == pm.APPLIED and o.path in files for o in report.published)
  assert report.partial and "more than 6 files" in report.note()
  first, second = _notes(ws, 2)
  assert "more than 6 files" in first and second is None  # said once per run
  # A member's edit on the project side is still not read as the others going away.
  assert client.put(f"/api/projects/{project}/file?path=f0.txt", headers=mo, json={
    "content": "edited\n", "expected_revision": _rev("file 0\n"), "opened_revision": _rev("file 0\n"),
  }).status_code == 200
  _step(ws)
  assert all((ws.folder / name).exists() for name in files)


def test_a_members_assistant_refused_for_room_keeps_its_changes_and_is_told(client, auth, db, monkeypatch):
  from app import project_member_storage
  project, _mo = _project(client, auth)
  root = _root(db, project)
  member = db.query(models.ProjectMember).filter_by(project_id=project).one()
  db.rollback()
  ws = _ws(db, project, "member-agent")
  ws.author_key = f"member:{member.id}"
  monkeypatch.setattr(project_member_storage, "has_room_for", lambda _needed: False)
  (ws.folder / "notes.md").write_text("new\n")
  report = _step(ws)
  assert not (root / "notes.md").exists()
  assert (ws.folder / "notes.md").read_text() == "new\n"
  assert "low on disk space" in report.note() and "stay in your copy" in report.note()
  # Once there is room, the next step publishes them.
  monkeypatch.setattr(project_member_storage, "has_room_for", lambda _needed: True)
  assert _step(ws).no_room is None
  assert (root / "notes.md").read_text() == "new\n"


@pytest.mark.parametrize("way", ["a folder the project has", "folders deleted in Files"])
def test_a_members_assistant_at_the_folder_limit_can_publish_by_doing_what_it_is_told(client, auth, db, monkeypatch, way):
  from app import project_member_storage
  project, mo = _project(client, auth, files={"old/a.txt": "a\n", "keep/b.txt": "b\n"})
  root = _root(db, project)
  member = db.query(models.ProjectMember).filter_by(project_id=project).one()
  db.rollback()
  ws = _ws(db, project, "member-agent")
  ws.author_key = f"member:{member.id}"
  held = sum(len(inside) for _folder, inside, _files in os.walk(root))
  monkeypatch.setattr(project_member_storage, "MEMBER_PROJECT_MAX_FOLDERS", held)
  (ws.folder / "new").mkdir()
  (ws.folder / "new/c.txt").write_text("c\n")
  note = _step(ws).note()
  assert "Put your new files in folders the project already has" in note
  assert "delete folders in the project’s Files" in note and "Remove folders" not in note
  assert not (root / "new").exists()
  if way == "a folder the project has":
    (ws.folder / "new/c.txt").rename(ws.folder / "keep/c.txt")
  else:
    assert client.delete(f"/api/projects/{project}/file?path=old", headers=mo).status_code == 200
  assert _step(ws).no_room is None
  assert (root / ("keep/c.txt" if way == "a folder the project has" else "new/c.txt")).read_text() == "c\n"


def test_a_file_grown_past_the_size_limit_is_neither_published_nor_removed(client, auth, db, monkeypatch):
  from app import project_scan
  project, _mo = _project(client, auth, files={"data.csv": "a,b\n", "app.py": "x\n"})
  root = _root(db, project)
  ws = _ws(db, project, "agent-big")
  monkeypatch.setattr(project_scan, "MAX_FILE_BYTES", 64)
  (ws.folder / "data.csv").write_text("a,b\n" + "1,2\n" * 40)
  report = _step(ws)
  assert (root / "data.csv").read_text() == "a,b\n"
  assert report.too_large == ["data.csv"] and "neither published nor removed" in report.note()
  # The same on the project side: a file grown too large there stays in the copy.
  (root / "app.py").write_text("y\n" * 100)
  _step(ws)
  assert (ws.folder / "app.py").read_text() == "x\n"


# -- removals are counted across steps -------------------------------------------------

def test_removing_a_few_files_at_a_time_still_reaches_the_owners_card(client, auth, db):
  from app import deletion_cards
  files = {f"f{i:02}.txt": f"file {i}\n" for i in range(40)}
  project, _mo = _project(client, auth, files=files)
  root = _root(db, project)
  ws = _ws(db, project, "agent-slow-rm")
  removed = 0
  report = None
  for batch in range(10):
    for i in range(batch * 4, batch * 4 + 4):
      (ws.folder / f"f{i:02}.txt").unlink()
    report = _step(ws)
    if report.held_deletions:
      break
    removed += 4
  assert report.held_deletions and removed < 10 and report.removed_earlier == removed
  assert sum((root / name).exists() for name in files) == 40 - removed
  card = deletion_cards.deletion_card_payload(report.held_deletions, agent_workspaces.removed_earlier(ws))
  assert f"has removed {removed} files" in card["questions"][0]["question"]
  # The owner's OK lets the held ones go and starts the count over.
  agent_workspaces.confirm_deletions(ws, report.held_deletions)
  assert _step(ws).held_deletions == []
  (ws.folder / "f39.txt").unlink()
  assert _step(ws).held_deletions == [] and not (root / "f39.txt").exists()


def test_an_owners_ok_covers_only_the_next_publish(client, auth, db):
  files = {f"f{i}.txt": f"file {i}\n" for i in range(8)}
  project, _mo = _project(client, auth, files=files)
  root = _root(db, project)
  ws = _ws(db, project, "agent-ok-once")
  for i in range(6):
    (ws.folder / f"f{i}.txt").unlink()
  held = _step(ws).held_deletions
  agent_workspaces.confirm_deletions(ws, held)
  for i in range(6):  # the agent brings them back instead
    (ws.folder / f"f{i}.txt").write_text(f"file {i}\n")
  _step(ws)
  for i in range(6):  # and removes them again later: that needs a new OK
    (ws.folder / f"f{i}.txt").unlink()
  assert _step(ws).held_deletions == held
  assert all((root / path).exists() for path in held)


# -- disk ------------------------------------------------------------------------------

def test_a_copy_holds_only_what_publishes(client, auth, db):
  project, _mo = _project(client, auth)
  root = _root(db, project)
  (root / "node_modules" / "pkg").mkdir(parents=True)
  (root / "node_modules" / "pkg" / "index.js").write_text("big\n")
  (root / ".venv" / "lib").mkdir(parents=True)
  (root / ".venv" / "lib" / "site.py").write_text("installed\n")
  (root / "linked.txt").symlink_to(root / "README.md")
  ws = _ws(db, project, "agent-lean")
  assert (ws.folder / "app.py").exists() and (ws.folder / "README.md").exists()
  assert not (ws.folder / "node_modules").exists() and not (ws.folder / ".venv").exists()
  assert not os.path.lexists(ws.folder / "linked.txt")


# Folders a stranger's copy leaves out (Share a copy) are ordinary files to the
# people working on the project: inviting someone must not hide them from agents.
_USER_FOLDERS = {
  "data/survey.csv": "a,b\n1,2\n", "analysis/data/raw.json": "{}\n", "build/main.pdf": "%PDF\n",
  "dist/index.html": "<p>hi</p>\n", "uploads/photo.txt": "photo\n", "storage/notes.txt": "notes\n",
  "chats/log.md": "# Log\n", "results.db": "rows\n", "src/artifacts/chart.svg": "<svg/>\n",
}
_NEVER_SHARED = {
  ".env": "SECRET=1\n", ".env.local": "SECRET=2\n", "deploy/server.pem": "KEY\n", "deploy/id_rsa": "KEY\n",
  ".ssh/config": "Host x\n", ".aws/config": "[default]\n", "cli-auth/token.json": "{}\n",
  ".vault/item": "secret\n", "node_modules/pkg/index.js": "dep\n", "__pycache__/a.pyc": "x\n",
  "artifacts/page/output/index.html": "<p>built by the server</p>\n",
}


def test_a_copy_starts_with_the_projects_data_and_build_folders_but_no_credentials(client, auth, db):
  project, _mo = _project(client, auth)
  root = _root(db, project)
  for path, text in {**_USER_FOLDERS, **_NEVER_SHARED}.items():
    (root / path).parent.mkdir(parents=True, exist_ok=True)
    (root / path).write_text(text)
  ws = _ws(db, project, "agent-folders")
  assert {path: (ws.folder / path).read_text() for path in _USER_FOLDERS} == _USER_FOLDERS
  assert [path for path in _NEVER_SHARED if os.path.lexists(ws.folder / path)] == []


def test_an_agents_work_in_data_and_build_folders_publishes_and_counts_as_unpublished_until_then(client, auth, db):
  project, _mo = _project(client, auth, files={"app.py": "x\n", "data/survey.csv": "a,b\n1,2\n"})
  root = _root(db, project)
  ws = _ws(db, project, "agent-data")
  assert (ws.folder / "data/survey.csv").read_text() == "a,b\n1,2\n"
  (ws.folder / "data/survey.csv").write_text("a,b\n1,2\n3,4\n")
  (ws.folder / "build").mkdir()
  (ws.folder / "build/report.txt").write_text("built\n")
  (ws.folder / ".env").write_text("SECRET=1\n")
  # Until it publishes, the copy holds work the project does not have.
  assert agent_workspaces._holds_unpublished(ws)
  report = _step(ws)
  published = {o.path for o in report.published if o.result == pm.APPLIED}
  assert published == {"data/survey.csv", "build/report.txt"}
  assert (root / "data/survey.csv").read_text() == "a,b\n1,2\n3,4\n"
  assert (root / "build/report.txt").read_text() == "built\n"
  assert not (root / ".env").exists()
  # The credential file stays private to the copy and never pins it.
  assert not agent_workspaces._holds_unpublished(ws)


def _on_disk(*folders):
  """The blocks everything under the folders really takes."""
  return sum(
    os.lstat(path).st_blocks * 512
    for folder in folders if folder.exists() for path in (folder, *folder.rglob("*"))
  )


@pytest.mark.parametrize("kind", ["pictures", "small notes"])
def test_a_run_counts_everything_its_copy_will_write_and_only_then(client, auth, db, kind):
  """The copy, its Git history and the versions of each file the project does
  not keep yet, all in whole disk blocks."""
  from app import project_versions
  project, _mo = _project(client, auth)
  root = _root(db, project)
  for n in range(6 if kind == "pictures" else 300):
    # Written straight into the folder, so no version of them is kept yet.
    file = root / f"part-{n % 7}" / f"{n}.bin"
    file.parent.mkdir(exist_ok=True)
    file.write_bytes(os.urandom(700_000 if kind == "pictures" else 90))
  store = project_versions._project_dir(project)
  chats = [f"agent-{name}-{project[:8]}" for name in ("first", "second")]
  counts = []
  for chat_id in chats:
    _agent_chat(db, project, chat_id, "Agent")
    copy = agent_workspaces.folder_for(chat_id).parent
    before = _on_disk(store)
    counts.append(agent_workspaces.bytes_to_copy(chat_id))
    assert not copy.exists() and _on_disk(store) == before, "asking writes nothing"
    asyncio.run(agent_workspaces.prepare(chat_id))
    written = _on_disk(copy, store) - before
    assert written <= counts[-1] <= written * 1.15 + 100_000
    assert agent_workspaces.bytes_to_copy(chat_id) == 0
  # The first copy kept the versions, so the second needs about half the room.
  assert counts[1] < counts[0] * 0.65


def test_a_copy_cut_short_gives_its_room_back(client, auth, db, monkeypatch):
  import errno
  project, _mo = _project(client, auth, files={"a.md": "a", "b.md": "b"})
  chat_id = f"agent-short-{project[:8]}"
  _agent_chat(db, project, chat_id, "Agent")
  copy2 = shutil.copy2

  def full(source, target, **kwargs):
    if Path(source).name == "b.md":
      raise OSError(errno.ENOSPC, "No space left on device")
    return copy2(source, target, **kwargs)

  with monkeypatch.context() as patched:
    patched.setattr(shutil, "copy2", full)
    with pytest.raises(OSError, match="No space left"):
      asyncio.run(agent_workspaces.prepare(chat_id))
  assert not agent_workspaces.folder_for(chat_id).parent.exists()
  ws = asyncio.run(agent_workspaces.prepare(chat_id))
  assert (ws.folder / "b.md").read_text() == "b"


def _held_copies(monkeypatch, *, first_fails=False):
  """Copies that wait to be let go, so one can be overlapped: (each one's
  folder, the event that lets them go)."""
  import threading
  seed, begun, go = agent_workspaces._seed, [], threading.Event()

  def held(ws):
    begun.append(ws.folder)
    first = len(begun) == 1
    assert go.wait(20)
    seed(ws)
    if first and first_fails:
      raise OSError("the first copy failed")

  monkeypatch.setattr(agent_workspaces, "_seed", held)
  return begun, go


async def _until(condition):
  async with asyncio.timeout(20):
    while not condition():
      await asyncio.sleep(0.01)


@pytest.mark.parametrize("first_fails", [False, True])
def test_a_message_sent_after_stop_waits_for_the_copy_still_being_made(client, auth, db, monkeypatch, first_fails):
  """Stop frees the chat but not the copy: a second copy in the same folder
  deleted files the first was still writing."""
  project, _mo = _project(client, auth)
  chat_id = f"agent-resend-{first_fails}-{project[:8]}"
  _agent_chat(db, project, chat_id, "Agent")
  begun, go = _held_copies(monkeypatch, first_fails=first_fails)

  async def overlap():
    stopped = asyncio.create_task(agent_workspaces.prepare(chat_id))
    await _until(lambda: begun)
    stopped.cancel()  # however the first run ends, its copy runs on
    resent = asyncio.create_task(agent_workspaces.prepare(chat_id))
    await asyncio.sleep(0.1)
    assert len(begun) == 1 and not resent.done()
    go.set()
    return await resent

  ws = asyncio.run(overlap())
  assert len(begun) == (2 if first_fails else 1)
  assert (ws.folder / "README.md").read_text() == "# Team\n"
  assert not agent_workspaces._needs_seeding(ws) and not agent_workspaces._copying


@pytest.mark.parametrize("first_fails", [False, True])
def test_a_message_sent_after_stop_needs_room_for_one_copy(client, auth, db, monkeypatch, first_fails):
  """There is room for one copy, not for two. The stopped run already
  reserved the one being made; if it fails, the new message reserves its own."""
  from app import chat as chat_mod
  from app.resource_pressure import MIB
  project, _mo = _project(client, auth)
  chat_id = f"agent-room-{first_fails}-{project[:8]}"
  _agent_chat(db, project, chat_id, "Agent")
  stopped, resent = f"stopped-{chat_id}", f"resent-{chat_id}"
  db.add_all([
    models.ChatRun(id=stopped, chat_id=chat_id, status="stopped", provider="claude"),
    models.ChatRun(id=resent, chat_id=chat_id, status="running", provider="claude"),
  ])
  db.commit()
  _measured_free(monkeypatch, 742)
  monkeypatch.setattr(agent_workspaces, "bytes_to_copy", lambda chat_id: (
    250 * MIB if agent_workspaces._needs_seeding(agent_workspaces._workspace_for(chat_id)) else 0))
  begun, go = _held_copies(monkeypatch, first_fails=first_fails)
  started = []

  async def provider(*_args, run_token, **_kwargs):
    started.append(run_token)
    return chat_mod.chat_queue.TerminalDisposition.EMPTY_TERMINAL_CLEARED

  monkeypatch.setattr(chat_mod, "_run_chat_impl", provider)

  async def overlap():
    first = asyncio.create_task(chat_mod.run_chat([], chat_id=chat_id, run_token=stopped))
    await _until(lambda: begun)
    second = asyncio.create_task(chat_mod.run_chat([], chat_id=chat_id, run_token=resent))
    await asyncio.sleep(0.2)
    assert not second.done()
    go.set()
    await asyncio.gather(first, second)

  asyncio.run(overlap())
  db.expire_all()
  assert resent in started and db.get(models.ChatRun, resent).park_reason is None
  assert len(begun) == (2 if first_fails else 1)


def test_a_stopped_runs_last_publish_keeps_what_the_next_run_took_in(client, auth, db, monkeypatch):
  """Both work in one copy. A teammate's new file, taken in between the
  stopped run's scan and its look at the bases, was published as removed."""
  import threading
  project, _mo = _project(client, auth)
  root = _root(db, project)
  stopped = _ws(db, project, "agent-last-publish")
  resent = asyncio.run(agent_workspaces.prepare(stopped.chat_id))
  read_bases, scanned, go = agent_workspaces._read_bases, threading.Event(), threading.Event()

  def paused(ws):
    if ws is stopped and not scanned.is_set():
      scanned.set()
      assert go.wait(20)
    return read_bases(ws)

  monkeypatch.setattr(agent_workspaces, "_read_bases", paused)

  async def overlap():
    last = asyncio.create_task(agent_workspaces.step(stopped, take_in=False))
    await _until(scanned.is_set)
    pm.apply_changes(
      project_id=project, root=root, actor_key="member:mo", display_name="Mo",
      changes=[pm.Change("plan.md", b"Mo's plan\n", None)],
    )
    first = asyncio.create_task(agent_workspaces.step(resent))
    await asyncio.wait([first], timeout=1)
    go.set()
    await asyncio.gather(last, first)

  asyncio.run(overlap())
  assert (root / "plan.md").read_text() == "Mo's plan\n" == (resent.folder / "plan.md").read_text()


def test_a_stopped_run_that_ends_late_leaves_the_next_run_its_copy(client, auth, db, monkeypatch):
  """The next run's changes keep publishing between tool calls, no build
  starts on them half done, and nothing calls its copy finished while it works."""
  from app import project_autobuild
  monkeypatch.setattr(project_autobuild, "ENABLED", True)
  project, _mo = _project(client, auth)
  chat_id = f"agent-late-{project[:8]}"
  _agent_chat(db, project, chat_id, "Agent")

  async def overlap():
    stopped, resent = agent_workspaces.session(chat_id), agent_workspaces.session(chat_id)
    await stopped.__aenter__()
    ws = await resent.__aenter__()
    (ws.folder / "app.py").write_text("half done\n")
    await agent_workspaces.step(ws, take_in=False)
    await stopped.__aexit__(None, None, None)
    assert agent_workspaces.active(chat_id) is ws and project_autobuild._holds[project]
    assert not agent_workspaces._clean_marker(ws).exists()
    await resent.__aexit__(None, None, None)
    assert agent_workspaces.active(chat_id) is None and project not in project_autobuild._holds
    assert agent_workspaces._clean_marker(ws).exists()

  try:
    asyncio.run(overlap())
  finally:
    project_autobuild.reset_for_tests()


def test_a_chat_outside_shared_projects_has_no_copy_to_make(client, auth, db):
  project, _none = _project(client, auth, shared=False)
  chat_id = f"agent-solo-{project[:8]}"
  _agent_chat(db, project, chat_id, "Agent")
  assert agent_workspaces.bytes_to_copy(chat_id) == 0
  assert agent_workspaces.bytes_to_copy("no-such-chat") == 0


def _measured_free(monkeypatch, free_mib):
  """What admission measures: an 8960 MiB volume with ``free_mib`` free."""
  from app import agent_admission
  from app.resource_pressure import MIB, assess_resource_pressure
  facts = {"disk": {"available": True, "total_bytes": 8960 * MIB, "free_bytes": free_mib * MIB}}
  monkeypatch.setattr(agent_admission, "resource_status", lambda _dir: {
    "facts": facts, "pressure": assess_resource_pressure(facts),
  })


def _shared_run(db, monkeypatch, project, name, *, copy_mib=None, continued=False):
  """Run one real turn up to its provider: (the run's row, whether it started)."""
  from app import chat as chat_mod
  from app.resource_pressure import MIB
  chat_id = f"{name}-{project[:8]}"
  _agent_chat(db, project, chat_id, "Agent")
  db.add(models.ChatRun(
    id=f"run-{chat_id}", chat_id=chat_id, status="running", provider="claude",
    continuation_json={"reason": "manual", "allow_low_storage": True} if continued else None,
  ))
  db.commit()
  started = []

  async def provider(*_args, **_kwargs):
    started.append(agent_workspaces.folder_for(chat_id).exists())
    return chat_mod.chat_queue.TerminalDisposition.EMPTY_TERMINAL_CLEARED

  monkeypatch.setattr(chat_mod, "_run_chat_impl", provider)
  if copy_mib is not None:
    monkeypatch.setattr(agent_workspaces, "bytes_to_copy", lambda _chat_id: copy_mib * MIB)
  asyncio.run(chat_mod.run_chat([], chat_id=chat_id, run_token=f"run-{chat_id}"))
  db.expire_all()
  return db.get(models.ChatRun, f"run-{chat_id}"), started == [True]


def test_a_shared_projects_chat_starts_while_ordinary_chats_do(client, auth, db, monkeypatch):
  project, _mo = _project(client, auth)
  _measured_free(monkeypatch, 742)
  run, started = _shared_run(db, monkeypatch, project, "agent-between-lines")
  assert started and run.park_reason is None


@pytest.mark.parametrize("continued", [False, True])
def test_a_copy_too_large_for_the_disk_waits_until_the_owner_continues(client, auth, db, monkeypatch, continued):
  project, _mo = _project(client, auth)
  _measured_free(monkeypatch, 742)
  run, started = _shared_run(db, monkeypatch, project, "agent-large", copy_mib=300, continued=continued)
  assert started is continued
  assert run.park_reason == (None if continued else "storage")
  assert agent_workspaces.folder_for(run.chat_id).exists() is continued


@pytest.mark.parametrize("copy_mib, offered", [(100, True), (350, False)])
def test_a_waiting_card_offers_continue_anyway_only_when_it_could_help(client, auth, db, monkeypatch, copy_mib, offered):
  """With 400 MiB free, below the ordinary line: a copy too large even for
  Continue anyway is named at once, and its card leaves the button off."""
  from app import transcript_rows
  project, _mo = _project(client, auth)
  _measured_free(monkeypatch, 400)
  run, started = _shared_run(db, monkeypatch, project, f"agent-card-{copy_mib}", copy_mib=copy_mib)
  assert not started
  [note] = [
    block for row in transcript_rows.history(db.get(models.Chat, run.chat_id))
    for block in row.get("blocks") or [] if block["type"] == "error"
  ]
  assert f"own copy of the shared project needs about {copy_mib} MiB" in note["message"]
  assert note["pause"].get("can_continue", True) is offered


def _waiting_card(db, chat_id):
  from app import transcript_rows
  db.expire_all()
  [note] = [
    block for row in transcript_rows.history(db.get(models.Chat, chat_id))
    for block in row.get("blocks") or [] if block["type"] == "error"
  ]
  return note


def test_a_waiting_card_offers_continue_anyway_once_it_would_work(client, auth, db, monkeypatch):
  """The owner frees some room: not enough for the turn to start by itself,
  but enough for Continue anyway. The one saved card follows, both ways."""
  from datetime import datetime
  from app import chat as chat_mod, chat_waits
  project, _mo = _project(client, auth)
  _measured_free(monkeypatch, 400)
  run, started = _shared_run(db, monkeypatch, project, "agent-freed", copy_mib=350)
  chat_id, run_id = run.chat_id, run.id
  before = _waiting_card(db, chat_id)
  assert not started and before["pause"]["can_continue"] is False
  told = []
  monkeypatch.setattr(chat_waits, "_broadcast_changed", told.append)

  def checked_again(free_mib):
    _measured_free(monkeypatch, free_mib)
    db.get(models.ChatRun, run_id).parked_until = datetime(2026, 1, 1)
    db.commit()
    assert list(asyncio.run(chat_mod.sweep_reset_parks(db)).resolved) == []
    return _waiting_card(db, chat_id)

  assert checked_again(405) == before and told == []  # the same answer: nothing saved
  freed = checked_again(500)
  assert "can_continue" not in freed["pause"] and freed["pause"]["parked_at"] == before["pause"]["parked_at"]
  assert "500 MiB" in freed["message"] and freed["message"].endswith("Your message is saved.")
  assert told == [chat_id]
  # What a guest asks their own agent below the card does not freeze it.
  from app import transcript_rows
  transcript_rows.append(db, db.get(models.Chat, chat_id), {
    "role": "user", "kind": "guest_ask", "content": "Is Saturday free?", "cid": "guest-ask", "ts": 1,
  })
  db.commit()
  assert checked_again(400) == before


def test_idle_copies_are_reclaimed_and_one_in_use_never_is(client, auth, db):
  project, _mo = _project(client, auth)
  idle, busy = _ws(db, project, "agent-idle"), _ws(db, project, "agent-busy")
  past = time.time() - 3600
  for ws in (idle, busy):
    # Their last runs ended with everything published, judged under this rule.
    (ws.meta / "clean").write_text(str(agent_workspaces.SHARING_RULE))
    os.utime(ws.meta / "workspace.json", (past, past))
  agent_workspaces._in_use[busy.chat_id] = 1
  try:
    freed = asyncio.run(agent_workspaces.reclaim_idle(60))
  finally:
    agent_workspaces._in_use.pop(busy.chat_id, None)
  assert freed > 0 and not idle.folder.exists() and busy.folder.exists()
  assert [p.name for p in agent_workspaces.workspaces_root().iterdir() if p.name.startswith(".")] == []
  again = asyncio.run(agent_workspaces.prepare(idle.chat_id))  # the next run starts afresh
  assert (again.folder / "app.py").exists()


def test_a_copy_holding_unpublished_work_is_never_reclaimed(client, auth, db, monkeypatch):
  from app import project_scan
  project, _mo = _project(client, auth, files={"app.py": "x\n", "README.md": "# Team\n"})
  chat_id = f"agent-dirty-{project[:8]}"
  _agent_chat(db, project, chat_id, "Agent")
  monkeypatch.setattr(project_scan, "MAX_FILE_BYTES", 64)

  async def run():
    async with agent_workspaces.session(chat_id) as ws:
      (ws.folder / "app.py").write_text("y\n" * 100)  # too large to publish
    return ws

  ws = asyncio.run(run())
  assert not (ws.meta / "clean").exists()
  past = time.time() - 3600
  os.utime(ws.meta / "workspace.json", (past, past))
  asyncio.run(agent_workspaces.reclaim_idle(60))
  assert (ws.folder / "app.py").read_text() == "y\n" * 100


def test_a_large_project_file_the_agent_never_touched_does_not_pin_its_copy(client, auth, db, monkeypatch):
  # Data files over the size limit are copied so the agent can read them, but
  # one it left as copied holds nothing the project lacks.
  from app import project_scan
  project, _mo = _project(client, auth, files={"app.py": "x\n", "data/big.csv": "a,b\n" + "1,2\n" * 40})
  chat_id = f"agent-bigdata-{project[:8]}"
  _agent_chat(db, project, chat_id, "Agent")
  monkeypatch.setattr(project_scan, "MAX_FILE_BYTES", 64)

  async def run():
    async with agent_workspaces.session(chat_id) as ws:
      assert (ws.folder / "data/big.csv").read_text().startswith("a,b\n")
      (ws.folder / "app.py").write_text("edited\n")
    return ws

  ws = asyncio.run(run())
  assert (ws.meta / "clean").exists() and not agent_workspaces._holds_unpublished(ws)
  # Once the agent changes it, the copy holds work that cannot publish.
  (ws.folder / "data/big.csv").write_text("a,b\n" + "3,4\n" * 40)
  assert agent_workspaces._holds_unpublished(ws)


def test_a_large_file_changed_without_a_new_size_or_time_still_pins_its_copy(client, auth, db, monkeypatch):
  # Neither a mode change nor a same-length rewrite that keeps the old time
  # shows in size and modification time; the file's change time shows both.
  from app import project_scan
  big = "a,b\n" + "1,2\n" * 40
  project, _mo = _project(client, auth, files={"app.py": "x\n", "data/big.csv": big})
  monkeypatch.setattr(project_scan, "MAX_FILE_BYTES", 64)
  ws = _ws(db, project, "agent-bigmeta")
  copy = ws.folder / "data/big.csv"
  assert not agent_workspaces._holds_unpublished(ws)
  copy.chmod(0o755)
  assert agent_workspaces._holds_unpublished(ws)
  copy.chmod(0o644)
  assert agent_workspaces._holds_unpublished(ws)  # back to the same mode, still not provably untouched
  ws = _ws(db, project, "agent-bigsame")
  copy = ws.folder / "data/big.csv"
  before = copy.stat()
  copy.write_text("a,b\n" + "9,9\n" * 40)
  os.utime(copy, ns=(before.st_atime_ns, before.st_mtime_ns))
  assert (copy.stat().st_size, copy.stat().st_mtime_ns) == (before.st_size, before.st_mtime_ns)
  assert agent_workspaces._holds_unpublished(ws)


def test_an_agent_filtering_a_large_csv_in_place_replaces_it_and_keeps_the_original(client, auth, db, monkeypatch):
  # A file too large for a version is kept whole before the agent's smaller
  # version replaces it; with no room for that backup, nothing is replaced
  # and the agent's version waits in its copy.
  from app import project_scan, resource_pressure
  big = "a,b\n" + "1,2\n" * 40
  project, _mo = _project(client, auth, files={"app.py": "x\n", "data/big.csv": big})
  root = _root(db, project)
  monkeypatch.setattr(project_scan, "MAX_FILE_BYTES", 64)
  monkeypatch.setattr(project_versions, "MAX_VERSION_BYTES", 64)
  ws = _ws(db, project, "agent-filter")
  (ws.folder / "data/big.csv").write_text("a,b\n1,2\n")

  real_status, real_link = resource_pressure.disk_status, os.link

  def other_volume(*_args, **_kwargs):
    raise OSError(18, "Invalid cross-device link")

  monkeypatch.setattr(os, "link", other_volume)
  monkeypatch.setattr(resource_pressure, "disk_status", lambda _data_dir: {
    "facts": {"free_bytes": 10}, "pressure": {"state": "constrained", "constrained_below_bytes": 100},
  })
  report = _step(ws)
  assert [(o.path, o.result) for o in report.published] == [("data/big.csv", pm.NO_ROOM)]
  assert "data/big.csv" in report.note() and "more free space" in report.note()
  assert (root / "data/big.csv").read_text() == big
  assert (ws.folder / "data/big.csv").read_text() == "a,b\n1,2\n"
  assert agent_workspaces._holds_unpublished(ws)

  # Room again: the file is linked into the store, then replaced.
  monkeypatch.setattr(resource_pressure, "disk_status", real_status)
  monkeypatch.setattr(os, "link", real_link)
  report = _step(ws)
  assert [(o.path, o.result) for o in report.published] == [("data/big.csv", pm.APPLIED)]
  assert (root / "data/big.csv").read_text() == "a,b\n1,2\n"
  row = db.query(models.ProjectChange).filter_by(project_id=ws.project_id, path="data/big.csv").order_by(
    models.ProjectChange.id.desc()).first()
  db.rollback()
  original = project_versions.original_for(ws.project_id, txn_id=row.txn_id, path=row.path,
                                          revision=row.base_revision)
  assert original is not None and original.read_text() == big
  project_versions.restore_original(ws.project_id, original, root / "data/big.csv")
  assert (root / "data/big.csv").read_text() == big


def test_a_file_where_the_project_has_a_folder_is_reported_and_the_rest_still_publishes(client, auth, db):
  project, _mo = _project(client, auth)
  root = _root(db, project)
  ws = _ws(db, project, "agent-shape")
  (root / "build/out").mkdir(parents=True)
  (root / "build/out/page.html").write_text("<p>theirs</p>\n")
  (root / "notes.txt").write_text("theirs\n")
  (ws.folder / "build").mkdir()
  (ws.folder / "build/out").write_text("mine\n")
  (ws.folder / "notes.txt/a.md").parent.mkdir()
  (ws.folder / "notes.txt/a.md").write_text("mine\n")
  (ws.folder / "app.py").write_text("edited\n")
  for _ in range(2):  # every later step goes on too: the conflict never blocks a turn
    report = _step(ws)
    results = {o.path: o.result for o in report.published}
    assert results["build/out"] == pm.BLOCKED and results["notes.txt/a.md"] == pm.BLOCKED
    assert "a folder where the file goes" in report.note()
  assert (root / "app.py").read_text() == "edited\n"
  assert (root / "build/out/page.html").read_text() == "<p>theirs</p>\n"
  assert (root / "notes.txt").read_text() == "theirs\n"
  assert (ws.folder / "build/out").read_text() == "mine\n"


def _made_under_the_earlier_rule(ws) -> None:
  (ws.meta / "workspace.json").write_text(json.dumps({"project_id": ws.project_id}))


def test_a_copy_from_before_data_folders_were_shared_keeps_their_files_private_until_changed(client, auth, db):
  # Its data and build files were private to the chat: the upgrade must not
  # publish them, least of all over a different file of the project's.
  project, _mo = _project(client, auth, files={"app.py": "x\n", "data/same.csv": "1\n"})
  root = _root(db, project)
  ws = _ws(db, project, "agent-legacy")
  (ws.folder / "data/mine.csv").write_text("private\n")
  (ws.folder / "build").mkdir()
  (ws.folder / "build/out.txt").write_text("mine\n")
  (root / "build").mkdir()
  (root / "build/out.txt").write_text("theirs\n")
  (ws.folder / "notes.md").write_text("shared before too\n")  # the earlier rule published this
  _made_under_the_earlier_rule(ws)
  ws = asyncio.run(agent_workspaces.prepare(ws.chat_id))
  report = _step(ws)
  assert json.loads((ws.meta / "workspace.json").read_text())["sharing_rule"] == agent_workspaces.SHARING_RULE
  assert {o.path for o in report.published} == {"notes.md"}
  assert not (root / "data/mine.csv").exists() and (root / "build/out.txt").read_text() == "theirs\n"
  assert (ws.folder / "build/out.txt").read_text() == "mine\n"  # the project's is not taken over it
  assert report.kept_private == ["build/out.txt", "data/mine.csv"] and report.shadowing == ["build/out.txt"]
  assert "Kept in your copy only" in report.note() and "different file of its own" in report.note()
  assert agent_workspaces._holds_unpublished(ws)
  # A new change publishes one; removing the other lets it go.
  (ws.folder / "data/mine.csv").write_text("private, now shared\n")
  (ws.folder / "build/out.txt").unlink()
  report = _step(ws)
  assert {o.path for o in report.published} == {"data/mine.csv"} and report.kept_private == []
  assert (root / "data/mine.csv").read_text() == "private, now shared\n"
  assert (root / "build/out.txt").read_text() == "theirs\n"


def test_an_idle_copy_judged_clean_under_the_earlier_sharing_rule_is_not_reclaimed(client, auth, db):
  # Its last run counted its private data files as nothing to publish.
  project, _mo = _project(client, auth)
  ws = _ws(db, project, "agent-oldclean")
  (ws.folder / "data").mkdir()
  (ws.folder / "data/only-here.csv").write_text("work\n")
  _made_under_the_earlier_rule(ws)
  (ws.meta / "clean").touch()  # as the earlier rule's run left it
  past = time.time() - 3600
  os.utime(ws.meta / "workspace.json", (past, past))
  asyncio.run(agent_workspaces.reclaim_idle(60))
  assert (ws.folder / "data/only-here.csv").read_text() == "work\n"


def test_a_large_project_file_a_copy_lacks_is_reported_rather_than_silently_missing(client, auth, db, monkeypatch):
  from app import project_scan
  project, _mo = _project(client, auth)
  root = _root(db, project)
  ws = _ws(db, project, "agent-bignew")
  monkeypatch.setattr(project_scan, "MAX_FILE_BYTES", 64)
  (root / "data").mkdir()
  (root / "data/new.csv").write_text("a,b\n" + "1,2\n" * 40)
  report = _step(ws)
  assert report.large_behind == ["data/new.csv"]
  assert "not brought into your copy" in report.note()


def test_a_large_project_file_replaced_with_the_same_size_and_time_is_reported_as_possibly_stale(
  client, auth, db, monkeypatch,
):
  from app import project_scan
  big = "a,b\n" + "1,2\n" * 40
  project, _mo = _project(client, auth, files={"app.py": "x\n", "data/big.csv": big})
  root = _root(db, project)
  monkeypatch.setattr(project_scan, "MAX_FILE_BYTES", 64)
  ws = _ws(db, project, "agent-bigstale")
  assert _step(ws).large_behind == []  # copied and untouched on both sides: current
  before = (root / "data/big.csv").stat()
  (root / "data/big.csv").write_text("a,b\n" + "7,7\n" * 40)
  os.utime(root / "data/big.csv", ns=(before.st_atime_ns, before.st_mtime_ns))
  report = _step(ws)
  assert report.large_behind == ["data/big.csv"]
  assert (ws.folder / "data/big.csv").read_text() == big


def test_a_large_file_the_project_shrinks_below_the_limit_never_replaces_the_copys_version(
  client, auth, db, monkeypatch,
):
  # Whether or not the agent touched its larger version, the smaller one is
  # not written over it: the agent is told, and a new chat starts with it.
  from app import project_scan
  big = "a,b\n" + "1,2\n" * 40
  project, _mo = _project(client, auth, files={"app.py": "x\n", "data/read.csv": big, "data/mine.csv": big})
  root = _root(db, project)
  monkeypatch.setattr(project_scan, "MAX_FILE_BYTES", 64)
  ws = _ws(db, project, "agent-bigshrink")
  (ws.folder / "data/mine.csv").write_text(big + "9,9\n")
  (root / "data/read.csv").write_text("a,b\n1,2\n")
  (root / "data/mine.csv").write_text("a,b\n3,4\n")
  report = _step(ws)
  assert report.incoming == [] and report.large_behind == ["data/mine.csv", "data/read.csv"]
  assert "new chat" in report.note()
  assert (ws.folder / "data/read.csv").read_text() == big
  assert (ws.folder / "data/mine.csv").read_text() == big + "9,9\n"
  assert (root / "data/read.csv").read_text() == "a,b\n1,2\n"
  assert (root / "data/mine.csv").read_text() == "a,b\n3,4\n"


def test_an_edit_landing_during_a_step_on_a_large_file_the_project_shrank_is_kept(
  client, auth, db, monkeypatch,
):
  # A running tool can finish its write after any check that the copy's
  # large version is untouched, just before the step would write over it.
  from app import project_scan
  big = "a,b\n" + "1,2\n" * 40
  project, _mo = _project(client, auth, files={"app.py": "x\n", "data/big.csv": big})
  root = _root(db, project)
  monkeypatch.setattr(project_scan, "MAX_FILE_BYTES", 64)
  ws = _ws(db, project, "agent-bigshrink-race")
  (root / "data/big.csv").write_text("a,b\n1,2\n")
  real_write = agent_workspaces.write_file

  def edited_just_before(folder, path, content, **kwargs):
    if path == "data/big.csv":
      (folder / path).write_text(big + "9,9\n")
    return real_write(folder, path, content, **kwargs)

  monkeypatch.setattr(agent_workspaces, "write_file", edited_just_before)
  report = _step(ws)
  assert report.large_behind == ["data/big.csv"] and "data/big.csv" not in report.incoming
  assert (ws.folder / "data/big.csv").read_text() != "a,b\n1,2\n"
  assert (root / "data/big.csv").read_text() == "a,b\n1,2\n"


def test_a_rename_onto_a_folder_in_the_project_is_reported_and_keeps_its_old_name(client, auth, db):
  project, _mo = _project(client, auth, files={"app.py": "x\n", "notes.md": "one\ntwo\nthree\n"})
  root = _root(db, project)
  ws = _ws(db, project, "agent-moveblocked")
  (root / "docs").mkdir()
  (root / "docs/index.md").write_text("theirs\n")
  (ws.folder / "notes.md").rename(ws.folder / "docs")
  (ws.folder / "app.py").write_text("edited\n")
  report = _step(ws, take_in=False)
  results = {o.path: o.result for o in report.published}
  assert results == {"docs": pm.BLOCKED, "app.py": pm.APPLIED}
  assert (root / "notes.md").read_text() == "one\ntwo\nthree\n"
  assert (root / "docs/index.md").read_text() == "theirs\n" and (root / "app.py").read_text() == "edited\n"


def _reused_name_batch(client, auth, db, chat_id, *, replace_old_name=False, extra=None):
  # The owner moved a.txt to b.txt and edited it (and maybe made a new
  # a.txt); the agent, on its older copy, moves a.txt to c.txt (which
  # follows the owner's move, so it would move b.txt), makes its own b.txt,
  # and moves d.txt to e.txt.
  project, _mo = _project(client, auth, files={"a.txt": "one\ntwo\nthree\n", "d.txt": "dee\n", **(extra or {})})
  root = _root(db, project)
  ws = _ws(db, project, chat_id)
  assert client.post(f"/api/projects/{project}/move", headers=auth,
                     json={"from_path": "a.txt", "to_path": "b.txt"}).status_code == 200
  assert client.put(f"/api/projects/{project}/file?path=b.txt", headers=auth, json={
    "content": "one\ntwo\nthree\nowner\n", "expected_revision": _rev("one\ntwo\nthree\n"),
  }).status_code == 200
  if replace_old_name:
    assert client.put(f"/api/projects/{project}/file?path=a.txt", headers=auth, json={
      "content": "the owner's new a\n", "expected_revision": None,
    }).status_code == 200
  (ws.folder / "a.txt").rename(ws.folder / "c.txt")
  (ws.folder / "d.txt").rename(ws.folder / "e.txt")
  (ws.folder / "b.txt").write_text("agent's own\n")
  return project, root, ws


def _assert_reused_batch_publishes_whole(db, project, root, ws, before):
  # Moving its own b.txt out of the way frees the name: the whole batch
  # publishes, a.txt's rename still following the owner's move with the
  # owner's edit, and both renames recorded as moves.
  (ws.folder / "b.txt").rename(ws.folder / "f.txt")
  report = _step(ws)
  assert report.reused == [] and report.published
  assert (root / "c.txt").read_text() == "one\ntwo\nthree\nowner\n"
  assert (root / "f.txt").read_text() == "agent's own\n"
  assert (root / "e.txt").read_text() == "dee\n"
  assert not any((root / name).exists() for name in ("b.txt", "d.txt"))
  moves = [(r.prior_path, r.path) for r in _rows(db, project)[before:] if r.kind == "path_moved"]
  assert sorted(moves) == [("b.txt", "c.txt"), ("d.txt", "e.txt")]
  assert (ws.folder / "c.txt").read_text() == "one\ntwo\nthree\nowner\n"


def test_a_batch_whose_followed_move_reuses_a_name_waits_instead_of_splitting_its_moves(client, auth, db):
  # Splitting the moves into removals and additions would land the agent's
  # stale c.txt and its b.txt over the owner's edit: the batch waits, and
  # taking in never forgets a.txt's rename while it waits.
  project, root, ws = _reused_name_batch(client, auth, db, "agent-reused-name")
  before = len(_rows(db, project))
  report = _step(ws, take_in=False)
  assert report.published == [] and report.reused == ["b.txt"]
  assert "b.txt" in report.note() and 'Rename your own "b.txt"' in report.note()
  assert len(_rows(db, project)) == before
  assert (root / "b.txt").read_text() == "one\ntwo\nthree\nowner\n"
  assert (root / "d.txt").read_text() == "dee\n"
  assert not any((root / name).exists() for name in ("a.txt", "c.txt", "e.txt"))
  for _ in range(3):
    report = _step(ws)
    assert report.published == [] and report.reused == ["b.txt"]
    assert len(_rows(db, project)) == before
    assert (root / "b.txt").read_text() == "one\ntwo\nthree\nowner\n"
  _assert_reused_batch_publishes_whole(db, project, root, ws, before)


def test_a_reused_name_batch_keeps_a_new_file_at_the_old_name(client, auth, db):
  # The owner also made a new a.txt: once the agent's b.txt moves aside,
  # the rename still follows the owner's move, and the new a.txt stays.
  project, root, ws = _reused_name_batch(client, auth, db, "agent-reused-old-name", replace_old_name=True)
  before = len(_rows(db, project))
  for _ in range(2):
    report = _step(ws)
    assert report.published == [] and report.reused == ["b.txt"]
    assert 'Rename your own "b.txt"' in report.note() and "once the project's change" not in report.note()
  assert len(_rows(db, project)) == before
  _assert_reused_batch_publishes_whole(db, project, root, ws, before)
  assert (root / "a.txt").read_text() == "the owner's new a\n"
  assert (ws.folder / "a.txt").read_text() == "the owner's new a\n"


def test_a_rename_split_off_before_a_reused_name_batch_waits_is_still_a_rename_later(client, auth, db):
  """s.txt's new name is taken, so its rename is split off; then the batch
  waits on a reused name with nothing landed. When the owner removes s.txt
  right after that, before the copy takes in, the agent's t.txt must still
  wait as a rename, never replace the owner's as a new file."""
  project, root, ws = _reused_name_batch(client, auth, db, "agent-reused-split", extra={"s.txt": "ess\n"})
  (ws.folder / "s.txt").rename(ws.folder / "t.txt")
  _owner(db, project, pm.Change("t.txt", b"theirs\n", None))
  assert _step(ws, take_in=False).reused == ["b.txt"]
  _owner(db, project, pm.Change("s.txt", None, _rev("ess\n")))
  agent_workspaces._take_in(ws)
  (ws.folder / "b.txt").rename(ws.folder / "f.txt")
  report = _step(ws)
  assert report.published == [] and report.held_moves == ["t.txt"]
  assert (root / "t.txt").read_text() == "theirs\n"
  (ws.folder / "t.txt").rename(ws.folder / "u.txt")
  report = _step(ws)
  assert report.held_moves == [] and report.reused == []
  assert (root / "t.txt").read_text() == "theirs\n" and (root / "u.txt").read_text() == "ess\n"
  assert (root / "c.txt").read_text() == "one\ntwo\nthree\nowner\n"
  assert _clashes(db, project) == []


def test_a_rename_onto_a_name_taken_meanwhile_still_lands_as_a_removal_and_a_new_file(client, auth, db):
  # The taken-name retry stays: only that rename is split, the others move.
  project, _mo = _project(client, auth, files={"a.txt": "one\n", "d.txt": "dee\n"})
  root = _root(db, project)
  ws = _ws(db, project, "agent-taken-name")
  (root / "b.txt").write_text("theirs\n")
  (ws.folder / "a.txt").rename(ws.folder / "b.txt")
  (ws.folder / "d.txt").rename(ws.folder / "e.txt")
  report = _step(ws, take_in=False)
  assert report.reused == [] and {o.path for o in report.published} >= {"a.txt", "b.txt", "e.txt"}
  assert not (root / "a.txt").exists() and not (root / "d.txt").exists()
  assert (root / "e.txt").read_text() == "dee\n" and (root / "b.txt").exists()
  assert [(r.kind, r.prior_path) for r in _rows(db, project) if r.path == "e.txt"] == [("path_moved", "d.txt")]


@pytest.mark.parametrize("old, new", [("app.py", "main.py"), ("zeta.py", "main.py")])
@pytest.mark.parametrize("take_in", [True, False])
def test_a_removal_that_follows_a_rename_onto_a_file_of_the_agents_own_publishes_in_either_order(
    client, auth, db, old, new, take_in):
  project, mo = _project(client, auth, files={old: FILE, "README.md": "# Team\n"})
  agent = _ws(db, project, "agent-replaces")
  assert client.post(f"/api/projects/{project}/move", headers=mo, json={
    "from_path": old, "to_path": new}).status_code == 200
  (agent.folder / old).unlink()
  (agent.folder / new).write_text("something else entirely\n")
  (agent.folder / "other.md").write_text("beside it\n")
  _step(agent, take_in=take_in)
  root = _root(db, project)
  assert not (root / old).exists()
  assert (root / new).read_text() == "something else entirely\n"
  assert (root / "other.md").read_text() == "beside it\n"
  _step(agent, take_in=take_in)
  (agent.folder / new).write_text("something else again\n")
  _step(agent, take_in=take_in)
  assert (root / new).read_text() == (agent.folder / new).read_text() == "something else again\n"


def _lose_version(project, text):
  project_versions._blob_path(project, _rev(text)).unlink()


def test_a_change_whose_base_is_gone_holds_back_only_its_own_file(client, auth, db):
  project, mo = _project(client, auth)
  agent = _ws(db, project, "agent-lost-base")
  root = _root(db, project)
  theirs = FILE.replace("five", "five by Mo")
  assert client.put(f"/api/projects/{project}/file?path=app.py", headers=mo, json={
    "content": theirs, "expected_revision": _rev(FILE), "opened_revision": _rev(FILE),
  }).status_code == 200
  assert client.put(f"/api/projects/{project}/file?path=README.md", headers=mo, json={
    "content": "# Team, by Mo\n", "expected_revision": _rev("# Team\n"), "opened_revision": _rev("# Team\n"),
  }).status_code == 200
  _lose_version(project, FILE)
  mine = FILE.replace("one", "one by the agent")
  (agent.folder / "app.py").write_text(mine)
  (agent.folder / "other.md").write_text("beside it\n")
  for _ in range(2):
    report = _step(agent)
    assert report.unheld == ["app.py"] and report.waiting == []
    assert "app.py" in report.note() and "new name" in report.note()
    assert (root / "app.py").read_text() == theirs and (agent.folder / "app.py").read_text() == mine
  assert (root / "other.md").read_text() == "beside it\n"
  assert (agent.folder / "README.md").read_text() == "# Team, by Mo\n"
  # The way out the note gives.
  (agent.folder / "app.py").rename(agent.folder / "app-mine.py")
  report = _step(agent)
  assert report.unheld == []
  assert (root / "app-mine.py").read_text() == mine
  assert (root / "app.py").read_text() == (agent.folder / "app.py").read_text() == theirs


def test_a_change_whose_base_is_gone_is_named_as_the_agent_knows_it_after_a_rename(client, auth, db):
  project, mo = _project(client, auth)
  agent = _ws(db, project, "agent-lost-moved")
  theirs = FILE.replace("five", "five by Mo")
  assert client.put(f"/api/projects/{project}/file?path=app.py", headers=mo, json={
    "content": theirs, "expected_revision": _rev(FILE), "opened_revision": _rev(FILE),
  }).status_code == 200
  assert client.post(f"/api/projects/{project}/move", headers=mo, json={
    "from_path": "app.py", "to_path": "main.py"}).status_code == 200
  _lose_version(project, FILE)
  (agent.folder / "app.py").write_text(FILE.replace("one", "one by the agent"))
  (agent.folder / "other.md").write_text("beside it\n")
  assert _step(agent).unheld == ["app.py"]
  root = _root(db, project)
  assert (root / "other.md").exists() and (root / "main.py").read_text() == theirs
  (agent.folder / "app.py").rename(agent.folder / "app-mine.py")
  assert _step(agent).unheld == []
  assert (root / "app-mine.py").read_text() == FILE.replace("one", "one by the agent")
  assert (root / "main.py").read_text() == (agent.folder / "main.py").read_text() == theirs


@pytest.mark.parametrize("old, new", [("app.py", "main.py"), ("zeta.py", "main.py")])
def test_moving_a_left_out_change_onto_the_renamed_file_keeps_a_teammates_later_edit(client, auth, db, old, new):
  project, mo = _project(client, auth, files={old: FILE, "README.md": "# Team\n"})
  agent = _ws(db, project, "agent-moves-over")
  root = _root(db, project)

  def mo_writes(path, was, text):
    assert client.put(f"/api/projects/{project}/file?path={path}", headers=mo, json={
      "content": text, "expected_revision": _rev(was), "opened_revision": _rev(was),
    }).status_code == 200

  theirs = FILE.replace("five", "five by Mo")
  mo_writes(old, FILE, theirs)
  assert client.post(f"/api/projects/{project}/move", headers=mo, json={
    "from_path": old, "to_path": new}).status_code == 200
  _lose_version(project, FILE)
  (agent.folder / old).write_text(FILE.replace("one", "one by the agent"))
  assert _step(agent).unheld == [old]
  assert (agent.folder / new).read_text() == theirs
  later = theirs.replace("three", "three by Mo")
  mo_writes(new, theirs, later)
  # The agent puts its change into the renamed file and removes the old one.
  (agent.folder / new).write_text(theirs.replace("one", "one by the agent"))
  (agent.folder / old).unlink()
  both = later.replace("one", "one by the agent")
  for _ in range(2):
    _step(agent)
    assert (root / new).read_text() == (agent.folder / new).read_text() == both
    assert not (root / old).exists() and not (agent.folder / old).exists()


def test_a_rename_alone_needs_no_kept_base(client, auth, db):
  project, mo = _project(client, auth)
  agent = _ws(db, project, "agent-lost-rename")
  theirs = FILE.replace("five", "five by Mo")
  assert client.put(f"/api/projects/{project}/file?path=app.py", headers=mo, json={
    "content": theirs, "expected_revision": _rev(FILE), "opened_revision": _rev(FILE),
  }).status_code == 200
  _lose_version(project, FILE)
  (agent.folder / "app.py").rename(agent.folder / "main.py")
  assert _step(agent).unheld == []
  assert not (_root(db, project) / "app.py").exists()
  assert (_root(db, project) / "main.py").read_text() == (agent.folder / "main.py").read_text() == theirs


def test_an_earlier_private_file_that_could_not_be_read_stays_private_once_readable(client, auth, db):
  project, _mo = _project(client, auth, files={"app.py": "x\n"})
  root = _root(db, project)
  ws = _ws(db, project, "agent-legacy-unread")
  (ws.folder / "data").mkdir()
  (ws.folder / "data/mine.csv").write_text("private\n")
  (ws.folder / "data/mine.csv").chmod(0)
  _made_under_the_earlier_rule(ws)
  try:
    assert _step(ws).published == []
    assert json.loads((ws.meta / "workspace.json").read_text()).get("sharing_rule") is None
  finally:
    (ws.folder / "data/mine.csv").chmod(0o644)
  report = _step(ws)
  assert report.published == [] and report.kept_private == ["data/mine.csv"]
  assert not (root / "data/mine.csv").exists()
  assert json.loads((ws.meta / "workspace.json").read_text())["sharing_rule"] == agent_workspaces.SHARING_RULE


def test_an_earlier_private_file_the_project_holds_as_it_is_takes_in_the_projects_later_edits(client, auth, db):
  # Untouched since, it is not the agent's work: the project's edit wins,
  # and it is never published back over it.
  project, _mo = _project(client, auth, files={"app.py": "x\n", "data/same.csv": "1\n"})
  root = _root(db, project)
  ws = _ws(db, project, "agent-legacy-same")
  _made_under_the_earlier_rule(ws)
  (ws.meta / "bases.json").write_text(json.dumps({"app.py": _rev("x\n")}))  # the earlier rule based no data
  report = _step(ws)
  assert report.published == [] and report.kept_private == []
  (root / "data/same.csv").write_text("1\n2\n")
  report = _step(ws)
  assert report.published == [] and report.incoming == ["data/same.csv"]
  assert (ws.folder / "data/same.csv").read_text() == "1\n2\n"
  assert (root / "data/same.csv").read_text() == "1\n2\n"


def test_a_run_that_ends_with_everything_published_leaves_its_copy_reclaimable(client, auth, db):
  project, _mo = _project(client, auth)
  chat_id = f"agent-clean-{project[:8]}"
  _agent_chat(db, project, chat_id, "Agent")

  async def run():
    async with agent_workspaces.session(chat_id) as ws:
      (ws.folder / "app.py").write_text("edited\n")
    return ws

  ws = asyncio.run(run())
  assert (ws.meta / "clean").exists() and (_root(db, project) / "app.py").read_text() == "edited\n"


def test_reading_a_fifo_or_an_overgrown_file_in_a_copy_never_blocks_or_overreads(tmp_path, monkeypatch):
  from app import project_scan
  folder = tmp_path / "ws"
  folder.mkdir()
  os.mkfifo(folder / "pipe")
  started = time.monotonic()
  with pytest.raises(agent_workspaces.AgentChanged):
    agent_workspaces.read_file(folder, "pipe")
  assert time.monotonic() - started < 2
  monkeypatch.setattr(project_scan, "MAX_FILE_BYTES", 10)
  (folder / "big.txt").write_bytes(b"x" * 11)
  with pytest.raises(agent_workspaces.AgentChanged):
    agent_workspaces.read_file(folder, "big.txt")


def test_a_temp_file_left_by_the_server_is_never_published(client, auth, db):
  project, _mo = _project(client, auth)
  root = _root(db, project)
  ws = _ws(db, project, "agent-tmp")
  (ws.folder / ".0123456789abcdef.mobius-tmp").write_text("half written\n")
  _step(ws)
  assert not (root / ".0123456789abcdef.mobius-tmp").exists()


# -- seeding records each base from the copied bytes, not a later project scan --------

def test_seeding_takes_each_base_from_the_copied_bytes(client, auth, db):
  project, _mo = _project(client, auth, files={"README.md": "v1\n", "app.py": "x\n"})
  root = _root(db, project)
  ws = _ws(db, project, "agent-seed-base")
  # The copy holds the bytes it copied; a member's newer version is already in
  # the project. The base must follow the copied bytes — otherwise the first
  # step reads the copy as an edit and republishes it over the member's version.
  (root / "README.md").write_text("v2 by member\n")
  bases, _executable = agent_workspaces._agree_bases(ws)
  assert bases["README.md"] == _rev("v1\n")


def test_a_file_only_in_the_project_after_the_copy_gets_no_base(client, auth, db):
  project, _mo = _project(client, auth, files={"app.py": "x\n"})
  root = _root(db, project)
  ws = _ws(db, project, "agent-seed-add")
  # A file that appears in the project after the copy's enumeration was never
  # copied, so it must not acquire a base (which would read as a deletion on
  # the first step); it is taken in later instead.
  (root / "late.txt").write_text("added during seeding\n")
  bases, _executable = agent_workspaces._agree_bases(ws)
  assert "late.txt" not in bases


# -- a file that becomes ignored is retired, never published as a deletion ------------

def test_a_member_newly_ignoring_a_file_retires_it_without_deleting(client, auth, db):
  project, mo = _project(client, auth, files={"README.md": "# Team\n", "app.py": "x\n"})
  root = _root(db, project)
  ws = _ws(db, project, "agent-ignore")
  # The agent has an unpublished edit to README in its copy.
  (ws.folder / "README.md").write_text("# Team\nedited by the agent\n")
  # A member adds a .gitignore that excludes README.md.
  assert client.put(f"/api/projects/{project}/file?path=.gitignore", headers=mo,
                    json={"content": "README.md\n", "expected_revision": None}).status_code == 200
  _step(ws)
  # README became ignored, not deleted: it stays in the project, its base is
  # retired, and the agent's copy is left untouched (project_scan's contract).
  assert (root / "README.md").read_text() == "# Team\n"
  assert "README.md" not in agent_workspaces._read_bases(ws)
  assert (ws.folder / "README.md").read_text() == "# Team\nedited by the agent\n"


# -- hashing a copy never blocks on, or follows, what the agent swaps in --------------

def test_file_revision_never_blocks_or_follows_a_pipe_or_link(tmp_path):
  import threading
  from app import workspace_files
  (tmp_path / "real.txt").write_text("hi\n")
  os.symlink(tmp_path / "real.txt", tmp_path / "link.txt")
  os.mkfifo(tmp_path / "pipe")
  (tmp_path / "adir").mkdir()
  result = {}

  def run():
    result["real"] = workspace_files.file_revision(tmp_path / "real.txt")
    result["link"] = workspace_files.file_revision(tmp_path / "link.txt")
    result["pipe"] = workspace_files.file_revision(tmp_path / "pipe")
    result["dir"] = workspace_files.file_revision(tmp_path / "adir")
    result["gone"] = workspace_files.file_revision(tmp_path / "missing")

  worker = threading.Thread(target=run, daemon=True)
  worker.start()
  worker.join(timeout=10)
  assert not worker.is_alive(), "file_revision blocked (a FIFO open waited for a writer)"
  assert result["real"] == _rev("hi\n")
  # A link, FIFO, directory or vanished path is "not a plain file here": None, never
  # followed, and a directory yields None rather than raising IsADirectoryError.
  assert result["link"] is None and result["pipe"] is None
  assert result["dir"] is None and result["gone"] is None


def test_file_revision_hashes_a_large_regular_file(tmp_path, monkeypatch):
  # The size limit belongs to the copy's scan, not file_revision: a large
  # regular file still has a real identity that the delete route and live
  # copies depend on, so file_revision does not return None for one over the
  # cap (that would make a delete silently do nothing and a scan read it gone).
  from app import workspace_files
  monkeypatch.setattr(workspace_files, "WRITE_MAX", 8)
  big = b"x" * 9
  (tmp_path / "big.bin").write_bytes(big)
  assert workspace_files.file_revision(tmp_path / "big.bin") == hashlib.sha256(big).hexdigest()


def test_deleting_a_project_file_over_the_hash_cap_still_removes_it(client, auth, db, monkeypatch):
  # The delete route uses file_revision(target) as the base when no revision is
  # given; a None base once made the gateway read a large file as already gone.
  from app import workspace_files
  project, _mo = _project(client, auth, files={"app.py": "x\n"})
  root = _root(db, project)
  (root / "big.bin").write_bytes(b"x" * 50)
  monkeypatch.setattr(workspace_files, "WRITE_MAX", 8)
  assert client.delete(f"/api/projects/{project}/file?path=big.bin", headers=auth).status_code == 200
  assert not (root / "big.bin").exists()


def test_a_copy_edit_over_the_hash_cap_is_not_published_as_a_removal(client, auth, db, monkeypatch):
  # A file under the scan's size check but over file_revision's old cap used to
  # hash as None, so the scan dropped it and published it as a removal. The
  # project's own (small) copy hashes fine, so the removal would land; the file
  # must instead stay in the project as an edit. WRITE_MAX sits between the
  # project's "file 0\n" (7 bytes) and the larger copy edit.
  from app import workspace_files
  files = {f"f{i}.txt": f"file {i}\n" for i in range(4)}
  project, _mo = _project(client, auth, files=files)
  root = _root(db, project)
  ws = _ws(db, project, "agent-grow")
  (ws.folder / "f0.txt").write_text("f0 is a good deal wider now\n")  # over 10 bytes
  monkeypatch.setattr(workspace_files, "WRITE_MAX", 10)
  _step(ws)
  assert (root / "f0.txt").exists()


# -- only a file the scan saw is missing is gone; one it could not read is unknown ----

def test_file_revision_raises_for_a_file_that_is_there_but_cannot_be_read(tmp_path, monkeypatch):
  # "Absent" (None) is only a missing name or something other than a plain
  # file; no permission or too many open files says nothing about existence.
  import errno
  from app import workspace_files
  locked = tmp_path / "locked.txt"
  locked.write_text("hi\n")
  locked.chmod(0o200)
  with pytest.raises(PermissionError):
    workspace_files.file_revision(locked)
  real_open = os.open

  def crowded(path, *args, **kwargs):
    if str(path).endswith("busy.txt"):
      raise OSError(errno.EMFILE, "Too many open files")
    return real_open(path, *args, **kwargs)

  (tmp_path / "busy.txt").write_text("hi\n")
  monkeypatch.setattr(workspace_files.os, "open", crowded)
  with pytest.raises(OSError):
    workspace_files.file_revision(tmp_path / "busy.txt")


def _six_files(client, auth, db, chat):
  # Five top-level files and one in a folder: removing one is below the
  # mass-removal card, so a wrong removal would land straight away.
  files = {f"f{i}.txt": f"file {i}\n" for i in range(5)} | {"sub/a.txt": "in a folder\n"}
  project, _mo = _project(client, auth, files=files)
  return _root(db, project), _ws(db, project, chat)


def test_an_edit_the_agent_left_unreadable_is_not_published_as_a_removal(client, auth, db):
  root, ws = _six_files(client, auth, db, "agent-unreadable")
  (ws.folder / "f0.txt").write_text("edited, then locked\n")
  (ws.folder / "f0.txt").chmod(0o200)
  report = _step(ws)
  assert (root / "f0.txt").read_text() == "file 0\n"
  assert "f0.txt" in report.note() and agent_workspaces._holds_unpublished(ws)
  # Readable again, the edit publishes as an edit.
  (ws.folder / "f0.txt").chmod(0o644)
  _step(ws)
  assert (root / "f0.txt").read_text() == "edited, then locked\n"


def test_a_failed_open_is_not_published_as_a_removal(client, auth, db, monkeypatch):
  import errno
  from app import workspace_files
  root, ws = _six_files(client, auth, db, "agent-emfile")
  (ws.folder / "f1.txt").write_text("edited\n")
  edited = str(ws.folder / "f1.txt")
  real_open = os.open

  def crowded(path, *args, **kwargs):
    if str(path) == edited:
      raise OSError(errno.EMFILE, "Too many open files")
    return real_open(path, *args, **kwargs)

  monkeypatch.setattr(workspace_files.os, "open", crowded)
  _step(ws)
  assert (root / "f1.txt").read_text() == "file 1\n"


def test_a_folder_the_copy_cannot_list_is_not_published_as_removed(client, auth, db):
  root, ws = _six_files(client, auth, db, "agent-unlistable")
  (ws.folder / "sub").chmod(0o300)  # searchable, not listable
  try:
    report = _step(ws)
  finally:
    (ws.folder / "sub").chmod(0o755)
  assert (root / "sub/a.txt").read_text() == "in a folder\n"
  assert "sub" in report.note()


def test_an_unlistable_folder_named_like_a_credential_file_still_holds_the_copy(client, auth, db):
  # The folder is judged as a folder, not by the file-name rule: it may hold
  # the agent's never-published work, so it is named and keeps the copy.
  root, ws = _six_files(client, auth, db, "agent-secrets-folder")
  (ws.folder / "secrets").mkdir()
  (ws.folder / "secrets/notes.txt").write_text("the agent's new work\n")
  (ws.folder / "secrets").chmod(0o300)
  try:
    report = _step(ws)
    assert "secrets" in report.note()
    assert agent_workspaces._holds_unpublished(ws)
  finally:
    (ws.folder / "secrets").chmod(0o755)


def test_a_nested_folder_under_one_that_cannot_be_entered_still_holds_the_copy(client, auth, db):
  # a/ is listable but not enterable: the walk sees a/secrets as a folder and
  # cannot list it; that is what counts, not a later look at the folder.
  root, ws = _six_files(client, auth, db, "agent-nested-secrets")
  (ws.folder / "a/secrets").mkdir(parents=True)
  (ws.folder / "a/secrets/notes.txt").write_text("the agent's new work\n")
  (ws.folder / "a").chmod(0o400)
  try:
    report = _step(ws)
    assert "a/secrets" in report.note()
    assert agent_workspaces._holds_unpublished(ws)
  finally:
    (ws.folder / "a").chmod(0o755)


def test_moving_an_unreadable_file_records_the_move(client, auth, db):
  project, _mo = _project(client, auth, shared=False, files={"a.txt": "a\n"})
  root = _root(db, project)
  (root / "a.txt").chmod(0o200)
  try:
    moved = client.post(f"/api/projects/{project}/move", headers=auth,
                        json={"from_path": "a.txt", "to_path": "b.txt"})
  finally:
    for name in ("a.txt", "b.txt"):
      if (root / name).exists():
        (root / name).chmod(0o644)
  assert moved.status_code == 200, moved.text
  assert any(row.kind == "path_moved" and row.path == "b.txt" for row in _rows(db, project))


def test_a_missing_copy_folder_is_not_published_as_every_file_removed(client, auth, db):
  import shutil
  project, _mo = _project(client, auth, files={f"f{i}.txt": f"file {i}\n" for i in range(3)})
  root = _root(db, project)
  ws = _ws(db, project, "agent-no-folder")
  shutil.rmtree(ws.folder)
  _step(ws, take_in=False)
  assert all((root / f"f{i}.txt").exists() for i in range(3))


def test_an_unreadable_gitignore_never_publishes_what_it_ignores(client, auth, db):
  # No rules would make every ignored file a project file for that step,
  # published and then kept once the rules read again.
  project, _mo = _project(client, auth, files={"app.py": "x\n", ".gitignore": "*.log\n"})
  root = _root(db, project)
  ws = _ws(db, project, "agent-ignore")
  (ws.folder / "debug.log").write_text("noise\n")
  (root / ".gitignore").chmod(0o200)
  try:
    with pytest.raises(OSError):
      _step(ws)
  finally:
    (root / ".gitignore").chmod(0o644)
  assert not (root / "debug.log").exists()
  _step(ws)
  assert not (root / "debug.log").exists()


def test_keeping_held_removals_never_overwrites_a_file_the_agent_put_back(client, auth, db):
  files = {f"f{i}.txt": f"file {i}\n" for i in range(6)}
  project, _mo = _project(client, auth, files=files)
  ws = _ws(db, project, "agent-keep-new")
  for i in range(5):
    (ws.folder / f"f{i}.txt").unlink()
  held = _step(ws).held_deletions
  assert len(held) == 5
  (ws.folder / "f0.txt").write_text("the agent's new f0\n")
  restored = agent_workspaces.restore_held_deletions(ws, held)
  assert "f0.txt" not in restored and (ws.folder / "f0.txt").read_text() == "the agent's new f0\n"
  assert (ws.folder / "f1.txt").read_text() == "file 1\n"


def test_moving_a_folder_that_cannot_be_opened_records_the_move(client, auth, db):
  # file_revision of a folder is "no plain file here", even when the folder
  # itself cannot be opened.
  project, _mo = _project(client, auth, shared=False, files={"docs/a.txt": "a\n"})
  root = _root(db, project)
  (root / "docs").chmod(0o300)
  try:
    moved = client.post(f"/api/projects/{project}/move", headers=auth,
                        json={"from_path": "docs", "to_path": "notes"})
  finally:
    for folder in (root / "docs", root / "notes"):
      if folder.exists():
        folder.chmod(0o755)
  assert moved.status_code == 200, moved.text
  assert (root / "notes/a.txt").exists()
  assert any(row.kind == "path_moved" and row.path == "notes" for row in _rows(db, project))


# -- a copy with only already-published removals can be reclaimed ---------------------

def test_a_published_removal_does_not_keep_a_copy_from_being_reclaimed(client, auth, db):
  files = {f"f{i}.txt": f"file {i}\n" for i in range(10)}
  project, _mo = _project(client, auth, files=files)
  root = _root(db, project)
  ws = _ws(db, project, "agent-one-rm")
  (ws.folder / "f0.txt").unlink()
  report = _step(ws)
  # One removal: published straight away (not held for the owner), counted toward the card.
  assert not report.held_deletions and not (root / "f0.txt").exists()
  assert "f0.txt" in agent_workspaces._removed_before(ws)
  # It is already in the project, so it leaves nothing unpublished: the copy is reclaimable.
  assert not agent_workspaces._holds_unpublished(ws)


# -- a file's mode is part of what the copy and the project agree on ---------------

def _mode(path: Path) -> bool:
  return bool(path.stat().st_mode & 0o111)


def test_a_chmod_alone_in_the_copy_is_published(client, auth, db):
  project, _mo = _project(client, auth, files={"run.sh": "echo hi\n", "app.py": "x\n"})
  root = _root(db, project)
  ws = _ws(db, project, "agent-chmod-out")
  assert not _mode(root / "run.sh")
  (ws.folder / "run.sh").chmod(0o755)
  # Unpublished, the mode change keeps the copy from being reclaimed.
  assert agent_workspaces._holds_unpublished(ws)
  report = _step(ws)
  assert [(o.path, o.result) for o in report.published] == [("run.sh", pm.APPLIED)]
  assert _mode(root / "run.sh") and (root / "run.sh").read_text() == "echo hi\n"
  assert not agent_workspaces._holds_unpublished(ws)
  # And back: removing the bit publishes too.
  (ws.folder / "run.sh").chmod(0o644)
  _step(ws)
  assert not _mode(root / "run.sh")


def test_a_chmod_alone_in_the_project_is_taken_in(client, auth, db):
  project, _mo = _project(client, auth, files={"run.sh": "echo hi\n", "app.py": "x\n"})
  root = _root(db, project)
  ws = _ws(db, project, "agent-chmod-in")
  (root / "run.sh").chmod(0o755)
  report = _step(ws)
  assert "run.sh" in report.incoming and _mode(ws.folder / "run.sh")
  assert not agent_workspaces._holds_unpublished(ws)
  _step(ws)
  assert _mode(root / "run.sh")  # nothing published back


def test_the_gateway_honors_a_requested_mode_on_identical_content(client, auth, db):
  project, _mo = _project(client, auth, files={"run.sh": "echo hi\n"})
  root = _root(db, project)
  _txn, outcomes = pm.apply_changes(
    project_id=project, root=root, actor_key="owner", display_name="test",
    changes=[pm.Change("run.sh", b"echo hi\n", _rev("echo hi\n"), executable=True)],
  )
  assert outcomes[0].result == pm.APPLIED and _mode(root / "run.sh")
  # A change that names no mode keeps the file's own, even with new content.
  _txn, outcomes = pm.apply_changes(
    project_id=project, root=root, actor_key="owner", display_name="test",
    changes=[pm.Change("run.sh", b"echo bye\n", _rev("echo hi\n"))],
  )
  assert outcomes[0].result == pm.APPLIED and _mode(root / "run.sh")
  # And the same content with no mode named is still unchanged.
  _txn, outcomes = pm.apply_changes(
    project_id=project, root=root, actor_key="owner", display_name="test",
    changes=[pm.Change("run.sh", b"echo bye\n", _rev("echo bye\n"))],
  )
  assert outcomes[0].result == pm.UNCHANGED and _mode(root / "run.sh")


def test_a_confined_agents_step_publish_refreshes_screens_but_builds_only_when_the_turn_settles(
  client, auth, db, monkeypatch,
):
  """A pause between two related edits must not build half-done output: a
  step mid-turn publishes (everyone's screens refresh) without asking for a
  rebuild; the turn's last publish asks for it."""
  from app import project_feed
  rebuilt, woken = [], []
  monkeypatch.setattr(project_feed, "_source_changed", rebuilt.append)
  monkeypatch.setattr(project_feed, "wake", woken.append)
  monkeypatch.setattr(project_feed, "_deliver", lambda callback, *args: callback(*args))
  project, _mo = _project(client, auth)
  ws = _ws(db, project, "builder")
  woken.clear()
  rebuilt.clear()

  (ws.folder / "app.py").write_text("one\ntwo\nthree\nfour\nfive\nsix\n")
  _step(ws, take_in=False)
  assert _rows(db, project)[-1].kind == "file_saved"
  assert woken == [project] and rebuilt == []

  (ws.folder / "README.md").write_text("# Team, done\n")
  _step(ws, take_in=False, builds=True)
  assert rebuilt == [project]


def test_a_build_a_members_save_queued_waits_until_the_agents_turn_settles(client, auth, db, monkeypatch):
  """Two independent writers: a member's save queues a build, then an agent
  lands the first of two related edits mid-turn before that build is due.
  The build must not read the half-done tree; it runs once, after the turn's
  last publish."""
  from app import project_autobuild, project_feed
  rounds = []

  async def rebuild(project_id):
    rounds.append(project_id)
    return []

  monkeypatch.setattr(project_autobuild, "ENABLED", True)
  monkeypatch.setattr(project_autobuild, "QUIET_S", 0.05)
  monkeypatch.setattr(project_autobuild, "rebuild_stale", rebuild)
  monkeypatch.setattr(project_feed, "_loop", None)
  project, _mo = _project(client, auth)
  root = _root(db, project)
  chat_id = f"agent-hold-{project[:8]}"
  _agent_chat(db, project, chat_id, "Agent")

  async def run():
    project_feed.bind_loop(asyncio.get_running_loop())
    async with agent_workspaces.session(chat_id) as ws:
      pm.apply_changes(
        project_id=project, root=root, actor_key="member:mo", display_name="Mo",
        changes=[pm.Change("README.md", b"# Team, by Mo\n", _rev("# Team\n"))],
      )
      (ws.folder / "app.py").write_text("one\ntwo\nthree\nfour\nfive\nhalf done\n")
      await agent_workspaces.step(ws, take_in=False)
      assert (root / "app.py").read_text().endswith("half done\n")
      await asyncio.sleep(0.3)
      assert rounds == []  # the member's build came due while the turn held it
      (ws.folder / "app.py").write_text("one\ntwo\nthree\nfour\nfive\ndone\n")
    await asyncio.sleep(0.3)

  try:
    asyncio.run(run())
  finally:
    project_autobuild.reset_for_tests()
  assert rounds == [project]


# -- a member's own agent --------------------------------------------------------------

def _member_ws(db, project, chat_id):
  """A member's own chat's copy, as their run prepares it."""
  from app.chat_writer import create_chat
  chat_id = f"{chat_id}-{project[:8]}"
  member = db.query(models.ProjectMember).filter_by(project_id=project).first()
  db.add(create_chat(id=chat_id, title="Mo's chat", project_id=project, messages=[]))
  db.flush()
  db.add(models.ProjectGuestChat(chat_id=chat_id, member_id=member.id))
  db.commit()
  ws = asyncio.run(agent_workspaces.prepare(chat_id))
  assert ws.author_key == f"member:{member.id}"
  return ws


def _git(folder, *args, when=None):
  env = {**os.environ, "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_AUTHOR_NAME": "A", "GIT_AUTHOR_EMAIL": "a@example.com",
         "GIT_COMMITTER_NAME": "A", "GIT_COMMITTER_EMAIL": "a@example.com"}
  if when:
    env |= {"GIT_COMMITTER_DATE": when, "GIT_AUTHOR_DATE": when}
  done = subprocess.run(["git", "-C", str(folder), *args], capture_output=True, text=True, env=env)
  assert done.returncode == 0, done.stderr
  return done.stdout.strip()


def _history_with_a_removed_password(root):
  """Commits from before anyone was invited: a password, on two branches, then removed."""
  _git(root, "init", "-q", "-b", "main")
  (root / "notes.txt").write_text("password: hunter2\n")
  _git(root, "add", "-A")
  _git(root, "commit", "-qm", "first", when="2026-01-01T00:00:00Z")
  secret = _git(root, "rev-parse", "HEAD")
  _git(root, "branch", "old-idea")
  _git(root, "tag", "v1")
  (root / "notes.txt").write_text("nothing here\n")
  _git(root, "commit", "-qam", "remove the password", when="2026-02-01T00:00:00Z")
  return secret


def _holds_text(folder, text):
  """Whether any object the copy's Git holds contains ``text``, reachable or not."""
  objects = _git(folder, "cat-file", "--batch-all-objects", "--batch-check=%(objectname) %(objecttype)")
  return any(text in _git(folder, "cat-file", "-p", line.split()[0])
             for line in objects.splitlines() if line.endswith("blob"))


def test_a_members_agent_gets_no_commit_from_before_they_joined(client, auth, db):
  project, _mo = _project(client, auth)
  root = _root(db, project)
  secret = _history_with_a_removed_password(root)
  ws = _member_ws(db, project, "mo-history")
  assert (ws.folder / "notes.txt").read_text() == "nothing here\n"
  assert _git(ws.folder, "log", "--all", "--format=%s") == "The project when this copy was made"
  assert _git(ws.folder, "status", "--porcelain") == ""
  assert not _holds_text(ws.folder, "hunter2")
  assert subprocess.run(["git", "-C", str(ws.folder), "cat-file", "-e", secret], capture_output=True).returncode
  assert not (ws.folder / ".git/objects/info/alternates").exists() and not (ws.meta / "history.git").exists()
  # The owner's own agent still works with the whole history.
  assert _holds_text(_ws(db, project, "owner-history").folder, "hunter2")


def test_a_members_agent_gets_the_commits_made_since_they_joined(client, auth, db):
  project, _mo = _project(client, auth)
  root = _root(db, project)
  _history_with_a_removed_password(root)
  for day in ("2099-01-01", "2099-01-02"):
    (root / "app.py").write_text(day)
    _git(root, "commit", "-qam", day, when=f"{day}T00:00:00Z")
  ws = _member_ws(db, project, "mo-recent")
  assert _git(ws.folder, "log", "--format=%s").splitlines() == ["2099-01-02", "2099-01-01"]
  assert not _holds_text(ws.folder, "hunter2")


@pytest.mark.parametrize("packed", [False, True])
def test_a_members_copy_never_takes_more_room_than_was_counted(client, auth, db, monkeypatch, packed):
  """Its Git is made another way than the owner's agents', with a record of its own."""
  project, _mo = _project(client, auth, files={"notes.txt": "x\n"})
  root = _root(db, project)
  _history_with_a_removed_password(root)
  if packed:
    _git(root, "gc", "-q", "--prune=now")
  store = project_versions._project_dir(project)
  before = _on_disk(store)
  counted = []

  def counting(ws, *, seed=agent_workspaces._start_afresh):
    counted.append(agent_workspaces.bytes_to_copy(ws.chat_id))
    seed(ws)

  monkeypatch.setattr(agent_workspaces, "_start_afresh", counting)
  ws = _member_ws(db, project, "mo-counted")
  assert _on_disk(ws.folder.parent, store) - before <= counted[0]


def test_a_members_copy_from_before_this_rule_loses_the_older_history_and_keeps_its_files(client, auth, db):
  project, _mo = _project(client, auth)
  root = _root(db, project)
  _history_with_a_removed_password(root)
  ws = _member_ws(db, project, "mo-old-copy")
  subprocess.run(["rm", "-rf", str(ws.folder / ".git")], check=True)
  _git(root.parent, "clone", "-q", "--no-hardlinks", "--no-checkout", str(root), str(ws.meta / "whole"))
  os.rename(ws.meta / "whole/.git", ws.folder / ".git")
  (ws.meta / "workspace.json").write_text(json.dumps({"project_id": project, "sharing_rule": 2}))
  (ws.folder / "draft.md").write_text("not published yet\n")
  assert _holds_text(ws.folder, "hunter2")
  again = asyncio.run(agent_workspaces.prepare(ws.chat_id))
  assert not _holds_text(again.folder, "hunter2")
  assert (again.folder / "draft.md").read_text() == "not published yet\n"
  assert _git(again.folder, "status", "--porcelain") == "?? draft.md"
  # Once is enough: the next run leaves the agent's own commits alone.
  _git(again.folder, "add", "-A")
  _git(again.folder, "commit", "-qm", "mine")
  asyncio.run(agent_workspaces.prepare(ws.chat_id))
  assert _git(again.folder, "log", "-1", "--format=%s") == "mine"


def test_a_message_sent_after_stop_waits_for_the_older_history_being_replaced(client, auth, db, monkeypatch):
  import threading
  project, _mo = _project(client, auth)
  _history_with_a_removed_password(_root(db, project))
  ws = _member_ws(db, project, "mo-old-stopped")
  (ws.meta / "workspace.json").write_text(json.dumps({"project_id": project, "sharing_rule": 2}))
  replace, begun, go = agent_workspaces._forget_older_history, [], threading.Event()

  def held(ws):
    begun.append(ws.folder)
    assert go.wait(20)
    replace(ws)

  monkeypatch.setattr(agent_workspaces, "_forget_older_history", held)

  async def overlap():
    stopped = asyncio.create_task(agent_workspaces.prepare(ws.chat_id))
    await _until(lambda: begun)
    stopped.cancel()
    resent = asyncio.create_task(agent_workspaces.prepare(ws.chat_id))
    await asyncio.sleep(0.1)
    assert len(begun) == 1 and not resent.done()
    go.set()
    return await resent

  again = asyncio.run(overlap())
  assert len(begun) == 1 and not agent_workspaces._copying
  assert _git(again.folder, "log", "--format=%s") == "The project when this copy was made"


def test_a_members_older_copy_with_a_read_only_folder_in_its_git_still_runs(client, auth, db):
  project, _mo = _project(client, auth)
  _history_with_a_removed_password(_root(db, project))
  ws = _member_ws(db, project, "mo-old-read-only")
  (ws.meta / "workspace.json").write_text(json.dumps({"project_id": project, "sharing_rule": 2}))
  (ws.folder / ".git/kept").mkdir()
  (ws.folder / ".git/kept/x").write_text("x")
  os.chmod(ws.folder / ".git/kept", 0o555)
  again = asyncio.run(agent_workspaces.prepare(ws.chat_id))
  assert not (again.folder / ".git/kept").exists()
  assert _git(again.folder, "log", "--format=%s") == "The project when this copy was made"


def test_commits_before_a_merge_of_older_work_are_left_out_of_a_members_copy(client, auth, db):
  project, _mo = _project(client, auth)
  root = _root(db, project)
  _history_with_a_removed_password(root)
  _git(root, "checkout", "-qb", "older")
  (root / "older.md").write_text("older\n")
  _git(root, "add", "-A")
  _git(root, "commit", "-qm", "older work", when="2026-02-02T00:00:00Z")
  _git(root, "checkout", "-q", "main")
  for day in ("2099-01-01", "2099-01-02"):
    if day == "2099-01-02":
      _git(root, "merge", "-q", "--no-ff", "-m", "merge", "older", when=f"{day}T00:00:00Z")
    (root / "app.py").write_text(day)
    _git(root, "commit", "-qam", day, when=f"{day}T01:00:00Z")
  ws = _member_ws(db, project, "mo-merged")
  # Fewer commits than were made since, never older ones.
  assert _git(ws.folder, "log", "--format=%s").splitlines() == ["2099-01-02", "merge"]
  assert not _holds_text(ws.folder, "hunter2") and (ws.folder / "older.md").exists()


def test_a_members_copy_from_before_both_rules_still_keeps_its_private_files_private(client, auth, db):
  project, _mo = _project(client, auth)
  root = _root(db, project)
  _history_with_a_removed_password(root)
  ws = _member_ws(db, project, "mo-oldest-copy")
  (ws.meta / "workspace.json").write_text(json.dumps({"project_id": project}))  # sharing rule 1
  (ws.folder / "uploads").mkdir()
  (ws.folder / "uploads/salary.csv").write_text("mo,1\n")
  again = asyncio.run(agent_workspaces.prepare(ws.chat_id))
  report = _step(again)
  assert report.kept_private == ["uploads/salary.csv"] and not (root / "uploads").exists()
  # The copy is up to date from here on, and the file stays its own.
  recorded = json.loads((ws.meta / "workspace.json").read_text())
  assert recorded["sharing_rule"] == agent_workspaces.SHARING_RULE and recorded["own_start"] is True
  assert _step(asyncio.run(agent_workspaces.prepare(ws.chat_id))).kept_private == ["uploads/salary.csv"]
  assert not (root / "uploads").exists()


def test_a_member_of_a_project_on_no_branch_still_gets_a_copy(client, auth, db):
  project, _mo = _project(client, auth)
  root = _root(db, project)
  _history_with_a_removed_password(root)
  _git(root, "checkout", "-q", "--detach")
  _git(root, "commit", "-q", "--allow-empty", "-m", "on no branch", when="2026-02-02T00:00:00Z")
  ws = _member_ws(db, project, "mo-detached")
  assert _git(ws.folder, "log", "--format=%D: %s") == "HEAD -> main: The project when this copy was made"


def test_a_member_of_a_project_without_commits_still_gets_a_copy(client, auth, db):
  project, _mo = _project(client, auth)
  _git(_root(db, project), "init", "-q", "-b", "main")
  ws = _member_ws(db, project, "mo-empty")
  assert (ws.folder / "app.py").exists() and (ws.folder / ".git").is_dir()


def _notes(ws, count=1):
  """What the agent is told after each of its next ``count`` commands."""
  agent_workspaces._active[ws.chat_id] = ws
  try:
    return [asyncio.run(agent_workspaces.step_note(ws.chat_id)) for _ in range(count)]
  finally:
    agent_workspaces._active.pop(ws.chat_id, None)


def test_an_agent_is_told_once_that_a_large_file_it_made_never_reaches_the_project(client, auth, db, monkeypatch):
  from app import project_scan
  project, _mo = _project(client, auth, files={"app.py": "x\n", "data/big.csv": "a,b\n" + "1,2\n" * 40})
  monkeypatch.setattr(project_scan, "MAX_FILE_BYTES", 64)
  ws = _ws(db, project, "agent-makes-big")
  assert _notes(ws) == [None]  # the project's own large file came with the copy
  (ws.folder / "film.mp4").write_bytes(b"0" * 100)
  first, second = _notes(ws, 2)
  assert "film.mp4" in first and "never in the project" in first and "say in your reply" in first
  assert "big.csv" not in first and second is None
  assert not (_root(db, project) / "film.mp4").exists()
  # One the project has too keeps its version there: only the change stayed behind.
  (ws.folder / "data/big.csv").write_bytes(b"1" * 200)
  third, fourth = _notes(ws, 2)
  assert "your changes to them stay in your copy: \"data/big.csv\"" in third and "keeps its own version" in third
  assert "never in the project" not in third and (fourth is None or "stay in your copy" not in fourth)


def test_an_agent_is_told_of_the_file_cap_even_when_the_project_was_over_it_at_the_start(
  client, auth, db, monkeypatch,
):
  from app import project_scan
  project, _mo = _project(client, auth)
  chat_id = f"agent-over-cap-{project[:8]}"
  _agent_chat(db, project, chat_id, "Agent")
  monkeypatch.setattr(project_scan, "MAX_TRACKED_FILES", 1)

  async def run():
    async with agent_workspaces.session(chat_id):
      return agent_workspaces.opening_note(chat_id), await agent_workspaces.step_note(chat_id)

  opening, later = asyncio.run(run())
  assert "more than 1 files" in opening and "Say so in your reply" in opening
  assert later is None


def test_everyone_in_a_shared_project_hears_that_it_has_more_files_than_mobius_follows(client, auth, db, monkeypatch):
  from app import project_scan
  project, mo = _project(client, auth)

  def cap(headers):
    return client.get(f"/api/projects/{project}/collaboration", headers=headers).json()["file_cap"]

  assert cap(auth) is None and cap(mo) is None
  monkeypatch.setattr(project_scan, "MAX_TRACKED_FILES", 1)
  assert cap(auth) == 1 and cap(mo) == 1
  # What it leaves out does not count.
  (_root(db, project) / ".gitignore").write_text("*.md\n.gitignore\n")
  assert cap(auth) is None
  # A file the rules include again inside an ignored folder does.
  (_root(db, project) / ".gitignore").write_text("*.md\n.gitignore\nassets/*\n!assets/logo.png\n")
  (_root(db, project) / "assets").mkdir()
  (_root(db, project) / "assets/logo.png").write_bytes(b"logo")
  assert cap(auth) == 1
  alone, _none = _project(client, auth, shared=False)
  assert client.get(f"/api/projects/{alone}/collaboration", headers=auth).json()["file_cap"] is None


# -- the room a member's agents are given --------------------------------------------------

def _keeper(ws, ended=None):
  from app import member_agent_storage
  stopped = []

  async def end(chat_id):
    ended.append(chat_id)

  keeper = member_agent_storage.RoomKeeper(
    ws.chat_id, ws.author_key.removeprefix("member:"), ws, stop=lambda chat_id: stopped.append(chat_id) or 1, end=end,
  )
  return keeper, stopped


def _fill_home(chat_id, mib):
  """What an agent's package caches leave in its room's home."""
  home = Path(os.environ["DATA_DIR"]) / "chats" / chat_id / "agent-rooms/edit.packages"
  home.mkdir(parents=True, exist_ok=True)
  (home / "cache").write_bytes(os.urandom(mib * 1024 * 1024))
  return home


def _fill(ws, name, mib):
  target = ws.folder / "node_modules" / name
  target.parent.mkdir(exist_ok=True)
  target.write_bytes(os.urandom(mib * 1024 * 1024))
  return target


def test_a_members_agent_filling_the_disk_is_stopped_and_can_still_make_room(client, auth, db, monkeypatch):
  from app import member_agent_storage
  monkeypatch.setattr(member_agent_storage, "MEMBER_AGENTS_MAX_BYTES", 4 * 1024 * 1024)
  project, _mo = _project(client, auth)
  ws = _member_ws(db, project, "mo-fills")
  keeper, stopped = _keeper(ws)
  asyncio.run(keeper.look())
  _fill(ws, "a", 3)
  asyncio.run(keeper.look())
  assert ws.over_room is None and stopped == []
  big = _fill(ws, "b", 3)
  asyncio.run(keeper.look())
  assert stopped == [ws.chat_id]
  assert "more than the 4 MB" in _step(ws).note() and "stopped" in _step(ws).note()
  # A command that only frees room, or adds nothing, runs on.
  asyncio.run(keeper.look())
  (ws.folder / "node_modules/a").unlink()
  asyncio.run(keeper.look())
  assert stopped == [ws.chat_id]
  big.unlink()
  asyncio.run(keeper.look())
  assert ws.over_room is None and _step(ws).note() is None


def test_a_chat_that_grows_again_after_a_stop_has_its_turn_ended(client, auth, db, monkeypatch):
  from app import member_agent_storage
  monkeypatch.setattr(member_agent_storage, "MEMBER_AGENTS_MAX_BYTES", 2 * 1024 * 1024)
  project, _mo = _project(client, auth)
  ws, ended = _member_ws(db, project, "mo-goes-on"), []
  keeper, stopped = _keeper(ws, ended)

  async def look_after(name, mib):
    _fill(ws, name, mib)
    await keeper.look()
    await asyncio.sleep(0)

  async def run():
    await keeper.look()
    await look_after("a", 3)
    assert len(stopped) == 1 and ended == []
    (ws.folder / "node_modules/a").unlink()
    await keeper.look()  # back within its room: it starts over
    await look_after("b", 3)
    assert len(stopped) == 2 and ended == []
    await keeper.look()  # a pause between bursts is not being back within it
    await look_after("c", 3)
    assert len(stopped) == 3 and ended == [ws.chat_id]
    await look_after("d", 3)
    assert ended == [ws.chat_id]  # once per run

  asyncio.run(run())


def test_what_an_agent_writes_into_a_folder_it_cannot_list_counts_like_any_other(client, auth, db, monkeypatch):
  from app import member_agent_storage, project_member_storage
  monkeypatch.setattr(member_agent_storage, "MEMBER_AGENTS_MAX_BYTES", 4 * 1024 * 1024)
  project, _mo = _project(client, auth)

  async def fill(ws, keeper):
    hidden = ws.folder / "node_modules"
    await keeper.look()
    for name in ("a", "b", "c"):
      _fill(ws, name, 8)
      os.chmod(hidden, 0o333)
      await keeper.look()
      await asyncio.sleep(0)

  ws, ended = _member_ws(db, project, "mo-hides"), []
  keeper, stopped = _keeper(ws, ended)
  asyncio.run(fill(ws, keeper))
  assert "more than the 4 MB" in ws.over_room
  assert stopped == [ws.chat_id] * 3 and ended == [ws.chat_id]

  monkeypatch.setattr(member_agent_storage, "MEMBER_AGENTS_MAX_BYTES", 1024 ** 3)
  monkeypatch.setattr(project_member_storage, "room_above_reserve", lambda: -1)
  low, ended = _member_ws(db, project, "mo-hides-low"), []
  keeper, stopped = _keeper(low, ended)
  asyncio.run(fill(low, keeper))
  assert "low on disk space" in low.over_room and stopped == [low.chat_id] * 3 and ended == [low.chat_id]


def test_a_chat_whose_size_cannot_be_told_is_stopped_then_ended_until_it_can(client, auth, db, monkeypatch):
  from app import agent_folders
  project, _mo = _project(client, auth)
  ws, ended = _member_ws(db, project, "mo-uncounted"), []
  keeper, stopped = _keeper(ws, ended)

  async def run():
    await keeper.look()
    with monkeypatch.context() as patched:
      patched.setattr(agent_folders, "disk_bytes", lambda *_folders: None)
      await keeper.look()
      assert "cannot be counted" in ws.over_room and stopped == [ws.chat_id] and ended == []
    await keeper.look()  # made countable again: nothing is held against it
    assert ws.over_room is None and len(stopped) == 1
    monkeypatch.setattr(agent_folders, "disk_bytes", lambda *_folders: None)
    for _ in range(2):
      await keeper.look()
      await asyncio.sleep(0)
    assert len(stopped) == 3 and ended == [ws.chat_id]

  asyncio.run(run())


def test_another_chat_whose_size_cannot_be_told_stops_only_what_adds_more_here(client, auth, db, monkeypatch):
  from app import agent_folders
  project, _mo = _project(client, auth)
  other, ws = _member_ws(db, project, "mo-other-uncounted"), _member_ws(db, project, "mo-counted")
  counted = agent_folders.disk_bytes
  monkeypatch.setattr(agent_folders, "disk_bytes",
                      lambda *folders: None if other.folder.parent in folders else counted(*folders))
  keeper, stopped = _keeper(ws)
  asyncio.run(keeper.look())
  assert "cannot be counted" in ws.over_room and stopped == []
  _fill(ws, "deps", 3)
  asyncio.run(keeper.look())
  assert stopped == [ws.chat_id]


def test_a_members_turn_ended_for_room_says_why_in_the_chat(monkeypatch):
  from types import SimpleNamespace
  from app import chat, chat_event_sink, member_agent_storage
  said, stopped = [], []

  async def stop(chat_id):
    stopped.append((chat_id, list(said)))

  monkeypatch.setattr(chat, "stop_chat_for", stop)
  monkeypatch.setitem(chat_event_sink._active_sinks, "mo-chat", SimpleNamespace(publish=said.append))
  asyncio.run(member_agent_storage._end_turn("mo-chat"))
  assert stopped == [("mo-chat", said)] and "kept adding files" in said[0]["message"] and said[0]["resumable"]


def test_what_a_reclaimed_copy_leaves_in_its_rooms_home_still_counts(client, auth, db, monkeypatch):
  from app import member_agent_storage
  monkeypatch.setattr(member_agent_storage, "MEMBER_AGENTS_MAX_BYTES", 4 * 1024 * 1024)
  project, _mo = _project(client, auth)
  over = []
  for name in ("mo-one", "mo-two", "mo-three"):
    ws = _member_ws(db, project, name)
    _fill_home(ws.chat_id, 3)
    asyncio.run(_keeper(ws)[0].look())
    (ws.meta / "clean").write_text(str(agent_workspaces.SHARING_RULE))
    over.append(ws.over_room is not None)
  assert over == [False, True, True]


def test_a_chat_nobody_has_measured_is_measured_not_taken_as_empty(client, auth, db, monkeypatch):
  from app import member_agent_storage
  monkeypatch.setattr(member_agent_storage, "MEMBER_AGENTS_MAX_BYTES", 4 * 1024 * 1024)
  project, _mo = _project(client, auth)
  older, ws = _member_ws(db, project, "mo-older"), _member_ws(db, project, "mo-newer")
  _fill(older, "deps", 6)  # from before anything measured it, or since a restart
  asyncio.run(_keeper(ws)[0].look())
  assert "Your chats in this project hold" in ws.over_room


def test_a_member_is_given_room_beyond_what_a_copy_starts_with_not_the_whole_folder(client, auth, db, monkeypatch):
  from app import member_agent_storage
  monkeypatch.setattr(member_agent_storage, "MEMBER_AGENTS_MAX_BYTES", 2 * 1024 * 1024)
  project, _mo = _project(client, auth)
  root = _root(db, project)
  (root / "node_modules").mkdir()
  (root / "node_modules/dep").write_bytes(os.urandom(8 * 1024 * 1024))
  (root / "photo.png").write_bytes(os.urandom(3 * 1024 * 1024))
  ws = _member_ws(db, project, "mo-allowance")
  keeper, _stopped = _keeper(ws)
  asyncio.run(keeper.look())
  assert ws.over_room is None  # the project's own files in the copy are not the member's
  _fill(ws, "deps", 3)
  asyncio.run(keeper.look())
  assert ws.over_room is not None


def test_all_of_a_members_chats_count_and_their_idle_copies_go_first(client, auth, db, monkeypatch):
  from app import member_agent_storage
  monkeypatch.setattr(member_agent_storage, "MEMBER_AGENTS_MAX_BYTES", 4 * 1024 * 1024)
  project, _mo = _project(client, auth)
  idle, unpublished, ws = (_member_ws(db, project, name) for name in ("mo-idle", "mo-unpublished", "mo-now"))
  for other in (idle, unpublished):
    _fill(other, "deps", 3)
    asyncio.run(_keeper(other)[0].look())
  (idle.meta / "clean").write_text(str(agent_workspaces.SHARING_RULE))
  keeper, _stopped = _keeper(ws)
  asyncio.run(keeper.look())
  assert not idle.folder.exists() and unpublished.folder.exists()
  assert ws.over_room is None
  _fill(ws, "deps", 3)
  asyncio.run(keeper.look())
  assert "Your chats in this project hold" in ws.over_room


def test_a_members_agent_stops_filling_a_low_disk_before_the_owners_agents_have_to(client, auth, db, monkeypatch):
  from app import project_member_storage
  project, _mo = _project(client, auth)
  ws = _member_ws(db, project, "mo-low")
  keeper, stopped = _keeper(ws)
  asyncio.run(keeper.look())
  monkeypatch.setattr(project_member_storage, "room_above_reserve", lambda: -1)
  asyncio.run(keeper.look())
  assert stopped == []  # someone else filled it
  _fill(ws, "deps", 2)
  asyncio.run(keeper.look())
  assert stopped == [ws.chat_id] and "low on disk space" in ws.over_room


def test_stopping_a_members_commands_names_only_their_own_run(monkeypatch):
  from types import SimpleNamespace
  from app import chat_event_sink, member_agent_storage, process_groups
  stopped = []
  monkeypatch.setattr(process_groups, "stop_room_commands", lambda marker: stopped.append(marker) or 1)
  monkeypatch.setitem(chat_event_sink._active_sinks, "mo-chat", SimpleNamespace(run_token="mos-run"))
  assert member_agent_storage._stop_commands("mo-chat") == 1
  assert stopped == [process_groups.run_marker("mos-run")]
  # Without a run to name, nothing is stopped: never everyone's commands.
  assert member_agent_storage._stop_commands("no-run") == 0 and len(stopped) == 1


def test_only_a_members_run_is_held_to_the_members_room(client, auth, db, monkeypatch):
  from app import member_agent_storage
  project, _mo = _project(client, auth)
  kept = []

  async def keep(keeper):
    kept.append((keeper.chat_id, keeper.copy is not None))
    await asyncio.sleep(60)

  monkeypatch.setattr(member_agent_storage, "_keep", keep)
  owners, mos = f"owner-run-{project[:8]}", _member_ws(db, project, "mo-run").chat_id
  _agent_chat(db, project, owners, "Agent")

  async def run(chat_id):
    async with agent_workspaces.session(chat_id):
      await asyncio.sleep(0)

  asyncio.run(run(owners))
  asyncio.run(run(mos))
  assert kept == [(mos, True)]
  # A project on an app's source folder gives its chats no copy: a member's is held to the room all the same.
  from app import project_agent_access
  monkeypatch.setattr(project_agent_access, "_on_app_source", lambda _db, _project: True)
  asyncio.run(run(owners))
  asyncio.run(run(mos))
  assert kept == [(mos, True), (mos, False)]


def test_removing_a_member_deletes_their_agents_copies(client, auth, db):
  project, _mo = _project(client, auth)
  member = db.query(models.ProjectMember).filter_by(project_id=project).one().id
  private, shared = _member_ws(db, project, "mo-private"), _member_ws(db, project, "mo-shared")
  db.get(models.ProjectGuestChat, shared.chat_id).shared_at = models.now_naive_utc()
  db.commit()
  (private.folder / "draft.md").write_text("never published\n")
  owners = _ws(db, project, "owner-stays")
  assert client.delete(f"/api/projects/{project}/members/{member}", headers=auth).status_code == 204
  assert [p.name for p in agent_workspaces.workspaces_root().iterdir()
          if p.name.startswith((private.chat_id, shared.chat_id, "."))] == []
  assert owners.folder.exists()
  db.expire_all()
  assert db.get(models.Chat, shared.chat_id).deleted_at is None  # the shared chat stays readable


def test_a_copy_a_run_is_still_using_goes_when_the_run_ends(client, auth, db):
  project, _mo = _project(client, auth)
  chat_id = _member_ws(db, project, "mo-ending").chat_id

  async def run():
    async with agent_workspaces.session(chat_id) as ws:
      await agent_workspaces.discard([chat_id])
      assert ws.folder.exists()
    return ws

  assert not asyncio.run(run()).folder.exists()
  assert chat_id not in agent_workspaces._discarding


def test_a_member_deleting_their_chat_deletes_its_copy(client, auth, db):
  project, mo = _project(client, auth)
  ws = _member_ws(db, project, "mo-deletes")
  home = _fill_home(ws.chat_id, 1)
  scratch = agent_scratch.scratch_for_chat(ws.chat_id)
  (scratch / "download").write_bytes(b"0" * 4096)
  assert client.delete(f"/api/projects/{project}/guest-chats/{ws.chat_id}", headers=mo).status_code == 204
  assert not ws.folder.parent.exists()
  # So deleting a chat makes room: what its agent kept elsewhere goes too.
  assert not home.exists() and not scratch.exists()


def test_deleting_a_chat_deletes_read_only_folders_too(client, auth, db):
  project, mo = _project(client, auth)
  ws = _member_ws(db, project, "mo-read-only")
  home = _fill_home(ws.chat_id, 1)
  scratch = agent_scratch.scratch_for_chat(ws.chat_id)
  (scratch / "download").write_bytes(b"0" * 4096)
  _fill(ws, "mod", 1)
  for folder in (ws.folder / "node_modules", home, scratch):
    os.chmod(folder, 0o555)  # as Go leaves its module cache
  assert client.delete(f"/api/projects/{project}/guest-chats/{ws.chat_id}", headers=mo).status_code == 204
  assert not home.exists() and not scratch.exists()
  for root in (agent_workspaces.workspaces_root(), scratch.parent):
    assert [entry.name for entry in root.iterdir() if ws.chat_id in entry.name] == []


def test_a_purged_chat_leaves_no_read_only_folder_behind(client, auth, db):
  from app import chat_retention
  project, _mo = _project(client, auth)
  ws = _member_ws(db, project, "mo-purged")
  home = _fill_home(ws.chat_id, 1)
  _fill(ws, "mod", 1)
  for folder in (ws.folder / "node_modules", home):
    os.chmod(folder, 0o555)
  chat_retention._purge_chat_storage(ws.chat_id)
  assert not ws.folder.parent.exists() and not home.parent.parent.exists()


# -- files a copy held before the scan could see them --------------------------------

_LOGO_RULES = "assets/*\n!assets/logo.png\n"


def _logo_project(client, auth, db):
  project, mo = _project(client, auth, files={".gitignore": _LOGO_RULES, "app.py": "x\n"})
  root = _root(db, project)
  (root / "assets").mkdir()
  (root / "assets" / "logo.png").write_bytes(b"project logo\n")
  (root / "assets" / "other.png").write_bytes(b"ignored\n")
  return project, mo, root


def _as_copied_under_rule_2(ws, logo: bytes) -> str:
  """Make ``ws`` what a copy made and synced under sharing rule 2 looks like:
  its scan never entered ``assets/``, so the agent's own logo there has no
  base."""
  (ws.folder / "assets").mkdir(exist_ok=True)
  (ws.folder / "assets" / "logo.png").write_bytes(logo)
  bases = agent_workspaces._read_bases(ws)
  bases.pop("assets/logo.png", None)
  agent_workspaces._write_bases(ws, bases)
  (ws.meta / "workspace.json").write_text(json.dumps({"project_id": ws.project_id, "sharing_rule": 2}))
  return ws.chat_id


def test_seeding_copies_a_file_included_inside_an_ignored_folder(client, auth, db):
  project, _mo, _root_dir = _logo_project(client, auth, db)
  ws = _ws(db, project, "agent-seed-logo")
  assert (ws.folder / "assets" / "logo.png").read_bytes() == b"project logo\n"
  assert not (ws.folder / "assets" / "other.png").exists()
  assert agent_workspaces._read_bases(ws)["assets/logo.png"] == _rev("project logo\n")


def test_a_divergent_file_the_earlier_scan_never_saw_survives_the_first_sync(client, auth, db):
  project, _mo, root = _logo_project(client, auth, db)
  chat_id = _as_copied_under_rule_2(_ws(db, project, "agent-rule2"), b"agent logo\n")
  ws = asyncio.run(agent_workspaces.prepare(chat_id))  # reopened after the upgrade
  report = _step(ws)
  _step(ws, take_in=False, builds=True)
  # Neither copy was made on the other: both stay as they are.
  assert (root / "assets" / "logo.png").read_bytes() == b"project logo\n"
  assert (ws.folder / "assets" / "logo.png").read_bytes() == b"agent logo\n"
  assert report.published == [] and report.incoming == []
  assert report.kept_private == ["assets/logo.png"] and report.shadowing == ["assets/logo.png"]
  assert not [row for row in _rows(db, project) if row.path == "assets/logo.png"]
  assert json.loads((ws.meta / "workspace.json").read_text())["sharing_rule"] == agent_workspaces.SHARING_RULE
  assert agent_workspaces._holds_unpublished(ws)
  # A deliberate edit in the copy publishes as usual.
  (ws.folder / "assets" / "logo.png").write_bytes(b"agent logo, edited\n")
  report = _step(ws)
  assert [o.path for o in report.published] == ["assets/logo.png"] and report.kept_private == []


def test_a_held_file_stays_private_while_an_ignore_rule_hides_it_for_a_while(client, auth, db):
  project, _mo, root = _logo_project(client, auth, db)
  chat_id = _as_copied_under_rule_2(_ws(db, project, "agent-rule2-hidden"), b"agent logo\n")
  ws = asyncio.run(agent_workspaces.prepare(chat_id))
  assert _step(ws).kept_private == ["assets/logo.png"]
  # The project ignores the logo for a while, then shares it again.
  (root / ".gitignore").write_text("assets/\n")
  report = _step(ws)
  assert report.published == [] and report.kept_private == ["assets/logo.png"]
  (root / ".gitignore").write_text(_LOGO_RULES)
  report = _step(ws)
  # The unchanged copy is still the agent's own: nothing of it reaches the project.
  assert report.published == [] and report.kept_private == ["assets/logo.png"]
  assert (root / "assets" / "logo.png").read_bytes() == b"project logo\n"
  assert (ws.folder / "assets" / "logo.png").read_bytes() == b"agent logo\n"
  assert not [row for row in _rows(db, project) if row.path == "assets/logo.png"]
  # An edit the agent makes publishes as usual.
  (ws.folder / "assets" / "logo.png").write_bytes(b"agent logo, edited\n")
  report = _step(ws)
  assert [o.path for o in report.published] == ["assets/logo.png"] and report.kept_private == []


def test_a_matching_file_the_earlier_scan_never_saw_is_agreed_without_publishing(client, auth, db):
  project, _mo, root = _logo_project(client, auth, db)
  chat_id = _as_copied_under_rule_2(_ws(db, project, "agent-rule2-same"), b"project logo\n")
  ws = asyncio.run(agent_workspaces.prepare(chat_id))
  report = _step(ws)
  assert report.published == [] and report.incoming == [] and report.kept_private == []
  assert agent_workspaces._read_bases(ws)["assets/logo.png"] == _rev("project logo\n")
  # Agreed, so the project's next version reaches the copy.
  (root / "assets" / "logo.png").write_bytes(b"project logo v2\n")
  assert "assets/logo.png" in _step(ws).incoming
  assert (ws.folder / "assets" / "logo.png").read_bytes() == b"project logo v2\n"


def test_a_copy_from_rule_2_still_publishes_what_rule_2_shared(client, auth, db):
  project, _mo, root = _logo_project(client, auth, db)
  ws = _ws(db, project, "agent-rule2-new")
  chat_id = _as_copied_under_rule_2(ws, b"agent logo\n")
  (ws.folder / "notes.md").write_text("new work\n")  # rule 2 published this
  ws = asyncio.run(agent_workspaces.prepare(chat_id))
  report = _step(ws)
  assert {o.path for o in report.published} == {"notes.md"}
  assert (root / "notes.md").read_text() == "new work\n"


# -- files an earlier reading of the .gitignore's star runs kept private -------------

@pytest.mark.parametrize("rule", [2, 3])
def test_a_draft_the_earlier_star_reading_ignored_stays_private_until_edited(client, auth, db, rule):
  # Before sharing rule 4, src/**.txt also hid src/archive/note.txt, so the
  # copy's own draft there was never published, and has no base.
  project, _mo = _project(client, auth, files={".gitignore": "src/**.txt\n", "app.py": "x\n"})
  root = _root(db, project)
  ws = _ws(db, project, f"agent-stars-{rule}")
  (ws.folder / "src" / "archive").mkdir(parents=True)
  (ws.folder / "src" / "archive" / "note.txt").write_text("private draft\n")
  (ws.folder / "src" / "new.md").write_text("new work\n")  # the earlier rule published this
  (ws.meta / "workspace.json").write_text(json.dumps({"project_id": ws.project_id, "sharing_rule": rule}))
  ws = asyncio.run(agent_workspaces.prepare(ws.chat_id))  # reopened after the upgrade
  report = _step(ws)
  assert [o.path for o in report.published] == ["src/new.md"]
  assert report.kept_private == ["src/archive/note.txt"]
  assert not (root / "src" / "archive" / "note.txt").exists()
  assert not [row for row in _rows(db, project) if row.path == "src/archive/note.txt"]
  assert json.loads((ws.meta / "workspace.json").read_text())["sharing_rule"] == agent_workspaces.SHARING_RULE
  # A deliberate edit in the copy publishes as usual.
  (ws.folder / "src" / "archive" / "note.txt").write_text("private draft, edited\n")
  report = _step(ws)
  assert [o.path for o in report.published] == ["src/archive/note.txt"] and report.kept_private == []
  assert (root / "src" / "archive" / "note.txt").read_text() == "private draft, edited\n"


@pytest.mark.parametrize("rule", [2, 3])
def test_a_draft_a_folder_rule_hid_at_the_upgrade_stays_private_once_visible(client, auth, db, rule):
  # At the upgrade the project also ignored src/archive/, so the first sync
  # never saw the copy's draft there. Dropping that rule later leaves
  # src/**.txt, which the earlier reading read as hiding the draft too.
  project, _mo = _project(client, auth, files={".gitignore": "src/archive/\nsrc/**.txt\n", "app.py": "x\n"})
  root = _root(db, project)
  ws = _ws(db, project, f"agent-hidden-{rule}")
  (ws.folder / "src" / "archive").mkdir(parents=True)
  (ws.folder / "src" / "archive" / "note.txt").write_text("private draft\n")
  (ws.folder / "src" / "archive" / "readme.md").write_text("shared once visible\n")
  (ws.meta / "workspace.json").write_text(json.dumps({"project_id": ws.project_id, "sharing_rule": rule}))
  ws = asyncio.run(agent_workspaces.prepare(ws.chat_id))  # reopened after the upgrade
  report = _step(ws)
  assert report.published == [] and report.kept_private == []
  assert json.loads((ws.meta / "workspace.json").read_text())["sharing_rule"] == agent_workspaces.SHARING_RULE
  (root / ".gitignore").write_text("src/**.txt\n")
  report = _step(ws)
  # The earlier rule would have published the readme now, never the draft.
  assert [o.path for o in report.published] == ["src/archive/readme.md"]
  assert report.kept_private == ["src/archive/note.txt"]
  assert not (root / "src" / "archive" / "note.txt").exists()
  assert not [row for row in _rows(db, project) if row.path == "src/archive/note.txt"]
  assert _step(ws).published == []  # and stays private
  # A deliberate edit in the copy publishes as usual.
  (ws.folder / "src" / "archive" / "note.txt").write_text("private draft, edited\n")
  report = _step(ws)
  assert [o.path for o in report.published] == ["src/archive/note.txt"] and report.kept_private == []
  assert (root / "src" / "archive" / "note.txt").read_text() == "private draft, edited\n"
  assert _step(ws).published == []


# What was hidden at an upgrade, by the sharing rule the copy was made under:
# the .gitignore then and later, and a folder that rule kept private to the copy.
_HIDDEN_AT_UPGRADE = [
  (1, "build/\n", "", "build"),
  (1, "data/\n", "", "data"),
  (2, "src/archive/\nsrc/**.txt\n", "src/**.txt\n", "src/archive"),
  (3, "src/archive/\nsrc/**.txt\n", "src/**.txt\n", "src/archive"),
]


def _upgraded_while_hidden(client, auth, db, rule, ignored, folder, drafts=()):
  """A copy made under ``rule``, brought up to the current one while the
  project ignored ``folder``, where the copy holds ``drafts`` (name -> text)."""
  project, _mo = _project(client, auth, files={".gitignore": ignored, "page.txt": "shared page\n", "app.py": "x\n"})
  ws = _ws(db, project, f"agent-after-{rule}")
  (ws.folder / folder).mkdir(parents=True)
  for name, text in dict(drafts).items():
    (ws.folder / folder / name).write_text(text)
  made_under = {"sharing_rule": rule} if rule > 1 else {}  # rule 1 recorded none
  (ws.meta / "workspace.json").write_text(json.dumps({"project_id": ws.project_id, **made_under}))
  ws = asyncio.run(agent_workspaces.prepare(ws.chat_id))  # reopened after the upgrade
  report = _step(ws)
  assert report.published == [] and report.kept_private == []
  assert json.loads((ws.meta / "workspace.json").read_text())["sharing_rule"] == agent_workspaces.SHARING_RULE
  return _root(db, project), ws


@pytest.mark.parametrize("rule, ignored, later, folder", _HIDDEN_AT_UPGRADE)
def test_a_shared_file_moved_after_the_upgrade_moves_in_the_project_too(client, auth, db, rule, ignored, later, folder):
  # Taking it for an old draft would publish only its removal.
  root, ws = _upgraded_while_hidden(client, auth, db, rule, ignored, folder)
  (root / ".gitignore").write_text(later)
  _step(ws)
  (ws.folder / "page.txt").rename(ws.folder / folder / "page.txt")
  report = _step(ws)
  assert report.kept_private == [] and not (root / "page.txt").exists()
  assert (root / folder / "page.txt").read_text() == "shared page\n"
  assert _step(ws).published == []


@pytest.mark.parametrize("rule, ignored, later, folder", _HIDDEN_AT_UPGRADE)
def test_a_file_made_after_the_upgrade_publishes_where_drafts_were_hidden(client, auth, db, rule, ignored, later, folder):
  root, ws = _upgraded_while_hidden(client, auth, db, rule, ignored, folder, {
    "draft.txt": "private draft\n", "rewritten.txt": "another draft\n"})
  # Made or rewritten while the folder is still ignored, and once it no longer is.
  (ws.folder / folder / "early.txt").write_text("new work\n")
  (ws.folder / folder / "rewritten.txt").write_text("a draft no more\n")
  (root / ".gitignore").write_text(later)
  (ws.folder / folder / "late.txt").write_text("new work too\n")
  report = _step(ws)
  assert {o.path for o in report.published} == {f"{folder}/{name}.txt" for name in ("early", "late", "rewritten")}
  assert report.kept_private == [f"{folder}/draft.txt"] and not (root / folder / "draft.txt").exists()


@pytest.mark.parametrize("rule, ignored, later, folder", _HIDDEN_AT_UPGRADE)
@pytest.mark.parametrize("draft", ["private draft\n", "shared page\n"])
def test_a_shared_file_moved_onto_an_old_draft_is_not_lost(client, auth, db, rule, ignored, later, folder, draft):
  # Also when the draft held the very text the project already shares.
  root, ws = _upgraded_while_hidden(client, auth, db, rule, ignored, folder, {"page.txt": draft})
  (ws.folder / "page.txt").replace(ws.folder / folder / "page.txt")
  (root / ".gitignore").write_text(later)
  report = _step(ws)
  assert report.kept_private == [] and not (root / "page.txt").exists()
  assert (root / folder / "page.txt").read_text() == "shared page\n"


@pytest.mark.parametrize("missed", ["unreadable", "past the file cap"])
def test_a_hidden_file_the_upgrade_could_not_look_at_may_still_be_a_draft(client, auth, db, monkeypatch, missed):
  from app import project_scan
  drafts = {"draft.txt": "private draft\n", "other.txt": "another draft\n"}
  with monkeypatch.context() as patch:
    if missed == "unreadable":
      read = project_scan.workspace_files.file_revision

      def unreadable(target):
        if target.name in drafts:
          raise PermissionError(target)
        return read(target)
      patch.setattr(project_scan.workspace_files, "file_revision", unreadable)
    else:
      patch.setattr(project_scan, "MAX_TRACKED_FILES", 3)  # the three files the project shares
    root, ws = _upgraded_while_hidden(client, auth, db, 1, "build/\n", "build", drafts)
  (root / ".gitignore").write_text("")
  (ws.folder / "page.txt").rename(ws.folder / "build" / "page.txt")
  report = _step(ws)
  assert report.kept_private == ["build/draft.txt", "build/other.txt"]
  assert not (root / "build" / "draft.txt").exists()
  # A shared file moved there is still not taken for one: the project has its text.
  assert (root / "build" / "page.txt").read_text() == "shared page\n" and not (root / "page.txt").exists()
  (ws.folder / "build" / "draft.txt").write_text("private draft, edited\n")
  report = _step(ws)
  assert [o.path for o in report.published] == ["build/draft.txt"] and report.kept_private == ["build/other.txt"]


# -- what the agent is told ----------------------------------------------------------

def _run_once(ws, work=lambda: None, *, starts=True) -> str | None:
  """One agent run around ``work``: what it opens with. ``starts=False``: the
  turn ended before the model got its first message."""
  async def run():
    async with agent_workspaces.session(ws.chat_id):
      opening = agent_workspaces.opening_note(ws.chat_id)
      if starts:
        await agent_workspaces.opening_read(ws.chat_id)
      await asyncio.to_thread(work)
      return opening
  return asyncio.run(run())


def _save(client, who, project, path, text, base):
  saved = client.put(f"/api/projects/{project}/file?path={path}", headers=who, json={
    "content": text, "expected_revision": _rev(base) if base is not None else None,
    "opened_revision": _rev(base) if base is not None else None,
  })
  assert saved.status_code == 200, saved.text


def test_a_run_opens_with_what_others_changed_since_the_last_one_and_who(client, auth, db):
  project, mo = _project(client, auth, files={"menu.txt": "soup\n", "old.txt": "old\n", "name.txt": "a name\n"})
  ws = _ws(db, project, "opening")
  assert _run_once(ws) is None  # nothing happened: no note
  _save(client, mo, project, "menu.txt", "stew\n", "soup\n")
  assert client.delete(f"/api/projects/{project}/file?path=old.txt", headers=mo).status_code == 200
  assert client.post(f"/api/projects/{project}/move", headers=mo, json={
    "from_path": "name.txt", "to_path": "title.txt"}).status_code == 200
  opening = _run_once(ws)
  assert '"menu.txt" (by "Mo")' in opening
  assert 'gone from your workspace: "name.txt" (by "Mo", now "title.txt"), "old.txt" (by "Mo").' in opening
  assert _run_once(ws) is None


def test_the_agent_whose_lines_were_replaced_is_told_once(client, auth, db):
  project, mo = _project(client, auth, files={"menu.txt": "soup\n"})
  ws = _ws(db, project, "replaced")
  _run_once(ws, lambda: (ws.folder / "menu.txt").write_text("the agent's\n"))
  # Mo typed on the version before the agent's: the newer edit stands.
  current = client.get(f"/api/projects/{project}/file?path=menu.txt", headers=mo).json()["revision"]
  assert client.put(f"/api/projects/{project}/file?path=menu.txt", headers=mo, json={
    "content": "Mo's\n", "expected_revision": current, "opened_revision": _rev("soup\n"),
  }).status_code == 200
  assert len(_clashes(db, project)) == 1
  opening = _run_once(ws)
  assert "A newer edit replaced lines you or the person you work for wrote: \"menu.txt\" (by \"Mo\")" in opening
  _save(client, mo, project, "menu.txt", "Mo's\nmore\n", "Mo's\n")
  assert "replaced lines" not in _run_once(ws)


def test_files_made_in_a_copy_that_are_never_shared_are_named_with_the_reason_once(client, auth, db):
  project, _mo = _project(client, auth, files={".gitignore": "build/\nlocal.key\n", "app.py": "x\n"})
  ws = _ws(db, project, "left-out")
  told = []

  def work():
    for path in (".env.example", "credentials/readme.txt", "server.pem", "report: final.txt", "artifacts/result.txt",
                 "node_modules/a/index.js", "build/out.js", "local.key", "kept.txt"):
      (ws.folder / path).parent.mkdir(parents=True, exist_ok=True)
      (ws.folder / path).write_text("text\n")
    (ws.folder / "latest").symlink_to("kept.txt")
    told.extend(asyncio.run(agent_workspaces.step_note(ws.chat_id)) or "" for _ in range(2))
  _run_once(ws, work)
  first, second = told
  assert first.split("never in the project: ")[1].split(". Nobody")[0] == (
    '"latest" (links are not shared); ".env.example", "credentials/", "server.pem" (names like these hold keys or '
    'passwords); "artifacts/" (Möbius fills artifacts/ itself); "report: final.txt" (names with : or \\ are not shared)'
  )
  assert "never in the project" not in second
  assert _run_once(ws) is None  # nor at every later turn
  assert (_root(db, project) / "kept.txt").exists() and not (_root(db, project) / ".env.example").exists()


def test_an_edit_that_followed_a_rename_says_where_it_is_now(client, auth, db):
  project, mo = _project(client, auth, files={"menu.txt": "soup\nbread\ncake\n"})
  ws = _ws(db, project, "renamed")
  assert client.post(f"/api/projects/{project}/move", headers=mo, json={
    "from_path": "menu.txt", "to_path": "food.txt"}).status_code == 200
  (ws.folder / "menu.txt").write_text("soup\nbread\ncake\ntea\n")
  report = _step(ws)
  assert 'in the renamed file: "food.txt" (was "menu.txt")' in report.note()
  assert (_root(db, project) / "food.txt").read_text().endswith("tea\n")


def _note_after(ws, work, **kwargs) -> str:
  """What the agent of a running turn is told after a command that did
  ``work``: asked on the run's own loop, as the server does, since its watcher
  may hold the copy's lock."""
  async def run():
    async with agent_workspaces.session(ws.chat_id):
      await agent_workspaces.opening_read(ws.chat_id)
      await asyncio.to_thread(work)
      return await agent_workspaces.step_note(ws.chat_id, **kwargs)
  return asyncio.run(run())


@pytest.mark.parametrize("members_agent", [False, True])
def test_after_a_combined_edit_the_other_person_is_named_not_the_agent(client, auth, db, monkeypatch, members_agent):
  project, mo = _project(client, auth)
  ws = _ws(db, project, "combined")
  if members_agent:
    # Mo's own typing and the agent in Mo's own chat are logged as one person.
    member = db.query(models.ProjectMember).filter_by(project_id=project).one()
    found = agent_workspaces._shared_project(ws.chat_id)
    monkeypatch.setattr(agent_workspaces, "_shared_project", lambda _id: (*found[:2], "Mo", f"member:{member.id}", member.joined_at))

  def work():
    _save(client, mo, project, "app.py", FILE.replace("five", "five by Mo"), FILE)
    (ws.folder / "app.py").write_text(FILE.replace("one", "ONE"))
    # Published by the watcher while the command ran.
    background = asyncio.run(agent_workspaces.step(agent_workspaces.active(ws.chat_id), take_in=False))
    assert [o.result for o in background.published] == [pm.MERGED]
  assert 'now updated in your workspace: "app.py" (by "Mo")' in _note_after(ws, work)
  assert (ws.folder / "app.py").read_text() == FILE.replace("one", "ONE").replace("five", "five by Mo")


def test_an_edit_combined_into_a_renamed_file_names_who_changed_it(client, auth, db):
  project, mo = _project(client, auth)
  ws = _ws(db, project, "combined-move")

  def work():
    _save(client, mo, project, "app.py", FILE.replace("five", "five by Mo"), FILE)
    (ws.folder / "app.py").rename(ws.folder / "main.py")
    (ws.folder / "main.py").write_text(FILE.replace("one", "ONE"))
  assert 'now updated in your workspace: "main.py" (by "Mo")' in _note_after(ws, work)


def test_lines_replaced_while_the_agent_wrote_its_last_reply_are_told_at_the_next_turn(client, auth, db):
  project, mo = _project(client, auth, files={"menu.txt": "soup\n"})
  ws = _ws(db, project, "last-reply")

  def work():
    (ws.folder / "menu.txt").write_text("the agent's\n")
    asyncio.run(agent_workspaces.step_note(ws.chat_id))  # its last command
    _replace_from(client, mo, project, "menu.txt", "Mo's\n", opened="soup\n")
  _run_once(ws, work)
  assert 'A newer edit replaced lines you or the person you work for wrote: "menu.txt" (by "Mo")' in _run_once(ws)
  assert _run_once(ws) is None


def _replace_from(client, who, project, path, text, opened):
  """Save ``text``, typed on the older version ``opened``."""
  current = client.get(f"/api/projects/{project}/file?path={path}", headers=who).json()["revision"]
  saved = client.put(f"/api/projects/{project}/file?path={path}", headers=who, json={
    "content": text, "expected_revision": current, "opened_revision": _rev(opened),
  })
  assert saved.status_code == 200, saved.text


def test_lines_replaced_before_a_copy_was_made_are_no_news_to_it(client, auth, db):
  project, mo = _project(client, auth, files={"menu.txt": "soup\n"})
  _save(client, auth, project, "menu.txt", "the owner's\n", "soup\n")
  _replace_from(client, mo, project, "menu.txt", "Mo's\n", opened="soup\n")
  assert len(_clashes(db, project)) == 1
  ws = _ws(db, project, "later-copy")
  _save(client, mo, project, "menu.txt", "Mo's\nmore\n", "Mo's\n")
  opening = _run_once(ws)
  assert '"menu.txt" (by "Mo")' in opening and "replaced lines" not in opening


def test_an_opening_the_model_never_got_is_said_at_the_next_turn(client, auth, db):
  project, mo = _project(client, auth, files={"menu.txt": "soup\n", "list.txt": "eggs\n"})
  ws = _ws(db, project, "never-started")
  _run_once(ws, lambda: (ws.folder / ".env").write_text("key\n"))
  _save(client, mo, project, "menu.txt", "stew\n", "soup\n")
  assert '"menu.txt" (by "Mo")' in _run_once(ws, starts=False)
  _save(client, mo, project, "list.txt", "milk\n", "eggs\n")
  opening = _run_once(ws)
  assert '"list.txt" (by "Mo"), "menu.txt" (by "Mo")' in opening
  assert 'never in the project: ".env"' in opening
  assert _run_once(ws) is None


def test_an_opening_counts_as_read_once_the_agent_runs_a_command(client, auth, db):
  project, mo = _project(client, auth, files={"menu.txt": "soup\n"})
  ws = _ws(db, project, "read-by-command")
  _run_once(ws)
  _save(client, mo, project, "menu.txt", "stew\n", "soup\n")
  told = []
  opening = _run_once(ws, lambda: told.append(asyncio.run(agent_workspaces.step_note(ws.chat_id))), starts=False)
  assert '"menu.txt"' in opening and told == [None]
  assert _run_once(ws) is None


def test_a_note_its_hook_stopped_waiting_for_is_said_after_the_next_command(client, auth, db, monkeypatch):
  project, mo = _project(client, auth, files={"menu.txt": "soup\n"})
  ws = _ws(db, project, "slow-hook")
  taken_in = agent_workspaces._news

  def work():
    _save(client, mo, project, "menu.txt", "stew\n", "soup\n")
    (ws.folder / "server.pem").write_text("key\n")
    with monkeypatch.context() as slow:
      def time_ends_here(*args):
        slow.setattr(agent_workspaces, "_out_of_time", lambda until: True)
        return taken_in(*args)
      slow.setattr(agent_workspaces, "_news", time_ends_here)
      asyncio.run(agent_workspaces.step_note(ws.chat_id, until=time.monotonic() + 60))
  note = _note_after(ws, work)
  assert (ws.folder / "menu.txt").read_text() == "stew\n"
  assert '"menu.txt" (by "Mo")' in note and 'never in the project: "server.pem"' in note
  assert _run_once(ws) is None


def _in_the_background(landed) -> None:
  """Let the run's own watcher publish until ``landed()``."""
  deadline = time.monotonic() + 20
  while not landed():
    assert time.monotonic() < deadline, "the watcher never published it"
    time.sleep(0.02)


def _rename_menu(client, who, project):
  assert client.post(f"/api/projects/{project}/move", headers=who, json={
    "from_path": "menu.txt", "to_path": "food.txt"}).status_code == 200


_FOLLOWED = 'in the renamed file: "food.txt" (was "menu.txt")'


def test_a_rename_a_background_publish_followed_is_said_after_the_command(client, auth, db, monkeypatch):
  project, mo = _project(client, auth, files={"menu.txt": "soup\nbread\ncake\n"})
  ws, root = _ws(db, project, "background-rename"), _root(db, project)
  monkeypatch.setattr(agent_workspaces, "BACKGROUND_PUBLISH_SECS", 0.05)

  def work():
    _rename_menu(client, mo, project)
    (ws.folder / "menu.txt").write_text("soup\nbread\ncake\ntea\n")
    _in_the_background(lambda: (ws.folder / "food.txt").exists())
    assert (root / "food.txt").read_text().endswith("tea\n")
  assert _FOLLOWED in _note_after(ws, work)
  assert _run_once(ws) is None


def test_a_rename_the_turns_last_publish_followed_is_said_at_the_next_turn(client, auth, db):
  project, mo = _project(client, auth, files={"menu.txt": "soup\nbread\ncake\n"})
  ws = _ws(db, project, "last-rename")

  def work():
    _rename_menu(client, mo, project)
    (ws.folder / "menu.txt").write_text("soup\nbread\ncake\ntea\n")
  _run_once(ws, work)
  assert _FOLLOWED in _run_once(ws)
  assert _run_once(ws) is None


def test_reading_the_opening_keeps_what_a_background_publish_found_after_it(client, auth, db):
  """Also who changed a file the opening named: the copy's own combined
  publish, landed since, must not make the next note name the agent."""
  project, mo = _project(client, auth, files={"app.py": FILE, "menu.txt": "soup\nbread\ncake\n"})
  ws = _ws(db, project, "after-opening")
  _run_once(ws)
  by_mo = FILE.replace("five", "five by Mo")
  _save(client, mo, project, "app.py", by_mo, FILE)
  told = []

  def work():  # the turn's first command: only its end says that the opening was read
    _save(client, mo, project, "app.py", by_mo.replace("four", "four by Mo"), by_mo)
    _rename_menu(client, mo, project)
    (ws.folder / "app.py").write_text(by_mo.replace("one", "ONE"))
    (ws.folder / "menu.txt").write_text("soup\nbread\ncake\ntea\n")
    running = agent_workspaces.active(ws.chat_id)
    asyncio.run(agent_workspaces.step(running, take_in=False))
    told.append(asyncio.run(agent_workspaces.step_note(ws.chat_id)))
  assert '"app.py" (by "Mo")' in _run_once(ws, work, starts=False)
  assert _FOLLOWED in told[0]
  assert "Combined with others' edits: \"app.py\"" in told[0]
  assert 'now updated in your workspace: "app.py" (by "Mo")' in told[0]
  assert _run_once(ws) is None


def test_a_turn_stopped_while_a_hook_takes_changes_in_hears_of_them_at_the_next_one(client, auth, db, monkeypatch):
  import threading
  project, mo = _project(client, auth, files={"menu.txt": "soup\n"})
  ws = _ws(db, project, "stopped-hook")
  _run_once(ws)
  taking, go_on, take_in = threading.Event(), threading.Event(), agent_workspaces._take_in

  def slow_take_in(*args):
    taking.set()
    assert go_on.wait(20)
    return take_in(*args)

  async def run():
    async with agent_workspaces.session(ws.chat_id):
      await agent_workspaces.opening_read(ws.chat_id)
      await asyncio.to_thread(_save, client, mo, project, "menu.txt", "stew\n", "soup\n")
      monkeypatch.setattr(agent_workspaces, "_take_in", slow_take_in)
      hook = asyncio.create_task(agent_workspaces.step_note(ws.chat_id))
      assert await asyncio.to_thread(taking.wait, 20)
      hook.cancel()
      await asyncio.sleep(0)
      go_on.set()
      with pytest.raises(asyncio.CancelledError):
        await hook
  asyncio.run(run())
  assert (ws.folder / "menu.txt").read_text() == "stew\n"
  assert '"menu.txt" (by "Mo")' in _run_once(ws)
  assert _run_once(ws) is None


def test_two_commands_ending_together_say_a_change_once(client, auth, db):
  project, mo = _project(client, auth, files={"menu.txt": "soup\n"})
  ws = _ws(db, project, "two-commands")

  async def run():
    async with agent_workspaces.session(ws.chat_id):
      await agent_workspaces.opening_read(ws.chat_id)
      await asyncio.to_thread(_save, client, mo, project, "menu.txt", "stew\n", "soup\n")
      running = agent_workspaces.active(ws.chat_id)
      first, second = await agent_workspaces.step(running), await agent_workspaces.step(running)
      return [agent_workspaces._note(running, report, None) for report in (second, first)]
  second, first = asyncio.run(run())
  assert '"menu.txt" (by "Mo")' in second and first is None


def test_a_file_whose_name_is_not_text_is_named_and_never_stops_a_turn(client, auth, db):
  """Git allows such a name, so a pull can bring one in; no change row can hold it."""
  project, _mo = _project(client, auth, files={"menu.txt": "soup\n"})
  opened, running = _ws(db, project, "odd-name-opening"), _ws(db, project, "odd-name-command")
  _run_once(opened)
  odd = os.path.join(os.fsencode(_root(db, project)), b"caf\xe9.txt")

  def pull():
    with open(odd, "wb") as file:
      file.write(b"coffee\n")
  note = _note_after(running, pull)
  assert 'now updated in your workspace: "caf?.txt".' in note
  assert 'now updated in your workspace: "caf?.txt".' in _run_once(opened)
  assert os.path.exists(os.path.join(os.fsencode(opened.folder), b"caf\xe9.txt"))
  assert _run_once(opened) is None
  os.unlink(odd)
  assert 'gone from your workspace: "caf?.txt".' in _run_once(opened)
  assert _run_once(opened) is None


def test_a_stopped_turn_holds_the_copy_until_the_notes_state_is_written(client, auth, db, monkeypatch):
  import threading
  project, mo = _project(client, auth, files={"menu.txt": "soup\n"})
  ws = _ws(db, project, "stopped-note")
  _run_once(ws)
  _save(client, mo, project, "menu.txt", "stew\n", "soup\n")
  writing, go_on, mark = threading.Event(), threading.Event(), agent_workspaces._mark_told

  def slow_mark(*args):
    writing.set()
    assert go_on.wait(20)
    mark(*args)
  monkeypatch.setattr(agent_workspaces, "_mark_told", slow_mark)

  async def run():
    async with agent_workspaces.session(ws.chat_id) as running:
      reading = asyncio.create_task(agent_workspaces.opening_read(ws.chat_id))
      assert await asyncio.to_thread(writing.wait, 20)
      reading.cancel()
      await asyncio.sleep(0.05)
      held = running.lock.locked()
      go_on.set()
      with pytest.raises(asyncio.CancelledError):
        await reading
      return held
  assert asyncio.run(run())
  assert _run_once(ws) is None


def test_a_member_is_never_told_the_title_of_the_owners_chat(client, auth, db):
  """Neither from a new record nor from one saved with the title."""
  title = "Firing Mo next week"
  project, mo = _project(client, auth, files={"menu.txt": "soup\n"})
  owners = _ws(db, project, "private", title=title)
  _save(client, mo, project, "menu.txt", "Mo's\n", "soup\n")
  (owners.folder / "menu.txt").write_text("the agent's\n")
  _step(owners)
  [clash] = _clashes(db, project)
  assistant = f"{db.query(models.Owner).first().username}’s assistant"
  assert clash.kept_by == assistant

  def shown():
    [note] = client.get(f"/api/projects/{project}/clashes", headers=mo).json()["notes"]
    return note["kept_by"]
  assert shown() == assistant
  db.query(models.ProjectEditClash).filter_by(id=clash.id).update({"kept_by": title})
  db.commit()
  assert shown() == db.query(models.Owner).first().username


def _reclaimed(db, project, chat_id):
  """A chat that had a turn, whose copy was reclaimed since."""
  from app.chat_writer import create_chat
  db.add(create_chat(id=chat_id, title="Agent", project_id=project, messages=[
    {"role": "user", "content": "Read app.py."}, {"role": "assistant", "content": "Done."},
  ]))
  db.commit()
  ws = asyncio.run(agent_workspaces.prepare(chat_id))
  _run_once(ws)
  past = time.time() - 3600
  os.utime(ws.meta / "workspace.json", (past, past))
  assert asyncio.run(agent_workspaces.reclaim_idle(60)) > 0
  return ws


def test_a_chat_whose_idle_copy_was_reclaimed_is_told_to_read_again(client, auth, db):
  project, _mo = _project(client, auth)
  ws = _reclaimed(db, project, f"reclaimed-{project[:8]}")
  assert "copy was made anew" in _run_once(ws, starts=False)
  assert "copy was made anew" in _run_once(ws)
  assert _run_once(ws) is None
  assert _run_once(_ws(db, project, "first-turn")) is None  # it read nothing before


def test_a_new_copy_finished_after_stop_is_still_said_to_be_new(client, auth, db, monkeypatch):
  project, _mo = _project(client, auth)
  ws = _reclaimed(db, project, f"stopped-copy-{project[:8]}")
  begun, go = _held_copies(monkeypatch)

  async def stop():
    stopped = asyncio.create_task(agent_workspaces.prepare(ws.chat_id))
    await _until(lambda: begun)
    stopped.cancel()
    go.set()
    await agent_workspaces.copying_ended(ws.chat_id)
  asyncio.run(stop())
  assert "copy was made anew" in _run_once(ws)
  assert len(begun) == 1
