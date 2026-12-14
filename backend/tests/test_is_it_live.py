"""`backend/scripts/is_it_live.py` answers "is my change running yet?".

Platform updates rewrite local commit hashes, so the check must match a
rebased copy by content, and it must tell backend work (restart) apart from
frontend work (automatic rebuild) and scripts or skills (read on use).
"""

import importlib.util
import json
import subprocess
from pathlib import Path

import pytest

from app import platform_update

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "is_it_live.py"
BACKEND = "backend/app/example.py"
FRONTEND = "frontend/src/example.jsx"
SCRIPT_PATH = "scripts/example.sh"
BOOT_MODULE = "backend/app/platform_boot.py"
IMAGE_INPUT = "Dockerfile"


def _load():
  spec = importlib.util.spec_from_file_location("is_it_live_under_test", SCRIPT)
  module = importlib.util.module_from_spec(spec)
  spec.loader.exec_module(module)
  return module


is_it_live = _load()


def _git(repo, *args):
  return subprocess.run(
    ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True,
  ).stdout.strip()


def _commit(repo, files, message):
  for path, text in files.items():
    target = repo / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text)
  _git(repo, "add", "-A")
  _git(repo, "commit", "-qm", message)
  return _git(repo, "rev-parse", "HEAD")


@pytest.fixture
def repo(tmp_path, monkeypatch):
  root = tmp_path / "platform"
  root.mkdir()
  _git(root, "init", "-q")
  _git(root, "config", "user.email", "t@example.com")
  _git(root, "config", "user.name", "t")
  monkeypatch.setattr(platform_update, "PLATFORM_REPO", root)
  return root


def _version(served, **frontend):
  return {"serving_source": "platform", "served_sha": served,
          "frontend_source": "platform", "frontend_stale": False,
          "frontend_building": False, **frontend}


def _group(report, name):
  return next(entry for entry in report["groups"] if entry["group"] == name)


def test_backend_commit_after_the_served_sha_needs_a_restart(repo):
  served = _commit(repo, {BACKEND: "v1\n"}, "served")
  fix = _commit(repo, {BACKEND: "v2\n"}, "backend fix")

  report = is_it_live.assess(repo, _version(served), commit=fix)

  assert report["live"] is False
  backend = _group(report, is_it_live.RESTART)
  assert backend["state"] == "pending"
  assert backend["action"] == "server restart"
  assert backend["served"]["lacking_paths"] == [BACKEND]
  assert backend["served"]["commits_touching_them"] == [f"{fix} backend fix"]


def test_rebased_copy_in_the_served_tree_counts_as_live(repo):
  base = _commit(repo, {"README": "base\n"}, "base")
  fix = _commit(repo, {BACKEND: "fix\n"}, "local fix")
  _git(repo, "checkout", "-q", "-b", "release", base)
  _commit(repo, {"OTHER": "release\n"}, "release work")
  _git(repo, "cherry-pick", fix)
  served = _git(repo, "rev-parse", "HEAD")
  assert served != fix

  report = is_it_live.assess(repo, _version(served), commit=fix)

  assert report["live"] is True
  assert _group(report, is_it_live.RESTART)["state"] == "live"


def test_commit_dropped_from_the_checkout_is_not_offered_a_restart(repo):
  base = _commit(repo, {BACKEND: "v1\n"}, "base")
  dropped = _commit(repo, {BACKEND: "v2\n"}, "dropped by an update")
  _git(repo, "reset", "-q", "--hard", base)

  report = is_it_live.assess(repo, _version(base), commit=dropped)

  backend = _group(report, is_it_live.RESTART)
  assert backend["state"] == "missing_from_checkout"
  assert "restart would not load it" in backend["action"]


def test_frontend_and_scripts_activate_without_a_restart(repo):
  served = _commit(repo, {BACKEND: "v1\n"}, "served")
  change = _commit(repo, {FRONTEND: "x\n", SCRIPT_PATH: "y\n"}, "frontend and script")

  fresh = is_it_live.assess(repo, _version(served), commit=change)
  assert fresh["live"] is True
  assert [entry["group"] for entry in fresh["groups"]] == [
    is_it_live.FRONTEND, is_it_live.READ_ON_USE]

  building = is_it_live.assess(
    repo, _version(served, frontend_building=True), commit=change)
  frontend = _group(building, is_it_live.FRONTEND)
  assert frontend["state"] == "pending"
  assert "rebuilds the shell automatically" in frontend["action"]
  assert _group(building, is_it_live.READ_ON_USE)["state"] == "live"


def test_baked_fallback_boot_reports_backend_not_live(repo):
  fix = _commit(repo, {BACKEND: "v1\n"}, "fix")

  report = is_it_live.assess(
    repo, {"serving_source": "baked", "served_sha": None}, commit=fix)

  backend = _group(report, is_it_live.RESTART)
  assert backend["state"] == "pending"
  assert backend["served"]["status"] == "not_served_from_checkout"


def test_cli_exit_status_and_paths_mode(repo, tmp_path, capsys):
  served = _commit(repo, {BACKEND: "v1\n"}, "served")
  _commit(repo, {BACKEND: "v2\n"}, "fix")
  version = tmp_path / "version.json"
  version.write_text(json.dumps(_version(served)))

  status = is_it_live.main(["--repo", str(repo), "--version-json", str(version),
                            "--paths", BACKEND, "--json"])

  assert status == is_it_live.EXIT_PENDING
  report = json.loads(capsys.readouterr().out)
  assert report["groups"][0]["paths"] == [BACKEND]
  assert is_it_live.main(["--repo", str(repo), "--version-json", str(version),
                          "no-such-rev"]) == is_it_live.EXIT_ERROR


def test_image_work_is_named_but_not_checked(repo, tmp_path):
  served = _commit(repo, {BACKEND: "v1\n"}, "served")
  image = _commit(repo, {IMAGE_INPUT: "FROM scratch\n"}, "image input")

  report = is_it_live.assess(repo, _version(served), commit=image)

  other = _group(report, is_it_live.OTHER)
  assert other["state"] == "not_checked"
  assert "verify by hand" in other["action"]
  assert report["live"] is False and report["checked_live"] is True
  version = tmp_path / "version.json"
  version.write_text(json.dumps(_version(served)))
  assert is_it_live.main(["--repo", str(repo), "--version-json", str(version),
                          image]) == is_it_live.EXIT_NOT_CHECKED


def test_boot_module_reports_its_served_import_and_its_baked_copy(repo):
  served = _commit(repo, {BOOT_MODULE: "v1\n"}, "served")
  _git(repo, "checkout", "-q", "-b", "next")
  fix = _commit(repo, {BOOT_MODULE: "v2\n"}, "boot fix")

  report = is_it_live.assess(repo, _version(fix), commit=fix)

  assert _group(report, is_it_live.RESTART)["state"] == "live"
  assert _group(report, is_it_live.OTHER)["state"] == "not_checked"
  assert report["live"] is False
  pending = is_it_live.assess(repo, _version(served), commit=fix)
  assert _group(pending, is_it_live.RESTART)["state"] == "pending"


def test_served_tree_conflicting_on_a_required_path_is_unverified(repo):
  base = _commit(repo, {BACKEND: "base\n"}, "base")
  fix = _commit(repo, {BACKEND: "local\n"}, "local fix")
  _git(repo, "checkout", "-q", "-b", "release", base)
  served = _commit(repo, {BACKEND: "release\n"}, "release edit")

  report = is_it_live.assess(repo, _version(served), commit=fix)

  backend = _group(report, is_it_live.RESTART)
  assert backend["state"] == "unverified"
  assert backend["served"]["status"] == "unverified"


def test_assess_compares_against_the_repository_it_is_given(repo, monkeypatch, tmp_path):
  monkeypatch.setattr(platform_update, "PLATFORM_REPO", tmp_path / "elsewhere")
  served = _commit(repo, {BACKEND: "v1\n"}, "served")
  fix = _commit(repo, {BACKEND: "v2\n"}, "fix")

  report = is_it_live.assess(repo, _version(served), commit=fix)

  assert _group(report, is_it_live.RESTART)["state"] == "pending"
  assert platform_update.PLATFORM_REPO == tmp_path / "elsewhere"
