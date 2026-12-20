from __future__ import annotations
import os
import re
import subprocess
from pathlib import Path


_SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "agent_sudo.sh"


def _configure(tmp_path: Path, mode: str) -> subprocess.CompletedProcess[str]:
  return subprocess.run(
    [
      "/bin/sh", "-c",
      '. "$1"; configure_agent_sudo "$2" "$3" /bin/true',
      "test-agent-sudo", str(_SCRIPT), mode, str(tmp_path),
    ],
    text=True,
    capture_output=True,
    check=False,
  )


def test_sudo_disabled_removes_every_agent_rule(tmp_path):
  (tmp_path / "mobius-apt").write_text("legacy")
  (tmp_path / "mobius-agent").write_text("enabled")
  result = _configure(tmp_path, "0")
  assert result.returncode == 0
  assert list(tmp_path.iterdir()) == []


def test_sudo_enabled_is_full_root_and_not_misleading_apt_scope(tmp_path):
  result = _configure(tmp_path, "1")
  assert result.returncode == 0
  rule = tmp_path / "mobius-agent"
  assert rule.read_text() == "mobius ALL=(root) NOPASSWD: ALL\n"
  assert os.stat(rule).st_mode & 0o777 == 0o440
  assert not (tmp_path / "mobius-apt").exists()


def test_sudo_defaults_to_full_root_when_mode_is_unset(tmp_path):
  result = _configure(tmp_path, "")
  assert result.returncode == 0
  assert (tmp_path / "mobius-agent").read_text() == (
    "mobius ALL=(root) NOPASSWD: ALL\n"
  )


def test_sudo_mode_fails_closed_on_unknown_value(tmp_path):
  result = _configure(tmp_path, "yes")
  assert result.returncode == 64
  assert "must be 0 or 1" in result.stderr
  assert list(tmp_path.iterdir()) == []


# --- root must not run agent-writable code when agent root is disabled ---------

_ENTRYPOINT = _SCRIPT.with_name("entrypoint.sh")


def _sh(script: str, mode: str | None) -> subprocess.CompletedProcess[str]:
  env = {"PATH": os.environ["PATH"]}
  if mode is not None:
    env["MOBIUS_AGENT_SUDO"] = mode
  return subprocess.run(
    ["/bin/sh", "-c", f'. "{_SCRIPT}"; {script}'],
    text=True, capture_output=True, check=False, env=env,
  )


def test_root_trusted_dir_uses_the_baked_dir_only_when_root_is_disabled():
  pick = "root_trusted_dir /data/platform/backend /app/platform-baked/backend"
  assert _sh(pick, "0").stdout.strip() == "/app/platform-baked/backend"
  for mode in ("1", "", None):
    assert _sh(pick, mode).stdout.strip() == "/data/platform/backend"


def _helper_link_block() -> str:
  source = _ENTRYPOINT.read_text(encoding="utf-8")
  start = source.index("_scripts_dir=$(root_trusted_dir")
  end = source.index("  done\nfi\n", start) + len("  done\nfi\n")
  return source[start:end]


def _run_helper_links(tmp_path: Path, mode: str | None) -> dict[str, str]:
  served, baked, bin_dir = (tmp_path / n for n in ("served", "baked", "bin"))
  for directory in (served, baked, bin_dir):
    directory.mkdir()
  for directory, tag in ((served, "agent"), (baked, "image")):
    for name in ("curl", "pm-helper"):
      script = directory / name
      script.write_text(f"#!/bin/sh\necho {tag}\n")
      script.chmod(0o755)
  block = (
    _helper_link_block()
    .replace("/data/platform/backend/scripts", str(served))
    .replace("/app/scripts", str(baked))
    .replace("/usr/local/bin", str(bin_dir))
  )
  assert _sh(block, mode).returncode == 0
  return {link.name: os.readlink(link) for link in bin_dir.iterdir()}


def test_helper_links_point_at_root_owned_scripts_when_root_is_disabled(tmp_path):
  links = _run_helper_links(tmp_path, "0")
  assert set(links) == {"curl", "pm-helper"}
  assert all(target.startswith(str(tmp_path / "baked")) for target in links.values())


def test_helper_links_keep_pointing_at_the_served_scripts_when_root_is_on(tmp_path):
  for mode in ("1", None):
    run_dir = tmp_path / (mode or "unset")
    run_dir.mkdir()
    links = _run_helper_links(run_dir, mode)
    assert set(links) == {"curl", "pm-helper"}
    assert all("/served/" in target for target in links.values())


def test_the_token_step_imports_app_from_the_baked_tree_when_root_is_disabled():
  source = _ENTRYPOINT.read_text(encoding="utf-8")
  assert (
    '_token_workdir=$(root_trusted_dir "$_serve_workdir" '
    "/app/platform-baked/backend)"
  ) in source
  assert 'cd "$_token_workdir" || exit 1' in source
  # No root-side `cd` into the served checkout remains (the final `su` command
  # string runs as mobius and may use it).
  assert not re.search(r'^\s*cd "?\$_serve_workdir"?\s*\|\|', source, re.M)
