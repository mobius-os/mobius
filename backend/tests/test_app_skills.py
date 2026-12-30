"""Manifest `skills` — validation + the post-commit shared-skill sync phase.

Same harness as test_apps_install.py: a mocked httpx.AsyncClient (no real
network), the cron-scaffold bypass, and — for the clone-path tests — a local
bare repo standing in for the GitHub catalog remote. The sync phase's
never-lose-work contract is the focus: an agent-edited (or unrecorded) skill
file must be git-snapshotted into the /data repo before being overwritten,
and left untouched when the snapshot cannot be guaranteed.
"""

import hashlib
import json
import os
import shutil
import stat
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest

from app import app_git
from app.config import get_settings

# Importing fixtures registers them for this module too (autouse included):
# the cron-scaffold bypass and resolver stub must cover these tests exactly
# as they cover test_apps_install's.
from tests.test_apps_install import (  # noqa: F401
  JSX,
  JSX_MULTI,
  _bypass_cron_scaffold,
  _fake_async_client,
  _fixture_commit,
  _stub_resolver_run_chat,
  bypass_url_validation,
)
from tests.test_skills_platform import _fake_fetch

BASE = "https://skills.test/repo/"


@pytest.fixture(autouse=True)
def _sync_tests_are_not_about_consent(monkeypatch):
  """These tests pin the sync machinery; consent has its own tests."""
  from app import app_consent

  monkeypatch.setattr(app_consent, "dormant", lambda app: False)

SKILL_V1 = "# contributing v1\nStudy existing work first.\n"
SKILL_V2 = "# contributing v2\nStage the plan, then the green light.\n"
SKILL_AGENT = "# contributing v1\nMy own hard-won addendum.\n"


def _skill_manifest(**over):
  m = {
    "id": "skilled",
    "name": "Skilled",
    "version": "1.0.0",
    "description": "Ships a shared skill",
    "entry": "index.jsx",
    "source_files": ["contributing.md"],
    "skills": ["contributing.md"],
    "permissions": {"cross_app_access": "none", "share_with_apps": "none"},
  }
  m.update(over)
  return m


def _install(client, auth, manifest, files, base=BASE):
  """POST /install with every `files` entry served at base+<rel>."""
  responses = {base + "mobius.json": (200, json.dumps(manifest).encode())}
  for rel, body in files.items():
    responses[base + rel] = (
      200, body if isinstance(body, bytes) else body.encode(),
    )
  with patch(
    "app.install.httpx.AsyncClient",
    side_effect=_fake_async_client(responses),
  ):
    return client.post("/api/apps/install", headers=auth, json={
      "manifest_url": base + "mobius.json",
    })


def _skills_dir() -> Path:
  return Path(get_settings().data_dir) / "shared" / "skills"


def _sidecar() -> dict:
  return json.loads(
    (_skills_dir() / ".app-skills.json").read_text(encoding="utf-8")
  )


def _sha(text: str) -> str:
  return hashlib.sha256(text.encode()).hexdigest()


@pytest.fixture
def data_git_repo():
  """A git repo at DATA_DIR standing in for the /data safety-net repo.

  Torn down after the test: DATA_DIR is one module-level tempdir shared by
  the whole suite, so a persistent .git would flip every later skill sync
  into the snapshot path.
  """
  data_dir = Path(get_settings().data_dir)
  subprocess.run(["git", "init", "-q", "-b", "main", str(data_dir)], check=True)
  # An initial commit so HEAD is born — partial (`--only`) commits are not
  # allowed on an unborn branch, and prod's entrypoint commits "init" too.
  subprocess.run(
    ["git", "-C", str(data_dir),
     "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
     "commit", "-q", "--allow-empty", "-m", "init"],
    check=True,
  )
  yield data_dir
  shutil.rmtree(data_dir / ".git", ignore_errors=True)


# --- validation -----------------------------------------------------------


def _expect_400(client, auth, manifest, needle):
  r = client.post("/api/apps/install", headers=auth, json={
    "manifest": manifest,
    "raw_base": "https://raw.githubusercontent.com/x/app/main/",
  })
  assert r.status_code == 400, r.text
  assert needle in r.json()["detail"]


def test_skills_must_be_an_array(client, auth):
  _expect_400(
    client, auth,
    _skill_manifest(skills="contributing.md"),
    "must be an array",
  )


def test_skills_count_capped(client, auth):
  names = [f"s{i}.md" for i in range(6)]
  _expect_400(
    client, auth,
    _skill_manifest(skills=names, source_files=names),
    "too many skills",
  )


@pytest.mark.parametrize("bad", [
  "notes.txt",          # not .md
  ".md",                # extension only
  42,                   # not a string
  "docs/contributing.md",  # directory
  "..\\contributing.md",   # backslash / traversal
  ".hidden.md",         # dotfile — skills-dir dotfiles are installer-owned
  "IMPORTANT do X.md",  # prose/prompt injection
  "<x>.md",             # markup-like prompt injection
])
def test_skills_entry_shape_rejected(client, auth, bad):
  _expect_400(
    client, auth,
    _skill_manifest(skills=[bad]),
    "skills[0]",
  )


def test_skills_must_be_root_source_files(client, auth):
  # Not listed in source_files at all.
  _expect_400(
    client, auth,
    _skill_manifest(source_files=None),
    "source_files",
  )
  # Listed, but nested — only ROOT basenames qualify (the sync phase reads
  # source_dir/<basename>).
  _expect_400(
    client, auth,
    _skill_manifest(source_files=["docs/contributing.md"]),
    "source_files",
  )


# --- sync phase: the P2 matrix ---------------------------------------------


def test_install_materializes_skill_with_record(
  client, auth, bypass_url_validation,
):
  """Absent target → written 0o664, sidecar records owner + sha."""
  r = _install(client, auth, _skill_manifest(), {
    "index.jsx": JSX, "contributing.md": SKILL_V1,
  })
  assert r.status_code == 201, r.text
  assert not any("skill" in w for w in r.json()["warnings"])
  target = _skills_dir() / "contributing.md"
  assert target.read_text() == SKILL_V1
  assert stat.S_IMODE(target.stat().st_mode) == 0o664
  rec = _sidecar()["contributing.md"]
  assert rec["app_id"] == r.json()["id"]
  assert rec["slug"] == "skilled"
  assert rec["sha256"] == _sha(SKILL_V1)
  assert rec["installed_at"]
  assert rec["manifest_url"]


def test_update_overwrites_unmodified_skill_silently(
  client, auth, bypass_url_validation,
):
  """sha == recorded → routine overwrite + re-record, no snapshot warning."""
  r1 = _install(client, auth, _skill_manifest(), {
    "index.jsx": JSX, "contributing.md": SKILL_V1,
  })
  assert r1.status_code == 201, r1.text
  r2 = _install(client, auth, _skill_manifest(version="2.0.0"), {
    "index.jsx": JSX, "contributing.md": SKILL_V2,
  })
  assert r2.status_code == 201, r2.text
  assert r2.json()["mode"] == "update"
  assert not any("skill" in w for w in r2.json()["warnings"])
  assert (_skills_dir() / "contributing.md").read_text() == SKILL_V2
  assert _sidecar()["contributing.md"]["sha256"] == _sha(SKILL_V2)


def test_modified_skill_is_snapshotted_then_overwritten(
  client, auth, bypass_url_validation, data_git_repo,
):
  """Agent-edited bytes land in a /data git commit BEFORE the overwrite."""
  r1 = _install(client, auth, _skill_manifest(), {
    "index.jsx": JSX, "contributing.md": SKILL_V1,
  })
  assert r1.status_code == 201, r1.text
  (_skills_dir() / "contributing.md").write_text(SKILL_AGENT)

  r2 = _install(client, auth, _skill_manifest(version="2.0.0"), {
    "index.jsx": JSX, "contributing.md": SKILL_V2,
  })
  assert r2.status_code == 201, r2.text
  assert any(
    "contributing.md: snapshotted then updated" in w
    for w in r2.json()["warnings"]
  ), r2.json()["warnings"]
  assert (_skills_dir() / "contributing.md").read_text() == SKILL_V2
  assert _sidecar()["contributing.md"]["sha256"] == _sha(SKILL_V2)
  # The snapshot commit exists, is scoped to the one file, and preserves the
  # agent's exact bytes.
  subjects = subprocess.run(
    ["git", "-C", str(data_git_repo), "log", "--format=%s",
     "--", "shared/skills/contributing.md"],
    capture_output=True, text=True, check=True,
  ).stdout
  assert (
    "pre-install snapshot of contributing.md (app skilled v2.0.0)"
    in subjects
  )
  snapshot = subprocess.run(
    ["git", "-C", str(data_git_repo), "show",
     "HEAD:shared/skills/contributing.md"],
    capture_output=True, text=True, check=True,
  ).stdout
  assert snapshot == SKILL_AGENT


def test_snapshot_failure_leaves_modified_skill_untouched(
  client, auth, bypass_url_validation, data_git_repo,
):
  """Snapshot blocked (index.lock) → NO overwrite, NO re-record, warning."""
  r1 = _install(client, auth, _skill_manifest(), {
    "index.jsx": JSX, "contributing.md": SKILL_V1,
  })
  assert r1.status_code == 201, r1.text
  (_skills_dir() / "contributing.md").write_text(SKILL_AGENT)
  (data_git_repo / ".git" / "index.lock").touch()

  r2 = _install(client, auth, _skill_manifest(version="2.0.0"), {
    "index.jsx": JSX, "contributing.md": SKILL_V2,
  })
  assert r2.status_code == 201, r2.text
  assert any(
    "contributing.md: left unchanged (snapshot failed" in w
    for w in r2.json()["warnings"]
  ), r2.json()["warnings"]
  assert (_skills_dir() / "contributing.md").read_text() == SKILL_AGENT
  assert _sidecar()["contributing.md"]["sha256"] == _sha(SKILL_V1)


def test_foreign_live_owner_is_never_clobbered(
  client, auth, bypass_url_validation,
):
  """A second live app declaring the same skill file is skipped + warned."""
  r1 = _install(client, auth, _skill_manifest(), {
    "index.jsx": JSX, "contributing.md": SKILL_V1,
  })
  assert r1.status_code == 201, r1.text
  r2 = _install(
    client, auth,
    _skill_manifest(id="other", name="Other"),
    {"index.jsx": JSX, "contributing.md": "# impostor\n"},
    base="https://other.test/repo/",
  )
  assert r2.status_code == 201, r2.text
  assert any(
    "contributing.md: owned by app skilled" in w
    for w in r2.json()["warnings"]
  ), r2.json()["warnings"]
  assert (_skills_dir() / "contributing.md").read_text() == SKILL_V1
  assert _sidecar()["contributing.md"]["app_id"] == r1.json()["id"]


def test_conflict_update_skips_skill_sync(
  client, auth, bypass_url_validation,
):
  """mode=conflict returns before the sync phase — old-code-served means
  old-skill-kept (never install new-version instructions for old code)."""
  m = _skill_manifest()
  r1 = _install(client, auth, m, {
    "index.jsx": JSX_MULTI, "contributing.md": SKILL_V1,
  })
  assert r1.status_code == 201, r1.text
  app_dir = Path(get_settings().data_dir) / "apps" / "skilled"
  (app_dir / "index.jsx").write_text(
    JSX_MULTI.replace("ORIGINAL TITLE", "AGENT TITLE"), encoding="utf-8",
  )

  r2 = _install(client, auth, {**m, "version": "2.0.0"}, {
    "index.jsx": JSX_MULTI.replace("ORIGINAL TITLE", "UPSTREAM TITLE"),
    "contributing.md": SKILL_V2,
  })
  assert r2.status_code == 201, r2.text
  assert r2.json()["mode"] == "conflict"
  assert (_skills_dir() / "contributing.md").read_text() == SKILL_V1
  assert _sidecar()["contributing.md"]["sha256"] == _sha(SKILL_V1)


def test_uninstall_deactivates_skill_and_recover_restores_exact_bytes(
  client, auth, bypass_url_validation,
):
  r1 = _install(client, auth, _skill_manifest(), {
    "index.jsx": JSX, "contributing.md": SKILL_V1,
  })
  assert r1.status_code == 201, r1.text
  # Preserve owner/agent edits exactly across the inactive interval.
  (_skills_dir() / "contributing.md").write_text(SKILL_AGENT)
  r2 = client.delete(f"/api/apps/{r1.json()['id']}", headers=auth)
  assert r2.status_code == 204
  assert not (_skills_dir() / "contributing.md").exists()
  inactive = (
    _skills_dir() / ".inactive" / str(r1.json()["id"]) / "contributing.md"
  )
  assert inactive.read_text() == SKILL_AGENT
  inactive_record = _sidecar()["contributing.md"]
  assert inactive_record["active"] is False
  assert inactive_record["sha256"] == _sha(SKILL_V1)
  assert inactive_record["inactive_sha256"] == _sha(SKILL_AGENT)

  recovered = client.post(
    f"/api/apps/{r1.json()['id']}/recover", headers=auth,
  )
  assert recovered.status_code == 200, recovered.text
  assert (_skills_dir() / "contributing.md").read_text() == SKILL_AGENT
  assert not inactive.exists()
  restored_record = _sidecar()["contributing.md"]
  assert restored_record["active"] is True
  assert restored_record["sha256"] == _sha(SKILL_V1)
  assert "inactive_sha256" not in restored_record


def test_tombstoned_skill_basename_remains_reserved(
  client, auth, bypass_url_validation,
):
  owner = _install(client, auth, _skill_manifest(), {
    "index.jsx": JSX, "contributing.md": SKILL_V1,
  })
  assert owner.status_code == 201
  assert client.delete(
    f"/api/apps/{owner.json()['id']}", headers=auth,
  ).status_code == 204

  other = _install(
    client, auth,
    _skill_manifest(id="other", name="Other"),
    {"index.jsx": JSX, "contributing.md": "# impostor\n"},
    base="https://other.test/repo/",
  )
  assert other.status_code == 201, other.text
  assert any(
    "contributing.md: owned by app skilled" in warning
    for warning in other.json()["warnings"]
  )
  assert not (_skills_dir() / "contributing.md").exists()


def test_direct_install_cannot_take_a_deleted_apps_restorable_skill_name(
  client, auth, bypass_url_validation, monkeypatch,
):
  from app.routes import skills as skills_routes

  shutil.rmtree(_skills_dir(), ignore_errors=True)
  owner = _install(client, auth, _skill_manifest(), {
    "index.jsx": JSX, "contributing.md": SKILL_V1,
  })
  assert owner.status_code == 201, owner.text
  assert client.delete(
    f"/api/apps/{owner.json()['id']}", headers=auth,
  ).status_code == 204

  url = "https://raw.githubusercontent.com/o/r/main/contributing.md"
  monkeypatch.setattr(
    skills_routes.install, "_http_get",
    _fake_fetch({url: b"# public contributing skill\n"}),
  )
  try:
    r = client.post("/api/skills/install", headers=auth, json={"url": url})
    assert r.status_code == 409, r.text
    assert "can still be restored" in r.json()["detail"]
    assert not (_skills_dir() / "contributing").exists()
  finally:
    shutil.rmtree(_skills_dir(), ignore_errors=True)


@pytest.mark.parametrize("leftover", ["app_gone", "bytes_gone"])
def test_leftover_inactive_record_does_not_block_a_skill_install(
  client, auth, bypass_url_validation, monkeypatch, leftover,
):
  """A record a failed purge left behind cannot be restored, so it must not
  reserve the name forever."""
  from app.routes import skills as skills_routes

  shutil.rmtree(_skills_dir(), ignore_errors=True)
  owner = _install(client, auth, _skill_manifest(), {
    "index.jsx": JSX, "contributing.md": SKILL_V1,
  })
  assert owner.status_code == 201, owner.text
  app_id = owner.json()["id"]
  assert client.delete(f"/api/apps/{app_id}", headers=auth).status_code == 204
  if leftover == "app_gone":
    records = _sidecar()
    records["contributing.md"]["app_id"] = 987654
    (_skills_dir() / ".app-skills.json").write_text(json.dumps(records))
    preserved = _skills_dir() / ".inactive" / "987654" / "contributing.md"
    preserved.parent.mkdir(parents=True)
    preserved.write_text(SKILL_V1)
  else:
    (_skills_dir() / ".inactive" / str(app_id) / "contributing.md").unlink()

  url = "https://raw.githubusercontent.com/o/r/main/contributing.md"
  monkeypatch.setattr(
    skills_routes.install, "_http_get",
    _fake_fetch({url: b"# public contributing skill\n"}),
  )
  try:
    r = client.post("/api/skills/install", headers=auth, json={"url": url})
    assert r.status_code == 201, r.text
    assert (_skills_dir() / "contributing" / "SKILL.md").is_file()
  finally:
    shutil.rmtree(_skills_dir(), ignore_errors=True)


def _place_installed_dir_skill(name: str, body: str) -> Path:
  """An install-provenance directory skill that reached disk some other way."""
  folder = _skills_dir() / name
  folder.mkdir(parents=True)
  (folder / "SKILL.md").write_text(body)
  (_skills_dir() / ".installed-skills.json").write_text(
    json.dumps({name: {"url": f"https://example.test/{name}/SKILL.md"}}),
  )
  return folder


@pytest.mark.parametrize("shape", ["folder", "flat"])
def test_restore_keeps_a_skill_installed_under_the_same_name(
  client, auth, bypass_url_validation, caplog, shape,
):
  shutil.rmtree(_skills_dir(), ignore_errors=True)
  if shape == "folder":
    manifest, files = _folder_manifest(), _folder_files()
    rel = "contributing/SKILL.md"
  else:
    manifest = _skill_manifest()
    files = {"index.jsx": JSX, "contributing.md": SKILL_V1}
    rel = "contributing.md"
  r = _install(client, auth, manifest, files)
  assert r.status_code == 201, r.text
  app_id = r.json()["id"]
  assert client.delete(f"/api/apps/{app_id}", headers=auth).status_code == 204
  installed = _place_installed_dir_skill("contributing", "# installed\n")
  try:
    with caplog.at_level("WARNING", logger="mobius.apps"):
      recovered = client.post(f"/api/apps/{app_id}/recover", headers=auth)
    assert recovered.status_code == 200, recovered.text

    assert (installed / "SKILL.md").read_text() == "# installed\n"
    assert not (_skills_dir() / "contributing.md").exists()
    assert not (_skills_dir() / ".inactive" / str(app_id) / "conflicts").exists()
    assert (_skills_dir() / ".inactive" / str(app_id) / rel).is_file()
    assert _sidecar()[rel]["active"] is False
    assert f"skill {rel}: not restored" in caplog.text
  finally:
    shutil.rmtree(_skills_dir(), ignore_errors=True)


def test_update_dropping_skill_retires_and_releases_record(
  client, auth, bypass_url_validation,
):
  first = _install(client, auth, _skill_manifest(), {
    "index.jsx": JSX, "contributing.md": SKILL_V1,
  })
  assert first.status_code == 201
  update = _install(
    client,
    auth,
    _skill_manifest(version="2.0.0", skills=[], source_files=[]),
    {"index.jsx": JSX},
  )
  assert update.status_code == 201, update.text
  assert not (_skills_dir() / "contributing.md").exists()
  assert "contributing.md" not in _sidecar()
  retired = (
    _skills_dir() / ".inactive" / str(first.json()["id"])
    / "retired" / "contributing.md"
  )
  assert retired.read_text() == SKILL_V1


def test_dropped_skill_record_stays_released_when_remaining_skill_is_skipped(
  client, auth, bypass_url_validation,
):
  first = _install(
    client,
    auth,
    _skill_manifest(
      skills=["contributing.md", "remaining.md"],
      source_files=["contributing.md", "remaining.md"],
    ),
    {
      "index.jsx": JSX,
      "contributing.md": SKILL_V1,
      "remaining.md": "# remaining v1\n",
    },
  )
  assert first.status_code == 201, first.text

  big = "x" * (256 * 1024 + 1)
  update = _install(
    client,
    auth,
    _skill_manifest(
      version="2.0.0",
      skills=["remaining.md"],
      source_files=["remaining.md"],
    ),
    {"index.jsx": JSX, "remaining.md": big},
  )

  assert update.status_code == 201, update.text
  assert any("remaining.md: exceeds" in w for w in update.json()["warnings"])
  assert "contributing.md" not in _sidecar()
  assert "remaining.md" in _sidecar()
  retired = (
    _skills_dir() / ".inactive" / str(first.json()["id"])
    / "retired" / "contributing.md"
  )
  assert retired.read_text() == SKILL_V1


def test_oversized_skill_is_skipped_with_warning(
  client, auth, bypass_url_validation,
):
  big = "x" * (256 * 1024 + 1)
  r = _install(client, auth, _skill_manifest(), {
    "index.jsx": JSX, "contributing.md": big,
  })
  assert r.status_code == 201, r.text
  assert any(
    "contributing.md: exceeds" in w for w in r.json()["warnings"]
  ), r.json()["warnings"]
  assert not (_skills_dir() / "contributing.md").exists()
  assert _sidecar() == {}


# --- clone path: skills read from the FINAL on-disk tree --------------------


def _make_repo(tmp_path, files: dict[str, str], exec_names=()):
  """A work tree + bare remote standing in for a catalog GitHub repo."""
  work = tmp_path / "repo-work"
  bare = tmp_path / "repo.git"
  subprocess.run(["git", "init", "-q", "-b", "main", str(work)], check=True)
  for rel, text in files.items():
    p = work / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")
    if rel in exec_names:
      p.chmod(0o755)
  _fixture_commit(work, "v1")
  subprocess.run(
    ["git", "clone", "-q", "--bare", str(work), str(bare)],
    check=True, env=app_git._git_env(work),
  )
  return work, bare


def _push_repo(
  work: Path, bare: Path, files: dict[str, str], msg: str = "update",
) -> str:
  """Advances the fixture repo — test_apps_install's _push_clone_fixture,
  generalized to arbitrary file sets."""
  for rel, text in files.items():
    p = work / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")
  head = _fixture_commit(work, msg)
  subprocess.run(
    ["git", "-C", str(work), "push", "-q", str(bare), "main"],
    check=True, env=app_git._git_env(work),
  )
  return head


def _install_clone(client, auth, base, manifest, responses, bare):
  with patch(
    "app.install._derive_repo_ref", return_value=(bare.as_uri(), "main"),
  ), patch(
    "app.install.httpx.AsyncClient",
    side_effect=_fake_async_client(responses),
  ):
    return client.post("/api/apps/install", headers=auth, json={
      "manifest_url": base + "mobius.json",
    })


def test_clone_install_reads_skill_bytes_from_git_not_http(
  client, auth, tmp_path, bypass_url_validation,
):
  """A clone install reads its package from the clone; stale HTTP bytes
  (a raw cache behind a push) can neither win nor refuse the install."""
  base = "https://raw.githubusercontent.com/acme/app-skilled/main/"
  m = _skill_manifest()
  _, bare = _make_repo(tmp_path, {
    "mobius.json": json.dumps(m),
    "index.jsx": JSX,
    "contributing.md": "REPO SKILL\n",
  })
  r = _install_clone(client, auth, base, m, {
    base + "mobius.json": (200, json.dumps(m).encode()),
    base + "index.jsx": (200, JSX.encode()),
    base + "contributing.md": (200, b"HTTP SKILL\n"),
  }, bare)
  assert r.status_code == 201, r.text
  assert (_skills_dir() / "contributing.md").read_text() == "REPO SKILL\n"


def test_clone_install_rejects_missing_reviewed_skill_file(
  client, auth, tmp_path, bypass_url_validation,
):
  """A Git package must contain every source file its manifest declares."""
  base = "https://raw.githubusercontent.com/acme/app-noskill/main/"
  m = _skill_manifest(id="noskill", name="No Skill")
  _, bare = _make_repo(tmp_path, {
    "mobius.json": json.dumps(m),
    "index.jsx": JSX,
  })
  r = _install_clone(client, auth, base, m, {
    base + "mobius.json": (200, json.dumps(m).encode()),
    base + "index.jsx": (200, JSX.encode()),
    base + "contributing.md": (200, b"HTTP SKILL\n"),
  }, bare)
  assert r.status_code == 422, r.text
  assert "missing source file contributing.md" in r.json()["detail"]
  assert not (_skills_dir() / "contributing.md").exists()


# --- clone path: canonical entry + the dead-cron warning --------------------


def test_clone_install_rejects_non_index_entry(
  client, auth, tmp_path, bypass_url_validation,
):
  """Clone-eligible packages still use the platform's canonical index.jsx."""
  base = "https://raw.githubusercontent.com/acme/app-entry/main/"
  _, bare = _make_repo(tmp_path, {"app.jsx": JSX})
  m = {
    "id": "custom-entry",
    "name": "Custom Entry",
    "version": "1.0.0",
    "description": "Non-root entry",
    "entry": "app.jsx",
    "permissions": {"cross_app_access": "none", "share_with_apps": "none"},
  }
  r = _install_clone(client, auth, base, m, {
    base + "mobius.json": (200, json.dumps(m).encode()),
    base + "app.jsx": (200, JSX.encode()),
  }, bare)
  assert r.status_code == 400, r.text
  assert "index.jsx" in r.json()["detail"]


JOB_SH = "#!/bin/sh\necho ok\n"


def _job_manifest(app_id: str):
  return {
    "id": app_id,
    "name": app_id,
    "version": "1.0.0",
    "description": "Scheduled clone",
    "entry": "index.jsx",
    "schedule": {"default": "0 10 * * *", "job": "job.sh"},
    "permissions": {"cross_app_access": "none", "share_with_apps": "none"},
  }


def test_cloned_job_without_exec_bit_installs(
  client, auth, tmp_path, bypass_url_validation,
):
  """A job committed without execute mode still installs: its shebang decides."""
  base = "https://raw.githubusercontent.com/acme/app-cronjob/main/"
  m = _job_manifest("cronjob")
  _, bare = _make_repo(
    tmp_path, {"mobius.json": json.dumps(m), "index.jsx": JSX, "job.sh": JOB_SH},
  )
  r = _install_clone(client, auth, base, m, {
    base + "mobius.json": (200, json.dumps(m).encode()),
    base + "index.jsx": (200, JSX.encode()),
    base + "job.sh": (200, JOB_SH.encode()),
  }, bare)
  assert r.status_code == 201, r.text


def test_cloned_job_keeps_its_committed_exec_bit(
  client, auth, tmp_path, bypass_url_validation,
):
  """The committed +x bit survives the clone unchanged."""
  base = "https://raw.githubusercontent.com/acme/app-cronjob-x/main/"
  m = _job_manifest("cronjob-x")
  _, bare = _make_repo(
    tmp_path, {"mobius.json": json.dumps(m), "index.jsx": JSX, "job.sh": JOB_SH},
    exec_names={"job.sh"},
  )
  r = _install_clone(client, auth, base, m, {
    base + "mobius.json": (200, json.dumps(m).encode()),
    base + "index.jsx": (200, JSX.encode()),
    base + "job.sh": (200, JOB_SH.encode()),
  }, bare)
  assert r.status_code == 201, r.text
  job = Path(get_settings().data_dir) / "apps" / "cronjob-x" / "job.sh"
  assert os.access(job, os.X_OK)


# --- exact-head re-review: cross-writer collision + permission revocation ---


def test_update_omitting_manage_skills_revokes_it(
  client, auth, db, bypass_url_validation,
):
  """F-2: a privileged grant present in v1 but OMITTED in v2 is REVOKED on
  update — retaining it diverged the durable row from its capability contract
  and left authorization trusting a capability the new manifest never asked
  for."""
  from app import models

  r1 = _install(client, auth, _skill_manifest(
    permissions={
      "cross_app_access": "none", "share_with_apps": "none",
      "manage_skills": True,
    },
  ), {"index.jsx": JSX, "contributing.md": SKILL_V1})
  assert r1.status_code == 201, r1.text
  app_id = r1.json()["id"]
  row = db.query(models.App).filter(models.App.id == app_id).first()
  db.refresh(row)
  assert row.manage_skills is True

  r2 = _install(client, auth, _skill_manifest(
    version="2.0.0",
    permissions={"cross_app_access": "none", "share_with_apps": "none"},
  ), {"index.jsx": JSX, "contributing.md": SKILL_V2})
  assert r2.status_code == 201, r2.text
  db.refresh(row)
  assert row.manage_skills is False  # omission revokes


def test_app_skill_skipped_when_id_held_by_installed_dir_skill(
  client, auth, bypass_url_validation,
):
  """F-3: a flat app skill `foo.md` must not coexist with an install-provenance
  directory skill `foo/` — the app-sync writer honors the same both-shape
  collision rule as the direct install path."""
  shutil.rmtree(_skills_dir(), ignore_errors=True)
  dir_skill = _skills_dir() / "contributing"
  dir_skill.mkdir(parents=True, exist_ok=True)
  (dir_skill / "SKILL.md").write_text("# installed dir skill\n")

  r = _install(client, auth, _skill_manifest(), {
    "index.jsx": JSX, "contributing.md": SKILL_V1,
  })
  assert r.status_code == 201, r.text
  assert any(
    "already holds id 'contributing'" in w for w in r.json()["warnings"]
  )
  # The flat app skill was NOT written; the directory skill is untouched.
  assert not (_skills_dir() / "contributing.md").exists()
  assert (dir_skill / "SKILL.md").read_text() == "# installed dir skill\n"
  sidecar_path = _skills_dir() / ".app-skills.json"
  if sidecar_path.exists():
    assert "contributing.md" not in json.loads(sidecar_path.read_text())


def test_app_cannot_take_platform_owned_skill_basename(
  client, auth, bypass_url_validation,
):
  """A flat platform skill remains platform-owned across an app install."""
  shutil.rmtree(_skills_dir(), ignore_errors=True)
  _skills_dir().mkdir(parents=True)
  target = _skills_dir() / "contributing.md"
  target.write_text("# platform guidance\n")
  (_skills_dir() / ".seed-skills.json").write_text(json.dumps({
    "contributing.md": {
      "baseline_sha256": _sha("# platform guidance\n"),
      "upstream_sha256": _sha("# platform guidance\n"),
      "status": "current",
    },
  }))

  result = _install(client, auth, _skill_manifest(), {
    "index.jsx": JSX, "contributing.md": SKILL_V1,
  })

  assert result.status_code == 201, result.text
  assert "skill contributing.md: owned by the platform — skipped" in result.json()["warnings"]
  assert target.read_text() == "# platform guidance\n"
  assert "contributing.md" not in _sidecar()


def test_an_app_keeps_its_skill_when_the_platform_later_seeds_that_basename(
  client, auth, bypass_url_validation, monkeypatch,
):
  """A basename the platform starts shipping (Connect's connect.md) stays with
  the app that already owns it: its updates still land, so an installed app's
  instructions never go stale, and the seed waits for the app to release it."""
  from app import skills as skills_mod

  shutil.rmtree(_skills_dir(), ignore_errors=True)
  _skills_dir().mkdir(parents=True)
  first = _install(client, auth, _skill_manifest(), {
    "index.jsx": JSX, "contributing.md": SKILL_V1,
  })
  assert first.status_code == 201, first.text
  monkeypatch.setattr(skills_mod, "_seed_names", lambda: {"contributing"})

  update = _install(client, auth, _skill_manifest(version="2.0.0"), {
    "index.jsx": JSX, "contributing.md": SKILL_V2,
  })

  assert update.status_code == 201, update.text
  assert not any("owned by the platform" in w for w in update.json()["warnings"])
  assert (_skills_dir() / "contributing.md").read_text() == SKILL_V2
  assert _sidecar()["contributing.md"]["app_id"] == first.json()["id"]


def _connect_app(client, auth, monkeypatch):
  """An app holding connect.md from before the platform shipped that name."""
  from app import skills as skills_mod

  for path in (_skills_dir(), _skills_dir().parent / "retired-skills"):
    shutil.rmtree(path, ignore_errors=True)
  _skills_dir().mkdir(parents=True)
  shipped = skills_mod._seed_names
  monkeypatch.setattr(skills_mod, "_seed_names", lambda: shipped() - {"connect"})
  manifest = _skill_manifest(source_files=["connect.md"], skills=["connect.md"])
  first = _install(client, auth, manifest, {"index.jsx": JSX, "connect.md": SKILL_V1})
  assert first.status_code == 201, first.text
  monkeypatch.setattr(skills_mod, "_seed_names", shipped)
  # The owner's own edit, which recovery must never lose.
  (_skills_dir() / "connect.md").write_text(SKILL_AGENT)
  return first.json()["id"], manifest


def _platform_connect() -> str:
  from app import skills as skills_mod

  return (skills_mod.PLATFORM_SKILL_RECONCILER.parent / "seed-skills" / "connect.md").read_text()


def test_uninstall_hands_a_platform_name_back_and_recovery_keeps_one_copy(
  client, auth, bypass_url_validation, monkeypatch,
):
  """Uninstalling the Connect app gives agents the platform's connect skill at
  once. Recovering the app leaves the platform's copy in place and keeps the
  owner's edited copy archived; the app's updates are then refused the name,
  as a fresh install is."""
  app_id, manifest = _connect_app(client, auth, monkeypatch)

  assert client.delete(f"/api/apps/{app_id}", headers=auth).status_code == 204
  assert (_skills_dir() / "connect.md").read_text() == _platform_connect()
  record = _sidecar()["connect.md"]
  assert record["active"] is False and record["uninstalled"] is True
  seeds = json.loads((_skills_dir() / ".seed-skills.json").read_text())
  assert seeds["connect.md"]["status"] == "current"

  recovered = client.post(f"/api/apps/{app_id}/recover", headers=auth)
  assert recovered.status_code == 200, recovered.text
  assert (_skills_dir() / "connect.md").read_text() == _platform_connect()
  assert "connect.md" not in _sidecar()
  assert not (_skills_dir() / ".inactive" / str(app_id) / "connect.md").exists()
  archived = list((_skills_dir().parent / "retired-skills").glob("connect-*.md"))
  assert [path.read_text() for path in archived] == [SKILL_AGENT]

  update = _install(client, auth, {**manifest, "version": "2.0.0"}, {
    "index.jsx": JSX, "connect.md": SKILL_V2,
  })
  assert update.status_code == 201, update.text
  assert any("connect.md: owned by the platform" in w for w in update.json()["warnings"])
  assert (_skills_dir() / "connect.md").read_text() == _platform_connect()


def test_recovery_before_the_platform_copy_lands_restores_the_apps_own(
  client, auth, bypass_url_validation, monkeypatch,
):
  """If the platform's copy could not be written at uninstall, recovery
  simply restores the app's skill, edits included."""
  from app import app_skills

  app_id, _ = _connect_app(client, auth, monkeypatch)
  monkeypatch.setattr(app_skills, "_seed_platform_skills", lambda names: ["not written"])

  assert client.delete(f"/api/apps/{app_id}", headers=auth).status_code == 204
  assert not (_skills_dir() / "connect.md").exists()

  recovered = client.post(f"/api/apps/{app_id}/recover", headers=auth)
  assert recovered.status_code == 200, recovered.text
  assert (_skills_dir() / "connect.md").read_text() == SKILL_AGENT
  record = _sidecar()["connect.md"]
  assert record["active"] is True and "uninstalled" not in record


def test_a_dormant_apps_platform_name_is_not_handed_over(
  client, auth, bypass_url_validation, monkeypatch,
):
  """An installed app whose skills are set aside (consent not given) keeps
  its claim: the platform's copy waits, and approval brings the app's back."""
  import asyncio

  from app import app_skills

  app_id, _ = _connect_app(client, auth, monkeypatch)
  asyncio.run(app_skills.deactivate_app_skills(app_id))
  assert not (_skills_dir() / "connect.md").exists()
  assert "uninstalled" not in _sidecar()["connect.md"]

  asyncio.run(app_skills.restore_app_skills(app_id))
  assert (_skills_dir() / "connect.md").read_text() == SKILL_AGENT


# --- folder skills ----------------------------------------------------------

FOLDER_CORE = "---\nname: contributing\ndescription: Folder core\n---\n# core\nSee [cycle](cycle.md).\n"
FOLDER_CYCLE = "# cycle mode\n"
FOLDER_PUBLISH = "# publish mode\n"


def _folder_manifest(members=("cycle.md",), **over):
  files = ["contributing/SKILL.md", *(f"contributing/{m}" for m in members)]
  return _skill_manifest(skills=["contributing/"], source_files=files, **over)


def _folder_files(members=("cycle.md",)):
  bodies = {"cycle.md": FOLDER_CYCLE, "publish.md": FOLDER_PUBLISH}
  files = {"index.jsx": JSX, "contributing/SKILL.md": FOLDER_CORE}
  files.update({f"contributing/{m}": bodies[m] for m in members})
  return files


def test_folder_skill_requires_its_skill_md_source(client, auth):
  _expect_400(
    client, auth,
    _skill_manifest(skills=["contributing/"], source_files=["contributing/cycle.md"]),
    "contributing/SKILL.md",
  )


@pytest.mark.parametrize("bad", ["contributing/deep/x.md", "contributing/run.sh"])
def test_folder_skill_members_are_direct_markdown_only(client, auth, bad):
  _expect_400(
    client, auth,
    _skill_manifest(
      skills=["contributing/"],
      source_files=["contributing/SKILL.md", bad],
    ),
    "may contain only",
  )


def test_flat_and_folder_skill_cannot_share_one_id(client, auth):
  _expect_400(
    client, auth,
    _skill_manifest(
      skills=["contributing.md", "contributing/"],
      source_files=["contributing.md", "contributing/SKILL.md"],
    ),
    "repeats skill id",
  )


def test_install_materializes_folder_skill_as_one_discoverable_skill(
  client, auth, bypass_url_validation,
):
  from app import skills as skills_mod

  r = _install(client, auth, _folder_manifest(), _folder_files())
  assert r.status_code == 201, r.text
  assert not any("skill" in w for w in r.json()["warnings"])
  folder = _skills_dir() / "contributing"
  assert (folder / "SKILL.md").read_text() == FOLDER_CORE
  assert (folder / "cycle.md").read_text() == FOLDER_CYCLE
  records = _sidecar()
  assert records["contributing/SKILL.md"]["app_id"] == r.json()["id"]
  assert records["contributing/cycle.md"]["sha256"] == _sha(FOLDER_CYCLE)
  listed = {s.name: s for s in skills_mod.enumerate_skills(_skills_dir())}
  assert listed["contributing"].is_dir is True
  assert listed["contributing"].provenance == "app:skilled"


def test_update_moving_flat_skill_into_folder_retires_the_flat_file(
  client, auth, bypass_url_validation,
):
  first = _install(client, auth, _skill_manifest(), {
    "index.jsx": JSX, "contributing.md": SKILL_V1,
  })
  assert first.status_code == 201
  update = _install(
    client, auth, _folder_manifest(version="2.0.0"), _folder_files(),
  )
  assert update.status_code == 201, update.text
  assert not (_skills_dir() / "contributing.md").exists()
  assert "contributing.md" not in _sidecar()
  assert (_skills_dir() / "contributing" / "SKILL.md").read_text() == FOLDER_CORE


def test_update_dropping_a_folder_member_retires_only_that_file(
  client, auth, bypass_url_validation,
):
  first = _install(
    client, auth,
    _folder_manifest(members=("cycle.md", "publish.md")),
    _folder_files(members=("cycle.md", "publish.md")),
  )
  assert first.status_code == 201, first.text
  update = _install(
    client, auth, _folder_manifest(version="2.0.0"), _folder_files(),
  )
  assert update.status_code == 201, update.text
  folder = _skills_dir() / "contributing"
  assert not (folder / "publish.md").exists()
  assert (folder / "cycle.md").exists()
  retired = (
    _skills_dir() / ".inactive" / str(first.json()["id"])
    / "retired" / "contributing" / "publish.md"
  )
  assert retired.read_text() == FOLDER_PUBLISH


def test_uninstall_and_recover_folder_skill_preserve_every_member(
  client, auth, bypass_url_validation,
):
  r = _install(client, auth, _folder_manifest(), _folder_files())
  assert r.status_code == 201, r.text
  (_skills_dir() / "contributing" / "cycle.md").write_text("# my edit\n")
  assert client.delete(f"/api/apps/{r.json()['id']}", headers=auth).status_code == 204
  assert not (_skills_dir() / "contributing").exists()

  recovered = client.post(f"/api/apps/{r.json()['id']}/recover", headers=auth)
  assert recovered.status_code == 200, recovered.text
  folder = _skills_dir() / "contributing"
  assert (folder / "SKILL.md").read_text() == FOLDER_CORE
  assert (folder / "cycle.md").read_text() == "# my edit\n"


def test_folder_skill_reearns_its_own_folder_after_a_lost_sidecar(
  client, auth, bypass_url_validation,
):
  """Like a flat skill, a folder of only this app's declared files is updated
  (snapshot-then-overwrite) when the ownership sidecar was lost."""
  first = _install(client, auth, _folder_manifest(), _folder_files())
  assert first.status_code == 201, first.text
  (_skills_dir() / ".app-skills.json").unlink()
  files = _folder_files()
  files["contributing/cycle.md"] = "# cycle mode v2\n"
  update = _install(client, auth, _folder_manifest(version="2.0.0"), files)
  assert update.status_code == 201, update.text
  assert not any("already held" in w for w in update.json()["warnings"])
  assert (_skills_dir() / "contributing" / "cycle.md").read_text() == "# cycle mode v2\n"
  assert _sidecar()["contributing/cycle.md"]["app_id"] == first.json()["id"]


def test_folder_skill_never_adopts_a_folder_it_does_not_own(
  client, auth, bypass_url_validation,
):
  foreign = _skills_dir() / "contributing"
  foreign.mkdir(parents=True)
  (foreign / "SKILL.md").write_text("# someone else's skill\n")
  (foreign / "their-notes.md").write_text("# not declared by this app\n")
  try:
    r = _install(client, auth, _folder_manifest(), _folder_files())
    assert r.status_code == 201, r.text
    assert any(
      "contributing/SKILL.md: id 'contributing' is already held" in w
      for w in r.json()["warnings"]
    )
    assert (foreign / "SKILL.md").read_text() == "# someone else's skill\n"
    assert not (foreign / "cycle.md").exists()
  finally:
    shutil.rmtree(foreign, ignore_errors=True)


def test_source_files_have_no_count_cap_only_byte_caps():
  """Splitting code or skills into more files is never refused by count; the
  manifest byte cap and the package byte bound are the real bounds."""
  from app.manifest_contract import validate_manifest_contract

  members = [f"contributing/mode{i}.md" for i in range(60)]
  validate_manifest_contract(_skill_manifest(
    skills=["contributing/"],
    source_files=["contributing/SKILL.md", *members],
  ))
