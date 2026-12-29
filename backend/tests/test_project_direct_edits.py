"""The owner's direct writes to a shared project's folder are recorded.

A terminal, an editor or a script writing straight into the folder of a
project somebody else works on is the owner's direct edit
(``project_direct_edits``): recorded in the change log, its version kept,
and a clash when it replaced a member's lines. Writes through the write path
are never mistaken for one.
"""
from __future__ import annotations

import asyncio
import os
from pathlib import Path
from urllib.parse import urlsplit

import pytest

from app import models, project_direct_edits, project_versions
from app.routes.projects import _project_root


def _write(client, headers, project_id, path, content, expected=None):
  response = client.put(
    f"/api/projects/{project_id}/file", params={"path": path}, headers=headers,
    json={"content": content, "expected_revision": expected, "opened_revision": expected},
  )
  assert response.status_code == 200, response.text
  return response.json()["revision"]


def _root(db, project_id) -> Path:
  return _project_root(db.get(models.Project, project_id))


@pytest.fixture
def shared(client, auth, db):
  """Ana's project with a member, Bob, who edits it with his own token."""
  project = client.post("/api/projects", headers=auth, json={"name": "Garden", "template_id": "blank"}).json()
  _write(client, auth, project["id"], "notes.txt", "one\ntwo\nthree\n")
  _write(client, auth, project["id"], "src/app.js", "console.log('hi')\n")
  _write(client, auth, project["id"], ".env", "SECRET=1\n")
  _write(client, auth, project["id"], ".mobius/memory.md", "# Memory\n")
  invite = client.post(
    f"/api/projects/{project['id']}/invites", headers=auth,
    json={"invitee_name": "Bob"},
  )
  assert invite.status_code == 200, invite.text
  redeemed = client.post("/api/projects/invites/redeem", json={
    "invite": urlsplit(invite.json()["join_url"]).fragment, "display_name": "Bob",
  })
  assert redeemed.status_code == 200, redeemed.text
  body = redeemed.json()
  return {
    "project": project["id"], "member": body["member_id"],
    "bob": {"Authorization": f"Bearer {body['access_token']}"},
  }


def _changes(db, project_id):
  db.expire_all()
  return db.query(models.ProjectChange).filter_by(project_id=project_id).order_by(models.ProjectChange.id).all()


def _direct_changes(db, project_id):
  paths = [
    row.path for row in _changes(db, project_id)
    if row.display_name == project_direct_edits.DIRECT_NAME
  ]
  db.rollback()  # end the read, so the watcher's write is never held up
  return paths


def _watched(db, project_id):
  watch = project_direct_edits._Watch(project_id, _root(db, project_id))
  project_direct_edits.take_baseline(watch)
  return watch


def _scan(watch) -> int:
  return asyncio.run(project_direct_edits.scan_once(watch, quiet=True))


def test_a_direct_edit_is_recorded_without_waiting_for_the_sweep(client, auth, db, shared):
  import time
  root = _root(db, shared["project"])

  async def direct_edit():
    await project_direct_edits.watch_project(shared["project"], root)
    _write(client, auth, shared["project"], "src/app.js", "console.log('owner')\n",
           project_versions.revision_of(b"console.log('hi')\n"))
    (root / "notes.txt").write_text("written directly\n")
    started = time.monotonic()
    while not _direct_changes(db, shared["project"]) and time.monotonic() - started < 5:
      await asyncio.sleep(0.05)
    assert time.monotonic() - started < 2
    await project_direct_edits.unwatch_project(shared["project"])
    assert project_direct_edits._watches == {}

  asyncio.run(direct_edit())
  # The save through the file routes was already in the log: not a direct edit.
  assert _direct_changes(db, shared["project"]) == ["notes.txt"]
  assert project_versions.read(shared["project"], project_versions.revision_of(b"written directly\n")) == b"written directly\n"


def test_a_direct_edit_is_recorded_within_a_second_while_others_saves_stay_theirs(
  client, auth, db, shared, monkeypatch,
):
  import time
  root = _root(db, shared["project"])
  scan_once = project_direct_edits.scan_once

  async def direct_edit():
    # The watcher's first scan runs once its file watch is in place, so an
    # edit after it is one the file events report. A fixed sleep could end
    # before the watch starts on a slow runner, timing that start as well.
    caught_up = asyncio.Event()

    async def scan_and_tell(watch, **kwargs):
      try:
        return await scan_once(watch, **kwargs)
      finally:
        caught_up.set()

    monkeypatch.setattr(project_direct_edits, "scan_once", scan_and_tell)
    await project_direct_edits.watch_project(shared["project"], root)
    await asyncio.wait_for(caught_up.wait(), 10)
    started = time.monotonic()
    (root / "story.md").write_text("written directly\n")
    while "story.md" not in _direct_changes(db, shared["project"]) and time.monotonic() - started < 5:
      await asyncio.sleep(0.02)
    recorded_after = time.monotonic() - started
    # A save through the file routes, made while the folder is watched.
    await asyncio.to_thread(_write, client, auth, shared["project"], "src/app.js", "console.log('owner')\n",
                            project_versions.revision_of(b"console.log('hi')\n"))
    await asyncio.sleep(0.8)
    await project_direct_edits.unwatch_project(shared["project"])
    return recorded_after

  assert asyncio.run(direct_edit()) < 1.0
  assert _direct_changes(db, shared["project"]) == ["story.md"]


@pytest.mark.parametrize("replace", [False, True])
def test_same_size_edit_with_preserved_mtime_is_recorded_once(db, shared, replace):
  target = _root(db, shared["project"]) / "notes.txt"
  watch = _watched(db, shared["project"])
  before = target.stat()
  changed = target.with_suffix(".tmp") if replace else target
  changed.write_bytes(b"ONE\ntwo\nthree\n")
  os.utime(changed, ns=(before.st_atime_ns, before.st_mtime_ns))
  if replace:
    changed.replace(target)
  assert target.stat().st_size == before.st_size
  assert target.stat().st_mtime_ns == before.st_mtime_ns
  assert _scan(watch) == 1
  assert _scan(watch) == 0
  assert _direct_changes(db, shared["project"]) == ["notes.txt"]


def test_without_file_events_a_direct_edit_is_recorded_once_it_settles(client, auth, db, shared):
  """The fallback rescans: a change seen once may still be being written,
  so it is recorded when the next scan finds it unchanged."""
  root = _root(db, shared["project"])
  watch = project_direct_edits._Watch(shared["project"], root)

  async def scans():
    await asyncio.to_thread(project_direct_edits.take_baseline, watch)
    (root / "notes.txt").write_text("written directly\n")
    assert await project_direct_edits.scan_once(watch) == 0
    assert await project_direct_edits.scan_once(watch) == 1
    (root / "notes.txt").write_text("written again\n")
    assert await project_direct_edits.scan_once(watch, quiet=True) == 1
    (root / "notes.txt").unlink()
    assert await project_direct_edits.scan_once(watch, quiet=True) == 1

  asyncio.run(scans())
  assert _direct_changes(db, shared["project"]) == ["notes.txt", "notes.txt", "notes.txt"]
  assert _changes(db, shared["project"])[-1].kind == "path_deleted"


def test_only_projects_somebody_else_works_on_are_watched(client, auth, db, shared):
  project = client.post("/api/projects", headers=auth, json={"name": "Solo", "template_id": "blank"}).json()
  watched = project_direct_edits._shared_projects()
  assert project["id"] not in watched
  assert watched[shared["project"]] == _root(db, shared["project"])


def test_a_direct_write_over_a_members_lines_is_a_clash_they_are_told_of(client, auth, db, shared):
  """Bob changes line two. A direct write made from a read before that
  changes the same line: the write stands, Bob's version is kept and he is
  told."""
  _write(client, shared["bob"], shared["project"], "notes.txt", "one\ntwo by bob\nthree\n",
         project_versions.revision_of(b"one\ntwo\nthree\n"))
  root = _root(db, shared["project"])
  watch = _watched(db, shared["project"])
  (root / "notes.txt").write_text("one\ntwo by the owner\nthree\n")
  assert _scan(watch) == 1
  db.expire_all()
  [clash] = db.query(models.ProjectEditClash).filter_by(project_id=shared["project"]).all()
  assert clash.replaced_actor == f"member:{shared['member']}" and clash.kept_actor == "owner"
  assert project_versions.read(shared["project"], clash.replaced_revision) == b"one\ntwo by bob\nthree\n"


def test_a_direct_write_beside_a_members_lines_is_no_clash(client, auth, db, shared):
  _write(client, shared["bob"], shared["project"], "notes.txt", "one\ntwo by bob\nthree\n",
         project_versions.revision_of(b"one\ntwo\nthree\n"))
  root = _root(db, shared["project"])
  watch = _watched(db, shared["project"])
  (root / "notes.txt").write_text("one\ntwo by bob\nthree by the owner\n")
  assert _scan(watch) == 1
  db.expire_all()
  assert db.query(models.ProjectEditClash).filter_by(project_id=shared["project"]).all() == []


def test_a_missing_project_folder_is_never_read_as_every_file_deleted(client, auth, db, shared):
  root = _root(db, shared["project"])
  watch = _watched(db, shared["project"])
  away = root.with_name(root.name + "-away")
  root.rename(away)
  try:
    assert _scan(watch) == 0
  finally:
    away.rename(root)
  assert _scan(watch) == 0
  assert _direct_changes(db, shared["project"]) == []
  assert (root / "notes.txt").exists() and (root / "src/app.js").exists()


@pytest.mark.parametrize(("rule", "nested_ignored"), [
  ("/scratch/", False),
  ("scratch/\n!/scratch/", True),
])
def test_root_folder_rules_do_not_change_nested_folders(tmp_path, rule, nested_ignored):
  from app import project_scan
  for folder in ("scratch", "docs/scratch"):
    (tmp_path / folder).mkdir(parents=True)
    (tmp_path / folder / "note.txt").write_text("note")
  rules = project_scan.IgnoreRules(rule)
  files = project_scan.scan(tmp_path, rules).files
  assert ("scratch/note.txt" in files) == nested_ignored
  assert ("docs/scratch/note.txt" not in files) == nested_ignored
  assert not rules.ignores("scratch")  # a file, not a folder


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads a folder whatever its mode")
def test_an_unreadable_folder_is_unknown_not_deleted(client, auth, db, shared):
  root = _root(db, shared["project"])
  watch = _watched(db, shared["project"])
  (root / "src").chmod(0)
  try:
    assert _scan(watch) == 0
  finally:
    (root / "src").chmod(0o755)
  assert _direct_changes(db, shared["project"]) == []
  assert "src/app.js" in watch.known


def test_a_watch_started_on_a_missing_folder_takes_its_first_scan_as_the_start(client, auth, db, shared):
  root = _root(db, shared["project"])
  away = root.with_name(root.name + "-away")
  root.rename(away)
  try:
    watch = _watched(db, shared["project"])
    assert watch.baseline is False
  finally:
    away.rename(root)
  assert _scan(watch) == 0  # the files already there are nobody's edit
  (root / "story.md").write_text("written directly\n")
  assert _scan(watch) == 1
  assert _direct_changes(db, shared["project"]) == ["story.md"]


def test_moves_and_folder_deletes_through_the_write_path_are_not_direct_edits(client, auth, db, shared):
  root = _root(db, shared["project"])
  (root / "src/lib.js").write_text("export const x = 1\n")
  _write(client, auth, shared["project"], "src/lib.js", "export const x = 2\n",
         project_versions.revision_of(b"export const x = 1\n"))
  watch = _watched(db, shared["project"])

  moved = client.post(f"/api/projects/{shared['project']}/move", headers=auth,
                      json={"from_path": "notes.txt", "to_path": "docs/notes.txt"})
  assert moved.status_code == 200, moved.text
  assert _scan(watch) == 0
  folder = client.post(f"/api/projects/{shared['project']}/move", headers=auth,
                       json={"from_path": "src", "to_path": "lib"})
  assert folder.status_code == 200, folder.text
  assert _scan(watch) == 0
  deleted = client.delete(f"/api/projects/{shared['project']}/file", headers=auth, params={"path": "lib"})
  assert deleted.status_code == 200, deleted.text
  assert _scan(watch) == 0
  assert _direct_changes(db, shared["project"]) == []

  # A direct edit after them is still the owner's.
  (root / "docs/notes.txt").unlink()
  assert _scan(watch) == 1
  assert _direct_changes(db, shared["project"]) == ["docs/notes.txt"]


def test_a_folder_move_cut_at_the_cap_is_not_a_direct_edit(client, auth, db, shared, monkeypatch):
  """More moved files than one scan records, to a name sorting after the
  old one: the files at the new paths are accounted for first, while the
  watch still knows what they held at the old ones."""
  monkeypatch.setattr(project_direct_edits, "MAX_CHANGES_PER_SCAN", 2)
  root = _root(db, shared["project"])
  (root / "src/lib.js").write_text("export const x = 1\n")
  watch = _watched(db, shared["project"])

  moved = client.post(f"/api/projects/{shared['project']}/move", headers=auth,
                      json={"from_path": "src", "to_path": "zz"})
  assert moved.status_code == 200, moved.text
  assert [_scan(watch) for _ in range(3)] == [0, 0, 0]
  assert _direct_changes(db, shared["project"]) == []
  assert {"zz/app.js", "zz/lib.js"} <= set(watch.known)
  assert not [path for path in watch.known if path.startswith("src/")]


def test_a_file_saved_then_moved_with_its_folder_before_a_scan_is_not_a_direct_edit(
  client, auth, db, shared,
):
  """A member's new file and their folder rename can both land between two
  scans: the watch never saw the file, but the log recorded it."""
  watch = _watched(db, shared["project"])
  _write(client, shared["bob"], shared["project"], "src/new.js", "export const fresh = true\n")
  moved = client.post(f"/api/projects/{shared['project']}/move", headers=shared["bob"],
                      json={"from_path": "src", "to_path": "lib"})
  assert moved.status_code == 200, moved.text

  assert _scan(watch) == 0
  assert _direct_changes(db, shared["project"]) == []
  # A direct edit of it afterwards is still the owner's.
  (_root(db, shared["project"]) / "lib/new.js").write_text("export const fresh = false\n")
  assert _scan(watch) == 1
  assert _direct_changes(db, shared["project"]) == ["lib/new.js"]


def test_a_direct_write_over_a_members_moved_lines_is_still_a_clash(client, auth, db, shared):
  """Bob's edit is moved to another folder; a direct write there from an
  older read still replaces his lines, so he is told."""
  _write(client, shared["bob"], shared["project"], "notes.txt", "one\ntwo by bob\nthree\n",
         project_versions.revision_of(b"one\ntwo\nthree\n"))
  root = _root(db, shared["project"])
  watch = _watched(db, shared["project"])
  moved = client.post(f"/api/projects/{shared['project']}/move", headers=auth,
                      json={"from_path": "notes.txt", "to_path": "docs/notes.txt"})
  assert moved.status_code == 200, moved.text
  assert _scan(watch) == 0

  (root / "docs/notes.txt").write_text("one\ntwo by the owner\nthree\n")
  assert _scan(watch) == 1
  db.expire_all()
  [clash] = db.query(models.ProjectEditClash).filter_by(project_id=shared["project"]).all()
  assert clash.replaced_actor == f"member:{shared['member']}" and clash.kept_actor == "owner"
  assert project_versions.read(shared["project"], clash.replaced_revision) == b"one\ntwo by bob\nthree\n"


def test_a_change_whose_record_failed_is_recorded_by_a_later_scan(client, auth, db, shared, monkeypatch):
  root = _root(db, shared["project"])
  watch = _watched(db, shared["project"])
  record = project_direct_edits._record

  def failing(*args):
    raise OSError("disk full")

  monkeypatch.setattr(project_direct_edits, "_record", failing)
  (root / "story.md").write_text("written directly\n")
  with pytest.raises(OSError):
    _scan(watch)
  assert watch.behind and "story.md" not in watch.known
  monkeypatch.setattr(project_direct_edits, "_record", record)
  assert _scan(watch) == 1
  assert _direct_changes(db, shared["project"]) == ["story.md"]
  assert project_versions.read(shared["project"], watch.known["story.md"]) == b"written directly\n"


def test_a_burst_over_the_cap_is_recorded_without_another_file_event(client, auth, db, shared, monkeypatch):
  monkeypatch.setattr(project_direct_edits, "MAX_CHANGES_PER_SCAN", 2)
  root = _root(db, shared["project"])
  watch = _watched(db, shared["project"])
  for name in ("a.md", "b.md", "c.md", "d.md", "e.md"):
    (root / name).write_text(f"{name}\n")
  asyncio.run(project_direct_edits._scan_logged(watch, quiet=True))
  assert sorted(_direct_changes(db, shared["project"])) == ["a.md", "b.md", "c.md", "d.md", "e.md"]
  assert watch.behind is False


@pytest.mark.parametrize("preview", [False, True])
def test_a_folder_with_one_included_child_is_not_pruned(tmp_path, preview):
  from app import project_builders, project_scan
  root = tmp_path / "src"
  (root / "assets").mkdir(parents=True)
  (root / "assets/logo.png").write_bytes(b"keep")
  (root / "assets/other.png").write_bytes(b"skip")
  (root / ".gitignore").write_text("assets/*\n!assets/logo.png\n")
  if preview:
    out = tmp_path / "out"
    project_builders._copy_project_sources(root, out)
    assert (out / "assets/logo.png").read_bytes() == b"keep"
    assert not (out / "assets/other.png").exists()
  else:
    seen = project_scan.scan(root)
    assert "assets/logo.png" in seen.files
    assert "assets/other.png" not in seen.files


def test_files_the_gitignore_excludes_are_not_followed(client, auth, db, shared):
  root = _root(db, shared["project"])
  (root / "coverage").mkdir()
  (root / "coverage/report.json").write_text("{}\n")
  watch = _watched(db, shared["project"])
  assert "coverage/report.json" in watch.known
  (root / ".gitignore").write_text("*.log\ncoverage/\n")
  (root / "server.log").write_text("GET /\n")
  assert _scan(watch) == 1  # the .gitignore itself
  # coverage/ became ignored: it leaves the watch, and nothing was deleted.
  assert "coverage/report.json" not in watch.known
  (root / "server.log").write_text("GET /\nGET /again\n")
  assert _scan(watch) == 0
  assert _direct_changes(db, shared["project"]) == [".gitignore"]


@pytest.mark.parametrize("rule", ["src/**.txt", "src/a**.txt"])
def test_stars_in_a_filename_do_not_hide_files_in_subfolders(tmp_path, rule):
  from app import project_builders, project_scan
  root = tmp_path / "project"
  (root / "src/archive").mkdir(parents=True)
  (root / "src/archive/note.txt").write_text("nested")
  (root / "src/abc.txt").write_text("direct")
  (root / ".gitignore").write_text(rule)
  files = project_scan.scan(root).files
  assert "src/archive/note.txt" in files
  assert "src/abc.txt" not in files
  out = tmp_path / "out"
  project_builders._copy_project_sources(root, out)
  assert (out / "src/archive/note.txt").read_text() == "nested"
  assert not (out / "src/abc.txt").exists()


@pytest.mark.parametrize("rule", ["src/**", "src/**/*.txt", "**/note.txt"])
def test_recursive_stars_still_match_nested_files(rule):
  from app import project_scan
  assert project_scan.IgnoreRules(rule).ignores("src/archive/note.txt")


def _scanned_and_copied(tmp_path, rule, paths):
  from app import project_builders, project_scan
  root = tmp_path / "project"
  for path in paths:
    (root / path).parent.mkdir(parents=True, exist_ok=True)
    (root / path).write_text(path)
  (root / ".gitignore").write_text(rule)
  out = tmp_path / "out"
  project_builders._copy_project_sources(root, out)
  return set(project_scan.scan(root).files), {path for path in paths if (out / path).exists()}


@pytest.mark.parametrize("rule", [
  "src/***/note.txt", "src/****/note.txt", "src/a***/note.txt", "src/a**/note.txt"])
def test_a_run_of_stars_before_a_slash_spans_folders(tmp_path, rule):
  nested = {"src/archive/note.txt", "src/archive/older/note.txt"}
  files, copied = _scanned_and_copied(tmp_path, rule, [*nested, "src/keep.txt"])
  assert not files & nested and not copied & nested
  assert "src/keep.txt" in files and "src/keep.txt" in copied


@pytest.mark.parametrize("rule", ["src/a**", "src/a***"])
def test_stars_ending_after_a_literal_prefix_match_files_in_a_reincluded_folder(tmp_path, rule):
  # Git matches src/a** against each file too, so re-including the folder
  # does not bring its files back.
  nested = {"src/archive/note.txt", "src/archive/older/note.txt"}
  files, copied = _scanned_and_copied(tmp_path, rule + "\n!src/archive/\n", [*nested, "src/keep.txt"])
  assert not files & nested and not copied & nested
  assert "src/keep.txt" in files and "src/keep.txt" in copied


def test_a_folder_is_judged_by_itself_not_by_an_invented_child(tmp_path):
  # src/***/? matches one-letter names at any depth under src, as src/a, but
  # not src itself: Git keeps the longer names, so scan and preview do too.
  from app import agent_workspaces, project_scan
  kept = {"src/keep.txt", "src/sub/keep.txt"}
  files, copied = _scanned_and_copied(tmp_path, "src/***/?", [*kept, "src/a", "src/sub/b"])
  assert files - {".gitignore"} == copied - {".gitignore"} == kept
  root = tmp_path / "project"
  seeded = agent_workspaces._seed_files(root, project_scan.IgnoreRules.for_root(root))
  assert set(seeded) - {".gitignore"} == kept


def test_stars_after_another_wildcard_stay_in_one_folder(tmp_path):
  notes = {"src/archive/note.txt", "src/archive/deeper/note.txt"}
  files, copied = _scanned_and_copied(tmp_path, "src/a?**/note.txt", notes)
  assert files & notes == copied & notes == {"src/archive/deeper/note.txt"}


def test_direct_edits_in_data_and_build_folders_are_followed_and_credentials_are_not(client, auth, db, shared):
  root = _root(db, shared["project"])
  for folder in ("data", "build", "uploads", ".ssh"):
    (root / folder).mkdir()
  watch = _watched(db, shared["project"])
  (root / "data/survey.csv").write_text("a,b\n")
  (root / "build/main.pdf").write_text("%PDF\n")
  (root / "uploads/photo.txt").write_text("photo\n")
  (root / "results.db").write_text("rows\n")
  (root / ".ssh/config").write_text("Host x\n")
  (root / "key.pem").write_text("KEY\n")
  assert _scan(watch) == 4
  assert sorted(_direct_changes(db, shared["project"])) == [
    "build/main.pdf", "data/survey.csv", "results.db", "uploads/photo.txt"]


def test_a_partial_scan_records_no_removal_and_says_so_once(client, auth, db, shared, monkeypatch, caplog):
  from app import project_scan
  root = _root(db, shared["project"])
  watch = _watched(db, shared["project"])
  monkeypatch.setattr(project_scan, "MAX_TRACKED_FILES", 1)
  (root / "notes.txt").unlink()
  with caplog.at_level("WARNING", logger=project_direct_edits.__name__):
    assert _scan(watch) == 0
    assert _scan(watch) == 0
  assert len([r for r in caplog.records if "not recorded" in r.getMessage()]) == 1
  assert _direct_changes(db, shared["project"]) == []


@pytest.mark.parametrize("limit", [1, 3])
def test_partial_scans_do_not_accumulate_old_revisions(tmp_path, monkeypatch, limit):
  from app import project_scan
  monkeypatch.setattr(project_scan, "MAX_TRACKED_FILES", limit)
  cache = project_scan.RevisionCache()
  for batch in range(4):
    # A growing tree with different paths at the front of each capped walk.
    for index in range(limit + 1):
      (tmp_path / f"{9 - batch}-{index}.txt").write_text("new")
    result = project_scan.scan(tmp_path, cache=cache)
    assert not result.complete and len(result.files) == limit
    assert not result.gone("9-0.txt")
    assert len(cache._known) <= limit


def test_a_direct_edit_reaches_the_owners_open_views_at_once(client, auth, db, shared, monkeypatch):
  from app.broadcast import get_system_broadcast
  published = []
  monkeypatch.setattr(get_system_broadcast(), "publish", published.append)
  root = _root(db, shared["project"])
  watch = _watched(db, shared["project"])
  (root / "story.md").write_text("written directly\n")
  assert _scan(watch) == 1
  assert [(event["type"], event["change"]["path"]) for event in published] == [
    ("project_file_changed", "story.md"),
  ]


def test_past_the_file_cap_edits_to_followed_files_still_reach_members(client, auth, db, shared, monkeypatch):
  # Build output that pushes a project past the cap must not stop its source
  # edits from syncing. Removals, and files the cap may have hidden all
  # along, wait for a complete scan, which takes the hidden ones as there.
  from app import project_scan
  root = _root(db, shared["project"])
  (root / "build").mkdir()
  for index in range(10):
    (root / f"build/page{index}.html").write_text("<p/>\n")
  monkeypatch.setattr(project_scan, "MAX_TRACKED_FILES", 4)
  watch = _watched(db, shared["project"])
  assert watch.baseline and not watch.whole and "notes.txt" in watch.known
  (root / "notes.txt").write_text("edited directly\n")
  (root / "src/app.js").unlink()
  assert _scan(watch) == 1
  assert _direct_changes(db, shared["project"]) == ["notes.txt"]
  monkeypatch.setattr(project_scan, "MAX_TRACKED_FILES", 2000)
  assert _scan(watch) == 1
  assert _direct_changes(db, shared["project"]) == ["notes.txt", "src/app.js"]
  assert watch.whole


def test_past_the_file_cap_edits_to_nested_followed_files_still_reach_members(client, auth, db, shared, monkeypatch):
  # Build output added later can fill the cap before the walk reaches a
  # source folder followed since the project was under it.
  from app import project_scan
  # That includes a file re-included inside a folder the rules ignore by its
  # contents (``assets/*``, ``!assets/logo.png``); its siblings stay ignored.
  root = _root(db, shared["project"])
  (root / "app").mkdir()
  (root / "app/source.py").write_text("x = 1\n")
  (root / "app/assets").mkdir()
  (root / "app/assets/logo.png").write_bytes(b"logo 1")
  (root / "app/assets/other.png").write_bytes(b"ignored 1")
  (root / ".gitignore").write_text("app/assets/*\n!app/assets/logo.png\n")
  monkeypatch.setattr(project_scan, "MAX_TRACKED_FILES", 8)
  watch = _watched(db, shared["project"])
  assert watch.whole and {"app/source.py", "app/assets/logo.png"} <= set(watch.known)
  assert "app/assets/other.png" not in watch.known
  (root / "build").mkdir()
  for index in range(10):
    (root / f"build/page{index}.html").write_text("<p/>\n")
  (root / "app/source.py").write_text("x = 2\n")
  (root / "app/assets/logo.png").write_bytes(b"logo 2")
  (root / "app/assets/other.png").write_bytes(b"ignored 2")
  assert "app/source.py" not in project_scan.scan(root).files  # the walk stops in build/ first
  _scan(watch)
  changes = _direct_changes(db, shared["project"])
  assert {"app/source.py", "app/assets/logo.png"} <= set(changes)
  assert "app/assets/other.png" not in changes
