"""Generation serving: asset attic + request-time resolution + asset-404.

Design item 1 of docs/design/interactive-building-and-chat-robustness.md.
Three coupled guarantees:

- an unreloaded tab still fetches its OLD generation's content-hashed chunks
  from the attic after a dist swap (never 404s its module graph);
- a missing /assets file is a PLAIN 404, never the SPA HTML (a JS module served
  as text/html is MIME-rejected and poisons the cache-first service worker);
- the served build is resolved PER REQUEST, so a dist that appears or goes
  incomplete after boot is served (or floored to baked) with no restart.
"""

import asyncio
import shutil
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx
import pytest

import app.main as main
import app.frontend_watcher as fw
from app.frontend_assets import reset_frontend_dir_cache
from tests.shell_serving_helpers import assert_shell_served


def _reset_memo():
  """Force _resolve_static_dir to recompute (its ~1s memo would otherwise pin
  a stale choice across the deliberate dist mutations these tests make)."""
  reset_frontend_dir_cache()


def _write_build(root, marker):
  """Write a complete Vite-shaped build: index.html + a content-hashed chunk."""
  (root / "assets").mkdir(parents=True, exist_ok=True)
  (root / "index.html").write_text(
    f"<!doctype html><html><head><title>{marker}</title></head>"
    f"<body><div id=\"root\"></div></body></html>",
    encoding="utf-8",
  )
  (root / "sw.js").write_text("// service worker", encoding="utf-8")
  (root / "manifest.webmanifest").write_text("{}", encoding="utf-8")
  (root / "assets" / f"index-{marker}.js").write_text(
    f"export const gen = '{marker}';", encoding="utf-8",
  )


@pytest.fixture
def serving():
  """Start each test with no live dist and an empty attic under main's real
  (conftest-tmp) paths; tear everything down and reset the memo after."""
  live = main._live_dir
  attic = main._ATTIC_DIR
  shutil.rmtree(live, ignore_errors=True)
  shutil.rmtree(attic, ignore_errors=True)
  _reset_memo()
  created_baked = []
  try:
    yield {"live": live, "attic": attic, "baked": main._baked_dir,
           "created_baked": created_baked}
  finally:
    shutil.rmtree(live, ignore_errors=True)
    shutil.rmtree(attic, ignore_errors=True)
    for p in created_baked:
      try:
        p.unlink()
      except OSError:
        pass
    # Reset so later tests re-resolve to the baked floor rather than a memo
    # pointing at the dist we just deleted (which would 503 their GET /).
    _reset_memo()


# -- request-time asset resolution: dist -> attic -> 404 -----------------


def test_old_generation_asset_served_from_attic(client, serving):
  live, attic = serving["live"], serving["attic"]
  _write_build(live, "gen2")  # dist currently serves generation 2
  # generation 1 was atticked when gen2 was published (its chunk left dist).
  (attic / "gen-1" / "assets").mkdir(parents=True)
  (attic / "gen-1" / "assets" / "index-gen1.js").write_text(
    "export const gen = 'gen1';", encoding="utf-8",
  )
  _reset_memo()
  assert_shell_served(client)

  # current generation from dist
  cur = client.get("/assets/index-gen2.js")
  assert cur.status_code == 200
  assert "gen2" in cur.text
  assert "immutable" in cur.headers.get("cache-control", "")
  assert "javascript" in cur.headers.get("content-type", "")

  head = client.head("/assets/index-gen2.js")
  assert head.status_code == 200
  assert head.content == b""
  assert head.headers.get("cache-control") == cur.headers.get("cache-control")
  assert head.headers.get("content-type") == cur.headers.get("content-type")
  assert (
    head.headers.get("x-content-type-options")
    == cur.headers.get("x-content-type-options")
  )

  # old generation from the attic (dist no longer contains it)
  old = client.get("/assets/index-gen1.js")
  assert old.status_code == 200
  assert "gen1" in old.text
  assert "immutable" in old.headers.get("cache-control", "")


def test_unknown_asset_returns_404_not_html(client, serving):
  _write_build(serving["live"], "gen2")
  _reset_memo()
  assert_shell_served(client)
  for miss in ("/assets/index-doesnotexist.js", "/assets/nope.css",
               "/assets/deep/missing.js"):
    r = client.get(miss)
    assert r.status_code == 404, miss
    assert "text/html" not in r.headers.get("content-type", ""), miss
  head = client.head("/assets/nope.css")
  assert head.status_code == 404
  assert "text/html" not in head.headers.get("content-type", "")


def test_push_worker_scope_never_resolves_to_a_document(client, serving):
  """The push worker's scope must hold no documents.

  `/shell/push/` exists only to name a URL prefix inside the shell's PWA scope
  so Android routes notifications to the installed app (see
  frontend/public/sw-push.js). A page served there would be controlled by that
  worker, which has no fetch handler, so it would boot the shell with no
  precache and no offline fallback. The SPA fallback happily answers any
  extensionless path with index.html, so this has to be refused explicitly.
  """
  _write_build(serving["live"], "gen2")
  _reset_memo()
  assert_shell_served(client)
  for path in ("/shell/push", "/shell/push/", "/shell/push/anything"):
    r = client.get(path)
    assert r.status_code == 404, path
    assert "text/html" not in r.headers.get("content-type", ""), path
  # The sibling shell routes must keep working — this is a narrow carve-out.
  assert client.get("/shell/").status_code == 200
  assert client.get("/shell/pushy").status_code == 200


def test_traversal_attempts_rejected(serving):
  live = serving["live"]
  _write_build(live, "gen2")
  (live / "assets" / "sub").mkdir(parents=True, exist_ok=True)
  (live / "assets" / "sub" / "chunk-abcdef.js").write_text("x", encoding="utf-8")
  _reset_memo()
  # legit assets (flat and nested) resolve
  assert main._resolve_asset_file("index-gen2.js") is not None
  assert main._resolve_asset_file("sub/chunk-abcdef.js") is not None
  # escapes are rejected by the containment check, and the empty path (the dir
  # itself) is a miss
  assert main._resolve_asset_file("../index.html") is None
  assert main._resolve_asset_file("../../etc/passwd") is None
  assert main._resolve_asset_file("sub/../../index.html") is None
  assert main._resolve_asset_file("") is None


@pytest.mark.parametrize("live_build", [True, False], ids=["live", "baked-floor"])
@pytest.mark.parametrize("escape", [
  "..%2fsentinel-secret.txt",
  "%2e%2e/sentinel-secret.txt",
  "%2e%2e%2fsentinel-secret.txt",
  "vendor/..%2f..%2fsentinel-secret.txt",
])
def test_spa_fallback_never_serves_files_outside_the_build(
  client, serving, live_build, escape,
):
  """The unauthenticated catch-all must not read files beside the build.

  Starlette percent-decodes the path parameter, so ``..%2f`` reaches the
  handler as ``../``; before containment this returned any readable file,
  including the JWT signing key.
  """
  root = serving["live"] if live_build else serving["baked"]
  if live_build:
    _write_build(root, "TRAVERSAL")
  # A real subdirectory, so the OS can walk `vendor/..` exactly as it would in
  # an image build that ships /vendor.
  (root / "vendor").mkdir(exist_ok=True)
  _reset_memo()
  assert main._resolve_static_dir() == root
  outside = [root.parent / "sentinel-secret.txt", root.parent.parent / "sentinel-secret.txt"]
  for path in outside:
    path.write_text("SENTINEL-SECRET", encoding="utf-8")
    serving["created_baked"].append(path)
  served = client.get("/" + escape)
  assert "SENTINEL-SECRET" not in served.text
  assert served.headers.get("content-type", "").startswith("text/html") \
    or served.status_code == 404
  if live_build:
    # Legitimate files inside the build keep serving.
    assert client.get("/sw.js").status_code == 200


def test_contained_file_rejects_escapes_and_accepts_inner_files(tmp_path):
  root = tmp_path / "build"
  (root / "vendor" / "lib@1").mkdir(parents=True)
  (root / "vendor" / "lib@1" / "a.js").write_text("x", encoding="utf-8")
  (root / "vendor" / "lib").symlink_to("lib@1")  # image-style relative alias
  (tmp_path / "secret").write_text("s", encoding="utf-8")
  assert main._contained_file(root, "vendor/lib/a.js") is not None
  assert main._contained_file(root, "../secret") is None
  assert main._contained_file(root, "vendor/../../secret") is None
  assert main._contained_file(root, str(tmp_path / "secret")) is None
  assert main._contained_file(root, "") is None
  assert main._contained_file(root, "a\x00b") is None


# -- request-time SPA/static-dir resolution: no restart needed -----------


def test_dist_appearing_after_boot_is_served_without_restart(client, serving):
  # "boot": no live dist -> the baked floor serves.
  _reset_memo()
  assert_shell_served(client)
  assert main._resolve_static_dir() == main._baked_dir
  boot = client.get("/")
  assert boot.status_code == 200
  assert "AFTERBOOT" not in boot.text

  # a dist appears AFTER boot (agent build) — must be served with no restart.
  _write_build(serving["live"], "AFTERBOOT")
  _reset_memo()
  assert main._resolve_static_dir() == main._live_dir
  live_index = client.get("/")
  assert live_index.status_code == 200
  assert "AFTERBOOT" in live_index.text  # dist index now served live
  live_asset = client.get("/assets/index-AFTERBOOT.js")
  assert live_asset.status_code == 200
  assert "AFTERBOOT" in live_asset.text


def test_baked_floor_served_when_dist_incomplete(client, serving):
  live = serving["live"]
  # An incomplete dist (index.html present, no assets/) must NOT be served —
  # the per-request resolver falls to the baked floor.
  live.mkdir(parents=True, exist_ok=True)
  (live / "index.html").write_text("<title>INCOMPLETE</title>", encoding="utf-8")
  _reset_memo()
  assert_shell_served(client)
  assert main._resolve_static_dir() == main._baked_dir
  r = client.get("/")
  assert r.status_code == 200
  assert "INCOMPLETE" not in r.text  # the broken dist index is never served
  assert "__mobius-theme__" in r.text  # the baked stub (theme slot) is


@pytest.mark.asyncio
async def test_static_delivery_ignores_saturated_asyncio_executor(
  monkeypatch, serving, tmp_path,
):
  """Codex turns may occupy every asyncio-default worker without taking the
  shell, service workers, or app assets offline.

  Codex's SDK intentionally uses ``asyncio.to_thread`` for long-running
  protocol calls. Static delivery must use Starlette/AnyIO's independent
  worker pool, or enough concurrent turns make health checks pass while every
  browser entry point waits forever behind the exhausted default executor.
  """
  _write_build(serving["live"], "executor")
  vendor = serving["live"] / "vendor" / "fonts" / "executor.js"
  vendor.parent.mkdir(parents=True)
  vendor.write_text("export const ready = true;", encoding="utf-8")

  app_source = tmp_path / "demo"
  app_static = app_source / "static"
  app_static.mkdir(parents=True)
  (app_static / "index.html").write_text("app-static", encoding="utf-8")
  monkeypatch.setattr(
    main,
    "_open_app_runtime_for_static_asset",
    lambda **_kwargs: (str(app_source), None),
  )
  _reset_memo()

  loop = asyncio.get_running_loop()
  release = threading.Event()
  occupied = threading.Event()
  saturated = ThreadPoolExecutor(max_workers=1)
  replacement = ThreadPoolExecutor(max_workers=1)
  loop.set_default_executor(saturated)

  def occupy_default_worker():
    occupied.set()
    release.wait()

  blocker = loop.run_in_executor(None, occupy_default_worker)
  while not occupied.is_set():
    await asyncio.sleep(0)

  paths = (
    "/shell/",
    "/sw.js",
    "/vendor/fonts/executor.js",
    "/assets/index-executor.js",
    "/app-assets/demo/index.html",
    "/app-assets/by-id/1/index.html",
    "/app-embeds/by-id/1/index.html",
  )
  try:
    transport = httpx.ASGITransport(app=main.app)
    async with httpx.AsyncClient(
      transport=transport, base_url="http://testserver",
    ) as async_client:
      responses = await asyncio.wait_for(
        asyncio.gather(*(async_client.get(path) for path in paths)),
        timeout=2,
      )
    assert [response.status_code for response in responses] == [200] * len(paths)
  finally:
    release.set()
    await blocker
    loop.set_default_executor(replacement)
    saturated.shutdown(wait=True)


# -- frontend_watcher: attic hardlink hook on the dist swap --------------


def _fw_build(root, marker):
  (root / "assets").mkdir(parents=True, exist_ok=True)
  (root / "index.html").write_text(f"<title>{marker}</title>", encoding="utf-8")
  (root / "sw.js").write_text("// service worker", encoding="utf-8")
  (root / "manifest.webmanifest").write_text("{}", encoding="utf-8")
  (root / "assets" / f"index-{marker}.js").write_text(
    f"// {marker}", encoding="utf-8",
  )


@pytest.fixture
def fw_dirs(tmp_path, monkeypatch):
  """Point the watcher's hardcoded /data paths at a throwaway tmp tree."""
  frontend = tmp_path / "frontend"
  frontend.mkdir()
  dirs = {
    "frontend": frontend,
    "dist": frontend / "dist",
    "staging": frontend / ".dist-staging",
    "next": frontend / ".dist-next",
    "old": frontend / ".dist-old",
    "attic": frontend / ".assets-attic",
  }
  monkeypatch.setattr(fw, "_FRONTEND_DIR", frontend)
  monkeypatch.setattr(fw, "_DIST_DIR", dirs["dist"])
  monkeypatch.setattr(fw, "_STAGING_DIST_DIR", dirs["staging"])
  monkeypatch.setattr(fw, "_NEXT_DIST_DIR", dirs["next"])
  monkeypatch.setattr(fw, "_OLD_DIST_DIR", dirs["old"])
  monkeypatch.setattr(fw, "_ATTIC_DIR", dirs["attic"])
  # Global validation has focused publisher coverage; these fixtures exercise
  # only generation rotation and contain deliberately tiny placeholder JS.
  monkeypatch.setattr(fw, "_validate_built_globals", lambda _built: None)
  return dirs


def test_replace_dist_attics_outgoing_generation(fw_dirs):
  dist, nxt, old, attic = (
    fw_dirs["dist"], fw_dirs["next"], fw_dirs["old"], fw_dirs["attic"]
  )
  _fw_build(dist, "g1")  # generation currently served
  _fw_build(nxt, "g2")  # staged next generation
  fw._replace_dist()

  # dist holds the new generation; the old chunk is gone from dist but kept.
  assert (dist / "assets" / "index-g2.js").is_file()
  assert not (dist / "assets" / "index-g1.js").exists()
  assert not old.exists()  # swap scratch cleaned up

  gens = list(attic.glob("gen-*"))
  assert len(gens) == 1
  atticked = gens[0] / "assets" / "index-g1.js"
  assert atticked.is_file()
  assert atticked.read_text() == "// g1"  # survives .dist-old rmtree (hardlink)
  assert (gens[0] / "index.html").is_file()  # index retained per generation


def test_outgoing_files_are_retained_before_they_leave_dist(fw_dirs, monkeypatch):
  dist, nxt, old, attic = (
    fw_dirs["dist"], fw_dirs["next"], fw_dirs["old"], fw_dirs["attic"]
  )
  _fw_build(dist, "g1")
  _fw_build(nxt, "g2")
  real_rename = Path.rename
  retained_at_swap = []

  def observed_rename(path, target):
    if path == dist and Path(target) == old:
      retained_at_swap.append(
        [p.name for p in attic.glob("gen-*/assets/index-g1.js")]
      )
    return real_rename(path, target)

  monkeypatch.setattr(Path, "rename", observed_rename)
  fw._replace_dist()

  assert retained_at_swap == [["index-g1.js"]]


def test_first_build_has_no_outgoing_generation(fw_dirs):
  dist, nxt, attic = fw_dirs["dist"], fw_dirs["next"], fw_dirs["attic"]
  _fw_build(nxt, "g1")  # no existing dist -> nothing to attic
  fw._replace_dist()
  assert (dist / "assets" / "index-g1.js").is_file()
  assert not attic.exists() or list(attic.glob("gen-*")) == []


def test_post_commit_cleanup_failure_does_not_reject_published_generation(
  fw_dirs, monkeypatch,
):
  dist, nxt, old = fw_dirs["dist"], fw_dirs["next"], fw_dirs["old"]
  _fw_build(dist, "g1")
  _fw_build(nxt, "g2")
  real_rmtree = fw.shutil.rmtree

  def fail_outgoing_cleanup(path, *args, **kwargs):
    if Path(path) == old:
      raise OSError("simulated cleanup failure")
    return real_rmtree(path, *args, **kwargs)

  monkeypatch.setattr(fw.shutil, "rmtree", fail_outgoing_cleanup)

  fw._replace_dist()

  assert (dist / "assets" / "index-g2.js").read_text() == "// g2"
  assert old.exists()


def test_attic_prunes_to_bounded_rapid_edit_window(fw_dirs):
  dist, nxt, attic = fw_dirs["dist"], fw_dirs["next"], fw_dirs["attic"]
  _fw_build(dist, "g1")
  # One active agent refactor produced four generations in under two minutes;
  # keep a materially deeper but still bounded window for unreloaded tabs.
  for i in range(2, fw._ATTIC_KEEP + 4):
    _fw_build(nxt, f"g{i}")
    fw._replace_dist()

  gens = sorted(attic.glob("gen-*"), key=fw._attic_gen_num)
  assert len(gens) == fw._ATTIC_KEEP
  # The three deliberately excess outgoing generations were pruned; the
  # configured rapid-edit window remains available.
  assert gens[0].name == "gen-3"
  assert gens[-1].name == f"gen-{fw._ATTIC_KEEP + 2}"
  assert (attic / "gen-3" / "assets" / "index-g3.js").is_file()
  assert (
    attic / f"gen-{fw._ATTIC_KEEP + 2}"
    / "assets" / f"index-g{fw._ATTIC_KEEP + 2}.js"
  ).is_file()
  assert not (attic / "gen-1").exists()
  assert not (attic / "gen-2").exists()


def _publish_generation(fw_dirs, marker):
  """Build and publish a generation that shares one unchanged chunk."""
  _fw_build(fw_dirs["staging"], marker)
  (fw_dirs["staging"] / "assets" / "shared-abc.js").write_text(
    "// unchanged", encoding="utf-8",
  )
  assert fw._publish_built_dir(fw_dirs["staging"], marker) is True


def test_unchanged_chunks_are_stored_once_across_retained_generations(fw_dirs):
  for marker in ("g1", "g2", "g3", "g4"):
    _publish_generation(fw_dirs, marker)

  gens = sorted(fw_dirs["attic"].glob("gen-*"), key=fw._attic_gen_num)
  assert len(gens) == 3
  shared = [gen / "assets" / "shared-abc.js" for gen in gens]
  assert len({path.stat().st_ino for path in shared}) == 1
  # Dropping the generation that stored it first leaves the others complete.
  fw.shutil.rmtree(gens[0])
  assert [path.read_text() for path in shared[1:]] == ["// unchanged"] * 2


def test_same_named_chunk_with_other_bytes_keeps_its_own_copy(fw_dirs):
  for marker in ("g1", "g2", "g3"):
    _fw_build(fw_dirs["staging"], marker)
    (fw_dirs["staging"] / "assets" / "fixed-name.js").write_text(
      f"// from {marker}", encoding="utf-8",
    )
    fw._publish_built_dir(fw_dirs["staging"], marker)

  gens = sorted(fw_dirs["attic"].glob("gen-*"), key=fw._attic_gen_num)
  assert [
    (gen / "assets" / "fixed-name.js").read_text() for gen in gens
  ] == ["// from g1", "// from g2"]


def test_publish_reads_only_the_staging_generation(fw_dirs):
  # The source watcher is Vite now; Python publishes only the staging tree.
  # Attic content must never be copied forward into the next live generation.
  dist, staging, attic = (
    fw_dirs["dist"], fw_dirs["staging"], fw_dirs["attic"]
  )
  _fw_build(staging, "g1")
  (attic / "gen-1" / "assets").mkdir(parents=True)
  (attic / "gen-1" / "assets" / "stale.js").write_text(
    "// stale", encoding="utf-8",
  )

  fw._publish_built_dir(staging, "test")

  assert (dist / "assets" / "index-g1.js").is_file()
  assert not (dist / "assets" / "stale.js").exists()
