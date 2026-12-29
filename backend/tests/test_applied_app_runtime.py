"""Applied source files are immutable to editing and retained while in use."""

import asyncio
import fcntl
import json
import shutil
import tempfile
from datetime import datetime
from pathlib import Path

import pytest

from app import applied_app_runtime as runtime, models
from app.config import get_settings


def _legacy_app(db):
  source = Path(get_settings().data_dir) / "apps" / "legacy-runtime-test"
  source.mkdir(parents=True, exist_ok=True)
  (source / "job.sh").write_text("deployed script")
  row = models.App(name="Legacy", slug="legacy-runtime-test", description="",
                   source_dir=str(source), jsx_source="export default () => null")
  db.add(row)
  db.commit()
  return row, source


def test_legacy_baseline_freezes_deployed_files_once_and_never_refreezes(db):
  row, source = _legacy_app(db)
  (source / ".git").mkdir()
  (source / ".git" / "config").write_text("repository-only fixture")
  (source / "link.sh").symlink_to(source / "job.sh")
  migrated, warnings = runtime.bootstrap_legacy_runtimes(db)
  assert migrated == 1
  assert warnings == []
  baseline = runtime.runtime_root(row)
  assert (baseline / "job.sh").read_text() == "deployed script"
  assert not (baseline / ".git").exists()
  assert not (baseline / "link.sh").is_symlink()

  (source / "job.sh").write_text("later dirty edit")
  assert runtime.bootstrap_legacy_runtimes(db) == (0, [])
  assert (baseline / "job.sh").read_text() == "deployed script"
  shutil.rmtree(baseline)
  assert runtime.bootstrap_legacy_runtimes(db) == (0, [])
  with pytest.raises(runtime.AppliedRuntimeUnavailable):
    runtime.runtime_root(row)


def test_legacy_migration_receipt_does_not_recapture_after_partial_failure(db, monkeypatch):
  row, source = _legacy_app(db)
  original = runtime.shutil.copytree

  def fail(*args, **kwargs):
    raise OSError("simulated migration copy failure")

  monkeypatch.setattr(runtime.shutil, "copytree", fail)
  count, warnings = runtime.bootstrap_legacy_runtimes(db)
  assert count == 0
  assert "simulated migration copy failure" in warnings[0]
  monkeypatch.setattr(runtime.shutil, "copytree", original)
  (source / "job.sh").write_text("post-migration edit")
  assert runtime.bootstrap_legacy_runtimes(db) == (0, [])
  with pytest.raises(runtime.AppliedRuntimeUnavailable):
    runtime.runtime_root(row)


@pytest.mark.parametrize("reader", ["job", "static"])
def test_runtime_pruning_waits_for_readers_then_keeps_current_and_previous(db, reader):
  row, _ = _legacy_app(db)
  revisions = [str(index) * 40 for index in range(1, 5)]
  row.runtime_revision = revisions[-1]
  db.commit()
  for revision in revisions:
    root = runtime.runtime_parent(row.id) / revision
    root.mkdir(parents=True)
    (root / "job.sh").write_text(revision)
  if reader == "job":
    lock_dir = Path(get_settings().data_dir) / "run" / "app-job-locks"
    lock_dir.mkdir(parents=True, exist_ok=True)
    pin = (lock_dir / f"{row.id}.lock").open("a")
    fcntl.flock(pin, fcntl.LOCK_EX)
  else:
    pin = runtime.hold_runtime(row.id)
  try:
    assert runtime.prune_runtime(row, previous_revision=revisions[-2]) == 0
    assert all((runtime.runtime_parent(row.id) / revision).is_dir() for revision in revisions)
  finally:
    pin.close()
  assert runtime.prune_runtime(row, previous_revision=revisions[-2]) == 2
  assert {path.name for path in runtime.runtime_parent(row.id).iterdir()} == set(revisions[-2:])


@pytest.mark.asyncio
async def test_async_runtime_pin_does_not_block_loop_and_closes_cancelled_attempts(db, monkeypatch):
  row, _ = _legacy_app(db)
  lock_dir = Path(get_settings().data_dir) / "run" / "app-runtime-readers"
  lock_dir.mkdir(parents=True, exist_ok=True)
  exclusive = (lock_dir / f"{row.id}.lock").open("a")
  fcntl.flock(exclusive, fcntl.LOCK_EX)
  attempts = []
  original_flock = runtime.fcntl.flock

  def track_attempt(handle, operation):
    if operation == fcntl.LOCK_SH | fcntl.LOCK_NB:
      attempts.append(handle)
    return original_flock(handle, operation)

  monkeypatch.setattr(runtime.fcntl, "flock", track_attempt)
  task = asyncio.create_task(runtime.hold_runtime_async(row.id))
  try:
    await asyncio.wait_for(asyncio.sleep(0.12), timeout=0.5)
    assert len(attempts) >= 2
    assert not task.done()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
      await asyncio.wait_for(task, timeout=0.5)
    assert all(handle.closed for handle in attempts)
  finally:
    task.cancel()
    exclusive.close()

  pin = await asyncio.wait_for(runtime.hold_runtime_async(row.id), timeout=0.5)
  assert not pin.closed
  pin.close()


def test_migration_preserves_deployed_ignored_static_but_pins_accepted_scripts(db):
  from app import app_git

  row, source = _legacy_app(db)
  app_git.commit_local(source, "accepted source")
  row.source_commit = app_git.head_sha(source, app_git.LOCAL_BRANCH)
  (source / "static").mkdir()
  (source / "static" / "asset.txt").write_text("deployed static")
  (source / "job.sh").write_text("unapplied script")
  db.commit()
  assert runtime.bootstrap_legacy_runtimes(db) == (1, [])
  root = runtime.runtime_root(row)
  assert (root / "job.sh").read_text() == "deployed script"
  assert (root / "static" / "asset.txt").read_text() == "deployed static"
  (source / "static" / "asset.txt").write_text("later edited static")
  assert (root / "static" / "asset.txt").read_text() == "deployed static"


def test_legacy_job_migration_makes_execution_contract_explicit(db):
  row, source = _legacy_app(db)
  (source / "mobius.json").write_text(
    '{"schedule":{"job":"job.sh"}}', encoding="utf-8",
  )
  assert runtime.bootstrap_legacy_runtimes(db) == (1, [])
  before = row.runtime_revision
  stale_receipt = (
    Path(get_settings().data_dir)
    / "app-runtime" / "job-execution-contract-migration.json"
  )
  stale_receipt.write_text('{"schema":1,"app_ids":[]}', encoding="utf-8")

  migrated, warnings = runtime.migrate_legacy_job_declarations(db)

  assert (migrated, warnings) == (1, [])
  assert row.runtime_revision != before
  accepted = runtime.runtime_root(row)
  assert (accepted / "job.sh").read_bytes() == (
    b"#!/usr/bin/env bash\ndeployed script"
  )
  assert runtime.migrate_legacy_job_declarations(db) == (0, [])

  # A selective database restore can point back at the accepted legacy tree
  # while the old receipt survives on disk. Current bytes, not that receipt,
  # decide whether the cutover runs again.
  row.runtime_revision = before
  db.commit()
  assert runtime.migrate_legacy_job_declarations(db) == (1, [])
  assert runtime.runtime_root(row) == accepted


def _app_with_pre_service_host_contract(db, *, service, **declared):
  source = Path(get_settings().data_dir) / "apps" / "service-contract-migration"
  source.mkdir(parents=True, exist_ok=True)
  manifest = {
    "id": "service-contract-migration",
    "name": "Service migration",
    "version": "1.0.0",
    "description": "test",
    "entry": "index.jsx",
    "source_files": ["service.py"],
    "service": service,
    **declared,
  }
  (source / "mobius.json").write_text(json.dumps(manifest))
  row = models.App(
    name="Service migration", slug="service-contract-migration",
    description="", source_dir=str(source),
    jsx_source="export default () => null",
    capability_contract={"schema": 6, "reviewed": "older-host"},
  )
  db.add(row)
  db.commit()
  runtime.runtime_parent(row.id).parent.mkdir(parents=True, exist_ok=True)
  staged = Path(tempfile.mkdtemp(
    prefix=".service-contract-", dir=runtime.runtime_parent(row.id).parent,
  ))
  (staged / "mobius.json").write_text(json.dumps(manifest))
  (staged / "service.py").write_text("print('{}')\n")
  runtime.publish_runtime(row, runtime._prepared(staged))
  db.commit()
  return row, source


@pytest.mark.parametrize("service_id", [None, "accepted-service"])
def test_service_contract_migration_uses_only_the_accepted_runtime(db, service_id):
  row, source = _app_with_pre_service_host_contract(
    db, service={"entry": "service.py", "access": "self",
                 **({"id": service_id} if service_id else {})},
  )
  previous_updated = row.updated_at
  live_manifest = json.loads((source / "mobius.json").read_text())
  live_manifest["service"]["access"] = "public"
  live_manifest["service"]["id"] = "unreviewed-service"
  live_manifest["id"] = "unreviewed-package"
  (source / "mobius.json").write_text(json.dumps(live_manifest))

  migrated, warnings = runtime.migrate_accepted_service_contracts(db)

  assert (migrated, warnings) == (1, [])
  assert row.capability_contract == {
    "schema": 6,
    "reviewed": "older-host",
    "service": {
      "id": service_id or "service-contract-migration",
      "entry": "service.py",
      "access": "self",
      "protocol": "json-v1",
      "max_request_bytes": 8 * 1024 * 1024,
      "max_response_bytes": 8 * 1024 * 1024,
    },
  }
  assert row.updated_at == previous_updated
  assert runtime.migrate_accepted_service_contracts(db) == (0, [])


def test_creations_accepted_by_an_older_host_are_picked_up_from_the_accepted_runtime(db):
  creations = {"version": 1, "records": "items", "open": "item"}
  row, source = _app_with_pre_service_host_contract(db, service=None, contributes={"creations": creations})
  previous_updated = row.updated_at
  live_manifest = json.loads((source / "mobius.json").read_text())
  live_manifest["contributes"]["creations"]["records"] = "unreviewed"
  (source / "mobius.json").write_text(json.dumps(live_manifest))

  assert runtime.adopt_accepted_creations(db) == (1, [])

  assert row.capability_contract == {
    "schema": 6, "reviewed": "older-host",
    "contributes": {"actions": [], "components": [], "parts": [], "creations": creations},
  }
  assert row.updated_at == previous_updated
  assert runtime.adopt_accepted_creations(db) == (0, [])


def test_a_bad_accepted_creations_declaration_stays_inactive(db):
  row, _source = _app_with_pre_service_host_contract(
    db, service=None, contributes={"creations": {"version": 1, "records": "../items", "open": "item"}})
  adopted, warnings = runtime.adopt_accepted_creations(db)
  assert adopted == 0 and "one folder name" in warnings[0]
  assert "contributes" not in row.capability_contract


def test_invalid_accepted_service_contract_stays_inactive_and_retries(db):
  row, _source = _app_with_pre_service_host_contract(
    db, service={"entry": "missing.py", "access": "self"},
  )

  first = runtime.migrate_accepted_service_contracts(db)

  assert first[0] == 0
  assert "source_files" in first[1][0]
  assert "service" not in row.capability_contract
  accepted = runtime.runtime_root(row)
  staged = Path(tempfile.mkdtemp(
    prefix=".service-contract-repair-", dir=runtime.runtime_parent(row.id).parent,
  ))
  shutil.copytree(accepted, staged, dirs_exist_ok=True)
  manifest = json.loads((staged / "mobius.json").read_text())
  manifest["source_files"] = ["missing.py"]
  (staged / "mobius.json").write_text(json.dumps(manifest))
  (staged / "missing.py").write_text("print('{}')\n")
  runtime.publish_runtime(row, runtime._prepared(staged))
  db.commit()
  assert runtime.migrate_accepted_service_contracts(db) == (1, [])
  assert row.capability_contract["service"]["entry"] == "missing.py"


def test_legacy_job_migration_includes_tombstones(db):
  row, source = _legacy_app(db)
  (source / "mobius.json").write_text(
    '{"schedule":{"job":"job.sh"}}', encoding="utf-8",
  )
  (source / "job.sh").write_text("echo accepted\n", encoding="utf-8")
  row.deleted_at = datetime(2026, 9, 12, 12)
  db.commit()
  assert runtime.bootstrap_legacy_runtimes(db) == (1, [])

  assert runtime.migrate_legacy_job_declarations(db) == (1, [])

  accepted = runtime.runtime_root(row) / "job.sh"
  assert accepted.read_text(encoding="utf-8") == (
    "#!/usr/bin/env bash\necho accepted\n"
  )


def test_legacy_job_migration_leaves_a_declared_job_alone_whatever_its_mode(db):
  row, source = _legacy_app(db)
  (source / "mobius.json").write_text(
    '{"schedule":{"job":"job.sh"}}', encoding="utf-8",
  )
  (source / "job.sh").write_text("#!/usr/bin/env bash\necho ok\n")
  (source / "job.sh").chmod(0o644)
  assert runtime.bootstrap_legacy_runtimes(db) == (1, [])
  before = row.runtime_revision

  assert runtime.migrate_legacy_job_declarations(db) == (0, [])
  assert row.runtime_revision == before


def test_legacy_job_migration_retries_an_unrepairable_runtime(db):
  _row, source = _legacy_app(db)
  (source / "mobius.json").write_text(
    '{"schedule":{"job":"job.sh"}}', encoding="utf-8",
  )
  (source / "job.sh").write_text("#!relative-interpreter\nexit 0\n")
  assert runtime.bootstrap_legacy_runtimes(db) == (1, [])

  first = runtime.migrate_legacy_job_declarations(db)
  second = runtime.migrate_legacy_job_declarations(db)

  assert first[0] == second[0] == 0
  assert "absolute interpreter" in first[1][0]
  assert "absolute interpreter" in second[1][0]
  assert not (
    Path(get_settings().data_dir)
    / "app-runtime"
    / "job-execution-contract-migration.json"
  ).exists()


def test_same_source_commit_with_new_generated_assets_gets_new_runtime_pointer(db):
  from app import app_git

  row, source = _legacy_app(db)
  app_git.commit_local(source, "accepted package source")
  row.source_commit = app_git.head_sha(source, app_git.LOCAL_BRANCH)
  first = runtime.publish_runtime(row, runtime.prepare_runtime(
    source, row.source_commit, static_assets={"asset.txt": b"first"},
  ))
  db.commit()
  source_commit = row.source_commit
  second = runtime.publish_runtime(row, runtime.prepare_runtime(
    source, row.source_commit, static_assets={"asset.txt": b"second"},
  ))
  db.commit()
  assert source_commit == row.source_commit
  assert first != second
  assert runtime.runtime_root(row) == second
  assert (first / "static" / "asset.txt").read_bytes() == b"first"
  assert (second / "static" / "asset.txt").read_bytes() == b"second"


def test_static_response_releases_pin_when_send_fails(tmp_path):
  import asyncio
  from starlette.responses import FileResponse
  from app.main import _RuntimePinnedResponse

  target = tmp_path / "asset.txt"
  target.write_text("accepted asset")
  pin = (tmp_path / "pin").open("a")
  response = _RuntimePinnedResponse(FileResponse(target), pin)

  async def failed_send(_message):
    raise OSError("client disconnected")

  async def receive():
    return {"type": "http.disconnect"}

  with pytest.raises(OSError, match="client disconnected"):
    asyncio.run(response({"type": "http", "method": "GET", "headers": [],
                          "extensions": {}}, receive, failed_send))
  assert pin.closed


def test_preserving_absent_package_manifest_removes_draft_manifest(db):
  from app import app_git

  row, source = _legacy_app(db)
  (source / "mobius.json").write_text('{"schedule":{"job":"draft.sh"}}')
  app_git.commit_local(source, "draft source manifest")
  row.source_commit = app_git.head_sha(source, app_git.LOCAL_BRANCH)
  staged = runtime.prepare_runtime(source, row.source_commit, runtime_manifest=None)
  root = runtime.publish_runtime(row, staged)
  db.commit()
  assert not (root / "mobius.json").exists()
