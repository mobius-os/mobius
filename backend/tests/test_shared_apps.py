"""Shared app instances pin builds and keep membership separate from source."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from threading import Barrier
from pathlib import Path
from urllib.parse import urlsplit

import pytest
from fastapi import HTTPException
from sqlalchemy.orm.attributes import flag_modified

from app import models, shared_app_state
from app.config import get_settings
from app.deps import SharedAppPrincipal
from app.routes import shared_apps
from app.shared_app_retention import purge_expired_shared_apps
from app.timeutil import SOFT_DELETE_TTL, now_naive_utc


def _built_project(client, auth, db):
  response = client.post(
    "/api/projects", headers=auth,
    json={"name": "Together Board", "template_id": "blank"},
  )
  assert response.status_code == 200, response.text
  project_id = response.json()["id"]
  project = db.get(models.Project, project_id)
  root = Path(get_settings().data_dir) / project.root_path
  output = root / "artifacts" / "website" / "output"
  output.mkdir(parents=True)
  (output / "index.html").write_text("<h1>Pinned board</h1>")
  project.artifacts_json = [{
    "id": "website", "name": "Website", "builder": "website",
    "source": "index.html", "output_rel": "artifacts/website/output/index.html",
    "status": "ok",
  }]
  flag_modified(project, "artifacts_json")
  db.commit()
  return project, output


def _create_instance(client, auth, project_id):
  response = client.post(
    "/api/shared-apps", headers=auth,
    json={"project_id": project_id, "artifact_id": "website", "name": "Together Board"},
  )
  assert response.status_code == 201, response.text
  return response.json()


def test_shared_app_pins_build_and_confines_member_to_runtime(client, auth, db):
  project, output = _built_project(client, auth, db)
  instance = _create_instance(client, auth, project.id)
  (output / "index.html").write_text("<h1>Changed source build</h1>")

  invite = client.post(
    f"/api/shared-apps/{instance['id']}/invites", headers=auth,
    json={"invitee_name": "Morgan", "role": "editor"},
  )
  assert invite.status_code == 200, invite.text
  secret = urlsplit(invite.json()["join_url"]).fragment
  redeemed = client.post(
    "/api/shared-apps/invites/redeem",
    json={"invite": secret, "display_name": "Morgan"},
  )
  assert redeemed.status_code == 200, redeemed.text
  guest = {"Authorization": f"Bearer {redeemed.json()['access_token']}"}

  pinned = client.get(
    f"/api/shared-apps/{instance['id']}/output/index.html", headers=guest,
  )
  assert pinned.status_code == 200
  assert pinned.text == "<h1>Pinned board</h1>"
  assert client.get(f"/api/projects/{project.id}", headers=guest).status_code == 403

  other_project, _other_output = _built_project(client, auth, db)
  other = _create_instance(client, auth, other_project.id)
  assert client.get(f"/api/shared-apps/{other['id']}", headers=guest).status_code == 404
  assert client.post(
    "/api/shared-apps/invites/redeem",
    json={"invite": secret, "display_name": "Replay"},
  ).status_code == 410


def test_shared_state_is_path_version_checked_and_visible_to_members(client, auth, db):
  project, _output = _built_project(client, auth, db)
  instance = _create_instance(client, auth, project.id)
  invite = client.post(
    f"/api/shared-apps/{instance['id']}/invites", headers=auth,
    json={"role": "editor"},
  ).json()
  redeemed = client.post(
    "/api/shared-apps/invites/redeem",
    json={"invite": urlsplit(invite["join_url"]).fragment, "display_name": "Morgan"},
  ).json()
  guest = {"Authorization": f"Bearer {redeemed['access_token']}"}

  first = client.put(
    f"/api/shared-apps/{instance['id']}/state/board.json", headers=auth,
    json={"expected_version": None, "value": [{"title": "Owner card"}]},
  )
  assert first.status_code == 200, first.text
  first_version = first.json()["version"]
  member_state = client.get(
    f"/api/shared-apps/{instance['id']}/state", headers=guest,
  ).json()
  assert member_state["values"]["board.json"][0]["title"] == "Owner card"
  assert member_state["versions"]["board.json"] == first_version

  second = client.put(
    f"/api/shared-apps/{instance['id']}/state/board.json", headers=guest,
    json={"expected_version": first_version, "value": [{"title": "Together"}]},
  )
  assert second.status_code == 200, second.text
  stale = client.put(
    f"/api/shared-apps/{instance['id']}/state/board.json", headers=auth,
    json={"expected_version": first_version, "value": []},
  )
  assert stale.status_code == 409
  assert stale.json()["detail"]["version"] == second.json()["version"]

  changes = client.get(
    f"/api/shared-apps/{instance['id']}/changes?after=0", headers=guest,
  ).json()
  assert changes["truncated"] is False
  assert [(item["kind"], item["path"]) for item in changes["changes"]] == [
    ("set", "board.json"), ("set", "board.json"),
  ]
  assert changes["cursor"] == second.json()["change_id"]


def test_shared_state_accepts_only_one_writer_for_one_path_version(client, auth, db):
  project, _output = _built_project(client, auth, db)
  instance = _create_instance(client, auth, project.id)
  barrier = Barrier(2)

  def write(title):
    barrier.wait()
    return client.put(
      f"/api/shared-apps/{instance['id']}/state/board.json", headers=auth,
      json={"expected_version": None, "value": [{"title": title}]},
    )

  with ThreadPoolExecutor(max_workers=2) as pool:
    responses = list(pool.map(write, ["First", "Second"]))

  assert sorted(response.status_code for response in responses) == [200, 409]
  state = client.get(f"/api/shared-apps/{instance['id']}/state", headers=auth).json()
  assert state["values"]["board.json"][0]["title"] in {"First", "Second"}


def test_shared_state_allows_independent_paths_without_global_conflicts(client, auth, db):
  project, _output = _built_project(client, auth, db)
  instance = _create_instance(client, auth, project.id)

  first = client.put(
    f"/api/shared-apps/{instance['id']}/state/board.json", headers=auth,
    json={"expected_version": None, "value": ["card"]},
  )
  second = client.put(
    f"/api/shared-apps/{instance['id']}/state/settings.json", headers=auth,
    json={"expected_version": None, "value": {"compact": True}},
  )

  assert first.status_code == second.status_code == 200
  state = client.get(f"/api/shared-apps/{instance['id']}/state", headers=auth).json()
  assert state["values"] == {
    "board.json": ["card"], "settings.json": {"compact": True},
  }
  assert set(state["versions"]) == {"board.json", "settings.json"}


def test_shared_state_snapshot_cursor_cannot_skip_a_write_after_reading_values(
  client, auth, db, monkeypatch,
):
  project, _output = _built_project(client, auth, db)
  instance = _create_instance(client, auth, project.id)
  row = db.get(models.SharedAppInstance, instance["id"])
  principal = SharedAppPrincipal(owner=db.query(models.Owner).first(), role="owner")
  first = shared_app_state.write_state(
    db, row, principal, path="board.json", value=["first"],
    delete=False, expected_version=None,
  )
  lock = shared_app_state.state_lock(str(row.id))
  subsequent = {}

  @contextmanager
  def write_after_snapshot_unlock(instance_id):
    assert instance_id == str(row.id)
    with lock:
      yield
    # Deterministically admit a writer at the first lock-release boundary.
    # It must remain discoverable from the returned snapshot's cursor.
    if not subsequent:
      subsequent["started"] = True
      subsequent.update(shared_app_state.write_state(
        db, row, principal, path="board.json", value=["second"],
        delete=False, expected_version=first["version"],
      ))

  monkeypatch.setattr(shared_app_state, "state_lock", write_after_snapshot_unlock)
  snapshot = shared_apps.get_shared_app_state(str(row.id), principal, db)

  assert snapshot["values"] == {"board.json": ["first"]}
  assert snapshot["versions"] == {"board.json": first["version"]}
  assert snapshot["cursor"] == first["change_id"]
  changes = shared_app_state.list_changes(db, row, snapshot["cursor"])
  assert [item["id"] for item in changes["changes"]] == [subsequent["change_id"]]


@pytest.mark.parametrize(("path", "canonical"), [
  ("./board.json", "board.json"),
  ("folder/./board.json", "folder/board.json"),
  ("folder//board.json", "folder/board.json"),
  ("folder/board.json/", "folder/board.json"),
  ("", "board.json"),
  (".", "board.json"),
  ("folder/.", "folder"),
])
@pytest.mark.parametrize("delete", [False, True])
def test_shared_state_rejects_path_aliases_before_mutating_state_or_changes(
  client, auth, db, path, canonical, delete,
):
  project, _output = _built_project(client, auth, db)
  instance = _create_instance(client, auth, project.id)
  row = db.get(models.SharedAppInstance, instance["id"])
  principal = SharedAppPrincipal(owner=db.query(models.Owner).first(), role="owner")
  saved = shared_app_state.write_state(
    db, row, principal, path=canonical, value={"kept": True},
    delete=False, expected_version=None,
  )

  with pytest.raises(HTTPException) as rejected:
    shared_app_state.write_state(
      db, row, principal, path=path, value={"not": "saved"}, delete=delete,
      expected_version=saved["version"],
    )

  assert rejected.value.status_code == 400
  assert rejected.value.detail == "Invalid shared app data path."
  snapshot = shared_apps.get_shared_app_state(str(row.id), principal, db)
  assert snapshot["values"] == {canonical: {"kept": True}}
  assert snapshot["versions"] == {canonical: saved["version"]}
  assert snapshot["cursor"] == saved["change_id"]
  assert db.query(models.SharedAppChange).filter_by(instance_id=row.id).count() == 1


def test_shared_state_canonical_nested_key_round_trips_through_api(client, auth, db):
  project, _output = _built_project(client, auth, db)
  instance = _create_instance(client, auth, project.id)
  base = f"/api/shared-apps/{instance['id']}"
  path = "folder/board.json"
  saved = client.put(
    f"{base}/state/{path}", headers=auth,
    json={"value": {"kept": True}},
  )
  assert saved.status_code == 200, saved.text
  snapshot = client.get(f"{base}/state", headers=auth).json()
  assert snapshot["values"] == {path: {"kept": True}}
  assert snapshot["versions"] == {path: saved.json()["version"]}
  changes = client.get(f"{base}/changes?after=0", headers=auth).json()
  assert [item["path"] for item in changes["changes"]] == [path]


def test_shared_state_beneath_a_value_is_rejected_without_changing_it(client, auth, db):
  project, _output = _built_project(client, auth, db)
  instance = _create_instance(client, auth, project.id)
  base = f"/api/shared-apps/{instance['id']}/state"
  saved = client.put(
    f"{base}/board.json", headers=auth,
    json={"expected_version": None, "value": ["card"]},
  )
  assert saved.status_code == 200, saved.text

  for nested in ("board.json/cards.json", "board.json/deep/cards.json"):
    response = client.put(
      f"{base}/{nested}", headers=auth,
      json={"expected_version": None, "value": ["other"]},
    )
    assert response.status_code == 400, response.text
    assert response.json()["detail"]["code"] == "parent_is_file"

  deleted = client.put(
    f"{base}/board.json/cards.json", headers=auth,
    json={"expected_version": None, "delete": True},
  )
  assert deleted.status_code == 400, deleted.text
  assert deleted.json()["detail"]["code"] == "parent_is_file"

  state = client.get(base, headers=auth).json()
  assert state["values"] == {"board.json": ["card"]}


def test_shared_state_ignores_only_atomic_write_crash_artifacts(client, auth, db):
  project, _output = _built_project(client, auth, db)
  instance = _create_instance(client, auth, project.id)
  row = db.get(models.SharedAppInstance, instance["id"])
  root = shared_app_state.state_root(row)
  root.mkdir(parents=True, exist_ok=True)
  (root / ".board.json.deadbeef.tmp").write_bytes(b"{partial")
  (root / ".settings.json.abc12345.tmp").write_text(
    '{"phantom":true}', encoding="utf-8",
  )
  # Similar ordinary owner paths remain visible: only mkstemp's exact
  # eight-character atomic-write namespace is reserved.
  (root / ".board.json.owner.tmp").write_text(
    '{"kept":true}', encoding="utf-8",
  )

  state = client.get(
    f"/api/shared-apps/{instance['id']}/state", headers=auth,
  )

  assert state.status_code == 200, state.text
  assert state.json()["values"] == {
    ".board.json.owner.tmp": {"kept": True},
  }
  reserved_write = client.put(
    f"/api/shared-apps/{instance['id']}/state/.board.json.deadbeef.tmp",
    headers=auth,
    json={"expected_version": None, "value": {"not": "owner state"}},
  )
  assert reserved_write.status_code == 400
  assert reserved_write.json()["detail"] == "Invalid shared app data path."


def test_shared_app_reuses_identity_and_publishes_a_new_pinned_release(client, auth, db):
  project, output = _built_project(client, auth, db)
  instance = _create_instance(client, auth, project.id)
  repeated = client.post(
    "/api/shared-apps", headers=auth,
    json={"project_id": project.id, "artifact_id": "website"},
  )
  assert repeated.status_code == 200
  assert repeated.json()["id"] == instance["id"]

  client.put(
    f"/api/shared-apps/{instance['id']}/state/board.json", headers=auth,
    json={"expected_version": None, "value": ["kept"]},
  )
  (output / "index.html").write_text("<h1>Published again</h1>")
  published = client.put(f"/api/shared-apps/{instance['id']}/release", headers=auth)
  assert published.status_code == 200, published.text
  assert client.get(
    f"/api/shared-apps/{instance['id']}/output/index.html", headers=auth,
  ).text == "<h1>Published again</h1>"
  assert client.get(
    f"/api/shared-apps/{instance['id']}/state", headers=auth,
  ).json()["values"]["board.json"] == ["kept"]


def test_shared_app_owner_controls_access_and_can_recover_removal(client, auth, db):
  project, _output = _built_project(client, auth, db)
  instance = _create_instance(client, auth, project.id)
  invitation = client.post(
    f"/api/shared-apps/{instance['id']}/invites", headers=auth,
    json={"invitee_name": "Morgan", "role": "editor"},
  ).json()
  redeemed = client.post(
    "/api/shared-apps/invites/redeem",
    json={"invite": urlsplit(invitation["join_url"]).fragment, "display_name": "Morgan"},
  ).json()
  guest = {"Authorization": f"Bearer {redeemed['access_token']}"}
  member_id = redeemed["instance"]["member_id"]

  assert client.patch(
    f"/api/shared-apps/{instance['id']}/members/{member_id}", headers=auth,
    json={"role": "viewer"},
  ).status_code == 200
  assert client.put(
    f"/api/shared-apps/{instance['id']}/state/board.json", headers=guest,
    json={"expected_version": None, "value": []},
  ).status_code == 403
  assert client.delete(
    f"/api/shared-apps/{instance['id']}/members/{member_id}", headers=auth,
  ).status_code == 204
  assert client.get(f"/api/shared-apps/{instance['id']}", headers=guest).status_code == 401

  assert client.delete(f"/api/shared-apps/{instance['id']}", headers=auth).status_code == 204
  assert client.get(f"/api/shared-apps/{instance['id']}", headers=auth).status_code == 404
  recovered = client.post(f"/api/shared-apps/{instance['id']}/recover", headers=auth)
  assert recovered.status_code == 200
  assert recovered.json()["id"] == instance["id"]


def test_shared_app_recovery_does_not_duplicate_a_newer_instance(client, auth, db):
  project, _output = _built_project(client, auth, db)
  original = _create_instance(client, auth, project.id)
  assert client.delete(
    f"/api/shared-apps/{original['id']}", headers=auth,
  ).status_code == 204

  replacement = _create_instance(client, auth, project.id)
  assert replacement["id"] != original["id"]
  blocked = client.post(
    f"/api/shared-apps/{original['id']}/recover", headers=auth,
  )
  assert blocked.status_code == 409
  assert client.get(
    f"/api/shared-apps/{replacement['id']}", headers=auth,
  ).status_code == 200


def test_shared_app_output_rejects_a_snapshot_outside_its_owned_root(
  client, auth, db, tmp_path,
):
  project, _output = _built_project(client, auth, db)
  instance = _create_instance(client, auth, project.id)
  outside = tmp_path / "outside"
  outside.mkdir()
  (outside / "index.html").write_text("not shared", encoding="utf-8")
  row = db.get(models.SharedAppInstance, instance["id"])
  row.snapshot_path = str(outside)
  db.commit()

  response = client.get(
    f"/api/shared-apps/{instance['id']}/output/index.html", headers=auth,
  )
  assert response.status_code == 500
  assert response.json()["detail"] == "Shared app storage is misconfigured."


def test_expired_shared_app_removal_deletes_its_owned_snapshot(client, auth, db):
  project, _output = _built_project(client, auth, db)
  instance = _create_instance(client, auth, project.id)
  row = db.get(models.SharedAppInstance, instance["id"])
  snapshot_root = Path(get_settings().data_dir) / row.snapshot_path
  row.deleted_at = now_naive_utc() - (SOFT_DELETE_TTL * 2)
  db.commit()

  assert purge_expired_shared_apps(db) == [instance["id"]]
  assert db.get(models.SharedAppInstance, instance["id"]) is None
  assert not snapshot_root.parent.exists()


def test_shared_app_snapshot_is_assembled_in_a_marked_folder_the_sweep_finishes(
  client, auth, db, monkeypatch,
):
  project, _output = _built_project(client, auth, db)
  staged = []

  def interrupted_copy(_root, _artifact_id, _entry_rel, target):
    staged.append(Path(target))
    Path(target).mkdir(parents=True)
    raise OSError("disk full")

  monkeypatch.setattr(shared_apps, "_copy_built_output", interrupted_copy)
  with pytest.raises(OSError, match="disk full"):
    client.post(
      "/api/shared-apps", headers=auth,
      json={"project_id": project.id, "artifact_id": "website"},
    )
  assert staged[0].parent.name.startswith(".creating-")
  assert not staged[0].parent.exists()
  assert db.query(models.SharedAppInstance).count() == 0

  # A killed process runs no cleanup and leaves its half-copied snapshot.
  staged[0].mkdir(parents=True)
  purge_expired_shared_apps(db)
  assert not staged[0].parent.exists()


def test_project_removal_recovers_its_shared_app_but_not_old_guest_access(client, auth, db):
  project, _output = _built_project(client, auth, db)
  instance = _create_instance(client, auth, project.id)
  invitation = client.post(
    f"/api/shared-apps/{instance['id']}/invites", headers=auth,
    json={"role": "editor"},
  ).json()
  redeemed = client.post(
    "/api/shared-apps/invites/redeem",
    json={"invite": urlsplit(invitation["join_url"]).fragment, "display_name": "Morgan"},
  ).json()
  guest = {"Authorization": f"Bearer {redeemed['access_token']}"}

  assert client.delete(f"/api/projects/{project.id}", headers=auth).status_code == 204
  assert client.get(f"/api/shared-apps/{instance['id']}", headers=auth).status_code == 404
  assert client.get(f"/api/shared-apps/{instance['id']}", headers=guest).status_code == 401
  assert client.post(f"/api/projects/{project.id}/recover", headers=auth).status_code == 200
  assert client.get(f"/api/shared-apps/{instance['id']}", headers=auth).status_code == 200
  assert client.get(f"/api/shared-apps/{instance['id']}", headers=guest).status_code == 401


def test_shared_app_recovers_only_through_its_deleted_project(client, auth, db):
  from app.project_retention import purge_expired_project_tombstones

  project, _output = _built_project(client, auth, db)
  project_id = str(project.id)
  instance = _create_instance(client, auth, project.id)
  assert client.delete(f"/api/projects/{project_id}", headers=auth).status_code == 204

  refused = client.post(f"/api/shared-apps/{instance['id']}/recover", headers=auth)
  assert refused.status_code == 409
  assert refused.json()["detail"]["code"] == "project_deleted"
  assert refused.json()["detail"]["project_id"] == project_id
  # The instance stays part of the project's recovery unit.
  db.expire_all()
  assert db.get(models.SharedAppInstance, instance["id"]).deleted_at is not None
  assert client.post(f"/api/projects/{project_id}/recover", headers=auth).status_code == 200
  assert client.get(f"/api/shared-apps/{instance['id']}", headers=auth).status_code == 200

  assert client.delete(f"/api/projects/{project_id}", headers=auth).status_code == 204
  db.expire_all()
  expired_at = now_naive_utc() - (SOFT_DELETE_TTL * 2)
  db.get(models.Project, project_id).deleted_at = expired_at
  db.commit()
  assert client.post(
    f"/api/shared-apps/{instance['id']}/recover", headers=auth,
  ).status_code == 409
  assert purge_expired_project_tombstones(db) == [project_id]


def test_expired_project_removal_purges_its_shared_app_snapshot(client, auth, db):
  from app.project_retention import purge_expired_project_tombstones

  project, _output = _built_project(client, auth, db)
  project_id = str(project.id)
  instance = _create_instance(client, auth, project.id)
  shared = db.get(models.SharedAppInstance, instance["id"])
  snapshot_root = Path(get_settings().data_dir) / shared.snapshot_path
  assert client.delete(f"/api/projects/{project.id}", headers=auth).status_code == 204
  expired_at = now_naive_utc() - (SOFT_DELETE_TTL * 2)
  db.get(models.Project, project.id).deleted_at = expired_at
  db.get(models.SharedAppInstance, instance["id"]).deleted_at = expired_at
  db.commit()

  assert purge_expired_project_tombstones(db) == [project_id]
  assert db.get(models.SharedAppInstance, instance["id"]) is None
  assert not snapshot_root.parent.exists()


def _share(client, auth, project_id):
  return client.post(
    "/api/shared-apps", headers=auth,
    json={"project_id": project_id, "artifact_id": "website"},
  )


def test_sharing_refuses_a_linked_output_or_a_link_inside_it(client, auth, db, tmp_path):
  outside = tmp_path / "outside"
  outside.mkdir()
  (outside / "index.html").write_text("owner secret")

  project, output = _built_project(client, auth, db)
  (output / "notes").symlink_to(outside)
  refused = _share(client, auth, project.id)
  assert refused.status_code == 422, refused.text
  (output / "notes").unlink()

  real = output.with_name("output-real")
  output.rename(real)
  output.symlink_to(outside)
  refused = _share(client, auth, project.id)
  assert refused.status_code == 422, refused.text
  assert not db.query(models.SharedAppInstance).count()


def test_sharing_refuses_a_folder_swapped_for_a_link_while_copying(
  client, auth, db, tmp_path, monkeypatch,
):
  outside = tmp_path / "outside"
  outside.mkdir()
  (outside / "secret.txt").write_text("owner secret")
  project, output = _built_project(client, auth, db)
  (output / "assets").mkdir()
  (output / "assets" / "app.js").write_text("ok")

  real_listdir = shared_apps.os.listdir

  def listdir_then_swap(fd):
    names = real_listdir(fd)
    if "assets" in names and (output / "assets").is_dir() and not (output / "assets").is_symlink():
      (output / "assets").rename(output / "assets-real")
      (output / "assets").symlink_to(outside)
    return names

  monkeypatch.setattr(shared_apps.os, "listdir", listdir_then_swap)
  refused = _share(client, auth, project.id)
  assert refused.status_code == 422, refused.text
  snapshots = Path(get_settings().data_dir) / "shared" / "app-instances"
  assert not list(snapshots.rglob("secret.txt")) if snapshots.exists() else True


def test_republish_refuses_a_linked_output_and_keeps_the_release(client, auth, db, tmp_path):
  outside = tmp_path / "outside"
  outside.mkdir()
  (outside / "index.html").write_text("owner secret")
  project, output = _built_project(client, auth, db)
  instance = _create_instance(client, auth, project.id)

  output.rename(output.with_name("output-real"))
  output.symlink_to(outside)
  refused = client.put(f"/api/shared-apps/{instance['id']}/release", headers=auth)
  assert refused.status_code == 422, refused.text
  assert client.get(
    f"/api/shared-apps/{instance['id']}/output/index.html", headers=auth,
  ).text == "<h1>Pinned board</h1>"


def test_sharing_counts_the_size_limit_on_copied_bytes(client, auth, db, monkeypatch):
  project, output = _built_project(client, auth, db)
  (output / "big.bin").write_bytes(b"x" * 64)
  monkeypatch.setattr(shared_apps, "_SNAPSHOT_MAX", 32)
  refused = _share(client, auth, project.id)
  assert refused.status_code == 413, refused.text


def test_sharing_without_a_built_entry_asks_for_a_build(client, auth, db):
  project, output = _built_project(client, auth, db)
  (output / "index.html").unlink()
  refused = _share(client, auth, project.id)
  assert refused.status_code == 409, refused.text
