from datetime import timedelta
import os
from pathlib import Path
import subprocess
import sys

import pytest


ROOT = Path(__file__).resolve().parents[2]


def test_normal_agent_owns_full_root_without_a_recovery_co_process():
  compose = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
  entrypoint = (ROOT / "backend/scripts/entrypoint.sh").read_text(
    encoding="utf-8",
  )
  sudo_config = (ROOT / "backend/scripts/agent_sudo.sh").read_text(
    encoding="utf-8",
  )
  protected = (ROOT / "protected-files.txt").read_text(encoding="utf-8")

  assert "MOBIUS_AGENT_SUDO=${MOBIUS_AGENT_SUDO:-1}" in compose
  assert 'configure_agent_sudo "${MOBIUS_AGENT_SUDO:-1}"' in entrypoint
  assert "mobius ALL=(root) NOPASSWD: ALL" in sudo_config
  assert "/app/scripts/agent_sudo.sh" in protected
  assert "recovery" not in sudo_config.lower()


def test_platform_maintenance_and_restore_skills_are_seeded():
  seed = ROOT / "backend/scripts/seed-skills"
  assert (seed / "platform-maintenance.md").is_file()
  assert (seed / "undo-and-restore.md").is_file()


def test_boot_fallback_never_moves_or_prunes_owner_platform_source():
  entrypoint = (ROOT / "backend/scripts/entrypoint.sh").read_text(
    encoding="utf-8",
  )
  assert "_platform_import_probe" in entrypoint
  assert "require_all_routers_loaded" in entrypoint
  assert "_platform_use_baked" in entrypoint
  assert "serving baked floor" in entrypoint
  assert "platform.crashloop-prev" not in entrypoint
  assert "boot_attempt_counter" not in entrypoint
  assert "app.data_volume" not in entrypoint


def _service_token_refresh() -> str:
  entrypoint = (ROOT / "backend/scripts/entrypoint.sh").read_text(
    encoding="utf-8",
  )
  return "#" + entrypoint.split(
    "# Generate (or refresh) a service token", 1,
  )[1].split("# The python block above", 1)[0]


def test_service_token_refresh_uses_selected_backend_and_retries_db_lookup():
  refresh = _service_token_refresh()

  assert 'cd "$_serve_workdir"' in refresh
  assert "timeout 15 python3" in refresh
  assert "for attempt in range(3)" in refresh
  assert "service token refresh skipped after database errors" in refresh
  assert "service token refresh command failed" in refresh


@pytest.mark.parametrize("saved, replaced", [
  ("missing", True), ("no epoch", True), ("signed out", True), ("current", False),
])
def test_boot_refreshes_the_service_token(client, owner_token, db, tmp_path, saved, replaced):
  """Runs the entrypoint's own shell, so its quoting is tested too."""
  from app import auth, models
  from app.config import get_settings

  owner = db.query(models.Owner).one()
  owner.token_epoch = 2
  db.commit()
  token_file = tmp_path / "service-token.txt"
  before = None
  if saved != "missing":
    before = auth.create_access_token(
      {"sub": owner.username}, expires_delta=timedelta(days=89),
      token_epoch={"no epoch": None, "signed out": 1, "current": 2}[saved],
    )
    token_file.write_text(before)

  python = tmp_path / "bin" / "python3"
  python.parent.mkdir()
  python.write_text(f'#!/bin/sh\nexec "{sys.executable}" "$@"\n')
  python.chmod(0o755)
  settings = get_settings()
  subprocess.run(
    ["bash", "-c", _service_token_refresh().replace("/data/", f"{tmp_path}/")],
    check=True, timeout=60,
    env={
      **os.environ, "PATH": f"{python.parent}:{os.environ['PATH']}",
      "_serve_workdir": str(ROOT / "backend"), "_env_scrub": "env",
      "DATABASE_URL": settings.database_url, "DATA_DIR": settings.data_dir,
      "SECRET_KEY": settings.secret_key,
    },
  )

  after = token_file.read_text().strip()
  assert (after != before) is replaced
  assert auth.decode_access_token(after)["epoch"] == 2
  if replaced:
    assert token_file.stat().st_mode & 0o777 == 0o600
