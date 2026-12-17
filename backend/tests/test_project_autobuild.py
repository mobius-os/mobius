"""A project's results rebuild by themselves when its files change."""

from __future__ import annotations

import asyncio

import pytest
from sqlalchemy.orm.attributes import flag_modified

from app import models, project_autobuild, project_builders


def _project(client, auth, db, entries):
  project_id = client.post("/api/projects", headers=auth, json={"name": "Site", "template_id": "blank"}).json()["id"]
  client.put(f"/api/projects/{project_id}/file?path=index.jsx", headers=auth,
             json={"content": "export default () => null\n", "expected_revision": None})
  row = db.get(models.Project, project_id)
  row.artifacts_json = entries
  flag_modified(row, "artifacts_json")
  db.commit()
  return project_id, project_builders.source_fingerprint(
    __import__("app.routes.projects", fromlist=["_project_root"])._project_root(row),
  )


def _entry(artifact_id, **fields):
  return {
    "id": artifact_id, "name": artifact_id, "builder": "app", "source": "index.jsx",
    "preview": "html", "type_name": "App", "status": "ok", **fields,
  }


def test_only_results_the_files_moved_past_are_rebuilt(client, auth, db, monkeypatch):
  started = []

  async def built():
    return None

  def start(project_id, artifact_id):
    started.append(artifact_id)
    return asyncio.ensure_future(built())

  monkeypatch.setattr(project_builders, "start_build", start)
  project_id, current = _project(client, auth, db, [])
  row = db.get(models.Project, project_id)
  row.artifacts_json = [
    _entry("fresh", built_fingerprint=current),
    _entry("stale", built_fingerprint="older"),
    _entry("failed", status="error"),
    _entry("never", status="idle"),
    _entry("orphan", source="gone.jsx", status="error"),
  ]
  flag_modified(row, "artifacts_json")
  db.commit()

  assert asyncio.run(project_autobuild.rebuild_stale(project_id)) == ["stale", "failed", "never"]
  assert started == ["stale", "failed", "never"]


def test_a_tree_too_large_to_fingerprint_still_rebuilds_a_result_built_before(client, auth, db, monkeypatch):
  """A result built while the tree could be fingerprinted keeps that old
  fingerprint; once the tree grows past the cap its freshness is unknown, so
  a change rebuilds it rather than reading it as current."""
  started = []

  async def built():
    return None

  def start(project_id, artifact_id):
    started.append(artifact_id)
    return asyncio.ensure_future(built())

  monkeypatch.setattr(project_builders, "start_build", start)
  project_id, current = _project(client, auth, db, [])
  row = db.get(models.Project, project_id)
  row.artifacts_json = [_entry("site", built_fingerprint=current)]
  flag_modified(row, "artifacts_json")
  db.commit()
  assert asyncio.run(project_autobuild.rebuild_stale(project_id)) == []

  monkeypatch.setattr(project_builders, "source_fingerprint", lambda _root: None)
  assert asyncio.run(project_autobuild.rebuild_stale(project_id)) == ["site"]
  assert started == ["site"]


@pytest.mark.parametrize("source", ["broken\x00file.jsx", "x" * 300 + ".jsx"])
def test_a_bad_source_does_not_block_other_results(client, auth, db, source):
  project_id, _ = _project(client, auth, db, [
    _entry("broken", source=source),
    _entry("site", status="idle"),
  ])
  assert project_autobuild._results(project_id) == ([("site", True)], set())


def test_a_change_is_rebuilt_once_the_project_is_quiet(monkeypatch):
  rounds = []

  async def rebuild(project_id):
    rounds.append(project_id)
    return []

  monkeypatch.setattr(project_autobuild, "ENABLED", True)
  monkeypatch.setattr(project_autobuild, "QUIET_S", 0.05)
  monkeypatch.setattr(project_autobuild, "rebuild_stale", rebuild)

  async def scenario():
    for _ in range(5):
      project_autobuild.source_changed("p1")
    await asyncio.sleep(0.2)

  try:
    asyncio.run(scenario())
  finally:
    project_autobuild.reset_for_tests()
  assert rounds == ["p1"]


def _scheduled(monkeypatch, **settings):
  rounds = []

  async def rebuild(project_id):
    rounds.append(project_id)
    return []

  monkeypatch.setattr(project_autobuild, "ENABLED", True)
  monkeypatch.setattr(project_autobuild, "QUIET_S", 0.05)
  monkeypatch.setattr(project_autobuild, "rebuild_stale", rebuild)
  for name, value in settings.items():
    monkeypatch.setattr(project_autobuild, name, value)
  return rounds


def test_a_queued_build_waits_for_every_unsettled_agent_turn(monkeypatch):
  rounds = _scheduled(monkeypatch)

  async def scenario():
    project_autobuild.source_changed("p1")  # someone's save
    project_autobuild.hold("p1", "agent:a")
    project_autobuild.hold("p1", "agent:b")
    await asyncio.sleep(0.2)
    assert rounds == []
    project_autobuild.settle("p1", "agent:a")
    await asyncio.sleep(0.2)
    assert rounds == []  # agent:b is still mid-turn
    project_autobuild.settle("p1", "agent:b")
    await asyncio.sleep(0.2)

  try:
    asyncio.run(scenario())
  finally:
    project_autobuild.reset_for_tests()
  assert rounds == ["p1"]


def test_only_the_workspace_session_releases_its_hold_not_the_turns_terminal_row(client, auth, db, monkeypatch):
  """The run's ``agent_run_completed`` lands before the session's final
  publish: it asks for a build but cannot release the hold, and neither can
  a member's save. Only the session's settle, after that publish, does."""
  from app import project_feed
  from app.project_activity import append_project_change
  rounds = _scheduled(monkeypatch)
  monkeypatch.setattr(project_feed, "_loop", None)
  project_id, _current = _project(client, auth, db, [])

  async def scenario():
    project_feed.bind_loop(asyncio.get_running_loop())
    project_autobuild.hold(project_id, "agent:c1")
    append_project_change(db, project_id=project_id, kind="file_saved", path="index.jsx",
                          actor_key="member:mo", display_name="Mo")
    db.commit()
    append_project_change(db, project_id=project_id, kind="agent_run_completed", path=None,
                          actor_key="agent:c1", display_name="Agent")
    db.commit()
    await asyncio.sleep(0.2)
    assert rounds == [], "the session has not published its last edits yet"
    project_autobuild.settle(project_id, "agent:c1")  # the session's final publish landed
    await asyncio.sleep(0.2)

  try:
    asyncio.run(scenario())
  finally:
    project_autobuild.reset_for_tests()
  assert rounds == [project_id]


def test_past_the_limit_an_open_workspace_session_keeps_holding(monkeypatch):
  """Expiry follows the session, not the provider: a session still open
  (its provider may already be gone) keeps the hold."""
  from app import agent_workspaces
  rounds = _scheduled(monkeypatch, MAX_HOLD_S=0.2)
  monkeypatch.setitem(agent_workspaces._in_use, "c2", 1)

  async def scenario():
    project_autobuild.hold("p1", "agent:c2")
    project_autobuild.source_changed("p1")
    await asyncio.sleep(0.6)
    assert rounds == []
    agent_workspaces._in_use.pop("c2")  # the session ended without settling
    await asyncio.sleep(0.5)

  try:
    asyncio.run(scenario())
  finally:
    project_autobuild.reset_for_tests()
  assert rounds == ["p1"]


def test_a_lost_turns_hold_is_released_but_a_still_running_turn_keeps_holding(monkeypatch):
  """Past the hold limit, only a turn whose session is gone stops holding: a
  long turn still publishing never exposes its unfinished sources to a build."""
  rounds = _scheduled(monkeypatch, MAX_HOLD_S=0.3)
  alive = {"long"}
  monkeypatch.setattr(project_autobuild, "_turn_running",
                      lambda turn: turn.removeprefix("agent:") in alive)

  async def scenario():
    project_autobuild.hold("p1", "agent:long")
    project_autobuild.hold("p1", "agent:crashed")
    project_autobuild.source_changed("p1")
    await asyncio.sleep(0.8)
    assert rounds == [], "the running turn still holds past the limit"
    alive.clear()  # its run ended without settling
    await asyncio.sleep(0.5)

  try:
    asyncio.run(scenario())
  finally:
    project_autobuild.reset_for_tests()
  assert rounds == ["p1"]
