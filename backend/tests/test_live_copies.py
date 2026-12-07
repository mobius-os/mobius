"""A collaborator invited by @handle works in a live copy on their own Möbius.

Both Möbius instances are this one test server. The inviting owner's project
and the invitee's live copy are two projects here; every outbound peer request
(invitation delivery, /check, redeem, and the copy's sync through the
collaborator API with its project-only token) is looped back into the app.
Sync passes are driven directly with ``sync_once``.
"""
from __future__ import annotations

import asyncio
import os
from pathlib import Path
from urllib.parse import urlsplit

import httpx
import pytest

from app import live_copy_sync, models, project_versions
from app.config import get_settings
from app.routes import project_handle_invites as invites
from app.routes.projects import _project_root

HOST = "ana.example"


@pytest.fixture
def peers(client, monkeypatch):
  monkeypatch.setattr(get_settings(), "frontend_origin", f"https://{HOST}")
  directory = {"ana": [HOST], "bob": [HOST]}
  state = {"me": "ana", "calls": [], "offline": False}

  async def resolve(_db, _owner_id, handle):
    return directory[handle]

  async def own_handle(_db, _owner):
    return state["me"]

  async def federation(method, url, *, json=None, content=None, params=None, headers=None,
                       response_format="json", **_):
    parts = urlsplit(url)
    state["calls"].append((method, parts.path, dict(params or {})))
    if parts.netloc != HOST or state["offline"]:
      raise httpx.ConnectError("unreachable")
    if parts.path.endswith("/inbox"):
      state["me"] = "bob"
    try:
      return client.request(method, parts.path, params=params, json=json, content=content, headers=headers)
    finally:
      if parts.path.endswith("/inbox"):
        state["me"] = "ana"

  monkeypatch.setattr(invites, "resolve_handle_hosts", resolve)
  monkeypatch.setattr(invites, "owner_handle", own_handle)
  monkeypatch.setattr(invites, "federation_request", federation)
  monkeypatch.setattr(live_copy_sync, "federation_request", federation)
  invites.inbox_limiter.reset()
  live_copy_sync._runtimes.clear()
  return state


def _write(client, headers, project_id, path, content, expected=None):
  response = client.put(
    f"/api/projects/{project_id}/file", params={"path": path}, headers=headers,
    json={"content": content, "expected_revision": expected, "opened_revision": expected},
  )
  assert response.status_code == 200, response.text
  return response.json()["revision"]


def _root(db, project_id) -> Path:
  return _project_root(db.get(models.Project, project_id))


def sync(project_id, *, sweep=False):
  return asyncio.run(live_copy_sync.sync_once(project_id, sweep=sweep))


@pytest.fixture
def shared(client, auth, db, peers):
  """Ana's project shared with @bob, accepted into a live copy."""
  project = client.post("/api/projects", headers=auth, json={"name": "Garden", "template_id": "blank"}).json()
  _write(client, auth, project["id"], "notes.txt", "one\ntwo\nthree\n")
  _write(client, auth, project["id"], "src/app.js", "console.log('hi')\n")
  _write(client, auth, project["id"], ".env", "SECRET=1\n")
  _write(client, auth, project["id"], ".mobius/memory.md", "# Memory\n")
  sent = client.post("/api/project-invites/send", headers=auth, json={
    "project_id": project["id"], "handle": "@bob", "role": "editor",
  })
  assert sent.status_code == 200, sent.text
  invite = client.get("/api/project-invites", headers=auth).json()[0]
  assert invite["live_copy"] is True and invite["local_project_id"] is None
  peers["me"] = "bob"
  accepted = client.post(f"/api/project-invites/{invite['id']}/accept", headers=auth)
  assert accepted.status_code == 200, accepted.text
  body = accepted.json()
  assert body["local_project_id"] and body["live_copy_error"] is None
  member = db.query(models.ProjectMember).filter_by(project_id=project["id"]).one()
  return {"remote": project["id"], "local": body["local_project_id"], "invite": invite["id"], "member": member.id}


def _remote_changes(db, project_id):
  db.expire_all()
  return db.query(models.ProjectChange).filter_by(project_id=project_id).order_by(models.ProjectChange.id).all()


# -- starting a copy -------------------------------------------------------------

def test_accepting_makes_a_local_project_holding_a_snapshot_of_the_shared_files(client, auth, db, shared):
  local = db.get(models.Project, shared["local"])
  assert local is not None and local.name == "Garden"
  assert local.template_snapshot_json["live_copy"] == {"from_handle": "ana"}
  root = _root(db, shared["local"])
  assert (root / "notes.txt").read_text() == "one\ntwo\nthree\n"
  assert (root / "src/app.js").read_text() == "console.log('hi')\n"
  # Project knowledge travels; credentials never do.
  assert (root / ".mobius/memory.md").read_text() == "# Memory\n"
  assert not (root / ".env").exists()
  link = db.get(models.ProjectLiveCopy, shared["local"])
  assert link.remote_project_id == shared["remote"] and link.cursor is not None
  # The listing now points at the copy, and opening it again reuses it.
  listed = client.get("/api/project-invites", headers=auth).json()[0]
  assert listed["local_project_id"] == shared["local"]
  opened = client.post(f"/api/project-invites/{shared['invite']}/open", headers=auth).json()
  assert opened["local_project_id"] == shared["local"]
  assert db.query(models.ProjectLiveCopy).count() == 1
  status = client.get(f"/api/live-copies/{shared['local']}", headers=auth).json()
  assert status["from_handle"] == "ana" and status["state"] in ("syncing", "connected")


def test_the_token_never_appears_in_live_copy_views(client, auth, db, shared):
  token = invites._unseal(db.get(models.ReceivedProjectInvite, shared["invite"]).access_token_sealed)
  for url in (f"/api/live-copies/{shared['local']}", "/api/project-invites", f"/api/projects/{shared['local']}"):
    assert token not in client.get(url, headers=auth).text


def test_a_sender_without_live_copies_keeps_the_hosted_workspace(client, auth, db, peers, monkeypatch):
  monkeypatch.setattr(invites, "offered_features", lambda: [])
  project = client.post("/api/projects", headers=auth, json={"name": "Old", "template_id": "blank"}).json()
  client.post("/api/project-invites/send", headers=auth, json={"project_id": project["id"], "handle": "@bob"})
  invite = client.get("/api/project-invites", headers=auth).json()[0]
  assert invite["live_copy"] is False
  before = db.query(models.Project).count()
  accepted = client.post(f"/api/project-invites/{invite['id']}/accept", headers=auth).json()
  assert accepted["local_project_id"] is None
  assert accepted["open_url"].startswith(f"https://{HOST}/shared/project/{project['id']}#access=")
  assert db.query(models.Project).count() == before
  assert client.post(f"/api/project-invites/{invite['id']}/open", headers=auth).json()["url"].startswith("https://")


# -- pulling ----------------------------------------------------------------------

def test_an_edit_in_the_shared_project_reaches_the_copy(client, auth, db, shared):
  _write(client, auth, shared["remote"], "notes.txt", "one\nTWO\nthree\n",
         project_versions.revision_of(b"one\ntwo\nthree\n"))
  _write(client, auth, shared["remote"], "docs/new.md", "# New\n")
  outcome = sync(shared["local"])
  assert outcome.state == "connected" and outcome.moved == 2
  root = _root(db, shared["local"])
  assert (root / "notes.txt").read_text() == "one\nTWO\nthree\n"
  assert (root / "docs/new.md").read_text() == "# New\n"
  # Open views of the copy hear about it like any collaborator edit.
  announced = [(row.path, row.actor_key) for row in _remote_changes(db, shared["local"])]
  # ...credited to the person who made the edit there, never to a generic actor.
  assert ("notes.txt", "remote:owner") in announced
  # Nothing was echoed back as a new edit of the shared project.
  assert not [row for row in _remote_changes(db, shared["remote"]) if row.actor_key.startswith("member:")]


def test_an_owner_agent_editing_files_directly_reaches_the_copy_by_sweep(client, auth, db, shared):
  from app.project_activity import append_project_change
  (_root(db, shared["remote"]) / "notes.txt").write_text("agent wrote this\n")
  append_project_change(db, project_id=shared["remote"], kind="agent_run_completed", path=None,
                        actor_key="agent:x", display_name="Project agent")
  db.commit()
  sync(shared["local"])
  assert (_root(db, shared["local"]) / "notes.txt").read_text() == "agent wrote this\n"


# -- pushing ----------------------------------------------------------------------

def test_a_local_edit_reaches_the_shared_project_credited_to_the_member(client, auth, db, peers, shared):
  root = _root(db, shared["local"])
  (root / "notes.txt").write_text("one\ntwo\nthree\nfour\n")
  (root / "src/new.py").write_text("print(1)\n")
  outcome = sync(shared["local"])
  assert outcome.moved == 2
  remote = _root(db, shared["remote"])
  assert (remote / "notes.txt").read_text() == "one\ntwo\nthree\nfour\n"
  assert (remote / "src/new.py").read_text() == "print(1)\n"
  edits = [row for row in _remote_changes(db, shared["remote"]) if row.path in ("notes.txt", "src/new.py")]
  assert {row.actor_key for row in edits[-2:]} == {f"member:{shared['member']}"}
  # Its own echo in the change log is recognised without downloading again.
  peers["calls"].clear()
  assert sync(shared["local"]).moved == 0
  assert not [call for call in peers["calls"] if call[0] == "GET" and call[1].endswith("/file")]


def test_ignored_dependencies_and_build_output_stay_local(client, auth, db, shared):
  root = _root(db, shared["local"])
  (root / ".gitignore").write_text("*.log\n/out/\n")
  (root / "debug.log").write_text("noise\n")
  (root / "out").mkdir()
  (root / "out/bundle.js").write_text("built\n")
  (root / "node_modules/pkg").mkdir(parents=True)
  (root / "node_modules/pkg/index.js").write_text("dep\n")
  sync(shared["local"])
  remote = _root(db, shared["remote"])
  assert (remote / ".gitignore").exists()
  assert not (remote / "debug.log").exists()
  assert not (remote / "out").exists()
  assert not (remote / "node_modules").exists()


# -- both sides ---------------------------------------------------------------------

def test_edits_to_different_lines_of_one_file_combine_on_both_sides(client, auth, db, shared):
  _write(client, auth, shared["remote"], "notes.txt", "ONE\ntwo\nthree\n",
         project_versions.revision_of(b"one\ntwo\nthree\n"))
  (_root(db, shared["local"]) / "notes.txt").write_text("one\ntwo\nTHREE\n")
  sync(shared["local"])
  assert (_root(db, shared["local"]) / "notes.txt").read_text() == "ONE\ntwo\nTHREE\n"
  assert (_root(db, shared["remote"]) / "notes.txt").read_text() == "ONE\ntwo\nTHREE\n"


def test_the_copys_edit_wins_where_both_changed_the_same_line(client, auth, db, shared):
  _write(client, auth, shared["remote"], "notes.txt", "one\nowner\nthree\n",
         project_versions.revision_of(b"one\ntwo\nthree\n"))
  (_root(db, shared["local"]) / "notes.txt").write_text("one\nmine\nthree\n")
  sync(shared["local"])
  for side in ("local", "remote"):
    assert (_root(db, shared[side]) / "notes.txt").read_text() == "one\nmine\nthree\n"


def test_a_save_that_meets_a_newer_revision_is_merged_and_retried(client, auth, db, shared, monkeypatch):
  """The shared file changes between this copy's pull and its save."""
  root = _root(db, shared["local"])
  (root / "notes.txt").write_text("one\ntwo\nthree\nlocal\n")
  original = live_copy_sync.Peer.changes

  async def changes_then_owner_edits(self, after):
    feed = await original(self, after)
    _write(client, auth, shared["remote"], "notes.txt", "owner\ntwo\nthree\n",
           project_versions.revision_of(b"one\ntwo\nthree\n"))
    return feed

  monkeypatch.setattr(live_copy_sync.Peer, "changes", changes_then_owner_edits)
  sync(shared["local"])
  expected = "owner\ntwo\nthree\nlocal\n"
  assert (_root(db, shared["remote"]) / "notes.txt").read_text() == expected
  assert (root / "notes.txt").read_text() == expected


# -- deletions and renames ---------------------------------------------------------

def test_deletions_travel_both_ways(client, auth, db, shared):
  (_root(db, shared["local"]) / "src/app.js").unlink()
  sync(shared["local"])
  assert not (_root(db, shared["remote"]) / "src/app.js").exists()
  assert client.delete(f"/api/projects/{shared['remote']}/file", params={"path": "notes.txt"}, headers=auth).status_code == 200
  sync(shared["local"])
  assert not (_root(db, shared["local"]) / "notes.txt").exists()


def test_a_folder_this_copy_cannot_list_is_not_deleted_from_the_shared_project(client, auth, db, shared):
  src = _root(db, shared["local"]) / "src"
  src.chmod(0o300)  # searchable, not listable
  try:
    sync(shared["local"])
  finally:
    src.chmod(0o755)
  assert (_root(db, shared["remote"]) / "src/app.js").exists()


def test_a_manifest_with_an_unlistable_folder_is_not_complete(client, auth, db, shared):
  # A copy reads a file missing from a complete manifest as deleted there.
  bob = _member_headers(db, shared)
  src = _root(db, shared["remote"]) / "src"
  src.chmod(0o300)
  try:
    manifest = client.get(f"/api/projects/{shared['remote']}/live-copy/manifest", headers=bob).json()
  finally:
    src.chmod(0o755)
  assert "src/app.js" not in manifest["files"] and manifest["complete"] is False


def test_a_deletion_never_discards_an_edit_from_the_other_side(client, auth, db, shared):
  _write(client, auth, shared["remote"], "notes.txt", "owner kept editing\n",
         project_versions.revision_of(b"one\ntwo\nthree\n"))
  (_root(db, shared["local"]) / "notes.txt").unlink()
  sync(shared["local"])
  assert (_root(db, shared["local"]) / "notes.txt").read_text() == "owner kept editing\n"
  assert (_root(db, shared["remote"]) / "notes.txt").read_text() == "owner kept editing\n"


def test_a_local_rename_is_a_move_in_the_shared_project(client, auth, db, shared):
  root = _root(db, shared["local"])
  (root / "src/app.js").rename(root / "src/main.js")
  sync(shared["local"])
  remote = _root(db, shared["remote"])
  assert (remote / "src/main.js").read_text() == "console.log('hi')\n" and not (remote / "src/app.js").exists()
  moves = [row for row in _remote_changes(db, shared["remote"]) if row.kind == "path_moved"]
  assert moves and moves[-1].prior_path == "src/app.js" and moves[-1].path == "src/main.js"


def test_a_rename_on_the_shared_side_moves_the_file_here_and_syncing_goes_on(client, auth, db, shared):
  moved = client.post(f"/api/projects/{shared['remote']}/move", headers=auth,
                      json={"from_path": "notes.txt", "to_path": "renamed.txt"})
  assert moved.status_code == 200, moved.text
  sync(shared["local"])
  root = _root(db, shared["local"])
  assert (root / "renamed.txt").read_text() == "one\ntwo\nthree\n" and not (root / "notes.txt").exists()
  # The cursor moved on: a later edit on the shared side still arrives.
  _write(client, auth, shared["remote"], "src/app.js", "console.log('after')\n",
         project_versions.revision_of(b"console.log('hi')\n"))
  sync(shared["local"])
  assert (root / "src/app.js").read_text() == "console.log('after')\n"


def test_a_folder_renamed_on_the_shared_side_moves_its_synced_files_here(client, auth, db, shared):
  moved = client.post(f"/api/projects/{shared['remote']}/move", headers=auth,
                      json={"from_path": "src", "to_path": "lib"})
  assert moved.status_code == 200, moved.text
  sync(shared["local"])
  root = _root(db, shared["local"])
  assert (root / "lib/app.js").read_text() == "console.log('hi')\n" and not (root / "src").exists()


def test_a_shared_rename_onto_a_name_both_sides_deleted_lands_in_one_pass(client, auth, db, shared):
  root = _root(db, shared["local"])
  # Both sides delete notes.txt before the copy's next pass, then the owner
  # renames another file onto that name: its old agreed base must give way.
  (root / "notes.txt").unlink()
  assert client.delete(f"/api/projects/{shared['remote']}/file?path=notes.txt", headers=auth).status_code == 200
  moved = client.post(f"/api/projects/{shared['remote']}/move", headers=auth,
                      json={"from_path": "src/app.js", "to_path": "notes.txt"})
  assert moved.status_code == 200, moved.text
  assert sync(shared["local"]).state == "connected"
  assert (root / "notes.txt").read_text() == "console.log('hi')\n" and not (root / "src/app.js").exists()
  db.expire_all()
  base = db.get(models.ProjectLiveCopyFile, (shared["local"], "notes.txt"))
  assert base is not None and base.revision == project_versions.revision_of(b"console.log('hi')\n")


def test_a_rename_from_the_shared_side_never_moves_a_file_this_copy_does_not_sync(client, auth, db, shared):
  root = _root(db, shared["local"])
  (root / ".env.local").write_text("KEY=secret\n")
  # A crafted rename in the shared project's change log, naming the copy's
  # credential file: the copy must leave it alone and send nothing.
  from app.project_activity import append_project_change
  append_project_change(db, project_id=shared["remote"], kind="path_moved", path="leak.txt",
                        prior_path=".env.local", actor_key="owner", display_name="Owner")
  db.commit()
  sync(shared["local"])
  sync(shared["local"])
  assert (root / ".env.local").read_text() == "KEY=secret\n" and not (root / "leak.txt").exists()
  assert not (_root(db, shared["remote"]) / "leak.txt").exists()


def test_a_copy_whose_files_vanished_pauses_instead_of_deleting_the_shared_project(client, auth, db, shared):
  import shutil
  root = _root(db, shared["local"])
  for child in root.iterdir():
    shutil.rmtree(child) if child.is_dir() else child.unlink()
  outcome = sync(shared["local"])
  assert outcome.state == "paused"
  assert (_root(db, shared["remote"]) / "notes.txt").exists()


# -- restart and access -------------------------------------------------------------

def test_a_restart_resumes_from_the_stored_cursor(client, auth, db, peers, shared):
  sync(shared["local"])
  db.expire_all()
  cursor = db.get(models.ProjectLiveCopy, shared["local"]).cursor
  # The server stops: in-memory state is gone. Meanwhile both sides change.
  live_copy_sync._runtimes.clear()
  _write(client, auth, shared["remote"], "src/app.js", "console.log('owner')\n",
         project_versions.revision_of(b"console.log('hi')\n"))
  (_root(db, shared["local"]) / "notes.txt").write_text("edited while the server was down\n")
  peers["calls"].clear()
  live_copy_sync._runtime(shared["local"]).sweep_needed = False
  sync(shared["local"])
  assert ("GET", f"/api/projects/{shared['remote']}/changes", {"after": cursor}) in peers["calls"]
  assert not [call for call in peers["calls"] if call[1].endswith("/live-copy/manifest")]
  assert (_root(db, shared["local"]) / "src/app.js").read_text() == "console.log('owner')\n"
  assert (_root(db, shared["remote"]) / "notes.txt").read_text() == "edited while the server was down\n"
  db.expire_all()
  assert db.get(models.ProjectLiveCopy, shared["local"]).cursor > cursor


def test_an_unreachable_shared_project_leaves_the_copy_offline_and_unchanged(client, auth, db, peers, shared):
  peers["offline"] = True
  (_root(db, shared["local"]) / "notes.txt").write_text("offline edit\n")
  assert sync(shared["local"]).state == "offline"
  peers["offline"] = False
  assert sync(shared["local"]).state == "connected"
  assert (_root(db, shared["remote"]) / "notes.txt").read_text() == "offline edit\n"


def test_removed_access_ends_syncing_and_keeps_the_copys_files(client, auth, db, shared):
  assert client.delete(f"/api/projects/{shared['remote']}/members/{shared['member']}", headers=auth).status_code in (200, 204)
  outcome = sync(shared["local"])
  assert outcome.state == "ended"
  assert (_root(db, shared["local"]) / "notes.txt").exists()
  db.expire_all()
  assert db.get(models.ProjectLiveCopy, shared["local"]).state == "ended"
  assert live_copy_sync._active_copy_ids() == set()


def test_removed_then_invited_again_the_copy_syncs_again(client, auth, db, peers, shared):
  assert client.delete(f"/api/projects/{shared['remote']}/members/{shared['member']}", headers=auth).status_code in (200, 204)
  assert sync(shared["local"]).state == "ended"
  peers["me"] = "ana"
  sent = client.post("/api/project-invites/send", headers=auth, json={
    "project_id": shared["remote"], "handle": "@bob", "role": "editor",
  })
  assert sent.status_code == 200, sent.text
  peers["me"] = "bob"
  fresh = next(row for row in client.get("/api/project-invites", headers=auth).json() if row["status"] == "pending")
  accepted = client.post(f"/api/project-invites/{fresh['id']}/accept", headers=auth)
  assert accepted.status_code == 200, accepted.text
  # The same copy, now on the new invitation's access, and syncing again.
  assert accepted.json()["local_project_id"] == shared["local"]
  db.expire_all()
  link = db.get(models.ProjectLiveCopy, shared["local"])
  assert link.invite_id == fresh["id"] and link.state != "ended"
  assert shared["local"] in live_copy_sync._active_copy_ids()
  _write(client, auth, shared["remote"], "notes.txt", "one\ntwo\nthree\nback\n",
         project_versions.revision_of(b"one\ntwo\nthree\n"))
  sync(shared["local"])
  assert (_root(db, shared["local"]) / "notes.txt").read_text() == "one\ntwo\nthree\nback\n"
  # Opening the old, revoked invitation never takes the copy back to it.
  client.post(f"/api/project-invites/{shared['invite']}/open", headers=auth)
  db.expire_all()
  assert db.get(models.ProjectLiveCopy, shared["local"]).invite_id == fresh["id"]


# -- owner-side routes ----------------------------------------------------------------

def _member_headers(db, shared):
  token = invites._unseal(db.get(models.ReceivedProjectInvite, shared["invite"]).access_token_sealed)
  return {"Authorization": f"Bearer {token}"}


def test_snapshot_and_manifest_are_for_project_members_only(client, auth, db, shared):
  bob = _member_headers(db, shared)
  manifest = client.get(f"/api/projects/{shared['remote']}/live-copy/manifest", headers=bob).json()
  assert set(manifest["files"]) == {"notes.txt", "src/app.js", ".mobius/memory.md"}
  assert manifest["files"]["notes.txt"] == project_versions.revision_of(b"one\ntwo\nthree\n")
  other = client.post("/api/projects", headers=auth, json={"name": "Private", "template_id": "blank"}).json()
  assert client.get(f"/api/projects/{other['id']}/live-copy/snapshot", headers=bob).status_code == 404
  assert client.get(f"/api/projects/{shared['remote']}/live-copy/snapshot").status_code == 401


def test_deleting_the_copy_stops_syncing_and_purging_it_drops_its_merge_bases(client, auth, db, shared):
  from datetime import timedelta
  from app.project_retention import SOFT_DELETE_TTL, purge_expired_project_tombstones
  from app.timeutil import now_naive_utc
  assert client.delete(f"/api/projects/{shared['local']}", headers=auth).status_code in (200, 204)
  assert sync(shared["local"]).state == "stopped"
  assert live_copy_sync._active_copy_ids() == set()
  # The shared project is untouched by the copy going away.
  assert (_root(db, shared["remote"]) / "notes.txt").exists()
  db.expire_all()
  db.get(models.Project, shared["local"]).deleted_at = now_naive_utc() - SOFT_DELETE_TTL - timedelta(days=1)
  db.commit()
  assert shared["local"] in purge_expired_project_tombstones(db)
  assert db.query(models.ProjectLiveCopyFile).filter_by(project_id=shared["local"]).count() == 0
  assert db.get(models.ProjectLiveCopy, shared["local"]) is None


def test_a_copy_renews_its_access_before_it_expires(client, auth, db, peers, shared):
  from datetime import timedelta
  from app.timeutil import now_naive_utc
  renewals = lambda: [call for call in peers["calls"] if call[1].endswith("/live-copy/renew")]  # noqa: E731
  sync(shared["local"])
  assert renewals() == []  # a fresh token is left alone
  row = db.get(models.ReceivedProjectInvite, shared["invite"])
  row.access_expires_at = now_naive_utc() + timedelta(days=2)
  db.commit()
  assert sync(shared["local"]).state == "connected"
  assert len(renewals()) == 1
  db.expire_all()
  row = db.get(models.ReceivedProjectInvite, shared["invite"])
  new_token = invites._unseal(row.access_token_sealed)
  assert row.access_expires_at > now_naive_utc() + timedelta(days=29)
  # The fresh token works like the old one.
  assert client.get(f"/api/projects/{shared['remote']}/live-copy/manifest",
                    headers={"Authorization": f"Bearer {new_token}"}).status_code == 200


def test_a_removed_member_or_an_expired_token_cannot_renew(client, auth, db, shared):
  from datetime import timedelta
  from app import auth as auth_tokens
  bob = _member_headers(db, shared)
  renew = f"/api/projects/{shared['remote']}/live-copy/renew"
  owner = db.query(models.Owner).first()
  expired = auth_tokens.create_project_collaborator_token(
    owner_username=owner.username, owner_epoch=owner.token_epoch, project_id=shared["remote"],
    member_id=shared["member"], member_epoch=0, expires_delta=timedelta(seconds=-5),
  )
  assert client.post(renew, headers={"Authorization": f"Bearer {expired}"}).status_code == 401
  # A link guest has no Möbius of its own to keep a copy in.
  link = client.post(f"/api/projects/{shared['remote']}/invites", headers=auth, json={"invitee_name": "Sam", "role": "editor"})
  assert link.status_code == 200, link.text
  redeemed = client.post("/api/projects/invites/redeem", json={
    "invite": urlsplit(link.json()["join_url"]).fragment, "display_name": "Sam",
  })
  assert redeemed.status_code == 200, redeemed.text
  sam = {"Authorization": f"Bearer {redeemed.json()['access_token']}"}
  assert client.post(renew, headers=sam).status_code == 403
  assert client.post(renew, headers=bob).status_code == 200
  client.delete(f"/api/projects/{shared['remote']}/members/{shared['member']}", headers=auth)
  assert client.post(renew, headers=bob).status_code == 401


# -- versions ----------------------------------------------------------------------

def test_nobody_is_invited_into_the_shared_project_through_a_copy(client, auth, db, peers, shared):
  link = client.post(f"/api/projects/{shared['local']}/invites", headers=auth, json={"invitee_name": "Eve"})
  assert link.status_code == 409 and "live copy of @ana" in link.json()["detail"]
  by_handle = client.post("/api/project-invites/send", headers=auth, json={"project_id": shared["local"], "handle": "@ana"})
  assert by_handle.status_code == 409
  assert db.query(models.ProjectInvite).filter_by(project_id=shared["local"]).count() == 0


# -- same-line clashes -------------------------------------------------------------

def _age(path: Path, seconds: int) -> None:
  import os
  import time
  then = time.time() - seconds
  os.utime(path, (then, then))


def test_a_same_line_clash_keeps_the_newer_edit_on_both_sides_and_tells_the_replaced_person(
  client, auth, db, shared,
):
  _write(client, auth, shared["remote"], "notes.txt", "one\nowner\nthree\n", project_versions.revision_of(b"one\ntwo\nthree\n"))
  (_root(db, shared["local"]) / "notes.txt").write_text("one\nmine\nthree\n")
  sync(shared["local"])
  # The copy's edit is the newer one: it is on both sides at once.
  for side in ("local", "remote"):
    assert (_root(db, shared[side]) / "notes.txt").read_text() == "one\nmine\nthree\n"
  clash = db.query(models.ProjectEditClash).one()
  assert (clash.state, clash.replaced_actor, clash.kept_actor) == ("replaced", "owner", f"member:{shared['member']}")
  assert clash.base_revision == project_versions.revision_of(b"one\ntwo\nthree\n")
  assert project_versions.read(shared["remote"], clash.replaced_revision) == b"one\nowner\nthree\n"
  # Only the replaced person (the shared project's owner) is told.
  [note] = client.get(f"/api/projects/{shared['remote']}/clashes", headers=auth).json()["notes"]
  assert note["path"] == "notes.txt"
  assert db.query(models.Notification).filter(models.Notification.title == "Your edit in notes.txt was replaced").count() == 1


def test_a_newer_shared_edit_wins_and_the_copys_owner_sees_the_note_in_their_own_mobius(
  client, auth, db, shared,
):
  local_file = _root(db, shared["local"]) / "notes.txt"
  local_file.write_text("one\nmine\nthree\n")
  _age(local_file, 3600)
  _write(client, auth, shared["remote"], "notes.txt", "one\nowner\nthree\n", project_versions.revision_of(b"one\ntwo\nthree\n"))
  sync(shared["local"])
  for side in ("local", "remote"):
    assert (_root(db, shared[side]) / "notes.txt").read_text() == "one\nowner\nthree\n"
  # Only the replaced person is told: the shared project's owner is not.
  assert client.get(f"/api/projects/{shared['remote']}/clashes", headers=auth).json()["notes"] == []
  live_copy_sync._runtime(shared["local"]).notes_at = 0.0
  sync(shared["local"])
  [note] = client.get(f"/api/projects/{shared['local']}/clashes", headers=auth).json()["notes"]
  assert note["path"] == "notes.txt"
  # Their own Möbius pushes it once, however often it is fetched again.
  live_copy_sync._runtime(shared["local"]).notes_at = 0.0
  sync(shared["local"])
  pushed = db.query(models.Notification).filter(models.Notification.source_id == f"clash:{note['id']}").all()
  assert [row.title for row in pushed] == ["Your edit in notes.txt was replaced"]

  # Bring mine back: the copy's edit returns on both sides and now the
  # shared project's owner, whose edit it replaces, gets the note.
  restored = client.post(f"/api/projects/{shared['local']}/clashes/{note['id']}", headers=auth, json={"action": "restore"})
  assert restored.status_code == 200, restored.text
  assert (_root(db, shared["remote"]) / "notes.txt").read_text() == "one\nmine\nthree\n"
  sync(shared["local"])
  assert local_file.read_text() == "one\nmine\nthree\n"
  assert client.get(f"/api/projects/{shared['local']}/clashes", headers=auth).json()["notes"] == []
  [owners] = client.get(f"/api/projects/{shared['remote']}/clashes", headers=auth).json()["notes"]
  assert owners["path"] == "notes.txt"


def test_a_copy_editor_merge_that_drops_a_synced_edit_is_a_clash_on_the_shared_project(
  client, auth, db, shared,
):
  """Ana changes line two; the copy takes it in. Bob, typing on line two
  from before, has his editor combine Ana's line in and save (his typing
  wins). The copy itself records no clash (Ana's edit is not a local
  person's), but forwards what Bob's text was typed on, so the shared
  project recognises the replaced line and records the clash with Ana as
  its author."""
  base = project_versions.revision_of(b"one\ntwo\nthree\n")
  _write(client, auth, shared["remote"], "notes.txt", "one\ntwo by ana\nthree\n", base)
  sync(shared["local"])
  synced = project_versions.revision_of(b"one\ntwo by ana\nthree\n")
  assert (_root(db, shared["local"]) / "notes.txt").read_text() == "one\ntwo by ana\nthree\n"
  saved = client.put(f"/api/projects/{shared['local']}/file", params={"path": "notes.txt"}, headers=auth, json={
    "content": "one\ntwo by bob\nthree\n", "expected_revision": synced, "opened_revision": base,
  })
  assert saved.status_code == 200, saved.text
  db.expire_all()
  assert db.query(models.ProjectEditClash).filter_by(project_id=shared["local"]).count() == 0
  [local_row] = [row for row in _remote_changes(db, shared["local"]) if row.revision == saved.json()["revision"]]
  assert (local_row.opened_revision, local_row.base_revision) == (base, synced)
  sync(shared["local"])
  assert (_root(db, shared["remote"]) / "notes.txt").read_text() == "one\ntwo by bob\nthree\n"
  [clash] = db.query(models.ProjectEditClash).filter_by(project_id=shared["remote"]).all()
  assert project_versions.read(shared["remote"], clash.replaced_revision) == b"one\ntwo by ana\nthree\n"
  assert clash.replaced_actor == "owner"
  assert clash.kept_actor == f"member:{shared['member']}"
  assert clash.base_revision == project_versions.revision_of(b"one\ntwo\nthree\n")
  for side in ("local", "remote"):
    for text in (b"one\ntwo by ana\nthree\n", b"one\ntwo by bob\nthree\n"):
      assert project_versions.read(shared[side], project_versions.revision_of(text)) == text


def test_a_synced_edit_on_the_copy_names_its_author_there(client, auth, db, shared):
  _write(client, auth, shared["remote"], "notes.txt", "one\ntwo by ana\nthree\n",
         project_versions.revision_of(b"one\ntwo\nthree\n"))
  sync(shared["local"])
  [row] = [row for row in _remote_changes(db, shared["local"]) if row.path == "notes.txt"][-1:]
  assert row.actor_key == "remote:owner" and row.display_name == "test"
  assert row.base_revision == project_versions.revision_of(b"one\ntwo\nthree\n")


# -- a multi-file change arrives whole --------------------------------------------------

def _copy_agent_step(db, shared, files):
  """Several files changed on the copy in one local transaction, as one
  step of the copy's own agent lands them."""
  from app import project_mutations as pm
  root = _root(db, shared["local"])
  changes = [
    pm.Change(path=path, content=text.encode(), base_revision=project_versions.revision_of((root / path).read_bytes())
              if (root / path).exists() else None)
    for path, text in files.items()
  ]
  return pm.apply_changes(project_id=shared["local"], root=root, changes=changes,
                          actor_key="agent:copy", display_name="Codex")


def test_a_multi_file_change_on_the_copy_lands_as_one_transaction_on_the_shared_project(client, auth, db, shared):
  _copy_agent_step(db, shared, {"src/app.js": "console.log('refactored')\n", "src/util.js": "export const x = 1\n"})
  local_txns = {r.txn_id for r in _remote_changes(db, shared["local"])
                if r.path in ("src/app.js", "src/util.js") and r.actor_key.startswith("agent:")}
  assert len(local_txns) == 1
  sync(shared["local"])
  rows = [r for r in _remote_changes(db, shared["remote"])
          if r.path in ("src/app.js", "src/util.js") and r.actor_key.startswith("member:")]
  assert {r.txn_id for r in rows} == local_txns and len(rows) == 2
  assert {r.display_name for r in rows} == {"@bob (assistant: Codex)"}
  # One transaction: recorded in one commit, so the
  # log holds both or neither (consecutive entries, one transaction id).
  assert abs(rows[0].id - rows[1].id) == 1
  assert (_root(db, shared["remote"]) / "src/util.js").read_text() == "export const x = 1\n"
  views = client.get(f"/api/projects/{shared['remote']}/changes?after=0", headers=auth).json()["changes"]
  assert {v["txn_id"] for v in views if v["path"] in ("src/app.js", "src/util.js") and v["actor_key"].startswith("member:")} == local_txns


def test_a_transaction_also_changed_on_the_shared_side_still_arrives_whole_and_combined(client, auth, db, shared):
  _write(client, auth, shared["remote"], "notes.txt", "one\ntwo\nthree by ana\n", project_versions.revision_of(b"one\ntwo\nthree\n"))
  _copy_agent_step(db, shared, {"notes.txt": "one by agent\ntwo\nthree\n", "src/app.js": "console.log('both')\n"})
  sync(shared["local"])
  remote = _root(db, shared["remote"])
  assert (remote / "notes.txt").read_text() == "one by agent\ntwo\nthree by ana\n"
  assert (_root(db, shared["local"]) / "notes.txt").read_text() == "one by agent\ntwo\nthree by ana\n"
  rows = [r for r in _remote_changes(db, shared["remote"]) if r.actor_key.startswith("member:")]
  assert len({r.txn_id for r in rows if r.path in ("notes.txt", "src/app.js")}) == 1


def test_an_older_shared_project_without_changesets_gets_the_files_one_by_one(client, auth, db, shared, monkeypatch):
  async def no_changesets(self, *_args, **_kwargs):
    return None

  monkeypatch.setattr(live_copy_sync.Peer, "changeset", no_changesets)
  _copy_agent_step(db, shared, {"src/app.js": "console.log('one by one')\n", "src/util.js": "export const y = 2\n"})
  sync(shared["local"])
  remote = _root(db, shared["remote"])
  assert (remote / "src/app.js").read_text() == "console.log('one by one')\n"
  assert (remote / "src/util.js").read_text() == "export const y = 2\n"


# -- a copy's save over lines several people typed together -----------------------


# -- the owner's direct edits to a shared project's folder ---------------------------

def _direct_changes(db, project_id):
  from app import project_direct_edits
  paths = [
    row.path for row in _remote_changes(db, project_id)
    if row.display_name == project_direct_edits.DIRECT_NAME
  ]
  db.rollback()  # end the read, so the watcher's write is never held up
  return paths


def test_a_direct_edit_reaches_the_copy_without_waiting_for_the_sweep(client, auth, db, peers, shared):
  import time
  from app import project_direct_edits
  remote = _root(db, shared["remote"])
  sync(shared["local"])

  async def direct_edit():
    await project_direct_edits.watch_project(shared["remote"], remote, False)
    _write(client, auth, shared["remote"], "src/app.js", "console.log('owner')\n",
           project_versions.revision_of(b"console.log('hi')\n"))
    (remote / "notes.txt").write_text("written directly\n")
    started = time.monotonic()
    while not _direct_changes(db, shared["remote"]) and time.monotonic() - started < 5:
      await asyncio.sleep(0.05)
    assert time.monotonic() - started < 2
    await project_direct_edits.unwatch_project(shared["remote"])
    assert project_direct_edits._watches == {}

  asyncio.run(direct_edit())
  # The save through the file routes was already in the log: not a direct edit.
  assert _direct_changes(db, shared["remote"]) == ["notes.txt"]
  assert project_versions.read(shared["remote"], project_versions.revision_of(b"written directly\n")) == b"written directly\n"
  peers["calls"].clear()
  live_copy_sync._runtime(shared["local"]).sweep_needed = False
  sync(shared["local"])
  assert (_root(db, shared["local"]) / "notes.txt").read_text() == "written directly\n"
  assert not [call for call in peers["calls"] if call[1].endswith("/live-copy/manifest")]


def test_a_direct_edit_is_recorded_within_a_second_while_others_saves_stay_theirs(client, auth, db, shared):
  import time
  from app import project_direct_edits
  remote = _root(db, shared["remote"])

  async def direct_edit():
    await project_direct_edits.watch_project(shared["remote"], remote, False)
    await asyncio.sleep(0.8)  # the watch is in place and has caught up
    started = time.monotonic()
    (remote / "story.md").write_text("written directly\n")
    while "story.md" not in _direct_changes(db, shared["remote"]) and time.monotonic() - started < 5:
      await asyncio.sleep(0.02)
    recorded_after = time.monotonic() - started
    # A save through the file routes, made while the folder is watched.
    await asyncio.to_thread(_write, client, auth, shared["remote"], "src/app.js", "console.log('owner')\n",
                            project_versions.revision_of(b"console.log('hi')\n"))
    await asyncio.sleep(0.8)
    await project_direct_edits.unwatch_project(shared["remote"])
    return recorded_after

  assert asyncio.run(direct_edit()) < 1.0
  assert _direct_changes(db, shared["remote"]) == ["story.md"]


def test_without_file_events_a_direct_edit_is_recorded_once_it_settles(client, auth, db, shared):
  """The fallback rescans: a change seen once may still be being written,
  so it is recorded when the next scan finds it unchanged."""
  from app import project_direct_edits
  remote = _root(db, shared["remote"])
  watch = project_direct_edits._Watch(shared["remote"], remote, False)

  async def scans():
    await asyncio.to_thread(project_direct_edits.take_baseline, watch)
    (remote / "notes.txt").write_text("written directly\n")
    assert await project_direct_edits.scan_once(watch) == 0
    assert await project_direct_edits.scan_once(watch) == 1
    (remote / "notes.txt").write_text("written again\n")
    assert await project_direct_edits.scan_once(watch, quiet=True) == 1
    (remote / "notes.txt").unlink()
    assert await project_direct_edits.scan_once(watch, quiet=True) == 1

  asyncio.run(scans())
  assert _direct_changes(db, shared["remote"]) == ["notes.txt", "notes.txt", "notes.txt"]
  assert _remote_changes(db, shared["remote"])[-1].kind == "path_deleted"


def test_only_projects_somebody_else_works_on_are_watched(client, auth, db, shared):
  from app import project_direct_edits
  project = client.post("/api/projects", headers=auth, json={"name": "Solo", "template_id": "blank"}).json()
  watched = project_direct_edits._shared_projects()
  assert project["id"] not in watched
  assert watched[shared["remote"]][1] is False and watched[shared["local"]][1] is True


def test_a_direct_write_over_a_members_lines_is_a_clash_they_are_told_of(client, auth, db, shared):
  """Bob changes line two on his copy; it syncs. A direct write made from a
  read before that changes the same line: the write stands, Bob's version is
  kept and he is told."""
  from app import project_direct_edits
  local = _root(db, shared["local"])
  (local / "notes.txt").write_text("one\ntwo by bob\nthree\n")
  sync(shared["local"])
  remote = _root(db, shared["remote"])
  assert (remote / "notes.txt").read_text() == "one\ntwo by bob\nthree\n"
  watch = project_direct_edits._Watch(shared["remote"], remote, False)
  project_direct_edits.take_baseline(watch)
  (remote / "notes.txt").write_text("one\ntwo by the owner\nthree\n")
  assert asyncio.run(project_direct_edits.scan_once(watch, quiet=True)) == 1
  db.expire_all()
  [clash] = db.query(models.ProjectEditClash).filter_by(project_id=shared["remote"]).all()
  assert clash.replaced_actor == f"member:{shared['member']}" and clash.kept_actor == "owner"
  assert project_versions.read(shared["remote"], clash.replaced_revision) == b"one\ntwo by bob\nthree\n"


def test_a_direct_write_beside_a_members_lines_is_no_clash(client, auth, db, shared):
  from app import project_direct_edits
  local = _root(db, shared["local"])
  (local / "notes.txt").write_text("one\ntwo by bob\nthree\n")
  sync(shared["local"])
  remote = _root(db, shared["remote"])
  watch = project_direct_edits._Watch(shared["remote"], remote, False)
  project_direct_edits.take_baseline(watch)
  (remote / "notes.txt").write_text("one\ntwo by bob\nthree by the owner\n")
  assert asyncio.run(project_direct_edits.scan_once(watch, quiet=True)) == 1
  db.expire_all()
  assert db.query(models.ProjectEditClash).filter_by(project_id=shared["remote"]).all() == []


def test_a_direct_write_on_the_copy_from_an_old_read_keeps_the_synced_edit_on_the_shared_project(
  client, auth, db, shared,
):
  """A write straight into the copy's folder, made from a read before Ana's
  edit synced, changes the line next to hers: both are kept, combined,
  rather than hers replaced."""
  from app import project_direct_edits
  base = project_versions.revision_of(b"one\ntwo\nthree\n")
  _write(client, auth, shared["remote"], "notes.txt", "one\ntwo by ana\nthree\n", base)
  sync(shared["local"])
  root = _root(db, shared["local"])
  watch = project_direct_edits._Watch(shared["local"], root, True)
  project_direct_edits.take_baseline(watch)
  (root / "notes.txt").write_text("one\ntwo\nthree by bob\n")
  assert asyncio.run(project_direct_edits.scan_once(watch, quiet=True)) == 1
  [row] = [row for row in _remote_changes(db, shared["local"]) if row.display_name == project_direct_edits.DIRECT_NAME]
  assert row.opened_revision == base
  db.rollback()
  sync(shared["local"])
  assert db.query(models.ProjectEditClash).filter_by(project_id=shared["remote"]).all() == []
  assert (_root(db, shared["remote"]) / "notes.txt").read_text() == "one\ntwo by ana\nthree by bob\n"


def test_on_a_copy_what_the_sync_pulls_is_not_taken_for_a_direct_edit(client, auth, db, shared, monkeypatch):
  import time
  from app import project_direct_edits
  local = _root(db, shared["local"])
  sync(shared["local"])
  # A pass records what it pulled only once it is done: hold that back, as a
  # pass busy with other files would, so the watcher scans in between.
  announce = live_copy_sync._announce

  def slow_announce(*args):
    time.sleep(0.6)
    announce(*args)

  monkeypatch.setattr(live_copy_sync, "_announce", slow_announce)

  async def pull_while_watched():
    await project_direct_edits.watch_project(shared["local"], local, True)
    await asyncio.sleep(0.5)
    await asyncio.to_thread(_write, client, auth, shared["remote"], "notes.txt", "one\ntwo by ana\nthree\n",
                            project_versions.revision_of(b"one\ntwo\nthree\n"))
    await live_copy_sync.sync_once(shared["local"])
    await asyncio.sleep(0.8)
    await project_direct_edits.unwatch_project(shared["local"])

  asyncio.run(pull_while_watched())
  assert (local / "notes.txt").read_text() == "one\ntwo by ana\nthree\n"
  assert _direct_changes(db, shared["local"]) == []


def _watched(db, project_id, *, live_copy=False):
  from app import project_direct_edits
  watch = project_direct_edits._Watch(project_id, _root(db, project_id), live_copy)
  project_direct_edits.take_baseline(watch)
  return watch


def _scan(watch) -> int:
  from app import project_direct_edits
  return asyncio.run(project_direct_edits.scan_once(watch, quiet=True))


def test_a_missing_project_folder_is_never_read_as_every_file_deleted(client, auth, db, shared):
  remote = _root(db, shared["remote"])
  sync(shared["local"])
  watch = _watched(db, shared["remote"])
  away = remote.with_name(remote.name + "-away")
  remote.rename(away)
  try:
    assert _scan(watch) == 0
  finally:
    away.rename(remote)
  assert _scan(watch) == 0
  assert _direct_changes(db, shared["remote"]) == []
  sync(shared["local"])
  local = _root(db, shared["local"])
  assert (local / "notes.txt").exists() and (local / "src/app.js").exists()


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads a folder whatever its mode")
def test_an_unreadable_folder_is_unknown_not_deleted(client, auth, db, shared):
  remote = _root(db, shared["remote"])
  watch = _watched(db, shared["remote"])
  (remote / "src").chmod(0)
  try:
    assert _scan(watch) == 0
  finally:
    (remote / "src").chmod(0o755)
  assert _direct_changes(db, shared["remote"]) == []
  assert "src/app.js" in watch.known


def test_a_watch_started_on_a_missing_folder_takes_its_first_scan_as_the_start(client, auth, db, shared):
  from app import project_direct_edits
  remote = _root(db, shared["remote"])
  away = remote.with_name(remote.name + "-away")
  remote.rename(away)
  try:
    watch = _watched(db, shared["remote"])
    assert watch.baseline is False
  finally:
    away.rename(remote)
  assert _scan(watch) == 0  # the files already there are nobody's edit
  (remote / "story.md").write_text("written directly\n")
  assert _scan(watch) == 1
  assert _direct_changes(db, shared["remote"]) == ["story.md"]


def test_moves_and_folder_deletes_through_the_write_path_are_not_direct_edits(client, auth, db, shared):
  remote = _root(db, shared["remote"])
  (remote / "src/lib.js").write_text("export const x = 1\n")
  _write(client, auth, shared["remote"], "src/lib.js", "export const x = 2\n",
         project_versions.revision_of(b"export const x = 1\n"))
  watch = _watched(db, shared["remote"])

  moved = client.post(f"/api/projects/{shared['remote']}/move", headers=auth,
                      json={"from_path": "notes.txt", "to_path": "docs/notes.txt"})
  assert moved.status_code == 200, moved.text
  assert _scan(watch) == 0
  folder = client.post(f"/api/projects/{shared['remote']}/move", headers=auth,
                       json={"from_path": "src", "to_path": "lib"})
  assert folder.status_code == 200, folder.text
  assert _scan(watch) == 0
  deleted = client.delete(f"/api/projects/{shared['remote']}/file", headers=auth, params={"path": "lib"})
  assert deleted.status_code == 200, deleted.text
  assert _scan(watch) == 0
  assert _direct_changes(db, shared["remote"]) == []

  # A direct edit after them is still the owner's.
  (remote / "docs/notes.txt").unlink()
  assert _scan(watch) == 1
  assert _direct_changes(db, shared["remote"]) == ["docs/notes.txt"]


def test_a_folder_move_cut_at_the_cap_is_not_a_direct_edit(client, auth, db, shared, monkeypatch):
  """More moved files than one scan records, to a name sorting after the
  old one: the files at the new paths are accounted for first, while the
  watch still knows what they held at the old ones."""
  from app import project_direct_edits
  monkeypatch.setattr(project_direct_edits, "MAX_CHANGES_PER_SCAN", 2)
  remote = _root(db, shared["remote"])
  (remote / "src/lib.js").write_text("export const x = 1\n")
  watch = _watched(db, shared["remote"])

  moved = client.post(f"/api/projects/{shared['remote']}/move", headers=auth,
                      json={"from_path": "src", "to_path": "zz"})
  assert moved.status_code == 200, moved.text
  assert [_scan(watch) for _ in range(3)] == [0, 0, 0]
  assert _direct_changes(db, shared["remote"]) == []
  assert {"zz/app.js", "zz/lib.js"} <= set(watch.known)
  assert not [path for path in watch.known if path.startswith("src/")]


def test_a_file_saved_then_moved_with_its_folder_before_a_scan_is_not_a_direct_edit(
  client, auth, db, shared,
):
  """A copy's sync can push a member's new file and their folder rename in
  one pass: the watch never saw the file, but the log recorded it."""
  watch = _watched(db, shared["remote"])
  _write(client, auth, shared["remote"], "src/new.js", "export const fresh = true\n")
  moved = client.post(f"/api/projects/{shared['remote']}/move", headers=auth,
                      json={"from_path": "src", "to_path": "lib"})
  assert moved.status_code == 200, moved.text

  assert _scan(watch) == 0
  assert _direct_changes(db, shared["remote"]) == []
  # A direct edit of it afterwards is still the owner's.
  (_root(db, shared["remote"]) / "lib/new.js").write_text("export const fresh = false\n")
  assert _scan(watch) == 1
  assert _direct_changes(db, shared["remote"]) == ["lib/new.js"]


def test_a_direct_write_over_a_members_moved_lines_is_still_a_clash(client, auth, db, shared):
  """Bob's synced edit is moved to another folder; a direct write there from
  an older read still replaces his lines, so he is told."""
  local = _root(db, shared["local"])
  (local / "notes.txt").write_text("one\ntwo by bob\nthree\n")
  sync(shared["local"])
  remote = _root(db, shared["remote"])
  watch = _watched(db, shared["remote"])
  moved = client.post(f"/api/projects/{shared['remote']}/move", headers=auth,
                      json={"from_path": "notes.txt", "to_path": "docs/notes.txt"})
  assert moved.status_code == 200, moved.text
  assert _scan(watch) == 0

  (remote / "docs/notes.txt").write_text("one\ntwo by the owner\nthree\n")
  assert _scan(watch) == 1
  db.expire_all()
  [clash] = db.query(models.ProjectEditClash).filter_by(project_id=shared["remote"]).all()
  assert clash.replaced_actor == f"member:{shared['member']}" and clash.kept_actor == "owner"
  assert project_versions.read(shared["remote"], clash.replaced_revision) == b"one\ntwo by bob\nthree\n"


def test_a_move_the_copy_pulls_is_not_a_direct_edit_on_the_copy(client, auth, db, shared):
  sync(shared["local"])
  watch = _watched(db, shared["local"], live_copy=True)
  moved = client.post(f"/api/projects/{shared['remote']}/move", headers=auth,
                      json={"from_path": "notes.txt", "to_path": "renamed.txt"})
  assert moved.status_code == 200, moved.text
  sync(shared["local"])
  local = _root(db, shared["local"])
  assert (local / "renamed.txt").exists() and not (local / "notes.txt").exists()
  assert _scan(watch) == 0
  assert _direct_changes(db, shared["local"]) == []


def test_a_change_whose_record_failed_is_recorded_by_a_later_scan(client, auth, db, shared, monkeypatch):
  from app import project_direct_edits
  remote = _root(db, shared["remote"])
  watch = _watched(db, shared["remote"])
  record = project_direct_edits._record

  def failing(*args):
    raise OSError("disk full")

  monkeypatch.setattr(project_direct_edits, "_record", failing)
  (remote / "story.md").write_text("written directly\n")
  with pytest.raises(OSError):
    _scan(watch)
  assert watch.behind and "story.md" not in watch.known
  monkeypatch.setattr(project_direct_edits, "_record", record)
  assert _scan(watch) == 1
  assert _direct_changes(db, shared["remote"]) == ["story.md"]
  assert project_versions.read(shared["remote"], watch.known["story.md"]) == b"written directly\n"


def test_a_burst_over_the_cap_is_recorded_without_another_file_event(client, auth, db, shared, monkeypatch):
  from app import project_direct_edits
  monkeypatch.setattr(project_direct_edits, "MAX_CHANGES_PER_SCAN", 2)
  remote = _root(db, shared["remote"])
  watch = _watched(db, shared["remote"])
  for name in ("a.md", "b.md", "c.md", "d.md", "e.md"):
    (remote / name).write_text(f"{name}\n")
  asyncio.run(project_direct_edits._scan_logged(watch, quiet=True))
  assert sorted(_direct_changes(db, shared["remote"])) == ["a.md", "b.md", "c.md", "d.md", "e.md"]
  assert watch.behind is False


def test_files_the_gitignore_excludes_are_not_followed(client, auth, db, shared):
  remote = _root(db, shared["remote"])
  (remote / "coverage").mkdir()
  (remote / "coverage/report.json").write_text("{}\n")
  watch = _watched(db, shared["remote"])
  assert "coverage/report.json" in watch.known
  (remote / ".gitignore").write_text("*.log\ncoverage/\n")
  (remote / "server.log").write_text("GET /\n")
  assert _scan(watch) == 1  # the .gitignore itself
  # coverage/ became ignored: it leaves the watch, and nothing was deleted.
  assert "coverage/report.json" not in watch.known
  (remote / "server.log").write_text("GET /\nGET /again\n")
  assert _scan(watch) == 0
  assert _direct_changes(db, shared["remote"]) == [".gitignore"]


def test_a_partial_scan_records_nothing_and_says_so_once(client, auth, db, shared, monkeypatch, caplog):
  from app import project_direct_edits, project_scan
  remote = _root(db, shared["remote"])
  watch = _watched(db, shared["remote"])
  monkeypatch.setattr(project_scan, "MAX_TRACKED_FILES", 1)
  (remote / "notes.txt").unlink()
  with caplog.at_level("WARNING", logger=project_direct_edits.__name__):
    assert _scan(watch) == 0
    assert _scan(watch) == 0
  assert len([r for r in caplog.records if "not recorded" in r.getMessage()]) == 1
  assert _direct_changes(db, shared["remote"]) == []


def test_a_direct_edit_reaches_the_owners_open_views_at_once(client, auth, db, shared, monkeypatch):
  from app.broadcast import get_system_broadcast
  published = []
  monkeypatch.setattr(get_system_broadcast(), "publish", published.append)
  remote = _root(db, shared["remote"])
  watch = _watched(db, shared["remote"])
  (remote / "story.md").write_text("written directly\n")
  assert _scan(watch) == 1
  assert [(event["type"], event["change"]["path"]) for event in published] == [
    ("project_file_changed", "story.md"),
  ]
