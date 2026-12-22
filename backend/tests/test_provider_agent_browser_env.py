import json

from app.chat import (
  DEFAULT_AGENT_BROWSER_CONFIG,
  DEFAULT_AGENT_BROWSER_IDLE_TIMEOUT_MS,
  DEFAULT_VIEWPORT_HEIGHT,
  DEFAULT_VIEWPORT_PIXEL_RATIO,
  DEFAULT_VIEWPORT_WIDTH,
  DESKTOP_POINTER_WRAPPER,
  agent_browser_runtime_env,
  desktop_pointer_browser_env,
  bounded_agent_browser_args,
  viewport_env,
)
from app.providers import ClaudeProvider, CodexProvider


def test_codex_build_env_sets_agent_browser_session(tmp_path):
  env = CodexProvider().build_env(
    base_env={
      "AGENT_BROWSER_PROFILE": "/profiles/chat-1",
      "AGENT_BROWSER_ARGS": (
        "--disk-cache-size=33554432,--media-cache-size=16777216"
      ),
    },
    data_dir=str(tmp_path),
    chat_id="abc-123",
  )

  assert env["CODEX_HOME"] == str(tmp_path / "cli-auth" / "codex")
  assert env["AGENT_BROWSER_PROFILE"] == "/profiles/chat-1"
  assert env["AGENT_BROWSER_SESSION"] == "chat-abc-123"
  assert env["AGENT_BROWSER_ARGS"] == (
    "--disk-cache-size=33554432,--media-cache-size=16777216"
  )


def test_codex_build_env_without_chat_id_does_not_invent_session(tmp_path):
  env = CodexProvider().build_env(
    base_env={},
    data_dir=str(tmp_path),
    chat_id=None,
  )

  assert env["CODEX_HOME"] == str(tmp_path / "cli-auth" / "codex")
  assert "AGENT_BROWSER_SESSION" not in env


def test_codex_build_env_exposes_connected_claude_for_reverse_delegation(
  tmp_path,
):
  claude_dir = tmp_path / "cli-auth" / "claude"
  claude_dir.mkdir(parents=True)
  (claude_dir / ".credentials.json").write_text("{}")

  env = CodexProvider().build_env(
    base_env={},
    data_dir=str(tmp_path),
    chat_id="delegating-chat",
  )

  assert env["CLAUDE_CONFIG_DIR"] == str(claude_dir)


def test_codex_build_env_does_not_advertise_unconnected_claude(tmp_path):
  env = CodexProvider().build_env(
    base_env={},
    data_dir=str(tmp_path),
    chat_id="codex-only",
  )

  assert "CLAUDE_CONFIG_DIR" not in env


def test_claude_and_codex_use_same_agent_browser_session_name(tmp_path):
  claude_env = ClaudeProvider().build_env(
    base_env={},
    data_dir=str(tmp_path),
    chat_id="same-chat",
  )
  codex_env = CodexProvider().build_env(
    base_env={},
    data_dir=str(tmp_path),
    chat_id="same-chat",
  )

  assert claude_env["AGENT_BROWSER_SESSION"] == "chat-same-chat"
  assert codex_env["AGENT_BROWSER_SESSION"] == "chat-same-chat"


def test_browser_cache_defaults_preserve_operator_flags_and_overrides():
  assert bounded_agent_browser_args("--no-sandbox,--disk-cache-size=123") == (
    "--no-sandbox,--disk-cache-size=123,--media-cache-size=16777216"
  )


def test_shared_browser_runtime_uses_bounded_idle_and_trusted_config_defaults():
  assert agent_browser_runtime_env({}) == {
    "AGENT_BROWSER_CONFIG": DEFAULT_AGENT_BROWSER_CONFIG,
    "AGENT_BROWSER_IDLE_TIMEOUT_MS": DEFAULT_AGENT_BROWSER_IDLE_TIMEOUT_MS,
  }
  assert agent_browser_runtime_env({
    "AGENT_BROWSER_CONFIG": "/operator/browser.json",
    "AGENT_BROWSER_IDLE_TIMEOUT_MS": "0",
  }) == {
    "AGENT_BROWSER_CONFIG": "/operator/browser.json",
    "AGENT_BROWSER_IDLE_TIMEOUT_MS": "0",
  }


# CSS geometry and physical density form one agent-browser capture contract:
# chat.py validates it once per turn and agent-screenshot.sh repeats that
# validation for existing sessions and manual callers.


def test_viewport_env_passes_through_the_shell_sent_viewport():
  env = viewport_env({"width": 390, "height": 844, "pixelRatio": 3})
  assert env == {
    "VIEWPORT_WIDTH": "390",
    "VIEWPORT_HEIGHT": "844",
    "VIEWPORT_PIXEL_RATIO": "3",
  }


def test_viewport_env_rounds_fractional_shell_geometry_to_css_pixels():
  env = viewport_env({
    "width": 1680,
    "height": 956.6666870117188,
    "pixelRatio": 2.625,
  })
  assert env == {
    "VIEWPORT_WIDTH": "1680",
    "VIEWPORT_HEIGHT": "957",
    "VIEWPORT_PIXEL_RATIO": "2.625",
  }


def test_viewport_env_defaults_when_no_shell_sent_a_viewport():
  # Shell-less turns (cron, reflection, background continuations from
  # apps.py / platform_update.py) never send a viewport; the documented
  # default keeps screenshots working there instead of hard-failing.
  env = viewport_env(None)
  assert env == {
    "VIEWPORT_WIDTH": str(DEFAULT_VIEWPORT_WIDTH),
    "VIEWPORT_HEIGHT": str(DEFAULT_VIEWPORT_HEIGHT),
    "VIEWPORT_PIXEL_RATIO": f"{DEFAULT_VIEWPORT_PIXEL_RATIO:g}",
  }


def test_viewport_env_defaults_on_malformed_viewport():
  # A half-set or zero payload must not export a broken pair — the
  # helper requires BOTH values, so anything short of that defaults.
  for bad in (
    {},
    {"width": 390},
    {"height": 844},
    {"width": 0, "height": 915},
    {"width": float("nan"), "height": 915},
  ):
    env = viewport_env(bad)
    assert env["VIEWPORT_WIDTH"] == str(DEFAULT_VIEWPORT_WIDTH)
    assert env["VIEWPORT_HEIGHT"] == str(DEFAULT_VIEWPORT_HEIGHT)
    assert env["VIEWPORT_PIXEL_RATIO"] == f"{DEFAULT_VIEWPORT_PIXEL_RATIO:g}"


def test_viewport_env_bounds_untrusted_pixel_density_without_losing_geometry():
  assert viewport_env({
    "width": 390, "height": 844, "pixelRatio": 99,
  }) == {
    "VIEWPORT_WIDTH": "390",
    "VIEWPORT_HEIGHT": "844",
    "VIEWPORT_PIXEL_RATIO": "4",
  }
  assert viewport_env({
    "width": 390, "height": 844, "pixelRatio": "not-a-number",
  }) == {
    "VIEWPORT_WIDTH": "390",
    "VIEWPORT_HEIGHT": "844",
    "VIEWPORT_PIXEL_RATIO": "1",
  }


def test_claude_processes_run_without_claude_code_auto_memory(tmp_path):
  """Möbius memory is the Memory app. Claude Code's own auto-memory would keep
  a parallel store and inject its index into every Claude request, so every
  Claude process Möbius launches (its own turns and Codex-delegated `claude`)
  disables it."""
  creds = tmp_path / "cli-auth" / "claude" / ".credentials.json"
  creds.parent.mkdir(parents=True)
  creds.write_text("{}")
  claude_env = ClaudeProvider().build_env(
    base_env={}, data_dir=str(tmp_path), chat_id="c1",
  )
  codex_env = CodexProvider().build_env(
    base_env={}, data_dir=str(tmp_path), chat_id="c1",
  )
  assert claude_env["CLAUDE_CODE_DISABLE_AUTO_MEMORY"] == "1"
  assert codex_env["CLAUDE_CODE_DISABLE_AUTO_MEMORY"] == "1"
  # A chat keeps resuming after the owner reconnects another Claude login.
  assert claude_env["CLAUDE_CODE_DISABLE_ACCOUNT_DIALOG"] == "1"
  assert codex_env["CLAUDE_CODE_DISABLE_ACCOUNT_DIALOG"] == "1"


# agent-browser relaunches a session's browser on a blank page when a command's
# executable differs, so a desktop turn must use the capture helper's wrapper.


def _browser_config(tmp_path, executable):
  config = tmp_path / "agent-browser.json"
  config.write_text(json.dumps({"executablePath": str(executable)}))
  return str(config)


def test_desktop_turn_uses_the_capture_helpers_pointer_wrapper(tmp_path):
  browser = tmp_path / "chrome"
  browser.write_text("#!/bin/sh\n")
  browser.chmod(0o755)
  env = desktop_pointer_browser_env({
    "VIEWPORT_WIDTH": "1600",
    "AGENT_BROWSER_CONFIG": _browser_config(tmp_path, browser),
  })
  assert env == {
    "AGENT_BROWSER_EXECUTABLE_PATH": str(DESKTOP_POINTER_WRAPPER),
    "MOBIUS_SCREENSHOT_REAL_BROWSER": str(browser),
  }


def test_phone_turn_and_missing_browser_keep_the_configured_executable(tmp_path):
  browser = tmp_path / "chrome"
  browser.write_text("#!/bin/sh\n")
  browser.chmod(0o755)
  config = _browser_config(tmp_path, browser)
  assert desktop_pointer_browser_env({
    "VIEWPORT_WIDTH": "412", "AGENT_BROWSER_CONFIG": config,
  }) == {}
  assert desktop_pointer_browser_env({
    "VIEWPORT_WIDTH": "1600",
    "AGENT_BROWSER_CONFIG": _browser_config(tmp_path, tmp_path / "missing"),
  }) == {}


def test_idle_agent_browsers_close_within_a_few_minutes():
  """An idle browser costs memory the container is billed for; a short idle
  lifetime frees it, and the next command relaunches in about two seconds."""
  assert 60_000 <= int(DEFAULT_AGENT_BROWSER_IDLE_TIMEOUT_MS) <= 300_000
