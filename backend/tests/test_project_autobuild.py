"""A project's results rebuild by themselves when its files change."""

from __future__ import annotations

import asyncio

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
