"""Warm frontend watcher publication behavior."""

import asyncio
import fcntl
import os
import shutil
import threading
import time
from pathlib import Path

import pytest

import app.frontend_watcher as fw

def _write_build(root, marker):
  (root / "assets").mkdir(parents=True, exist_ok=True)
  (root / "index.html").write_text(f"<title>{marker}</title>", encoding="utf-8")
  (root / "sw.js").write_text("// service worker", encoding="utf-8")
  (root / "manifest.webmanifest").write_text("{}", encoding="utf-8")
  (root / "assets" / f"index-{marker}.js").write_text(
    f"// {marker}", encoding="utf-8",
  )


class _FakeViteProcess:
  def __init__(self, complete):
    self.pid = 12345
    self.returncode = 0
    self._complete = complete

  def communicate(self, timeout=None):
    self._complete()
    return "vite build complete", None

  def poll(self):
    return self.returncode


@pytest.fixture
def fw_dirs(tmp_path, monkeypatch):
  frontend = tmp_path / "frontend"
  frontend.mkdir()
  dirs = {
    "frontend": frontend,
    "dist": frontend / "dist",
    "staging": frontend / ".dist-staging",
    "rebuild": frontend / ".dist-rebuild",
    "next": frontend / ".dist-next",
    "old": frontend / ".dist-old",
    "attic": frontend / ".assets-attic",
    "cache": frontend / ".vite-cache",
    "tmp": frontend / ".vite-tmp",
    "rebuild_cache": frontend / ".vite-cache-rebuild",
    "rebuild_tmp": frontend / ".vite-tmp-rebuild",
  }
  monkeypatch.setattr(fw, "_FRONTEND_DIR", frontend)
  monkeypatch.setattr(fw, "_DIST_DIR", dirs["dist"])
  monkeypatch.setattr(fw, "_STAGING_DIST_DIR", dirs["staging"])
  monkeypatch.setattr(fw, "_REBUILD_DIST_DIR", dirs["rebuild"])
  monkeypatch.setattr(fw, "_NEXT_DIST_DIR", dirs["next"])
  monkeypatch.setattr(fw, "_OLD_DIST_DIR", dirs["old"])
  monkeypatch.setattr(fw, "_ATTIC_DIR", dirs["attic"])
  monkeypatch.setattr(fw, "_CACHE_DIR", dirs["cache"])
  monkeypatch.setattr(fw, "_TMP_DIR", dirs["tmp"])
  monkeypatch.setattr(fw, "_REBUILD_CACHE_DIR", dirs["rebuild_cache"])
  monkeypatch.setattr(fw, "_REBUILD_TMP_DIR", dirs["rebuild_tmp"])
  monkeypatch.setattr(
    fw,
    "_BUILT_GLOBAL_CHECK",
    Path(__file__).resolve().parents[2]
    / "frontend" / "scripts" / "check-built-globals.mjs",
  )
  # Keep build comparisons hermetic when the test happens to run in an image
  # that has the production vendor tree mounted at /app/static/vendor.
  monkeypatch.setattr(fw, "_copy_vendor", lambda _dest: None)
  yield dirs
  shutil.rmtree(frontend, ignore_errors=True)


def test_publish_rejects_broken_staging_without_touching_dist(fw_dirs):
  dist, staging, nxt, old = (
    fw_dirs["dist"], fw_dirs["staging"], fw_dirs["next"], fw_dirs["old"]
  )
  _write_build(dist, "old")
  (staging / "assets").mkdir(parents=True)
  (staging / "index.html").write_text("<title>broken</title>",
                                      encoding="utf-8")
  (staging / "manifest.webmanifest").write_text("{}", encoding="utf-8")
  (staging / "assets" / "index-broken.js").write_text(
    "// broken", encoding="utf-8",
  )

  with pytest.raises(RuntimeError, match="sw.js"):
    fw._publish_built_dir(staging, "broken staging")

  assert (dist / "assets" / "index-old.js").is_file()
  assert not (dist / "assets" / "index-broken.js").exists()
  assert not nxt.exists()
  assert not old.exists()


def test_publish_rejects_undeclared_built_identifier_without_touching_dist(
  fw_dirs,
):
  """Vite accepts free identifiers; the publisher must not serve them."""
  dist, staging, nxt, old = (
    fw_dirs["dist"], fw_dirs["staging"], fw_dirs["next"], fw_dirs["old"]
  )
  _write_build(dist, "old")
  _write_build(staging, "broken-global")
  (staging / "assets" / "index-broken-global.js").write_text(
    "export function cleanup() { clearTimeout(ioBounceTimer) }",
    encoding="utf-8",
  )

  with pytest.raises(
    fw._BuiltGlobalValidationError,
    match=r"ioBounceTimer.*index-broken-global\.js",
  ):
    fw._publish_built_dir(staging, "undeclared global")

  assert (dist / "assets" / "index-old.js").is_file()
  assert not (dist / "assets" / "index-broken-global.js").exists()
  assert not nxt.exists()
  assert not old.exists()


def test_publish_rejects_undeclared_identifier_in_root_runtime(fw_dirs):
  staging = fw_dirs["staging"]
  _write_build(staging, "broken-root-global")
  (staging / "mobius-runtime.js").write_text(
    "export function cleanup() { clearTimeout(rootBounceTimer) }",
    encoding="utf-8",
  )

  with pytest.raises(
    fw._BuiltGlobalValidationError,
    match=r"rootBounceTimer.*mobius-runtime\.js",
  ):
    fw._publish_built_dir(staging, "undeclared root global")

  assert not fw_dirs["next"].exists()
  assert not fw_dirs["dist"].exists()


def test_publish_accepts_declared_and_browser_globals(fw_dirs):
  staging = fw_dirs["staging"]
  _write_build(staging, "valid-globals")
  (staging / "assets" / "index-valid-globals.js").write_text(
    "const pixels = new ImageData(new Uint8ClampedArray(4), 1, 1);"
    " const timer = setTimeout(() => window.fetch(new URL('/ok', location)), 1);"
    " export function cleanup() { clearTimeout(timer) }",
    encoding="utf-8",
  )

  assert fw._publish_built_dir(staging, "valid globals") is True
  assert (fw_dirs["dist"] / "assets" / "index-valid-globals.js").is_file()


@pytest.mark.asyncio
async def test_settle_coalesces_many_staged_builds(monkeypatch):
  calls = []
  events = []
  monkeypatch.setattr(fw, "_DEBOUNCE_SECS", 0.02)
  monkeypatch.setattr(
    fw, "_publish_built_dir",
    lambda source, reason: calls.append((source, reason)) or True,
  )
  monkeypatch.setattr(fw, "_publish_system_event", lambda event: events.append(
    event,
  ))
  handler = fw._FrontendHandler(asyncio.get_running_loop(),
                                start_threads=False)
  try:
    for i in range(10):
      with handler._state_lock:
        handler._staging_dirty = True
      await handler._reschedule_publish(f"build-{i}")
      await asyncio.sleep(0.001)
    for _ in range(20):
      if calls:
        break
      await asyncio.sleep(0.01)
  finally:
    handler.close()

  assert len(calls) == 1
  assert calls[0][0] == fw._STAGING_DIST_DIR
  assert calls[0][1] == "settle:build-9"
  assert events == [{"type": "shell_rebuilt"}]


@pytest.mark.asyncio
async def test_apply_now_forces_immediate_publish(monkeypatch):
  calls = []
  events = []
  monkeypatch.setattr(fw, "_DEBOUNCE_SECS", 60.0)
  monkeypatch.setattr(
    fw, "_publish_built_dir",
    lambda source, reason: calls.append((source, reason)) or True,
  )
  monkeypatch.setattr(fw, "_publish_system_event", lambda event: events.append(
    event,
  ))
  handler = fw._FrontendHandler(asyncio.get_running_loop(),
                                start_threads=False)
  try:
    with handler._state_lock:
      handler._staging_dirty = True
    await handler._reschedule_publish("settled later")

    assert handler.publish_now("shell_apply_now") is True
    await asyncio.sleep(0)
  finally:
    handler.close()

  assert calls == [(fw._STAGING_DIST_DIR, "shell_apply_now")]
  assert events == [{"type": "shell_rebuilt"}]


def test_notify_shell_apply_now_calls_publish_hook(client, auth, monkeypatch):
  calls = []
  monkeypatch.setattr(
    fw,
    "publish_now",
    lambda reason="shell_apply_now": calls.append(reason) or True,
  )

  response = client.post(
    "/api/notify",
    headers=auth,
    json={"type": "shell_apply_now"},
  )

  assert response.status_code == 204, response.text
  assert calls == ["shell_apply_now"]


def test_identical_publish_is_skipped_without_event_or_attic(
  fw_dirs, monkeypatch,
):
  """vite --watch rebuilds staging on every (re)start with fresh mtimes even
  when the output is byte-identical to the served dist. Publishing that would
  reload every idle client per container restart and burn an attic slot per
  boot (repeated no-op restarts would consume the bounded stale-tab window)."""
  events = []
  monkeypatch.setattr(fw, "_publish_system_event", events.append)
  dist, staging, attic = fw_dirs["dist"], fw_dirs["staging"], fw_dirs["attic"]
  _write_build(dist, "same")
  _write_build(staging, "same")

  assert fw._publish_built_dir(staging, "boot rebuild") is False

  assert (dist / "assets" / "index-same.js").is_file()
  assert not fw_dirs["next"].exists()
  assert not (attic.exists() and list(attic.glob("gen-*")))
  assert events == []


@pytest.mark.parametrize("served", ["old", "new"])
def test_published_build_output_is_not_left_on_disk(fw_dirs, served):
  """Whether it was swapped in or matched what is served already."""
  _write_build(fw_dirs["dist"], served)
  _write_build(fw_dirs["staging"], "new")

  fw._publish_built_dir(fw_dirs["staging"], "test")

  assert (fw_dirs["dist"] / "assets" / "index-new.js").is_file()
  assert not fw_dirs["staging"].exists()


def test_output_of_a_newer_build_survives_the_publish_before_it(
  fw_dirs, monkeypatch,
):
  _write_build(fw_dirs["dist"], "old")
  _write_build(fw_dirs["staging"], "first")
  swap = fw._replace_dist

  def newer_build_starts_during_swap():
    swap()
    _write_build(fw_dirs["staging"], "second")

  monkeypatch.setattr(fw, "_replace_dist", newer_build_starts_during_swap)
  fw._publish_built_dir(fw_dirs["staging"], "test")

  assert (fw_dirs["staging"] / "assets" / "index-second.js").is_file()


def test_rejected_build_output_stays_for_the_retry(fw_dirs, monkeypatch):
  _write_build(fw_dirs["staging"], "new")

  def reject(_built):
    raise fw._BuiltGlobalValidationError("simulated")

  monkeypatch.setattr(fw, "_validate_built_globals", reject)
  with pytest.raises(fw._BuiltGlobalValidationError):
    fw._publish_built_dir(fw_dirs["staging"], "test")

  assert (fw_dirs["staging"] / "assets" / "index-new.js").is_file()


def test_identical_publish_skips_the_expensive_global_scan(fw_dirs, monkeypatch):
  _write_build(fw_dirs["dist"], "same")
  _write_build(fw_dirs["staging"], "same")
  monkeypatch.setattr(
    fw,
    "_validate_built_globals",
    lambda _built: pytest.fail("identical output should not be reparsed"),
  )

  assert fw._publish_built_dir(fw_dirs["staging"], "no-op rebuild") is False


def test_publish_failure_restores_dirty_flag(monkeypatch):
  """A transient publish failure must not strand the edit: the dirty flag is
  restored so the next publish_now (shell_apply_now) can retry — without this
  the flag stayed cleared, the poll loop never re-marked it (signature already
  matched), and the last edit was unpublishable until an unrelated change."""
  events = []
  monkeypatch.setattr(fw, "_publish_system_event", events.append)

  def boom(source, reason):
    raise RuntimeError("transient publish failure")

  monkeypatch.setattr(fw, "_publish_built_dir", boom)
  loop = asyncio.new_event_loop()
  try:
    handler = fw._FrontendHandler(loop, start_threads=False)
    with handler._state_lock:
      handler._staging_dirty = True

    assert handler._publish_dirty_sync("settle:edit") is False
    assert handler._staging_dirty is True
    assert events == [
      {"type": "shell_rebuild_failed", "error": "transient publish failure"},
    ]

    monkeypatch.setattr(
      fw, "_publish_built_dir", lambda source, reason: True,
    )
    assert handler._publish_dirty_sync("shell_apply_now") is True
    assert handler._staging_dirty is False
  finally:
    loop.close()


def test_incomplete_watched_build_retries_before_warning(monkeypatch, caplog):
  """A slow Vite build must not look broken during a quiet transform gap."""
  events = []
  retries = []
  monkeypatch.setattr(fw, "_publish_system_event", events.append)
  monkeypatch.setattr(fw, "_INCOMPLETE_GRACE_SECS", 60.0)

  def incomplete(source, reason):
    raise fw._IncompleteBuild("index.html and sw.js are not ready")

  monkeypatch.setattr(fw, "_publish_built_dir", incomplete)
  loop = asyncio.new_event_loop()
  try:
    handler = fw._FrontendHandler(loop, start_threads=False)
    handler._schedule_publish_from_thread = retries.append
    with handler._state_lock:
      handler._staging_dirty = True

    assert handler._publish_dirty_sync("settle:initial build") is False
    assert handler._staging_dirty is True
    assert events == []
    assert retries == ["incomplete staging"]

    # A genuinely stuck generation eventually warns once, while retaining the
    # dirty flag so a later completed Vite output can still publish.
    monkeypatch.setattr(fw, "_INCOMPLETE_GRACE_SECS", 0.0)
    assert handler._publish_dirty_sync("settle:retry") is False
    assert events == [{
      "type": "shell_rebuild_failed",
      "error": "index.html and sw.js are not ready",
    }]
    assert "frontend staging remained incomplete" in caplog.text
    assert "index.html and sw.js are not ready" in caplog.text
    assert handler._publish_dirty_sync("settle:retry again") is False
    assert len(events) == 1

    monkeypatch.setattr(fw, "_publish_built_dir", lambda source, reason: True)
    assert handler._publish_dirty_sync("settle:complete") is True
    assert handler._incomplete_since is None
    assert handler._incomplete_notified is False
  finally:
    loop.close()


def test_vite_demand_build_is_bounded_and_one_shot(fw_dirs, monkeypatch):
  monkeypatch.delenv("NODE_OPTIONS", raising=False)
  env = fw._vite_env()
  cmd = fw._vite_build_cmd(fw_dirs["staging"])

  assert env["MOBIUS_VITE_CACHE"] == str(fw_dirs["cache"])
  assert env["TMPDIR"] == str(fw_dirs["tmp"])
  assert "--max-old-space-size=384" in env["NODE_OPTIONS"]
  assert cmd[0] == str(fw_dirs["frontend"] / "node_modules" / ".bin" / "vite")
  assert "--watch" not in cmd
  assert ".dist-staging" in cmd


def test_source_filter_and_scandir_exclude_generated_trees(fw_dirs):
  frontend = fw_dirs["frontend"]
  (frontend / "src").mkdir()
  (frontend / "public").mkdir()
  (frontend / "node_modules").mkdir()
  (frontend / "dist").mkdir()
  (frontend / "vite.config.js").write_text("", encoding="utf-8")

  root_names = {
    entry.name for entry in fw._source_tree_scandir(frontend, str(frontend))
  }

  assert root_names == {"public", "src", "vite.config.js"}
  assert fw._is_frontend_source_path(frontend / "src" / "Shell.jsx")
  assert fw._is_frontend_source_path(frontend / "public" / "icon.svg")
  assert fw._is_frontend_source_path(frontend / "vite.config.js")
  assert not fw._is_frontend_source_path(frontend / "dist" / "index.js")
  assert not fw._is_frontend_source_path(frontend / "node_modules" / "x.js")


def test_baked_vendor_fills_gaps_without_erasing_source_assets(
  tmp_path, monkeypatch,
):
  baked = tmp_path / "baked-vendor"
  built = tmp_path / "built"
  (baked / "fonts").mkdir(parents=True)
  (baked / "katex").mkdir()
  (baked / "fonts" / "mobius-fonts.css").write_text(
    "old baked declarations", encoding="utf-8",
  )
  (baked / "katex" / "katex.min.css").write_text(
    "generated dependency", encoding="utf-8",
  )
  (built / "vendor" / "fonts").mkdir(parents=True)
  (built / "vendor" / "fonts" / "mobius-fonts.css").write_text(
    "current source declarations", encoding="utf-8",
  )
  monkeypatch.setattr(fw, "_BAKED_VENDOR_DIR", baked)

  fw._copy_vendor(built)

  assert (built / "vendor" / "fonts" / "mobius-fonts.css").read_text() == (
    "current source declarations"
  )
  assert (built / "vendor" / "katex" / "katex.min.css").read_text() == (
    "generated dependency"
  )


def test_baked_vendor_alias_symlinks_stay_links_to_their_versioned_folder(
  tmp_path, monkeypatch,
):
  baked = tmp_path / "baked-vendor"
  built = tmp_path / "built"
  (baked / "katex@1.2.3" / "fonts").mkdir(parents=True)
  (baked / "katex@1.2.3" / "katex.min.css").write_text("css", encoding="utf-8")
  (baked / "katex@1.2.3" / "fonts" / "a.woff2").write_text(
    "font", encoding="utf-8",
  )
  (baked / "katex").symlink_to("katex@1.2.3")
  (built / "vendor").mkdir(parents=True)
  monkeypatch.setattr(fw, "_BAKED_VENDOR_DIR", baked)

  fw._copy_vendor(built)

  alias = built / "vendor" / "katex"
  assert alias.is_symlink()
  assert os.readlink(alias) == "katex@1.2.3"
  assert (alias / "katex.min.css").read_text() == "css"
  assert (alias / "fonts" / "a.woff2").read_text() == "font"


def test_startup_build_skips_fresh_dist_but_recovers_newer_source(fw_dirs):
  src = fw_dirs["frontend"] / "src"
  src.mkdir()
  source_file = src / "main.jsx"
  source_file.write_text("export default 1\n", encoding="utf-8")
  _write_build(fw_dirs["dist"], "fresh")

  assert fw._startup_build_needed() is False
  signature, _ = fw._source_snapshot()
  assert fw._source_stamp_path().read_text(encoding="utf-8").strip() == signature

  dist_ns = (fw_dirs["dist"] / "index.html").stat().st_mtime_ns
  os.utime(source_file, ns=(dist_ns + 1, dist_ns + 1))
  assert fw._startup_build_needed() is True

  shutil.rmtree(fw_dirs["dist"])
  assert fw._startup_build_needed() is True


def test_edit_during_demand_build_requests_one_rerun(fw_dirs, monkeypatch):
  (fw_dirs["frontend"] / "src").mkdir()
  monkeypatch.setattr(fw, "_DEBOUNCE_SECS", 0.0)
  loop = asyncio.new_event_loop()
  handler = fw._FrontendHandler(loop, start_threads=False)
  calls = []

  def build(reason):
    calls.append(reason)
    if len(calls) == 1:
      handler._request_build(str(fw_dirs["frontend"] / "src" / "second.js"))
    else:
      handler._closed.set()
      handler._build_requested.set()

  monkeypatch.setattr(handler, "_run_demand_build", build)
  thread = threading.Thread(target=handler._build_loop)
  try:
    thread.start()
    handler._request_build(str(fw_dirs["frontend"] / "src" / "first.js"))
    thread.join(timeout=2)
  finally:
    handler._closed.set()
    handler._build_requested.set()
    thread.join(timeout=2)
    loop.close()

  assert calls == [
    str(fw_dirs["frontend"] / "src" / "first.js"),
    str(fw_dirs["frontend"] / "src" / "second.js"),
  ]


def test_explicit_rebuild_waits_for_the_shared_lease(
  fw_dirs, monkeypatch,
):
  monkeypatch.setattr(fw, "_ensure_node_modules", lambda: None)
  runs = []

  def run(*args, **kwargs):
    command = args[0]
    runs.append(command)
    _write_build(fw_dirs["rebuild"], "explicit")
    return fw.subprocess.CompletedProcess(
      command, 0, "vite build complete", None,
    )

  monkeypatch.setattr(fw.subprocess, "run", run)

  assert fw._run_vite_build_once(fw_dirs["rebuild"]) == "vite build complete"
  assert runs == [fw._vite_build_cmd(fw_dirs["rebuild"])]


def test_vite_environment_prunes_only_stale_node_compile_cache(
  fw_dirs, monkeypatch,
):
  cache_root = fw_dirs["tmp"] / "node-compile-cache"
  current = cache_root / "v22-current"
  stale = cache_root / "v21-stale"
  current.mkdir(parents=True)
  stale.mkdir()

  def current_cache(*_args, **_kwargs):
    return fw.subprocess.CompletedProcess(
      ["node"], 0, str(current), "",
    )

  monkeypatch.setattr(fw.subprocess, "run", current_cache)

  fw._vite_env(fw_dirs["cache"], fw_dirs["tmp"])

  assert current.is_dir()
  assert not stale.exists()


def test_conflict_markers_defer_vite_without_touching_generations(
  fw_dirs, monkeypatch, caplog,
):
  src = fw_dirs["frontend"] / "src"
  src.mkdir()
  conflicted = src / "SettingsView.jsx"
  conflicted.write_text(
    "<<<<<<< HEAD\nexport default 'ours'\n=======\n"
    "export default 'theirs'\n>>>>>>> incoming\n",
    encoding="utf-8",
  )
  _write_build(fw_dirs["dist"], "served")
  _write_build(fw_dirs["staging"], "unpublished")
  events = []
  marker_scans = 0
  scan_conflicts = fw._source_conflict_markers

  def counted_marker_scan():
    nonlocal marker_scans
    marker_scans += 1
    return scan_conflicts()

  monkeypatch.setattr(fw, "_publish_system_event", events.append)
  monkeypatch.setattr(fw, "_source_conflict_markers", counted_marker_scan)
  monkeypatch.setattr(
    fw, "_ensure_node_modules",
    lambda: pytest.fail("marker snapshot must be rejected before setup"),
  )
  monkeypatch.setattr(
    fw.subprocess, "Popen",
    lambda *args, **kwargs: pytest.fail("marker snapshot must not run Vite"),
  )
  monkeypatch.setattr(
    fw, "_publish_built_dir",
    lambda *args, **kwargs: pytest.fail("marker snapshot must not publish"),
  )
  loop = asyncio.new_event_loop()
  handler = fw._FrontendHandler(loop, start_threads=False)
  try:
    handler._run_demand_build(str(conflicted))
    handler._run_demand_build("conflict-marker preflight retry")

    assert handler._build_requested.is_set()
    assert handler._blocked_conflict_signature is not None
  finally:
    handler.close()
    loop.close()

  assert (fw_dirs["dist"] / "assets" / "index-served.js").is_file()
  assert (
    fw_dirs["staging"] / "assets" / "index-unpublished.js"
  ).is_file()
  assert events == []
  assert marker_scans == 1
  assert caplog.text.count("conflict markers remain in src/SettingsView.jsx") == 1


def test_conflict_marker_retry_builds_after_resolution_without_observer_event(
  fw_dirs, monkeypatch,
):
  src = fw_dirs["frontend"] / "src"
  src.mkdir()
  conflicted = src / "SetupWizard.jsx"
  conflicted.write_text(
    "<<<<<<< HEAD\nexport default 1\n=======\n"
    "export default 2\n>>>>>>> incoming\n",
    encoding="utf-8",
  )
  monkeypatch.setattr(fw, "_DEBOUNCE_SECS", 0.01)
  monkeypatch.setattr(fw, "_ensure_node_modules", lambda: None)
  vite_calls = []
  publish_calls = []
  events = []

  def popen(*args, **kwargs):
    vite_calls.append(args)
    return _FakeViteProcess(
      lambda: _write_build(fw_dirs["staging"], "resolved"),
    )

  monkeypatch.setattr(fw.subprocess, "Popen", popen)
  monkeypatch.setattr(
    fw, "_publish_built_dir",
    lambda source, reason: publish_calls.append((source, reason)) or True,
  )
  monkeypatch.setattr(fw, "_publish_system_event", events.append)
  loop = asyncio.new_event_loop()
  handler = fw._FrontendHandler(loop, start_threads=False)
  thread = threading.Thread(target=handler._build_loop)
  try:
    thread.start()
    handler._request_build(str(conflicted))
    deadline = time.monotonic() + 2
    while time.monotonic() < deadline:
      with handler._state_lock:
        if handler._blocked_conflict_signature is not None:
          break
      time.sleep(0.005)
    else:
      pytest.fail("conflict snapshot was not deferred")

    # No observer callback follows this edit. The deferred preflight itself
    # must retain a retry so conflict resolution cannot become sticky.
    conflicted.write_text("export default 2\n", encoding="utf-8")
    deadline = time.monotonic() + 2
    while time.monotonic() < deadline and not publish_calls:
      time.sleep(0.005)
  finally:
    handler.close()
    thread.join(timeout=2)
    loop.close()

  assert len(vite_calls) == 1
  assert len(publish_calls) == 1
  assert publish_calls[0][0] == fw_dirs["staging"]
  assert events == [{"type": "shell_rebuilt"}]


def test_source_edit_during_vite_discards_staging_and_requests_rerun(
  fw_dirs, monkeypatch,
):
  src = fw_dirs["frontend"] / "src"
  src.mkdir()
  source_file = src / "useStreamConnection.js"
  source_file.write_text("export default 1\n", encoding="utf-8")
  monkeypatch.setattr(fw, "_ensure_node_modules", lambda: None)
  vite_calls = 0
  publish_calls = []

  def popen(*args, **kwargs):
    nonlocal vite_calls
    vite_calls += 1

    def complete():
      _write_build(fw_dirs["staging"], f"build-{vite_calls}")
      if vite_calls == 1:
        source_file.write_text("export default 2222\n", encoding="utf-8")

    return _FakeViteProcess(complete)

  monkeypatch.setattr(fw.subprocess, "Popen", popen)
  monkeypatch.setattr(
    fw, "_publish_built_dir",
    lambda source, reason: publish_calls.append((source, reason)) or True,
  )
  monkeypatch.setattr(fw, "_publish_system_event", lambda event: None)
  loop = asyncio.new_event_loop()
  handler = fw._FrontendHandler(loop, start_threads=False)
  try:
    handler._run_demand_build(str(source_file))

    assert publish_calls == []
    assert not fw_dirs["staging"].exists()
    assert handler._build_requested.is_set()

    handler._run_demand_build("source changed during demand build")
  finally:
    handler.close()
    loop.close()

  assert vite_calls == 2
  assert len(publish_calls) == 1
  assert publish_calls[0][0] == fw_dirs["staging"]


def test_demand_build_lowers_vite_process_group_priority(
  fw_dirs, monkeypatch,
):
  src = fw_dirs["frontend"] / "src"
  src.mkdir()
  source_file = src / "Shell.jsx"
  source_file.write_text("export default 1\n", encoding="utf-8")
  monkeypatch.setattr(fw, "_ensure_node_modules", lambda: None)
  monkeypatch.setattr(
    fw.subprocess,
    "Popen",
    lambda *args, **kwargs: _FakeViteProcess(
      lambda: _write_build(fw_dirs["staging"], "priority"),
    ),
  )
  monkeypatch.setattr(fw, "_publish_built_dir", lambda *_args: True)
  monkeypatch.setattr(fw, "_publish_system_event", lambda _event: None)
  monkeypatch.setattr(
    fw,
    "isolated_process_group_id",
    lambda pid: pid,
  )
  priority_calls = []
  monkeypatch.setattr(
    fw,
    "lower_process_group_priority",
    lambda pgid, **kwargs: priority_calls.append((pgid, kwargs)) or True,
  )
  loop = asyncio.new_event_loop()
  handler = fw._FrontendHandler(loop, start_threads=False)
  try:
    handler._run_demand_build(str(source_file))
  finally:
    handler.close()
    loop.close()

  assert priority_calls == [(
    12345,
    {"logger": fw.log, "label": "Frontend build"},
  )]


def test_idle_observer_requests_build_for_source_edit(fw_dirs, monkeypatch):
  src = fw_dirs["frontend"] / "src"
  src.mkdir()
  monkeypatch.setattr(fw, "_DEBOUNCE_SECS", 0.01)
  calls = []
  called = threading.Event()

  def build(_handler, reason):
    calls.append(reason)
    called.set()

  monkeypatch.setattr(fw._FrontendHandler, "_run_demand_build", build)
  loop = asyncio.new_event_loop()
  handler = fw._FrontendHandler(loop)
  try:
    assert called.wait(timeout=2)
    called.clear()
    changed = src / "changed.js"
    changed.write_text("export default 1\n", encoding="utf-8")
    assert called.wait(timeout=3)
  finally:
    handler.close()
    loop.close()

  assert calls[0] == "startup"
  assert calls[-1] == str(changed)


def test_demand_watcher_has_a_cross_process_singleton_lease(fw_dirs):
  first = fw._acquire_watch_lock()
  try:
    with pytest.raises(RuntimeError, match="already active"):
      fw._acquire_watch_lock()
  finally:
    fcntl.flock(first, fcntl.LOCK_UN)
    first.close()

  # Releasing the owner (including process exit) makes the lease reusable.
  second = fw._acquire_watch_lock()
  fcntl.flock(second, fcntl.LOCK_UN)
  second.close()


@pytest.mark.asyncio
async def test_supervisor_retries_a_contended_watcher(monkeypatch):
  calls = 0

  class Handler:
    def close(self):
      pass

    def health(self):
      return {
        "running": True, "pid": 123, "rss_bytes": 1024,
        "staging_dirty": False, "lease_path": "/tmp/watch.lock",
      }

  def start(_loop):
    nonlocal calls
    calls += 1
    if calls == 1:
      raise RuntimeError("frontend warm watcher already active")
    return None, Handler()

  monkeypatch.setattr(fw, "start_watcher", start)
  monkeypatch.setattr(fw, "_WATCH_LEASE_RETRY_INITIAL", 0.01)
  supervisor = fw._FrontendSupervisor(asyncio.get_running_loop())
  try:
    await supervisor.start()
    for _ in range(50):
      if supervisor.health()["status"] == "running":
        break
      await asyncio.sleep(0.005)
    assert calls == 2
    assert supervisor.health()["status"] == "running"
    assert supervisor.health()["pid"] == 123
  finally:
    supervisor.close()


def test_vite_env_preserves_operator_resource_overrides(fw_dirs, monkeypatch):
  monkeypatch.setenv("CHOKIDAR_INTERVAL", "900")
  monkeypatch.setenv("NODE_OPTIONS", "--trace-warnings --max_old_space_size=768")

  env = fw._vite_env()

  assert env["CHOKIDAR_INTERVAL"] == "900"
  assert env["NODE_OPTIONS"] == "--trace-warnings --max_old_space_size=768"


def test_served_frontend_freshness_names_why_the_bundle_is_behind(
  fw_dirs, monkeypatch,
):
  src = fw_dirs["frontend"] / "src"
  src.mkdir()
  source_file = src / "main.jsx"
  source_file.write_text("export default 1\n", encoding="utf-8")
  monkeypatch.setattr(fw, "watcher_health", lambda: {
    "running": True, "building": False, "last_error": "vite exploded",
  })

  # No live build at all: the baked floor is serving.
  fresh = fw.served_frontend_freshness()
  assert fresh["stale"] is True
  assert fresh["reason"] == "incomplete_build"
  assert fresh["build_error"] == "vite exploded"

  # A complete dist newer than every source is fresh, and reading the fact
  # never seeds the build stamp (that stays the startup path's decision).
  _write_build(fw_dirs["dist"], "fresh")
  assert fw.served_frontend_freshness()["stale"] is False
  assert not fw._source_stamp_path().exists()

  # Source moved after the build (a checkout, a merge): stale until rebuilt.
  dist_ns = (fw_dirs["dist"] / "index.html").stat().st_mtime_ns
  os.utime(source_file, ns=(dist_ns + 1, dist_ns + 1))
  fresh = fw.served_frontend_freshness()
  assert fresh["stale"] is True
  assert fresh["reason"] == "source_newer"
  assert fresh["watcher_running"] is True

  # A demand build's exact stamp proves freshness even with odd mtimes.
  signature, _ = fw._source_snapshot()
  fw._write_source_stamp(signature)
  assert fw.served_frontend_freshness()["stale"] is False


def test_change_events_ignore_the_same_hidden_and_dependency_trees_the_scan_prunes(fw_dirs):
  frontend = fw_dirs["frontend"]
  assert not fw._is_frontend_source_path(frontend / "src" / ".Shell.jsx.swp")
  assert not fw._is_frontend_source_path(frontend / "src" / ".cache" / "x.js")
  assert not fw._is_frontend_source_path(
    frontend / "src" / "vendor" / "node_modules" / "x.js",
  )
  assert fw._is_frontend_source_path(frontend / "src" / "components" / "Shell.jsx")


class _RecordingHandler(fw.FileSystemEventHandler):
  def __init__(self):
    self.paths = []
    self.seen = threading.Event()

  def on_any_event(self, event):
    if not event.is_directory and event.event_type in ("created", "modified", "closed"):
      self.paths.append(event.src_path)
      self.seen.set()


def test_source_edit_is_seen_through_change_events_before_the_safety_scan(fw_dirs):
  """An edit rebuilds promptly without scanning every file every few seconds."""
  frontend = fw_dirs["frontend"]
  (frontend / "src").mkdir()
  (frontend / "public").mkdir()
  handler = _RecordingHandler()
  observers = fw._start_source_observers(handler)
  try:
    kinds = sorted(type(observer).__name__ for observer in observers)
    assert kinds == ["InotifyObserver", "PollingObserverVFS"]
    scan = next(o for o in observers if isinstance(o, fw.PollingObserverVFS))
    assert scan.timeout == fw._SAFETY_POLL_INTERVAL_SECS
    time.sleep(0.2)
    (frontend / "src" / "Shell.jsx").write_text("export {}", encoding="utf-8")
    assert handler.seen.wait(5), "change event did not arrive"
    assert str(frontend / "src" / "Shell.jsx") in handler.paths
  finally:
    fw._stop_observers(observers)


def test_scan_keeps_interactive_cadence_when_change_events_are_unavailable(
  fw_dirs, monkeypatch,
):
  (fw_dirs["frontend"] / "src").mkdir()

  class NoEvents:
    reaped = False

    def schedule(self, *_args, **_kwargs):
      return None

    def start(self):
      # inotify_init runs when the observer starts, so the limit surfaces here.
      raise OSError("inotify instance limit reached")

    def unschedule_all(self):
      type(self).reaped = True

  monkeypatch.setattr(fw, "Observer", NoEvents)
  observers = fw._start_source_observers(_RecordingHandler())
  try:
    assert [type(o).__name__ for o in observers] == ["PollingObserverVFS"]
    assert observers[0].timeout == fw._POLL_INTERVAL_SECS
    assert NoEvents.reaped, "a partially started change-event observer must be reaped"
  finally:
    fw._stop_observers(observers)


def _pathlib_source_snapshot(frontend: Path) -> tuple[list[Path], str, int]:
  """The source walk ``/api/version`` used before its single-scan rewrite,
  kept as the reference its file set, order and signature must match."""
  import hashlib

  paths = [
    frontend / name for name in sorted(fw._ROOT_SOURCE_FILES)
    if (frontend / name).is_file()
  ]
  for dirname in sorted(fw._SOURCE_DIRS):
    root = frontend / dirname
    if not root.is_dir():
      continue
    paths.extend(
      path for path in root.rglob("*")
      if path.is_file()
      and not any(part.startswith(".") or part == "node_modules"
                  for part in path.relative_to(root).parts)
    )
  paths = sorted(paths)
  digest = hashlib.sha256()
  newest_ns = 0
  for path in paths:
    stat = path.stat()
    newest_ns = max(newest_ns, stat.st_mtime_ns)
    rel = path.relative_to(frontend).as_posix()
    digest.update(f"{rel}\0{stat.st_size}\0{stat.st_mtime_ns}\n".encode())
  return paths, digest.hexdigest(), newest_ns


def test_source_walk_matches_the_pathlib_walk_its_signature_was_defined_by(
  fw_dirs, tmp_path,
):
  """A demand build's recorded signature must still match after the faster
  walk: same files, order and digest, through hidden and dependency folders,
  names that sort differently as strings than as paths, and symlinks."""
  frontend = fw_dirs["frontend"]
  outside = tmp_path / "outside"
  (outside / "deep").mkdir(parents=True)
  (outside / "deep" / "x.js").write_text("x")
  (outside / "target.js").write_text("t")
  files = {
    "package.json": "{}", "index.html": "<html>", "vite.config.js": "",
    "src/a/b.js": "1", "src/a-b/c.js": "2", "src/a.js": "3", "src/ab/d.js": "4",
    "src/.hidden/e.js": "5", "src/.dotfile": "6", "src/x/.env": "7",
    "src/node_modules/pkg/f.js": "8", "src/x/node_modules/g.js": "9",
    "public/icons/icon.svg": "<svg/>", "public/z.txt": "z",
  }
  for rel, body in files.items():
    path = frontend / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body)
  (frontend / "dist").mkdir(exist_ok=True)
  (frontend / "dist" / "ignored.js").write_text("not a source")
  os.symlink(outside, frontend / "src" / "linked-dir")
  os.symlink(outside / "target.js", frontend / "src" / "linked-file.js")
  os.symlink(outside / "missing.js", frontend / "src" / "broken.js")

  expected_paths, expected_signature, expected_newest = (
    _pathlib_source_snapshot(frontend)
  )

  assert fw._source_paths() == expected_paths
  assert fw._source_snapshot() == (expected_signature, expected_newest)
  assert frontend / "src" / "linked-file.js" in expected_paths
  assert frontend / "src" / "node_modules" / "pkg" / "f.js" not in expected_paths
