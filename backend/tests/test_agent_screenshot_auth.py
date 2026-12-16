"""Regression coverage for authenticated screenshot readiness checks."""

import fcntl
import importlib.util
import json
import math
import os
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest


SCRIPT = Path(__file__).parents[1] / "scripts" / "agent-screenshot.sh"
SESSION_RESET = (
  Path(__file__).parents[1] / "scripts" / "agent_browser_session_reset.py"
)
PREVIEW_APP = Path(__file__).parents[1] / "scripts" / "preview_app.sh"
SHELL = Path(__file__).parents[2] / "frontend" / "src" / "components" / "Shell" / "Shell.jsx"
STANDALONE = (
  Path(__file__).parents[2]
  / "frontend"
  / "src"
  / "components"
  / "StandaloneApp"
  / "StandaloneApp.jsx"
)
SHELL_ENTRY = "index-test-fixture.js"


def _physical_pixels(css_pixels: int | float | str, pixel_ratio: float) -> int:
  return math.floor(float(css_pixels) * pixel_ratio + 0.5)


def _fixture_script(tmp_path: Path) -> Path:
  """Copy the helper beside a minimal built-shell fixture.

  The backend CI job intentionally does not build the frontend. Keeping the
  fixture under tmp_path makes the helper's dist dependency explicit without
  mutating the checkout or weakening its production freshness check.
  """
  root = tmp_path / "fixture"
  script = root / "backend" / "scripts" / SCRIPT.name
  script.parent.mkdir(parents=True, exist_ok=True)
  shutil.copy2(SCRIPT, script)
  shutil.copy2(SESSION_RESET, script.with_name(SESSION_RESET.name))
  shutil.copy2(SCRIPT.with_name("chrome-desktop-pointer.sh"), script.with_name("chrome-desktop-pointer.sh"))
  app = root / "backend" / "app"
  app.mkdir(exist_ok=True)
  (app / "__init__.py").touch()
  process_owner = SCRIPT.parents[1] / "app" / "browser_processes.py"
  shutil.copy2(process_owner, app / process_owner.name)
  dist = root / "frontend" / "dist"
  dist.mkdir(parents=True, exist_ok=True)
  (dist / "index.html").write_text(
    f'<script type="module" src="/assets/{SHELL_ENTRY}"></script>',
    encoding="utf-8",
  )
  return script


def _fake_browser(tmp_path: Path) -> tuple[Path, Path]:
  marker = tmp_path / "screenshot-called"
  sleep = tmp_path / "sleep"
  sleep.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
  sleep.chmod(0o755)
  png_writer = tmp_path / "fake-png.py"
  png_writer.write_text(
    "import struct, sys\n"
    "path, width, height, size = sys.argv[1], *map(int, sys.argv[2:])\n"
    "header = (b'\\x89PNG\\r\\n\\x1a\\n' + struct.pack('>I', 13) + b'IHDR' "
    "+ struct.pack('>II', width, height))\n"
    "with open(path, 'wb') as handle:\n"
    "  handle.write(header + bytes(max(0, size - len(header))))\n",
    encoding="utf-8",
  )
  browser = tmp_path / "agent-browser"
  browser.write_text(
    "#!/bin/sh\n"
    "printf '%s\\n' \"$*\" >> \"$FAKE_BROWSER_LOG\"\n"
    "printf '%s|%s|%s|%s\\n' "
    "\"${AGENT_BROWSER_SESSION-}\" \"${AGENT_BROWSER_PROFILE-}\" "
    "\"${AGENT_BROWSER_ARGS-}\" \"${AGENT_BROWSER_DEFAULT_TIMEOUT-}\" "
    ">> \"$FAKE_BROWSER_IDENTITY_LOG\"\n"
    "printf '%s\\n' \"${MOBIUS_SCREENSHOT_DEADLINE-}\" >> \"$FAKE_DEADLINE_LOG\"\n"
    "if [ -n \"${FAKE_COMMAND_DELAY:-}\" ]; then\n"
    "  python3 -c 'import sys, time; time.sleep(float(sys.argv[1]))' \"$FAKE_COMMAND_DELAY\"\n"
    "fi\n"
    "if [ -e /proc/$$/fd/9 ]; then : > \"$FAKE_CAPTURE_LOCK_INHERITED\"; fi\n"
    "if [ \"$1\" = eval ] && [ \"${2:-}\" != --stdin ]; then\n"
    "  case \"${FAKE_TIMEOUT_EVAL_MODE:-}\" in\n"
    "    always) exit 124 ;;\n"
    "    auth-always)\n"
    "      case \"$2\" in */api/owner/timezone*) exit 124 ;; esac\n"
    "      ;;\n"
    "    freshness) case \"$2\" in *src.split*) exit 124 ;; esac ;;\n"
    "    once)\n"
    "      if [ ! -e \"$FAKE_TIMEOUT_EVAL_MARKER\" ]; then\n"
    "        : > \"$FAKE_TIMEOUT_EVAL_MARKER\"\n"
    "        exit 124\n"
    "      fi\n"
    "      ;;\n"
    "  esac\n"
    "fi\n"
    "case \"$1\" in\n"
    "  open)\n"
    "    if [ ! -f \"$FAKE_POINTER_STATE\" ]; then\n"
    "      case \"${AGENT_BROWSER_EXECUTABLE_PATH:-}\" in *chrome-desktop-pointer.sh) echo true ;; *) echo false ;; esac > \"$FAKE_POINTER_STATE\"\n"
    "    fi\n"
    "    if [ -n \"${FAKE_FIRST_OPEN_DELAY:-}\" ] && [ ! -e \"$FAKE_FIRST_OPEN_MARKER\" ]; then\n"
    "      : > \"$FAKE_FIRST_OPEN_MARKER\"\n"
    "      python3 -c 'import sys, time; time.sleep(float(sys.argv[1]))' \"$FAKE_FIRST_OPEN_DELAY\"\n"
    "    fi\n"
    "    if [ \"${FAKE_SINGLETON_LOCK_ALWAYS:-0}\" = 1 ]; then\n"
    "      echo 'Failed to create a ProcessSingleton for your profile directory' >&2\n"
    "      exit 1\n"
    "    fi\n"
    "    if [ \"${FAKE_SINGLETON_LOCK_ONCE:-0}\" = 1 ] "
    "&& [ ! -e \"$FAKE_SINGLETON_LOCK_MARKER\" ]; then\n"
    "      : > \"$FAKE_SINGLETON_LOCK_MARKER\"\n"
    "      echo 'Failed to create a ProcessSingleton for your profile directory' >&2\n"
    "      exit 1\n"
    "    fi\n"
    "    if [ \"${FAKE_BOOTSTRAP_INTERCEPT_ONCE:-0}\" = 1 ] "
    "&& [ \"$2\" = http://mobius.test/api/browser-bootstrap ] "
    "&& [ ! -e \"$FAKE_BOOTSTRAP_INTERCEPT_MARKER\" ]; then\n"
    "      : > \"$FAKE_BOOTSTRAP_INTERCEPT_MARKER\"\n"
    "      printf '%s\\n' http://mobius.test/shell/ > \"$FAKE_BROWSER_URL_FILE\"\n"
    "    else\n"
    "      printf '%s\\n' \"$2\" > \"$FAKE_BROWSER_URL_FILE\"\n"
    "    fi\n"
    "    if [ -n \"${FAKE_CANONICAL_TARGET_URL:-}\" ]; then\n"
    "      case \"$2\" in\n"
    "        */chat/*) printf '%s\\n' \"$FAKE_CANONICAL_TARGET_URL\" > \"$FAKE_BROWSER_NEXT_URL_FILE\" ;;\n"
    "      esac\n"
    "    fi\n"
    "    ;;\n"
    "  get)\n"
    "    if [ \"$2\" = url ]; then\n"
    "      cat \"$FAKE_BROWSER_URL_FILE\"\n"
    "      if [ -s \"$FAKE_BROWSER_NEXT_URL_FILE\" ]; then\n"
    "        mv \"$FAKE_BROWSER_NEXT_URL_FILE\" \"$FAKE_BROWSER_URL_FILE\"\n"
    "      fi\n"
    "    fi\n"
    "    ;;\n"
    "  eval)\n"
    "    if [ \"$2\" = \"--stdin\" ]; then cat > \"$FAKE_BROWSER_STDIN_LOG\"; exit 0; fi\n"
    "    case \"$2\" in\n"
    "      *body\\ \\>\\ iframe#app*) printf '[%s,%s,%s]\\n' \"${FAKE_PUBLIC_APP:-false}\" \"$(cat \"$FAKE_POINTER_STATE\" 2>/dev/null || echo false)\" \"$(test -e \"${FAKE_HIDDEN_PAGE:-/nonexistent}\" && echo true || echo false)\" ;;\n"
    "      */api/owner/timezone*) printf '%s\\n' \"$FAKE_AUTH_OUTPUT\" ;;\n"
    "      *src.split*) python3 -c 'import json,os; print(json.dumps(os.environ[\"FAKE_LOADED_ASSET\"]))' ;;\n"
    "      *matchMedia*hover*) cat \"$FAKE_POINTER_STATE\" ;;\n"
    "      location.href) printf '\"%s\"\\n' \"${FAKE_CURRENT_HREF:-http://mobius.test/shell/}\" ;;\n"
    "      *serviceWorker*) printf '%s\\n' true ;;\n"
    "      *) printf '%s\\n' true ;;\n"
    "    esac\n"
    "    ;;\n"
    "  set)\n"
    "    if [ \"${FAKE_VIEWPORT_FAIL_ONCE:-0}\" = 1 ] && [ ! -e \"$FAKE_VIEWPORT_MARKER\" ]; then\n"
    "      : > \"$FAKE_VIEWPORT_MARKER\"\n"
    "      exit 1\n"
    "    fi\n"
    "    ;;\n"
    "  wait)\n"
    "    case \"$*\" in\n"
    "      *iframe\\[data-app-id*)\n"
    "        if [ \"${FAKE_APP_WAIT_ERROR:-0}\" = 1 ]; then exit 1; fi ;;\n"
    "    esac\n"
    "    if [ \"${FAKE_WAIT_ERROR:-0}\" = 1 ]; then\n"
    "      printf '%s\\n' 'renderer disconnected' >&2\n"
    "      exit 1\n"
    "    fi\n"
    "    ;;\n"
    "  screenshot)\n"
    "    count=$(cat \"$FAKE_SCREENSHOT_COUNT_FILE\" 2>/dev/null || printf 0)\n"
    "    count=$((count + 1))\n"
    "    printf '%s\\n' \"$count\" > \"$FAKE_SCREENSHOT_COUNT_FILE\"\n"
    "    if [ \"${FAKE_SCREENSHOT_FAIL_AFTER_WARMUP:-0}\" = 1 ] && [ \"$count\" -gt 1 ]; then\n"
    "      printf partial > \"$2\"\n"
    "      exit 1\n"
    "    fi\n"
    "    if [ \"${FAKE_SCREENSHOT_FAIL_ONCE:-0}\" = 1 ] && [ ! -e \"$FAKE_SCREENSHOT_RETRY_MARKER\" ]; then\n"
    "      : > \"$FAKE_SCREENSHOT_RETRY_MARKER\"\n"
    "      exit 1\n"
    "    fi\n"
    "    if [ \"${FAKE_SCREENSHOT_TINY_ONCE:-0}\" = 1 ] && [ ! -e \"$FAKE_SCREENSHOT_TINY_MARKER\" ]; then\n"
    "      : > \"$FAKE_SCREENSHOT_TINY_MARKER\"\n"
    "      python3 \"$FAKE_PNG_WRITER\" \"$2\" \"$FAKE_PNG_WIDTH\" \"$FAKE_PNG_HEIGHT\" 100\n"
    "    else\n"
    "      python3 \"$FAKE_PNG_WRITER\" \"$2\" \"$FAKE_PNG_WIDTH\" \"$FAKE_PNG_HEIGHT\" 9000\n"
    "    fi\n"
    "    : > \"$FAKE_SCREENSHOT_MARKER\"\n"
    "    ;;\n"
    "  *) exit 0 ;;\n"
    "esac\n",
    encoding="utf-8",
  )
  browser.chmod(0o755)
  return browser, marker


def _run_helper(
  tmp_path: Path, *, auth_ok: bool, route: str = "/chat/example",
  viewport_width: int | float | str = 412,
  viewport_height: int | float | str = 915,
  viewport_pixel_ratio: int | float | str = 1,
  content_only: bool = False,
  preserve_cache: bool = False,
  current_page: bool = False,
  loaded_asset: str | None = None,
  viewport_fail_once: bool = False,
  screenshot_fail_once: bool = False,
  screenshot_fail_after_warmup: bool = False,
  canonical_target_url: str | None = None,
  screenshot_tiny_once: bool = False,
  wait_error: bool = False,
  app_wait_error: bool = False,
  preview_app: bool = False,
  record_resets: bool = False,
  timeout_eval_mode: str = "",
  auth_result: str | None = None,
  auth_output: str | None = None,
  bootstrap_intercept_once: bool = False,
  public_app: bool = False,
  existing_output: bytes | None = None,
  profile_locked: bool = False,
  subprocess_timeout: float | None = None,
  first_open_delay: float | None = None,
  extra_env: dict[str, str] | None = None,
  profile_lock_target: str | None = None,
  singleton_lock_once: bool = False,
  singleton_lock_always: bool = False,
  profile_lock_artifacts: tuple[str, ...] = (
    "SingletonLock", "SingletonCookie", "SingletonSocket",
  ),
) -> tuple[subprocess.CompletedProcess, Path, Path, Path]:
  _, marker = _fake_browser(tmp_path)
  script = _fixture_script(tmp_path)
  if record_resets:
    script.with_name(SESSION_RESET.name).write_text(
      "import sys\n"
      "from pathlib import Path\n"
      "with Path(sys.argv[1]).with_suffix('.resets').open('a') as log:\n"
      "  log.write(sys.argv[1] + '\\n')\n"
      "Path(sys.argv[1]).with_suffix('.pointer').unlink(missing_ok=True)\n"
      "Path(sys.argv[1]).with_suffix('.hidden').unlink(missing_ok=True)\n"
    )
  output = tmp_path / "shot.png"
  browser_log = tmp_path / "browser.log"
  browser_profile = tmp_path / "browser-profile"
  browser_profile.mkdir(exist_ok=True)
  if existing_output is not None:
    output.write_bytes(existing_output)
  if profile_lock_target is not None:
    for artifact in profile_lock_artifacts:
      (browser_profile / artifact).symlink_to(profile_lock_target)
  try:
    normalized_ratio = min(4.0, max(0.5, float(viewport_pixel_ratio)))
    fake_png_width = _physical_pixels(viewport_width, normalized_ratio)
    fake_png_height = _physical_pixels(viewport_height, normalized_ratio)
  except (TypeError, ValueError):
    fake_png_width = fake_png_height = 1
  env = {
    **os.environ,
    "CHAT_ID": "",
    "AGENT_BROWSER_CONFIG": "",
    # A desktop agent turn exports the pointer wrapper; tests choose their own.
    "AGENT_BROWSER_EXECUTABLE_PATH": "",
    "MOBIUS_SCREENSHOT_REAL_BROWSER": "",
    "BASH_ENV": "",
    "PATH": f"{tmp_path}:{os.environ['PATH']}",
    "TMPDIR": str(tmp_path),
    "AGENT_TOKEN": "test-token",
    "API_BASE_URL": "http://mobius.test",
    "VIEWPORT_WIDTH": str(viewport_width),
    "VIEWPORT_HEIGHT": str(viewport_height),
    "VIEWPORT_PIXEL_RATIO": str(viewport_pixel_ratio),
    "AGENT_BROWSER_SESSION": "test-session",
    "AGENT_BROWSER_PROFILE": str(browser_profile),
    "AGENT_BROWSER_ARGS": "--test-daemon-identity",
    "AGENT_BROWSER_DEFAULT_TIMEOUT": "",
    "FAKE_AUTH_OUTPUT": (
      auth_output if auth_output is not None
      else json.dumps(
        auth_result if auth_result is not None else ("ok" if auth_ok else "rejected")
      )
    ),
    "FAKE_LOADED_ASSET": loaded_asset or SHELL_ENTRY,
    "FAKE_BROWSER_LOG": str(browser_log),
    "FAKE_POINTER_STATE": str(tmp_path / "browser-profile.pointer"),
    "FAKE_BROWSER_IDENTITY_LOG": str(tmp_path / "browser-identity.log"),
    "FAKE_CAPTURE_LOCK_INHERITED": str(tmp_path / "capture-lock-inherited"),
    "FAKE_SCREENSHOT_MARKER": str(marker),
    "FAKE_VIEWPORT_FAIL_ONCE": "1" if viewport_fail_once else "0",
    "FAKE_VIEWPORT_MARKER": str(tmp_path / "viewport-ready"),
    "FAKE_SCREENSHOT_FAIL_ONCE": "1" if screenshot_fail_once else "0",
    "FAKE_SCREENSHOT_FAIL_AFTER_WARMUP": (
      "1" if screenshot_fail_after_warmup else "0"
    ),
    "FAKE_SCREENSHOT_COUNT_FILE": str(tmp_path / "screenshot-count"),
    "FAKE_SCREENSHOT_RETRY_MARKER": str(tmp_path / "screenshot-retried"),
    "FAKE_SCREENSHOT_TINY_ONCE": "1" if screenshot_tiny_once else "0",
    "FAKE_SCREENSHOT_TINY_MARKER": str(tmp_path / "screenshot-tiny"),
    "FAKE_PNG_WRITER": str(tmp_path / "fake-png.py"),
    "FAKE_PNG_WIDTH": str(fake_png_width),
    "FAKE_PNG_HEIGHT": str(fake_png_height),
    "FAKE_BROWSER_URL_FILE": str(tmp_path / "browser-url"),
    "FAKE_BROWSER_NEXT_URL_FILE": str(tmp_path / "browser-next-url"),
    "FAKE_CANONICAL_TARGET_URL": canonical_target_url or "",
    "FAKE_BROWSER_STDIN_LOG": str(tmp_path / "browser-stdin.log"),
    "FAKE_WAIT_ERROR": "1" if wait_error else "0",
    "FAKE_APP_WAIT_ERROR": "1" if app_wait_error else "0",
    "FAKE_TIMEOUT_EVAL_MODE": timeout_eval_mode,
    "FAKE_TIMEOUT_EVAL_MARKER": str(tmp_path / "timeout-eval-once"),
    "FAKE_BOOTSTRAP_INTERCEPT_ONCE": "1" if bootstrap_intercept_once else "0",
    "FAKE_BOOTSTRAP_INTERCEPT_MARKER": str(tmp_path / "bootstrap-intercepted"),
    "FAKE_PUBLIC_APP": "true" if public_app else "false",
    "FAKE_SINGLETON_LOCK_ONCE": "1" if singleton_lock_once else "0",
    "FAKE_SINGLETON_LOCK_ALWAYS": "1" if singleton_lock_always else "0",
    "FAKE_SINGLETON_LOCK_MARKER": str(tmp_path / "singleton-lock-once"),
    "FAKE_FIRST_OPEN_DELAY": "" if first_open_delay is None else str(first_open_delay),
    "FAKE_FIRST_OPEN_MARKER": str(tmp_path / "first-open-delayed"),
    "FAKE_DEADLINE_LOG": str(tmp_path / "deadline.log"),
    **(extra_env or {}),
  }
  args = ["bash", str(script)]
  if content_only:
    args.append("--content-only")
  if preserve_cache:
    args.append("--preserve-cache")
  if current_page:
    args.append("--current-page")
  args.extend([route, str(output)])
  if preview_app:
    preview = script.with_name(PREVIEW_APP.name)
    shutil.copy2(PREVIEW_APP, preview)
    args = ["bash", str(preview), "42", str(output)]
  lock_handle = None
  try:
    if profile_locked:
      lock_handle = Path(f"{browser_profile}.capture.lock").open("w")
      fcntl.flock(lock_handle, fcntl.LOCK_EX)
    result = subprocess.run(
      args,
      env=env,
      text=True,
      capture_output=True,
      check=False,
      timeout=subprocess_timeout,
    )
  finally:
    if lock_handle is not None:
      fcntl.flock(lock_handle, fcntl.LOCK_UN)
      lock_handle.close()
  return result, output, marker, browser_log


def test_stale_foreign_container_profile_lock_is_repaired_before_launch(tmp_path: Path):
  profile = tmp_path / "browser-profile"
  result, output, marker, _ = _run_helper(
    tmp_path,
    auth_ok=True,
    profile_lock_target="previous-container-999999",
    profile_lock_artifacts=("SingletonLock",),
  )

  assert result.returncode == 0, result.stderr
  assert output.exists()
  assert marker.exists()
  assert not any(
    (profile / artifact).is_symlink()
    for artifact in ("SingletonLock", "SingletonCookie", "SingletonSocket")
  )


def test_recycled_local_profile_lock_pid_is_cleared(tmp_path: Path):
  profile = tmp_path / "browser-profile"
  result, output, marker, _ = _run_helper(
    tmp_path,
    auth_ok=True,
    profile_lock_target=f"{socket.gethostname()}-{os.getpid()}",
  )

  assert result.returncode == 0, result.stderr
  assert output.exists()
  assert marker.exists()
  assert not any(
    (profile / artifact).is_symlink()
    for artifact in ("SingletonLock", "SingletonCookie", "SingletonSocket")
  )


@pytest.mark.parametrize("browser", ["chrome", "chrome-headless-shell"])
def test_live_local_chromium_profile_lock_is_preserved(tmp_path: Path, browser):
  profile = tmp_path / "browser-profile"
  owner = subprocess.Popen(
    ["bash", "-c", f"exec -a {browser} python3 -c 'import time; time.sleep(30)' "
     '"--user-data-dir=$1"', "bash", str(profile)],
  )
  try:
    # Wait for exec to replace bash so the lock target names the live browser.
    for _ in range(100):
      if (Path("/proc") / str(owner.pid) / "cmdline").read_bytes().startswith(
        f"{browser}\0".encode()
      ):
        break
      time.sleep(0.01)
    result, output, marker, _ = _run_helper(
      tmp_path, auth_ok=True,
      profile_lock_target=f"{socket.gethostname()}-{owner.pid}",
    )
    assert result.returncode == 0, result.stderr
    assert output.exists() and marker.exists()
    assert all((profile / artifact).is_symlink() for artifact in (
      "SingletonLock", "SingletonCookie", "SingletonSocket",
    ))
  finally:
    owner.terminate()
    owner.wait(timeout=5)


def test_singleton_contention_resets_exact_profile_once_then_verifies_capture(tmp_path: Path):
  result, output, marker, browser_log = _run_helper(
    tmp_path, auth_ok=True, singleton_lock_once=True, record_resets=True,
    route="/shell/?app=42",
  )

  assert result.returncode == 0, result.stderr
  assert output.exists() and marker.exists()
  assert (tmp_path / "browser-profile.resets").read_text().count("\n") == 1
  commands = browser_log.read_text().splitlines()
  assert sum("open http://mobius.test/api/browser-bootstrap" in c for c in commands) >= 2
  assert any(c.startswith("wait --fn ") and 'iframe[data-app-id="42"]' in c for c in commands)


def test_singleton_recovery_inherits_the_original_capture_deadline(tmp_path: Path):
  # The profile-contention reset re-execs too; like die()'s recovery it must
  # keep the first attempt's deadline rather than start a fresh budget.
  started = int(time.time())
  result, _, _, _ = _run_helper(
    tmp_path, auth_ok=True, singleton_lock_once=True, record_resets=True,
    extra_env={
      "MOBIUS_SCREENSHOT_DEADLINE": "1", "MOBIUS_SCREENSHOT_BUDGET_SECONDS": "90",
    },
  )

  assert result.returncode == 0, result.stderr
  assert (tmp_path / "browser-profile.resets").read_text().count("\n") == 1
  recovered = {
    value for value in (tmp_path / "deadline.log").read_text().splitlines()
    if value not in ("", "1")
  }
  assert len(recovered) == 1
  assert started + 90 <= int(recovered.pop()) <= int(time.time()) + 90


def test_repeated_singleton_contention_fails_after_one_reset(tmp_path: Path):
  result, output, marker, _ = _run_helper(
    tmp_path, auth_ok=True, singleton_lock_always=True, record_resets=True,
  )
  assert result.returncode != 0
  assert "contention persisted after one isolated reset" in result.stderr
  assert (tmp_path / "browser-profile.resets").read_text().count("\n") == 1
  assert not output.exists() and not marker.exists()


def test_unreadable_profile_owner_state_does_not_authorize_lock_removal(monkeypatch):
  # Execute the embedded ownership probe, forcing the OS permission boundary;
  # root-hosted tests cannot reproduce EACCES merely by chmod'ing a fixture.
  probe = SCRIPT.read_text().split("<<'PYOWNER'\n", 1)[1].split("\nPYOWNER", 1)[0]

  def unreadable(_path):
    raise PermissionError("cannot inspect process")

  monkeypatch.setattr(Path, "read_bytes", unreadable)
  monkeypatch.setattr(sys, "argv", ["-", "123", "/tmp/profile", str(SCRIPT.parents[1])])
  with pytest.raises(SystemExit) as stopped:
    exec(compile(probe, str(SCRIPT), "exec"), {})
  assert stopped.value.code == 0  # retain the lock when ownership is unknown


def test_unfamiliar_profile_lock_is_preserved(tmp_path: Path):
  profile = tmp_path / "browser-profile"
  result, output, marker, _ = _run_helper(
    tmp_path,
    auth_ok=True,
    profile_lock_target="unexpected-owner-format",
  )

  assert result.returncode == 0, result.stderr
  assert "unfamiliar owner" in result.stderr
  assert output.exists()
  assert marker.exists()
  assert all(
    (profile / artifact).is_symlink()
    for artifact in ("SingletonLock", "SingletonCookie", "SingletonSocket")
  )


def test_helper_refuses_to_capture_when_protected_request_rejects_token(tmp_path: Path):
  result, output, marker, browser_log = _run_helper(tmp_path, auth_ok=False)

  assert result.returncode != 0
  assert "authentication failed" in result.stderr
  assert "/api/owner/timezone" in browser_log.read_text(encoding="utf-8")
  assert not output.exists()
  assert not marker.exists()


@pytest.mark.parametrize("auth_result", ["unavailable", "unexpected-output"])
def test_probe_failure_is_not_reported_as_token_rejection(tmp_path: Path, auth_result):
  result, output, marker, browser_log = _run_helper(
    tmp_path, auth_ok=True, auth_result=auth_result,
  )
  assert result.returncode != 0
  assert "authentication probe unavailable" in result.stderr
  assert "token was rejected" not in result.stderr
  assert "/api/owner/timezone" in browser_log.read_text()
  assert not output.exists() and not marker.exists()


@pytest.mark.parametrize("auth_output", [
  "not-json", '"ok" trailing', "null", "true", "42", '{"status":"ok"}', '["ok"]',
])
def test_malformed_or_nonstring_auth_output_never_authorizes_capture(tmp_path: Path, auth_output):
  result, output, marker, _ = _run_helper(
    tmp_path, auth_ok=True, auth_output=auth_output,
    existing_output=b"previous good capture",
  )

  assert result.returncode != 0
  assert "authentication probe unavailable" in result.stderr
  assert "token was rejected" not in result.stderr
  assert output.read_bytes() == b"previous good capture"
  assert not marker.exists()


def test_auth_probe_timeout_remains_unavailable_after_one_profile_reset(tmp_path: Path):
  result, output, marker, _ = _run_helper(
    tmp_path, auth_ok=True, timeout_eval_mode="auth-always",
    record_resets=True, existing_output=b"previous good capture",
    subprocess_timeout=10,
  )

  assert result.returncode != 0
  assert "authentication verification timed out again" in result.stderr
  assert (tmp_path / "browser-profile.resets").read_text().count("\n") == 2
  assert output.read_bytes() == b"previous good capture"
  assert not marker.exists()


def test_browser_bootstrap_is_inert_same_origin_html(client):
  response = client.get("/api/browser-bootstrap")

  assert response.status_code == 200
  assert response.headers["content-type"].startswith("text/html")
  assert response.headers["cache-control"] == "no-store"
  assert "<script" not in response.text
  assert "Möbius browser bootstrap" in response.text


def test_helper_captures_after_authentication_is_confirmed(tmp_path: Path):
  result, output, marker, browser_log = _run_helper(tmp_path, auth_ok=True)

  assert result.returncode == 0, result.stderr
  assert output.exists()
  assert marker.exists()

  commands = browser_log.read_text(encoding="utf-8").splitlines()
  target_index = next(
    i for i, command in enumerate(commands)
    if command.startswith("open http://mobius.test/chat/example?__mobius_capture=")
  )
  auth_index = next(i for i, command in enumerate(commands) if "/api/owner/timezone" in command)
  screenshot_index = next(i for i, command in enumerate(commands) if command.startswith("screenshot "))
  assert target_index < auth_index < screenshot_index
  assert not any(
    command.startswith("wait ") and "input[type=password]" in command
    for command in commands
  )
  assert all("test-token" not in command for command in commands)


def test_auth_check_targets_login_surface_not_unrelated_password_fields():
  source = SCRIPT.read_text(encoding="utf-8")

  assert "[data-auth-surface=login]" in source
  assert "input[type=password]" not in source


def test_helper_accepts_a_stable_canonical_shell_route(tmp_path: Path):
  result, output, marker, browser_log = _run_helper(
    tmp_path,
    auth_ok=True,
    canonical_target_url="http://mobius.test/shell/",
  )

  assert result.returncode == 0, result.stderr
  assert output.exists()
  assert marker.exists()
  commands = browser_log.read_text(encoding="utf-8").splitlines()
  target_opens = [
    command for command in commands
    if command.startswith("open http://mobius.test/chat/example?__mobius_capture=")
  ]
  assert len(target_opens) == 1, "a stable canonical redirect must not be retried"


def test_default_capture_detaches_pwa_state_and_verifies_current_shell(tmp_path: Path):
  result, output, marker, browser_log = _run_helper(tmp_path, auth_ok=True)

  assert result.returncode == 0, result.stderr
  assert output.exists()
  assert marker.exists()
  commands = browser_log.read_text(encoding="utf-8").splitlines()
  seed_index = commands.index("eval --stdin")
  seed = (tmp_path / "browser-stdin.log").read_text(encoding="utf-8")
  assert "serviceWorker" in seed
  target_index = next(
    i for i, command in enumerate(commands)
    if command.startswith("open http://mobius.test/chat/example?__mobius_capture=")
  )
  build_index = next(
    i for i, command in enumerate(commands)
    if command.startswith("eval ") and "src.split" in command
  )
  screenshot_index = next(
    i for i, command in enumerate(commands)
    if command.startswith("screenshot ")
  )
  detach_indexes = [
    i for i, command in enumerate(commands) if command == "open about:blank"
  ]
  assert any(index < seed_index for index in detach_indexes)
  assert any(seed_index < index < target_index for index in detach_indexes)
  assert target_index < build_index < screenshot_index


def test_default_capture_detaches_a_stale_controller_before_requiring_bootstrap(
  tmp_path: Path,
):
  result, output, marker, browser_log = _run_helper(tmp_path, auth_ok=True)

  assert result.returncode == 0, result.stderr
  assert output.exists()
  assert marker.exists()
  commands = browser_log.read_text(encoding="utf-8").splitlines()
  first_bootstrap = commands.index("open http://mobius.test/api/browser-bootstrap")
  preflight_unregister = next(
    i for i, command in enumerate(commands)
    if command.startswith("eval ") and "serviceWorker" in command
  )
  first_detach = commands.index("open about:blank")
  second_bootstrap = next(
    i for i, command in enumerate(commands[first_detach + 1:], first_detach + 1)
    if command == "open http://mobius.test/api/browser-bootstrap"
  )
  assert first_bootstrap < preflight_unregister < first_detach < second_bootstrap


def test_stale_worker_bootstrap_interception_recovers_before_authentication(
  tmp_path: Path,
):
  result, output, marker, browser_log = _run_helper(
    tmp_path,
    auth_ok=True,
    bootstrap_intercept_once=True,
  )

  assert result.returncode == 0, result.stderr
  assert output.exists()
  assert marker.exists()
  assert (tmp_path / "bootstrap-intercepted").exists()
  commands = browser_log.read_text(encoding="utf-8").splitlines()
  first_detach = commands.index("open about:blank")
  authenticated_bootstrap = next(
    i for i, command in enumerate(commands[first_detach + 1:], first_detach + 1)
    if command == "open http://mobius.test/api/browser-bootstrap"
  )
  assert first_detach < authenticated_bootstrap


def test_timeout_stops_queueing_commands_and_restarts_the_one_profile(
  tmp_path: Path,
):
  result, output, marker, browser_log = _run_helper(
    tmp_path,
    auth_ok=True,
    timeout_eval_mode="once",
    subprocess_timeout=10,
  )

  assert result.returncode == 0, result.stderr
  assert output.exists()
  assert marker.exists()
  assert "retained browser-state cleanup timed out" in result.stderr
  assert "restarting this chat's isolated browser session once" in result.stderr
  commands = browser_log.read_text(encoding="utf-8").splitlines()
  timed_eval = next(
    i for i, command in enumerate(commands)
    if command.startswith("eval ") and "serviceWorker" in command
  )
  # No navigation/eval/close request is queued behind the poisoned daemon. The
  # process-scoped reset is invisible to this command log; capture starts fresh.
  assert commands[timed_eval + 1] == "open http://mobius.test/api/browser-bootstrap"


def test_second_timeout_reports_the_failed_phase_without_an_infinite_restart(
  tmp_path: Path,
):
  result, output, marker, browser_log = _run_helper(
    tmp_path,
    auth_ok=True,
    timeout_eval_mode="always",
    record_resets=True,
    existing_output=b"last good capture",
    subprocess_timeout=10,
  )

  assert result.returncode != 0
  assert "retained browser-state cleanup timed out again" in result.stderr
  assert "after one isolated browser-session restart" in result.stderr
  assert output.read_bytes() == b"last good capture"
  assert not marker.exists()
  assert (tmp_path / "browser-profile.resets").read_text().splitlines() == [
    str(tmp_path / "browser-profile"), str(tmp_path / "browser-profile"),
  ]
  assert not list(tmp_path.glob("mobius-agent-browser-*.??????"))
  commands = browser_log.read_text(encoding="utf-8").splitlines()
  assert "close" not in commands


def test_stale_shell_fails_instead_of_capturing_misleading_evidence(tmp_path: Path):
  result, output, marker, _ = _run_helper(
    tmp_path,
    auth_ok=True,
    loaded_asset="index-stale.js",
  )

  assert result.returncode != 0
  assert "stale shell loaded" in result.stderr
  assert not output.exists()
  assert not marker.exists()


def test_public_app_host_uses_its_mounted_frame_readiness_contract(tmp_path: Path):
  result, output, marker, browser_log = _run_helper(
    tmp_path,
    auth_ok=True,
    route="/published-map",
    public_app=True,
    loaded_asset="index-stale.js",
  )

  assert result.returncode == 0, result.stderr
  assert output.exists()
  assert marker.exists()
  commands = browser_log.read_text(encoding="utf-8").splitlines()
  assert not any("src.split" in command for command in commands)
  assert any("#status.is-ready" in command for command in commands)


def test_preserve_cache_mode_is_explicit_and_skips_freshness_reset(tmp_path: Path):
  result, output, marker, browser_log = _run_helper(
    tmp_path,
    auth_ok=True,
    preserve_cache=True,
    loaded_asset="index-stale.js",
  )

  assert result.returncode == 0, result.stderr
  assert output.exists()
  assert marker.exists()
  commands = browser_log.read_text(encoding="utf-8").splitlines()
  seed = (tmp_path / "browser-stdin.log").read_text(encoding="utf-8")
  assert "open http://mobius.test/chat/example" in commands
  assert "serviceWorker" not in seed
  assert not any("src.split" in command for command in commands)


@pytest.mark.parametrize("route", [
  "/app/42", "/app/42/?foo=bar", "/shell/?app=42",
  "/shell?foo=bar&app=42", "/shell/?app=%34%32", "/shell/?app=0042",
])
def test_app_capture_waits_for_frame_mounted_state(tmp_path: Path, route: str):
  result, output, marker, browser_log = _run_helper(
    tmp_path, auth_ok=True, route=route,
  )

  assert result.returncode == 0, result.stderr
  assert output.exists()
  assert marker.exists()

  commands = browser_log.read_text(encoding="utf-8").splitlines()
  drawer_index = next(
    i for i, command in enumerate(commands)
    if command.startswith("wait --fn ")
    and ".drawer-overlay--blocking" in command
  )
  readiness_index = next(
    i for i, command in enumerate(commands)
    if command.startswith("wait --fn ")
    and 'iframe[data-app-id="42"]' in command
    and ".canvas-loading" in command
  )
  screenshot_index = next(
    i for i, command in enumerate(commands)
    if command.startswith("screenshot ")
  )
  assert drawer_index < readiness_index < screenshot_index


def test_desktop_capture_does_not_wait_for_modal_drawer(tmp_path: Path):
  _, _, _, browser_log = _run_helper(
    tmp_path,
    auth_ok=True,
    route="/chat/example",
    viewport_width=1200,
    viewport_height=800,
  )

  commands = browser_log.read_text(encoding="utf-8").splitlines()
  assert not any(
    command.startswith("wait --fn ")
    and ".drawer-overlay--blocking" in command
    for command in commands
  )


def test_fractional_shell_viewport_is_rounded_for_agent_browser(tmp_path: Path):
  result, output, marker, browser_log = _run_helper(
    tmp_path,
    auth_ok=True,
    viewport_width=1680,
    viewport_height=956.6666870117188,
  )

  assert result.returncode == 0, result.stderr
  assert output.exists()
  assert marker.exists()
  assert "set viewport 1680 957 1" in browser_log.read_text(
    encoding="utf-8",
  ).splitlines()


def test_capture_matches_chromium_pixel_rounding_without_changing_css_viewport(
  tmp_path: Path,
):
  result, output, marker, browser_log = _run_helper(
    tmp_path,
    auth_ok=True,
    viewport_width=426,
    viewport_height=860,
    viewport_pixel_ratio=2.25,
  )

  assert result.returncode == 0, result.stderr
  assert output.exists()
  assert marker.exists()
  assert "set viewport 426 860 2.25" in browser_log.read_text(
    encoding="utf-8",
  ).splitlines()
  header = output.read_bytes()[:24]
  assert int.from_bytes(header[16:20], "big") == 959
  assert int.from_bytes(header[20:24], "big") == 1935


def test_cold_capture_opens_browser_before_configuring_viewport(tmp_path: Path):
  result, _, _, browser_log = _run_helper(tmp_path, auth_ok=True)

  assert result.returncode == 0, result.stderr
  commands = browser_log.read_text(encoding="utf-8").splitlines()
  assert commands.index("open http://mobius.test/api/browser-bootstrap") < commands.index(
    "set viewport 412 915 1",
  )
  assert "open http://mobius.test/" not in commands


def test_current_page_capture_preserves_document_but_reuses_verified_boundary(
  tmp_path: Path,
):
  result, output, marker, browser_log = _run_helper(
    tmp_path,
    auth_ok=True,
    current_page=True,
    viewport_pixel_ratio=3,
  )

  assert result.returncode == 0, result.stderr
  assert output.exists()
  assert marker.exists()
  commands = browser_log.read_text(encoding="utf-8").splitlines()
  assert not any(command.startswith("open ") for command in commands)
  assert "set viewport 412 915 3" in commands
  assert any(
    command.startswith("eval ") and "__mobiusFontReadiness" in command
    for command in commands
  )
  assert not any("Not now" in command for command in commands), "capture must not dismiss the owner’s open dialog"
  assert not any("Toggle navigation" in command for command in commands)
  assert not any(".drawer-overlay--blocking" in command for command in commands)
  assert any(command.startswith("screenshot ") for command in commands)


def test_browser_commands_keep_one_daemon_identity(tmp_path: Path):
  result, _, _, _ = _run_helper(tmp_path, auth_ok=True)

  assert result.returncode == 0, result.stderr
  identities = (tmp_path / "browser-identity.log").read_text(
    encoding="utf-8",
  ).splitlines()
  expected = (
    f"test-session|{tmp_path / 'browser-profile'}|--test-daemon-identity|"
  )
  assert identities
  assert set(identities) == {expected}


def test_browser_daemon_does_not_inherit_the_capture_transaction_lock(
  tmp_path: Path,
):
  result, _, _, _ = _run_helper(tmp_path, auth_ok=True)

  assert result.returncode == 0, result.stderr
  assert not (tmp_path / "capture-lock-inherited").exists()


def test_browser_failure_includes_last_command_detail(tmp_path: Path):
  result, output, marker, _ = _run_helper(
    tmp_path,
    auth_ok=True,
    wait_error=True,
  )

  assert result.returncode != 0
  assert "target document did not finish its initial paint" in result.stderr
  assert "agent-browser: renderer disconnected" in result.stderr
  assert not output.exists()
  assert not marker.exists()


def test_cold_capture_retries_viewport_until_browser_socket_is_ready(tmp_path: Path):
  result, output, marker, browser_log = _run_helper(
    tmp_path,
    auth_ok=True,
    viewport_fail_once=True,
  )

  assert result.returncode == 0, result.stderr
  assert output.exists()
  assert marker.exists()
  commands = browser_log.read_text(encoding="utf-8").splitlines()
  # Two startup attempts, the final configuration, and the warm-up capture;
  # the kept capture reuses the page the warm-up just prepared.
  assert commands.count("set viewport 412 915 1") == 4
  assert commands.index("set viewport 412 915 1") < max(
    i for i, command in enumerate(commands)
    if command == "open http://mobius.test/api/browser-bootstrap"
  )


def test_final_target_reapplies_the_requested_viewport_at_capture_boundary(tmp_path: Path):
  result, output, marker, browser_log = _run_helper(tmp_path, auth_ok=True)

  assert result.returncode == 0, result.stderr
  assert output.exists()
  assert marker.exists()
  commands = browser_log.read_text(encoding="utf-8").splitlines()
  target_index = next(
    i for i, command in enumerate(commands)
    if command.startswith("open http://mobius.test/chat/example?__mobius_capture=")
  )
  final_viewport_index = max(
    i for i, command in enumerate(commands)
    if command == "set viewport 412 915 1"
  )
  final_screenshot_index = max(
    i for i, command in enumerate(commands)
    if command.startswith("screenshot ")
  )
  final_capture = Path(commands[final_screenshot_index].split(maxsplit=1)[1])
  assert final_capture.parent == output.parent
  assert final_capture.name.startswith(".mobius-screenshot.")
  assert final_capture.suffix == ".png"
  target_viewports = [
    i for i, command in enumerate(commands)
    if i > target_index and command == "set viewport 412 915 1"
  ]
  # Final configuration and the warm-up capture. The kept capture follows the
  # warm-up on the same page, and its IHDR check still proves the viewport.
  assert len(target_viewports) == 2
  assert target_index < final_viewport_index < final_screenshot_index


def test_capture_retries_when_busy_renderer_rejects_first_screenshot(tmp_path: Path):
  result, output, marker, browser_log = _run_helper(
    tmp_path,
    auth_ok=True,
    screenshot_fail_once=True,
  )

  assert result.returncode == 0, result.stderr
  assert output.exists()
  assert marker.exists()
  commands = browser_log.read_text(encoding="utf-8").splitlines()
  assert sum(command.startswith("screenshot ") for command in commands) == 3


def test_capture_primes_the_compositor_before_keeping_evidence(tmp_path: Path):
  result, output, marker, browser_log = _run_helper(tmp_path, auth_ok=True)

  assert result.returncode == 0, result.stderr
  assert output.exists()
  assert marker.exists()
  commands = browser_log.read_text(encoding="utf-8").splitlines()
  screenshots = [
    command for command in commands if command.startswith("screenshot ")
  ]
  assert len(screenshots) == 2
  assert "/mobius-screenshot-warmup." in screenshots[0]
  final_capture = Path(screenshots[1].split(maxsplit=1)[1])
  assert final_capture.parent == output.parent
  assert final_capture.name.startswith(".mobius-screenshot.")
  assert final_capture.suffix == ".png"
  warmup_index = commands.index(screenshots[0])
  post_warmup_frame = next(
    i for i, command in enumerate(commands[warmup_index + 1:], warmup_index + 1)
    if command.startswith("eval ") and "requestAnimationFrame" in command
  )
  assert warmup_index < post_warmup_frame < commands.index(screenshots[1])


def test_failed_final_capture_preserves_last_known_good_output(tmp_path: Path):
  existing = b"last-known-good"
  result, output, _, _ = _run_helper(
    tmp_path,
    auth_ok=True,
    existing_output=existing,
    screenshot_fail_after_warmup=True,
  )

  assert result.returncode != 0
  assert "remained too busy to capture" in result.stderr
  assert output.read_bytes() == existing
  assert not list(tmp_path.glob(".mobius-screenshot.*.png"))
  assert not list(tmp_path.glob("mobius-screenshot-warmup.*.png"))
  assert not list(tmp_path.glob("mobius-agent-browser-error.*"))


def test_shared_profile_transaction_waits_before_browser_commands(tmp_path: Path):
  with pytest.raises(subprocess.TimeoutExpired):
    _run_helper(
      tmp_path,
      auth_ok=True,
      profile_locked=True,
      subprocess_timeout=0.5,
    )

  assert not (tmp_path / "browser.log").exists()


def test_malformed_app_route_is_rejected_before_capture(tmp_path: Path):
  result, output, marker, _ = _run_helper(
    tmp_path,
    auth_ok=True,
    route="/app/42oops",
  )

  assert result.returncode != 0
  assert "require a numeric app id" in result.stderr
  assert not output.exists()
  assert not marker.exists()


def test_shell_capture_retries_a_solid_background_frame(tmp_path: Path):
  result, output, marker, browser_log = _run_helper(
    tmp_path,
    auth_ok=True,
    screenshot_tiny_once=True,
  )

  assert result.returncode == 0, result.stderr
  assert output.stat().st_size == 9000
  assert marker.exists()
  commands = browser_log.read_text(encoding="utf-8").splitlines()
  screenshots = [
    command for command in commands if command.startswith("screenshot ")
  ]
  assert len(screenshots) == 3, "tiny warm-up, retry, then kept capture"


def test_invalid_manual_viewport_fails_before_browser_launch(tmp_path: Path):
  result, output, marker, browser_log = _run_helper(
    tmp_path,
    auth_ok=True,
    viewport_width="nan",
  )

  assert result.returncode != 0
  assert "must be positive numbers" in result.stderr
  assert not output.exists()
  assert not marker.exists()
  assert not browser_log.exists()


def test_invalid_manual_pixel_density_fails_before_browser_launch(tmp_path: Path):
  result, output, marker, browser_log = _run_helper(
    tmp_path,
    auth_ok=True,
    viewport_pixel_ratio="nan",
  )

  assert result.returncode != 0
  assert "pixel ratio must be positive" in result.stderr
  assert not output.exists()
  assert not marker.exists()
  assert not browser_log.exists()


def test_non_app_capture_skips_frame_readiness_wait(tmp_path: Path):
  result, output, marker, browser_log = _run_helper(
    tmp_path, auth_ok=True, route="/chat/example",
  )

  assert result.returncode == 0, result.stderr
  assert output.exists()
  assert marker.exists()
  commands = browser_log.read_text(encoding="utf-8").splitlines()
  assert not any(
    command.startswith("wait --fn ")
    and "iframe[data-app-id=" in command
    for command in commands
  )


def test_shell_capture_waits_for_visual_ownership_and_rendered_fonts(tmp_path: Path):
  result, output, marker, browser_log = _run_helper(
    tmp_path, auth_ok=True, route="/chat/example",
  )

  assert result.returncode == 0, result.stderr
  assert output.exists()
  assert marker.exists()
  commands = browser_log.read_text(encoding="utf-8").splitlines()
  settle_index = next(
    i for i, command in enumerate(commands)
    if command.startswith("wait --fn ")
    and "data-workspace-visual-state" in command
    and "first-contentful-paint" in command
  )
  settle_command = commands[settle_index]
  assert "data-mobius-visual-state" in settle_command
  assert ".platform-degraded .recovery-panel" in settle_command
  assert "shell__chat-view--staging" not in settle_command
  assert "shell__chat-view--held" not in settle_command
  assert "data-mode-motion" not in settle_command
  frame_index = next(
    i for i, command in enumerate(commands)
    if command.startswith("eval ") and "requestAnimationFrame" in command
  )
  fonts_index = max(
    i for i, command in enumerate(commands)
    if command.startswith("eval ")
    and "__mobiusFontReadiness" in command
  )
  font_command = commands[fonts_index]
  assert "settleCapture(document)" in font_command
  viewport_index = max(
    i for i, command in enumerate(commands)
    if command == "set viewport 412 915 1"
  )
  screenshot_index = max(
    i for i, command in enumerate(commands) if command.startswith("screenshot ")
  )
  assert settle_index < frame_index < viewport_index < fonts_index < screenshot_index


def test_content_only_mode_is_set_before_target_navigation(tmp_path: Path):
  result, output, marker, browser_log = _run_helper(
    tmp_path,
    auth_ok=True,
    route="/app/42",
    content_only=True,
  )

  assert result.returncode == 0, result.stderr
  assert output.exists()
  assert marker.exists()
  commands = browser_log.read_text(encoding="utf-8").splitlines()
  seed_index = commands.index("eval --stdin")
  seed = (tmp_path / "browser-stdin.log").read_text(encoding="utf-8")
  assert 'sessionStorage.setItem("mobius:visual-content-only", "1")' in seed
  target_index = next(
    i for i, command in enumerate(commands)
    if command.startswith("open http://mobius.test/app/42?__mobius_capture=")
  )
  readiness_index = next(
    i for i, command in enumerate(commands)
    if command.startswith("wait --fn ")
    and 'iframe[data-app-id="42"]' in command
  )
  screenshot_index = next(
    i for i, command in enumerate(commands)
    if command.startswith("screenshot ")
  )
  assert seed_index < target_index < readiness_index < screenshot_index


def test_default_mode_clears_prior_visual_mode_before_navigation(tmp_path: Path):
  _, _, _, browser_log = _run_helper(tmp_path, auth_ok=True)

  commands = browser_log.read_text(encoding="utf-8").splitlines()
  seed_index = commands.index("eval --stdin")
  seed = (tmp_path / "browser-stdin.log").read_text(encoding="utf-8")
  assert 'sessionStorage.removeItem("mobius:visual-content-only")' in seed
  target_index = next(
    i for i, command in enumerate(commands)
    if command.startswith("open http://mobius.test/chat/example?__mobius_capture=")
  )
  assert seed_index < target_index


def test_content_mode_suppresses_modals_without_dom_surgery():
  helper = SCRIPT.read_text(encoding="utf-8")
  shell = SHELL.read_text(encoding="utf-8")
  standalone = STANDALONE.read_text(encoding="utf-8")

  assert "querySelectorAll('.wt__overlay, #install-backdrop')" not in helper
  assert "const showWalkthrough = !isSharedBrowserAccess && !visualContentOnly" in shell
  assert "!visualContentOnly && (" in standalone


def test_app_preview_requests_ephemeral_content_only_mode():
  source = PREVIEW_APP.read_text(encoding="utf-8")

  assert 'ROUTE="/shell/?app=${APP_ID}"' in source
  assert 'agent-screenshot.sh" --content-only "${ROUTE}"' in source


def test_standalone_app_preview_keeps_numeric_id_as_input():
  source = PREVIEW_APP.read_text(encoding="utf-8")

  assert "preview_app.sh [--standalone] <app_id>" in source
  assert 'f"{base}/api/apps/{app_id}"' in source
  assert 'ROUTE="/apps/${SLUG}/"' in source
  assert "app_id must be numeric" in source


def test_standalone_preview_resolves_slug_without_exposing_it_to_caller(
  tmp_path: Path,
):
  preview = tmp_path / "preview_app.sh"
  shutil.copy2(PREVIEW_APP, preview)
  fake_python = tmp_path / "python3"
  fake_python.write_text(
    "#!/bin/sh\ncat >/dev/null\nprintf '%s\\n' 'duplicate-name-2'\n",
    encoding="utf-8",
  )
  fake_python.chmod(0o755)
  fake_screenshot = tmp_path / "agent-screenshot.sh"
  fake_screenshot.write_text(
    "#!/bin/sh\nprintf '%s\\n' \"$*\" > \"$PREVIEW_LOG\"\n",
    encoding="utf-8",
  )
  fake_screenshot.chmod(0o755)
  log = tmp_path / "preview.log"

  result = subprocess.run(
    [
      "bash", str(preview), "--standalone", "42",
      str(tmp_path / "standalone.png"),
    ],
    env={
      **os.environ,
      "PATH": f"{tmp_path}:{os.environ['PATH']}",
      "AGENT_TOKEN": "test-token",
      "API_BASE_URL": "http://mobius.test",
      "PREVIEW_LOG": str(log),
    },
    text=True,
    capture_output=True,
    check=False,
  )

  assert result.returncode == 0, result.stderr
  assert log.read_text(encoding="utf-8").strip() == (
    f"/apps/duplicate-name-2/ {tmp_path / 'standalone.png'}"
  )


@pytest.mark.parametrize("route", [
  "/app", "/app/", "/app/42/other", "/app/42?app=42",
  "/shell/?app=", "/shell/?app=oops", "/shell/?app=42&app=43",
  "/shell/?app=42&app=42", "/shell/?app=42%27%5D", "/shell/?app=-42",
])
def test_ambiguous_app_intent_fails_before_browser_launch(tmp_path: Path, route: str):
  result, output, marker, browser_log = _run_helper(
    tmp_path, auth_ok=True, route=route,
  )
  assert result.returncode != 0
  assert "numeric app id" in result.stderr
  assert not browser_log.exists()
  assert not output.exists()
  assert not marker.exists()


def test_default_preview_wrapper_runs_the_app_readiness_gate(tmp_path: Path):
  result, output, _, browser_log = _run_helper(
    tmp_path, auth_ok=True, preview_app=True,
  )
  assert result.returncode == 0, result.stderr
  assert output.exists()
  commands = browser_log.read_text().splitlines()
  assert any(command.startswith("open http://mobius.test/shell/?app=42&") for command in commands)
  assert any(command.startswith("wait --fn ") and 'iframe[data-app-id="42"]' in command for command in commands)
  assert 'sessionStorage.setItem("mobius:visual-content-only", "1")' in (tmp_path / "browser-stdin.log").read_text()


@pytest.mark.parametrize("preview_app", [False, True])
def test_unmounted_app_never_overwrites_previous_screenshot(tmp_path: Path, preview_app: bool):
  result, output, marker, _ = _run_helper(
    tmp_path, auth_ok=True, route="/app/42", preview_app=preview_app,
    app_wait_error=True, existing_output=b"previous good capture",
  )
  assert result.returncode != 0
  assert "app 42 did not reach its mounted frame" in result.stderr
  assert output.read_bytes() == b"previous good capture"
  assert not marker.exists()
  assert not list(tmp_path.glob("mobius-agent-browser-*.??????"))


def test_command_deadline_kills_a_term_resistant_client(tmp_path: Path):
  """Exercise real GNU timeout, not a fake executable returning exit 124."""
  browser = tmp_path / "agent-browser"
  browser.write_text(
    "#!/usr/bin/env python3\n"
    "import os, signal, time\n"
    "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
    "open(os.environ['CLIENT_PID'], 'w').write(str(os.getpid()))\n"
    "while True: time.sleep(1)\n"
  )
  browser.chmod(0o755)
  # Source the production functions without executing capture initialization.
  functions = SCRIPT.read_text().split('FONT_READINESS_EXPR=', 1)[0]
  command = functions + '''
BROWSER_ERROR_FILE="$TEST_ERROR"
BROWSER_TIMEOUT_FILE="$TEST_TIMEOUT"
BROWSER_PHASE="resistant client"
BROWSER_STEP_CEILING_SECONDS=1
status=0
browser_command eval true || status=$?
printf '%s' "$status"
'''
  started = time.monotonic()
  result = subprocess.run(
    ["bash", "-c", command],
    env={**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}",
         "CLIENT_PID": str(tmp_path / "pid"),
         "TEST_ERROR": str(tmp_path / "error"),
         "TEST_TIMEOUT": str(tmp_path / "timeout")},
    text=True, capture_output=True, timeout=8,
  )
  assert result.returncode == 0, result.stderr
  assert result.stdout == "124"
  assert time.monotonic() - started < 6
  # A step-ceiling kill marks a stuck browser, which earns the reset path.
  assert (tmp_path / "timeout").read_text().splitlines() == ["resistant client", "step"]
  pid = int((tmp_path / "pid").read_text())
  # The killed client can vanish between any two /proc reads, so read once:
  # a missing entry or a zombie's empty cmdline both mean it is gone.
  try:
    cmdline = Path(f"/proc/{pid}/cmdline").read_bytes()
  except (FileNotFoundError, ProcessLookupError):
    cmdline = b""
  assert not cmdline


def test_current_page_timeout_cleans_up_without_retrying_lost_document(tmp_path: Path):
  result, output, marker, browser_log = _run_helper(
    tmp_path, auth_ok=True, current_page=True, timeout_eval_mode="always",
    record_resets=True, existing_output=b"last good capture", subprocess_timeout=10,
  )
  assert result.returncode != 0
  assert "current-page state was lost" in result.stderr
  assert output.read_bytes() == b"last good capture"
  assert not marker.exists()
  assert (tmp_path / "browser-profile.resets").read_text().splitlines() == [
    str(tmp_path / "browser-profile"),
  ]
  commands = browser_log.read_text().splitlines()
  assert sum(command.startswith("eval ") for command in commands) == 1
  assert not any(command.startswith("open ") for command in commands)
  assert not list(tmp_path.glob("mobius-agent-browser-*.??????"))


@pytest.mark.parametrize("status,network_error,expected", [
  (200, False, "ok"), (401, False, "rejected"), (403, False, "rejected"),
  (500, False, "unavailable"), (200, True, "unavailable"),
])
def test_auth_probe_javascript_classifies_the_owner_response(status, network_error, expected):
  line = next(line.strip() for line in SCRIPT.read_text().splitlines()
              if "fetch('/api/owner/timezone?agent-screenshot-auth=" in line)
  expression = json.loads(line[:-1].strip())  # Remove shell continuation, decode quoted JS.
  script = (
    "const localStorage = {getItem: () => 'test-token'};"
    "const document = {querySelector: () => null};"
    "const fetch = async (url, options) => {"
    "if (!url.startsWith('/api/owner/timezone?')) throw Error('unexpected probe');"
    "if (options.headers.Authorization !== 'Bearer test-token') throw Error('missing auth');"
    + ("throw Error('offline');" if network_error else
       f"return {{status: {status}, ok: {str(status == 200).lower()}}};")
    + "};" + expression + ".then(result => process.stdout.write(result));"
  )
  result = subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True)
  assert result.stdout == expected


def test_slow_first_navigation_on_a_busy_machine_is_not_killed_or_reset(tmp_path: Path):
  """A loaded 1 GB server answers every command in ~5 s; that is not a hang.

  A fixed 5 s kill once cut the first navigation mid-flight, wedged the
  daemon, and then reset a healthy session. Only agent-browser's own action
  timeout plus a grace marks a command as stuck.
  """
  result, output, marker, browser_log = _run_helper(
    tmp_path, auth_ok=True, first_open_delay=6.5, record_resets=True,
    subprocess_timeout=60,
  )

  assert result.returncode == 0, result.stderr
  assert "timed out" not in result.stderr
  assert not (tmp_path / "browser-profile.resets").exists()
  assert output.exists() and marker.exists()
  assert browser_log.read_text().splitlines()[0].startswith(
    "open http://mobius.test/api/browser-bootstrap"
  )


def test_command_past_agent_browser_own_timeout_resets_the_stuck_session_once(tmp_path: Path):
  # agent-browser answers within its 1 s action timeout unless its daemon is
  # stuck, so the helper's step ceiling is that bound plus a 15 s grace.
  result, output, marker, _ = _run_helper(
    tmp_path, auth_ok=True, first_open_delay=30, record_resets=True,
    extra_env={"AGENT_BROWSER_DEFAULT_TIMEOUT": "1000"}, subprocess_timeout=40,
  )

  assert result.returncode == 0, result.stderr
  assert "browser startup timed out; restarting this chat's isolated browser session once" in result.stderr
  assert (tmp_path / "browser-profile.resets").read_text().count("\n") == 1
  assert output.exists() and marker.exists()


def test_capture_deadline_stops_a_slow_command_without_resetting(tmp_path: Path):
  # The recovery attempt inherits the original deadline; eight seconds remain,
  # so the slow navigation starts and the deadline, not the step ceiling, ends it.
  started = time.monotonic()
  result, output, marker, _ = _run_helper(
    tmp_path, auth_ok=True, first_open_delay=30, record_resets=True,
    existing_output=b"previous good capture", subprocess_timeout=25,
    extra_env={
      "MOBIUS_SCREENSHOT_BUDGET_SECONDS": "140",
      "MOBIUS_SCREENSHOT_RECOVERY_COUNT": "1",
      "MOBIUS_SCREENSHOT_DEADLINE": str(int(time.time()) + 8),
    },
  )

  assert result.returncode != 0
  assert time.monotonic() - started < 15
  assert "browser startup did not finish within the 140s capture budget" in result.stderr
  assert "left running instead of being reset" in result.stderr
  assert "timed out again" not in result.stderr
  # The step that the deadline cut short must not report its own reason.
  assert "did not become ready for viewport configuration" not in result.stderr
  assert not (tmp_path / "browser-profile.resets").exists()
  assert output.read_bytes() == b"previous good capture"
  assert not marker.exists()


def test_too_little_budget_left_fails_before_starting_a_command(tmp_path: Path):
  # Three seconds is less than one busy-machine command: starting it would only
  # kill it mid-flight, which can wedge the daemon.
  started = time.monotonic()
  result, output, marker, browser_log = _run_helper(
    tmp_path, auth_ok=True, record_resets=True,
    existing_output=b"previous good capture", subprocess_timeout=20,
    extra_env={
      "MOBIUS_SCREENSHOT_BUDGET_SECONDS": "140",
      "MOBIUS_SCREENSHOT_RECOVERY_COUNT": "1",
      "MOBIUS_SCREENSHOT_DEADLINE": str(int(time.time()) + 3),
    },
  )

  assert result.returncode != 0
  assert time.monotonic() - started < 10
  assert "browser startup did not finish within the 140s capture budget" in result.stderr
  assert "capture budget ran out before the next command" in result.stderr
  assert not browser_log.exists()
  assert not (tmp_path / "browser-profile.resets").exists()
  assert output.read_bytes() == b"previous good capture"
  assert not marker.exists()


def test_timeout_reports_its_phase_not_the_skipped_check_reason(tmp_path: Path):
  # After the freshness probe times out, the check never ran: reporting "stale
  # shell loaded (got none)" would send the agent after a build problem.
  result, output, marker, _ = _run_helper(
    tmp_path, auth_ok=True, timeout_eval_mode="freshness", record_resets=True,
    existing_output=b"previous good capture", subprocess_timeout=20,
  )

  assert result.returncode != 0
  assert "shell freshness verification timed out; restarting" in result.stderr
  assert "shell freshness verification timed out again" in result.stderr
  assert "stale shell" not in result.stderr
  assert (tmp_path / "browser-profile.resets").read_text().count("\n") == 2
  assert output.read_bytes() == b"previous good capture"
  assert not marker.exists()


def test_leading_zero_action_timeout_is_decimal_not_octal(tmp_path: Path):
  # Bash arithmetic reads 09000 as invalid octal and would abort the helper.
  result, output, marker, _ = _run_helper(
    tmp_path, auth_ok=True, extra_env={"AGENT_BROWSER_DEFAULT_TIMEOUT": "09000"},
  )

  assert result.returncode == 0, result.stderr
  assert output.exists() and marker.exists()


def _control_module():
  path = Path(__file__).resolve().parents[1] / "scripts" / "mobius_control_mcp.py"
  spec = importlib.util.spec_from_file_location("mobius_control_mcp_screenshot", path)
  module = importlib.util.module_from_spec(spec)
  spec.loader.exec_module(module)
  return module


def test_screenshot_tool_gives_the_helper_its_budget_below_the_tool_timeout(monkeypatch):
  control = _control_module()
  seen = {}

  def fake_run(command, **kwargs):
    seen.update(kwargs)
    return subprocess.CompletedProcess(command, 1, "", "capture failed")

  monkeypatch.setattr(control.subprocess, "run", fake_run)
  with pytest.raises(RuntimeError):
    control._call_screenshot({"route": "/settings"})

  budget = int(seen["env"]["MOBIUS_SCREENSHOT_BUDGET_SECONDS"])
  assert budget == control.SCREENSHOT_CAPTURE_BUDGET_SECONDS
  assert 0 < budget < seen["timeout"] == control.SCREENSHOT_TIMEOUT_SECONDS


def test_capture_at_four_seconds_per_command_finishes_within_the_tool_budget(tmp_path: Path):
  """A busy machine slows every browser command, not just one.

  A fixed 90 s capture deadline once failed captures at ~3 s per command that
  had succeeded in ~100 s before it, well inside the screenshot tool's own
  limit. The helper's budget now comes from the tool, and an app capture makes
  few enough commands to finish at 4 s each.

  Every command is slowed here too, but by an eighth of that, so the check
  takes seconds rather than two minutes. Its retry loops are bounded by count,
  so a capture at 4 s per command takes this run's time plus the difference for
  each command it made. Each command also runs under its own `timeout` limit,
  which a faster run never reaches, so the limits it was given are recorded
  and each must outlast a 4 s command. The capture deadline is read back
  through the one recovery, which hands it on unchanged.
  """
  control = _control_module()
  budget = control.SCREENSHOT_CAPTURE_BUDGET_SECONDS
  delay, busy = 0.5, 4
  command_limits = tmp_path / "command-limits.log"
  recording_timeout = tmp_path / "timeout"
  recording_timeout.write_text(
    "#!/bin/sh\n"
    "# Called as: timeout --kill-after=2s <limit>s agent-browser <command> ...\n"
    f"printf '%s %s\\n' \"$4\" \"${{2%s}}\" >> '{command_limits}'\n"
    f"exec '{shutil.which('timeout')}' \"$@\"\n",
    encoding="utf-8",
  )
  recording_timeout.chmod(0o755)
  started = time.monotonic()
  result, output, marker, browser_log = _run_helper(
    tmp_path, auth_ok=True, route="/app/42", record_resets=True,
    subprocess_timeout=control.SCREENSHOT_TIMEOUT_SECONDS,
    extra_env={"FAKE_COMMAND_DELAY": str(delay), "MOBIUS_SCREENSHOT_BUDGET_SECONDS": str(budget)},
  )
  elapsed = time.monotonic() - started
  commands = len(browser_log.read_text().splitlines())

  assert result.returncode == 0, result.stderr
  assert "timed out" not in result.stderr and "budget" not in result.stderr
  assert not (tmp_path / "browser-profile.resets").exists()
  assert output.exists() and marker.exists()
  assert elapsed + commands * (busy - delay) < budget
  # The helper's own pauses are stubbed here; real ones add a few seconds.
  assert commands <= 29
  limits = [line.split() for line in command_limits.read_text().splitlines()]
  assert len(limits) == commands
  assert [(command, limit) for command, limit in limits if float(limit) <= busy] == []

  recovered = tmp_path / "recovered"
  recovered.mkdir()
  begun = int(time.time())
  result, _, _, _ = _run_helper(
    recovered, auth_ok=True, timeout_eval_mode="once", record_resets=True,
    extra_env={"MOBIUS_SCREENSHOT_BUDGET_SECONDS": str(budget)},
  )
  assert result.returncode == 0, result.stderr
  deadlines = {value for value in (recovered / "deadline.log").read_text().splitlines() if value}
  assert len(deadlines) == 1
  assert begun + budget <= int(deadlines.pop()) <= int(time.time()) + budget


def test_tool_budget_covers_a_full_capture_on_a_loaded_small_server():
  """~5 s per command on a loaded 1 GB server times up to 29 commands, with
  room for the helper's pauses, must fit the budget the tool hands over."""
  control = _control_module()
  assert control.SCREENSHOT_CAPTURE_BUDGET_SECONDS >= 29 * 5 * 1.25
  assert control.SCREENSHOT_CAPTURE_BUDGET_SECONDS < control.SCREENSHOT_TIMEOUT_SECONDS


def test_recovery_attempt_inherits_the_original_capture_deadline(tmp_path: Path):
  # One poisoned eval triggers the single reset. The re-exec must keep the
  # first attempt's deadline, or a capture could outlive the tool's limit; a
  # stale inherited deadline is ignored by a fresh capture.
  started = int(time.time())
  result, _, _, _ = _run_helper(
    tmp_path, auth_ok=True, timeout_eval_mode="once", record_resets=True,
    extra_env={
      "MOBIUS_SCREENSHOT_DEADLINE": "1", "MOBIUS_SCREENSHOT_BUDGET_SECONDS": "90",
    },
  )

  assert result.returncode == 0, result.stderr
  assert (tmp_path / "browser-profile.resets").read_text().count("\n") == 1
  seen = (tmp_path / "deadline.log").read_text().splitlines()
  recovered = {value for value in seen if value != "1"}
  assert len(recovered) == 1
  assert started + 90 <= int(recovered.pop()) <= int(time.time()) + 90


def test_desktop_then_phone_capture_resets_pointer_capabilities(tmp_path: Path):
  desktop, _, _, _ = _run_helper(
    tmp_path, auth_ok=True, viewport_width=1200, record_resets=True,
    extra_env={"AGENT_BROWSER_EXECUTABLE_PATH": "/bin/true"},
  )
  assert desktop.returncode == 0, desktop.stderr
  assert (tmp_path / "browser-profile.pointer").read_text().strip() == "true"
  phone, _, _, _ = _run_helper(tmp_path, auth_ok=True, record_resets=True)
  assert phone.returncode == 0, phone.stderr
  assert (tmp_path / "browser-profile.pointer").read_text().strip() == "false"
  assert (tmp_path / "browser-profile.resets").read_text().count("\n") == 1


def test_current_page_capture_of_a_blank_page_fails_fast_instead_of_waiting_for_paint(
  tmp_path: Path,
):
  # about:blank never records a first paint; the capture must say there is
  # nothing prepared rather than spend its whole budget on the paint gate.
  result, output, marker, browser_log = _run_helper(
    tmp_path, auth_ok=True, current_page=True,
    extra_env={"FAKE_CURRENT_HREF": "about:blank"},
  )
  assert result.returncode != 0
  assert "no prepared page (about:blank)" in result.stderr
  assert not output.exists()
  commands = browser_log.read_text(encoding="utf-8").splitlines()
  assert not any(command.startswith("wait ") for command in commands)


def test_current_page_pointer_mismatch_preserves_open_session(tmp_path: Path):
  desktop, _, _, _ = _run_helper(
    tmp_path, auth_ok=True, viewport_width=1200, record_resets=True,
    extra_env={"AGENT_BROWSER_EXECUTABLE_PATH": "/bin/true"},
  )
  assert desktop.returncode == 0, desktop.stderr
  phone, _, _, _ = _run_helper(
    tmp_path, auth_ok=True, current_page=True, record_resets=True,
  )
  assert phone.returncode != 0
  assert "pointer capabilities for a different viewport" in phone.stderr
  assert (tmp_path / "browser-profile.pointer").read_text().strip() == "true"
  assert not (tmp_path / "browser-profile.resets").exists()


def test_hidden_target_page_relaunches_once_instead_of_waiting_for_paint(
  tmp_path: Path,
):
  # A hidden page (background tab or minimized window) never paints, so the
  # paint gate, animation frames and the screenshot would all wait out their
  # step ceilings. A normal capture owns its page: relaunch once, then capture.
  hidden = tmp_path / "browser-profile.hidden"
  hidden.touch()
  result, output, marker, browser_log = _run_helper(
    tmp_path, auth_ok=True, record_resets=True,
    extra_env={"FAKE_HIDDEN_PAGE": str(hidden)},
  )
  assert result.returncode == 0, result.stderr
  assert "target page is hidden" in result.stderr
  assert output.exists() and marker.exists()
  assert (tmp_path / "browser-profile.resets").read_text().count("\n") == 1
  commands = browser_log.read_text(encoding="utf-8").splitlines()
  paint_gate = next(c for c in commands if "first-contentful-paint" in c)
  assert "document.visibilityState === 'hidden' ||" in paint_gate


def test_page_that_stays_hidden_fails_after_one_relaunch(tmp_path: Path):
  stays_hidden = tmp_path / "always-hidden"
  stays_hidden.touch()
  result, output, marker, _ = _run_helper(
    tmp_path, auth_ok=True, record_resets=True,
    extra_env={"FAKE_HIDDEN_PAGE": str(stays_hidden)},
  )
  assert result.returncode != 0
  assert "stayed hidden after one browser-session restart" in result.stderr
  assert (tmp_path / "browser-profile.resets").read_text().count("\n") == 1
  assert not output.exists() and not marker.exists()


def test_current_page_hidden_fails_fast_and_keeps_the_prepared_page(tmp_path: Path):
  hidden = tmp_path / "browser-profile.hidden"
  hidden.touch()
  result, output, marker, browser_log = _run_helper(
    tmp_path, auth_ok=True, current_page=True, record_resets=True,
    extra_env={"FAKE_HIDDEN_PAGE": str(hidden)},
  )
  assert result.returncode != 0
  assert "prepared page is hidden" in result.stderr
  assert "agent-browser tab" in result.stderr
  assert not (tmp_path / "browser-profile.resets").exists()
  assert not output.exists() and not marker.exists()
  commands = browser_log.read_text(encoding="utf-8").splitlines()
  assert not any(command.startswith(("open ", "screenshot ")) for command in commands)


def test_width_override_names_the_launch_identity_the_caller_must_reuse(tmp_path: Path):
  # The helper's executable switch never reaches its caller's shell, so a
  # width override that crosses 1024 px must name the value raw commands need.
  crossed, _, _, _ = _run_helper(
    tmp_path, auth_ok=True, viewport_width=1200, record_resets=True,
    extra_env={"AGENT_BROWSER_EXECUTABLE_PATH": "/bin/true"},
  )
  assert crossed.returncode == 0, crossed.stderr
  assert "AGENT_BROWSER_EXECUTABLE_PATH=" in crossed.stderr
  assert "chrome-desktop-pointer.sh" in crossed.stderr
  (tmp_path / "same").mkdir()
  same, _, _, _ = _run_helper(tmp_path / "same", auth_ok=True)
  assert same.returncode == 0, same.stderr
  assert "AGENT_BROWSER_EXECUTABLE_PATH=" not in same.stderr
  # Crossing down from a desktop turn swaps the wrapper for the real browser.
  down_root = tmp_path / "down"
  down_root.mkdir()
  wrapper = down_root / "fixture" / "backend" / "scripts" / "chrome-desktop-pointer.sh"
  down, _, _, _ = _run_helper(
    down_root, auth_ok=True, viewport_width=390, record_resets=True,
    extra_env={
      "AGENT_BROWSER_EXECUTABLE_PATH": str(wrapper),
      "MOBIUS_SCREENSHOT_REAL_BROWSER": "/opt/real-browser",
    },
  )
  assert down.returncode == 0, down.stderr
  assert "AGENT_BROWSER_EXECUTABLE_PATH=/opt/real-browser" in down.stderr
