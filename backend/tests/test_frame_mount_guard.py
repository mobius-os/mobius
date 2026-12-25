"""The frame's post-mount error guard must not be dead code.

handleFrameError in app-frame.html suppresses the error panel when
`window.__frameMounted` is truthy, so a transient unhandled rejection in a
RUNNING mini-app (e.g. an offline fetch failing at game-over) doesn't blank
a working UI. The guard shipped once with NOTHING ever setting the flag —
read-but-never-assigned made it dead code and every post-mount error still
destroyed the app. The flag is written by a commit-time ref callback:
createRoot().render() only SCHEDULES the first render, so a synchronous
assignment after it would also swallow errors thrown during the initial render
(which must still show the panel). A ref runs during commit — after the DOM is
attached, before layout effects, and never on a render that throws — so the
flag means "committed, visible DOM".
"""

from pathlib import Path

import pytest

from app.config import get_settings
from tests.frame_entrypoint_probe import run_frame_entrypoint


def _find_app_frame() -> Path | None:
  """Resolve app-frame.html the same way the frame route does, plus the
  repo-relative path so the local (non-Docker) test run finds it too."""
  candidates = [
    Path(get_settings().data_dir) / "shell" / "public" / "app-frame.html",
    Path(__file__).resolve().parents[2] / "frontend" / "public" / "app-frame.html",
    Path("/app/app-frame.html"),
    Path("/app/static/app-frame.html"),
  ]
  return next((p for p in candidates if p.exists()), None)


def _frame_html() -> str:
  frame = _find_app_frame()
  if frame is None:
    pytest.skip("app-frame.html not resolvable in this environment")
  return frame.read_text()


def test_owned_fonts_settle_before_commit_without_moving_the_commit_signal():
  html = _frame_html()
  mount_signal = html[
    html.index("function MountSignal"):
    html.index("// Immersive safe-area passthrough")
  ]
  assert "__mobiusFontReadiness" not in mount_signal
  assert "async function settleOwnedFontsBeforeMount" in html
  load_module = html[
    html.index("async function loadModule"):
    html.index("window.addEventListener('message', (e) =>", html.index("async function loadModule"))
  ]
  assert load_module.index("await settleOwnedFontsBeforeMount()") < load_module.index(
    "mountedRoot = createRoot"
  )
  assert "msg.type === 'moebius:frame-font-check'" in html
  assert "type: 'moebius:frame-font-check-result'" in html


def test_real_loader_mounts_signal_only_when_rendered_tree_commits():
  observed = run_frame_entrypoint(_frame_html())
  scheduled = observed["beforeCommit"]
  assert scheduled["imports"] == [0]
  assert scheduled["renderCount"] == 1
  assert scheduled["appRenderCount"] == 0
  assert not scheduled["mounted"]
  assert scheduled["messages"] == []
  assert not scheduled["panel"]
  assert not scheduled["configPresent"]

  committed = observed["afterCommit"]
  assert committed["appRenderCount"] == 1
  assert committed["mounted"]
  assert committed["messages"] == ["moebius:frame-mounted"]
  assert committed["origins"] == ["https://frame.test"]
  assert not committed["panel"]
  assert not committed["rootHidden"]
  assert observed["afterReattach"]["messages"] == ["moebius:frame-mounted"]
  assert observed["afterReattach"]["mounted"]


def test_initial_render_failure_never_commits_the_rendered_mount_signal():
  observed = run_frame_entrypoint(_frame_html(), renderThrows=True)
  assert not observed["beforeCommit"]["mounted"]
  assert observed["beforeCommit"]["messages"] == []
  failed = observed["final"]
  assert failed["appRenderCount"] == 1
  assert not failed["mounted"]
  assert failed["messages"] == ["moebius:frame-error"]
  assert failed["panel"] and failed["rootHidden"]
  assert failed["title"] == "Runtime error"
  assert "initial app render failed" in failed["detail"]


@pytest.mark.parametrize("commit", [False, True], ids=["scheduled-only", "committed"])
def test_global_error_surface_follows_actual_commit_not_render_scheduling(commit):
  observed = run_frame_entrypoint(
    _frame_html(), commit=commit, globalError="offline save failed",
  )
  final = observed["final"]
  assert final["mounted"] is commit
  assert final["panel"] is not commit
  assert final["rootHidden"] is not commit
  if commit:
    assert final["messages"] == ["moebius:frame-mounted"]
    assert any("post-mount Unhandled error" in log for log in observed["logs"])
  else:
    assert final["messages"] == ["moebius:frame-error"]
    assert final["title"] == "Unhandled error"
    assert final["detail"] == "offline save failed"
