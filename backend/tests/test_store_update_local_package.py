"""A Store update merges package declarations the way it merges source.

Once the owner makes an installed Store app's local ``mobius.json``
authoritative (``apply --accept-local-package``), a later Store update must
take the live contract, version and other declarations from the MERGED
manifest it actually writes, so the code it runs keeps the access the owner
accepted. A local manifest edit that was never accepted must never widen the
app through an update.
"""

from __future__ import annotations

import json
from pathlib import Path

from app import app_consent, app_git, applied_app_runtime, models, pending_update
from app.app_capabilities import contract_from_manifest
from app.config import get_settings
from test_app_fixtures import accept_app_consent
from tests.test_apps_install import (  # noqa: F401 - fixture
  CLONE_CARDS_V1,
  CLONE_INDEX_V1,
  _install_clone_fixture,
  _install_simple,
  _make_clone_fixture,
  _png_bytes,
  _press_reviewed_update,
  _publish_clone_files,
  _resolve_in,
  _stub_resolver_run_chat,
  bypass_url_validation,
)


def _manifest(app_id: str, **changes) -> dict:
  return {
    "id": app_id,
    "name": "Local Package",
    "version": "1.0.0",
    "description": "Store app with local package edits",
    "entry": "index.jsx",
    "permissions": {"cross_app_access": "none", "share_with_apps": "none"},
    **changes,
  }


def _text(manifest: dict) -> str:
  # One key per line, so line merges see local and upstream edits apart.
  return json.dumps(manifest, indent=2) + "\n"


def _installed_store_app(client, auth, tmp_path, app_id):
  base = f"https://raw.githubusercontent.com/example/{app_id}/main/"
  manifest = _manifest(app_id)
  work, bare, _ = _make_clone_fixture(tmp_path, CLONE_INDEX_V1, CLONE_CARDS_V1)
  _publish_clone_files(work, bare, {"mobius.json": _text(manifest)})
  installed = _install_clone_fixture(
    client, auth, base, manifest, CLONE_INDEX_V1, CLONE_CARDS_V1, bare,
  )
  assert installed.status_code == 201, installed.text
  source_dir = Path(get_settings().data_dir) / "apps" / app_id
  return base, work, bare, installed.json()["id"], source_dir


def _edit_locally(source_dir: Path, manifest: dict) -> None:
  (source_dir / "mobius.json").write_text(_text(manifest))
  (source_dir / "index.jsx").write_text(
    CLONE_INDEX_V1.replace("TITLE_V1", "TITLE_LOCAL"),
  )


def _apply(client, auth, source_dir: Path, **body):
  return client.post("/api/apps/apply", headers=auth, json={
    "source_dir": str(source_dir), **body,
  })


def _row(db, app_id: int) -> models.App:
  return db.query(models.App).populate_existing().filter_by(id=app_id).one()


def _merged_manifest(source_dir: Path) -> dict:
  return json.loads(app_git.read_blob(source_dir, app_git.LOCAL_BRANCH, "mobius.json"))


def _authoritative_app(client, auth, db, tmp_path, app_id):
  """An installed Store app whose local package (one more permission, a
  higher version and local code) the owner accepted, access included."""
  base, work, bare, store_id, source_dir = _installed_store_app(
    client, auth, tmp_path, app_id,
  )
  local = _manifest(app_id, version="1.1.0", permissions={
    "cross_app_access": "none", "share_with_apps": "none",
    "github_access": True,
  })
  _edit_locally(source_dir, local)
  applied = _apply(client, auth, source_dir, accept_local_package=True)
  assert applied.status_code == 200, applied.text
  accept_app_consent(client, auth, store_id)
  row = _row(db, store_id)
  assert row.github_access is True
  assert app_consent.status(row) == "accepted"
  return base, work, bare, store_id, source_dir


def test_store_update_keeps_the_accepted_local_package_and_its_access(
  client, auth, db, tmp_path, bypass_url_validation,
):
  app_id = "local-package-kept"
  base, work, bare, store_id, source_dir = _authoritative_app(
    client, auth, db, tmp_path, app_id,
  )
  accepted = _row(db, store_id).accepted_consent
  _publish_clone_files(work, bare, {
    "mobius.json": _text(_manifest(app_id, version="2.0.0")),
    "cards.js": CLONE_CARDS_V1.replace("FOOTER_V1", "FOOTER_V2"),
  })

  updated = _press_reviewed_update(client, auth, store_id, bare, base + "mobius.json")

  assert updated.status_code == 201, updated.text
  assert updated.json()["mode"] == "update", updated.text
  assert "TITLE_LOCAL" in (source_dir / "index.jsx").read_text()
  assert "FOOTER_V2" in (source_dir / "cards.js").read_text()
  merged = _merged_manifest(source_dir)
  assert merged["permissions"]["github_access"] is True
  assert merged["version"] == "2.0.0"
  row = _row(db, store_id)
  # The live row describes the merged package the running code came from.
  assert row.github_access is True
  assert row.version == "2.0.0"
  assert row.capability_contract == contract_from_manifest(merged)
  runtime = applied_app_runtime.runtime_root(row) / "mobius.json"
  assert json.loads(runtime.read_text()) == merged
  # Nothing new was asked for, so the owner is not asked again.
  assert row.accepted_consent == accepted
  assert app_consent.needed_rows(row) == []
  assert app_consent.status(row) == "accepted"


def test_store_update_onto_an_accepted_local_package_asks_only_for_new_access(
  client, auth, db, tmp_path, bypass_url_validation,
):
  app_id = "local-package-new-access"
  base, work, bare, store_id, source_dir = _authoritative_app(
    client, auth, db, tmp_path, app_id,
  )
  _publish_clone_files(work, bare, {"mobius.json": _text(_manifest(
    app_id, version="2.0.0", permissions={
      "cross_app_access": "none", "share_with_apps": "none",
      "chat_log_access": "summary",
    },
  ))})

  updated = _press_reviewed_update(client, auth, store_id, bare, base + "mobius.json")

  assert updated.status_code == 201, updated.text
  assert updated.json()["mode"] == "update", updated.text
  row = _row(db, store_id)
  assert row.github_access is True
  assert row.chat_log_access == "summary"
  assert [r["id"] for r in app_consent.needed_rows(row)] == ["chat_log_access"]


def test_conflicting_manifest_edits_wait_for_the_resolver_and_keep_its_answer(
  client, auth, db, tmp_path, bypass_url_validation,
):
  app_id = "local-package-conflict"
  base, work, bare, store_id, source_dir = _authoritative_app(
    client, auth, db, tmp_path, app_id,
  )
  _publish_clone_files(work, bare, {"mobius.json": _text(_manifest(
    app_id, version="2.0.0", permissions={
      "cross_app_access": "none", "share_with_apps": "none",
      "github_access": False,
    },
  ))})

  updated = _press_reviewed_update(client, auth, store_id, bare, base + "mobius.json")

  assert updated.status_code == 201, updated.text
  assert updated.json()["mode"] == "conflict", updated.text
  assert "mobius.json" in updated.json()["conflict_paths"]
  row = _row(db, store_id)
  assert row.github_access is True
  assert row.version == "1.1.0"

  opened = client.post(f"/api/apps/{store_id}/conflict-resolver-chat", headers=auth)
  assert opened.status_code == 200, opened.text
  resolved = _manifest(app_id, version="2.0.0", permissions={
    "cross_app_access": "none", "share_with_apps": "none",
    "github_access": True,
  })
  _resolve_in(pending_update.pending_update_worktree(source_dir), {
    "mobius.json": _text(resolved),
  })
  finished = client.post(
    "/api/apps/resolve-update", headers=auth, json={"source_dir": str(source_dir)},
  )

  assert finished.status_code == 200, finished.text
  row = _row(db, store_id)
  assert row.version == "2.0.0"
  assert row.github_access is True
  assert app_consent.status(row) == "accepted"


def test_store_update_keeps_the_accepted_icon_static_files_and_job(
  client, auth, db, tmp_path, bypass_url_validation,
):
  app_id = "local-package-files"
  base, work, bare, store_id, source_dir = _installed_store_app(
    client, auth, tmp_path, app_id,
  )
  (source_dir / "icon.png").write_bytes(_png_bytes())
  (source_dir / "words.txt").write_text("local words")
  (source_dir / "job.sh").write_text("#!/bin/sh\necho local\n")
  _edit_locally(source_dir, _manifest(
    app_id, version="1.1.0", icon="icon.png",
    static_assets={"words.txt": "words.txt"},
    schedule={"default": "0 6 * * *", "job": "job.sh"},
  ))
  applied = _apply(client, auth, source_dir, accept_local_package=True)
  assert applied.status_code == 200, applied.text
  accept_app_consent(client, auth, store_id)
  icon = _row(db, store_id).icon_png
  assert icon is not None
  _publish_clone_files(work, bare, {
    "mobius.json": _text(_manifest(app_id, version="2.0.0")),
  })

  updated = _press_reviewed_update(client, auth, store_id, bare, base + "mobius.json")

  assert updated.status_code == 201, updated.text
  assert updated.json()["mode"] == "update", updated.text
  row = _row(db, store_id)
  assert row.version == "2.0.0"
  assert row.icon_png == icon
  assert (source_dir / "static" / "words.txt").read_text() == "local words"
  runtime = applied_app_runtime.runtime_root(row)
  assert (runtime / "static" / "words.txt").read_text() == "local words"
  assert (source_dir / "job.sh").stat().st_mode & 0o111


def test_an_update_that_leaves_no_complete_package_is_refused(
  client, auth, db, tmp_path, bypass_url_validation,
):
  """Git can merge cleanly and still leave out a file the package declares."""
  app_id = "local-package-incomplete"
  base, work, bare, store_id, source_dir = _installed_store_app(
    client, auth, tmp_path, app_id,
  )
  _edit_locally(source_dir, _manifest(
    app_id, version="1.1.0", source_files=["cards.js"],
  ))
  applied = _apply(client, auth, source_dir, accept_local_package=True)
  assert applied.status_code == 200, applied.text
  (work / "cards.js").unlink()
  _publish_clone_files(work, bare, {
    "mobius.json": _text(_manifest(app_id, version="2.0.0")),
  })

  updated = _press_reviewed_update(client, auth, store_id, bare, base + "mobius.json")

  assert updated.status_code == 409, updated.text
  assert updated.json()["detail"]["code"] == "merged_package_invalid"
  assert "cards.js" in updated.json()["detail"]["message"]
  assert _row(db, store_id).version == "1.1.0"
  assert (source_dir / "cards.js").exists()


def test_unaccepted_local_manifest_edit_never_widens_access_through_an_update(
  client, auth, db, tmp_path, bypass_url_validation,
):
  """Without the owner's local-package acceptance the reviewed Store manifest
  stays the only source of access, even though Git keeps the local file."""
  app_id = "local-package-unaccepted"
  base, work, bare, store_id, source_dir = _installed_store_app(
    client, auth, tmp_path, app_id,
  )
  _edit_locally(source_dir, _manifest(app_id, version="1.1.0", permissions={
    "cross_app_access": "none", "share_with_apps": "none",
    "github_access": True,
  }))
  applied = _apply(client, auth, source_dir)
  assert applied.status_code == 200, applied.text
  upstream = _manifest(app_id, version="2.0.0")
  _publish_clone_files(work, bare, {
    "mobius.json": _text(upstream),
    "cards.js": CLONE_CARDS_V1.replace("FOOTER_V1", "FOOTER_V2"),
  })

  updated = _press_reviewed_update(client, auth, store_id, bare, base + "mobius.json")

  assert updated.status_code == 201, updated.text
  assert updated.json()["mode"] == "update", updated.text
  assert _merged_manifest(source_dir)["permissions"]["github_access"] is True
  row = _row(db, store_id)
  assert row.github_access is False
  assert row.capability_contract == contract_from_manifest(upstream)
  runtime = applied_app_runtime.runtime_root(row) / "mobius.json"
  assert json.loads(runtime.read_text()) == upstream


def test_a_resolved_conflict_does_not_count_as_an_accepted_local_package(
  client, auth, db, tmp_path, bypass_url_validation,
):
  """A parked update already moved the recorded release, not the live package."""
  app_id = "local-package-resolved"
  base, work, bare, store_id, source_dir = _installed_store_app(
    client, auth, tmp_path, app_id,
  )
  (source_dir / "index.jsx").write_text(
    CLONE_INDEX_V1.replace("TITLE_V1", "TITLE_LOCAL"),
  )
  upstream = _manifest(app_id, version="2.0.0")
  _publish_clone_files(work, bare, {
    "mobius.json": _text(upstream),
    "index.jsx": CLONE_INDEX_V1.replace("TITLE_V1", "TITLE_V2"),
  })
  parked = _press_reviewed_update(client, auth, store_id, bare, base + "mobius.json")
  assert parked.json()["mode"] == "conflict", parked.text
  opened = client.post(f"/api/apps/{store_id}/conflict-resolver-chat", headers=auth)
  assert opened.status_code == 200, opened.text
  _resolve_in(pending_update.pending_update_worktree(source_dir), {
    "index.jsx": CLONE_INDEX_V1.replace("TITLE_V1", "TITLE_BOTH"),
    "mobius.json": _text({**upstream, "name": "Renamed by the resolver"}),
  })

  finished = client.post(
    "/api/apps/resolve-update", headers=auth, json={"source_dir": str(source_dir)},
  )

  assert finished.status_code == 200, finished.text
  assert "TITLE_BOTH" in (source_dir / "index.jsx").read_text()
  row = _row(db, store_id)
  assert row.version == "2.0.0"
  assert row.name == "Local Package"
  runtime = applied_app_runtime.runtime_root(row) / "mobius.json"
  assert json.loads(runtime.read_text()) == upstream


def test_an_app_without_a_repository_takes_the_store_manifest_as_before(
  client, auth, db, bypass_url_validation,
):
  app_id = "local-package-no-repo"
  base = f"https://{app_id}.test/repo/"
  installed = _install_simple(client, auth, base, _manifest(app_id))
  assert installed.status_code == 201, installed.text
  store_id = installed.json()["id"]
  source_dir = Path(get_settings().data_dir) / "apps" / app_id
  (source_dir / "mobius.json").write_text(_text(_manifest(
    app_id, version="1.1.0", schedule={"default": "0 6 * * *", "job": "job.sh"},
  )))
  (source_dir / "job.sh").write_text("#!/bin/sh\necho local\n")
  applied = _apply(client, auth, source_dir, accept_local_package=True)
  assert applied.status_code == 200, applied.text

  updated = _install_simple(
    client, auth, base, _manifest(app_id, version="2.0.0"),
  )

  assert updated.status_code == 201, updated.text
  assert updated.json()["mode"] == "update", updated.text
  assert _row(db, store_id).version == "2.0.0"
