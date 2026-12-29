"""POST /api/apps/install — atomic install + update + rollback.

We exercise the endpoint against a mocked httpx.AsyncClient (no real
network) so tests run inside the existing pytest container without
external connectivity. The mocked layer returns canned (status, body)
tuples per URL so we can drive the install paths deterministically
and force failure modes.
"""

import asyncio
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
import hashlib
import io
import json
import logging
import os
import shlex
import subprocess
import time
from pathlib import Path
from unittest.mock import patch, AsyncMock, MagicMock
from urllib.parse import urlparse

import httpx
import pytest
from fastapi import HTTPException

from app import (
  app_apply, app_cron, app_git, chat_archive, git_transfers, install, models, pending_update,
  transcript_rows,
)
from app.config import get_settings
from app.timeutil import now_naive_utc
from test_app_fixtures import accept_app_consent, create_local_app, mint_app_token
from tests.cancel_helpers import assert_cancellation_drains_worker_under_lock


@pytest.fixture(autouse=True)
def _bypass_cron_scaffold():
  """Force every test through the no-scaffold warning branch so the
  install endpoint doesn't shell out to init-cron-scaffold.sh (which
  hardcodes `/data/apps/...` and fails under DATA_DIR=/tmp/testdata)."""
  with patch("app.install.CRON_SCAFFOLD", Path("/nonexistent/scaffold.sh")):
    yield


@pytest.fixture(autouse=True)
def _stub_resolver_run_chat():
  """Complete resolver turns without starting a real agent."""
  async def _noop():
    return None

  def _complete_turn(*args, chat_id, run_token, **kwargs):
    from app.broadcast import remove_broadcast
    from app.chat import discard_starting
    from app.chat_writer import FinishRun, get_writer

    # Settle before returning the response so later test-owned run states
    # cannot race with asynchronous stub cleanup.
    get_writer().submit(FinishRun(
      chat_id=chat_id, run_token=run_token,
    )).result(timeout=5)
    discard_starting(chat_id)
    remove_broadcast(chat_id)
    return _noop()

  with patch("app.chat_start.run_chat", new=_complete_turn):
    yield


@pytest.fixture
def bypass_url_validation():
  """Skip the SSRF URL-safety check so mocked-httpx tests using
  hostnames that don't resolve via DNS (`x.test`, etc.) still work.
  Tests that DO want to exercise URL validation request this fixture
  by NOT including it — see test_install_rejects_*."""
  # Return (url, host_header, sni_host) — the validate-and-pin shape — WITHOUT
  # pinning, so the mocked httpx still sees the ORIGINAL url (the response map
  # is keyed by it).
  with patch("app.install._validate_url_safe",
             lambda url: (url, urlparse(url).netloc, urlparse(url).hostname)):
    yield


JSX = "export default function App() { return <div>ok</div> }"
PROMPT = "# default prompt\nDo the work.\n"


def _make_response(status: int, body: bytes, headers: dict | None = None):
  r = MagicMock()
  r.status_code = status
  r.content = body
  r.text = body.decode("utf-8", errors="replace")
  r.headers = headers or {}
  r.json = lambda: json.loads(body.decode("utf-8"))
  return r


class _StreamCtx:
  """Async-context-manager wrapping a single response, mirroring
  `httpx.AsyncClient.stream(...)`. `aiter_bytes()` yields the whole
  body as one chunk for happy-path tests; pass `chunks=` for tests
  that need to verify mid-stream abort behavior."""

  def __init__(self, status, body, headers=None, chunks=None):
    self._resp = _make_response(status, body, headers)
    self._chunks = chunks if chunks is not None else [body]

  async def __aenter__(self):
    return self

  async def __aexit__(self, *exc):
    return False

  def __getattr__(self, name):
    return getattr(self._resp, name)

  async def aiter_bytes(self):
    for chunk in self._chunks:
      yield chunk


def _fake_async_client(responses: dict):
  """`responses` maps URL → (status, bytes) or (status, bytes, headers).
  Returns a context-manager factory matching `httpx.AsyncClient(...)`
  usage. Exposes `.stream("GET", url)` since the install module
  switched from `.get(url)` + `r.content` to streamed reads."""

  class _FakeClient:
    async def __aenter__(self):
      return self

    async def __aexit__(self, *exc):
      return False

    def stream(self, method, url, **kwargs):
      if url not in responses:
        return _StreamCtx(404, b"")
      tup = responses[url]
      if len(tup) == 2:
        status, body = tup
        # Historical install fixtures used empty bytes as an inert stand-in
        # for the otherwise-unexamined scheduled job. Accepted jobs now own an
        # explicit interpreter, so keep those unrelated fixtures valid.
        if status == 200 and body == b"" and url.endswith("/fetch.sh"):
          body = b"#!/bin/sh\n"
        return _StreamCtx(status, body)
      status, body, headers = tup
      return _StreamCtx(status, body, headers=headers)

  return lambda *a, **kw: _FakeClient()


def _png_bytes() -> bytes:
  """Tiny valid PNG so the PIL pipeline accepts it."""
  from PIL import Image
  buf = io.BytesIO()
  Image.new("RGB", (16, 16), (139, 108, 247)).save(buf, format="PNG")
  return buf.getvalue()


MANIFEST_NEWS = {
  "id": "test-news",
  "name": "Test News",
  "version": "1.0.0",
  "description": "Test app",
  "entry": "index.jsx",
  "icon": "icon.png",
  "permissions": {"cross_app_access": "none", "share_with_apps": "none"},
  "storage_seeds": {
    "prompt.md": "prompt.md",
    "schedule.json": {"hour": 10, "minute": 0},
  },
  "schedule": {
    "default": "0 10 * * *",
    "user_configurable": True,
    "job": "fetch.sh",
  },
  "runtime": {"imports": ["react"], "esm_deps": []},
}


def test_install_rejects_a_scheduled_job_without_runtime_declaration(
  client, auth, bypass_url_validation,
):
  base = "https://x.test/no-job-shebang/"
  manifest = {**MANIFEST_NEWS, "id": "no-job-shebang"}
  responses = {
    base + "mobius.json": (200, json.dumps(manifest).encode()),
    base + "index.jsx": (200, JSX.encode()),
    base + "icon.png": (200, _png_bytes()),
    base + "prompt.md": (200, PROMPT.encode()),
    base + "fetch.sh": (200, b"echo ambiguous runtime\n"),
  }
  with patch(
    "app.install.httpx.AsyncClient",
    side_effect=_fake_async_client(responses),
  ):
    response = client.post("/api/apps/install", headers=auth, json={
      "manifest_url": base + "mobius.json",
    })

  assert response.status_code == 400
  assert response.json()["detail"] == "Schedule job is missing a shebang."


def test_package_fetch_resolves_its_host_off_the_event_loop(monkeypatch):
  """getaddrinfo blocks, so a fetch must not resolve on the server's loop."""
  url = "https://x.test/repo/mobius.json"
  on_loop = []

  def validate(target):
    try:
      asyncio.get_running_loop()
      on_loop.append(True)
    except RuntimeError:
      on_loop.append(False)
    return target, "x.test", "x.test"

  monkeypatch.setattr(install, "_validate_url_safe", validate)
  client = _fake_async_client({url: (200, b"{}")})()
  assert asyncio.run(install._http_get(client, url, 1024)) == b"{}"
  assert on_loop == [False]


def test_validate_url_safe_blocks_ipv6_embedded_ipv4():
  # SSRF: an IPv6 that embeds a blocked IPv4 must be rejected — IPv4-compatible
  # (::127.0.0.1), IPv4-mapped (::ffff:169.254.169.254), and well-known NAT64
  # (64:ff9b::a9fe:a9fe == 169.254.169.254) all reach an internal v4 host.
  import socket as _socket
  from app.install import _validate_url_safe

  def _gai(ip_str):
    return [(_socket.AF_INET6, _socket.SOCK_STREAM, 0, "", (ip_str, 0, 0, 0))]

  for ip_str in ("::127.0.0.1", "::ffff:169.254.169.254", "64:ff9b::a9fe:a9fe"):
    with patch("app.net_utils.socket.getaddrinfo", return_value=_gai(ip_str)):
      with pytest.raises(Exception):  # HTTPException(400)
        _validate_url_safe("https://evil.example/mobius.json")

  # A genuine public IPv6 is allowed through AND pins to that exact IP, with the
  # authority preserved for the Host header and the bare hostname for TLS SNI.
  with patch("app.net_utils.socket.getaddrinfo",
             return_value=_gai("2606:4700:4700::1111")):
    pinned, host_header, sni = _validate_url_safe(
      "https://cloudflare.example/mobius.json")
    assert sni == "cloudflare.example"
    assert host_header == "cloudflare.example"
    assert "[2606:4700:4700::1111]" in pinned
    # A non-default port survives in the Host header (RFC 7230 §5.4).
    _, host_header2, _ = _validate_url_safe("https://cloudflare.example:8443/m")
    assert host_header2 == "cloudflare.example:8443"

  # Credentialed manifest URLs are rejected outright (before any resolution).
  with pytest.raises(Exception):
    _validate_url_safe("https://user:pass@cloudflare.example/m")


def test_install_fresh_app_writes_everything(client, auth, tmp_path, bypass_url_validation):
  """Happy path: install creates DB row, compiles JSX, populates
  source_dir, seeds storage, processes icon, returns mode=install."""
  base = "https://packages.test/x/app-test-news/main/"
  manifest = {
    **MANIFEST_NEWS,
    "theme_color": "#223344",
    "background_color": "#101820",
    "display": "fullscreen",
    "static_assets": {
      "index.html": "build/index.html",
      "static/js/main.js": "build/static/js/main.js",
    },
  }
  responses = {
    base + "mobius.json": (200, json.dumps(manifest).encode()),
    base + "index.jsx": (200, JSX.encode()),
    base + "icon.png": (200, _png_bytes()),
    base + "prompt.md": (200, PROMPT.encode()),
    base + "fetch.sh": (200, b"#!/bin/bash\necho hi\n"),
    base + "build/index.html": (200, b"<!doctype html><title>Static app</title>"),
    base + "build/static/js/main.js": (200, b"console.log('static app')"),
  }
  with patch(
    "app.install.httpx.AsyncClient",
    side_effect=_fake_async_client(responses),
  ), patch("app.install.activity.log_event") as activity_log:
    r = client.post("/api/apps/install", headers=auth, json={
      "manifest_url": base + "mobius.json",
    })
  assert r.status_code == 201, r.text
  events = [call for call in activity_log.call_args_list if call.args == ("app_install",)]
  assert len(events) == 1
  assert "kept_local_paths" not in events[0].kwargs
  assert "reconciliation" not in events[0].kwargs
  payload = r.json()
  assert payload["mode"] == "install"
  assert payload["version"] == "1.0.0"
  assert payload["theme_color"] == "#223344"
  assert payload["background_color"] == "#101820"
  assert payload["display"] == "fullscreen"
  assert payload["slug"] == "test-news"
  app_id = payload["id"]

  data_dir = Path(get_settings().data_dir)
  # The installer materializes the accepted source tree.
  jsx_file = data_dir / "apps" / "test-news" / "index.jsx"
  assert jsx_file.read_text() == JSX
  assert (
    data_dir / "apps" / "test-news" / "static" / "index.html"
  ).read_text() == "<!doctype html><title>Static app</title>"
  assert (
    data_dir / "apps" / "test-news" / "static" / "static" / "js" / "main.js"
  ).read_text() == "console.log('static app')"
  # storage seeds live at /data/apps/<id>/ (storage API is id-keyed)
  assert (data_dir / "apps" / str(app_id) / "prompt.md").read_text() == PROMPT
  sched = json.loads((data_dir / "apps" / str(app_id) / "schedule.json").read_text())
  assert sched == {"hour": 10, "minute": 0}
  # warning expected: scaffold script isn't on PATH in the test image
  assert any("cron" in w for w in payload["warnings"])
  # A clean install (no pre-existing app owns "test-news") must NOT emit
  # a slug_collision telemetry event.
  assert not [e for e in _read_activity() if e["ev"] == "slug_collision"]

  listed = client.get("/api/apps/", headers=auth).json()
  row = next(a for a in listed if a["id"] == app_id)
  assert row["theme_color"] == "#223344"
  assert row["background_color"] == "#101820"
  assert row["display"] == "fullscreen"
  assert payload["frame_version"] == row["frame_version"]
  assert payload["storage_generation"] == row["storage_generation"]
  install_fields = {
    "mode", "upstream_version", "warnings", "conflict_paths", "divergence",
    "reconciliation",
  }
  assert {k: v for k, v in payload.items() if k not in install_fields} == row
  assert set(payload) == set(row) | install_fields
  assert "token_nonce" not in payload
  assert "runtime_revision" not in payload


def test_install_fresh_service_app_syncs_aliases_during_activation(
  client, auth, db, bypass_url_validation,
):
  base = "https://packages.test/x/app-svc-alias/main/"
  manifest = {
    "id": "svc-alias",
    "name": "Svc Alias",
    "version": "1.0.0",
    "description": "Service app with a transition alias",
    "entry": "index.jsx",
    "icon": "icon.png",
    "permissions": {"cross_app_access": "none", "share_with_apps": "none"},
    "service": {
      "id": "svc-alias",
      "entry": "service.py",
      "access": "public",
      "aliases": ["svc-legacy"],
    },
    "source_files": ["service.py"],
    "runtime": {"imports": ["react"], "esm_deps": []},
  }
  responses = {
    base + "mobius.json": (200, json.dumps(manifest).encode()),
    base + "index.jsx": (200, JSX.encode()),
    base + "icon.png": (200, _png_bytes()),
    base + "service.py": (200, b"def handle(req):\n    return {}\n"),
  }
  with patch(
    "app.install.httpx.AsyncClient",
    side_effect=_fake_async_client(responses),
  ):
    response = client.post("/api/apps/install", headers=auth, json={
      "manifest_url": base + "mobius.json",
    })

  assert response.status_code == 201, response.text
  app_id = response.json()["id"]
  aliases = (
    db.query(models.AppServiceAlias)
    .filter(models.AppServiceAlias.app_id == app_id)
    .all()
  )
  assert [alias.service_id for alias in aliases] == ["svc-legacy"]


def test_install_static_site_assets_route_css_fonts_and_chunks(
  client, auth, bypass_url_validation,
):
  """CubeRun-style static bundles keep HTML, CSS, chunks, and media together.

  The important regression here is path shape: CSS is served from
  /app-assets/<slug>/static/css/..., so relative font URLs must resolve to
  sibling static/media assets and missing app assets must stay a 404, never
  the Mobius shell HTML.
  """
  base = "https://packages.test/x/cuberun-lite/main/"
  manifest = {
    "id": "cuberun-lite",
    "name": "CubeRun Lite",
    "version": "1.0.0",
    "description": "Static WebGL-style app",
    "entry": "index.jsx",
    "permissions": {"cross_app_access": "none", "share_with_apps": "none"},
    "static_assets": {
      "index.html": "build/index.html",
      "static/css/main.css": "build/static/css/main.css",
      "static/js/main.js": "build/static/js/main.js",
      "static/media/ship.gltf": "build/static/media/ship.gltf",
      "static/media/commando.ttf": "build/static/media/commando.ttf",
    },
  }
  css = (
    "@font-face{font-family:Commando;"
    "src:url(../media/commando.ttf) format('truetype')}"
  )
  responses = {
    base + "mobius.json": (200, json.dumps(manifest).encode()),
    base + "index.jsx": (
      200,
      (
        "export default function App({ appId }) {"
        "return <iframe title=\"game\" src={`/app-assets/by-id/${appId}/index.html`} />"
        "}"
      ).encode(),
    ),
    base + "build/index.html": (
      200,
      b"<!doctype html><link rel='stylesheet' href='./static/css/main.css'>"
      b"<script src='./static/js/main.js'></script>",
    ),
    base + "build/static/css/main.css": (200, css.encode()),
    base + "build/static/js/main.js": (200, b"console.log('game')"),
    base + "build/static/media/ship.gltf": (200, b'{"asset":{"version":"2.0"}}'),
    base + "build/static/media/commando.ttf": (200, b"fake-font"),
  }
  with patch(
    "app.install.httpx.AsyncClient",
    side_effect=_fake_async_client(responses),
  ):
    r = client.post("/api/apps/install", headers=auth, json={
      "manifest_url": base + "mobius.json",
    })
  assert r.status_code == 201, r.text
  app_id = r.json()["id"]

  html = client.get(f"/app-assets/by-id/{app_id}/index.html")
  assert html.status_code == 200
  assert "static/css/main.css" in html.text
  assert "text/html" in html.headers["content-type"]

  css_res = client.get("/app-assets/cuberun-lite/static/css/main.css")
  assert css_res.status_code == 200
  assert "../media/commando.ttf" in css_res.text
  assert "text/css" in css_res.headers["content-type"]

  font = client.get("/app-assets/cuberun-lite/static/media/commando.ttf")
  assert font.status_code == 200
  assert font.content == b"fake-font"
  assert font.headers["x-content-type-options"] == "nosniff"

  js = client.get("/app-assets/cuberun-lite/static/js/main.js")
  assert js.status_code == 200
  assert "console.log" in js.text

  bad_font_path = client.get(
    "/app-assets/cuberun-lite/static/css/static/media/commando.ttf"
  )
  assert bad_font_path.status_code == 404
  assert "text/html" not in bad_font_path.headers.get("content-type", "")


@pytest.mark.parametrize("label", ["STATIC_MODULE_OK", "import x from './nope.js'"])
def test_install_bundles_static_module_from_logical_destination(
  client, auth, bypass_url_validation, label,
):
  """Publication treats generated static JS as opaque, including import-like strings."""
  base = "https://static-module.test/repo/"
  entry = (
    "import label from './static/generated.js';\n"
    "export default function App(){ return <div>{label}</div> }"
  )
  manifest = {
    **MANIFEST_NEWS,
    "id": "static-module",
    "icon": None,
    "storage_seeds": {},
    "schedule": None,
    "source_files": [],
    "static_assets": {"generated.js": "build/generated.js"},
  }
  responses = {
    base + "mobius.json": (200, json.dumps(manifest).encode()),
    base + "index.jsx": (200, entry.encode()),
    base + "build/generated.js": (200, f"export default {json.dumps(label)}".encode()),
  }
  with patch(
    "app.install.httpx.AsyncClient",
    side_effect=_fake_async_client(responses),
  ):
    result = client.post("/api/apps/install", headers=auth, json={
      "manifest_url": base + "mobius.json",
    })

  assert result.status_code == 201, result.text
  bundle = Path(result.json()["compiled_path"])
  assert label in bundle.read_text()


def test_static_site_asset_update_removes_old_manifest_owned_files(
  client, auth, bypass_url_validation,
):
  """Hashed static bundles are declarative, not append-only.

  When v2 stops declaring a v1 chunk, the old chunk must disappear so
  missing manifest declarations surface as 404s. Files not owned by the
  manifest survive because app/user code may keep its own static files in
  the same directory.
  """
  base = "https://packages.test/x/static-prune/main/"
  manifest_v1 = {
    "id": "static-prune",
    "name": "Static Prune",
    "version": "1.0.0",
    "description": "Static update cleanup",
    "entry": "index.jsx",
    "permissions": {"cross_app_access": "none", "share_with_apps": "none"},
    "static_assets": {
      "index.html": "build/index.html",
      "static/js/old.js": "build/static/js/old.js",
    },
  }
  responses_v1 = {
    base + "mobius.json": (200, json.dumps(manifest_v1).encode()),
    base + "index.jsx": (200, JSX.encode()),
    base + "build/index.html": (200, b"<!doctype html><script src='./static/js/old.js'></script>"),
    base + "build/static/js/old.js": (200, b"console.log('old')"),
  }
  with patch(
    "app.install.httpx.AsyncClient",
    side_effect=_fake_async_client(responses_v1),
  ):
    r1 = client.post("/api/apps/install", headers=auth, json={
      "manifest_url": base + "mobius.json",
    })
  assert r1.status_code == 201, r1.text
  app_id = r1.json()["id"]

  data_dir = Path(get_settings().data_dir)
  source_static = data_dir / "apps" / "static-prune" / "static"
  unrelated = source_static / "user-kept.txt"
  unrelated.write_text("do not prune")

  manifest_v2 = {
    **manifest_v1,
    "version": "2.0.0",
    "static_assets": {
      "index.html": "build/index.html",
      "static/js/new.js": "build/static/js/new.js",
    },
  }
  responses_v2 = {
    base + "mobius.json": (200, json.dumps(manifest_v2).encode()),
    base + "index.jsx": (200, JSX.encode()),
    base + "build/index.html": (200, b"<!doctype html><script src='./static/js/new.js'></script>"),
    base + "build/static/js/new.js": (200, b"console.log('new')"),
  }
  with patch(
    "app.install.httpx.AsyncClient",
    side_effect=_fake_async_client(responses_v2),
  ):
    r2 = client.post("/api/apps/install", headers=auth, json={
      "manifest_url": base + "mobius.json",
    })
  assert r2.status_code == 201, r2.text
  assert r2.json()["mode"] == "update"

  assert client.get(f"/app-assets/by-id/{app_id}/static/js/old.js").status_code == 404
  new_js = client.get(f"/app-assets/by-id/{app_id}/static/js/new.js")
  assert new_js.status_code == 200
  assert "console.log('new')" in new_js.text
  assert unrelated.read_text() == "do not prune"


MANIFEST_ONDEMAND = {
  "id": "test-build",
  "name": "Test Build",
  "version": "2.0.0",
  "description": "On-demand build job, no recurring schedule.",
  "entry": "index.jsx",
  "permissions": {"cross_app_access": "none", "share_with_apps": "none"},
  # schedule.job ships build.sh but there is NO recurring `default` — the
  # script is invoked only via POST /api/apps/{id}/run-job (a Build click).
  "schedule": {"job": "build.sh"},
  "runtime": {"imports": ["react"], "esm_deps": []},
}


def test_install_on_demand_job_writes_script_without_cron(
    client, auth, tmp_path, bypass_url_validation):
  """A manifest with `schedule.job` but no `schedule.default` ships its job
  script to source_dir (so run-job can find it) WITHOUT registering a cron
  or emitting a cron-pending sentinel/warning. Regression: the write used to
  be gated on `schedule.default`, so an on-demand-only job (the LaTeX app's
  build.sh) was fetched but never landed and run-job 400'd."""
  base = "https://packages.test/x/app-test-build/main/"
  script = b"#!/bin/bash\necho build\n"
  responses = {
    base + "mobius.json": (200, json.dumps(MANIFEST_ONDEMAND).encode()),
    base + "index.jsx": (200, JSX.encode()),
    base + "build.sh": (200, script),
  }
  with patch(
    "app.install.httpx.AsyncClient",
    side_effect=_fake_async_client(responses),
  ):
    r = client.post("/api/apps/install", headers=auth, json={
      "manifest_url": base + "mobius.json",
    })
  assert r.status_code == 201, r.text
  payload = r.json()
  data_dir = Path(get_settings().data_dir)
  src = data_dir / "apps" / "test-build"
  # the on-demand job script landed in source_dir, executable
  build_sh = src / "build.sh"
  assert build_sh.read_bytes() == script
  assert build_sh.stat().st_mode & 0o111  # executable bit set
  # no recurring schedule → no cron sentinel and no cron warning
  assert not (src / ".cron-pending.json").exists()
  assert not any("cron" in w for w in payload["warnings"])


def _read_activity() -> list[dict]:
  """Parse /data/logs/activity.jsonl into a list of event dicts (empty
  if the file doesn't exist). Mirrors test_activity.py's reader so the
  install tests can assert on the telemetry the installer emits."""
  path = Path(get_settings().data_dir) / "logs" / "activity.jsonl"
  if not path.exists():
    return []
  return [json.loads(l) for l in path.read_text().splitlines() if l.strip()]


def test_register_cron_passes_job_name_to_scaffold(tmp_path):
  """The scaffold defaults its job filename to job.sh; the installer must
  pass the manifest's job name (e.g. fetch.sh) as the 3rd scaffold arg so
  the crontab points at the real bundled job, not the empty stub.
  Regression for the bug where every scheduled app fired an empty job.sh.
  The job script itself is written in the transactional source write, not
  here, so register_cron only installs the crontab entry."""
  from app import app_cron

  app_dir = tmp_path / "reflection"
  app_dir.mkdir()
  job_path = app_dir / "fetch.sh"
  fake_scaffold = tmp_path / "init-cron-scaffold.sh"
  fake_scaffold.write_text("#!/bin/bash\n")

  with patch.dict(os.environ, {"MOBIUS_ALLOW_TEST_CRON": "1"}), \
       patch("app.app_cron.subprocess.run") as mock_run, \
       patch("app.app_cron._install_declared_entry") as install_live:
    mock_run.return_value = MagicMock(returncode=0, stderr="")
    app_cron.register_cron(
      "reflection", "0 6 * * *", job_path, 42, scaffold=fake_scaffold,
    )

  # 5th arg is the app id — so a reusable fetch.sh that reads "$1" fires
  # from cron, not just from the run-job endpoint. Regression for news-2:
  # a bundled fetch.sh requires its id and exits 2 without it.
  assert mock_run.call_args.args[0] == [
    str(fake_scaffold), "reflection", "0 6 * * *", "fetch.sh", "42",
  ]
  assert mock_run.call_args.kwargs["env"]["API_BASE_URL"] == (
    get_settings().api_base_url
  )
  assert mock_run.call_args.kwargs["env"]["MOBIUS_APP_JOB_RUNNER"].endswith(
    "scripts/app-job-runner.py"
  )
  # The scaffold only declares; the backend then installs that declaration.
  assert mock_run.call_args.kwargs["env"]["MOBIUS_CRON_DECLARE_ONLY"] == "1"
  install_live.assert_called_once_with(
    app_cron.schedule_state_dir(42) / "init-cron.sh", paused=False,
  )


def test_cron_scaffold_prefers_the_served_checkout():
  from app import app_cron

  assert app_cron.cron_scaffold(app_cron.BAKED_CRON_SCAFFOLD) == (
    Path(app_cron.__file__).resolve().parent.parent
    / "scripts"
    / "init-cron-scaffold.sh"
  )


def test_register_cron_gives_scaffold_the_complete_zone_identity(tmp_path):
  """The scaffold's durable declaration carries the whole zone identity."""
  from app import app_cron

  app_dir = tmp_path / "reflection"
  app_dir.mkdir()
  job_path = app_dir / "fetch.sh"
  fake_scaffold = tmp_path / "init-cron-scaffold.sh"
  fake_scaffold.write_text("#!/bin/bash\n")

  with patch.dict(os.environ, {"MOBIUS_ALLOW_TEST_CRON": "1"}), \
       patch("app.app_cron.subprocess.run") as mock_run, \
       patch("app.app_cron._install_declared_entry"):
    mock_run.return_value = MagicMock(returncode=0, stderr="")
    app_cron.register_cron(
      "reflection", "* * * * *", job_path, 42,
      timezone="Europe/Belgrade", zone_cron="30 2 * * *",
      scaffold=fake_scaffold,
    )

  assert mock_run.call_args.args[0] == [
    str(fake_scaffold), "reflection", "* * * * *", "fetch.sh", "42",
    "Europe/Belgrade", "30 2 * * *",
  ]


@pytest.mark.parametrize("timezone, zone_cron, app_id", [
  ("Europe/Belgrade", None, 42),
  (None, "30 2 * * *", 42),
  ("Not/AZone", "30 2 * * *", 42),
  ("Europe/Belgrade", "30 2 1 * *", 42),
  ("Europe/Belgrade", "30 2 * * *", None),
])
def test_register_cron_rejects_invalid_zone_contract_before_subprocess(
  tmp_path, timezone, zone_cron, app_id,
):
  from app import app_cron

  fake_scaffold = tmp_path / "init-cron-scaffold.sh"
  fake_scaffold.write_text("#!/bin/sh\n")
  with patch.dict(os.environ, {"MOBIUS_ALLOW_TEST_CRON": "1"}), \
       patch("app.app_cron.subprocess.run") as mock_run, \
       pytest.raises(app_cron.HTTPException):
    app_cron.register_cron(
      "memory", "* * * * *", tmp_path / "fetch.sh", app_id,
      timezone=timezone, zone_cron=zone_cron, scaffold=fake_scaffold,
    )
  mock_run.assert_not_called()


def _register_zone_cron(tmp_path, app_dir, timezone, zone_cron):
  from app import app_cron

  scaffold = tmp_path / "init-cron-scaffold.sh"
  scaffold.write_text("#!/bin/bash\n")
  with patch.dict(os.environ, {"MOBIUS_ALLOW_TEST_CRON": "1"}), \
       patch("app.app_cron.subprocess.run") as run, \
       patch("app.app_cron._install_declared_entry"), \
       patch("app.app_cron.schedule_state_dir", lambda _id: tmp_path / "state"):
    run.return_value = MagicMock(returncode=0, stderr="")
    app_cron.register_cron(
      "reflection", "* * * * *", app_dir / "fetch.sh", 42,
      timezone=timezone, zone_cron=zone_cron, scaffold=scaffold,
    )


def test_register_cron_keeps_an_unchanged_schedules_activation_and_replaces_others(
  tmp_path,
):
  """Activation survives re-registration of the same schedule only."""
  from app import cron_activation

  app_dir = tmp_path / "reflection"
  app_dir.mkdir()
  state = tmp_path / "state"
  zone, cron = "Europe/Belgrade", "30 2 * * *"

  _register_zone_cron(tmp_path, app_dir, zone, cron)
  first = cron_activation.activation(state, "fetch.sh", zone, cron)
  assert first is not None
  # Boot replay or a repeated apply: same schedule, same activation.
  (state / "wall-clock-activation.json").write_text(
    (state / "wall-clock-activation.json").read_text().replace(
      first.isoformat(), "2026-01-01T00:00:00+00:00",
    ),
  )
  _register_zone_cron(tmp_path, app_dir, zone, cron)
  assert cron_activation.activation(state, "fetch.sh", zone, cron).year == 2026
  assert cron_activation.activation(state, "fetch.sh", zone, cron).month == 1
  # A different schedule is a new activation, and the old one is gone.
  _register_zone_cron(tmp_path, app_dir, zone, "45 2 * * *")
  assert cron_activation.activation(state, "fetch.sh", zone, cron) is None
  assert cron_activation.activation(state, "fetch.sh", zone, "45 2 * * *") is not None


def test_dropping_a_schedule_forgets_its_activation_so_a_restore_starts_afresh(
  tmp_path,
):
  from types import SimpleNamespace

  from app import cron_activation, install

  app = SimpleNamespace(id=42, slug="reflection", source_dir=str(tmp_path / "app"))
  state = tmp_path / "state"
  cron_activation.ensure_activation(
    state, "fetch.sh", "Europe/Belgrade", "30 2 * * *",
    datetime(2026, 12, 7, 1, 0, tzinfo=UTC),
  )

  with patch("app.install._drop_app_cron"), \
       patch("app.app_cron.schedule_state_dir", lambda _id: state):
    install._sync_manifest_cron(app, {}, True, False, [], None)

  assert cron_activation.activation(
    state, "fetch.sh", "Europe/Belgrade", "30 2 * * *",
  ) is None


def test_an_unrelated_update_that_keeps_the_schedule_keeps_its_activation(
  tmp_path,
):
  """Apply drops and re-registers the manifest schedule; nothing changed."""
  from types import SimpleNamespace

  from app import cron_activation, install

  scaffold = tmp_path / "init-cron-scaffold.sh"
  scaffold.write_text("#!/bin/sh\n")
  app = SimpleNamespace(id=42, slug="reflection", source_dir=str(tmp_path / "app"))
  state = tmp_path / "state"
  cron_activation.ensure_activation(
    state, "fetch.sh", "Europe/Belgrade", "30 2 * * *",
    datetime(2026, 12, 7, 1, 0, tzinfo=UTC),
  )

  with patch("app.install.CRON_SCAFFOLD", scaffold), \
       patch("app.install._drop_app_cron"), \
       patch("app.app_cron.register_cron"), \
       patch("app.app_cron.schedule_state_dir", lambda _id: state):
    install._sync_manifest_cron(
      app, {"schedule": {"default": "30 2 * * *", "job": "fetch.sh"}},
      True, False, [], "Europe/Belgrade",
    )

  assert cron_activation.activation(
    state, "fetch.sh", "Europe/Belgrade", "30 2 * * *",
  ) == datetime(2026, 12, 7, 1, 0, tzinfo=UTC)


def test_registering_without_an_activation_starts_one_now_not_at_the_declarations_age(
  tmp_path,
):
  """Reinstall or recovery: a retained declaration is not a running schedule."""
  from app import cron_activation

  app_dir = tmp_path / "reflection"
  app_dir.mkdir()
  state = tmp_path / "state"
  state.mkdir()
  (state / "init-cron.sh").write_text("old declaration")
  os.utime(state / "init-cron.sh", (0, 0))

  _register_zone_cron(tmp_path, app_dir, "Europe/Belgrade", "30 2 * * *")

  started = cron_activation.activation(
    state, "fetch.sh", "Europe/Belgrade", "30 2 * * *",
  )
  assert started is not None and started.year >= 2026


def test_a_failed_activation_write_leaves_the_previous_live_schedule_in_place(
  tmp_path,
):
  """A rejected edit must not have replaced the live entry first."""
  from app import app_cron

  app_dir = tmp_path / "reflection"
  app_dir.mkdir()
  scaffold = tmp_path / "init-cron-scaffold.sh"
  scaffold.write_text("#!/bin/bash\n")
  with patch.dict(os.environ, {"MOBIUS_ALLOW_TEST_CRON": "1"}), \
       patch("app.app_cron.subprocess.run") as run, \
       patch("app.app_cron._install_declared_entry") as install_entry, \
       patch("app.app_cron.schedule_state_dir", lambda _id: tmp_path / "state"), \
       patch("app.cron_activation.ensure_activation", side_effect=OSError("disk")), \
       pytest.raises(app_cron.CronDeclarationError):
    run.return_value = MagicMock(returncode=0, stderr="")
    app_cron.register_cron(
      "reflection", "* * * * *", app_dir / "fetch.sh", 42,
      timezone="Europe/Belgrade", zone_cron="30 2 * * *", scaffold=scaffold,
    )
  install_entry.assert_not_called()


def test_an_unreadable_activation_record_rejects_only_its_own_schedule(tmp_path):
  """A per-app error: reconciliation disables this entry, not everyone's cron."""
  from app import app_cron, cron_activation

  app_dir = tmp_path / "reflection"
  app_dir.mkdir()
  state = tmp_path / "state"
  (state / cron_activation.ACTIVATION_FILE).mkdir(parents=True)  # not a readable file
  scaffold = tmp_path / "init-cron-scaffold.sh"
  scaffold.write_text("#!/bin/bash\n")
  with patch.dict(os.environ, {"MOBIUS_ALLOW_TEST_CRON": "1"}), \
       patch("app.app_cron.subprocess.run") as run, \
       patch("app.app_cron._install_declared_entry") as install_entry, \
       patch("app.app_cron.schedule_state_dir", lambda _id: state), \
       pytest.raises(app_cron.CronDeclarationError):
    run.return_value = MagicMock(returncode=0, stderr="")
    app_cron.register_cron(
      "reflection", "* * * * *", app_dir / "fetch.sh", 42,
      timezone="Europe/Belgrade", zone_cron="30 2 * * *", scaffold=scaffold,
    )
  install_entry.assert_not_called()


def test_a_failed_live_write_leaves_no_activation_for_a_schedule_never_live(
  tmp_path,
):
  """Pending at 08:59, retried at 09:20: the retry must not claim 09:00."""
  from app import app_cron, cron_activation

  app_dir = tmp_path / "reflection"
  app_dir.mkdir()
  state = tmp_path / "state"
  scaffold = tmp_path / "init-cron-scaffold.sh"
  scaffold.write_text("#!/bin/bash\n")
  with patch.dict(os.environ, {"MOBIUS_ALLOW_TEST_CRON": "1"}), \
       patch("app.app_cron.subprocess.run") as run, \
       patch("app.app_cron._install_declared_entry", side_effect=OSError("crontab")), \
       patch("app.app_cron.schedule_state_dir", lambda _id: state), \
       pytest.raises(OSError):
    run.return_value = MagicMock(returncode=0, stderr="")
    app_cron.register_cron(
      "reflection", "* * * * *", app_dir / "fetch.sh", 42,
      timezone="Europe/Belgrade", zone_cron="30 2 * * *", scaffold=scaffold,
    )

  assert cron_activation.activation(
    state, "fetch.sh", "Europe/Belgrade", "30 2 * * *",
  ) is None


def test_a_failed_live_write_restores_the_previous_schedules_activation(tmp_path):
  from app import app_cron, cron_activation

  app_dir = tmp_path / "reflection"
  app_dir.mkdir()
  state = tmp_path / "state"
  earlier = datetime(2026, 12, 1, 8, 0, tzinfo=UTC)
  cron_activation.ensure_activation(
    state, "fetch.sh", "Europe/Belgrade", "30 2 * * *", earlier,
  )
  scaffold = tmp_path / "init-cron-scaffold.sh"
  scaffold.write_text("#!/bin/bash\n")
  with patch.dict(os.environ, {"MOBIUS_ALLOW_TEST_CRON": "1"}), \
       patch("app.app_cron.subprocess.run") as run, \
       patch("app.app_cron._install_declared_entry", side_effect=OSError("crontab")), \
       patch("app.app_cron.schedule_state_dir", lambda _id: state), \
       pytest.raises(OSError):
    run.return_value = MagicMock(returncode=0, stderr="")
    app_cron.register_cron(
      "reflection", "* * * * *", app_dir / "fetch.sh", 42,
      timezone="Europe/Belgrade", zone_cron="45 2 * * *", scaffold=scaffold,
    )

  assert cron_activation.activation(
    state, "fetch.sh", "Europe/Belgrade", "30 2 * * *",
  ) == earlier
  assert cron_activation.activation(
    state, "fetch.sh", "Europe/Belgrade", "45 2 * * *",
  ) is None


def test_register_cron_omits_app_id_when_none(tmp_path):
  """A self-contained job (hardcoded id) needs no app-id arg — the
  scaffold call stays 4 elements so the crontab command stays bare."""
  from app import app_cron

  app_dir = tmp_path / "selfcontained"
  app_dir.mkdir()
  job_path = app_dir / "job.sh"
  fake_scaffold = tmp_path / "init-cron-scaffold.sh"
  fake_scaffold.write_text("#!/bin/bash\n")

  with patch.dict(os.environ, {"MOBIUS_ALLOW_TEST_CRON": "1"}), \
       patch("app.app_cron.subprocess.run") as mock_run:
    mock_run.return_value = MagicMock(returncode=0, stderr="")
    app_cron.register_cron(
      "selfcontained", "0 6 * * *", job_path, scaffold=fake_scaffold,
    )

  assert mock_run.call_args.args[0] == [
    str(fake_scaffold), "selfcontained", "0 6 * * *", "job.sh",
  ]
  # With no app identity the scaffold still installs its own live entry.
  assert "MOBIUS_CRON_DECLARE_ONLY" not in mock_run.call_args.kwargs["env"]


def test_register_cron_refuses_real_subprocess_in_test_runtime(
  tmp_path, monkeypatch,
):
  """The Python boundary blocks the exact production-container pytest leak."""
  from app import app_cron

  fake_scaffold = tmp_path / "init-cron-scaffold.sh"
  fake_scaffold.write_text("#!/bin/sh\n")
  monkeypatch.delenv("MOBIUS_ALLOW_TEST_CRON", raising=False)

  with patch("app.app_cron.subprocess.run") as mock_run, \
       pytest.raises(app_cron.HTTPException) as exc:
    app_cron.register_cron(
      "memory", "30 5 * * *", tmp_path / "fetch.sh", 3,
      scaffold=fake_scaffold,
    )

  assert exc.value.status_code == 500
  assert "disabled in the test runtime" in exc.value.detail
  mock_run.assert_not_called()


def test_register_cron_timeout_is_infrastructure_failure(tmp_path):
  from app import app_cron

  scaffold = tmp_path / "init-cron-scaffold.sh"
  scaffold.write_text("#!/bin/sh\n")
  with patch.dict(os.environ, {"MOBIUS_ALLOW_TEST_CRON": "1"}), \
       patch(
         "app.app_cron.subprocess.run",
         side_effect=subprocess.TimeoutExpired([str(scaffold)], 30),
       ), \
       pytest.raises(app_cron.CronInfrastructureError):
    app_cron.register_cron(
      "memory", "0 5 * * *", tmp_path / "fetch.sh", 3,
      scaffold=scaffold,
    )


def test_unregister_cron_refuses_real_subprocess_in_test_runtime(
  tmp_path, monkeypatch,
):
  """Uninstall cleanup cannot rewrite a production crontab during pytest."""
  from app import install

  monkeypatch.delenv("MOBIUS_ALLOW_TEST_CRON", raising=False)
  with patch("app.install.subprocess.run") as mock_run:
    install._unregister_cron(tmp_path / "apps" / "memory")

  mock_run.assert_not_called()


def test_crontab_without_app_is_prefix_safe_and_preserves_header():
  """Deleting an app drops only its own crontab lines. The dir match
  carries a trailing slash so 'news' never strips 'news-2', and the
  non-job PATH= header is always kept."""
  from pathlib import Path
  from app import install

  crontab = (
    "PATH=/usr/local/bin:/usr/bin:/bin\n"
    "0 9 * * * /data/apps/news/fetch.sh 12\n"
    "0 10 * * * /data/apps/news-2/fetch.sh 42\n"
    "*/10 * * * * /data/apps/news/sync-cron.sh\n"
  )

  # Removing "news" keeps the PATH header AND every news-2 line.
  out = app_cron.crontab_without_app(crontab, Path("/data/apps/news"))
  assert out is not None
  assert "/data/apps/news/fetch.sh" not in out
  assert "/data/apps/news/sync-cron.sh" not in out
  assert "/data/apps/news-2/fetch.sh 42" in out      # prefix not clobbered
  assert "PATH=/usr/local/bin:/usr/bin:/bin" in out   # header preserved

  # Removing "news-2" leaves both news lines untouched.
  out2 = app_cron.crontab_without_app(crontab, Path("/data/apps/news-2"))
  assert out2 is not None
  assert "/data/apps/news-2/fetch.sh" not in out2
  assert "/data/apps/news/fetch.sh 12" in out2

  # An unrelated app whose ARGS merely reference the deleted app's dir is
  # NOT collateral — only the line whose COMMAND is under the dir is dropped.
  with_argref = (
    "0 9 * * * /data/apps/news/fetch.sh 12\n"
    "0 6 * * * /data/apps/agg/run.sh --feed /data/apps/news/headlines\n"
  )
  out3 = app_cron.crontab_without_app(with_argref, Path("/data/apps/news"))
  assert out3 is not None
  assert "/data/apps/news/fetch.sh" not in out3
  assert "/data/apps/agg/run.sh --feed /data/apps/news/headlines" in out3

  # No matching entry → None (caller skips the rewrite entirely).
  assert app_cron.crontab_without_app(crontab, Path("/data/apps/ghost")) is None

  # Removing the only entries yields an empty crontab (not None).
  single = "0 9 * * * /data/apps/solo/job.sh\n"
  assert app_cron.crontab_without_app(single, Path("/data/apps/solo")) == ""

  # Edge shapes: @shorthand schedules + inline VAR=val command prefixes are
  # cleaned; comments + env lines that merely contain the path are kept.
  edge = (
    "MAILTO=root\n"
    "# nightly /data/apps/news/fetch.sh — note, keep me\n"
    "@daily /data/apps/news/fetch.sh\n"
    "0 6 * * * TZ=UTC /data/apps/news/fetch.sh\n"
    "@reboot /data/apps/other/boot.sh\n"
  )
  out4 = app_cron.crontab_without_app(edge, Path("/data/apps/news"))
  assert out4 is not None
  assert "@daily /data/apps/news/fetch.sh" not in out4        # shorthand dropped
  assert "TZ=UTC /data/apps/news/fetch.sh" not in out4        # env-prefixed dropped
  assert "# nightly /data/apps/news/fetch.sh" in out4          # comment kept
  assert "MAILTO=root" in out4                                 # env line kept
  assert "@reboot /data/apps/other/boot.sh" in out4           # other app kept


def test_install_validates_required_fields(client, auth, bypass_url_validation):
  """Missing id / version / description / entry → 400 with field names."""
  bad = {"name": "no fields"}
  base = "https://x.test/"
  responses = {base + "mobius.json": (200, json.dumps(bad).encode())}
  with patch(
    "app.install.httpx.AsyncClient",
    side_effect=_fake_async_client(responses),
  ):
    r = client.post("/api/apps/install", headers=auth, json={
      "manifest_url": base + "mobius.json",
    })
  assert r.status_code == 400
  detail = r.json()["detail"]
  for field in ("id", "version", "description", "entry"):
    assert field in detail


def test_install_update_path_in_place(client, auth, bypass_url_validation):
  """Second install of the same manifest_url PATCHes the existing app:
  same row, fresh jsx_source, preserved user data in seeds. Identity
  is keyed on manifest_url (the URL the app was installed from), so
  the two installs must use the same URL to land on the update path."""
  base = "https://x.test/repo/"
  responses_v1 = {
    base + "mobius.json": (200, json.dumps({
      **MANIFEST_NEWS, "version": "1.0.0",
    }).encode()),
    base + "index.jsx": (200, JSX.encode()),
    base + "icon.png": (200, _png_bytes()),
    base + "prompt.md": (200, b"v1 prompt"),
    base + "fetch.sh": (200, b""),
  }
  with patch(
    "app.install.httpx.AsyncClient",
    side_effect=_fake_async_client(responses_v1),
  ):
    r1 = client.post("/api/apps/install", headers=auth, json={
      "manifest_url": base + "mobius.json",
    })
  assert r1.status_code == 201
  v1_id = r1.json()["id"]
  v1_generation = r1.json()["storage_generation"]

  # User edits the prompt seed before the update lands.
  data_dir = Path(get_settings().data_dir)
  user_prompt_path = data_dir / "apps" / str(v1_id) / "prompt.md"
  user_prompt_path.write_text("USER EDITED")

  jsx_v2 = JSX.replace("ok", "ok v2")
  responses_v2 = {
    base + "mobius.json": (200, json.dumps({
      **MANIFEST_NEWS, "version": "1.2.0",
    }).encode()),
    base + "index.jsx": (200, jsx_v2.encode()),
    base + "icon.png": (200, _png_bytes()),
    base + "prompt.md": (200, b"v2 default prompt"),  # should NOT clobber
    base + "fetch.sh": (200, b""),
  }
  with patch(
    "app.install.httpx.AsyncClient",
    side_effect=_fake_async_client(responses_v2),
  ):
    r2 = client.post("/api/apps/install", headers=auth, json={
      "manifest_url": base + "mobius.json",
    })
  assert r2.status_code == 201, r2.text
  payload = r2.json()
  assert payload["mode"] == "update"
  assert payload["version"] == "1.2.0"
  assert payload["id"] == v1_id  # same row, not a duplicate
  assert payload["storage_generation"] == v1_generation
  # User's edit is preserved
  assert user_prompt_path.read_text() == "USER EDITED"
  # JSX got refreshed in source_dir
  jsx_file = data_dir / "apps" / "test-news" / "index.jsx"
  assert jsx_file.read_text() == jsx_v2


def test_store_update_removes_package_icon_without_erasing_owner_override(
  client, auth, db, bypass_url_validation,
):
  """Manifest artwork and home-screen customization have distinct owners."""
  from app import icon_assets, models
  from PIL import Image

  base = "https://icons.test/repo/"
  manifest_v1 = {
    "id": "icon-ownership",
    "name": "Icon Ownership",
    "version": "1.0.0",
    "description": "Icon lifecycle test.",
    "entry": "index.jsx",
    "icon": "icon.png",
    "permissions": {},
    "runtime": {"imports": ["react"], "esm_deps": []},
  }
  with patch(
    "app.install.httpx.AsyncClient",
    side_effect=_fake_async_client({
      base + "mobius.json": (200, json.dumps(manifest_v1).encode()),
      base + "index.jsx": (200, JSX.encode()),
      base + "icon.png": (200, _png_bytes()),
    }),
  ):
    installed = client.post(
      "/api/apps/install", headers=auth,
      json={"manifest_url": base + "mobius.json"},
    )
  assert installed.status_code == 201, installed.text
  app_id = installed.json()["id"]

  override_raw = io.BytesIO()
  Image.new("RGB", (24, 18), (230, 70, 90)).save(
    override_raw, format="PNG",
  )
  expected_override = icon_assets.normalize_icon(override_raw.getvalue())
  overridden = client.put(
    f"/api/apps/{app_id}/icon", content=override_raw.getvalue(), headers=auth,
  )
  assert overridden.status_code == 204, overridden.text

  manifest_v2 = {**manifest_v1, "version": "2.0.0", "icon": None}
  with patch(
    "app.install.httpx.AsyncClient",
    side_effect=_fake_async_client({
      base + "mobius.json": (200, json.dumps(manifest_v2).encode()),
      base + "index.jsx": (200, JSX.encode()),
    }),
  ):
    updated = client.post(
      "/api/apps/install", headers=auth,
      json={"manifest_url": base + "mobius.json"},
    )

  assert updated.status_code == 201, updated.text
  assert updated.json()["mode"] == "update"
  row = db.query(models.App).populate_existing().filter_by(id=app_id).one()
  assert row.icon_png is None
  assert row.icon_override_png == expected_override
  assert client.get(f"/api/apps/{app_id}/icon").content == expected_override

  reset = client.put(f"/api/apps/{app_id}/icon", content=b"", headers=auth)
  assert reset.status_code == 204, reset.text
  assert client.get(f"/api/apps/{app_id}/icon").status_code == 404


















def test_derive_repo_ref_from_raw_github_manifest_url():
  from app.install import _derive_repo_ref

  assert _derive_repo_ref(
    "https://raw.githubusercontent.com/acme/widgets/main/mobius.json"
  ) == ("https://github.com/acme/widgets.git", "main")


@pytest.mark.parametrize("address", [
  "https://raw.githubusercontent.com/example/app/main/mobius.json",
  "https://raw.githubusercontent.com/example/app/main#manifest-id=app",
])
def test_stored_address_preserves_git_clone_eligibility(address):
  assert install._derive_repo_ref(address) == ("https://github.com/example/app.git", "main")


def test_derive_repo_ref_returns_none_for_non_github_and_inline():
  from app.install import _derive_repo_ref

  assert _derive_repo_ref(
    "https://example.test/acme/widgets/main/mobius.json"
  ) is None
  assert _derive_repo_ref("inline-manifest") is None


def test_derive_repo_ref_only_root_manifest_single_segment_ref():
  """Only the canonical root-manifest / single-segment-ref shape clones.

  A subdir-hosted manifest or a slash-containing branch would make a greedy
  parse clone the wrong tree (repo root at a mis-read ref), so both must fall
  back to None (synthetic install), and a leading-dash ref is rejected so it
  can't reach git as an option."""
  from app.install import _derive_repo_ref

  # subdir-hosted manifest — clone would get the wrong index.jsx
  assert _derive_repo_ref(
    "https://raw.githubusercontent.com/acme/widgets/main/pkg/mobius.json"
  ) is None
  # slash-containing branch — greedy parts[:3] would mis-read ref as "feature"
  assert _derive_repo_ref(
    "https://raw.githubusercontent.com/acme/widgets/feature/x/mobius.json"
  ) is None
  # too few segments (no manifest file)
  assert _derive_repo_ref(
    "https://raw.githubusercontent.com/acme/widgets/main"
  ) is None
  # leading-dash ref (defense-in-depth: git would read it as an option)
  assert _derive_repo_ref(
    "https://raw.githubusercontent.com/acme/widgets/-x/mobius.json"
  ) is None


def test_commit_pinned_install_clones_exact_reviewed_commit(
  client, auth, tmp_path, bypass_url_validation,
):
  """A commit-pinned install is a real clone fixed to the reviewed commit."""
  pinned_jsx = "export default function App() { return <div>pinned git</div> }"
  manifest = {
    "id": "pinned-fetch",
    "name": "Pinned Fetch",
    "version": "1.0.0",
    "description": "Immutable fetched-source install",
    "entry": "index.jsx",
    "permissions": {"cross_app_access": "none", "share_with_apps": "none"},
  }
  work, bare, commit = _make_clone_fixture(
    tmp_path, pinned_jsx, "export const cards = ['pinned']", manifest,
  )
  _push_clone_fixture(
    work, bare,
    "export default function App() { return <div>later tip</div> }",
    "export const cards = ['later']",
  )
  base = f"https://raw.githubusercontent.com/acme/pinned/{commit}/"
  responses = {
    base + "mobius.json": (200, json.dumps(manifest).encode()),
    base + "index.jsx": (200, pinned_jsx.encode()),
  }
  with patch(
    "app.install.httpx.AsyncClient",
    side_effect=_fake_async_client(responses),
  ), patch(
    "app.install._derive_repo_ref", return_value=(bare.as_uri(), commit),
  ):
    response = client.post("/api/apps/install", headers=auth, json={
      "manifest_url": base + "mobius.json",
    })

  assert response.status_code == 201, response.text
  source_dir = Path(get_settings().data_dir) / "apps" / "pinned-fetch"
  assert (source_dir / "index.jsx").read_text(encoding="utf-8") == pinned_jsx
  assert app_git.is_repo(source_dir)
  assert app_git.origin_url(source_dir) == bare.as_uri()
  assert app_git.head_sha(source_dir, "main") == commit
  assert app_git.head_sha(source_dir, "upstream") == commit



def test_git_clone_timeout_reads_as_a_timeout_not_a_missing_source(
  client, auth, db, bypass_url_validation,
):
  base = "https://raw.githubusercontent.com/acme/slow-git/main/"
  manifest = {
    "id": "slow-git", "name": "Slow Git", "version": "1.0.0",
    "description": "Git lineage is required", "entry": "index.jsx",
  }
  responses = {
    base + "mobius.json": (200, json.dumps(manifest).encode()),
    base + "index.jsx": (200, JSX.encode()),
  }
  with patch(
    "app.install.httpx.AsyncClient", side_effect=_fake_async_client(responses),
  ), patch(
    "app.install.app_git.stage_clone",
    side_effect=app_git.GitTransferTimeout("it ran longer than 600 seconds"),
  ):
    failed = client.post("/api/apps/install", headers=auth, json={
      "manifest_url": base + "mobius.json",
    })
  assert failed.status_code == 409, failed.text
  detail = failed.json()["detail"]
  assert detail["code"] == "git_transfer_timeout"
  assert "timed out: it ran longer than 600 seconds" in detail["message"]
  assert "Nothing was installed." in detail["message"]
  assert db.query(models.App).filter_by(slug="slow-git").first() is None


def test_known_git_origin_clone_failure_rolls_back_instead_of_importing_http(
  client, auth, db, tmp_path, bypass_url_validation,
):
  """A transient clone failure must not permanently disconnect update history."""
  base = "https://raw.githubusercontent.com/acme/required-git/main/"
  manifest = {
    "id": "required-git", "name": "Required Git", "version": "1.0.0",
    "description": "Git lineage is required", "entry": "index.jsx",
  }
  responses = {
    base + "mobius.json": (200, json.dumps(manifest).encode()),
    base + "index.jsx": (200, JSX.encode()),
  }
  with patch(
    "app.install.httpx.AsyncClient", side_effect=_fake_async_client(responses),
  ), patch(
    "app.install.app_git.stage_clone",
    side_effect=app_git.GitTransferFailed("Could not resolve host"),
  ):
    failed = client.post("/api/apps/install", headers=auth, json={
      "manifest_url": base + "mobius.json",
    })
  assert failed.status_code == 409, failed.text
  assert failed.json()["detail"]["code"] == "git_install_unavailable"
  assert failed.json()["detail"]["retryable"] is True
  assert "Retry when its source is available" in failed.json()["detail"]["message"]
  assert db.query(models.App).filter_by(slug="required-git").first() is None
  source_dir = Path(get_settings().data_dir) / "apps" / "required-git"
  assert not source_dir.exists()

  _, bare, commit = _make_clone_fixture(
    tmp_path, JSX, "export const cards = []", manifest,
  )
  with patch(
    "app.install.httpx.AsyncClient", side_effect=_fake_async_client(responses),
  ), patch("app.install._derive_repo_ref", return_value=(bare.as_uri(), "main")):
    retry = client.post("/api/apps/install", headers=auth, json={
      "manifest_url": base + "mobius.json",
    })
  assert retry.status_code == 201, retry.text
  assert app_git.origin_url(source_dir) == bare.as_uri()
  assert app_git.head_sha(source_dir, "upstream") == commit


def test_root_manifest_not_named_mobius_json_installs_over_http(
  client, auth, db, bypass_url_validation,
):
  """A Git package is read from its root mobius.json, so a root manifest with
  another name is imported over HTTP rather than cloned."""
  base = "https://raw.githubusercontent.com/acme/other-name/main/"
  manifest = {
    "id": "other-name", "name": "Other Name", "version": "1.0.0",
    "description": "Root manifest named app.json", "entry": "index.jsx",
  }
  assert install._derive_repo_ref(base + "app.json") is None
  responses = {
    base + "app.json": (200, json.dumps(manifest).encode()),
    base + "index.jsx": (200, JSX.encode()),
  }
  with patch(
    "app.install.httpx.AsyncClient", side_effect=_fake_async_client(responses),
  ), patch(
    "app.install.app_git.stage_clone",
    side_effect=AssertionError("a non-mobius.json manifest must not be cloned"),
  ):
    response = client.post("/api/apps/install", headers=auth, json={
      "manifest_url": base + "app.json",
    })
  assert response.status_code == 201, response.text
  source_dir = Path(get_settings().data_dir) / "apps" / "other-name"
  assert (source_dir / "index.jsx").read_text() == JSX


def test_install_refuses_both_a_manifest_url_and_an_inline_manifest(
  client, auth, db, bypass_url_validation,
):
  base = "https://raw.githubusercontent.com/acme/both/main/"
  manifest = {
    "id": "both", "name": "Both", "version": "1.0.0",
    "description": "Two sources", "entry": "index.jsx",
  }
  with patch(
    "app.install.app_git.stage_clone",
    side_effect=AssertionError("refused before any transfer"),
  ):
    response = client.post("/api/apps/install", headers=auth, json={
      "manifest_url": base + "mobius.json", "manifest": manifest,
      "raw_base": base,
    })
  assert response.status_code == 400, response.text
  assert "exactly one" in response.json()["detail"]
  assert db.query(models.App).filter_by(slug="both").first() is None


def test_clone_failure_on_a_full_disk_is_not_retryable(
  client, auth, db, bypass_url_validation,
):
  """Only a transient failure is marked retryable; a full disk fails again."""
  import errno

  base = "https://raw.githubusercontent.com/acme/full-disk/main/"
  manifest = {
    "id": "full-disk", "name": "Full Disk", "version": "1.0.0",
    "description": "Staging fails locally", "entry": "index.jsx",
  }
  responses = {
    base + "mobius.json": (200, json.dumps(manifest).encode()),
    base + "index.jsx": (200, JSX.encode()),
  }
  with patch(
    "app.install.httpx.AsyncClient", side_effect=_fake_async_client(responses),
  ), patch(
    "app.install.app_git.stage_clone",
    side_effect=OSError(errno.ENOSPC, "No space left on device"),
  ):
    failed = client.post("/api/apps/install", headers=auth, json={
      "manifest_url": base + "mobius.json",
    })
  assert failed.status_code == 409, failed.text
  assert failed.json()["detail"]["code"] == "git_install_unavailable"
  assert failed.json()["detail"]["retryable"] is False
  assert db.query(models.App).filter_by(slug="full-disk").first() is None


def test_fresh_clone_cannot_replace_owner_reviewed_source(
  client, auth, db, tmp_path, bypass_url_validation,
):
  from app import install
  base = "https://raw.githubusercontent.com/acme/reviewed/main/"
  manifest = {
    "id": "reviewed", "name": "Reviewed", "version": "1.0.0",
    "description": "Reviewed source is binding", "entry": "index.jsx",
  }
  _, bare, commit = _make_clone_fixture(
    tmp_path, JSX.replace("ok", "unreviewed change"), "export const cards = []",
    manifest,
  )
  digest = install.package_content_digest(
    manifest=manifest, entry_bytes=JSX.encode(), bundled_job=None, source_files={},
    icon_processed=None, static_assets={}, seeds={},
  )
  responses = {
    base + "mobius.json": (200, json.dumps(manifest).encode()),
    base + "index.jsx": (200, JSX.encode()),
  }
  with patch("app.install.httpx.AsyncClient", side_effect=_fake_async_client(responses)), patch(
    "app.install._derive_repo_ref", return_value=(bare.as_uri(), commit),
  ):
    response = client.post("/api/apps/install", headers=auth, json={
      "manifest_url": base + "mobius.json", "reviewed_source_digest": digest,
    })
  # The package is read from the clone itself, so the reviewed digest binds
  # the exact bytes that would be adopted.
  assert response.status_code == 409, response.text
  assert response.json()["detail"]["code"] == "update_changed"
  assert db.query(models.App).filter_by(slug="reviewed").first() is None
  assert not (Path(get_settings().data_dir) / "apps" / "reviewed").exists()


def test_cancelled_install_rolls_back_only_after_its_git_worker_exits(
  db, tmp_path, monkeypatch, bypass_url_validation, caplog,
):
  from app import install

  base = "https://raw.githubusercontent.com/acme/cancelled/main/"
  manifest = {
    "id": "cancelled", "name": "Cancelled", "version": "1.0.0",
    "description": "Cancelled mid-install", "entry": "index.jsx",
  }
  _, bare, commit = _make_clone_fixture(
    tmp_path, JSX, "export const cards = []", manifest,
  )
  responses = {
    base + "mobius.json": (200, json.dumps(manifest).encode()),
    base + "index.jsx": (200, JSX.encode()),
  }
  source_dir = Path(get_settings().data_dir) / "apps" / "cancelled"
  monkeypatch.setattr(
    install.httpx, "AsyncClient", MagicMock(side_effect=_fake_async_client(responses)),
  )
  monkeypatch.setattr(install, "_derive_repo_ref", lambda url: (bare.as_uri(), commit))

  async def cancelled_install():
    prepared = await install.prepare_package(base + "mobius.json")
    try:
      await install.install_from_manifest(
        db, manifest_url=base + "mobius.json", manifest=None, raw_base=None,
        prepared=prepared,
      )
    finally:
      git_transfers.discard_staged(prepared.staged_clone)

  def refused():
    raise HTTPException(409, "The adopted clone cannot be committed.")

  caplog.set_level(logging.INFO, logger="mobius.settled")
  assert_cancellation_drains_worker_under_lock(
    _source_lock(source_dir), cancelled_install, monkeypatch,
    install.app_git, "commit_local",
    while_blocked=lambda: source_dir.is_dir(), then=refused,
  )
  db.expire_all()
  assert db.query(models.App).filter_by(slug="cancelled").first() is None
  assert not source_dir.exists()
  # The pass's own refusal is not lost behind the caller's cancellation, but
  # an expected, rolled-back refusal is not reported as an error either.
  assert "refused after its caller was cancelled" in caplog.text
  assert not [record for record in caplog.records if record.levelno >= logging.ERROR]


def test_update_dropping_schedule_unregisters_orphan_cron(
    client, auth, bypass_url_validation):
  """Recurring → on-demand migration must converge cron state, not just add.

  Install v1 with `schedule.default` (a crontab line + init-cron.sh on disk),
  then update to a manifest that DROPS `schedule.default`. The old crontab
  entry and the replayable init-cron.sh must be gone — otherwise the boot
  replay resurrects a dead job every restart (card 099). The autouse
  scaffold-bypass keeps the install off the real crontab, so we drop a stub
  init-cron.sh in by hand (as the real scaffold would have) and spy on
  _unregister_cron to confirm the update tears the live entry down too."""
  base = "https://x.test/repo-drop/"
  responses_v1 = {
    base + "mobius.json": (200, json.dumps({
      **MANIFEST_NEWS, "version": "1.0.0",
    }).encode()),
    base + "index.jsx": (200, JSX.encode()),
    base + "icon.png": (200, _png_bytes()),
    base + "prompt.md": (200, b"v1 prompt"),
    base + "fetch.sh": (200, b""),
  }
  with patch(
    "app.install.httpx.AsyncClient",
    side_effect=_fake_async_client(responses_v1),
  ):
    r1 = client.post("/api/apps/install", headers=auth, json={
      "manifest_url": base + "mobius.json",
    })
  assert r1.status_code == 201
  v1_id = r1.json()["id"]
  assert r1.json()["version"] == "1.0.0"

  # Stand in for the crontab line the real scaffold would have written.
  data_dir = Path(get_settings().data_dir)
  source_dir = data_dir / "apps" / "test-news"
  init_cron = source_dir / "init-cron.sh"
  init_cron.write_text("#!/bin/bash\nexit 0\n")

  # v2 drops `schedule.default` entirely (becomes on-demand-only): the
  # crontab entry registered for v1 is now an orphan.
  manifest_v2 = {
    **MANIFEST_NEWS,
    "version": "2.0.0",
    "schedule": {"job": "fetch.sh"},  # no `default`
  }
  responses_v2 = {
    base + "mobius.json": (200, json.dumps(manifest_v2).encode()),
    base + "index.jsx": (200, JSX.encode()),
    base + "icon.png": (200, _png_bytes()),
    base + "prompt.md": (200, b"v2 prompt"),
    base + "fetch.sh": (200, b""),
  }
  with patch(
    "app.install.httpx.AsyncClient",
    side_effect=_fake_async_client(responses_v2),
  ), patch("app.install._unregister_cron") as mock_unregister:
    r2 = client.post("/api/apps/install", headers=auth, json={
      "manifest_url": base + "mobius.json",
    })
  assert r2.status_code == 201, r2.text
  assert r2.json()["mode"] == "update"
  assert r2.json()["id"] == v1_id

  # Live crontab line dropped for THIS app's source dir.
  assert mock_unregister.called, "update never unregistered the v1 cron"
  assert mock_unregister.call_args.args[0] == source_dir
  # The replayable init-cron.sh is gone so boot replay can't resurrect it.
  assert not init_cron.exists()




def test_update_keeping_schedule_still_registers_cron(
    client, auth, bypass_url_validation):
  """The drop-then-maybe-reregister convergence must NOT regress the common
  case: an update that still declares `schedule.default` re-registers cron
  (the scaffold-bypass routes that through the cron-pending sentinel/warning,
  the same observable signal the fresh-install test asserts on)."""
  base = "https://x.test/repo-keep/"
  responses = {
    base + "mobius.json": (200, json.dumps({
      **MANIFEST_NEWS, "version": "1.0.0",
    }).encode()),
    base + "index.jsx": (200, JSX.encode()),
    base + "icon.png": (200, _png_bytes()),
    base + "prompt.md": (200, b"prompt"),
    base + "fetch.sh": (200, b""),
  }
  with patch(
    "app.install.httpx.AsyncClient",
    side_effect=_fake_async_client(responses),
  ):
    r1 = client.post("/api/apps/install", headers=auth, json={
      "manifest_url": base + "mobius.json",
    })
  assert r1.status_code == 201
  v1_id = r1.json()["id"]

  responses_v2 = {
    base + "mobius.json": (200, json.dumps({
      **MANIFEST_NEWS, "version": "2.0.0",  # schedule.default kept
    }).encode()),
    base + "index.jsx": (200, JSX.encode()),
    base + "icon.png": (200, _png_bytes()),
    base + "prompt.md": (200, b"prompt v2"),
    base + "fetch.sh": (200, b""),
  }
  with patch(
    "app.install.httpx.AsyncClient",
    side_effect=_fake_async_client(responses_v2),
  ):
    r2 = client.post("/api/apps/install", headers=auth, json={
      "manifest_url": base + "mobius.json",
    })
  assert r2.status_code == 201, r2.text
  payload = r2.json()
  assert payload["mode"] == "update"
  assert payload["id"] == v1_id
  # Schedule still declared → cron re-registration attempted (warning under
  # the test scaffold-bypass).
  assert any("cron" in w for w in payload["warnings"])


def _schedule_store_responses(base: str, manifest: dict) -> dict:
  return {
    base + "mobius.json": (200, json.dumps(manifest).encode()),
    base + "index.jsx": (200, JSX.encode()),
    base + "icon.png": (200, _png_bytes()),
    base + "prompt.md": (200, b"prompt"),
    base + "fetch.sh": (200, b""),
  }


def _install_from_store(client, auth, base: str, manifest: dict):
  with patch(
    "app.install.httpx.AsyncClient",
    side_effect=_fake_async_client(_schedule_store_responses(base, manifest)),
  ):
    response = client.post("/api/apps/install", headers=auth, json={
      "manifest_url": base + "mobius.json",
    })
  assert response.status_code == 201, response.text
  return response.json()


@pytest.fixture
def recorded_cron(tmp_path):
  """Run manifest cron sync with a present scaffold, recording each call."""
  scaffold = tmp_path / "init-cron-scaffold.sh"
  scaffold.write_text("#!/bin/sh\n")
  calls = []

  def fake_register(slug, expr, job_path, app_id=None, timezone=None,
                    zone_cron=None, *, scaffold=None):
    calls.append((expr, job_path.name, timezone, zone_cron))

  with patch("app.install.CRON_SCAFFOLD", scaffold), \
       patch("app.app_cron.register_cron", fake_register), \
       patch("app.cron_tz.server_timezone_name", lambda: "UTC"), \
       patch("app.install._drop_app_cron") as drop:
    yield calls, drop


def test_daily_default_without_owner_timezone_keeps_server_time(
  client, auth, bypass_url_validation, recorded_cron,
):
  calls, _drop = recorded_cron

  _install_from_store(client, auth, "https://x.test/repo-utc/", MANIFEST_NEWS)

  assert calls == [("0 10 * * *", "fetch.sh", None, None)]


def test_store_schedule_follows_owner_timezone_and_keeps_owner_choice(
  client, auth, bypass_url_validation, recorded_cron,
):
  calls, drop = recorded_cron
  base = "https://x.test/repo-owner-tz/"
  assert client.put(
    "/api/owner/timezone", json={"timezone": "Asia/Tokyo"}, headers=auth,
  ).status_code == 200

  app_id = _install_from_store(client, auth, base, MANIFEST_NEWS)["id"]
  assert calls[-1] == ("* * * * *", "fetch.sh", "Asia/Tokyo", "0 10 * * *")

  chosen = client.post(
    f"/api/apps/{app_id}/schedule",
    json={"cron": "15 7 * * *", "job": "fetch.sh",
          "timezone": "America/New_York"},
    headers=auth,
  )
  assert chosen.status_code == 200, chosen.text

  _install_from_store(client, auth, base, {**MANIFEST_NEWS, "version": "2.0.0"})
  assert calls[-1] == (
    "* * * * *", "fetch.sh", "America/New_York", "15 7 * * *",
  )
  drop.assert_not_called()

  registrations = len(calls)
  _install_from_store(client, auth, base, {
    **MANIFEST_NEWS, "version": "3.0.0", "schedule": {"job": "fetch.sh"},
  })
  drop.assert_called_once()
  assert len(calls) == registrations
  from app import app_cron
  assert not (app_cron.schedule_state_dir(app_id) / "choice.json").exists()


def test_owner_timezone_reported_after_install_moves_only_manifest_defaults(
  client, auth, bypass_url_validation, recorded_cron,
):
  from app import app_cron

  calls, _drop = recorded_cron
  news = _install_from_store(
    client, auth, "https://x.test/repo-late-tz/", MANIFEST_NEWS,
  )["id"]
  chosen = _install_from_store(client, auth, "https://x.test/repo-chosen/", {
    **MANIFEST_NEWS, "id": "test-chosen", "name": "Chosen",
  })["id"]
  assert client.post(
    f"/api/apps/{chosen}/schedule",
    json={"cron": "15 7 * * *", "job": "fetch.sh", "timezone": "Europe/Oslo"},
    headers=auth,
  ).status_code == 200
  assert calls[0] == ("0 10 * * *", "fetch.sh", None, None)
  before = len(calls)

  def report(zone):
    assert client.put(
      "/api/owner/timezone", json={"timezone": zone}, headers=auth,
    ).status_code == 200

  report("Asia/Tokyo")
  assert calls[before:] == [
    ("* * * * *", "fetch.sh", "Asia/Tokyo", "0 10 * * *"),
  ]
  assert app_cron.read_schedule_choice(news).timezone == "Asia/Tokyo"

  report("Asia/Tokyo")
  assert len(calls) == before + 1

  report("Europe/Belgrade")
  assert calls[-1] == ("* * * * *", "fetch.sh", "Europe/Belgrade", "0 10 * * *")
  assert len(calls) == before + 2
  assert app_cron.read_schedule_choice(chosen).timezone == "Europe/Oslo"


def test_failed_zone_move_is_retried_by_the_next_report(
  client, auth, bypass_url_validation, recorded_cron,
):
  from app import app_cron

  calls, _drop = recorded_cron
  app_id = _install_from_store(
    client, auth, "https://x.test/repo-retry-tz/", MANIFEST_NEWS,
  )["id"]

  def crontab_down(*args, **kwargs):
    raise app_cron.CronInfrastructureError(500, "crontab unavailable")

  with patch("app.app_cron.register_cron", crontab_down):
    assert client.put(
      "/api/owner/timezone", json={"timezone": "Asia/Tokyo"}, headers=auth,
    ).status_code == 200
  assert app_cron.read_schedule_choice(app_id).timezone is None

  assert client.put(
    "/api/owner/timezone", json={"timezone": "Asia/Tokyo"}, headers=auth,
  ).status_code == 200
  assert calls[-1] == ("* * * * *", "fetch.sh", "Asia/Tokyo", "0 10 * * *")


def test_weekday_default_follows_owner_timezone(
  client, auth, bypass_url_validation, recorded_cron,
):
  calls, _drop = recorded_cron
  assert client.put(
    "/api/owner/timezone", json={"timezone": "Asia/Tokyo"}, headers=auth,
  ).status_code == 200

  _install_from_store(client, auth, "https://x.test/repo-weekday/", {
    **MANIFEST_NEWS,
    "schedule": {"default": "0 9 * * 1-5", "job": "fetch.sh"},
  })

  assert calls == [("* * * * *", "fetch.sh", "Asia/Tokyo", "0 9 * * 1-5")]


def test_schedule_is_never_registered_without_its_recorded_choice(
  client, auth, bypass_url_validation, recorded_cron,
):
  calls, _drop = recorded_cron

  def lost_write(app_id, choice):
    raise OSError("disk full")

  with patch("app.app_cron.record_schedule_choice", lost_write):
    body = _install_from_store(
      client, auth, "https://x.test/repo-lost-choice/", MANIFEST_NEWS,
    )

  assert calls == []
  assert any("disk full" in warning for warning in body["warnings"])


def test_installed_version_persisted_in_app_list(
  client, auth, bypass_url_validation,
):
  """The installed manifest version is persisted on the App row and
  surfaced by GET /api/apps/ (AppOut.version) — not just echoed once in
  the install response. This is what lets the store read the installed
  version of ANY app (agent-installed, pre-seeded, out-of-band), not
  only the ones it installed through its own UI; an update re-stamps it."""
  base = "https://x.test/versioned/"

  def responses(version, jsx):
    return {
      base + "mobius.json": (200, json.dumps({
        **MANIFEST_NEWS, "version": version,
      }).encode()),
      base + "index.jsx": (200, jsx.encode()),
      base + "icon.png": (200, _png_bytes()),
      base + "prompt.md": (200, b"p"),
      base + "fetch.sh": (200, b""),
    }

  with patch(
    "app.install.httpx.AsyncClient",
    side_effect=_fake_async_client(responses("1.0.0", JSX)),
  ):
    r = client.post("/api/apps/install", headers=auth, json={
      "manifest_url": base + "mobius.json",
    })
  assert r.status_code == 201, r.text
  app_id = r.json()["id"]

  # The fix: GET /api/apps/ carries the installed version. Before this,
  # AppOut had no version field and the store read "unknown".
  listed = client.get("/api/apps/", headers=auth).json()
  row = next(a for a in listed if a["id"] == app_id)
  assert row["version"] == "1.0.0"

  # An update re-stamps the row's version so update-detection stays honest.
  with patch(
    "app.install.httpx.AsyncClient",
    side_effect=_fake_async_client(responses("1.3.0", JSX.replace("ok", "ok2"))),
  ):
    client.post("/api/apps/install", headers=auth, json={
      "manifest_url": base + "mobius.json",
    })
  row2 = next(
    a for a in client.get("/api/apps/", headers=auth).json()
    if a["id"] == app_id
  )
  assert row2["version"] == "1.3.0"


def test_install_same_manifest_via_url_and_inline_matches(
  client, auth, bypass_url_validation,
):
  """Same app installed twice — once via `manifest_url` pointing at
  `.../mobius.json`, once via inline `manifest` + `raw_base` — must
  collapse onto a single App row. The two paths used to write
  visibly different strings into `App.manifest_url` (literal URL vs
  synthesized `<base>#manifest-id=<id>`), so the re-install lookup
  missed and produced a duplicate. The canonicaliser now folds both
  into the same identity key."""
  base = "https://x.test/dup/"
  manifest = {**MANIFEST_NEWS, "id": "dup-target"}
  responses = {
    base + "mobius.json": (200, json.dumps(manifest).encode()),
    base + "index.jsx": (200, JSX.encode()),
    base + "icon.png": (200, _png_bytes()),
    base + "prompt.md": (200, PROMPT.encode()),
    base + "fetch.sh": (200, b""),
  }

  # First install: URL form.
  with patch(
    "app.install.httpx.AsyncClient",
    side_effect=_fake_async_client(responses),
  ):
    r1 = client.post("/api/apps/install", headers=auth, json={
      "manifest_url": base + "mobius.json",
    })
  assert r1.status_code == 201, r1.text
  assert r1.json()["mode"] == "install"
  first_id = r1.json()["id"]

  # Second install: inline form pointing at the same base. The
  # canonicaliser must recognise these as the same app.
  with patch(
    "app.install.httpx.AsyncClient",
    side_effect=_fake_async_client(responses),
  ):
    r2 = client.post("/api/apps/install", headers=auth, json={
      "manifest": manifest,
      "raw_base": base,
    })
  assert r2.status_code == 201, r2.text
  payload = r2.json()
  assert payload["mode"] == "update", (
    "Re-installing the same manifest via inline + raw_base should "
    "update the existing row, not create a duplicate."
  )
  assert payload["id"] == first_id


def test_install_rolls_back_on_compile_failure(client, auth, bypass_url_validation):
  """Bad JSX → compile fails → no App row, no source_dir, no seeds."""
  base = "https://x.test/bad/"
  bad_jsx = "this is not valid JSX <<>>"
  responses = {
    base + "mobius.json": (200, json.dumps({
      **MANIFEST_NEWS, "id": "rollback-target",
    }).encode()),
    base + "index.jsx": (200, bad_jsx.encode()),
    base + "icon.png": (200, _png_bytes()),
    base + "prompt.md": (200, PROMPT.encode()),
    base + "fetch.sh": (200, b""),
  }
  with patch(
    "app.install.httpx.AsyncClient",
    side_effect=_fake_async_client(responses),
  ):
    r = client.post("/api/apps/install", headers=auth, json={
      "manifest_url": base + "mobius.json",
    })
  assert r.status_code in (422, 500)
  # No app row, no source_dir
  data_dir = Path(get_settings().data_dir)
  assert not (data_dir / "apps" / "rollback-target" / "index.jsx").exists()
  list_r = client.get("/api/apps/", headers=auth)
  slugs = [a["slug"] for a in list_r.json()]
  assert "rollback-target" not in slugs


def test_install_reports_a_stalled_build_as_structured_environment_503(
  client, auth, bypass_url_validation,
):
  """A stalled build is not a compile failure: same refusal shape as apply."""
  from app.app_compile_contract import RolldownStalled

  base = "https://x.test/stalled/"
  responses = {
    base + "mobius.json": (200, json.dumps({
      **MANIFEST_NEWS, "id": "stalled-target",
    }).encode()),
    base + "index.jsx": (200, JSX.encode()),
    base + "icon.png": (200, _png_bytes()),
    base + "prompt.md": (200, PROMPT.encode()),
    base + "fetch.sh": (200, b""),
  }

  async def stalled(*_args, **_kwargs):
    raise RolldownStalled()

  with patch(
    "app.install.httpx.AsyncClient",
    side_effect=_fake_async_client(responses),
  ), patch("app.install.compile_jsx", side_effect=stalled):
    r = client.post("/api/apps/install", headers=auth, json={
      "manifest_url": base + "mobius.json",
    })

  assert r.status_code == 503, r.text
  assert r.json()["detail"] == RolldownStalled().detail()
  assert r.json()["detail"]["code"] == "build_stalled"
  slugs = [a["slug"] for a in client.get("/api/apps/", headers=auth).json()]
  assert "stalled-target" not in slugs


@pytest.mark.asyncio
async def test_ancillary_resolution_does_not_swallow_a_stalled_build():
  """A stall proves nothing about bundle equality, so it must surface."""
  from app.app_compile_contract import RolldownStalled

  manifest = {
    "id": "stall-check", "name": "Stall", "version": "1.0.0",
    "entry": "index.jsx", "description": "Stall check",
  }

  async def stalled(*_args, **_kwargs):
    raise RolldownStalled()

  from fastapi import HTTPException

  with patch("app.install.compile_jsx", side_effect=stalled), \
      pytest.raises(HTTPException) as exc:
    await install._kept_local_bundle_unchanged(
      {"index.jsx": b"export default function App() { return null }"},
      manifest, {}, {}, ["README.md"],
    )

  assert exc.value.status_code == 503
  assert exc.value.detail["code"] == "build_stalled"


def test_install_inline_manifest_requires_raw_base(client, auth):
  """Inline `manifest` without `raw_base` → 400 (we don't know where
  to fetch entry JSX from)."""
  r = client.post("/api/apps/install", headers=auth, json={
    "manifest": {**MANIFEST_NEWS, "id": "inline-test"},
  })
  assert r.status_code == 400
  assert "raw_base" in r.json()["detail"].lower()


def test_install_inline_raw_base_may_omit_trailing_slash(
  client, auth, bypass_url_validation,
):
  """Inline callers may pass either .../main or .../main/ as raw_base.

  The store passes the slash today, but this endpoint is public platform
  surface; normalizing here prevents a future caller from fetching
  `mainindex.jsx` by accident.
  """
  base = "https://packages.test/x/app-inline-main"
  manifest = {**MANIFEST_NEWS, "id": "inline-noslash"}
  responses = {
    base + "/index.jsx": (200, JSX.encode()),
    base + "/icon.png": (200, _png_bytes()),
    base + "/prompt.md": (200, PROMPT.encode()),
    base + "/fetch.sh": (200, b""),
  }
  with patch(
    "app.install.httpx.AsyncClient",
    side_effect=_fake_async_client(responses),
  ):
    r = client.post("/api/apps/install", headers=auth, json={
      "manifest": manifest,
      "raw_base": base,
    })
  assert r.status_code == 201, r.text
  assert r.json()["manifest_url"] == (
    base + "#manifest-id=inline-noslash"
  )


@pytest.mark.parametrize("raw_base", [
  "not-a-url",
  "ftp://example.com/app/",
  "https://example.com/app/?branch=main",
  "https://example.com/app/#main",
])
def test_install_inline_rejects_malformed_raw_base(client, auth, raw_base):
  r = client.post("/api/apps/install", headers=auth, json={
    "manifest": {**MANIFEST_NEWS, "id": "bad-raw-base"},
    "raw_base": raw_base,
  })
  assert r.status_code == 400
  assert "raw_base" in r.json()["detail"]


@pytest.mark.parametrize("field_patch, expected_field", [
  ({"entry": "../index.jsx"}, "entry"),
  ({"entry": "index.jsx?ref=main"}, "entry"),
  ({"entry": "%2e%2e/index.jsx"}, "entry"),
  ({"entry": "src%2findex.jsx"}, "entry"),
  ({"icon": "/icon.png"}, "icon"),
  ({"storage_seeds": {"prompt.md": "https://example.com/prompt.md"}}, "storage_seeds.prompt.md"),
  ({"storage_seeds": []}, "storage_seeds"),
  ({"static_assets": {"../index.html": "build/index.html"}}, "static_assets.../index.html"),
  ({"static_assets": {"index.html": "/build/index.html"}}, "static_assets.index.html"),
  ({"static_assets": {"store/screen.png": "art/screen.png"}}, "static_assets.store/screen.png"),
  ({"static_assets": "build/index.html"}, "static_assets"),
])
def test_install_rejects_non_repo_relative_manifest_asset_paths(
  client, auth, field_patch, expected_field,
):
  """External manifests must point asset references inside their repo.

  This mirrors the public schema and keeps mistakes/hostile manifests as
  precise 400s rather than odd URL concatenations or late install 500s.
  """
  manifest = {**MANIFEST_NEWS, "id": "bad-asset-path", **field_patch}
  r = client.post("/api/apps/install", headers=auth, json={
    "manifest": manifest,
    "raw_base": "https://packages.test/x/app/main/",
  })
  assert r.status_code == 400
  assert expected_field in r.json()["detail"]


def test_storage_seeds_inline_content_400_teaches_the_contract(client, auth):
  """A string seed value that is really inline content fails the path check,
  and the 400 names the path-vs-inline-JSON contract — not just "must be a
  relative path" — so the author sees the wrong shape, not a phantom typo.
  This is the footgun that made Web Studio mis-encode its starter files."""
  inline_html = '<!DOCTYPE html>\n<a href="#features">hi</a>\n'
  manifest = {
    **MANIFEST_NEWS,
    "id": "seed-inline-content",
    "storage_seeds": {"files/index.html": inline_html},
  }
  r = client.post("/api/apps/install", headers=auth, json={
    "manifest": manifest,
    "raw_base": "https://packages.test/x/app/main/",
  })
  assert r.status_code == 400
  detail = r.json()["detail"]
  assert "storage_seeds.files/index.html" in detail
  assert "non-string" in detail and "installer fetches" in detail


def test_non_seed_path_rejection_omits_the_seed_hint(client, auth):
  """The seed-specific teaching hint attaches only to storage_seeds fields;
  entry/icon/static_assets strings are always paths, so their 400 stays
  generic and never mentions storage_seeds."""
  manifest = {**MANIFEST_NEWS, "id": "bad-entry-path", "entry": "../index.jsx"}
  r = client.post("/api/apps/install", headers=auth, json={
    "manifest": manifest,
    "raw_base": "https://packages.test/x/app/main/",
  })
  assert r.status_code == 400
  detail = r.json()["detail"]
  assert "entry" in detail
  assert "storage_seeds" not in detail


def test_install_rejects_both_manifest_and_url(client, auth):
  r = client.post("/api/apps/install", headers=auth, json={
    "manifest_url": "https://x/m.json",
    "manifest": {"id": "x"},
  })
  assert r.status_code == 400


def test_install_icon_404_is_warning_not_failure(client, auth, bypass_url_validation):
  """No icon at the declared path → install succeeds, warning records it."""
  base = "https://x.test/noicon/"
  responses = {
    base + "mobius.json": (200, json.dumps({
      **MANIFEST_NEWS, "id": "no-icon",
    }).encode()),
    base + "index.jsx": (200, JSX.encode()),
    base + "icon.png": (404, b""),  # explicitly missing
    base + "prompt.md": (200, PROMPT.encode()),
    base + "fetch.sh": (200, b""),
  }
  with patch(
    "app.install.httpx.AsyncClient",
    side_effect=_fake_async_client(responses),
  ):
    r = client.post("/api/apps/install", headers=auth, json={
      "manifest_url": base + "mobius.json",
    })
  assert r.status_code == 201
  assert any("icon" in w.lower() for w in r.json()["warnings"])


def test_install_rejects_slug_with_path_traversal(client, auth, bypass_url_validation):
  """Manifest `id` with characters that would let the cron script
  treat the slug as a path is rejected upfront."""
  base = "https://x.test/evil/"
  bad = {**MANIFEST_NEWS, "id": "../../etc/passwd"}
  responses = {base + "mobius.json": (200, json.dumps(bad).encode())}
  with patch(
    "app.install.httpx.AsyncClient",
    side_effect=_fake_async_client(responses),
  ):
    r = client.post("/api/apps/install", headers=auth, json={
      "manifest_url": base + "mobius.json",
    })
  assert r.status_code == 400


# --- SSRF + argv-injection hardening (security review follow-up) ----


@pytest.mark.parametrize("bad_url", [
  "http://127.0.0.1:8000/api/owner/secret",
  "http://localhost/admin",
  "http://169.254.169.254/latest/meta-data/iam/security-credentials/",
  "http://10.0.0.5/internal",
  "http://192.168.1.1/router",
])
def test_install_rejects_private_and_loopback_targets(client, auth, bad_url):
  """SSRF: manifest URLs that resolve to loopback / private / link-local /
  cloud-metadata addresses are rejected before any fetch happens."""
  r = client.post("/api/apps/install", headers=auth, json={
    "manifest_url": bad_url,
  })
  assert r.status_code == 400
  assert "block" in r.json()["detail"].lower() or "resolve" in r.json()["detail"].lower()


def test_install_rejects_non_http_scheme(client, auth):
  """SSRF: file:// and other schemes are rejected."""
  for url in ("file:///etc/passwd", "ftp://x/y.json", "gopher://x/"):
    r = client.post("/api/apps/install", headers=auth, json={
      "manifest_url": url,
    })
    assert r.status_code == 400, url
    assert "scheme" in r.json()["detail"].lower()


def test_install_rejects_redirect_to_private_ip(client, auth, bypass_url_validation):
  """SSRF: a 302 response pointing at 127.0.0.1 must be re-validated and
  rejected by the manual redirect handler — even when the initial URL
  passed validation."""
  # We bypass the first validation via the fixture, then patch back IN
  # the validation only for the redirect target so we exercise the
  # manual-rewalk behavior independent of getaddrinfo.
  base = "https://x.test/redir/"
  evil = "http://127.0.0.1:8000/internal"
  responses = {
    base + "mobius.json": (
      302, b"", {"Location": evil},
    ),
  }

  class _FakeClient:
    async def __aenter__(self):
      return self

    async def __aexit__(self, *exc):
      return False

    def stream(self, method, url, **kwargs):
      if url == base + "mobius.json":
        return _StreamCtx(302, b"", headers={"Location": evil})
      return _StreamCtx(404, b"")

  # Only validate the redirect target — the initial fetch goes through
  # the bypass fixture. This mirrors the real-world threat: legitimate
  # CDN host issues a redirect to a private IP.
  real_validate = __import__("app.install", fromlist=["_validate_url_safe"])._validate_url_safe
  def _selective_validate(url):
    if url == evil:
      from fastapi import HTTPException
      raise HTTPException(400, f"URL {url} resolves to blocked address")
    return url, urlparse(url).netloc, urlparse(url).hostname
  with patch(
    "app.install.httpx.AsyncClient", lambda *a, **kw: _FakeClient(),
  ), patch(
    "app.install._validate_url_safe", side_effect=_selective_validate,
  ):
    r = client.post("/api/apps/install", headers=auth, json={
      "manifest_url": base + "mobius.json",
    })
  assert r.status_code == 400
  assert "block" in r.json()["detail"].lower()


def test_install_rejects_slug_with_leading_dash(client, auth, bypass_url_validation):
  """Argv injection: a slug like `-rf` could be parsed as a flag by
  whatever tool downstream consumes it. Reject at the boundary."""
  base = "https://x.test/argv/"
  bad = {**MANIFEST_NEWS, "id": "-rf"}
  responses = {base + "mobius.json": (200, json.dumps(bad).encode())}
  with patch(
    "app.install.httpx.AsyncClient",
    side_effect=_fake_async_client(responses),
  ):
    r = client.post("/api/apps/install", headers=auth, json={
      "manifest_url": base + "mobius.json",
    })
  assert r.status_code == 400
  assert "start with" in r.json()["detail"].lower()


@pytest.mark.parametrize("bad_expr", [
  "; rm -rf /",         # shell metachar — should never reach subprocess
  "$(curl evil)",       # command substitution attempt
  "`whoami`",           # backtick command substitution
  "-flag */10 * * * *", # leading dash
  "0 10",               # too few cron fields
  "0 0 * * * *",        # sixth field would be parsed as the command
])
def test_install_rejects_malformed_cron(client, auth, bypass_url_validation, bad_expr):
  base = "https://x.test/cron/"
  bad = {**MANIFEST_NEWS, "schedule": {"default": bad_expr, "job": "fetch.sh"}}
  responses = {base + "mobius.json": (200, json.dumps(bad).encode())}
  with patch(
    "app.install.httpx.AsyncClient",
    side_effect=_fake_async_client(responses),
  ):
    r = client.post("/api/apps/install", headers=auth, json={
      "manifest_url": base + "mobius.json",
    })
  assert r.status_code == 400, f"{bad_expr!r}: {r.text}"


def test_install_accepts_valid_cron_shapes(client, auth, bypass_url_validation):
  """Sanity: real cron expressions don't trip the new validator."""
  good_exprs = ["0 10 * * *", "*/10 * * * *", "0,30 8-17 * * 1-5"]
  for expr in good_exprs:
    base = f"https://x.test/cronok-{hash(expr) & 0xffff}/"
    m = {**MANIFEST_NEWS,
         "id": f"cronok-{abs(hash(expr)) & 0xffff}",
         "schedule": {"default": expr, "job": "fetch.sh"}}
    responses = {
      base + "mobius.json": (200, json.dumps(m).encode()),
      base + "index.jsx": (200, JSX.encode()),
      base + "icon.png": (200, _png_bytes()),
      base + "prompt.md": (200, PROMPT.encode()),
      base + "fetch.sh": (200, b""),
    }
    with patch(
      "app.install.httpx.AsyncClient",
      side_effect=_fake_async_client(responses),
    ):
      r = client.post("/api/apps/install", headers=auth, json={
        "manifest_url": base + "mobius.json",
      })
    assert r.status_code == 201, f"{expr!r}: {r.text}"


# --- Decompression-bomb defense (fix 2) -----------------------------


def test_install_rejects_decompression_bomb_icon(client, auth, bypass_url_validation):
  """Pillow refuses a real oversized header before allocating its pixels.

  Icon rejection remains nonfatal for imports; no pixel decode may run.
  """
  from PIL import Image

  icon = io.BytesIO()
  Image.new("1", (6000, 6000)).save(icon, format="PNG")
  base = "https://x.test/bomb/"
  responses = {
    base + "mobius.json": (200, json.dumps({
      **MANIFEST_NEWS, "id": "bomb-icon",
    }).encode()),
    base + "index.jsx": (200, JSX.encode()),
    base + "icon.png": (200, icon.getvalue()),
    base + "prompt.md": (200, PROMPT.encode()),
    base + "fetch.sh": (200, b""),
  }
  with patch(
    "app.install.httpx.AsyncClient",
    side_effect=_fake_async_client(responses),
  ), patch("PIL.PngImagePlugin.PngImageFile.load") as load:
    r = client.post("/api/apps/install", headers=auth, json={
      "manifest_url": base + "mobius.json",
    })
  load.assert_not_called()
  assert r.status_code == 201, r.text
  assert any("32 million pixels" in warning for warning in r.json()["warnings"])


# --- Stream byte counter aborts mid-download (fix 3) ----------------


@pytest.mark.asyncio
async def test_package_download_encodes_literal_declared_names(monkeypatch):
  """Declared names are literal paths; HTTP installs must request them encoded."""
  requested = []

  async def fake_get(_client, url, _max_bytes, **_kwargs):
    requested.append(url)
    return b"x"

  monkeypatch.setattr(install, "_http_get", fake_get)
  download = install._PackageDownload(object(), "https://raw.example/app/")
  await download.read("assets/100%.png")
  await download.read("a b.js")
  assert requested == [
    "https://raw.example/app/assets/100%25.png",
    "https://raw.example/app/a%20b.js",
  ]


@pytest.mark.asyncio
async def test_http_get_passes_sni_hostname_as_text(monkeypatch):
  """The live httpcore/anyio stack requires str, not pre-encoded bytes."""
  from app import install

  monkeypatch.setattr(
    install, "_validate_url_safe",
    lambda _url: ("https://203.0.113.8/file", "example.test", "example.test"),
  )

  class _Client:
    def stream(self, method, url, **kwargs):
      assert method == "GET"
      assert kwargs["extensions"]["sni_hostname"] == "example.test"
      assert isinstance(kwargs["extensions"]["sni_hostname"], str)
      return _StreamCtx(200, b"ok")

  assert await install._http_get(_Client(), "https://example.test/file", 10) == b"ok"


def test_install_aborts_when_stream_exceeds_cap(client, auth, bypass_url_validation):
  """Fix 3: `_http_get` now reads via `client.stream()` and tracks
  bytes per chunk, aborting once the running total crosses the cap.
  A response that totals well over the manifest cap MUST 413 — and
  it must do so without buffering the whole body. We assert the
  endpoint returns the upstream 413 surfaced as an install failure."""
  base = "https://x.test/huge/"
  # Build a multi-chunk body that crosses _MANIFEST_MAX_BYTES (64KB).
  big_chunks = [b"x" * 32 * 1024 for _ in range(5)]  # 160 KB total
  # We need a custom client that returns chunked bodies for the
  # manifest URL specifically.
  class _ChunkedClient:
    async def __aenter__(self):
      return self
    async def __aexit__(self, *exc):
      return False
    def stream(self, method, url, **kwargs):
      if url == base + "mobius.json":
        return _StreamCtx(200, b"".join(big_chunks), chunks=big_chunks)
      return _StreamCtx(404, b"")
  with patch(
    "app.install.httpx.AsyncClient",
    lambda *a, **kw: _ChunkedClient(),
  ):
    r = client.post("/api/apps/install", headers=auth, json={
      "manifest_url": base + "mobius.json",
    })
  # The install handler surfaces upstream 4xx fetch errors as 4xx;
  # 413 cap-exceeded should reach the response.
  assert r.status_code == 413, r.text
  assert "cap" in r.json()["detail"].lower() or "exceeds" in r.json()["detail"].lower()


def test_install_surfaces_github_rate_limit_as_429(client, auth, bypass_url_validation):
  base = "https://raw.githubusercontent.com/mobius-os/app-test/main/"
  responses = {
    base + "mobius.json": (
      429,
      b"rate limited",
      {"retry-after": "60"},
    ),
  }
  with patch(
    "app.install.httpx.AsyncClient",
    side_effect=_fake_async_client(responses),
  ):
    r = client.post("/api/apps/install", headers=auth, json={
      "manifest_url": base + "mobius.json",
    })
  assert r.status_code == 429, r.text
  assert "GitHub rate-limited" in r.json()["detail"]
  assert "minute" in r.json()["detail"]



@pytest.mark.parametrize("headers", [
  {"x-ratelimit-remaining": "0", "x-ratelimit-reset": "1783620000"},
  {"retry-after": "60"},
])
def test_install_surfaces_github_403_rate_limit_as_429(
  client, auth, bypass_url_validation, headers,
):
  """GitHub reports exhausted rate limits as 403, not as a permission error."""
  base = "https://raw.githubusercontent.com/mobius-os/app-test/main/"
  responses = {base + "mobius.json": (403, b"API rate limit exceeded", headers)}
  with patch(
    "app.install.httpx.AsyncClient",
    side_effect=_fake_async_client(responses),
  ):
    r = client.post("/api/apps/install", headers=auth, json={
      "manifest_url": base + "mobius.json",
    })
  assert r.status_code == 429, r.text
  assert "GitHub rate-limited" in r.json()["detail"]
  assert "Upstream 403" not in r.json()["detail"]


def test_install_keeps_an_ordinary_403_as_an_upstream_error(
  client, auth, bypass_url_validation,
):
  base = "https://raw.githubusercontent.com/mobius-os/app-test/main/"
  responses = {
    base + "mobius.json": (403, b"forbidden", {"x-ratelimit-remaining": "42"}),
  }
  with patch(
    "app.install.httpx.AsyncClient",
    side_effect=_fake_async_client(responses),
  ):
    r = client.post("/api/apps/install", headers=auth, json={
      "manifest_url": base + "mobius.json",
    })
  assert r.status_code == 502, r.text
  assert "Upstream 403" in r.json()["detail"]


@pytest.mark.parametrize("host, status, expected", [
  ("api.github.com", 403, 429),
  ("github.com", 403, 429),
  ("raw.githubusercontent.com", 403, 429),
  ("example.test", 403, 502),
  ("github.com.example.test", 403, 502),
  ("notgithub.test", 403, 502),
  ("example.test", 429, 429),
])
@pytest.mark.parametrize("headers", [
  {"retry-after": "60"}, {"x-ratelimit-remaining": "0"},
])
def test_install_reinterprets_rate_limit_403_only_for_github_hosts(
  client, auth, bypass_url_validation, host, status, expected, headers,
):
  url = f"https://{host}/mobius.json"
  with patch(
    "app.install.httpx.AsyncClient",
    side_effect=_fake_async_client({url: (status, b"unavailable", headers)}),
  ):
    response = client.post("/api/apps/install", headers=auth, json={
      "manifest_url": url,
    })

  assert response.status_code == expected, response.text
  if expected == 502:
    assert "Upstream 403" in response.json()["detail"]


# --- Update path rolls back compiled bundle (fix 4) -----------------


def test_update_compile_failure_preserves_old_bundle(client, auth, bypass_url_validation):
  """Fix 4: a failed v2 install must not leave the on-disk compiled
  bundle in the broken-v2 state. We install v1 (good JSX), record the
  compiled bytes, then attempt a v2 install with broken JSX — assert
  the v2 install fails AND the v1 compiled bytes are still on disk.
  The update branch is now keyed on manifest_url, so both installs
  use the same URL to exercise that path."""
  base = "https://x.test/upd/"
  responses_v1 = {
    base + "mobius.json": (200, json.dumps({
      **MANIFEST_NEWS, "id": "upd-target", "version": "1.0.0",
    }).encode()),
    base + "index.jsx": (200, JSX.encode()),
    base + "icon.png": (200, _png_bytes()),
    base + "prompt.md": (200, PROMPT.encode()),
    base + "fetch.sh": (200, b""),
  }
  with patch(
    "app.install.httpx.AsyncClient",
    side_effect=_fake_async_client(responses_v1),
  ):
    r1 = client.post("/api/apps/install", headers=auth, json={
      "manifest_url": base + "mobius.json",
    })
  assert r1.status_code == 201, r1.text
  app_id = r1.json()["id"]

  data_dir = Path(get_settings().data_dir)
  compiled_path = Path(r1.json()["compiled_path"])
  assert compiled_path.exists(), "v1 bundle should be on disk"
  v1_bytes = compiled_path.read_bytes()
  assert len(v1_bytes) > 0

  # v2 attempt: same manifest_url (forces update path), broken JSX → compile fails
  responses_v2 = {
    base + "mobius.json": (200, json.dumps({
      **MANIFEST_NEWS, "id": "upd-target", "version": "2.0.0",
    }).encode()),
    base + "index.jsx": (200, b"this is not valid JSX <<>>"),
    base + "icon.png": (200, _png_bytes()),
    base + "prompt.md": (200, PROMPT.encode()),
    base + "fetch.sh": (200, b""),
  }
  with patch(
    "app.install.httpx.AsyncClient",
    side_effect=_fake_async_client(responses_v2),
  ):
    r2 = client.post("/api/apps/install", headers=auth, json={
      "manifest_url": base + "mobius.json",
    })
  assert r2.status_code in (422, 500), r2.text

  # The compiled bundle on disk must still be the v1 bytes — the
  # rollback path restored the .bak snapshot.
  assert compiled_path.exists(), "v1 bundle should still exist after failed v2"
  assert compiled_path.read_bytes() == v1_bytes, (
    "v1 bundle on disk was clobbered by failed v2 compile — "
    "rollback didn't restore the snapshot"
  )
  # No staging artifact or second content bundle may leak from the failed v2.
  assert not (data_dir / "compiled" / f"app-{app_id}.js.staging").exists()
  assert list((data_dir / "compiled").glob(f"app-{app_id}-*.js")) == [
    compiled_path,
  ]


# --- manifest_url is the new identity key (slug is routing only) ----


def test_install_with_same_slug_different_manifest_keeps_both(
  client, auth, bypass_url_validation,
):
  """A user-built app and a store-installed app may want the same
  slug stem. After the manifest_url refactor, identity is keyed on
  manifest_url, so the store install must NOT clobber the user app —
  it lands as a fresh row with slug='news-2' (or similar) instead."""
  # 1. User builds an app named "News" via the regular create path.
  user_app = create_local_app(
    client, auth, name="News", description="user-built news reader",
    jsx_source=JSX,
  )
  user_id = user_app["id"]
  assert user_app["slug"] == "news"
  assert user_app["manifest_url"] is None

  # 2. Store installs a manifest whose id is also "news".
  base = "https://packages.test/x/app-news/main/"
  manifest = {**MANIFEST_NEWS, "id": "news", "name": "News"}
  responses = {
    base + "mobius.json": (200, json.dumps(manifest).encode()),
    base + "index.jsx": (200, JSX.encode()),
    base + "icon.png": (200, _png_bytes()),
    base + "prompt.md": (200, PROMPT.encode()),
    base + "fetch.sh": (200, b""),
  }
  with patch(
    "app.install.httpx.AsyncClient",
    side_effect=_fake_async_client(responses),
  ):
    r = client.post("/api/apps/install", headers=auth, json={
      "manifest_url": base + "mobius.json",
    })
  assert r.status_code == 201, r.text
  installed = r.json()
  # Must be a fresh install (NOT an update of the user's app).
  assert installed["mode"] == "install"
  assert installed["id"] != user_id
  # Slug collided so allocate_unique_slug bumped it.
  assert installed["slug"] != "news"
  assert installed["slug"].startswith("news-")
  # `manifest_url` is stored in the canonical identity-key shape so
  # the same app installed via inline-manifest + raw_base lands on
  # the same row instead of duplicating.
  assert installed["manifest_url"] == (
    base.rstrip("/") + "#manifest-id=news"
  )

  # Telemetry fired: the requested slug ("news") collided with the
  # user-built app, so the installer logged requested-vs-assigned. The
  # install still succeeded — this is observability, not a behavior change.
  collisions = [e for e in _read_activity() if e["ev"] == "slug_collision"]
  assert len(collisions) == 1
  assert collisions[0]["requested_slug"] == "news"
  assert collisions[0]["assigned_slug"] == installed["slug"]

  # User's app is untouched.
  r_user = client.get(f"/api/apps/{user_id}", headers=auth)
  assert r_user.status_code == 200
  preserved = r_user.json()
  assert preserved["name"] == "News"
  assert preserved["slug"] == "news"
  assert preserved["manifest_url"] is None


def test_trusted_catalog_adopts_legacy_row_only_with_matching_git_origin(
  client, auth, db,
):
  """A pre-identity catalog app is adopted without weakening slug safety."""
  from app import install

  legacy = create_local_app(
    client, auth, name="Codex", description="legacy Subagents", jsx_source=JSX,
  )
  repo = Path(legacy["source_dir"])
  subprocess.run(
    [
      "git", "-C", str(repo), "remote", "add", "origin",
      "https://github.com/mobius-os/app-subagents.git",
    ],
    check=True,
  )
  db.expire_all()

  matched = install._find_install_identity_row(
    db,
    source_url=(
      "https://raw.githubusercontent.com/mobius-os/"
      "app-subagents/main/mobius.json"
    ),
    manifest_id="codex",
  )
  assert matched is not None
  assert matched.id == legacy["id"]

  unrelated = install._find_install_identity_row(
    db,
    source_url=(
      "https://raw.githubusercontent.com/mobius-os/"
      "app-something-else/main/mobius.json"
    ),
    manifest_id="codex",
  )
  assert unrelated is None

  matched.deleted_at = datetime.now(UTC)
  db.commit()
  tombstone = install._find_install_identity_row(
    db,
    source_url=(
      "https://raw.githubusercontent.com/mobius-os/"
      "app-subagents/main/mobius.json"
    ),
    manifest_id="codex",
  )
  assert tombstone is not None
  assert tombstone.id == legacy["id"]


def test_trusted_origin_adoption_is_always_reconciled_as_local_source(
  client, auth, db,
):
  """A proven legacy identity must still preserve its local source tree."""
  from app import install

  legacy = create_local_app(
    client, auth, name="Codex", description="legacy Subagents", jsx_source=JSX,
  )
  repo = Path(legacy["source_dir"])
  subprocess.run(
    [
      "git", "-C", str(repo), "remote", "add", "origin",
      "https://github.com/mobius-os/app-subagents.git",
    ],
    check=True,
  )
  db.expire_all()
  candidate = install.InstallCandidate(
    manifest={**MANIFEST_NEWS, "id": "codex", "name": "Subagents"},
    raw_base=(
      "https://raw.githubusercontent.com/mobius-os/app-subagents/main/"
    ),
    entry_bytes=JSX.encode(),
    icon_processed=None,
    icon_warning=None,
    bundled_job=None,
    static_assets={},
    source_files={},
    seeds={},
    capability_contract={},
    capability_digest="a" * 64,
    candidate_digest="b" * 64,
    source_review_digest="c" * 64,
  )
  target = install._select_install_target(
    db,
    candidate=candidate,
    manifest_url=(
      "https://raw.githubusercontent.com/mobius-os/"
      "app-subagents/main/mobius.json"
    ),
    source="store",
    expected_app_id=None,
  )
  assert target.existing is not None
  assert target.existing.id == legacy["id"]
  assert target.mode == "update"
  assert target.adopting_trusted_origin is True


def test_trusted_origin_first_adoption_conflict_resolves_and_finalizes(
  client, auth, db, tmp_path, bypass_url_validation,
):
  """A proven local app stays unprivileged until its conflict is accepted."""
  from app import install

  original = (
    'const title = "ORIGINAL";\n'
    'export default function App() { return <div>{title}</div> }\n'
  )
  local = original.replace("ORIGINAL", "LOCAL")
  incoming = original.replace("ORIGINAL", "STORE")
  resolved = original.replace("ORIGINAL", "RESOLVED")
  manifest_id = "trusted-adoption"
  manifest_url = (
    "https://raw.githubusercontent.com/mobius-os/"
    "app-trusted-adoption/main/mobius.json"
  )
  raw_base = manifest_url.rsplit("/", 1)[0] + "/"
  manifest = {
    "id": manifest_id,
    "name": "Trusted Adoption",
    "version": "1.0.0",
    "description": "Published package",
    "entry": "index.jsx",
    "permissions": {"manage_apps": True, "connect_manage": True},
  }
  legacy = create_local_app(
    client,
    auth,
    name="Trusted Adoption",
    description="Local source",
    jsx_source=original,
  )
  app_id = legacy["id"]
  repo = Path(legacy["source_dir"])
  (repo / "index.jsx").write_text(local, encoding="utf-8")
  origin_work = tmp_path / "trusted-adoption-work"
  origin_bare = tmp_path / "trusted-adoption.git"
  subprocess.run(
    ["git", "init", "-q", "-b", "main", str(origin_work)], check=True,
  )
  (origin_work / "mobius.json").write_text(
    json.dumps(manifest), encoding="utf-8",
  )
  (origin_work / "index.jsx").write_text(incoming, encoding="utf-8")
  _fixture_commit(origin_work, "published package")
  subprocess.run(
    ["git", "clone", "-q", "--bare", str(origin_work), str(origin_bare)],
    check=True,
  )
  subprocess.run(
    [
      "git", "-C", str(repo), "remote", "add", "origin",
      origin_bare.as_uri(),
    ],
    check=True,
  )
  responses = {
    manifest_url: (200, json.dumps(manifest).encode()),
    raw_base + "index.jsx": (200, incoming.encode()),
  }

  # Identity remains the canonical catalog URL while the local bare remote
  # supplies the exact Git commit without external network access.
  with _serve_github_from(
    origin_bare, "https://github.com/mobius-os/app-trusted-adoption.git",
  ), patch(
    "app.install.httpx.AsyncClient",
    side_effect=_fake_async_client(responses),
  ), patch(
    "app.install.app_git.origin_url",
    return_value="https://github.com/mobius-os/app-trusted-adoption.git",
  ):
    conflicted = client.post(
      "/api/apps/install",
      headers=auth,
      json={"manifest_url": manifest_url},
    )

  assert conflicted.status_code == 201, conflicted.text
  assert conflicted.json()["mode"] == "conflict"
  assert conflicted.json()["id"] == app_id
  assert (repo / "index.jsx").read_text(encoding="utf-8") == local
  app_git._run(
    repo, "remote", "set-url", "origin",
    "https://github.com/mobius-os/app-trusted-adoption.git",
  )
  db.expire_all()
  row = db.query(models.App).filter(models.App.id == app_id).one()
  assert row.manifest_url is None
  assert row.manage_apps is False
  assert row.connect_manage is False

  selected = client.post(
    f"/api/apps/{app_id}/conflict-resolver-chat", headers=auth,
  )
  assert selected.status_code == 200, selected.text
  checkout = pending_update.pending_update_worktree(repo)
  assert app_git.merge_in_progress(checkout)
  assert not (repo / ".git" / "MERGE_HEAD").exists()
  _resolve_in(checkout, {
    "index.jsx": resolved, "mobius.json": json.dumps(manifest),
  })

  db.expire_all()
  row = db.query(models.App).filter(models.App.id == app_id).one()
  assert row.manifest_url is None
  assert row.manage_apps is False
  assert row.connect_manage is False

  with patch(
    "app.install.httpx.AsyncClient",
    side_effect=_fake_async_client({raw_base + "index.jsx": (200, incoming.encode())}),
  ):
    finalized = client.post(
      "/api/apps/resolve-update",
      headers=auth,
      json={"source_dir": str(repo)},
    )

  assert finalized.status_code == 200, finalized.text
  assert finalized.json()["mode"] == "updated"
  assert finalized.json()["app"]["id"] == app_id
  assert (repo / "index.jsx").read_text(encoding="utf-8") == resolved
  db.expire_all()
  row = db.query(models.App).filter(models.App.id == app_id).one()
  assert row.manifest_url == (
    raw_base.rstrip("/") + f"#manifest-id={manifest_id}"
  )
  assert row.manage_apps is True
  assert row.connect_manage is True
  assert pending_update.read_pending_conflict_update_receipt(
    repo,
    app_id=app_id,
    upstream_commit=row.upstream_commit,
  ) is None


def test_trusted_origin_pending_adoption_rejects_mismatched_and_stale_receipts(
  client, auth, db,
):
  """A receipt cannot attach another package or outlive its upstream proof."""
  from app import install

  legacy = create_local_app(
    client,
    auth,
    name="Receipt Guard",
    description="Local source",
    jsx_source="export default function App(){return <div>local</div>}\n",
  )
  app_id = legacy["id"]
  repo = Path(legacy["source_dir"])
  subprocess.run(
    [
      "git", "-C", str(repo), "remote", "add", "origin",
      "https://github.com/mobius-os/app-receipt-guard.git",
    ],
    check=True,
  )
  row = db.query(models.App).filter(models.App.id == app_id).one()
  assert row.manifest_url is None
  row.upstream_commit = app_git.head_sha(repo, app_git.UPSTREAM_BRANCH)
  db.commit()
  assert row.upstream_commit
  upstream_commit = row.upstream_commit
  manifest = {
    "id": "receipt-guard",
    "name": "Receipt Guard",
    "version": "1.0.0",
    "description": "Published package",
    "entry": "index.jsx",
    "permissions": {"manage_apps": True},
  }

  pending_update.stage_pending_conflict_update(
    repo,
    app_id=app_id,
    upstream_commit=upstream_commit,
    manifest=manifest,
    raw_base=(
      "https://raw.githubusercontent.com/mobius-os/"
      "app-another-package/main/"
    ),
    capability_digest="a" * 64,
    candidate_digest="b" * 64,
  )
  mismatched = client.post(
    f"/api/apps/{app_id}/conflict-resolver-chat", headers=auth,
  )
  assert mismatched.status_code == 409, mismatched.text
  assert mismatched.json()["detail"]["code"] == "pending_update_identity_changed"
  assert not pending_update.pending_update_worktree(repo).exists()

  pending_update.stage_pending_conflict_update(
    repo,
    app_id=app_id,
    upstream_commit="0" * 40,
    manifest=manifest,
    raw_base=(
      "https://raw.githubusercontent.com/mobius-os/"
      "app-receipt-guard/main/"
    ),
    capability_digest="a" * 64,
    candidate_digest="b" * 64,
  )
  stale = client.post(
    f"/api/apps/{app_id}/conflict-resolver-chat", headers=auth,
  )
  assert stale.status_code == 409, stale.text
  assert not pending_update.pending_update_worktree(repo).exists()
  db.expire_all()
  row = db.query(models.App).filter(models.App.id == app_id).one()
  assert row.manifest_url is None
  assert row.manage_apps is False


def test_trusted_origin_adoption_accepts_equal_tree_with_unrelated_history(
  client, auth, db, bypass_url_validation, tmp_path,
):
  """Equal trusted-origin bytes replace unrelated synthetic provenance."""
  manifest = {
    "id": "codex",
    "name": "Subagents",
    "version": "1.0.0",
    "description": "trusted legacy app",
    "entry": "index.jsx",
    "permissions": {},
  }
  legacy = create_local_app(
    client,
    auth,
    name="Codex",
    description="trusted legacy app",
    jsx_source=JSX,
    manifest_extra={"version": "1.0.0"},
  )
  repo = Path(legacy["source_dir"])

  # Model Atlas's exact legacy shape. The installer-owned upstream branch has
  # synthetic history + a generated .gitignore, while a prior explicit apply
  # rewrote main onto the canonical repository's complete tree. The configured
  # origin proves package identity even though neither history shares a root.
  fixture = tmp_path / "trusted-origin"
  bare = tmp_path / "trusted-origin.git"
  fixture.mkdir()
  subprocess.run(
    ["git", "init", "-q", "-b", "main", str(fixture)], check=True,
  )
  canonical_files = {
    ".gitignore": "node_modules/\ntests/.build/\n",
    "README.md": "canonical package data\n",
    "index.jsx": JSX,
    "mobius.json": json.dumps(manifest, sort_keys=True) + "\n",
  }
  for rel, content in canonical_files.items():
    (fixture / rel).write_text(content, encoding="utf-8")
  subprocess.run(["git", "-C", str(fixture), "add", "-A"], check=True)
  subprocess.run(
    [
      "git", "-c", "user.name=Mobius", "-c",
      "user.email=mobius@localhost", "-C", str(fixture),
      "commit", "-q", "-m", "canonical release",
    ],
    check=True,
  )
  canonical_head = subprocess.run(
    ["git", "-C", str(fixture), "rev-parse", "HEAD"],
    capture_output=True, text=True, check=True,
  ).stdout.strip()
  canonical_tree = subprocess.run(
    ["git", "-C", str(fixture), "rev-parse", "HEAD^{tree}"],
    capture_output=True, text=True, check=True,
  ).stdout.strip()
  subprocess.run(
    ["git", "clone", "-q", "--bare", str(fixture), str(bare)],
    check=True,
  )
  subprocess.run(
    ["git", "-C", str(repo), "remote", "add", "origin", bare.as_uri()],
    check=True,
  )
  subprocess.run(
    ["git", "-C", str(repo), "fetch", "-q", "origin", "main"], check=True,
  )

  synthetic_upstream = subprocess.run(
    ["git", "-C", str(repo), "rev-parse", "upstream"],
    capture_output=True, text=True, check=True,
  ).stdout.strip()
  # An orphan commit preserves the canonical tree but intentionally shares no
  # ancestry with the installer-owned upstream branch.
  rewritten_main = subprocess.run(
    [
      "git", "-c", "user.name=Mobius", "-c",
      "user.email=mobius@localhost", "-C", str(repo),
      "commit-tree", canonical_tree, "-m", "apply app source",
    ],
    capture_output=True, text=True, check=True,
  ).stdout.strip()
  subprocess.run(
    ["git", "-C", str(repo), "update-ref", "refs/heads/main", rewritten_main],
    check=True,
  )
  subprocess.run(
    ["git", "-C", str(repo), "reset", "-q", "--hard", "main"], check=True,
  )
  assert subprocess.run(
    ["git", "-C", str(repo), "merge-base", "main", "upstream"],
    capture_output=True,
  ).returncode != 0
  assert subprocess.run(
    ["git", "-C", str(repo), "rev-parse", "main^{tree}"],
    capture_output=True, text=True, check=True,
  ).stdout.strip() == canonical_tree

  expected_origin = "https://github.com/mobius-os/app-subagents.git"

  manifest_url = (
    "https://raw.githubusercontent.com/mobius-os/"
    "app-subagents/main/mobius.json"
  )
  raw_base = manifest_url.rsplit("/", 1)[0] + "/"
  responses = {
    manifest_url: (200, json.dumps(manifest).encode()),
    raw_base + "index.jsx": (200, JSX.encode()),
  }
  with _serve_github_from(bare, expected_origin), patch(
    "app.install.httpx.AsyncClient",
    side_effect=_fake_async_client(responses),
  ), patch(
    "app.install.app_git.origin_url",
    return_value=expected_origin,
  ):
    adopted = client.post(
      "/api/apps/install", headers=auth,
      json={"manifest_url": manifest_url},
    )

  assert adopted.status_code == 201, adopted.text
  payload = adopted.json()
  assert payload["id"] == legacy["id"]
  assert payload["mode"] == "update"
  assert payload["manifest_url"] == (
    raw_base.rstrip("/") + "#manifest-id=codex"
  )
  assert payload["divergence"] == "clean_merge"
  assert subprocess.run(
    ["git", "-C", str(repo), "rev-parse", "upstream"],
    capture_output=True, text=True, check=True,
  ).stdout.strip() == canonical_head
  assert subprocess.run(
    ["git", "-C", str(repo), "merge-base", "--is-ancestor", canonical_head, "main"],
  ).returncode == 0
  assert subprocess.run(
    ["git", "-C", str(repo), "rev-parse", "main^{tree}"],
    capture_output=True, text=True, check=True,
  ).stdout.strip() == canonical_tree
  assert subprocess.run(
    ["git", "-C", str(repo), "status", "--porcelain"],
    capture_output=True, text=True, check=True,
  ).stdout == ""
  assert (repo / "README.md").read_text() == canonical_files["README.md"]
  assert (repo / ".gitignore").read_text() == canonical_files[".gitignore"]
  assert subprocess.run(
    ["git", "-C", str(repo), "merge-base", "--is-ancestor", synthetic_upstream, "main"],
  ).returncode != 0


def test_install_same_manifest_twice_updates(
  client, auth, bypass_url_validation,
):
  """Re-installing the same manifest_url updates the existing row
  in place (mode='update', same id) — identity now keyed on URL."""
  base = "https://packages.test/x/app-same/main/"
  manifest = {**MANIFEST_NEWS, "id": "same-manifest"}
  responses = {
    base + "mobius.json": (200, json.dumps(manifest).encode()),
    base + "index.jsx": (200, JSX.encode()),
    base + "icon.png": (200, _png_bytes()),
    base + "prompt.md": (200, PROMPT.encode()),
    base + "fetch.sh": (200, b""),
  }
  with patch(
    "app.install.httpx.AsyncClient",
    side_effect=_fake_async_client(responses),
  ):
    r1 = client.post("/api/apps/install", headers=auth, json={
      "manifest_url": base + "mobius.json",
    })
  assert r1.status_code == 201, r1.text
  first = r1.json()
  assert first["mode"] == "install"
  first_id = first["id"]
  # The literal URL gets folded into the canonical identity shape
  # before it lands in the column. See `_canonical_identity_key`.
  canonical = base.rstrip("/") + "#manifest-id=same-manifest"
  assert first["manifest_url"] == canonical

  # Second install of the same manifest_url.
  with patch(
    "app.install.httpx.AsyncClient",
    side_effect=_fake_async_client(responses),
  ):
    r2 = client.post("/api/apps/install", headers=auth, json={
      "manifest_url": base + "mobius.json",
    })
  assert r2.status_code == 201, r2.text
  second = r2.json()
  assert second["mode"] == "update"
  assert second["id"] == first_id
  assert second["manifest_url"] == canonical


# --------------------------------------------------------------------------
# Tests for the install-authority gate on /api/apps/install
# (post-073 — the App Store mini-app drives installs via its
# app-scoped JWT instead of the owner JWT it doesn't hold).
#
# Three branches:
#   1. App row carries manage_apps=True             → accept (canonical).
#   2. App row carries cross_app_access='write'     → accept (TRANSITIONAL
#      fallback so pre-073 installs of the app-store keep working until
#      they update; logs a deprecation warning).
#   3. Neither granted                              → 403 with an error
#      that names manage_apps as the canonical permission.
# --------------------------------------------------------------------------

def _seed_app_with_perms(
  db,
  perms_cross_write: str = "none",
  manage_apps: bool = False,
):
  """Insert an App row with the given install-authority shape, return id."""
  from app import models
  app = models.App(
    name="test-installer",
    description="",
    jsx_source="export default function App() { return null }",
    source_dir="/tmp/test-installer",
    slug="test-installer",
    manifest_url="https://example/test-installer/mobius.json",
    cross_app_access=perms_cross_write,
    share_with_apps="none",
    offline_capable=False,
    manage_apps=manage_apps,
  )
  db.add(app)
  db.flush()
  return app.id


def _install_responses(base):
  """Stock manifest+entry pair for happy-path install tests."""
  return {
    base + "mobius.json": (200, json.dumps({
      "id": "installable",
      "name": "Installable",
      "version": "1.0.0",
      "description": "x",
      "author": "x",
      "license": "MIT",
      "homepage": "https://example",
      "entry": "index.jsx",
      "permissions": {"cross_app_access": "none", "share_with_apps": "none"},
    }).encode()),
    base + "index.jsx": (200, JSX.encode()),
  }


def test_install_accepts_opaque_app_frame_with_manage_apps(
  client, db, owner_token, bypass_url_validation,
):
  """The Store's opaque frame may install with its scoped capability."""
  # owner_token is requested for its side-effect: it creates the Owner
  # row with sub='test' that the minted app-scoped JWT below resolves
  # against. Without it the dep returns 401 "Owner not found."
  app_id = _seed_app_with_perms(db, perms_cross_write="none", manage_apps=True)
  db.commit()
  token = mint_app_token(app_id)

  base = "https://packages.test/x/app-installable/main/"
  with patch(
    "app.install.httpx.AsyncClient",
    side_effect=_fake_async_client(_install_responses(base)),
  ):
    r = client.post(
      "/api/apps/install",
      headers={
        "Authorization": f"Bearer {token}",
        "Origin": "null",
        "Sec-Fetch-Site": "cross-site",
      },
      json={"manifest_url": base + "mobius.json"},
    )
  assert r.status_code == 201, r.text
  # `*`, not the echoed `null`: WebKit refuses to match the literal value
  # and blocks the response before the app frame sees it (see
  # test_opaque_origin_cors.py).
  assert r.headers["access-control-allow-origin"] == "*"


def test_install_rejects_app_token_with_cross_write_but_no_manage_apps(
  client, db, owner_token, bypass_url_validation,
):
  """cross_app_access='write' alone is NOT enough — manage_apps is the
  install-authority key now. Apps that want to drive installs must
  declare permissions.manage_apps=true in their manifest."""
  app_id = _seed_app_with_perms(db, perms_cross_write="write", manage_apps=False)
  db.commit()
  token = mint_app_token(app_id)

  r = client.post(
    "/api/apps/install",
    headers={"Authorization": f"Bearer {token}"},
    json={"manifest_url": "https://x/y/mobius.json"},
  )
  assert r.status_code == 403, r.text
  assert "manage_apps" in r.json()["detail"].lower()


def test_install_rejects_app_token_with_cross_read(
  client, db, owner_token, bypass_url_validation,
):
  """cross_app_access='read' alone is not install authority."""
  app_id = _seed_app_with_perms(db, perms_cross_write="read", manage_apps=False)
  db.commit()
  token = mint_app_token(app_id)

  r = client.post(
    "/api/apps/install",
    headers={"Authorization": f"Bearer {token}"},
    json={"manifest_url": "https://x/y/mobius.json"},
  )
  assert r.status_code == 403, r.text
  assert "manage_apps" in r.json()["detail"].lower()


def test_install_rejects_app_token_with_cross_none(
  client, db, owner_token, bypass_url_validation,
):
  """Default-perms app (cross_app_access='none', manage_apps=False) is denied."""
  app_id = _seed_app_with_perms(db, perms_cross_write="none", manage_apps=False)
  db.commit()
  token = mint_app_token(app_id)

  r = client.post(
    "/api/apps/install",
    headers={"Authorization": f"Bearer {token}"},
    json={"manifest_url": "https://x/y/mobius.json"},
  )
  assert r.status_code == 403, r.text


# --- SystemBroadcast notification on install/update -----------------


def test_install_publishes_app_updated_on_success(
  client, auth, bypass_url_validation,
):
  """Shell drawer auto-refresh: a successful install must emit an
  `app_updated` SystemBroadcast event with the new app's id.
  Without this the Shell only learns about the new app on the next
  page reload — which is exactly the "install succeeded but the
  drawer is empty" failure the app-store currently reports."""
  base = "https://x.test/notify/"
  responses = {
    base + "mobius.json": (200, json.dumps({
      **MANIFEST_NEWS, "id": "notify-target",
    }).encode()),
    base + "index.jsx": (200, JSX.encode()),
    base + "icon.png": (200, _png_bytes()),
    base + "prompt.md": (200, PROMPT.encode()),
    base + "fetch.sh": (200, b""),
  }
  with patch(
    "app.install.httpx.AsyncClient",
    side_effect=_fake_async_client(responses),
  ), patch("app.routes.apps.get_system_broadcast") as mock_get_sb:
    fake_sb = MagicMock()
    mock_get_sb.return_value = fake_sb
    r = client.post("/api/apps/install", headers=auth, json={
      "manifest_url": base + "mobius.json",
    })
  assert r.status_code == 201, r.text
  app_id = r.json()["id"]
  # Exactly one publish for this install — and it carries the new
  # app's id as a string (the stable app lifecycle event shape).
  fake_sb.publish.assert_called_once_with({
    "type": "app_updated", "appId": str(app_id),
  })


def test_install_does_not_publish_when_install_fails(
  client, auth, bypass_url_validation,
):
  """No SSE event when the install rolls back — the Shell would
  refetch only to find the row absent, but emitting an event for a
  non-event is noise. install_from_manifest raises before we reach
  the publish call, so the assertion is on `not_called`."""
  base = "https://x.test/fail-notify/"
  responses = {
    base + "mobius.json": (200, json.dumps({
      **MANIFEST_NEWS, "id": "fail-notify",
    }).encode()),
    base + "index.jsx": (200, b"this is not valid JSX <<>>"),
    base + "icon.png": (200, _png_bytes()),
    base + "prompt.md": (200, PROMPT.encode()),
    base + "fetch.sh": (200, b""),
  }
  with patch(
    "app.install.httpx.AsyncClient",
    side_effect=_fake_async_client(responses),
  ), patch("app.routes.apps.get_system_broadcast") as mock_get_sb:
    fake_sb = MagicMock()
    mock_get_sb.return_value = fake_sb
    r = client.post("/api/apps/install", headers=auth, json={
      "manifest_url": base + "mobius.json",
    })
  assert r.status_code in (422, 500), r.text
  fake_sb.publish.assert_not_called()


def test_delete_publishes_exact_app_deleted_event(client, auth):
  """Uninstall publishes committed deletion evidence, not a staleable refetch
  hint, so every live shell can remove the exact drawer row immediately."""
  app_id = create_local_app(
    client, auth, name="Doomed", description="", jsx_source=JSX,
  )["id"]
  with patch("app.routes.apps.get_system_broadcast") as mock_get_sb:
    fake_sb = MagicMock()
    mock_get_sb.return_value = fake_sb
    r = client.delete(f"/api/apps/{app_id}", headers=auth)
  assert r.status_code == 204, r.text
  fake_sb.publish.assert_called_once_with({
    "type": "app_deleted", "appId": str(app_id),
  })


def test_delete_stays_successful_after_post_commit_job_cleanup_failure(
  client, auth,
):
  """A committed tombstone remains a successful deletion when cleanup fails."""
  app_id = create_local_app(
    client, auth, name="Cleanup Failure", description="", jsx_source=JSX,
  )["id"]

  with (
    patch(
      "app.routes.apps.app_jobs.terminate_app_jobs",
      side_effect=RuntimeError("cleanup failed"),
    ),
    patch("app.routes.apps.get_system_broadcast") as mock_get_sb,
  ):
    fake_sb = MagicMock()
    mock_get_sb.return_value = fake_sb
    deleted = client.delete(f"/api/apps/{app_id}", headers=auth)

  assert deleted.status_code == 204, deleted.text
  assert client.get(f"/api/apps/{app_id}", headers=auth).status_code == 404
  fake_sb.publish.assert_called_once_with({
    "type": "app_deleted", "appId": str(app_id),
  })


def test_recover_stays_successful_after_post_commit_skill_cleanup_failure(
  client, auth,
):
  """Ancillary restoration cannot make a durably recovered app look failed."""
  app_id = create_local_app(
    client,
    auth,
    name="Recovery Cleanup Failure",
    description="",
    jsx_source=JSX,
  )["id"]
  assert client.delete(f"/api/apps/{app_id}", headers=auth).status_code == 204

  with patch(
    "app.app_skills.restore_app_skills",
    new=AsyncMock(side_effect=RuntimeError("restore failed")),
  ):
    recovered = client.post(f"/api/apps/{app_id}/recover", headers=auth)

  assert recovered.status_code == 200, recovered.text
  assert client.get(f"/api/apps/{app_id}", headers=auth).status_code == 200


# --- Per-app git model (feature 084) ---------------------------------
# The flag is OFF by default, so every test above runs the legacy
# overwrite path. These pin both halves of the contract: OFF is
# byte-identical to today (no .git anywhere), ON engages the merge model.

# A multi-line component with the two editable regions (title near the
# top, footer near the bottom) separated by several unchanged lines.
# git's line-based 3-way merge needs unchanged context BETWEEN two hunks
# to interleave them cleanly — adjacent single-line edits conflict even
# when "logically" disjoint, so the spacing here is deliberate.
JSX_MULTI = (
  "export default function App() {\n"
  "  const title = 'ORIGINAL TITLE'\n"
  "  const a = 1\n"
  "  const b = 2\n"
  "  const c = 3\n"
  "  const d = 4\n"
  "  const e = 5\n"
  "  const footer = 'ORIGINAL FOOTER'\n"
  "  return <div>{title}{footer}{a}{b}{c}{d}{e}</div>\n"
  "}\n"
)


def test_app_update_leaves_the_database_writable_until_its_final_commit(
  client, auth, db, bypass_url_validation,
):
  """An update's slow phase (git, merge, file writes, compile) must not hold
  SQLite's database-wide write lock: chat saves and every other writer run
  behind a 5-second busy timeout, and a batch of updates once made them fail
  with "database is locked". This update renames the app and replaces its
  service aliases, the row changes that used to be written early."""
  import sqlite3
  from app.database import engine

  base = "https://packages.test/x/app-lock-probe/main/"

  def manifest(version, name, aliases):
    return {
      "id": "lock-probe", "name": name, "version": version,
      "description": "Update write-lock probe", "entry": "index.jsx",
      "permissions": {"cross_app_access": "none", "share_with_apps": "none"},
      "service": {
        "id": "lock-probe", "entry": "service.py", "access": "public",
        "aliases": aliases,
      },
      "source_files": ["service.py"],
      "runtime": {"imports": ["react"], "esm_deps": []},
    }

  def post(body):
    responses = {
      base + "mobius.json": (200, json.dumps(body).encode()),
      base + "index.jsx": (200, JSX.encode()),
      base + "service.py": (200, b"def handle(req):\n    return {}\n"),
    }
    with patch(
      "app.install.httpx.AsyncClient",
      side_effect=_fake_async_client(responses),
    ):
      return client.post("/api/apps/install", headers=auth, json={
        "manifest_url": base + "mobius.json",
      })

  first = post(manifest("1.0.0", "Lock Probe", ["lock-old", "lock-kept"]))
  assert first.status_code == 201, first.text
  app_id = first.json()["id"]

  def another_writer_can_commit() -> bool:
    conn = sqlite3.connect(engine.url.database, timeout=0)
    try:
      conn.execute("BEGIN IMMEDIATE")
      conn.execute("ROLLBACK")
      return True
    except sqlite3.OperationalError as exc:
      assert "locked" in str(exc)
      return False
    finally:
      conn.close()

  observed = []
  real_activate = install._activate_install_source

  async def activate_then_probe(*args, **kwargs):
    result = await real_activate(*args, **kwargs)
    observed.append(another_writer_can_commit())
    return result

  with patch.object(install, "_activate_install_source", activate_then_probe):
    second = post(manifest("2.0.0", "Lock Probe Renamed", ["lock-kept", "lock-new"]))

  assert second.status_code == 201, second.text
  assert second.json()["mode"] == "update"
  assert observed == [True]
  db.expire_all()
  assert db.get(models.App, app_id).name == "Lock Probe Renamed"
  aliases = db.query(models.AppServiceAlias).filter_by(app_id=app_id).all()
  assert sorted(alias.service_id for alias in aliases) == ["lock-kept", "lock-new"]


def test_an_installs_files_are_written_off_the_event_loop(
  client, auth, bypass_url_validation, monkeypatch,
):
  """Each file waits for the disk. On the event loop, one app update once
  froze the whole server for 14.9 seconds."""
  written = []
  real_write = install._write_source_file

  def write(target, *args):
    try:
      asyncio.get_running_loop()
      written.append((target.name, "on the loop"))
    except RuntimeError:
      written.append((target.name, "in a worker"))
    real_write(target, *args)

  monkeypatch.setattr(install, "_write_source_file", write)

  installed = _install_simple(
    client, auth, "https://off-loop.test/repo/", _simple_manifest("off-loop"),
  )

  assert installed.status_code == 201, installed.text
  assert ("index.jsx", "in a worker") in written
  assert {where for _name, where in written} == {"in a worker"}


def test_app_rename_leaves_the_database_writable_until_its_final_commit(
  client, auth, db, bypass_url_validation,
):
  """A ``previous_id`` rename must also stage its identity migration. The
  adopt-previous-id path flushed the new slug/source_dir early, so SQLite's
  database-wide write lock was held across git, merge, file writes and compile
  — exactly the contention the update path already avoids. This renames the
  app (slug + source_dir move) and probes writability after the slow phase."""
  import sqlite3

  from app.database import engine

  base = "https://rename-lock.test/repo/"

  r1 = _install_simple(
    client, auth, base, _simple_manifest("rename-lock-old"),
  )
  assert r1.status_code == 201, r1.text
  app_id = r1.json()["id"]

  def another_writer_can_commit() -> bool:
    conn = sqlite3.connect(engine.url.database, timeout=0)
    try:
      conn.execute("BEGIN IMMEDIATE")
      conn.execute("ROLLBACK")
      return True
    except sqlite3.OperationalError as exc:
      assert "locked" in str(exc)
      return False
    finally:
      conn.close()

  observed = []
  real_activate = install._activate_install_source

  async def activate_then_probe(*args, **kwargs):
    result = await real_activate(*args, **kwargs)
    observed.append(another_writer_can_commit())
    return result

  with patch.object(install, "_activate_install_source", activate_then_probe):
    renamed = _install_simple(
      client, auth, base,
      _simple_manifest(
        "rename-lock-new", version="2.0.0", previous_id="rename-lock-old",
      ),
    )

  assert renamed.status_code == 201, renamed.text
  assert renamed.json()["mode"] == "update"
  assert renamed.json()["id"] == app_id
  assert renamed.json()["slug"] == "rename-lock-new"
  # The rename's slow phase ran with the write lock free; before the fix the
  # early row flush held it here and this observed False.
  assert observed == [True]
  db.expire_all()
  app = db.get(models.App, app_id)
  assert app.slug == "rename-lock-new"
  assert app.source_dir.endswith("/apps/rename-lock-new")


def _install_v1(client, auth, base, manifest, jsx):
  responses = {
    base + "mobius.json": (200, json.dumps(manifest).encode()),
    base + "index.jsx": (200, jsx.encode()),
    base + "icon.png": (200, _png_bytes()),
    base + "prompt.md": (200, PROMPT.encode()),
    base + "fetch.sh": (200, b""),
  }
  with patch(
    "app.install.httpx.AsyncClient",
    side_effect=_fake_async_client(responses),
  ):
    return client.post("/api/apps/install", headers=auth, json={
      "manifest_url": base + "mobius.json",
    })


def _update_v2(client, auth, base, manifest, jsx):
  responses = {
    base + "mobius.json": (200, json.dumps(manifest).encode()),
    base + "index.jsx": (200, jsx.encode()),
    base + "icon.png": (200, _png_bytes()),
    base + "prompt.md": (200, b"v2 prompt"),
    base + "fetch.sh": (200, b""),
  }
  with patch(
    "app.install.httpx.AsyncClient",
    side_effect=_fake_async_client(responses),
  ):
    return client.post("/api/apps/install", headers=auth, json={
      "manifest_url": base + "mobius.json",
    })


@pytest.mark.parametrize("schema", [1, 2, 3])
def test_pending_update_receipts_from_earlier_releases_stay_readable(
  tmp_path, schema,
):
  """A rolling restart keeps an earlier release's pending conflict resumable;
  its retired policy/review fields are simply ignored."""
  from app import install

  source = tmp_path / "legacy-pending"
  pending = source / ".git" / "mobius-pending-update"
  pending.mkdir(parents=True)
  receipt = {
    "schema": schema,
    "app_id": 42,
    "upstream_commit": "a" * 40,
    "manifest": {"id": "legacy"},
    "raw_base": "https://legacy.test/repo/",
    "capability_digest": "capability",
    "candidate_digest": "b" * 64,
  }
  if schema > 1:
    receipt |= {"resolution_policy": "preserve_local", "reviewed_tree_oid": None}
  (pending / "receipt.json").write_text(json.dumps(receipt))

  legacy = pending_update.read_pending_conflict_update_receipt(
    source, app_id=42, upstream_commit="a" * 40,
  )
  assert legacy is not None
  assert legacy["candidate_digest"] == "b" * 64
  assert legacy["merge_base_override"] is None


def test_git_conflicting_update_leaves_source_unchanged_until_resolve(
  client, auth, bypass_url_validation,
):
  """A local edit + an upstream edit to the SAME region conflicts. The endpoint
  returns mode='conflict' but leaves the live source untouched. The DB row is
  NOT stamped with the upstream bytes (the served version stays local/old), and
  the new upstream is recorded for the click-gated resolver. (Per-app git is
  unconditional now — no enabler needed.)"""
  base = "https://on3.test/repo/"
  m = {
    **MANIFEST_NEWS,
    "id": "on-conflict",
    # Receipt serialization sorts nested manifest keys. The candidate digest
    # must treat equivalent inline JSON as the same bytes on replay.
    "storage_seeds": {
      **MANIFEST_NEWS["storage_seeds"],
      "unordered.json": {"z": 1, "a": 2},
    },
  }
  r1 = _install_v1(client, auth, base, m, JSX_MULTI)
  assert r1.status_code == 201, r1.text
  data_dir = Path(get_settings().data_dir)
  app_dir = data_dir / "apps" / "on-conflict"
  jsx_file = app_dir / "index.jsx"

  local = JSX_MULTI.replace("ORIGINAL TITLE", "AGENT TITLE")
  jsx_file.write_text(local)

  # Upstream v2 edits the SAME title line differently → conflict.
  jsx_v2 = JSX_MULTI.replace("ORIGINAL TITLE", "UPSTREAM TITLE")
  r2 = _update_v2(client, auth, base, {**m, "version": "2.0.0"}, jsx_v2)
  assert r2.status_code == 201, r2.text
  payload = r2.json()
  assert payload["mode"] == "conflict"
  assert payload["version"] == "1.0.0"
  assert payload["upstream_version"] == "2.0.0"
  assert "index.jsx" in payload["conflict_paths"]
  assert payload["reconciliation"]["unresolved_conflict_paths"] == [
    "index.jsx",
  ]

  # The update attempt itself does not write conflict markers or leave a merge
  # in progress. The owner must click Resolve in chat before that happens.
  served = jsx_file.read_text()
  assert served == local
  assert "<<<<<<<" not in served and ">>>>>>>" not in served
  assert not (app_dir / ".git" / "MERGE_HEAD").exists()
  pending = app_dir / ".git" / "mobius-pending-update" / "receipt.json"
  assert pending.is_file()

  # The DB row is NOT stamped with the upstream bytes — served version stays
  # local/old until the agent resolves; the new upstream is recorded for it.
  from app.models import App
  from app.database import SessionLocal
  db = SessionLocal()
  try:
    app = db.query(App).filter(App.slug == "on-conflict").first()
    assert app.jsx_source != jsx_v2
    assert "UPSTREAM TITLE" not in app.jsx_source
    assert app.upstream_commit
  finally:
    db.close()

  # The unresolved/resumable receipt is itself an update signal. This check is
  # local and must not depend on another upstream fetch.
  update = client.get(f"/api/apps/{payload['id']}/update-check", headers=auth)
  assert update.status_code == 200, update.text
  assert update.json()["update_available"] is True
  assert update.json()["pending_update_state"] == "needs_resolution"

  # The pre-install review reports the same pending state, so the Store can
  # block the install instead of re-entering the resolver.
  def preview_state():
    with _git_update_source(
      _git_candidate({**m, "version": "2.0.0"}, jsx_v2),
    ):
      preview = client.get(
        f"/api/apps/{payload['id']}/update-candidate-preview", headers=auth,
      )
    assert preview.status_code == 200, preview.text
    return preview.json()["pending_update_state"]

  assert preview_state() == "needs_resolution"
  assert update.json()["needs_resolution"] is True
  assert update.json()["upstream_version"] == "2.0.0"
  bypass = client.patch(
    f"/api/apps/{payload['id']}",
    headers=auth,
    json={"jsx_source": "export default function App(){return <div>bypass</div>}"},
  )
  assert bypass.status_code == 422, bypass.text

  # Opening the resolver merges in a private checkout inside the app's git
  # directory. The served source directory is never half-merged.
  resolver = client.post(
    f"/api/apps/{payload['id']}/conflict-resolver-chat", headers=auth,
    json={"resolution_policy": "preserve_local"},
  )
  assert resolver.status_code == 200, resolver.text
  checkout = app_dir / ".git" / "mobius-pending-update" / "worktree"
  assert "<<<<<<<" in (checkout / "index.jsx").read_text()
  assert jsx_file.read_text() == local
  assert not (app_dir / ".git" / "MERGE_HEAD").exists()

  # The live app stays editable while the resolver works: an ordinary apply
  # of an unrelated line is accepted, and later merged into the resolution.
  late = local.replace("ORIGINAL FOOTER", "LATE FOOTER")
  jsx_file.write_text(late)
  applied = client.post(
    "/api/apps/apply", headers=auth, json={"source_dir": str(app_dir)},
  )
  assert applied.status_code == 200, applied.text

  (checkout / "index.jsx").write_text(
    JSX_MULTI.replace("ORIGINAL TITLE", "RESOLVED TITLE"),
  )
  pending_update = client.get(
    f"/api/apps/{payload['id']}/update-check", headers=auth,
  )
  assert pending_update.json()["pending_update_state"] == "needs_resolution"
  _resolve_in(checkout, {})
  resolved_update = client.get(
    f"/api/apps/{payload['id']}/update-check", headers=auth,
  )
  assert resolved_update.json()["pending_update_state"] == "replay_pending"
  assert preview_state() == "replay_pending"
  redundant_resolver = client.post(
    f"/api/apps/{payload['id']}/conflict-resolver-chat", headers=auth,
  )
  assert redundant_resolver.status_code == 200, redundant_resolver.text
  assert redundant_resolver.json()["created"] is False

  replay_responses = {
    base + "index.jsx": (200, jsx_v2.encode()),
    base + "icon.png": (200, _png_bytes()),
    base + "prompt.md": (200, b"v2 prompt"),
    base + "fetch.sh": (200, b""),
  }
  with patch(
    "app.install.httpx.AsyncClient",
    side_effect=_fake_async_client(replay_responses),
  ):
    replayed = client.post(
      "/api/apps/resolve-update",
      headers=auth,
      json={"source_dir": str(app_dir)},
    )
  assert replayed.status_code == 200, replayed.text
  assert replayed.json()["mode"] == "updated"

  expected = JSX_MULTI.replace("ORIGINAL TITLE", "RESOLVED TITLE").replace(
    "ORIGINAL FOOTER", "LATE FOOTER",
  )
  db = SessionLocal()
  try:
    app = db.query(App).filter(App.slug == "on-conflict").first()
    assert app.version == "2.0.0"
    assert app.jsx_source == expected
  finally:
    db.close()
  assert jsx_file.read_text() == expected
  assert not checkout.exists()
  assert not pending.exists()
  settled = client.get(f"/api/apps/{payload['id']}/update-check", headers=auth)
  assert settled.json()["pending_update_state"] == "none"


def test_version_only_conflict_auto_resolves_to_upstream(
  client, auth, bypass_url_validation,
):
  """A conflict CONFINED to the app's version identifier must NOT spawn a
  resolver: install auto-resolves it to the upstream version and returns
  mode='update'. This exercises the full wiring (install_from_manifest →
  app_git.resolve_benign_conflict), not just the git helper."""
  base = "https://ver-only.test/repo/"
  m = {**MANIFEST_NEWS, "id": "ver-only"}
  jsx_v1 = (
    'const APP_VERSION = "1.0.0"\n'
    "export default function App() { return <div>ok</div> }\n"
  )
  r1 = _install_v1(client, auth, base, m, jsx_v1)
  assert r1.status_code == 201, r1.text

  data_dir = Path(get_settings().data_dir)
  jsx_file = data_dir / "apps" / "ver-only" / "index.jsx"
  # A prior local "agent edit" bumped only the version constant.
  jsx_file.write_text(jsx_v1.replace('"1.0.0"', '"1.0.1"'))

  # The release bumps the same constant — a version-only clash.
  jsx_v2 = jsx_v1.replace('"1.0.0"', '"2.0.0"')
  r2 = _update_v2(client, auth, base, {**m, "version": "2.0.0"}, jsx_v2)
  assert r2.status_code == 201, r2.text
  payload = r2.json()
  assert payload["mode"] == "update", payload  # auto-resolved, no conflict chat
  assert 'APP_VERSION = "2.0.0"' in jsx_file.read_text()  # upstream version won


def test_resolved_conflict_changed_candidate_fails_closed_and_clears_receipt(
  client, auth, bypass_url_validation,
):
  """A moving URL cannot mix release-C artifacts into a release-B resolve.

  Release B can never be replayed again, so its receipt is cleared: the live
  version stays, and the next update check offers the new candidate instead
  of reporting a pending update that can never finish.
  """
  from app.models import App
  from app.database import SessionLocal

  base = "https://resolve-digest.test/repo/"
  manifest_v1 = {**MANIFEST_NEWS, "id": "resolve-digest"}
  installed = _install_v1(client, auth, base, manifest_v1, JSX_MULTI)
  assert installed.status_code == 201, installed.text
  app_id = installed.json()["id"]

  data_dir = Path(get_settings().data_dir)
  app_dir = data_dir / "apps" / "resolve-digest"
  jsx_file = app_dir / "index.jsx"
  jsx_file.write_text(JSX_MULTI.replace("ORIGINAL TITLE", "LOCAL TITLE"))
  jsx_v2 = JSX_MULTI.replace("ORIGINAL TITLE", "UPSTREAM TITLE")
  conflicted = _update_v2(
    client, auth, base, {**manifest_v1, "version": "2.0.0"}, jsx_v2,
  )
  assert conflicted.status_code == 201, conflicted.text
  assert conflicted.json()["mode"] == "conflict"

  resolver = client.post(
    f"/api/apps/{app_id}/conflict-resolver-chat", headers=auth,
    json={"resolution_policy": "preserve_local"},
  )
  assert resolver.status_code == 200, resolver.text
  resolved = JSX_MULTI.replace("ORIGINAL TITLE", "RESOLVED TITLE")
  checkout = app_dir / ".git" / "mobius-pending-update" / "worktree"
  _resolve_in(checkout, {"index.jsx": resolved})
  pending = app_dir / ".git" / "mobius-pending-update" / "receipt.json"
  bundle = Path(installed.json()["compiled_path"])
  old_bundle = bundle.read_bytes()

  # Only a seed byte moved at the same URL/version. The replay must reject the
  # whole candidate before changing any DB/static/live-bundle state.
  changed_responses = {
    base + "index.jsx": (200, jsx_v2.encode()),
    base + "icon.png": (200, _png_bytes()),
    base + "prompt.md": (200, b"release C changed this byte"),
    base + "fetch.sh": (200, b""),
  }

  with patch(
    "app.install.httpx.AsyncClient",
    side_effect=_fake_async_client(changed_responses),
  ):
    replayed = client.post(
      "/api/apps/resolve-update",
      headers=auth,
      json={"source_dir": str(app_dir)},
    )
  assert replayed.status_code == 409, replayed.text
  assert replayed.json()["detail"]["code"] == "pending_update_changed"

  db = SessionLocal()
  try:
    app = db.query(App).filter(App.id == app_id).first()
    assert app.version == "1.0.0"
    assert app.jsx_source == JSX_MULTI
    assert app.conflict_resolver_chat_id is None
    assert app.conflict_resolver_upstream_commit is None
  finally:
    db.close()
  assert bundle.read_bytes() == old_bundle
  assert not (app_dir / ".git" / "MERGE_HEAD").exists()
  assert jsx_file.read_text() == JSX_MULTI.replace("ORIGINAL TITLE", "LOCAL TITLE")
  assert not pending.exists()
  assert not checkout.exists()
  recheck = _update_check(
    client, auth, base, app_id, {**manifest_v1, "version": "3.0.0"}, jsx_v2,
  )
  assert recheck.status_code == 200, recheck.text
  assert recheck.json()["pending_update_state"] == "none"
  assert recheck.json()["upstream_version"] == "3.0.0"


def test_resolved_conflict_converges_static_metadata_and_bundle_once(
  client, auth, bypass_url_validation,
):
  """CubeRun-class add/drop assets land with source and manifest metadata."""
  from app.models import App
  from app.database import SessionLocal

  base = "https://resolve-static.test/repo/"
  manifest_v1 = {
    **MANIFEST_NEWS,
    "id": "resolve-static",
    "icon": None,
    "storage_seeds": {},
    "schedule": None,
    "static_assets": {"old.js": "build/old.js"},
  }
  responses_v1 = {
    base + "mobius.json": (200, json.dumps(manifest_v1).encode()),
    base + "index.jsx": (200, JSX_MULTI.encode()),
    base + "build/old.js": (200, b"window.release='v1'"),
  }
  with patch(
    "app.install.httpx.AsyncClient",
    side_effect=_fake_async_client(responses_v1),
  ):
    installed = client.post(
      "/api/apps/install", headers=auth,
      json={"manifest_url": base + "mobius.json"},
    )
  assert installed.status_code == 201, installed.text
  app_id = installed.json()["id"]

  data_dir = Path(get_settings().data_dir)
  app_dir = data_dir / "apps" / "resolve-static"
  jsx_file = app_dir / "index.jsx"
  jsx_file.write_text(JSX_MULTI.replace("ORIGINAL TITLE", "LOCAL TITLE"))
  jsx_v2 = JSX_MULTI.replace("ORIGINAL TITLE", "UPSTREAM TITLE")
  manifest_v2 = {
    **manifest_v1,
    "version": "2.0.0",
    "offline_capable": True,
    "static_assets": {"new.js": "build/new.js"},
  }
  responses_v2 = {
    base + "mobius.json": (200, json.dumps(manifest_v2).encode()),
    base + "index.jsx": (200, jsx_v2.encode()),
    base + "build/new.js": (200, b"window.release='v2'"),
  }
  with patch(
    "app.install.httpx.AsyncClient",
    side_effect=_fake_async_client(responses_v2),
  ):
    conflicted = client.post(
      "/api/apps/install", headers=auth,
      json={"manifest_url": base + "mobius.json"},
    )
  assert conflicted.status_code == 201, conflicted.text
  assert conflicted.json()["mode"] == "conflict"
  assert (app_dir / "static" / "old.js").read_bytes() == b"window.release='v1'"
  assert not (app_dir / "static" / "new.js").exists()

  resolver = client.post(
    f"/api/apps/{app_id}/conflict-resolver-chat", headers=auth,
    json={"resolution_policy": "preserve_local"},
  )
  assert resolver.status_code == 200, resolver.text
  resolved = JSX_MULTI.replace("ORIGINAL TITLE", "RESOLVED TITLE")
  checkout = app_dir / ".git" / "mobius-pending-update" / "worktree"
  _resolve_in(checkout, {"index.jsx": resolved})

  replay_responses = {
    base + "index.jsx": (200, jsx_v2.encode()),
    base + "build/new.js": (200, b"window.release='v2'"),
  }

  with patch(
    "app.install.httpx.AsyncClient",
    side_effect=_fake_async_client(replay_responses),
  ):
    replayed = client.post(
      "/api/apps/resolve-update",
      headers=auth,
      json={"source_dir": str(app_dir)},
    )
  assert replayed.status_code == 200, replayed.text
  assert replayed.json()["mode"] == "updated"

  db = SessionLocal()
  try:
    app = db.query(App).filter(App.id == app_id).first()
    assert app.version == "2.0.0"
    assert app.offline_capable is True
    assert app.jsx_source == resolved
  finally:
    db.close()
  assert not (app_dir / "static" / "old.js").exists()
  assert (app_dir / "static" / "new.js").read_bytes() == b"window.release='v2'"
  assert not (app_dir / ".git" / "mobius-pending-update").exists()


def test_clean_merge_with_unreadable_bytes_is_treated_as_conflict(
  client, auth, bypass_url_validation, monkeypatch,
):
  """A clean merge VERDICT whose merged tree has NO index.jsx (an unreadable
  tree) must NOT fall through to a silent pure-upstream overwrite + single-parent
  commit — that strands the merge base and resolves the NEXT update to stale
  local content. The fix routes it to the same safe path as a real conflict:
  local source is preserved (served version unchanged) and the new upstream is
  recorded for an agent-resolution pass. Regression for the clean-verdict-no-
  entry gap."""
  base = "https://on-cleanempty.test/repo/"
  m = {**MANIFEST_NEWS, "id": "on-cleanempty"}
  r1 = _install_v1(client, auth, base, m, JSX_MULTI)
  assert r1.status_code == 201, r1.text
  data_dir = Path(get_settings().data_dir)
  app_dir = data_dir / "apps" / "on-cleanempty"
  jsx_file = app_dir / "index.jsx"

  # Local edit (diverged) that collides with the upstream edit below.
  jsx_file.write_text(JSX_MULTI.replace("ORIGINAL TITLE", "AGENT TITLE"))
  jsx_v2 = JSX_MULTI.replace("ORIGINAL TITLE", "UPSTREAM TITLE")

  # Force a clean merge verdict whose merged tree can't be read into an
  # index.jsx — the contract violation the fix guards against (clean status
  # normally implies the entry is in the tree). merge_upstream returns clean with
  # a tree oid, but read_merged_tree yields a dict WITHOUT index.jsx.
  from app.app_git import MergeResult
  monkeypatch.setattr(
    "app.app_git.merge_upstream",
    lambda *a, **k: MergeResult(status="clean", merged_tree_oid="deadbeef"),
  )
  monkeypatch.setattr(
    "app.app_git.read_merged_tree",
    lambda *a, **k: {},
  )

  r2 = _update_v2(client, auth, base, {**m, "version": "2.0.0"}, jsx_v2)
  assert r2.status_code == 201, r2.text
  payload = r2.json()
  assert payload["mode"] == "conflict", payload
  assert "index.jsx" in payload["conflict_paths"]

  from app.models import App
  from app.database import SessionLocal
  db = SessionLocal()
  try:
    app = db.query(App).filter(App.slug == "on-cleanempty").first()
    # Local source preserved (NOT clobbered with pure upstream); the new
    # upstream provenance recorded for the resolution pass.
    assert "UPSTREAM TITLE" not in app.jsx_source
    assert app.upstream_commit
  finally:
    db.close()


def test_conflicting_update_returns_conflict_without_auto_spawning(
  client, auth, bypass_url_validation,
):
  """A conflicting update returns mode=conflict and leaves source untouched.
  It does NOT auto-spawn a resolver chat, materialize markers, or fire a
  notification. Whether to involve the agent is the owner's call, made via the
  store's click-gated "Resolve in chat" affordance — auto-spawning here preempted
  that choice and raced a duplicate chat against the store's own. A repeated
  conflict behaves the same."""
  base = "https://spawn-conflict.test/repo/"
  m = {**MANIFEST_NEWS, "id": "spawn-conflict", "name": "Spawn Conflict"}
  r1 = _install_v1(client, auth, base, m, JSX_MULTI)
  assert r1.status_code == 201, r1.text
  data_dir = Path(get_settings().data_dir)
  jsx_file = data_dir / "apps" / "spawn-conflict" / "index.jsx"

  local = JSX_MULTI.replace("ORIGINAL TITLE", "AGENT TITLE")
  jsx_file.write_text(local)
  jsx_v2 = JSX_MULTI.replace("ORIGINAL TITLE", "UPSTREAM TITLE")
  r2 = _update_v2(client, auth, base, {**m, "version": "2.0.0"}, jsx_v2)
  assert r2.status_code == 201, r2.text
  assert r2.json()["mode"] == "conflict"
  assert r2.json()["conflict_paths"]  # the store surfaces these to the owner
  # No markers until the owner clicks Resolve in chat; the app keeps serving its
  # prior version meanwhile.
  assert jsx_file.read_text() == local
  assert "<<<<<<<" not in jsx_file.read_text()

  from app.models import Chat, Notification
  from app.database import SessionLocal
  db = SessionLocal()
  try:
    # No resolver chat was auto-spawned and no app_conflict notification fired.
    assert db.query(Chat).filter(Chat.title.like("%Spawn Conflict%")).count() == 0
    assert (
      db.query(Notification)
      .filter(Notification.source_type == "app_conflict")
      .count()
      == 0
    )
  finally:
    db.close()

  # A repeated conflicting update still just returns mode=conflict with no chat
  # and no live source mutation.
  jsx_v3 = JSX_MULTI.replace("ORIGINAL TITLE", "UPSTREAM TITLE 3")
  r3 = _update_v2(client, auth, base, {**m, "version": "3.0.0"}, jsx_v3)
  assert r3.status_code == 201, r3.text
  assert r3.json()["mode"] == "conflict"
  assert jsx_file.read_text() == local
  db = SessionLocal()
  try:
    assert db.query(Chat).filter(Chat.title.like("%Spawn Conflict%")).count() == 0
  finally:
    db.close()


def test_conflict_resolver_merges_in_private_checkout_before_its_turn(
  client, auth, bypass_url_validation, monkeypatch,
):
  """Neither the update nor the resolver touches the served source; the
  resolver's first turn starts with the real merge already in its checkout."""
  from app import install

  base = "https://click-conflict.test/repo/"
  m = {**MANIFEST_NEWS, "id": "click-conflict", "name": "Click Conflict"}
  r1 = _install_v1(client, auth, base, m, JSX_MULTI)
  assert r1.status_code == 201, r1.text
  app_id = r1.json()["id"]
  data_dir = Path(get_settings().data_dir)
  app_dir = data_dir / "apps" / "click-conflict"
  jsx_file = app_dir / "index.jsx"
  checkout = pending_update.pending_update_worktree(app_dir)

  local = JSX_MULTI.replace("ORIGINAL TITLE", "AGENT TITLE")
  jsx_file.write_text(local)
  jsx_v2 = JSX_MULTI.replace("ORIGINAL TITLE", "UPSTREAM TITLE")
  r2 = _update_v2(client, auth, base, {**m, "version": "2.0.0"}, jsx_v2)
  assert r2.status_code == 201, r2.text
  assert r2.json()["mode"] == "conflict"
  assert jsx_file.read_text() == local
  assert not checkout.exists()

  async def fake_start_turn(db, chat_id, title, content, provider):
    assert app_git.merge_in_progress(checkout)
    assert str(checkout) in content
    assert "## Click Conflict to v2.0.0" in content
    return True

  monkeypatch.setattr(
    "app.routes.apps._start_conflict_resolver_turn",
    fake_start_turn,
  )
  monkeypatch.setattr(
    "app.background_agents.resolve_background_chat_choice",
    lambda data_dir, db: {
      "provider": "codex",
      "agent_settings": {"model": "gpt-5.5", "effort": "xhigh"},
    },
  )
  r3 = client.post(f"/api/apps/{app_id}/conflict-resolver-chat", headers=auth)
  assert r3.status_code == 200, r3.text
  payload = r3.json()
  assert payload["chat_id"]
  assert payload["created"] is True
  assert payload["started"] is True
  from app.database import SessionLocal
  db = SessionLocal()
  try:
    resolver = db.get(models.Chat, payload["chat_id"])
    assert resolver.provider == "codex"
    assert resolver.agent_settings_json["model"] == "gpt-5.5"
    assert resolver.agent_settings_json["effort"] == "xhigh"
  finally:
    db.close()

  materialized = (checkout / "index.jsx").read_text()
  assert "<<<<<<<" in materialized and ">>>>>>>" in materialized
  assert "AGENT TITLE" in materialized and "UPSTREAM TITLE" in materialized
  assert jsx_file.read_text() == local
  assert not (app_dir / ".git" / "MERGE_HEAD").exists()


def _prepare_conflict_resolver_apps(client, auth, suffixes):
  apps = []
  for suffix in suffixes:
    base = f"https://batch-conflict-{suffix}.test/repo/"
    manifest = {
      **MANIFEST_NEWS,
      "id": f"batch-conflict-{suffix}",
      "name": f"Batch Conflict {suffix.title()}",
    }
    installed = _install_v1(client, auth, base, manifest, JSX_MULTI)
    assert installed.status_code == 201, installed.text
    app_dir = (
      Path(get_settings().data_dir) / "apps" / f"batch-conflict-{suffix}"
    )
    app_dir.joinpath("index.jsx").write_text(
      JSX_MULTI.replace("ORIGINAL TITLE", f"LOCAL {suffix.upper()}"),
    )
    updated = _update_v2(
      client,
      auth,
      base,
      {**manifest, "version": "2.0.0"},
      JSX_MULTI.replace("ORIGINAL TITLE", f"UPSTREAM {suffix.upper()}"),
    )
    assert updated.status_code == 201, updated.text
    assert updated.json()["mode"] == "conflict"
    apps.append((installed.json()["id"], app_dir, manifest["name"]))
  return apps


def test_update_check_reports_the_live_chat_working_on_a_pending_update(
  client, auth, bypass_url_validation, monkeypatch,
):
  """The Store says who works on a blocked update, and when that chat waits
  for the owner; an app checking only itself hears nothing of the chat."""
  from app.auth import create_app_token
  from app.database import SessionLocal

  async def start_turn(*_args, **_kwargs):
    return True

  monkeypatch.setattr("app.routes.apps._start_conflict_resolver_turn", start_turn)
  running = set()
  monkeypatch.setattr("app.chat.is_chat_running", running.__contains__)
  app_id, _dir, _name = _prepare_conflict_resolver_apps(client, auth, ("live",))[0]

  def resolver(headers=auth):
    response = client.get(f"/api/apps/{app_id}/update-check", headers=headers)
    assert response.status_code == 200, response.text
    assert response.json()["pending_update_state"] == "needs_resolution"
    return response.json()["resolver"]

  assert resolver() is None
  opened = client.post(f"/api/apps/{app_id}/conflict-resolver-chat", headers=auth)
  assert opened.status_code == 200, opened.text
  chat_id = opened.json()["chat_id"]
  def says(handoff, **flags):
    return {"chat_id": chat_id, "handoff": handoff, "running": False,
            "awaiting_owner": False, "needs_owner": False, **flags}

  assert resolver() == says("none")

  running.add(chat_id)
  assert resolver() == says("working", running=True)

  # Stopped at a usage limit: it is not working, and by default only the
  # owner's Resume in that chat moves it.
  running.clear()
  with SessionLocal() as db:
    db.add(models.ChatRun(
      id="resolver-run", chat_id=chat_id, status="parked", park_reason="limit",
      parked_until=now_naive_utc() + timedelta(days=2),
    ))
    db.commit()
  assert resolver() == says("recovery")
  with SessionLocal() as db:
    db.get(models.Chat, chat_id).auto_resume_on_limit = True
    db.commit()
  assert resolver() == says("automatic")
  with SessionLocal() as db:
    db.get(models.ChatRun, "resolver-run").status = "completed"
    db.commit()

  # Its turn ended on a saved wait it continues from by itself.
  with SessionLocal() as db:
    db.add(models.ChatWait(
      id="resolver-wait", chat_id=chat_id, description="the build",
      kind="timer", status="armed", next_check_at=now_naive_utc() + timedelta(hours=1),
      deadline_at=now_naive_utc() + timedelta(hours=1),
    ))
    db.commit()
  assert resolver() == says("automatic")
  with SessionLocal() as db:
    db.delete(db.get(models.ChatWait, "resolver-wait"))
    db.commit()

  with SessionLocal() as db:
    db.get(models.Chat, chat_id).pending_question_id = "question-1"
    db.commit()
  waiting = says("owner_input", awaiting_owner=True, needs_owner=True)
  assert resolver() == waiting

  monkeypatch.setattr("app.app_consent.session_valid", lambda *_args: True)
  with SessionLocal() as db:
    owner = db.query(models.Owner).one()
    token = create_app_token(
      app_id, owner.username, owner.token_epoch, db.get(models.App, app_id).token_nonce,
    )
  as_app = {"Authorization": f"Bearer {token}"}
  assert resolver(as_app) is None
  with SessionLocal() as db:
    db.get(models.App, app_id).manage_apps = True
    db.commit()
  assert resolver(as_app) == waiting

  # A chat left over from an earlier release of the update is not this one's.
  with SessionLocal() as db:
    db.get(models.App, app_id).conflict_resolver_upstream_commit = "0" * 40
    db.commit()
  assert resolver() is None


def test_conflict_resolver_batch_uses_one_chat_for_every_selected_app(
  client, auth, bypass_url_validation, monkeypatch,
):
  # The published Store sends every blocked update in one request. Exercise
  # real preparation and each recorded upstream version in the seed message.
  apps = _prepare_conflict_resolver_apps(client, auth, ("one", "two"))
  app_ids = [app_id for app_id, _path, _name in apps]

  from app import providers
  monkeypatch.setattr(providers.CodexProvider, "check_auth", lambda self, data_dir: None)
  starts = []

  async def fake_start_turn(db, chat_id, title, content, provider):
    # Mirrors the real helper's idempotence: only an unstarted chat starts.
    started = chat_id not in {start["chat_id"] for start in starts}
    starts.append({"chat_id": chat_id, "content": content})
    return started

  monkeypatch.setattr(
    "app.routes.apps._start_conflict_resolver_turn",
    fake_start_turn,
  )
  monkeypatch.setattr(
    "app.background_agents.resolve_background_chat_choice",
    lambda data_dir, db: {
      "provider": "codex",
      "agent_settings": {"model": "gpt-5.5", "effort": "xhigh"},
    },
  )
  response = client.post(
    "/api/apps/conflict-resolver-batch",
    headers=auth,
    json={"app_ids": app_ids, "resolution_policy": "preserve_local",
          "agent": {"provider": "codex", "model": "gpt-5.5", "effort": "high"}},
  )
  assert response.status_code == 200, response.text
  body = response.json()
  assert body["created"] is True
  assert body["started"] is True
  assert len(starts) == 1
  assert starts[0]["chat_id"] == body["chat_id"]
  for _id, _path, name in apps:
    assert f"## {name} to v2.0.0" in starts[0]["content"]
    assert f'python "$SCRIPTS_DIR/resolve_app_update.py" {_path}' in starts[0]["content"]
  # One real merge per app, each in its private checkout; the served source
  # directories are never half-merged.
  assert all(
    app_git.merge_in_progress(pending_update.pending_update_worktree(path))
    and not (path / ".git" / "MERGE_HEAD").exists()
    for _id, path, _name in apps
  )

  from app.database import SessionLocal
  db = SessionLocal()
  try:
    stored = db.query(models.App).filter(models.App.id.in_(app_ids)).all()
    assert {app.conflict_resolver_chat_id for app in stored} == {
      body["chat_id"],
    }
    resolver = db.get(models.Chat, body["chat_id"])
    assert resolver.provider == "codex"
    assert resolver.agent_settings_json["model"] == "gpt-5.5"
    assert resolver.agent_settings_json["effort"] == "high"
  finally:
    db.close()

  repeated = client.post(
    "/api/apps/conflict-resolver-batch",
    headers=auth,
    json={"app_ids": [*reversed(app_ids), app_ids[0]],
          "agent": {"provider": "codex", "model": "gpt-5.4", "effort": "low"}},
  )
  assert repeated.status_code == 200, repeated.text
  assert repeated.json() == {
    "chat_id": body["chat_id"],
    "created": False,
    "started": False,
  }
  assert [start["chat_id"] for start in starts] == [body["chat_id"]] * 2


@pytest.mark.parametrize("running_check", [
  "running", "parked", "resume_pending", "in_process",
  "waiting_for_owner", "waiting_in_process", "queued_owner",
])
@pytest.mark.parametrize("selection", ["overlap", "subset", "single"])
def test_conflict_resolver_cannot_displace_a_running_batch(
  client, auth, bypass_url_validation, monkeypatch, running_check, selection,
):
  from app.database import SessionLocal

  apps = _prepare_conflict_resolver_apps(client, auth, ("one", "two", "three"))
  ids = [item[0] for item in apps]
  first = client.post(
    "/api/apps/conflict-resolver-batch", headers=auth,
    json={"app_ids": ids[:2]},
  )
  assert first.status_code == 200, first.text
  chat_id = first.json()["chat_id"]
  running = True
  with SessionLocal() as db:
    run = db.query(models.ChatRun).filter_by(chat_id=chat_id).one()
    run.status = (
      running_check if running_check in models.NONTERMINAL_RUN_STATUSES else "completed"
    )
    if running_check == "waiting_for_owner":
      db.get(models.Chat, chat_id).pending_question_id = "resolver-owner-question"
    db.commit()
  if running_check == "queued_owner":
    from app.chat_writer import AppendPending, CancelPending, get_writer
    get_writer().submit(AppendPending(
      chat_id=chat_id, user_msg={
        "role": "user", "content": "Please continue", "ts": 1, "cid": "queued-owner",
      },
    )).result(timeout=5)
  monkeypatch.setattr(
    "app.questions.is_waiting",
    lambda cid: running_check == "waiting_in_process" and running and cid == chat_id,
  )
  monkeypatch.setattr(
    "app.chat.is_chat_running",
    lambda cid: running_check == "in_process" and running and cid == chat_id,
  )
  with SessionLocal() as db:
    chat_count = db.query(models.Chat).count()
    original_bindings = [
      (db.get(models.App, app_id).conflict_resolver_chat_id,
       db.get(models.App, app_id).conflict_resolver_upstream_commit)
      for app_id in ids
    ]

  # A busy chat is reusable even for a subset, without touching its checkout.
  exact = client.post(
    "/api/apps/conflict-resolver-batch", headers=auth,
    json={"app_ids": ids[:2]},
  )
  assert exact.status_code == 200, exact.text
  assert exact.json() == {"chat_id": chat_id, "created": False, "started": False}
  selected = ids[1:] if selection == "overlap" else ids[1:2]

  def request():
    return client.post(
      f"/api/apps/{selected[0]}/conflict-resolver-chat"
      if selection == "single" else "/api/apps/conflict-resolver-batch",
      headers=auth, json={"app_ids": selected} if selection != "single" else {},
    )

  def cannot_park(*args):
    pytest.fail("A refused request must not touch a running resolver's checkout")

  with monkeypatch.context() as guard:
    guard.setattr("app.routes.apps._park_pending_update", cannot_park)
    blocked = request()
  if selection != "overlap":
    assert blocked.status_code == 200, blocked.text
    assert blocked.json() == {"chat_id": chat_id, "created": False, "started": False}
    return
  assert blocked.status_code == 409, blocked.text
  detail = blocked.json()["detail"]
  assert detail["code"] == "conflict_resolver_running"
  assert detail["chat_id"] == chat_id
  assert detail["app_ids"] == ids[:2]
  assert apps[0][2] in detail["message"]
  assert "Wait" not in detail["message"]
  with SessionLocal() as db:
    assert db.query(models.Chat).count() == chat_count
    assert [
      (db.get(models.App, app_id).conflict_resolver_chat_id,
       db.get(models.App, app_id).conflict_resolver_upstream_commit)
      for app_id in ids
    ] == original_bindings

  running = False
  if running_check == "queued_owner":
    get_writer().submit(CancelPending(chat_id=chat_id, cid="queued-owner")).result(timeout=5)
  with SessionLocal() as db:
    db.query(models.ChatRun).filter_by(chat_id=chat_id).one().status = "completed"
    db.get(models.Chat, chat_id).pending_question_id = None
    db.commit()
  admitted = request()
  assert admitted.status_code == 200, admitted.text
  assert admitted.json()["created"] is True
  assert admitted.json()["chat_id"] != chat_id
  with SessionLocal() as db:
    assert db.get(models.App, ids[0]).conflict_resolver_chat_id is None
    assert all(
      db.get(models.App, app_id).conflict_resolver_chat_id == admitted.json()["chat_id"]
      for app_id in selected
    )


def test_conflict_resolver_start_is_serialized_with_overlapping_request(
  client, auth, bypass_url_validation, monkeypatch,
):
  from app import fs_locks
  from app.database import SessionLocal
  from app.routes import apps as routes
  from contextlib import asynccontextmanager
  from fastapi import HTTPException

  apps = _prepare_conflict_resolver_apps(client, auth, ("one", "two", "three"))
  ids = [item[0] for item in apps]

  async def compete():
    lifecycle = asyncio.Lock()
    start_entered, release_start, second_attempt = (
      asyncio.Event(), asyncio.Event(), asyncio.Event(),
    )
    starts, running = [], set()
    attempts = 0

    @asynccontextmanager
    async def observed_lifecycle():
      nonlocal attempts
      attempts += 1
      if attempts == 2:
        second_attempt.set()
      async with lifecycle:
        yield

    async def start_turn(db, chat_id, *_args):
      starts.append(chat_id)
      start_entered.set()
      await release_start.wait()
      running.add(chat_id)
      return True

    monkeypatch.setattr(fs_locks, "install_uninstall_lock", observed_lifecycle)
    monkeypatch.setattr(routes, "_start_conflict_resolver_turn", start_turn)
    monkeypatch.setattr("app.run_state.has_run_in", lambda db, cid, statuses: cid in running)
    monkeypatch.setattr("app.chat.is_chat_running", lambda cid: False)
    with SessionLocal() as first_db, SessionLocal() as second_db:
      first = asyncio.create_task(routes._create_conflict_resolver_chat(first_db, ids[:2]))
      second = None
      try:
        await start_entered.wait()
        assert lifecycle.locked()
        second = asyncio.create_task(routes._create_conflict_resolver_chat(second_db, ids[1:]))
        await second_attempt.wait()
        # Do not expose the newly bound chat as idle to a competing request
        # while its durable start is still awaiting the writer.
        assert lifecycle.locked()
        assert not second.done()
        assert not pending_update.pending_update_worktree(apps[2][1]).exists()
        release_start.set()
        opened = await first
        with pytest.raises(HTTPException) as blocked:
          await second
        assert blocked.value.status_code == 409
        assert blocked.value.detail["chat_id"] == opened.chat_id
        assert blocked.value.detail["app_ids"] == ids[:2]
        assert starts == [opened.chat_id]
      finally:
        release_start.set()
        tasks = [task for task in (first, second) if task is not None]
        for task in tasks:
          if not task.done():
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

  asyncio.run(asyncio.wait_for(compete(), timeout=10))


def test_clean_store_install_clears_pending_receipt_and_resolver_binding(
  client, auth, bypass_url_validation, monkeypatch,
):
  from app import fs_locks
  from app.database import SessionLocal

  apps = _prepare_conflict_resolver_apps(client, auth, ("one",))
  app_id, app_dir, _name = apps[0]
  opened = client.post(f"/api/apps/{app_id}/conflict-resolver-chat", headers=auth)
  assert opened.status_code == 200, opened.text
  assert pending_update.pending_update_receipt_file(app_dir).exists()
  drop_worktree = pending_update._drop_pending_update_worktree

  def cleanup_under_source_lock(source_dir):
    # This callback runs in the cleanup worker, after install released its
    # materialization lock. Publication must still be excluded here.
    assert fs_locks.source_dir_lock(str(source_dir)).locked()
    drop_worktree(source_dir)

  monkeypatch.setattr(pending_update, "_drop_pending_update_worktree", cleanup_under_source_lock)
  # A later Store release agrees with the owner's local title, so a normal
  # install supersedes the blocked update without using resolve-update.
  updated = _update_v2(
    client, auth, "https://batch-conflict-one.test/repo/",
    {**MANIFEST_NEWS, "id": "batch-conflict-one", "name": apps[0][2],
     "version": "3.0.0"},
    JSX_MULTI.replace("ORIGINAL TITLE", "LOCAL ONE"),
  )
  assert updated.status_code == 201, updated.text
  assert updated.json()["mode"] == "update"
  assert not pending_update.pending_update_receipt_file(app_dir).exists()
  assert not pending_update.pending_update_worktree(app_dir).exists()
  with SessionLocal() as db:
    app = db.get(models.App, app_id)
    assert app.conflict_resolver_chat_id is None
    assert app.conflict_resolver_upstream_commit is None


@pytest.mark.parametrize("failure", ["commit", "worktree"])
def test_successful_install_is_not_failed_by_pending_cleanup(
  client, auth, bypass_url_validation, monkeypatch, failure,
):
  from app.database import SessionLocal
  from sqlalchemy.exc import SQLAlchemyError

  apps = _prepare_conflict_resolver_apps(client, auth, ("one",))
  app_id, app_dir, name = apps[0]
  opened = client.post(f"/api/apps/{app_id}/conflict-resolver-chat", headers=auth)
  assert opened.status_code == 200, opened.text
  clear_pending = install.clear_pending_conflict_update

  async def fail_cleanup(db, app, *, completed=False):
    if failure == "commit":
      with patch.object(db, "commit", side_effect=SQLAlchemyError("cleanup commit failed")):
        await clear_pending(db, app, completed=completed)
    else:
      with patch.object(pending_update, "_drop_pending_update_worktree", side_effect=OSError("cleanup failed")):
        await clear_pending(db, app, completed=completed)

  monkeypatch.setattr(install, "clear_pending_conflict_update", fail_cleanup)
  updated = _update_v2(
    client, auth, "https://batch-conflict-one.test/repo/",
    {**MANIFEST_NEWS, "id": "batch-conflict-one", "name": name, "version": "3.0.0"},
    JSX_MULTI.replace("ORIGINAL TITLE", "LOCAL ONE"),
  )
  assert updated.status_code == 201, updated.text
  assert updated.json()["mode"] == "update"
  assert updated.json()["version"] == "3.0.0"
  assert pending_update.pending_update_worktree(app_dir).exists()
  with SessionLocal() as db:
    app = db.get(models.App, app_id)
    assert app.version == "3.0.0"
    # The install was committed before this best-effort effect. A failed
    # cleanup commit rolls back only the attempted resolver unbinding.
    assert app.conflict_resolver_chat_id == (opened.json()["chat_id"] if failure == "commit" else None)


@pytest.mark.parametrize("selection", ["subset", "single", "overlap"])
def test_conflict_resolver_never_reuses_a_different_batch(
  client, auth, bypass_url_validation, selection,
):
  apps = _prepare_conflict_resolver_apps(client, auth, ("one", "two", "three"))
  app_ids = [app_id for app_id, _path, _name in apps]
  first = client.post(
    "/api/apps/conflict-resolver-batch", headers=auth,
    json={"app_ids": app_ids[:2]},
  )
  assert first.status_code == 200, first.text
  original_chat_id = first.json()["chat_id"]

  selected = app_ids[1:] if selection == "overlap" else app_ids[1:2]
  if selection == "single":
    response = client.post(
      f"/api/apps/{selected[0]}/conflict-resolver-chat", headers=auth,
    )
  else:
    response = client.post(
      "/api/apps/conflict-resolver-batch", headers=auth,
      json={"app_ids": selected},
    )
  assert response.status_code == 200, response.text
  assert response.json()["created"] is True
  assert response.json()["chat_id"] != original_chat_id

  from app.database import SessionLocal
  with SessionLocal() as db:
    assert db.get(models.App, app_ids[0]).conflict_resolver_chat_id is None
    for app_id in selected:
      app = db.get(models.App, app_id)
      assert app.conflict_resolver_chat_id == response.json()["chat_id"]
      assert app.conflict_resolver_upstream_commit == app.upstream_commit
    chat = db.get(models.Chat, response.json()["chat_id"])
    seed = list(transcript_rows.history(chat))[0]["content"]
    assert apps[0][2] not in seed
    assert all(apps[app_ids.index(app_id)][2] in seed for app_id in selected)


def test_conflict_resolver_batch_does_not_reuse_stale_revision_bindings(
  client, auth, bypass_url_validation,
):
  apps = _prepare_conflict_resolver_apps(client, auth, ("one", "two"))
  app_ids = [app_id for app_id, _path, _name in apps]
  first = client.post(
    "/api/apps/conflict-resolver-batch", headers=auth,
    json={"app_ids": app_ids},
  )
  assert first.status_code == 200, first.text
  from app.database import SessionLocal
  with SessionLocal() as db:
    db.get(models.App, app_ids[1]).conflict_resolver_upstream_commit = "old-revision"
    db.commit()

  response = client.post(
    "/api/apps/conflict-resolver-batch", headers=auth,
    json={"app_ids": app_ids},
  )
  assert response.status_code == 200, response.text
  assert response.json()["created"] is True
  assert response.json()["chat_id"] != first.json()["chat_id"]


def test_conflict_resolver_validates_all_receipts_before_parking_any_app(
  client, auth, bypass_url_validation,
):
  apps = _prepare_conflict_resolver_apps(client, auth, ("one", "two"))
  pending_update.pending_update_receipt_file(apps[1][1]).unlink()
  response = client.post(
    "/api/apps/conflict-resolver-batch", headers=auth,
    json={"app_ids": [app_id for app_id, _path, _name in apps]},
  )
  assert response.status_code == 409, response.text
  assert response.json()["detail"]["code"] == "pending_update_missing"
  assert response.json()["detail"]["app_id"] == apps[1][0]
  assert all(
    not pending_update.pending_update_worktree(path).exists()
    for _id, path, _name in apps
  )
  from app.database import SessionLocal
  with SessionLocal() as db:
    assert all(
      db.get(models.App, app_id).conflict_resolver_chat_id is None
      for app_id, _path, _name in apps
    )


@pytest.mark.parametrize("completion", ["finish", "lost_response", "deleted"])
def test_conflict_resolver_reuses_remaining_batch_after_app_leaves(
  client, auth, bypass_url_validation, completion,
):
  from app.database import SessionLocal

  apps = _prepare_conflict_resolver_apps(client, auth, ("one", "two"))
  app_ids = [item[0] for item in apps]
  opened = client.post(
    "/api/apps/conflict-resolver-batch", headers=auth,
    json={"app_ids": app_ids},
  )
  assert opened.status_code == 200, opened.text
  if completion == "deleted":
    with SessionLocal() as db:
      db.get(models.App, app_ids[0]).deleted_at = datetime.now(UTC)
      db.commit()
  else:
    app_dir = apps[0][1]
    _resolve_in(pending_update.pending_update_worktree(app_dir), {
      "index.jsx": JSX_MULTI.replace("ORIGINAL TITLE", "RESOLVED TITLE"),
    })
    base = "https://batch-conflict-one.test/repo/"
    replay = {
      base + "index.jsx": (200, JSX_MULTI.replace(
        "ORIGINAL TITLE", "UPSTREAM ONE",
      ).encode()),
      base + "icon.png": (200, _png_bytes()),
      base + "prompt.md": (200, b"v2 prompt"),
      base + "fetch.sh": (200, b""),
    }
    finished = _finish(client, auth, app_dir, replay)
    assert finished.status_code == 200, finished.text
    if completion == "lost_response":
      # Simulate a finish interrupted after removing its receipt, before
      # clearing the binding. Its idempotent success path must converge too.
      with SessionLocal() as db:
        app = db.get(models.App, app_ids[0])
        app.conflict_resolver_chat_id = opened.json()["chat_id"]
        app.conflict_resolver_upstream_commit = app.upstream_commit
        db.commit()
      again = _finish(client, auth, app_dir, replay)
      assert again.status_code == 200, again.text
    with SessionLocal() as db:
      app = db.get(models.App, app_ids[0])
      assert app.conflict_resolver_chat_id is None
      assert app.conflict_resolver_upstream_commit is None
      # The other app still owns this batch: one successful finish cannot file it.
      assert not chat_archive.is_marked(db.get(models.Chat, opened.json()["chat_id"]))

  retry = client.post(
    "/api/apps/conflict-resolver-batch", headers=auth,
    json={"app_ids": app_ids[1:]},
  )
  assert retry.status_code == 200, retry.text
  assert retry.json() == {
    "chat_id": opened.json()["chat_id"], "created": False, "started": False,
  }
  if completion == "finish":
    second_dir = apps[1][1]
    _resolve_in(pending_update.pending_update_worktree(second_dir), {
      "index.jsx": JSX_MULTI.replace("ORIGINAL TITLE", "RESOLVED SECOND"),
    })
    base = "https://batch-conflict-two.test/repo/"
    replay = {
      base + "index.jsx": (200, JSX_MULTI.replace(
        "ORIGINAL TITLE", "UPSTREAM TWO",
      ).encode()),
      base + "icon.png": (200, _png_bytes()),
      base + "prompt.md": (200, b"v2 prompt"),
      base + "fetch.sh": (200, b""),
    }
    finished = _finish(client, auth, second_dir, replay)
    assert finished.status_code == 200, finished.text
    with SessionLocal() as db:
      resolver = db.get(models.Chat, opened.json()["chat_id"])
      assert chat_archive.is_marked(resolver)
      assert resolver.deleted_at is None


@pytest.mark.parametrize("selection", ["overlap", "subset"])
def test_conflict_resolver_displaced_chat_cannot_be_reused_for_remainder(
  client, auth, bypass_url_validation, selection,
):
  apps = _prepare_conflict_resolver_apps(client, auth, ("one", "two", "three"))
  ids = [item[0] for item in apps]
  first = client.post(
    "/api/apps/conflict-resolver-batch", headers=auth,
    json={"app_ids": ids[:2]},
  )
  assert first.status_code == 200, first.text
  rebound = client.post(
    "/api/apps/conflict-resolver-batch", headers=auth,
    json={"app_ids": ids[1:] if selection == "overlap" else ids[1:2]},
  )
  assert rebound.status_code == 200, rebound.text
  remainder = client.post(
    "/api/apps/conflict-resolver-batch", headers=auth,
    json={"app_ids": ids[:1]},
  )
  assert remainder.status_code == 200, remainder.text
  assert remainder.json()["created"] is True
  assert remainder.json()["chat_id"] not in {
    first.json()["chat_id"], rebound.json()["chat_id"],
  }


@pytest.mark.parametrize("failure", ["live_merge", "no_conflict", "missing_app"])
def test_conflict_resolver_preconditions_fail_before_any_checkout_is_parked(
  client, auth, bypass_url_validation, failure,
):
  apps = _prepare_conflict_resolver_apps(client, auth, ("one", "two"))
  ids = [item[0] for item in apps]
  failing_repo = apps[1][1]
  if failure == "live_merge":
    app_git._run(
      failing_repo, "merge", "--no-commit", "--no-ff", "upstream", check=False,
    )
    assert app_git.merge_in_progress(failing_repo)
    code, status = "earlier_resolver_merge", 409
  elif failure == "no_conflict":
    base = app_git._run(failing_repo, "merge-base", "main", "upstream").stdout.strip()
    app_git._run(failing_repo, "reset", "--hard", base)
    code, status = "conflict_state_changed", 409
  else:
    ids[1] = 999999
    code, status = "app_not_found", 404
  response = client.post(
    "/api/apps/conflict-resolver-batch", headers=auth,
    json={"app_ids": ids},
  )
  assert response.status_code == status, response.text
  assert response.json()["detail"]["code"] == code
  assert response.json()["detail"]["app_id"] == ids[1]
  assert all(not pending_update.pending_update_worktree(path).exists()
             for _id, path, _name in apps)


def test_conflict_resolver_batch_cannot_deadlock_contribute_publication(
  client, auth, bypass_url_validation, monkeypatch,
):
  from app import fs_locks
  from app.database import SessionLocal
  from app.routes import apps as routes
  from contextlib import asynccontextmanager

  apps = _prepare_conflict_resolver_apps(client, auth, ("one", "two"))
  ids = [item[0] for item in apps]
  storage_lock = fs_locks.app_storage_lock

  async def run_competing_operations():
    attempting_second_app = asyncio.Event()
    second_lock = storage_lock(ids[1])
    source_lock = fs_locks.source_dir_lock(str(apps[0][1]))

    @asynccontextmanager
    async def observed_storage_lock(app_id):
      if app_id == ids[1]:
        attempting_second_app.set()
      async with storage_lock(app_id):
        yield

    monkeypatch.setattr(fs_locks, "app_storage_lock", observed_storage_lock)

    async def publish():
      # Contribute already owns its storage lock, and next needs the first
      # app's source. The batch must not hold that source while waiting on us.
      async with second_lock:
        await attempting_second_app.wait()
        async with source_lock:
          pass

    async def start_turn(*args):
      return False

    monkeypatch.setattr(routes, "_start_conflict_resolver_turn", start_turn)
    with SessionLocal() as db:
      publisher = asyncio.create_task(publish())
      await asyncio.sleep(0)  # publisher owns app B before the batch enters
      batch = asyncio.create_task(routes._create_conflict_resolver_chat(db, ids))
      tasks = [publisher, batch]
      try:
        await asyncio.wait_for(asyncio.gather(*tasks), timeout=3)
      finally:
        for task in tasks:
          task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

  asyncio.run(run_competing_operations())


def _source_lock(source_dir):
  from app import fs_locks

  return fs_locks.source_dir_lock(str(Path(source_dir).resolve()))


@pytest.mark.parametrize("step", ["_validate_pending_update", "_park_pending_update"])
def test_cancelled_resolver_batch_drains_worker_before_releasing_source(
  db, tmp_path, monkeypatch, step,
):
  from app.routes import apps as routes

  repo = tmp_path / "app"
  repo.mkdir()
  app = models.App(
    name="Cancellation probe", slug="cancellation-probe",
    source_dir=str(repo), upstream_commit="upstream",
  )
  db.add(app)
  db.commit()

  async def history_complete(source_dir, **_):
    return None

  monkeypatch.setattr(routes, "_complete_history", history_complete)
  monkeypatch.setattr(routes.app_git, "is_repo", lambda repo: True)
  monkeypatch.setattr(routes, "_pending_store_update_receipt", lambda *args: {})
  monkeypatch.setattr(
    routes, "_validate_pending_update",
    lambda *args: routes._PendingUpdatePlan(conflict_paths=["index.jsx"]),
  )
  monkeypatch.setattr(routes, "_upstream_version", lambda *args: "2")
  monkeypatch.setattr(routes, "_park_pending_update", lambda *args: [])
  assert_cancellation_drains_worker_under_lock(
    _source_lock(repo), lambda: routes._create_conflict_resolver_chat(db, [app.id]),
    monkeypatch, routes, step,
  )


def test_cancelled_resolver_finish_drains_merge_commit_before_releasing_source(
  db, tmp_path, monkeypatch,
):
  from app import schemas
  from app.routes import apps as routes

  repo = tmp_path / "finish"
  receipt_file = pending_update.pending_update_receipt_file(repo)
  receipt_file.parent.mkdir(parents=True)
  receipt_file.write_text("pending")
  app = models.App(
    name="Finish probe", slug="finish-probe",
    source_dir=str(repo), upstream_commit="upstream",
  )
  db.add(app)
  db.commit()
  monkeypatch.setattr(routes, "_validate_source_dir", lambda *args: str(repo))
  monkeypatch.setattr(routes, "_pending_store_update_app", lambda *args, **kwargs: app)
  monkeypatch.setattr(
    routes, "_pending_store_update_receipt",
    lambda *args: {"upstream_commit": "upstream"},
  )
  assert_cancellation_drains_worker_under_lock(
    _source_lock(repo),
    lambda: routes.resolve_app_update(
      schemas.AppResolveUpdate(source_dir=str(repo)), db, None,
    ),
    monkeypatch, routes, "_require_pending_resolution",
  )


def test_cancelled_pending_cleanup_drains_worktree_removal_before_releasing_source(
  db, tmp_path, monkeypatch,
):
  from app import fs_locks

  repo = tmp_path / "cleanup"
  receipt_file = pending_update.pending_update_receipt_file(repo)
  receipt_file.parent.mkdir(parents=True)
  receipt_file.write_text("pending")
  app = models.App(
    name="Cleanup probe", slug="cleanup-probe",
    source_dir=str(repo), upstream_commit="upstream",
    conflict_resolver_upstream_commit="upstream",
  )
  db.add(app)
  db.commit()

  async def cleanup():
    async with fs_locks.source_dir_lock(str(repo.resolve())):
      await install.clear_pending_conflict_update(db, app)

  assert_cancellation_drains_worker_under_lock(
    _source_lock(repo), cleanup, monkeypatch, pending_update, "_drop_pending_update_worktree",
  )
  assert not receipt_file.exists()
  assert app.conflict_resolver_upstream_commit is None


def test_incomplete_history_tells_the_owner_why(tmp_path, monkeypatch):
  from fastapi import HTTPException
  from app.routes import apps as routes

  monkeypatch.setattr(routes.app_git, "merge_in_progress", lambda repo: False)
  monkeypatch.setattr(pending_update, "pending_update_resolved", lambda *args: False)
  monkeypatch.setattr(pending_update, "pending_update_worktree", lambda repo: tmp_path / "none")

  def hidden_base(repo):
    raise app_git.HistoryIncomplete(
      "the app's Git history is incomplete (no merge base between main and upstream)",
    )

  monkeypatch.setattr(routes.app_git, "merge_upstream", hidden_base)
  with pytest.raises(HTTPException) as caught:
    routes._validate_pending_update(tmp_path, {"upstream_commit": "upstream"})
  assert caught.value.detail == {
    "code": "git_update_unavailable",
    "message": "The app's Git history is incomplete, so the update can't be "
    "merged safely; retry when its source is reachable. The installed version "
    "was left unchanged.",
    "retryable": True,
  }


def test_conflict_resolver_batch_deduplicates_and_sorts_canonical_sources(
  db, tmp_path, monkeypatch,
):
  from app import fs_locks
  from app.routes import apps as routes
  from contextlib import asynccontextmanager

  # String-path ordering differs from pathlib's component ordering here.
  first, last = tmp_path / "a-sibling", tmp_path / "a" / "child"
  first.mkdir()
  last.mkdir(parents=True)
  alias = tmp_path / "alias"
  alias.symlink_to(last, target_is_directory=True)
  apps = [models.App(
    name=f"Source {index}", slug=f"source-{index}", source_dir=str(source),
    upstream_commit="upstream",
  ) for index, source in enumerate((last, first, alias))]
  db.add_all(apps)
  db.commit()
  ids = [app.id for app in apps]
  acquired = []
  storage_lock, source_lock = fs_locks.app_storage_lock, fs_locks.source_dir_lock

  @asynccontextmanager
  async def storage(app_id):
    acquired.append(("app", app_id))
    async with storage_lock(app_id):
      yield

  @asynccontextmanager
  async def source(path):
    acquired.append(("source", path))
    async with source_lock(path):
      yield

  async def start_turn(*args):
    return False

  monkeypatch.setattr(fs_locks, "app_storage_lock", storage)
  monkeypatch.setattr(fs_locks, "source_dir_lock", source)
  monkeypatch.setattr(app_git, "is_repo", lambda repo: True)
  monkeypatch.setattr(routes, "_pending_store_update_receipt", lambda *args: {})
  monkeypatch.setattr(
    routes, "_validate_pending_update",
    lambda *args: routes._PendingUpdatePlan(conflict_paths=[]),
  )
  monkeypatch.setattr(routes, "_park_pending_update", lambda *args: [])
  monkeypatch.setattr(routes, "_upstream_version", lambda *args: "2.0.0")
  monkeypatch.setattr(routes, "_start_conflict_resolver_turn", start_turn)

  async def create():
    return await asyncio.wait_for(
      routes._create_conflict_resolver_chat(db, list(reversed(ids))), timeout=3,
    )

  result = asyncio.run(create())
  assert result.created is True
  assert acquired == [
    *(("app", app_id) for app_id in sorted(ids)),
    ("source", str(first)), ("source", str(last)),
  ]


def test_conflict_resolver_partial_parking_is_private_and_retryable(
  client, auth, bypass_url_validation, monkeypatch,
):
  from app.routes import apps as routes

  apps = _prepare_conflict_resolver_apps(client, auth, ("one", "two"))
  ids = [item[0] for item in apps]
  park = routes._park_pending_update
  fail_once = True

  def fail_second(repo, receipt, merge):
    nonlocal fail_once
    if repo == apps[1][1] and fail_once:
      fail_once = False
      raise routes._conflict_state_changed()
    return park(repo, receipt, merge)

  monkeypatch.setattr(routes, "_park_pending_update", fail_second)
  response = client.post(
    "/api/apps/conflict-resolver-batch", headers=auth, json={"app_ids": ids},
  )
  assert response.status_code == 409, response.text
  assert response.json()["detail"]["app_id"] == ids[1]
  assert app_git.merge_in_progress(pending_update.pending_update_worktree(apps[0][1]))
  assert not pending_update.pending_update_worktree(apps[1][1]).exists()
  assert all(not app_git.merge_in_progress(repo) for _id, repo, _name in apps)
  for _id, repo, _name in apps:
    assert "LOCAL" in repo.joinpath("index.jsx").read_text()

  retry = client.post(
    "/api/apps/conflict-resolver-batch", headers=auth, json={"app_ids": ids},
  )
  assert retry.status_code == 200, retry.text
  assert all(app_git.merge_in_progress(pending_update.pending_update_worktree(repo))
             for _id, repo, _name in apps)


def _resolve_in(checkout: Path, files: dict[str, str]) -> None:
  """Act as the resolver: write the reconciled files and commit them."""
  for rel, text in files.items():
    (checkout / rel).write_text(text, encoding="utf-8")
  app_git._run(checkout, "add", "-A")
  app_git._run(checkout, "commit", "-q", "--no-edit")


def _conflicted_app(client, auth, base, slug):
  manifest = {**MANIFEST_NEWS, "id": slug}
  installed = _install_v1(client, auth, base, manifest, JSX_MULTI)
  assert installed.status_code == 201, installed.text
  app_dir = Path(get_settings().data_dir) / "apps" / slug
  (app_dir / "index.jsx").write_text(
    JSX_MULTI.replace("ORIGINAL TITLE", "LOCAL TITLE"),
  )
  upstream = JSX_MULTI.replace("ORIGINAL TITLE", "UPSTREAM TITLE")
  conflicted = _update_v2(
    client, auth, base, {**manifest, "version": "2.0.0"}, upstream,
  )
  assert conflicted.json()["mode"] == "conflict", conflicted.text
  app_id = installed.json()["id"]
  opened = client.post(f"/api/apps/{app_id}/conflict-resolver-chat", headers=auth)
  assert opened.status_code == 200, opened.text
  replay = {
    base + "index.jsx": (200, upstream.encode()),
    base + "icon.png": (200, _png_bytes()),
    base + "prompt.md": (200, b"v2 prompt"),
    base + "fetch.sh": (200, b""),
  }
  return app_id, app_dir, replay


def _finish(client, auth, app_dir, replay):
  with patch(
    "app.install.httpx.AsyncClient", side_effect=_fake_async_client(replay),
  ):
    return client.post(
      "/api/apps/resolve-update", headers=auth,
      json={"source_dir": str(app_dir)},
    )


def test_finishing_installs_only_a_committed_resolution(
  client, auth, bypass_url_validation,
):
  """Finish never stages on the resolver's behalf: uncommitted work, committed
  markers, and an answer without the update are all refused."""
  from app import install

  base = "https://finish-guard.test/repo/"
  app_id, app_dir, replay = _conflicted_app(client, auth, base, "finish-guard")
  checkout = pending_update.pending_update_worktree(app_dir)

  uncommitted = _finish(client, auth, app_dir, replay)
  assert uncommitted.status_code == 409, uncommitted.text
  assert uncommitted.json()["detail"]["code"] == "resolution_not_committed"

  app_git._run(checkout, "add", "-A")
  app_git._run(checkout, "commit", "-q", "--no-edit")
  markers = _finish(client, auth, app_dir, replay)
  assert markers.status_code == 409, markers.text
  assert markers.json()["detail"]["code"] == "conflicts_remaining"

  app_git._run(checkout, "reset", "-q", "--hard", "HEAD~1")
  incomplete = _finish(client, auth, app_dir, replay)
  assert incomplete.status_code == 409, incomplete.text
  assert incomplete.json()["detail"]["code"] == "resolution_incomplete"

  # Reopening an idle resolver restarts its abandoned merge.
  reopened = client.post(f"/api/apps/{app_id}/conflict-resolver-chat", headers=auth)
  assert reopened.status_code == 200, reopened.text
  assert app_git.merge_in_progress(checkout)
  _resolve_in(checkout, {
    "index.jsx": JSX_MULTI.replace("ORIGINAL TITLE", "RESOLVED TITLE"),
  })
  finished = _finish(client, auth, app_dir, replay)
  assert finished.status_code == 200, finished.text
  assert "RESOLVED TITLE" in (app_dir / "index.jsx").read_text()

  # A retry whose first response was lost reports the finished update.
  again = _finish(client, auth, app_dir, replay)
  assert again.status_code == 200, again.text
  assert again.json()["mode"] == "updated"


def test_interrupted_or_legacy_finish_converges_by_rerunning(
  client, auth, bypass_url_validation,
):
  """When `main` already contains the update but the receipt remains (an
  earlier release's resolver committed there, or an install was interrupted),
  the update is ready to install rather than stuck."""
  from app import install

  base = "https://legacy-finish.test/repo/"
  app_id, app_dir, replay = _conflicted_app(client, auth, base, "legacy-finish")
  app_git.remove_overlay_worktree(app_dir, pending_update.pending_update_worktree(app_dir))
  # The earlier release merged in the served folder and committed there.
  app_git._run(app_dir, "merge", "--no-commit", "--no-ff", "upstream", check=False)
  (app_dir / "index.jsx").write_text(
    JSX_MULTI.replace("ORIGINAL TITLE", "LEGACY TITLE"),
  )
  assert app_git.commit_local(app_dir, "resolve app update")

  state = client.get(f"/api/apps/{app_id}/update-check", headers=auth)
  assert state.json()["pending_update_state"] == "replay_pending"
  opened = client.post(f"/api/apps/{app_id}/conflict-resolver-chat", headers=auth)
  assert opened.status_code == 200, opened.text
  finished = _finish(client, auth, app_dir, replay)
  assert finished.status_code == 200, finished.text
  assert "LEGACY TITLE" in (app_dir / "index.jsx").read_text()


def _park_review_from_an_earlier_release(
  app_id, app_dir, *, accepted_overrides=None, reviewed_digest=None,
  installed_before=(), saved_review=False,
):
  """Rewind the app's accepted access and its parked review to how an earlier
  release serialized them: before ``location_history_read`` existed, so the
  contract omits it instead of spelling out ``false``. The access is unchanged;
  only its hash differs from the one the current release computes.

  ``installed_before`` also drops keys from the accepted contract alone: the
  app was installed by a release older still than the one that parked the
  update. ``saved_review`` keeps the reviewed contract in the receipt, as
  receipts parked from now on do; otherwise the receipt predates that."""
  from app.app_capabilities import capability_digest
  from app.database import SessionLocal

  with SessionLocal() as db:
    app = db.get(models.App, app_id)
    earlier = json.loads(json.dumps(app.capability_contract))
    del earlier["data"]["location_history_read"]
    earlier.update(accepted_overrides or {})
    accepted = json.loads(json.dumps(earlier))
    for key in installed_before:
      del accepted["data"][key]
    app.capability_contract = accepted
    db.commit()
  receipt_path = pending_update.pending_update_receipt_file(app_dir)
  receipt = json.loads(receipt_path.read_text())
  receipt["capability_digest"] = reviewed_digest or capability_digest(earlier)
  if saved_review:
    receipt["capability_contract"] = earlier
  else:
    receipt.pop("capability_contract", None)
  receipt_path.write_text(json.dumps(receipt))


def test_review_from_an_earlier_release_still_finishes_the_same_access(
  client, auth, bypass_url_validation,
):
  """A later release that spells out more no-grant capabilities changes the
  review hash, not what the app may do, so the parked update still finishes."""
  base = "https://earlier-review.test/repo/"
  app_id, app_dir, replay = _conflicted_app(client, auth, base, "earlier-review")
  _resolve_in(
    pending_update.pending_update_worktree(app_dir),
    {"index.jsx": JSX_MULTI.replace("ORIGINAL TITLE", "RESOLVED TITLE")},
  )
  _park_review_from_an_earlier_release(app_id, app_dir)

  finished = _finish(client, auth, app_dir, replay)

  assert finished.status_code == 200, finished.text
  assert finished.json()["mode"] == "updated"
  assert finished.json()["app"]["version"] == "2.0.0"
  assert "RESOLVED TITLE" in (app_dir / "index.jsx").read_text()
  assert not pending_update.pending_update_receipt_file(app_dir).exists()


def test_conflicted_update_receipt_saves_the_contract_its_digest_hashes(
  client, auth, bypass_url_validation,
):
  from app.app_capabilities import capability_digest

  base = "https://saved-review.test/repo/"
  _app_id, app_dir, _replay = _conflicted_app(client, auth, base, "saved-review")
  receipt = json.loads(
    pending_update.pending_update_receipt_file(app_dir).read_text(),
  )

  assert isinstance(receipt["capability_contract"], dict)
  assert capability_digest(receipt["capability_contract"]) == receipt["capability_digest"]


@pytest.mark.parametrize("saved_review", [True, False], ids=["saved", "legacy"])
def test_review_from_an_earlier_release_finishes_after_an_older_install(
  client, auth, bypass_url_validation, saved_review,
):
  """The app was installed before ``channels_manage`` existed and its update
  was parked before ``location_history_read`` did, so its accepted contract and
  the review are in different formats. The receipt's saved contract still
  proves the review covers the same access; a receipt parked before contracts
  were saved can only be checked against the accepted contract, which no
  longer matches, so it stays parked for a fresh review."""
  base = f"https://older-install-{saved_review}.test/repo/".lower()
  app_id, app_dir, replay = _conflicted_app(
    client, auth, base, f"older-install-{str(saved_review).lower()}",
  )
  _resolve_in(
    pending_update.pending_update_worktree(app_dir),
    {"index.jsx": JSX_MULTI.replace("ORIGINAL TITLE", "RESOLVED TITLE")},
  )
  _park_review_from_an_earlier_release(
    app_id, app_dir,
    installed_before=("channels_manage",), saved_review=saved_review,
  )

  finished = _finish(client, auth, app_dir, replay)

  if saved_review:
    assert finished.status_code == 200, finished.text
    assert finished.json()["app"]["version"] == "2.0.0"
    assert not pending_update.pending_update_receipt_file(app_dir).exists()
  else:
    assert finished.status_code == 409, finished.text
    assert finished.json()["detail"]["code"] == "capability_changed"
    assert pending_update.pending_update_receipt_file(app_dir).exists()


@pytest.mark.parametrize(
  "review", ["granted_less", "not_the_accepted_access", "saved_granted_less"],
)
def test_review_from_an_earlier_release_never_covers_access_it_did_not_name(
  client, auth, bypass_url_validation, review,
):
  """The earlier hash is only recognised as a contract it exactly hashes (the
  receipt's saved review or the app's accepted access), never inverted: an
  update granting more than that access, or a review hash that is not that
  access, still needs a fresh review and keeps the update parked."""
  from app.app_capabilities import capability_digest
  from app.database import SessionLocal

  base = f"https://earlier-review-{review.replace('_', '-')}.test/repo/"
  app_id, app_dir, replay = _conflicted_app(client, auth, base, f"earlier-{review}")
  _resolve_in(
    pending_update.pending_update_worktree(app_dir),
    {"index.jsx": JSX_MULTI.replace("ORIGINAL TITLE", "RESOLVED TITLE")},
  )
  if review in ("granted_less", "saved_granted_less"):
    # Accepted and reviewed before the app had its scheduled job.
    _park_review_from_an_earlier_release(
      app_id, app_dir, accepted_overrides={"background": None},
      saved_review=review == "saved_granted_less",
    )
  else:
    _park_review_from_an_earlier_release(
      app_id, app_dir, reviewed_digest=capability_digest({"another": "review"}),
    )

  refused = _finish(client, auth, app_dir, replay)

  assert refused.status_code == 409, refused.text
  assert refused.json()["detail"]["code"] == "capability_changed"
  with SessionLocal() as db:
    assert db.get(models.App, app_id).version == "1.0.0"
  assert pending_update.pending_update_receipt_file(app_dir).exists()
  assert "LOCAL TITLE" in (app_dir / "index.jsx").read_text()


def _conflicted_app_with_local_file(client, auth, base, slug):
  manifest = {**MANIFEST_NEWS, "id": slug}
  installed = _install_v1(client, auth, base, manifest, JSX_MULTI)
  assert installed.status_code == 201, installed.text
  app_dir = Path(get_settings().data_dir) / "apps" / slug
  (app_dir / "index.jsx").write_text(
    JSX_MULTI.replace("ORIGINAL TITLE", "LOCAL TITLE"),
  )
  (app_dir / "local-only.js").write_text("export const local = true\n")
  upstream = JSX_MULTI.replace("ORIGINAL TITLE", "UPSTREAM TITLE")
  conflicted = _update_v2(
    client, auth, base, {**manifest, "version": "2.0.0"}, upstream,
  )
  assert conflicted.json()["mode"] == "conflict", conflicted.text
  app_id = installed.json()["id"]
  opened = client.post(f"/api/apps/{app_id}/conflict-resolver-chat", headers=auth)
  assert opened.status_code == 200, opened.text
  replay = {
    base + "index.jsx": (200, upstream.encode()),
    base + "icon.png": (200, _png_bytes()),
    base + "prompt.md": (200, b"v2 prompt"),
    base + "fetch.sh": (200, b""),
  }
  return app_id, app_dir, replay, upstream


def test_resolver_checkout_removed_after_validation_requires_a_fresh_plan(
  client, auth, bypass_url_validation,
):
  from app.database import SessionLocal
  from app.routes import apps as routes
  from fastapi import HTTPException

  app_id, repo, _replay = _conflicted_app(
    client, auth, "https://removed-checkout.test/repo/", "removed-checkout",
  )
  with SessionLocal() as db:
    receipt = routes._pending_store_update_receipt(db.get(models.App, app_id), str(repo))
  merge = routes._validate_pending_update(repo, receipt)
  assert merge.checkout is not None  # plan reuses the in-progress merge
  app_git.remove_overlay_worktree(repo, pending_update.pending_update_worktree(repo))
  with pytest.raises(HTTPException) as caught:
    routes._park_pending_update(repo, receipt, merge)
  assert caught.value.status_code == 409
  assert caught.value.detail["code"] == "conflict_state_changed"
  assert not pending_update.pending_update_worktree(repo).exists()

  retry = client.post(f"/api/apps/{app_id}/conflict-resolver-chat", headers=auth)
  assert retry.status_code == 200, retry.text
  assert app_git.merge_in_progress(pending_update.pending_update_worktree(repo))


def test_files_the_resolver_deletes_stay_deleted(client, auth, bypass_url_validation):
  """The installed tree is the resolver's commit, deletions included."""
  from app import install

  base = "https://resolver-delete.test/repo/"
  _app_id, app_dir, replay, _upstream = _conflicted_app_with_local_file(
    client, auth, base, "resolver-delete",
  )
  checkout = pending_update.pending_update_worktree(app_dir)
  (checkout / "index.jsx").write_text(
    JSX_MULTI.replace("ORIGINAL TITLE", "RESOLVED TITLE"),
  )
  app_git._run(checkout, "rm", "-q", "local-only.js")
  _resolve_in(checkout, {})

  finished = _finish(client, auth, app_dir, replay)
  assert finished.status_code == 200, finished.text
  assert not (app_dir / "local-only.js").exists()
  assert "local-only.js" not in app_git._run(app_dir, "ls-files").stdout


def test_taking_the_update_exactly_removes_local_only_files(
  client, auth, bypass_url_validation,
):
  from app import install

  base = "https://resolver-exact.test/repo/"
  _app_id, app_dir, replay, upstream = _conflicted_app_with_local_file(
    client, auth, base, "resolver-exact",
  )
  checkout = pending_update.pending_update_worktree(app_dir)
  app_git._run(checkout, "read-tree", "-u", "--reset", "upstream")
  _resolve_in(checkout, {})

  finished = _finish(client, auth, app_dir, replay)
  assert finished.status_code == 200, finished.text
  assert (app_dir / "index.jsx").read_text() == upstream
  assert not (app_dir / "local-only.js").exists()


def test_a_finish_that_stopped_after_its_receipt_is_repeat_safe(
  client, auth, bypass_url_validation,
):
  """Cleanup removes the receipt first; leftover checkout residue must not
  turn a finished update into an error or block package acceptance."""
  from app import install

  base = "https://finish-residue.test/repo/"
  app_id, app_dir, replay = _conflicted_app(client, auth, base, "finish-residue")
  checkout = pending_update.pending_update_worktree(app_dir)
  _resolve_in(checkout, {
    "index.jsx": JSX_MULTI.replace("ORIGINAL TITLE", "RESOLVED TITLE"),
  })
  assert _finish(client, auth, app_dir, replay).status_code == 200
  checkout.mkdir(parents=True)  # residue of a cleanup that stopped early

  again = _finish(client, auth, app_dir, replay)
  assert again.status_code == 200, again.text
  assert not checkout.exists()
  package = client.post(
    "/api/apps/apply", headers=auth,
    json={"source_dir": str(app_dir), "accept_local_package": True},
  )
  assert package.json().get("detail", {}).get("code") != "update_pending", package.text
  assert client.post(
    f"/api/apps/{app_id}/conflict-resolver-chat", headers=auth,
    json={"resolution_policy": "accept_reviewed_upstream_exact"},
  ).status_code == 422


def test_a_newer_release_never_installs_an_older_resolution(
  client, auth, bypass_url_validation,
):
  """A resolution committed for release X must not stand in for release Y:
  for a source imported without a Git origin the recorded upstream advances
  before the merge, and the lookup must follow it, not the stale row."""
  from app import install

  base = "https://newer-release.test/repo/"
  _app_id, app_dir, _replay = _conflicted_app(client, auth, base, "newer-release")
  checkout = pending_update.pending_update_worktree(app_dir)
  _resolve_in(checkout, {
    "index.jsx": JSX_MULTI.replace("ORIGINAL TITLE", "RESOLVED TITLE"),
  })
  local = (app_dir / "index.jsx").read_text()

  newer = JSX_MULTI.replace("ORIGINAL TITLE", "UPSTREAM TITLE").replace(
    "ORIGINAL FOOTER", "NEWER FOOTER",
  )
  manifest = {**MANIFEST_NEWS, "id": "newer-release", "version": "3.0.0"}
  result = _update_v2(client, auth, base, manifest, newer)
  assert result.status_code == 201, result.text
  assert result.json()["mode"] == "conflict"
  assert (app_dir / "index.jsx").read_text() == local


def test_accepting_local_package_waits_for_the_pending_update(
  client, auth, bypass_url_validation,
):
  """Finishing installs the reviewed package metadata, so accepting local
  metadata meanwhile is refused instead of being silently overwritten."""
  base = "https://package-wait.test/repo/"
  _app_id, app_dir, _replay = _conflicted_app(client, auth, base, "package-wait")
  ordinary = client.post(
    "/api/apps/apply", headers=auth, json={"source_dir": str(app_dir)},
  )
  assert ordinary.status_code == 200, ordinary.text
  package = client.post(
    "/api/apps/apply", headers=auth,
    json={"source_dir": str(app_dir), "accept_local_package": True},
  )
  assert package.status_code == 409, package.text
  assert package.json()["detail"]["code"] == "update_pending"


def test_overlapping_live_edit_sends_finish_back_to_the_resolver(
  client, auth, bypass_url_validation,
):
  """An edit to the live app that overlaps the resolution is never
  overwritten: finishing refuses without touching live source, and a
  `git merge main` in the checkout reconciles it."""
  from app import install

  base = "https://late-overlap.test/repo/"
  app_id, app_dir, replay = _conflicted_app(client, auth, base, "late-overlap")
  checkout = pending_update.pending_update_worktree(app_dir)
  entry = app_dir / "index.jsx"
  _resolve_in(checkout, {
    "index.jsx": JSX_MULTI.replace("ORIGINAL TITLE", "RESOLVED TITLE"),
  })
  late = JSX_MULTI.replace("ORIGINAL TITLE", "LATE TITLE")
  entry.write_text(late)

  behind = _finish(client, auth, app_dir, replay)
  assert behind.status_code == 409, behind.text
  assert behind.json()["detail"]["code"] == "resolution_behind_local_edits"
  assert entry.read_text() == late

  app_git._run(checkout, "merge", "main", check=False)
  _resolve_in(checkout, {
    "index.jsx": JSX_MULTI.replace("ORIGINAL TITLE", "RESOLVED LATE TITLE"),
  })
  finished = _finish(client, auth, app_dir, replay)
  assert finished.status_code == 200, finished.text
  assert "RESOLVED LATE TITLE" in entry.read_text()
  assert not checkout.exists()


def test_git_conflict_does_not_apply_upstream_capabilities(
  client, auth, bypass_url_validation,
):
  """A conflicting update keeps serving the OLD code, so it must NOT jump the
  App row's capability/offline fields to the NEW manifest's values — otherwise
  an unreviewed old version could gain manage_apps install authority, or lose
  the offline semantics its service-worker code relies on, while still running
  the old bytes."""
  base = "https://on-cap-conflict.test/repo/"
  m = {
    **MANIFEST_NEWS,
    "id": "on-cap-conflict",
    "permissions": {
      "cross_app_access": "none", "share_with_apps": "none",
      "manage_apps": False,
    },
    "offline_capable": False,
  }
  r1 = _install_v1(client, auth, base, m, JSX_MULTI)
  assert r1.status_code == 201, r1.text
  data_dir = Path(get_settings().data_dir)
  jsx_file = data_dir / "apps" / "on-cap-conflict" / "index.jsx"

  # Local edit + upstream edit to the SAME region → conflict. The v2 manifest
  # also flips every capability/offline field "up".
  jsx_file.write_text(JSX_MULTI.replace("ORIGINAL TITLE", "AGENT TITLE"))
  m2 = {
    **m,
    "version": "2.0.0",
    "permissions": {
      "cross_app_access": "read", "share_with_apps": "read",
      "manage_apps": True,
    },
    "offline_capable": True,
  }
  jsx_v2 = JSX_MULTI.replace("ORIGINAL TITLE", "UPSTREAM TITLE")
  r2 = _update_v2(client, auth, base, m2, jsx_v2)
  assert r2.status_code == 201, r2.text
  assert r2.json()["mode"] == "conflict"

  from app.models import App
  from app.database import SessionLocal
  db = SessionLocal()
  try:
    app = db.query(App).filter(App.slug == "on-cap-conflict").first()
    # Served code is still v1, so capability/offline fields stay at v1 values.
    assert app.manage_apps is False
    assert app.offline_capable is False
    assert app.cross_app_access == "none"
    assert app.share_with_apps == "none"
  finally:
    db.close()


def test_verified_publication_handoff_connects_identity_across_source_conflict(
  client, auth, db, bypass_url_validation,
):
  """A published identity connects in place while local bytes stay untouched."""
  from app import install

  base = "https://publication-conflict.test/repo/"
  manifest = {
    **MANIFEST_NEWS,
    "id": "publication-conflict",
    "permissions": {
      "cross_app_access": "none",
      "share_with_apps": "none",
      "manage_apps": False,
    },
  }
  first = _install_v1(client, auth, base, manifest, JSX_MULTI)
  assert first.status_code == 201, first.text
  app_id = first.json()["id"]
  source = Path(get_settings().data_dir) / "apps" / "publication-conflict"
  entry = source / "index.jsx"
  local = JSX_MULTI.replace("ORIGINAL TITLE", "LOCAL TITLE")
  entry.write_text(local)

  incoming = JSX_MULTI.replace("ORIGINAL TITLE", "PUBLISHED TITLE")
  next_manifest = {
    **manifest,
    "version": "2.0.0",
    "permissions": {
      "cross_app_access": "read",
      "share_with_apps": "read",
      "manage_apps": True,
      "connect_manage": True,
    },
  }
  responses = {
    base + "mobius.json": (200, json.dumps(next_manifest).encode()),
    base + "index.jsx": (200, incoming.encode()),
    base + "icon.png": (200, _png_bytes()),
    base + "prompt.md": (200, PROMPT.encode()),
    base + "fetch.sh": (200, b""),
  }
  with patch(
    "app.install.httpx.AsyncClient",
    side_effect=_fake_async_client(responses),
  ):
    # As the publication route does: the verified candidate is the package.
    candidate = asyncio.run(install.fetch_install_candidate(base + "mobius.json"))
    result = asyncio.run(install.install_from_manifest(
      db,
      manifest_url=base + "mobius.json",
      manifest=None,
      raw_base=None,
      source="publication_handoff",
      publication_handoff_app_id=app_id,
      prepared=install.PreparedPackage(candidate),
    ))

  assert result.mode == "conflict"
  assert result.app.id == app_id
  assert entry.read_text() == local
  assert result.app.version == "2.0.0"
  assert result.app.manifest_url == (
    base.rstrip("/") + "#manifest-id=publication-conflict"
  )
  assert result.app.manage_apps is True
  assert result.app.connect_manage is True
  assert result.app.cross_app_access == "read"
  assert result.app.share_with_apps == "read"


def test_core_app_store_self_update_uses_the_same_conflict_policy(
  client, auth, bypass_url_validation,
):
  """The App Store has no upstream-wins exception.

  Its local edits are owner work like any other app's. A same-hunk conflict
  keeps the current Store served and routes through the ordinary resolver.
  """
  base = "https://raw.githubusercontent.com/mobius-os/app-store/main/"
  m = {
    **MANIFEST_NEWS,
    "id": "store",
    "name": "App Store",
    "version": "1.0.0",
  }
  with patch("app.install._derive_repo_ref", return_value=None):
    r1 = _install_v1(client, auth, base, m, JSX_MULTI)
  assert r1.status_code == 201, r1.text
  data_dir = Path(get_settings().data_dir)
  jsx_file = data_dir / "apps" / "store" / "index.jsx"

  local = JSX_MULTI.replace("ORIGINAL TITLE", "LOCAL STORE TITLE")
  jsx_file.write_text(local)

  jsx_v2 = JSX_MULTI.replace("ORIGINAL TITLE", "UPSTREAM STORE TITLE")
  with patch("app.install._derive_repo_ref", return_value=None):
    r2 = _update_v2(client, auth, base, {**m, "version": "2.0.0"}, jsx_v2)
  assert r2.status_code == 201, r2.text
  payload = r2.json()
  assert payload["mode"] == "conflict"
  assert payload["conflict_paths"] == ["index.jsx"]
  assert not any("core App Store self-update" in w for w in payload["warnings"])

  served = jsx_file.read_text()
  assert served == local
  assert "LOCAL STORE TITLE" in served
  assert "<<<<<<<" not in served

  from app.models import App
  from app.database import SessionLocal
  db = SessionLocal()
  try:
    app = db.query(App).filter(App.slug == "store").first()
    assert app.version == "1.0.0"
    assert app.jsx_source == JSX_MULTI
  finally:
    db.close()


def test_store_id_from_spoofed_path_still_preserves_local_conflict(
  client, auth, bypass_url_validation,
):
  """Only the exact raw.githubusercontent.com/mobius-os/app-store source is forced."""
  base = "https://example.test/raw.githubusercontent.com/mobius-os/app-store/main/"
  m = {
    **MANIFEST_NEWS,
    "id": "store",
    "name": "Spoof Store",
    "version": "1.0.0",
  }
  r1 = _install_v1(client, auth, base, m, JSX_MULTI)
  assert r1.status_code == 201, r1.text
  data_dir = Path(get_settings().data_dir)
  jsx_file = data_dir / "apps" / "store" / "index.jsx"

  local = JSX_MULTI.replace("ORIGINAL TITLE", "LOCAL SPOOF TITLE")
  jsx_file.write_text(local)

  jsx_v2 = JSX_MULTI.replace("ORIGINAL TITLE", "UPSTREAM SPOOF TITLE")
  r2 = _update_v2(client, auth, base, {**m, "version": "2.0.0"}, jsx_v2)
  assert r2.status_code == 201, r2.text
  payload = r2.json()
  assert payload["mode"] == "conflict"
  assert "index.jsx" in payload["conflict_paths"]
  # NOT force-take-upstream (only the exact mobius-os/app-store source is) — a
  # normal conflict leaves local source untouched until the owner resolves.
  served = jsx_file.read_text()
  assert served == local
  assert "<<<<<<<" not in served and "UPSTREAM SPOOF TITLE" not in served


def test_update_candidate_preview_fetches_incoming_diff_without_mutation(
  client, auth, bypass_url_validation,
):
  """The pre-update review shows live source while leaving the app untouched."""
  base = "https://candidate-preview.test/repo/"
  m = {**MANIFEST_NEWS, "id": "candidate-preview"}
  r1 = _install_v1(client, auth, base, m, JSX_MULTI)
  assert r1.status_code == 201, r1.text
  app_id = r1.json()["id"]
  data_dir = Path(get_settings().data_dir)
  jsx_file = data_dir / "apps" / "candidate-preview" / "index.jsx"
  before = jsx_file.read_text()

  jsx_v2 = JSX_MULTI.replace("ORIGINAL FOOTER", "INCOMING FOOTER")
  next_manifest = {**m, "version": "2.0.0"}
  responses = {
    base + "mobius.json": (200, json.dumps(next_manifest).encode()),
    base + "index.jsx": (200, jsx_v2.encode()),
    base + "icon.png": (200, _png_bytes()),
    base + "prompt.md": (200, b"v2 prompt"),
    base + "fetch.sh": (200, b""),
  }
  with _git_update_source(_git_candidate(next_manifest, jsx_v2)):
    preview = client.get(
      f"/api/apps/{app_id}/update-candidate-preview", headers=auth,
    )

  assert preview.status_code == 200, preview.text
  payload = preview.json()
  assert payload["upstream_version"] == "2.0.0"
  assert "INCOMING FOOTER" in payload["upstream_diff"]
  assert "ORIGINAL FOOTER" in payload["upstream_diff"]
  assert "a/index.jsx" in payload["upstream_diff"]
  assert "b/index.jsx" in payload["upstream_diff"]
  assert len(payload["source_digest"]) == 64
  assert payload["pending_update_state"] == "none"
  assert jsx_file.read_text() == before

  changed_after_review = jsx_v2.replace("INCOMING FOOTER", "MOVED AGAIN")
  moved_responses = {
    **responses,
    base + "index.jsx": (200, changed_after_review.encode()),
  }
  with patch(
    "app.install.httpx.AsyncClient",
    side_effect=_fake_async_client(moved_responses),
  ):
    rejected = client.post("/api/apps/install", headers=auth, json={
      "manifest_url": base + "mobius.json",
      "reviewed_source_digest": payload["source_digest"],
    })
  assert rejected.status_code == 409, rejected.text
  assert rejected.json()["detail"]["code"] == "update_changed"
  assert jsx_file.read_text() == before
  listed = client.get("/api/apps/", headers=auth).json()
  row = next(app for app in listed if app["id"] == app_id)
  assert row["version"] == "1.0.0"


def test_update_candidate_preview_classifies_git_transfer_timeout_without_mutation(
  client, auth, db, tmp_path, bypass_url_validation,
):
  base = "https://raw.githubusercontent.com/acme/preview-timeout/main/"
  manifest = {
    "id": "preview-timeout", "name": "Preview timeout", "version": "1.0.0",
    "description": "Git preview timeout", "entry": "index.jsx",
  }
  _, bare, _ = _make_clone_fixture(tmp_path, JSX_MULTI, "", manifest)
  installed = _install_clone_fixture(
    client, auth, base, manifest, JSX_MULTI, "", bare,
  )
  assert installed.status_code == 201, installed.text
  app_id = installed.json()["id"]
  repo = Path(get_settings().data_dir) / "apps" / manifest["id"]
  before = (repo / "index.jsx").read_bytes()
  upstream = app_git.head_sha(repo, app_git.UPSTREAM_BRANCH)

  with patch(
    "app.install._derive_repo_ref", return_value=(bare.as_uri(), "main"),
  ), patch(
    "app.app_git._transfer",
    side_effect=app_git.GitTransferTimeout("it ran longer than 600 seconds"),
  ) as network:
    response = client.get(
      f"/api/apps/{app_id}/update-candidate-preview", headers=auth,
    )

  network.assert_called_once()
  assert response.status_code == 409, response.text
  detail = response.json()["detail"]
  assert detail["code"] == "git_transfer_timeout"
  assert "timed out: it ran longer than 600 seconds" in detail["message"]
  assert "installed version was left unchanged" in detail["message"]
  assert (repo / "index.jsx").read_bytes() == before
  assert app_git.head_sha(repo, app_git.UPSTREAM_BRANCH) == upstream
  db.expire_all()
  assert db.get(models.App, app_id).version == manifest["version"]


def test_update_candidate_preview_applies_the_reviewed_commit_without_refetch(
  client, auth, db, tmp_path, bypass_url_validation,
):
  """Apply uses the reviewed Git commit even when its branch moves later."""
  from app import models

  base = "https://raw.githubusercontent.com/hamzamerzic/app-selected/main/"
  manifest = {
    "id": "selected-candidate",
    "name": "Selected candidate",
    "version": "1.0.0",
    "description": "One reviewed Git commit",
    "entry": "index.jsx",
  }
  work, bare, _ = _make_clone_fixture(tmp_path, JSX_MULTI, "")
  (work / "mobius.json").write_text(json.dumps(manifest), encoding="utf-8")
  _fixture_commit(work, "manifest")
  subprocess.run(
    ["git", "-C", str(work), "push", "-q", str(bare), "main"],
    check=True, env=app_git._git_env(work),
  )
  installed = _install_clone_fixture(
    client, auth, base, manifest, JSX_MULTI, "", bare,
  )
  assert installed.status_code == 201, installed.text
  app_id = installed.json()["id"]

  pinned_identity = (
    "https://raw.githubusercontent.com/hamzamerzic/app-selected/"
    "0123456789abcdef0123456789abcdef01234567"
    "#manifest-id=selected-candidate"
  )
  row = db.query(models.App).filter(models.App.id == app_id).one()
  row.manifest_url = pinned_identity
  db.commit()

  selected_url = base + "mobius.json"
  next_manifest = {
    **manifest,
    "version": "2.0.0",
    "permissions": {"manage_apps": True},
  }
  incoming = JSX_MULTI.replace("ORIGINAL FOOTER", "SELECTED REF FOOTER")
  (work / "mobius.json").write_text(json.dumps(next_manifest), encoding="utf-8")
  (work / "index.jsx").write_text(incoming, encoding="utf-8")
  reviewed_commit = _fixture_commit(work, "v2")
  subprocess.run(
    ["git", "-C", str(work), "push", "-q", str(bare), "main"],
    check=True, env=app_git._git_env(work),
  )
  with patch("app.install._derive_repo_ref", return_value=(bare.as_uri(), "main")):
    preview = client.get(
      f"/api/apps/{app_id}/update-candidate-preview",
      headers=auth,
      params={"manifest_url": selected_url},
    )

  assert preview.status_code == 200, preview.text
  payload = preview.json()
  assert payload["upstream_version"] == "2.0.0"
  assert payload["upstream_commit"] == reviewed_commit
  assert "data.manage_apps" in payload["capability_preview"]["capability_diff"]["added"]
  assert "SELECTED REF FOOTER" in payload["upstream_diff"]
  assert "ORIGINAL FOOTER" in payload["upstream_diff"]

  from fastapi import HTTPException
  from app import install
  with pytest.raises(HTTPException) as caught:
    asyncio.run(install.install_from_manifest(
      db,
      manifest_url=None,
      manifest=next_manifest,
      raw_base=base,
      source="store",
      expected_app_id=app_id,
      expected_upstream_commit=payload["upstream_commit"],
      expected_candidate_digest="0" * 64,
    ))
  assert caught.value.status_code == 409
  assert caught.value.detail["code"] == "pending_update_changed"

  (work / "mobius.json").write_text(
    json.dumps({**manifest, "version": "3.0.0"}), encoding="utf-8",
  )
  (work / "index.jsx").write_text(
    JSX_MULTI.replace("ORIGINAL FOOTER", "UNREVIEWED FOOTER"), encoding="utf-8",
  )
  _fixture_commit(work, "v3")
  subprocess.run(
    ["git", "-C", str(work), "push", "-q", str(bare), "main"],
    check=True, env=app_git._git_env(work),
  )
  with patch("app.install.httpx.AsyncClient") as http_client:
    applied = client.post("/api/apps/install", headers=auth, json={
      "manifest_url": selected_url,
      "reviewed_source_digest": payload["source_digest"],
      "update_app_id": app_id,
      "reviewed_upstream_commit": payload["upstream_commit"],
    })
  assert applied.status_code == 201, applied.text
  http_client.assert_not_called()
  assert applied.json()["id"] == app_id
  assert applied.json()["version"] == "2.0.0"
  source_dir = Path(get_settings().data_dir) / "apps" / manifest["id"]
  assert "SELECTED REF FOOTER" in (source_dir / "index.jsx").read_text()
  assert "UNREVIEWED FOOTER" not in (source_dir / "index.jsx").read_text()


def test_store_update_of_a_resolved_release_finishes_it(
  client, auth, db, tmp_path, bypass_url_validation,
):
  """Pressing Update again never discards the resolver's work: while it is
  in progress the checkout survives, and once committed the same reviewed
  release installs from it."""
  from app import install

  base = "https://raw.githubusercontent.com/example/app-resumed/main/"
  manifest = {
    "id": "resumed-update",
    "name": "Resumed update",
    "version": "1.0.0",
    "description": "Resolved then updated from the Store",
    "entry": "index.jsx",
  }
  work, bare, _ = _make_clone_fixture(tmp_path, JSX_MULTI, "")
  (work / "mobius.json").write_text(json.dumps(manifest), encoding="utf-8")
  _fixture_commit(work, "manifest")
  subprocess.run(
    ["git", "-C", str(work), "push", "-q", str(bare), "main"],
    check=True, env=app_git._git_env(work),
  )
  installed = _install_clone_fixture(
    client, auth, base, manifest, JSX_MULTI, "", bare,
  )
  assert installed.status_code == 201, installed.text
  app_id = installed.json()["id"]
  source_dir = Path(get_settings().data_dir) / "apps" / manifest["id"]
  (source_dir / "index.jsx").write_text(
    JSX_MULTI.replace("ORIGINAL TITLE", "LOCAL TITLE"),
  )
  (work / "mobius.json").write_text(
    json.dumps({**manifest, "version": "2.0.0"}), encoding="utf-8",
  )
  (work / "index.jsx").write_text(
    JSX_MULTI.replace("ORIGINAL TITLE", "UPSTREAM TITLE"), encoding="utf-8",
  )
  _fixture_commit(work, "v2")
  subprocess.run(
    ["git", "-C", str(work), "push", "-q", str(bare), "main"],
    check=True, env=app_git._git_env(work),
  )
  with patch("app.install._derive_repo_ref", return_value=(bare.as_uri(), "main")):
    preview = client.get(
      f"/api/apps/{app_id}/update-candidate-preview", headers=auth,
    )
  assert preview.status_code == 200, preview.text

  def press_update():
    with patch("app.install.httpx.AsyncClient"):
      return client.post("/api/apps/install", headers=auth, json={
        "manifest_url": base + "mobius.json",
        "reviewed_source_digest": preview.json()["source_digest"],
        "update_app_id": app_id,
        "reviewed_upstream_commit": preview.json()["upstream_commit"],
      })

  assert press_update().json()["mode"] == "conflict"
  opened = client.post(f"/api/apps/{app_id}/conflict-resolver-chat", headers=auth)
  assert opened.status_code == 200, opened.text
  checkout = pending_update.pending_update_worktree(source_dir)
  resolved = JSX_MULTI.replace("ORIGINAL TITLE", "RESOLVED TITLE")
  (checkout / "index.jsx").write_text(resolved)

  assert press_update().json()["mode"] == "conflict"
  assert (checkout / "index.jsx").read_text() == resolved

  app_git._run(checkout, "commit", "-qam", "resolve")
  finished = press_update()
  assert finished.status_code == 201, finished.text
  assert finished.json()["mode"] == "update"
  assert finished.json()["version"] == "2.0.0"
  assert (source_dir / "index.jsx").read_text() == resolved
  assert not checkout.exists()


def _publish_clone_files(work: Path, bare: Path, files: dict[str, str]) -> str:
  for rel, text in files.items():
    (work / rel).parent.mkdir(parents=True, exist_ok=True)
    (work / rel).write_text(text, encoding="utf-8")
  head = _fixture_commit(work, "release")
  subprocess.run(
    ["git", "-C", str(work), "push", "-q", str(bare), "main"],
    check=True, env=app_git._git_env(work),
  )
  return head


def _press_reviewed_update(client, auth, app_id, bare, manifest_url):
  with patch("app.install._derive_repo_ref", return_value=(bare.as_uri(), "main")):
    preview = client.get(
      f"/api/apps/{app_id}/update-candidate-preview",
      headers=auth,
      params={"manifest_url": manifest_url},
    )
  assert preview.status_code == 200, preview.text
  with patch("app.install.httpx.AsyncClient"):
    return client.post("/api/apps/install", headers=auth, json={
      "manifest_url": manifest_url,
      "reviewed_source_digest": preview.json()["source_digest"],
      "update_app_id": app_id,
      "reviewed_upstream_commit": preview.json()["upstream_commit"],
    })


def _install_readme_fixture(client, auth, tmp_path, app_id, manifest, files=None):
  base = f"https://raw.githubusercontent.com/example/{app_id}/main/"
  work, bare, _ = _make_clone_fixture(tmp_path, CLONE_INDEX_V1, CLONE_CARDS_V1)
  _publish_clone_files(work, bare, {
    "mobius.json": json.dumps(manifest), "README.md": "readme v1\n",
    **(files or {}),
  })
  installed = _install_clone_fixture(
    client, auth, base, manifest, CLONE_INDEX_V1, CLONE_CARDS_V1, bare,
    include_source_file="cards.js" in (manifest.get("source_files") or []),
    files=files,
  )
  assert installed.status_code == 201, installed.text
  source_dir = Path(get_settings().data_dir) / "apps" / manifest["id"]
  return base, work, bare, installed.json()["id"], source_dir


@pytest.mark.parametrize("field", [
  "service", "setup", "schedule", "python", "agent_activities", "tools",
  "project_templates", "model_provider",
])
@pytest.mark.asyncio
async def test_executable_manifest_features_are_excluded_from_ancillary_resolution(field):
  # Independent list of features the platform executes; the JS-only gate
  # cannot prove their dependency completeness, even if disabled.
  manifest = {
    "id": "runtime-feature", "name": "Runtime", "version": "1.0.0",
    "entry": "index.jsx", "description": "Runtime feature",
  }
  assert not await install._kept_local_bundle_unchanged(
    {"index.jsx": b"export default function App() { return null }"},
    {**manifest, field: None}, {}, {}, ["README.md"],
  )


def test_update_package_paths_uses_declarations_not_metadata():
  manifest = {
    "id": "declarations", "name": "README.md", "description": "README.md",
    "version": "1.0.0", "entry": "index.jsx", "icon": "logo.png",
    "source_files": ["service.py", "setup.sh", "requirements.lock", "prompt.md",
                     "guide/SKILL.md", "guide/notes.md"],
    "service": {"entry": "service.py"},
    "setup": {"steps": ["setup.sh"]},
    "python": {"lock": "requirements.lock"},
    "system_prompt": "prompt.md", "skills": ["guide/"],
    "schedule": {"default": "0 * * * *", "job": "job.sh"},
    "static_assets": {"served.js": "art/module.js"},
    "storage_seeds": {"seed.json": "seed-source.json", "inline.json": {"text": "README.md"}},
  }
  local = {**manifest, "source_files": [*manifest["source_files"], "local.js"]}
  with patch("app.install.app_git.read_blob", return_value=json.dumps(local).encode()):
    protected = install._update_package_paths("unused", manifest)
  assert protected == {
    "mobius.json", "index.jsx", "logo.png", "job.sh", "service.py", "setup.sh",
    "requirements.lock", "prompt.md", "guide/SKILL.md", "guide/notes.md", "local.js",
    "art/module.js", "static/", "seed-source.json",
  }
  assert protected.isdisjoint({"README.md", "served.js", "guide/undeclared.md", "seed.json"})


def test_served_static_conflict_parks_for_the_resolver(
  client, auth, tmp_path, bypass_url_validation,
):
  """Undeclared files below static/ are served, so they are never kept local."""
  manifest = _simple_manifest("served-static")
  base = "https://raw.githubusercontent.com/example/served-static/main/"
  index = (
    "fetch('/app-assets/served-static/store/rules.txt').then(r => r.text());"
    " export default () => <div>rules</div>"
  )
  work, bare, _ = _make_clone_fixture(tmp_path, index, CLONE_CARDS_V1)
  (work / "static/store").mkdir(parents=True)
  _publish_clone_files(work, bare, {
    "mobius.json": json.dumps(manifest), "static/store/rules.txt": "BASE_POLICY",
  })
  installed = _install_clone_fixture(
    client, auth, base, manifest, index, CLONE_CARDS_V1, bare,
  )
  assert installed.status_code == 201, installed.text
  source_dir = Path(installed.json()["source_dir"])
  served = client.get("/app-assets/served-static/store/rules.txt")
  assert served.status_code == 200 and served.text == "BASE_POLICY"
  (source_dir / "static/store/rules.txt").write_text("LOCAL_POLICY")
  _publish_clone_files(work, bare, {
    "mobius.json": json.dumps({**manifest, "version": "2.0.0"}),
    "static/store/rules.txt": "UPSTREAM_POLICY",
  })

  updated = _press_reviewed_update(
    client, auth, installed.json()["id"], bare, base + "mobius.json",
  )

  assert updated.status_code == 201, updated.text
  assert updated.json()["mode"] == "conflict", updated.text
  assert "static/store/rules.txt" in updated.json()["conflict_paths"]
  assert client.get("/app-assets/served-static/store/rules.txt").text == "BASE_POLICY"


@pytest.mark.parametrize("local", [
  None, b"not json", b"[]", b'{"entry": "index.jsx"}',
  json.dumps({**MANIFEST_NEWS, "tools": [{"name": ["x"]}]}).encode(),
  json.dumps({**MANIFEST_NEWS, "agent_activities": {
    "broken": {"tool": ["x"], "running_label": "Running"},
  }}).encode(),
  b" " * (install._MANIFEST_MAX_BYTES + 1), b"[" * 2000 + b"]" * 2000,
])
def test_invalid_local_manifest_protects_every_path(local):
  with patch("app.install.app_git.read_blob", return_value=local):
    assert install._update_package_paths("unused", MANIFEST_NEWS) is None


@pytest.mark.parametrize("patch_fields", [
  {"tools": [{"name": ["x"]}]},
  {"agent_activities": {"broken": {"tool": ["x"], "running_label": "Running"}}},
])
def test_unhashable_tool_shapes_raise_manifest_contract_error(patch_fields):
  from app.manifest_contract import ManifestContractError, validate_manifest_contract

  with pytest.raises(ManifestContractError):
    validate_manifest_contract({**MANIFEST_NEWS, **patch_fields})


def test_unreadable_local_manifest_protects_every_path():
  with patch("app.install.app_git.read_blob", side_effect=OSError("unreadable")):
    assert install._update_package_paths("unused", MANIFEST_NEWS) is None


@pytest.mark.parametrize("files,declared", [
  ({"index.jsx": b"import './missing.js'"}, []),
  ({"index.jsx": b"import './sibling.js'", "sibling.js": b"export default 1"}, []),
  ({"index.jsx": b"export default 1"}, ["missing.js"]),
])
def test_incomplete_source_cannot_auto_keep_ancillary_conflicts(files, declared):
  manifest = {"entry": "index.jsx", "source_files": declared}
  assert install._source_completeness(files, manifest, {}).errors


@pytest.mark.parametrize("module,complete", [
  (b"export default 1", True),
  (b"import './missing.js'", False),
])
def test_benign_completeness_checks_actual_static_alias_bytes(module, complete):
  manifest = {"entry": "index.jsx", "static_assets": {"module.js": "art/module.js"}}
  files = {"index.jsx": b"import './static/module.js'"}
  assert (not install._source_completeness(files, manifest, {"module.js": module}).errors) is complete


@pytest.mark.parametrize("runtime", [
  {"service": {"entry": "service.py"}},
  {"schedule": {"job": "job.sh"}},
  {"schedule": {"job": "job.py"}},
  {"schedule": {"job": "job"}},
  {"schedule": {"job": "job.js"}},
  {"setup": {"steps": ["setup.sh"]}},
  {"agent_activities": {"build": {"entry": "build.sh"}}},
  {"project_templates": [{"artifact_types": [{"script": "build.sh"}]}]},
])
@pytest.mark.asyncio
async def test_unchecked_runtime_dependencies_keep_the_resolver_fallback(runtime):
  manifest = {"entry": "index.jsx", **runtime}
  assert not await install._kept_local_bundle_unchanged(
    {"index.jsx": b"export default 1"}, manifest, {}, {}, ["README.md"],
  )


@pytest.mark.parametrize("declared", [False, True])
def test_undeclared_package_version_conflict_uses_existing_auto_merge(
  client, auth, tmp_path, bypass_url_validation, declared,
):
  manifest = {
    "id": "package-version", "name": "Package version", "version": "1.0.0",
    "description": "Version merge", "entry": "index.jsx",
    **({"source_files": ["cards.js"]} if declared else {}),
  }
  base, work, bare, app_id, source_dir = _install_readme_fixture(
    client, auth, tmp_path, manifest["id"], manifest,
  )
  # Establish a shared base for the version conflict, then edit both sides.
  package = {"name": "package-version", "version": "1.0.0"}
  (source_dir / "package.json").write_text(json.dumps(package))
  app_git.commit_local(source_dir, "package base")
  _publish_clone_files(work, bare, {"package.json": json.dumps(package)})
  first = _press_reviewed_update(client, auth, app_id, bare, base + "mobius.json")
  assert first.status_code == 201, first.text
  (source_dir / "package.json").write_text(json.dumps({**package, "version": "1.0.1"}))
  _publish_clone_files(work, bare, {
    "mobius.json": json.dumps({**manifest, "version": "2.0.0"}),
    "package.json": json.dumps({**package, "version": "2.0.0"}),
  })

  updated = _press_reviewed_update(client, auth, app_id, bare, base + "mobius.json")

  assert updated.status_code == 201, updated.text
  assert updated.json()["mode"] == "update"
  assert json.loads((source_dir / "package.json").read_text())["version"] == "2.0.0"
  assert not pending_update.pending_conflict_update_receipt_present(source_dir)


def test_directory_file_conflict_goes_to_resolver_on_retries(
  client, auth, tmp_path, bypass_url_validation,
):
  manifest = {
    "id": "directory-conflict", "name": "Directory conflict", "version": "1.0.0",
    "description": "Owner file against upstream directory", "entry": "index.jsx",
    "source_files": ["cards.js"],
  }
  base, work, bare, app_id, source_dir = _install_readme_fixture(
    client, auth, tmp_path, manifest["id"], manifest,
  )
  (source_dir / "notes").write_text("owner notes\n")
  (work / "notes").mkdir()
  _publish_clone_files(work, bare, {
    "mobius.json": json.dumps({**manifest, "version": "2.0.0"}),
    "notes/a.md": "upstream notes\n",
  })

  for _ in range(2):
    updated = _press_reviewed_update(client, auth, app_id, bare, base + "mobius.json")
    assert updated.status_code == 201, updated.text
    assert updated.json()["mode"] == "conflict"
    assert pending_update.pending_conflict_update_receipt_present(source_dir)
    assert (source_dir / "notes").read_text() == "owner notes\n"
    assert not (source_dir / "notes~main").exists()


@pytest.mark.parametrize("store_shaped", [False, True])
def test_conflict_outside_the_package_keeps_local_and_updates(
  client, auth, tmp_path, bypass_url_validation, store_shaped,
):
  """Ancillary README conflicts keep the owner's version while updating.

  Undeclared listing media under static/store can still be served.
  """
  manifest = {
    "id": "undeclared-conflict", "name": "Undeclared", "version": "1.0.0",
    "description": "README.md", "entry": "index.jsx",
    "source_files": ["cards.js"],
  }
  files = {}
  if store_shaped:
    manifest.update({
      "author": "Example", "license": "MIT", "homepage": "https://example.test",
      "store": {
        "tagline": "Example community app", "description": "A community utility.",
        "screenshots": [{"src": "static/store/screen.png", "alt": "App screen"}],
      },
      "categories": ["utilities"],
      "system_app": False,
      "runtime": "react", "skills": ["guide.md"], "system_prompt": "prompt.md",
      "source_files": ["cards.js", "guide.md", "prompt.md"],
    })
    files = {"guide.md": "# Guide\n", "prompt.md": "App instructions\n"}
  base, work, bare, app_id, source_dir = _install_readme_fixture(
    client, auth, tmp_path, manifest["id"], manifest, files,
  )
  (source_dir / "README.md").write_text("readme local\n")
  index_v2 = CLONE_INDEX_V1.replace("TITLE_V1", "TITLE_V2")
  upstream_v2 = _publish_clone_files(work, bare, {
    "mobius.json": json.dumps({**manifest, "version": "2.0.0"}),
    "README.md": "readme upstream\n",
    "index.jsx": index_v2,
  })

  with patch("app.install.activity.log_event") as activity_log:
    updated = _press_reviewed_update(
      client, auth, app_id, bare, base + "mobius.json",
    )
  assert updated.status_code == 201, updated.text
  receipt = updated.json()["reconciliation"]
  assert any(
    call.args == ("app_install",) and call.kwargs.get("kept_local_paths") == receipt["kept_local_paths"]
    and "reconciliation" not in call.kwargs
    for call in activity_log.call_args_list
  )
  assert updated.json()["mode"] == "update"
  assert updated.json()["version"] == "2.0.0"
  assert any("README.md" in warning for warning in updated.json()["warnings"])
  assert updated.json()["reconciliation"]["kept_local_paths"] == ["README.md"]
  assert (source_dir / "README.md").read_text() == "readme local\n"
  assert (source_dir / "index.jsx").read_text() == index_v2
  assert not pending_update.pending_conflict_update_receipt_present(source_dir)
  assert app_git.ref_is_ancestor(source_dir, upstream_v2, "main") is True

  # The advanced base keeps later releases ordinary merges.
  index_v3 = CLONE_INDEX_V1.replace("TITLE_V1", "TITLE_V3")
  _publish_clone_files(work, bare, {
    "mobius.json": json.dumps({**manifest, "version": "3.0.0"}),
    "index.jsx": index_v3,
  })
  again = _press_reviewed_update(
    client, auth, app_id, bare, base + "mobius.json",
  )
  assert again.status_code == 201, again.text
  assert again.json()["mode"] == "update"
  assert again.json()["divergence"] == "clean_merge"
  assert (source_dir / "README.md").read_text() == "readme local\n"
  assert (source_dir / "index.jsx").read_text() == index_v3


@pytest.mark.parametrize("missing_import", [False, True])
def test_static_alias_completeness_controls_ancillary_conflict_fallback(
  client, auth, tmp_path, bypass_url_validation, missing_import,
):
  manifest = {
    "id": "static-completeness", "name": "Static completeness", "version": "1.0.0",
    "description": "Static imports", "entry": "index.jsx",
    "static_assets": {"module.js": "raw_module.js"},
  }
  index = "import value from './static/module.js'; export default () => <div>{value}</div>"
  module = "export default 'original'"
  base = "https://raw.githubusercontent.com/example/static-completeness/main/"
  work, bare, _ = _make_clone_fixture(tmp_path, index, CLONE_CARDS_V1)
  _publish_clone_files(work, bare, {
    "mobius.json": json.dumps(manifest), "README.md": "original\n", "raw_module.js": module,
  })
  responses = {
    base + "mobius.json": (200, json.dumps(manifest).encode()),
    base + "index.jsx": (200, index.encode()),
    base + "raw_module.js": (200, module.encode()),
  }
  with patch("app.install._derive_repo_ref", return_value=(bare.as_uri(), "main")), patch(
    "app.install.httpx.AsyncClient", side_effect=_fake_async_client(responses),
  ):
    installed = client.post("/api/apps/install", headers=auth, json={"manifest_url": base + "mobius.json"})
  assert installed.status_code == 201, installed.text
  source_dir = Path(installed.json()["source_dir"])
  (source_dir / "README.md").write_text("local\n")
  updated_module = "import './missing.js'; export default 'updated'" if missing_import else "export default 'updated'"
  _publish_clone_files(work, bare, {
    "mobius.json": json.dumps({**manifest, "version": "2.0.0"}),
    "README.md": "upstream\n", "raw_module.js": updated_module,
  })

  updated = _press_reviewed_update(client, auth, installed.json()["id"], bare, base + "mobius.json")

  assert updated.status_code == 201, updated.text
  assert updated.json()["mode"] == ("conflict" if missing_import else "update")
  assert (source_dir / "README.md").read_text() == "local\n"
  assert (source_dir / "static/module.js").read_text() == (module if missing_import else updated_module)


@pytest.mark.parametrize("local_executable", [False, True])
def test_ancillary_conflict_preserves_local_executable_mode(
  client, auth, tmp_path, bypass_url_validation, local_executable,
):
  manifest = {
    "id": "local-mode", "name": "Local mode", "version": "1.0.0",
    "description": "Mode preservation", "entry": "index.jsx", "source_files": ["cards.js"],
  }
  base, work, bare, app_id, source_dir = _install_readme_fixture(
    client, auth, tmp_path, manifest["id"], manifest,
  )
  readme = source_dir / "README.md"
  readme.write_text("local mode and content\n")
  readme.chmod(0o755 if local_executable else 0o644)
  # Exercise both directions of disagreement with the upstream mode.
  if local_executable:
    app_git._run(source_dir, "update-index", "--chmod=+x", "README.md")
    app_git.commit_local(source_dir, "local executable")
    (work / "README.md").chmod(0o644)
  else:
    (work / "README.md").chmod(0o755)
  _publish_clone_files(work, bare, {
    "mobius.json": json.dumps({**manifest, "version": "2.0.0"}),
    "README.md": "upstream mode and content\n",
  })

  updated = _press_reviewed_update(client, auth, app_id, bare, base + "mobius.json")

  assert updated.status_code == 201, updated.text
  assert updated.json()["mode"] == "update"
  assert readme.read_text() == "local mode and content\n"
  assert bool(readme.stat().st_mode & 0o111) is local_executable
  assert ("README.md" in app_git.read_tree_exec_paths(source_dir, "main")) is local_executable


def test_ancillary_owner_edit_survives_upstream_deletion(
  client, auth, tmp_path, bypass_url_validation,
):
  manifest = {
    "id": "upstream-delete", "name": "Upstream delete", "version": "1.0.0",
    "description": "Edit preservation", "entry": "index.jsx", "source_files": ["cards.js"],
  }
  base, work, bare, app_id, source_dir = _install_readme_fixture(
    client, auth, tmp_path, manifest["id"], manifest,
  )
  owner_bytes = b"owner edited readme\n"
  (source_dir / "README.md").write_bytes(owner_bytes)
  (work / "README.md").unlink()
  _publish_clone_files(work, bare, {
    "mobius.json": json.dumps({**manifest, "version": "2.0.0"}),
  })

  updated = _press_reviewed_update(client, auth, app_id, bare, base + "mobius.json")

  assert updated.status_code == 201, updated.text
  assert updated.json()["mode"] == "update"
  assert updated.json()["reconciliation"]["kept_local_paths"] == ["README.md"]
  assert "README.md" in " ".join(updated.json()["warnings"])
  assert (source_dir / "README.md").read_bytes() == owner_bytes
  assert app_git.read_blob(source_dir, "main", "README.md") == owner_bytes


def test_ancillary_conflict_preserves_local_deletion(
  client, auth, tmp_path, bypass_url_validation,
):
  manifest = {
    "id": "local-delete", "name": "Local delete", "version": "1.0.0",
    "description": "Deletion preservation", "entry": "index.jsx", "source_files": ["cards.js"],
  }
  base, work, bare, app_id, source_dir = _install_readme_fixture(
    client, auth, tmp_path, manifest["id"], manifest,
  )
  (source_dir / "README.md").unlink()
  _publish_clone_files(work, bare, {
    "mobius.json": json.dumps({**manifest, "version": "2.0.0"}),
    "README.md": "upstream edit\n",
  })

  updated = _press_reviewed_update(client, auth, app_id, bare, base + "mobius.json")

  assert updated.status_code == 201, updated.text
  assert updated.json()["mode"] == "update"
  assert not (source_dir / "README.md").exists()
  assert app_git.read_blob(source_dir, "main", "README.md") is None


@pytest.mark.parametrize("declared_by", ["incoming", "local"])
def test_conflict_in_a_declared_file_still_needs_the_resolver(
  client, auth, tmp_path, bypass_url_validation, declared_by,
):
  """Either manifest declaring the path keeps it a package conflict."""
  manifest = {
    "id": f"declared-{declared_by}", "name": "Declared", "version": "1.0.0",
    "description": "Declared conflict", "entry": "index.jsx",
    "source_files": ["cards.js"],
  }
  base, work, bare, app_id, source_dir = _install_readme_fixture(
    client, auth, tmp_path, manifest["id"], manifest,
  )
  declaring = {**manifest, "source_files": ["cards.js", "README.md"]}
  (source_dir / "README.md").write_text("readme local\n")
  if declared_by == "local":
    (source_dir / "mobius.json").write_text(json.dumps(declaring))
  incoming = declaring if declared_by == "incoming" else manifest
  _publish_clone_files(work, bare, {
    "mobius.json": json.dumps({**incoming, "version": "2.0.0"}),
    "README.md": "readme upstream\n",
  })

  conflicted = _press_reviewed_update(
    client, auth, app_id, bare, base + "mobius.json",
  )

  assert conflicted.status_code == 201, conflicted.text
  assert conflicted.json()["mode"] == "conflict"
  assert "README.md" in conflicted.json()["conflict_paths"]
  assert (source_dir / "README.md").read_text() == "readme local\n"
  assert pending_update.pending_conflict_update_receipt_present(source_dir)
  opened = client.post(f"/api/apps/{app_id}/conflict-resolver-chat", headers=auth)
  assert opened.status_code == 200, opened.text
  checkout = pending_update.pending_update_worktree(source_dir)
  assert "<<<<<<<" in (checkout / "README.md").read_text()


@pytest.mark.parametrize("local_deleted", [False, True])
def test_conflict_in_an_undeclared_import_still_needs_the_resolver(
  client, auth, tmp_path, bypass_url_validation, local_deleted,
):
  """A Git install can bundle an imported file its manifest omits, so that
  file stays part of what the update must reconcile."""
  manifest = {
    "id": "undeclared-import", "name": "Undeclared import",
    "version": "1.0.0", "description": "Imported", "entry": "index.jsx",
  }
  base, work, bare, app_id, source_dir = _install_readme_fixture(
    client, auth, tmp_path, manifest["id"], manifest,
  )
  if local_deleted:
    (source_dir / "cards.js").unlink()
  else:
    (source_dir / "cards.js").write_text(
      CLONE_CARDS_V1.replace("CARD_V1", "CARD_LOCAL"),
    )
  _publish_clone_files(work, bare, {
    "mobius.json": json.dumps({**manifest, "version": "2.0.0"}),
    "cards.js": CLONE_CARDS_V1.replace("CARD_V1", "CARD_UPSTREAM"),
  })

  conflicted = _press_reviewed_update(
    client, auth, app_id, bare, base + "mobius.json",
  )

  assert conflicted.status_code == 201, conflicted.text
  assert conflicted.json()["mode"] == "conflict"
  assert conflicted.json()["conflict_paths"] == ["cards.js"]


def test_update_accepts_the_apps_own_stored_manifest_url(
  client, auth, tmp_path, bypass_url_validation,
):
  """The `manifest_url` the app list returns installs its update as is."""
  manifest = {
    "id": "stored-address", "name": "Stored address", "version": "1.0.0",
    "description": "Stored identity key", "entry": "index.jsx",
    "source_files": ["cards.js"],
  }
  base, work, bare, app_id, source_dir = _install_readme_fixture(
    client, auth, tmp_path, manifest["id"], manifest,
  )
  listed = client.get("/api/apps/", headers=auth)
  stored = next(app for app in listed.json() if app["id"] == app_id)["manifest_url"]
  assert stored == base.rstrip("/") + "#manifest-id=stored-address"
  index_v2 = CLONE_INDEX_V1.replace("TITLE_V1", "TITLE_V2")
  _publish_clone_files(work, bare, {
    "mobius.json": json.dumps({**manifest, "version": "2.0.0"}),
    "index.jsx": index_v2,
  })

  updated = _press_reviewed_update(client, auth, app_id, bare, stored)

  assert updated.status_code == 201, updated.text
  assert updated.json()["mode"] == "update"
  assert updated.json()["id"] == app_id
  assert updated.json()["manifest_url"] == stored
  assert (source_dir / "index.jsx").read_text() == index_v2


def test_install_from_a_stored_manifest_url_keeps_its_package_binding(
  client, auth, bypass_url_validation,
):
  base = "https://stored-key.test/repo/"
  manifest = {**MANIFEST_NEWS, "id": "stored-key"}
  installed = _install_v1(client, auth, base, manifest, JSX)
  assert installed.status_code == 201, installed.text
  stored = installed.json()["manifest_url"]
  assert stored.endswith("#manifest-id=stored-key")
  responses = {
    base + "mobius.json": (200, json.dumps(manifest).encode()),
    base + "index.jsx": (200, JSX.encode()),
    base + "icon.png": (200, _png_bytes()),
    base + "prompt.md": (200, PROMPT.encode()),
    base + "fetch.sh": (200, b""),
  }

  def post(url):
    with patch(
      "app.install.httpx.AsyncClient",
      side_effect=_fake_async_client(responses),
    ):
      return client.post("/api/apps/install", headers=auth, json={
        "manifest_url": url,
      })

  reinstalled = post(stored)
  assert reinstalled.status_code == 201, reinstalled.text
  assert reinstalled.json()["id"] == installed.json()["id"]
  assert reinstalled.json()["mode"] == "update"

  # The identity names one package; another app at that address is refused.
  other = post(stored.replace("#manifest-id=stored-key", "#manifest-id=other"))
  assert other.status_code == 409, other.text

  with patch("app.install.httpx.AsyncClient", side_effect=_fake_async_client(responses)):
    preview = client.post("/api/apps/preview", headers=auth, json={
      "manifest_url": stored.replace("#manifest-id=stored-key", "#manifest-id=other"),
    })
  assert preview.status_code == 409, preview.text


def test_install_preview_compares_a_renamed_app_with_the_row_install_updates(
  client, auth, bypass_url_validation,
):
  """A `previous_id` rename previews against the installed row, not as new."""
  base = "https://preview-rename.test/repo/"
  manifest = {**MANIFEST_NEWS, "id": "preview-rename"}
  installed = _install_v1(client, auth, base, manifest, JSX)
  assert installed.status_code == 201, installed.text
  renamed = {
    **manifest, "id": "preview-renamed", "previous_id": "preview-rename",
    "version": "2.0.0",
  }
  responses = {
    base + "mobius.json": (200, json.dumps(renamed).encode()),
    base + "index.jsx": (200, JSX.encode()),
    base + "icon.png": (200, _png_bytes()),
    base + "prompt.md": (200, PROMPT.encode()),
    base + "fetch.sh": (200, b""),
  }
  with patch("app.install.httpx.AsyncClient", side_effect=_fake_async_client(responses)):
    preview = client.post("/api/apps/preview", headers=auth, json={
      "manifest_url": base + "mobius.json",
    })
  assert preview.status_code == 200, preview.text
  assert preview.json()["installed_contract"] is not None
  assert preview.json()["installed_contract"] == preview.json()["capability_contract"]

  with patch("app.install.httpx.AsyncClient", side_effect=_fake_async_client(responses)):
    applied = client.post("/api/apps/install", headers=auth, json={
      "manifest_url": base + "mobius.json",
    })
  assert applied.status_code == 201, applied.text
  assert applied.json()["mode"] == "update"
  assert applied.json()["id"] == installed.json()["id"]


def test_missing_reviewed_git_commit_is_a_stale_update(
  client, auth, bypass_url_validation,
):
  app = create_local_app(client, auth, name="Missing reviewed commit")
  rejected = client.post("/api/apps/install", headers=auth, json={
    "manifest_url": (
      "https://raw.githubusercontent.com/acme/missing-reviewed/main/mobius.json"
    ),
    "reviewed_source_digest": "0" * 64,
    "update_app_id": app["id"],
    "reviewed_upstream_commit": "f" * 40,
  })
  assert rejected.status_code == 409, rejected.text
  assert rejected.json()["detail"]["code"] == "update_changed"


def test_update_candidate_preview_rejects_a_different_catalog_app(
  client, auth, db, bypass_url_validation,
):
  """A manager cannot bind an installed row to another trusted package."""
  from app import models

  base = "https://candidate-mismatch.test/repo/"
  manifest = {**MANIFEST_NEWS, "id": "candidate-mismatch"}
  installed = _install_v1(client, auth, base, manifest, JSX)
  assert installed.status_code == 201, installed.text
  app_id = installed.json()["id"]
  row = db.query(models.App).filter(models.App.id == app_id).one()
  row.manifest_url = (
    "https://raw.githubusercontent.com/mobius-os/app-one/main"
    "#manifest-id=candidate-mismatch"
  )
  db.commit()

  other_url = (
    "https://raw.githubusercontent.com/mobius-os/app-two/main/mobius.json"
  )
  responses = {
    other_url: (200, json.dumps(manifest).encode()),
    other_url.rsplit("/", 1)[0] + "/index.jsx": (200, JSX.encode()),
    other_url.rsplit("/", 1)[0] + "/icon.png": (200, _png_bytes()),
    other_url.rsplit("/", 1)[0] + "/prompt.md": (200, PROMPT.encode()),
    other_url.rsplit("/", 1)[0] + "/fetch.sh": (200, b""),
  }
  with _git_update_source(_git_candidate(manifest, JSX)):
    preview = client.get(
      f"/api/apps/{app_id}/update-candidate-preview",
      headers=auth,
      params={"manifest_url": other_url},
    )
  assert preview.status_code == 409, preview.text
  assert preview.json()["detail"]["code"] == "identity_mismatch"
  assert "different app" in preview.json()["detail"]["message"]



def test_update_check_manager_token_reads_installed_local_version(
  client, db, auth, bypass_url_validation,
):
  """The App Store can check updates for apps it manages."""
  base = "https://preview-manager.test/repo/"
  m = {**MANIFEST_NEWS, "id": "preview-manager-target"}
  r1 = _install_v1(client, auth, base, m, JSX_MULTI)
  assert r1.status_code == 201, r1.text
  target_app_id = r1.json()["id"]

  jsx_v2 = JSX_MULTI.replace("ORIGINAL FOOTER", "MANAGED UPDATE FOOTER")
  r2 = _update_v2(client, auth, base, {**m, "version": "2.0.0"}, jsx_v2)
  assert r2.status_code == 201, r2.text

  manager_app_id = _seed_app_with_perms(
    db, perms_cross_write="none", manage_apps=True,
  )
  db.commit()
  token = mint_app_token(manager_app_id)

  checked = client.get(
    f"/api/apps/{target_app_id}/update-check",
    headers={"Authorization": f"Bearer {token}"},
  )
  assert checked.status_code == 200, checked.text
  assert checked.json()["local_version"] == "2.0.0"


def test_update_checks_reject_ordinary_app_token_for_other_app(
  client, db, auth, bypass_url_validation,
):
  """App tokens without manage_apps cannot inspect another app's updates."""
  base = "https://preview-denied.test/repo/"
  m = {**MANIFEST_NEWS, "id": "preview-denied-target"}
  r1 = _install_v1(client, auth, base, m, JSX_MULTI)
  assert r1.status_code == 201, r1.text
  target_app_id = r1.json()["id"]

  caller_app_id = _seed_app_with_perms(
    db, perms_cross_write="none", manage_apps=False,
  )
  db.commit()
  token = mint_app_token(caller_app_id)

  for path in ("update-check", "update-candidate-preview"):
    denied = client.get(
      f"/api/apps/{target_app_id}/{path}",
      headers={"Authorization": f"Bearer {token}"},
    )
    assert denied.status_code == 403, denied.text
    assert "manage_apps" in denied.json()["detail"]


def _simple_manifest(
  app_id, version="1.0.0", previous_id=None, previous_manifest_url=None,
):
  """A minimal installable manifest (no schedule/icon/seeds) for the
  adoption tests, so the response map only needs mobius.json + index.jsx."""
  m = {
    "id": app_id,
    "name": app_id.replace("-", " ").title(),
    "version": version,
    "description": f"{app_id} app",
    "entry": "index.jsx",
    "permissions": {"cross_app_access": "none", "share_with_apps": "none"},
  }
  if previous_id is not None:
    m["previous_id"] = previous_id
  if previous_manifest_url is not None:
    m["previous_manifest_url"] = previous_manifest_url
  return m


def _install_simple(client, auth, base, manifest, jsx=JSX):
  responses = {
    base + "mobius.json": (200, json.dumps(manifest).encode()),
    base + "index.jsx": (200, jsx.encode()),
  }
  with patch(
    "app.install.httpx.AsyncClient",
    side_effect=_fake_async_client(responses),
  ):
    return client.post("/api/apps/install", headers=auth, json={
      "manifest_url": base + "mobius.json",
    })


def test_store_install_honours_the_shell_shortcuts_opt_out(
  client, auth, db, bypass_url_validation,
):
  default = _install_simple(
    client, auth, "https://keys-default.test/repo/",
    _simple_manifest("keys-default-app"),
  )
  assert default.status_code == 201, default.text
  assert default.json()["shell_shortcuts"] is True

  manifest = _simple_manifest("keys-off-app")
  manifest["shell_shortcuts"] = False
  opted_out = _install_simple(
    client, auth, "https://keys-off.test/repo/", manifest,
  )
  assert opted_out.status_code == 201, opted_out.text
  assert opted_out.json()["shell_shortcuts"] is False
  persisted = db.query(models.App).filter(
    models.App.id == opted_out.json()["id"],
  ).one()
  assert persisted.shell_shortcuts is False

  # A Store update whose manifest drops the field restores the default.
  restored = _install_simple(
    client, auth, "https://keys-off.test/repo/",
    _simple_manifest("keys-off-app", version="2.0.0"),
  )
  assert restored.status_code == 201, restored.text
  assert restored.json()["mode"] == "update"
  assert restored.json()["shell_shortcuts"] is True
  db.refresh(persisted)
  assert persisted.shell_shortcuts is True


def test_install_response_includes_capability_flags(
  client, auth, db, bypass_url_validation,
):
  """The immediate install response must match the persisted app capabilities."""
  base = "https://caps.test/repo/"
  manifest = _simple_manifest("capability-app")
  manifest["embeds_agent"] = True
  manifest["permissions"]["manage_apps"] = True
  manifest["permissions"]["github_access"] = True
  manifest["permissions"]["manage_skills"] = True
  manifest["permissions"]["github_connect"] = True
  manifest["permissions"]["filesystem_access"] = True
  manifest["permissions"]["connect_manage"] = True

  r = _install_simple(client, auth, base, manifest)

  assert r.status_code == 201, r.text
  payload = r.json()
  assert payload["embeds_agent"] is True
  assert payload["manage_apps"] is True
  assert payload["github_access"] is True
  assert payload["manage_skills"] is True
  assert payload["github_connect"] is True
  assert payload["filesystem_access"] is True

  listed = client.get("/api/apps/", headers=auth).json()
  row = next(app for app in listed if app["id"] == payload["id"])
  assert row["embeds_agent"] is True
  assert row["manage_apps"] is True
  assert row["github_access"] is True
  assert row["manage_skills"] is True
  assert row["github_connect"] is True
  assert row["filesystem_access"] is True
  persisted = db.query(models.App).filter(models.App.id == payload["id"]).one()
  assert persisted.connect_manage is True


def test_install_rejects_non_boolean_filesystem_capability(
  client, auth, bypass_url_validation,
):
  manifest = _simple_manifest("bad-filesystem-capability")
  manifest["permissions"]["filesystem_access"] = "yes"
  response = _install_simple(client, auth, "https://bad-fs-cap.test/repo/", manifest)
  assert response.status_code == 400
  assert "filesystem_access" in response.text


def test_install_rejects_non_boolean_github_connect_capability(
  client, auth, bypass_url_validation,
):
  manifest = _simple_manifest("bad-github-connect-capability")
  manifest["permissions"]["github_connect"] = "yes"
  response = _install_simple(
    client,
    auth,
    "https://bad-github-connect-cap.test/repo/",
    manifest,
  )
  assert response.status_code == 400
  assert "github_connect" in response.text


def test_install_validates_previous_id_field(client, auth, bypass_url_validation):
  """`previous_id` is held to the same slug rules as `id`, and may not equal
  `id` (a self-pointer would be a no-op that only confuses the migration)."""
  base = "https://prev-bad.test/repo/"
  # Purely numeric — reserved for the storage path, same as `id`.
  bad_numeric = _simple_manifest("renamed", previous_id="123")
  r = _install_simple(client, auth, base, bad_numeric)
  assert r.status_code == 400, r.text
  assert "previous_id" in r.text

  # Equal to id.
  base2 = "https://prev-self.test/repo/"
  self_ref = _simple_manifest("renamed", previous_id="renamed")
  r2 = _install_simple(client, auth, base2, self_ref)
  assert r2.status_code == 400, r2.text
  assert "previous_id" in r2.text

  # A repository predecessor is meaningful only as part of an id rename.
  missing_id = _simple_manifest(
    "renamed", previous_manifest_url="https://example.test/old/mobius.json",
  )
  r3 = _install_simple(client, auth, "https://prev-missing.test/repo/", missing_id)
  assert r3.status_code == 400, r3.text
  assert "requires `previous_id`" in r3.text

  # Credentials, mutable query parameters, and non-HTTPS predecessors are not
  # durable package identities.
  bad_url = _simple_manifest(
    "renamed", previous_id="old",
    previous_manifest_url="http://user:pass@example.test/old?ref=main",
  )
  r4 = _install_simple(client, auth, "https://prev-url.test/repo/", bad_url)
  assert r4.status_code == 400, r4.text
  assert "absolute HTTPS URL" in r4.text


def test_permanent_identity_manifest_requires_stable_service_id(
  client, auth, bypass_url_validation,
):
  manifest = _simple_manifest("social")
  manifest["package_id"] = "app.mobius.social"
  manifest["source_files"] = ["service.py"]
  manifest["service"] = {"entry": "service.py", "access": "public"}

  response = _install_simple(
    client, auth, "https://identity.test/social/", manifest,
  )

  assert response.status_code == 400
  assert "service.id" in response.text


def test_service_identity_collision_is_a_clear_install_conflict(
  client, auth, bypass_url_validation,
):
  service_source = b'import json, sys\njson.dump({"status": 200}, sys.stdout)\n'

  def install(app_id: str, package_id: str):
    base = f"https://identity.test/{app_id}/"
    manifest = _simple_manifest(app_id)
    manifest.update({
      "package_id": package_id,
      "source_files": ["service.py"],
      "service": {"id": "shared-api", "entry": "service.py"},
    })
    responses = {
      base + "mobius.json": (200, json.dumps(manifest).encode()),
      base + "index.jsx": (200, JSX.encode()),
      base + "service.py": (200, service_source),
    }
    with patch(
      "app.install.httpx.AsyncClient",
      side_effect=_fake_async_client(responses),
    ):
      return client.post(
        "/api/apps/install", headers=auth,
        json={"manifest_url": base + "mobius.json"},
      )

  first = install("first-service", "app.example.first")
  second = install("second-service", "app.example.second")

  assert first.status_code == 201, first.text
  assert second.status_code == 409
  assert "service identity is already installed" in second.text


def test_implicit_service_identity_follows_unique_slug_on_install_and_update(
  client, auth, db, bypass_url_validation,
):
  service_source = b'import json, sys\njson.dump({"status": 200}, sys.stdout)\n'

  def install(base: str, version: str):
    manifest = _simple_manifest("shared-service", version=version)
    manifest.update({
      "source_files": ["service.py"],
      "service": {"entry": "service.py"},
    })
    responses = {
      base + "mobius.json": (200, json.dumps(manifest).encode()),
      base + "index.jsx": (200, JSX.encode()),
      base + "service.py": (200, service_source),
    }
    with patch(
      "app.install.httpx.AsyncClient",
      side_effect=_fake_async_client(responses),
    ):
      return client.post(
        "/api/apps/install", headers=auth,
        json={"manifest_url": base + "mobius.json"},
      )

  first = install("https://implicit-one.test/repo/", "1.0.0")
  second = install("https://implicit-two.test/repo/", "1.0.0")
  updated = install("https://implicit-two.test/repo/", "2.0.0")

  assert first.status_code == 201, first.text
  assert second.status_code == 201, second.text
  assert updated.status_code == 201, updated.text
  apps = db.query(models.App).filter(
    models.App.slug.like("shared-service%"),
  ).order_by(models.App.id).all()
  assert [(app.slug, app.service_id) for app in apps] == [
    ("shared-service", "shared-service"),
    ("shared-service-2", "shared-service-2"),
  ]
  assert [app.capability_contract["service"]["id"] for app in apps] == [
    "shared-service", "shared-service-2",
  ]


def test_service_rename_requires_and_routes_one_reviewed_transition_alias(
  client, auth, db, bypass_url_validation,
):
  base = "https://service-rename.test/repo/"
  service_source = (
    b'import json, sys\n'
    b'json.load(sys.stdin)\n'
    b'json.dump({"status": 200, "body": {"ok": True}}, sys.stdout)\n'
  )

  def install(version: str, service: dict):
    manifest = _simple_manifest("social", version=version)
    manifest.update({
      "package_id": "app.example.social",
      "source_files": ["service.py"],
      "service": {**service, "entry": "service.py", "access": "public"},
    })
    responses = {
      base + "mobius.json": (200, json.dumps(manifest).encode()),
      base + "index.jsx": (200, JSX.encode()),
      base + "service.py": (200, service_source),
    }
    with patch(
      "app.install.httpx.AsyncClient",
      side_effect=_fake_async_client(responses),
    ):
      return client.post(
        "/api/apps/install", headers=auth,
        json={"manifest_url": base + "mobius.json"},
      )

  initial = install("1.0.0", {"id": "common"})
  unsafe = install("2.0.0", {"id": "social"})
  transition = install(
    "2.0.0", {"id": "social", "aliases": ["common"]},
  )

  assert initial.status_code == 201, initial.text
  assert unsafe.status_code == 409
  assert "previous identity" in unsafe.text
  assert transition.status_code == 201, transition.text
  accept_app_consent(client, auth, transition.json()["id"])
  assert client.get("/api/app-services/social/status").status_code == 200
  assert client.get("/api/app-services/common/status").status_code == 200
  app = db.query(models.App).filter_by(package_id="app.example.social").one()
  assert app.service_id == "social"
  assert db.get(models.AppServiceAlias, "common").app_id == app.id

  retired = install("3.0.0", {"id": "social"})
  assert retired.status_code == 201, retired.text
  assert client.get("/api/app-services/social/status").status_code == 200
  assert client.get("/api/app-services/common/status").status_code == 404
  assert db.get(models.AppServiceAlias, "common") is None


def test_package_identity_adopts_a_github_owner_transfer_by_repository_id(
  client, auth, bypass_url_validation,
):
  old_base = "https://raw.githubusercontent.com/alice/app-social/main/"
  new_base = "https://raw.githubusercontent.com/acme/app-social/main/"
  first = _simple_manifest("common")
  with patch("app.install._derive_repo_ref", return_value=None):
    installed = _install_simple(client, auth, old_base, first)
  assert installed.status_code == 201, installed.text
  app_id = installed.json()["id"]

  moved = _simple_manifest(
    "social",
    version="2.0.0",
    previous_id="common",
    previous_manifest_url=old_base + "mobius.json",
  )
  moved["package_id"] = "urn:uuid:2e824551-03cd-5166-b52a-8530f0c02c50"
  metadata = json.dumps({
    "id": 12345, "full_name": "acme/app-social",
  }).encode()
  responses = {
    new_base + "mobius.json": (200, json.dumps(moved).encode()),
    new_base + "index.jsx": (200, JSX.encode()),
    "https://api.github.com/repos/acme/app-social": (200, metadata),
    "https://api.github.com/repos/alice/app-social": (200, metadata),
  }
  with patch(
    "app.install.httpx.AsyncClient", side_effect=_fake_async_client(responses),
  ), patch("app.install._derive_repo_ref", return_value=None):
    adopted = client.post(
      "/api/apps/install", headers=auth,
      json={"manifest_url": new_base + "mobius.json"},
    )

  assert adopted.status_code == 201, adopted.text
  assert adopted.json()["mode"] == "update", adopted.json()
  assert adopted.json()["id"] == app_id
  assert adopted.json()["slug"] == "social"
  assert adopted.json()["package_id"] == moved["package_id"]


def _recording_async_client(responses: dict, requested: list[str]):
  factory = _fake_async_client(responses)

  def make(*args, **kwargs):
    client = factory()
    stream = client.stream

    def recording_stream(method, url, **stream_kwargs):
      requested.append(url)
      return stream(method, url, **stream_kwargs)

    client.stream = recording_stream
    return client

  return make


@pytest.mark.parametrize("repo, repository_id", [
  ("mobius-os/app-store", 1253755424),
  ("mobius-os/app-social", 1354986466),
  ("Mobius-OS/App-Store", 1253755424),
])
def test_trusted_catalog_package_identity_needs_no_github_api(
  client, auth, db, bypass_url_validation, repo, repository_id,
):
  """First boot must not spend the anonymous API budget on its own catalog."""
  base = f"https://raw.githubusercontent.com/{repo}/main/"
  manifest = _simple_manifest("store")
  manifest["package_id"] = "urn:uuid:cbcc33c4-6ff4-4bab-abe7-b9d9363ab72b"
  responses = {
    base + "mobius.json": (200, json.dumps(manifest).encode()),
    base + "index.jsx": (200, JSX.encode()),
  }
  requested: list[str] = []
  with patch(
    "app.install.httpx.AsyncClient",
    side_effect=_recording_async_client(responses, requested),
  ), patch("app.install._derive_repo_ref", return_value=None):
    installed = client.post(
      "/api/apps/install", headers=auth,
      json={"manifest_url": base + "mobius.json"},
    )

  assert installed.status_code == 201, installed.text
  assert not [url for url in requested if "api.github.com" in url]
  row = db.get(models.App, installed.json()["id"])
  assert row.source_identity == f"github:{repository_id}"


def test_trusted_catalog_identity_is_read_before_any_request():
  from app.install import _resolve_source_identity

  def refuse(request: httpx.Request) -> httpx.Response:
    raise AssertionError(f"unexpected request to {request.url}")

  async def resolve():
    async with httpx.AsyncClient(transport=httpx.MockTransport(refuse)) as cli:
      return await _resolve_source_identity(
        cli,
        "https://raw.githubusercontent.com/mobius-os/app-store/main/mobius.json",
      )

  assert asyncio.run(resolve()) == (
    "github:1253755424",
    "https://raw.githubusercontent.com/mobius-os/app-store/main/mobius.json",
  )


def test_other_repository_identity_still_asks_github_and_reports_its_limit(
  client, auth, bypass_url_validation,
):
  base = "https://raw.githubusercontent.com/alice/app-notes/main/"
  manifest = _simple_manifest("notes")
  manifest["package_id"] = "urn:uuid:4c1f4a52-9d0b-5a57-9b5e-2a3a0e7f5b11"
  reset = int(time.time()) + 600
  responses = {
    base + "mobius.json": (200, json.dumps(manifest).encode()),
    base + "index.jsx": (200, JSX.encode()),
    "https://api.github.com/repos/alice/app-notes": (
      403, b"rate limited",
      {"x-ratelimit-remaining": "0", "x-ratelimit-reset": str(reset)},
    ),
  }
  requested: list[str] = []
  with patch(
    "app.install.httpx.AsyncClient",
    side_effect=_recording_async_client(responses, requested),
  ), patch("app.install._derive_repo_ref", return_value=None):
    refused = client.post(
      "/api/apps/install", headers=auth,
      json={"manifest_url": base + "mobius.json"},
    )

  assert "https://api.github.com/repos/alice/app-notes" in requested
  assert refused.status_code == 429, refused.text
  assert "GitHub rate-limited" in refused.json()["detail"]
  assert 590 <= int(refused.headers["retry-after"]) <= 600


def test_store_installed_through_the_api_updates_without_handoff(
  client, auth, db, bypass_url_validation,
):
  """Rows that stored the API-resolved id keep matching the table's id."""
  base = "https://raw.githubusercontent.com/mobius-os/app-store/main/"
  manifest = _simple_manifest("store")
  manifest["package_id"] = "urn:uuid:cbcc33c4-6ff4-4bab-abe7-b9d9363ab72b"
  first = {
    base + "mobius.json": (200, json.dumps(manifest).encode()),
    base + "index.jsx": (200, JSX.encode()),
    "https://api.github.com/repos/mobius-os/app-store": (
      200, b'{"id":1253755424,"full_name":"mobius-os/app-store"}',
    ),
  }
  with patch(
    "app.install.httpx.AsyncClient", side_effect=_fake_async_client(first),
  ), patch("app.install._derive_repo_ref", return_value=None), patch.dict(
    "app.install._TRUSTED_CATALOG_REPOSITORY_IDS", clear=True,
  ):
    installed = client.post(
      "/api/apps/install", headers=auth,
      json={"manifest_url": base + "mobius.json"},
    )
  assert installed.status_code == 201, installed.text
  assert db.get(
    models.App, installed.json()["id"],
  ).source_identity == "github:1253755424"

  update = {**manifest, "version": "2.0.0"}
  second = {
    base + "mobius.json": (200, json.dumps(update).encode()),
    base + "index.jsx": (200, JSX.encode()),
  }
  with patch(
    "app.install.httpx.AsyncClient", side_effect=_fake_async_client(second),
  ), patch("app.install._derive_repo_ref", return_value=None):
    updated = client.post(
      "/api/apps/install", headers=auth,
      json={"manifest_url": base + "mobius.json"},
    )

  assert updated.status_code == 201, updated.text
  assert updated.json()["mode"] == "update"
  assert updated.json()["id"] == installed.json()["id"]


def test_package_identity_rejects_a_different_repository_without_old_source_handoff(
  client, auth, bypass_url_validation,
):
  old_base = "https://raw.githubusercontent.com/alice/app-kanban/main/"
  new_base = "https://raw.githubusercontent.com/acme/app-kanban/main/"
  package_id = "urn:uuid:9e136d55-9631-585a-aa75-a745a5dc8f2e"
  old = _simple_manifest("kanban")
  old["package_id"] = package_id
  old_responses = {
    old_base + "mobius.json": (200, json.dumps(old).encode()),
    old_base + "index.jsx": (200, JSX.encode()),
    "https://api.github.com/repos/alice/app-kanban": (
      200, json.dumps({"id": 100, "full_name": "alice/app-kanban"}).encode(),
    ),
  }
  with patch(
    "app.install.httpx.AsyncClient", side_effect=_fake_async_client(old_responses),
  ), patch("app.install._derive_repo_ref", return_value=None):
    installed = client.post(
      "/api/apps/install", headers=auth,
      json={"manifest_url": old_base + "mobius.json"},
    )
  assert installed.status_code == 201, installed.text

  new = _simple_manifest("kanban", version="2.0.0")
  new["package_id"] = package_id
  new_responses = {
    new_base + "mobius.json": (200, json.dumps(new).encode()),
    new_base + "index.jsx": (200, JSX.encode()),
    old_base + "mobius.json": (200, json.dumps(old).encode()),
    "https://api.github.com/repos/acme/app-kanban": (
      200, json.dumps({"id": 200, "full_name": "acme/app-kanban"}).encode(),
    ),
  }
  with patch(
    "app.install.httpx.AsyncClient", side_effect=_fake_async_client(new_responses),
  ), patch("app.install._derive_repo_ref", return_value=None):
    refused = client.post(
      "/api/apps/install", headers=auth,
      json={"manifest_url": new_base + "mobius.json"},
    )

  assert refused.status_code == 409
  assert "trusted handoff" in refused.text


def test_package_identity_accepts_a_different_repository_named_by_old_source(
  client, auth, bypass_url_validation,
):
  old_base = "https://raw.githubusercontent.com/alice/app-kanban/main/"
  new_base = "https://raw.githubusercontent.com/acme/app-kanban/main/"
  package_id = "urn:uuid:9e136d55-9631-585a-aa75-a745a5dc8f2e"
  old = _simple_manifest("kanban")
  old.update({
    "package_id": package_id,
    "moved_to": {"manifest_url": new_base + "mobius.json"},
  })
  old_api = json.dumps({
    "id": 100, "full_name": "alice/app-kanban",
  }).encode()
  new_api = json.dumps({
    "id": 200, "full_name": "acme/app-kanban",
  }).encode()
  first_responses = {
    old_base + "mobius.json": (200, json.dumps(old).encode()),
    old_base + "index.jsx": (200, JSX.encode()),
    "https://api.github.com/repos/alice/app-kanban": (200, old_api),
  }
  with patch(
    "app.install.httpx.AsyncClient",
    side_effect=_fake_async_client(first_responses),
  ), patch("app.install._derive_repo_ref", return_value=None):
    installed = client.post(
      "/api/apps/install", headers=auth,
      json={"manifest_url": old_base + "mobius.json"},
    )
  assert installed.status_code == 201, installed.text
  app_id = installed.json()["id"]

  new = _simple_manifest("kanban", version="2.0.0")
  new["package_id"] = package_id
  moved_responses = {
    new_base + "mobius.json": (200, json.dumps(new).encode()),
    new_base + "index.jsx": (200, JSX.encode()),
    old_base + "mobius.json": (200, json.dumps(old).encode()),
    "https://api.github.com/repos/acme/app-kanban": (200, new_api),
  }
  with patch(
    "app.install.httpx.AsyncClient",
    side_effect=_fake_async_client(moved_responses),
  ), patch("app.install._derive_repo_ref", return_value=None):
    moved = client.post(
      "/api/apps/install", headers=auth,
      json={"manifest_url": new_base + "mobius.json"},
    )

  assert moved.status_code == 201, moved.text
  assert moved.json()["id"] == app_id
  assert moved.json()["package_id"] == package_id
  assert moved.json()["manifest_url"].startswith(new_base.rstrip("/"))


def test_package_identity_handoff_accepts_old_source_whose_id_changed(
  client, auth, bypass_url_validation,
):
  """The old source may rename its manifest id under the same package_id."""
  old_base = "https://raw.githubusercontent.com/alice/app-kanban/main/"
  new_base = "https://raw.githubusercontent.com/acme/app-kanban/main/"
  package_id = "urn:uuid:9e136d55-9631-585a-aa75-a745a5dc8f2e"
  old = _simple_manifest("kanban")
  old["package_id"] = package_id
  old_api = json.dumps({"id": 100, "full_name": "alice/app-kanban"}).encode()
  new_api = json.dumps({"id": 200, "full_name": "acme/app-kanban"}).encode()
  first_responses = {
    old_base + "mobius.json": (200, json.dumps(old).encode()),
    old_base + "index.jsx": (200, JSX.encode()),
    "https://api.github.com/repos/alice/app-kanban": (200, old_api),
  }
  with patch(
    "app.install.httpx.AsyncClient",
    side_effect=_fake_async_client(first_responses),
  ), patch("app.install._derive_repo_ref", return_value=None):
    installed = client.post(
      "/api/apps/install", headers=auth,
      json={"manifest_url": old_base + "mobius.json"},
    )
  assert installed.status_code == 201, installed.text
  app_id = installed.json()["id"]

  renamed_old = _simple_manifest("kanban-board")
  renamed_old.update({
    "package_id": package_id,
    "moved_to": {"manifest_url": new_base + "mobius.json"},
  })
  new = _simple_manifest("kanban-board", version="2.0.0")
  new["package_id"] = package_id
  moved_responses = {
    new_base + "mobius.json": (200, json.dumps(new).encode()),
    new_base + "index.jsx": (200, JSX.encode()),
    old_base + "mobius.json": (200, json.dumps(renamed_old).encode()),
    "https://api.github.com/repos/acme/app-kanban": (200, new_api),
  }
  with patch(
    "app.install.httpx.AsyncClient",
    side_effect=_fake_async_client(moved_responses),
  ), patch("app.install._derive_repo_ref", return_value=None):
    moved = client.post(
      "/api/apps/install", headers=auth,
      json={"manifest_url": new_base + "mobius.json"},
    )

  assert moved.status_code == 201, moved.text
  assert moved.json()["id"] == app_id
  assert moved.json()["package_id"] == package_id


# Git accepts a remote with or without `.git`; either names the predecessor.
@pytest.mark.parametrize("old_origin", [
  "https://github.com/acme/app-old.git", "https://github.com/acme/app-old",
])
def test_rename_adopts_predecessor_across_same_owner_repository_move(
  client, auth, bypass_url_validation, old_origin,
):
  """A package and repository rename preserves the row, storage, and data."""
  old_base = "https://raw.githubusercontent.com/acme/app-old/main/"
  new_base = "https://raw.githubusercontent.com/acme/app-new/main/"

  # Keep the fixture hermetic: repository identity is exercised, while source
  # materialization uses the installer's synthetic Git path.
  with patch("app.install._derive_repo_ref", return_value=None):
    first = _install_simple(client, auth, old_base, _simple_manifest("old"))
    assert first.status_code == 201, first.text
    app_id = first.json()["id"]
    old_source = Path(get_settings().data_dir) / "apps" / "old"
    subprocess.run(
      ["git", "remote", "add", "origin", old_origin],
      cwd=old_source,
      check=True,
    )
    storage_file = (
      Path(get_settings().data_dir) / "apps" / str(app_id) / "data.json"
    )
    storage_file.parent.mkdir(parents=True, exist_ok=True)
    storage_file.write_text('{"kept": true}')

    renamed = _install_simple(
      client,
      auth,
      new_base,
      _simple_manifest(
        "new",
        version="2.0.0",
        previous_id="old",
        previous_manifest_url=old_base + "mobius.json",
      ),
    )

  assert renamed.status_code == 201, renamed.text
  assert renamed.json()["mode"] == "update"
  assert renamed.json()["id"] == app_id
  assert renamed.json()["slug"] == "new"
  assert storage_file.read_text() == '{"kept": true}'
  new_source = Path(get_settings().data_dir) / "apps" / "new"
  assert not old_source.exists()
  assert subprocess.check_output(
    ["git", "remote", "get-url", "origin"], cwd=new_source, text=True,
  ).strip() == "https://github.com/acme/app-new.git"


def test_repository_move_cannot_adopt_package_from_another_owner(
  client, auth, bypass_url_validation,
):
  old_base = "https://raw.githubusercontent.com/alice/app-old/main/"
  new_base = "https://raw.githubusercontent.com/bob/app-new/main/"
  with patch("app.install._derive_repo_ref", return_value=None):
    first = _install_simple(client, auth, old_base, _simple_manifest("old"))
    assert first.status_code == 201, first.text
    refused = _install_simple(
      client,
      auth,
      new_base,
      _simple_manifest(
        "new",
        previous_id="old",
        previous_manifest_url=old_base + "mobius.json",
      ),
    )

  assert refused.status_code == 400, refused.text
  assert "owned by the same account" in refused.text


def test_rename_adopts_predecessor_row_and_moves_source_dir(
  client, auth, bypass_url_validation,
):
  """(a) install id=gym, then install id=workout + previous_id=gym from the
  SAME base. The second install ADOPTS the gym row: same numeric id (no new
  row), final slug == 'workout', source_dir moved to .../apps/workout, the old
  gym dir is gone, and the id-keyed storage tree is preserved across the move."""
  base = "https://rename.test/repo/"
  data_dir = Path(get_settings().data_dir)

  r1 = _install_simple(client, auth, base, _simple_manifest("gym"))
  assert r1.status_code == 201, r1.text
  gym_id = r1.json()["id"]
  assert r1.json()["slug"] == "gym"

  # App data lives under the id-keyed storage tree; seed a file to prove it
  # survives the rename (the move never touches /data/apps/<id>).
  storage_file = data_dir / "apps" / str(gym_id) / "log.json"
  storage_file.parent.mkdir(parents=True, exist_ok=True)
  storage_file.write_text('{"workouts": 3}')
  assert (data_dir / "apps" / "gym" / "index.jsx").exists()

  r2 = _install_simple(
    client, auth, base,
    _simple_manifest("workout", version="2.0.0", previous_id="gym"),
  )
  assert r2.status_code == 201, r2.text
  payload = r2.json()
  assert payload["mode"] == "update"
  assert payload["id"] == gym_id          # SAME row — no duplicate
  assert payload["slug"] == "workout"
  assert payload["version"] == "2.0.0"

  # Only one app row total.
  listed = client.get("/api/apps/", headers=auth).json()
  assert len([a for a in listed if a["id"] == gym_id]) == 1
  assert len(listed) == 1

  # Source dir moved; old gym dir gone.
  assert (data_dir / "apps" / "workout" / "index.jsx").exists()
  assert not (data_dir / "apps" / "gym").exists()
  # Storage (id-keyed) preserved untouched.
  assert storage_file.read_text() == '{"workouts": 3}'

  # The identity is re-stamped: re-installing id=workout now hits the canonical
  # match (update), not adoption, and still doesn't duplicate.
  r3 = _install_simple(
    client, auth, base, _simple_manifest("workout", version="3.0.0"),
  )
  assert r3.status_code == 201, r3.text
  assert r3.json()["mode"] == "update"
  assert r3.json()["id"] == gym_id


@pytest.mark.parametrize("renamed_package_id, message", [
  (None, "This installed app requires its permanent package identity."),
  (
    "urn:uuid:9b1e7a52-0c3d-5f4e-8a6b-7c2d1e0f3a94",
    "Permanent package identity changed.",
  ),
])
def test_rename_never_replaces_the_predecessor_package_identity(
  client, auth, bypass_url_validation, renamed_package_id, message,
):
  """A previous_id rename is held to the same package rule as any update."""
  base = "https://rename.test/packaged/"
  original = _simple_manifest("gym")
  original["package_id"] = "urn:uuid:5d2c8f61-4b7a-5e93-9c1d-2f6a8b3e7d05"
  first = _install_simple(client, auth, base, original)
  assert first.status_code == 201, first.text

  renamed = _simple_manifest("workout", version="2.0.0", previous_id="gym")
  if renamed_package_id is not None:
    renamed["package_id"] = renamed_package_id
  refused = _install_simple(client, auth, base, renamed)

  assert refused.status_code == 409, refused.text
  assert refused.json()["detail"] == message
  listed = client.get("/api/apps/", headers=auth).json()
  assert [(a["slug"], a["package_id"]) for a in listed] == [
    ("gym", original["package_id"]),
  ]


def test_catalog_rename_adopts_trusted_checkout_with_unrelated_git_history(
  client, auth, bypass_url_validation,
):
  """A proven catalog rename must preserve a legacy independently-rooted app.

  Older local apps can have the canonical public origin while their ``main``
  and installer-owned ``upstream`` branches were recreated independently.
  The explicit previous-id adoption remains safe: Git combines compatible
  trees, while actual differences still use the normal conflict outcome.
  """
  base = "https://raw.githubusercontent.com/mobius-os/app-social/main/"
  old_manifest = _simple_manifest("common")
  old_manifest.update({
    "source_files": ["service.py"],
    "service": {"entry": "service.py", "access": "public"},
  })
  new_manifest = _simple_manifest(
    "social", version="2.0.0", previous_id="common",
  )
  new_manifest.update({
    "package_id": "urn:uuid:33fae9ec-b2fb-4351-8a4e-85bcc362b546",
    "source_files": ["service.py"],
    "service": {
      "id": "social", "entry": "service.py", "access": "public",
      "aliases": ["common"],
    },
  })
  new_index = JSX.replace("Hello", "Social")
  service_source = b'import json, sys\njson.dump({"status": 200}, sys.stdout)\n'
  responses = {
    base + "mobius.json": (200, json.dumps(old_manifest).encode()),
    base + "index.jsx": (200, JSX.encode()),
    base + "service.py": (200, service_source),
  }
  with patch(
    "app.install._derive_repo_ref", return_value=None,
  ), patch(
    "app.install.httpx.AsyncClient",
    side_effect=_fake_async_client(responses),
  ):
    installed = client.post(
      "/api/apps/install", headers=auth,
      json={"manifest_url": base + "mobius.json"},
    )
  assert installed.status_code == 201, installed.text
  app_id = installed.json()["id"]

  src = Path(get_settings().data_dir) / "apps" / "common"
  app_git._run(
    src, "remote", "add", "origin",
    "https://github.com/mobius-os/app-social.git",
  )
  (src / "index.jsx").write_text(new_index)
  app_git._run(src, "add", "--", "index.jsx")
  tree = app_git._run(src, "write-tree").stdout.strip()
  unrelated_main = app_git._run(
    src, "commit-tree", tree, "-m", "independent accepted source",
  ).stdout.strip()
  app_git._run(src, "update-ref", "refs/heads/main", unrelated_main)
  app_git._run(src, "reset", "--hard", unrelated_main)

  from app.database import SessionLocal
  from app.models import App
  db = SessionLocal()
  try:
    row = db.query(App).filter(App.id == app_id).one()
    row.manifest_url = None
    row.upstream_commit = None
    db.commit()
  finally:
    db.close()

  storage = Path(get_settings().data_dir) / "apps" / str(app_id) / "kept.json"
  storage.parent.mkdir(parents=True, exist_ok=True)
  storage.write_text('{"kept": true}')
  updated_responses = {
    base + "mobius.json": (200, json.dumps(new_manifest).encode()),
    base + "index.jsx": (200, new_index.encode()),
    base + "service.py": (200, service_source),
    "https://api.github.com/repos/mobius-os/app-social": (
      200,
      json.dumps({
        "id": 12345, "full_name": "mobius-os/app-social",
      }).encode(),
    ),
  }
  with patch(
    "app.install._derive_repo_ref", return_value=None,
  ), patch(
    "app.install.httpx.AsyncClient",
    side_effect=_fake_async_client(updated_responses),
  ):
    updated = client.post(
      "/api/apps/install", headers=auth,
      json={"manifest_url": base + "mobius.json"},
    )

  assert updated.status_code == 201, updated.text
  assert updated.json()["mode"] == "update"
  assert updated.json()["id"] == app_id
  assert updated.json()["slug"] == "social"
  assert updated.json()["service_id"] == "social"
  assert not src.exists()
  assert (
    Path(get_settings().data_dir) / "apps" / "social" / "index.jsx"
  ).read_text() == new_index
  assert storage.read_text() == '{"kept": true}'
  accept_app_consent(client, auth, app_id)
  assert client.get("/api/app-services/social/status").status_code == 200
  assert client.get("/api/app-services/common/status").status_code == 200


def test_rename_restamps_identity_when_source_is_already_at_target(
  client, auth, db, bypass_url_validation,
):
  """A partially completed rename converges instead of staying on its alias."""
  from app import models

  base = "https://rename-resume.test/repo/"
  data_dir = Path(get_settings().data_dir)

  first = _install_simple(client, auth, base, _simple_manifest("gym"))
  assert first.status_code == 201, first.text
  app_id = first.json()["id"]

  old_source = data_dir / "apps" / "gym"
  target_source = data_dir / "apps" / "workout"
  os.rename(old_source, target_source)
  row = db.query(models.App).filter_by(id=app_id).one()
  row.slug = "workout"
  row.source_dir = str(target_source)
  db.commit()

  resumed = _install_simple(
    client, auth, base,
    _simple_manifest("workout", version="2.0.0", previous_id="gym"),
  )

  assert resumed.status_code == 201, resumed.text
  assert resumed.json()["id"] == app_id
  row = db.query(models.App).populate_existing().filter_by(id=app_id).one()
  assert row.slug == "workout"
  assert row.source_dir == str(target_source)
  assert row.manifest_url == base.rstrip("/") + "#manifest-id=workout"
  assert not old_source.exists()

  canonical = _install_simple(
    client, auth, base, _simple_manifest("workout", version="3.0.0"),
  )
  assert canonical.status_code == 201, canonical.text
  assert canonical.json()["id"] == app_id


def test_previous_id_matching_nothing_is_a_fresh_install(
  client, auth, bypass_url_validation,
):
  """(c) a previous_id that matches no installed app falls through to a
  normal fresh install (new row, mode='install')."""
  base = "https://no-pred.test/repo/"
  r = _install_simple(
    client, auth, base,
    _simple_manifest("brandnew", previous_id="never-existed"),
  )
  assert r.status_code == 201, r.text
  payload = r.json()
  assert payload["mode"] == "install"
  assert payload["slug"] == "brandnew"
  assert len(client.get("/api/apps/", headers=auth).json()) == 1


def test_previous_id_ignored_when_canonical_match_exists(
  client, auth, bypass_url_validation,
):
  """(d) when a workout row already exists (manifest_url match), previous_id is
  ignored: it's a normal update of workout and the gym row is left untouched."""
  base = "https://both.test/repo/"
  data_dir = Path(get_settings().data_dir)

  # Pre-existing gym app from a DIFFERENT base (so its canonical url differs).
  gym_base = "https://both-gym.test/repo/"
  rg = _install_simple(client, auth, gym_base, _simple_manifest("gym"))
  assert rg.status_code == 201, rg.text
  gym_id = rg.json()["id"]

  # First install of workout (fresh) from `base`.
  rw1 = _install_simple(
    client, auth, base,
    _simple_manifest("workout", previous_id="gym"),
  )
  assert rw1.status_code == 201, rw1.text
  assert rw1.json()["mode"] == "install"
  workout_id = rw1.json()["id"]
  assert workout_id != gym_id

  # Second install of workout (canonical match exists) — previous_id is
  # ignored, gym is NOT adopted/moved.
  rw2 = _install_simple(
    client, auth, base,
    _simple_manifest("workout", version="2.0.0", previous_id="gym"),
  )
  assert rw2.status_code == 201, rw2.text
  assert rw2.json()["mode"] == "update"
  assert rw2.json()["id"] == workout_id

  # gym row untouched: still present, still at its own slug + source dir.
  listed = client.get("/api/apps/", headers=auth).json()
  gym_row = next(a for a in listed if a["id"] == gym_id)
  assert gym_row["slug"] == "gym"
  assert (data_dir / "apps" / "gym" / "index.jsx").exists()
  assert len(listed) == 2


def test_rename_keeps_old_slug_when_target_taken(
  client, auth, bypass_url_validation,
):
  """(e) rename when the target slug is already claimed by ANOTHER app: keep the
  old slug, emit the 'could not rename' warning, and still adopt the same row
  (no duplicate)."""
  base = "https://rename-taken.test/repo/"
  data_dir = Path(get_settings().data_dir)

  # The predecessor we'll try to rename.
  r1 = _install_simple(client, auth, base, _simple_manifest("gym"))
  assert r1.status_code == 201, r1.text
  gym_id = r1.json()["id"]

  # Another app already occupies the target slug 'workout' (different base).
  other_base = "https://rename-other.test/repo/"
  r_other = _install_simple(
    client, auth, other_base, _simple_manifest("workout"),
  )
  assert r_other.status_code == 201, r_other.text
  other_id = r_other.json()["id"]
  assert other_id != gym_id

  # Rename gym -> workout. The target dir is taken, so the move is skipped.
  r2 = _install_simple(
    client, auth, base,
    _simple_manifest("workout", version="2.0.0", previous_id="gym"),
  )
  assert r2.status_code == 201, r2.text
  payload = r2.json()
  assert payload["mode"] == "update"
  assert payload["id"] == gym_id          # adopted the same row
  assert payload["slug"] == "gym"          # slug NOT changed
  assert any(
    "could not rename slug gym->workout" in w for w in payload["warnings"]
  )

  # Both apps still exist; neither was duplicated, the other app is intact.
  listed = client.get("/api/apps/", headers=auth).json()
  assert len(listed) == 2
  assert (data_dir / "apps" / "gym" / "index.jsx").exists()
  assert (data_dir / "apps" / "workout" / "index.jsx").exists()


# --- Multi-file mini-apps: index.jsx + sibling modules ---------------
#
# A multi-file app's `index.jsx` imports sibling modules (`cards.js`, …)
# declared in the manifest's `source_files`. Install must fetch them,
# write them next to the entry, and compile with Rolldown bundling the
# import graph. An update merges the whole tree so locally edited siblings
# survive. The JSX below imports a sibling so the compiled bundle proves
# Rolldown resolved + inlined it; the sibling spacing mirrors JSX_MULTI so
# git's line-based 3-way merge can interleave disjoint edits cleanly.

JSX_IMPORTS_CARDS = (
  "import { CARD_LABEL } from './cards.js'\n"
  "export default function App() {\n"
  "  return <div>{CARD_LABEL}</div>\n"
  "}\n"
)

CARDS_V1 = (
  "export const CARD_LABEL = 'CARDS_ORIGINAL'\n"
  "export const PAD_A = 1\n"
  "export const PAD_B = 2\n"
  "export const PAD_C = 3\n"
  "export const PAD_D = 4\n"
  "export const PAD_E = 5\n"
  "export const FOOTER = 'FOOTER_ORIGINAL'\n"
)

MANIFEST_MULTI = {
  "id": "multi-app",
  "name": "Multi App",
  "version": "1.0.0",
  "description": "Multi-file app",
  "entry": "index.jsx",
  "source_files": ["cards.js"],
  "permissions": {"cross_app_access": "none", "share_with_apps": "none"},
}


def _install_multi(client, auth, base, manifest, jsx, cards):
  responses = {
    base + "mobius.json": (200, json.dumps(manifest).encode()),
    base + "index.jsx": (200, jsx.encode()),
    base + "cards.js": (200, cards.encode()),
  }
  with patch(
    "app.install.httpx.AsyncClient",
    side_effect=_fake_async_client(responses),
  ):
    return client.post("/api/apps/install", headers=auth, json={
      "manifest_url": base + "mobius.json",
    })


CLONE_INDEX_V1 = (
  "import { CARD_LABEL, FOOTER } from './cards.js'\n"
  "export default function App() {\n"
  "  const title = 'TITLE_V1'\n"
  "  return <div>{title}{CARD_LABEL}{FOOTER}</div>\n"
  "}\n"
)

CLONE_CARDS_V1 = (
  "export const CARD_LABEL = 'CARD_V1'\n"
  "export const FOOTER = 'FOOTER_V1'\n"
)


def _fixture_commit(repo: Path, msg: str) -> str:
  subprocess.run(
    [
      "git",
      "-c", "user.name=Test",
      "-c", "user.email=test@example.invalid",
      "-C", str(repo),
      "add", ".",
    ],
    check=True,
    env=app_git._git_env(repo),
  )
  subprocess.run(
    [
      "git",
      "-c", "user.name=Test",
      "-c", "user.email=test@example.invalid",
      "-C", str(repo),
      "commit", "-q", "-m", msg,
    ],
    check=True,
    env=app_git._git_env(repo),
  )
  return subprocess.run(
    ["git", "-C", str(repo), "rev-parse", "HEAD"],
    capture_output=True, text=True, check=True, env=app_git._git_env(repo),
  ).stdout.strip()


@contextmanager
def _serve_github_from(bare: Path, github_url: str):
  """Let Git transfer a catalog's GitHub URL from a local bare repository."""
  with patch.dict(os.environ, {
    "GIT_CONFIG_COUNT": "1",
    "GIT_CONFIG_KEY_0": f"url.{bare.as_uri()}.insteadOf",
    "GIT_CONFIG_VALUE_0": github_url,
  }):
    yield


def _make_clone_fixture(tmp_path, index: str, cards: str, manifest=None):
  work = tmp_path / "catalog-work"
  bare = tmp_path / "catalog.git"
  subprocess.run(["git", "init", "-q", "-b", "main", str(work)], check=True)
  (work / "index.jsx").write_text(index, encoding="utf-8")
  (work / "cards.js").write_text(cards, encoding="utf-8")
  if manifest is not None:
    (work / "mobius.json").write_text(json.dumps(manifest), encoding="utf-8")
  head = _fixture_commit(work, "v1")
  subprocess.run(
    ["git", "clone", "-q", "--bare", str(work), str(bare)],
    check=True,
    env=app_git._git_env(work),
  )
  return work, bare, head


def _push_clone_fixture(
  work: Path, bare: Path, index: str, cards: str, manifest=None,
) -> str:
  (work / "index.jsx").write_text(index, encoding="utf-8")
  (work / "cards.js").write_text(cards, encoding="utf-8")
  if manifest is not None:
    (work / "mobius.json").write_text(json.dumps(manifest), encoding="utf-8")
  head = _fixture_commit(work, "update")
  subprocess.run(
    ["git", "-C", str(work), "push", "-q", str(bare), "main"],
    check=True,
    env=app_git._git_env(work),
  )
  return head


def _install_clone_fixture(
  client, auth, base, manifest, index, cards, bare, *,
  include_source_file=False, files=None,
):
  responses = {
    base + "mobius.json": (200, json.dumps(manifest).encode()),
    base + "index.jsx": (200, index.encode()),
  }
  if include_source_file:
    responses[base + "cards.js"] = (200, cards.encode())
  responses.update({
    base + rel: (200, text.encode()) for rel, text in (files or {}).items()
  })
  with patch(
    "app.install._derive_repo_ref", return_value=(bare.as_uri(), "main"),
  ), patch(
    "app.install.httpx.AsyncClient",
    side_effect=_fake_async_client(responses),
  ):
    return client.post("/api/apps/install", headers=auth, json={
      "manifest_url": base + "mobius.json",
    })


def test_clone_update_fast_forward_uses_full_origin_tree(
  client, auth, tmp_path, bypass_url_validation,
):
  """A cloned no-local-edit update reads the full fetched git tree.

  The manifest intentionally does NOT declare cards.js. The HTTP update fetch
  therefore only has index.jsx; cards.js can update only if the clone fetch path
  replaces source_tree with read_ref_tree("upstream").
  """
  base = "https://raw.githubusercontent.com/acme/clone-ff/main/"
  manifest = {
    "id": "clone-ff",
    "name": "Clone FF",
    "version": "1.0.0",
    "description": "Clone fast-forward",
    "entry": "index.jsx",
    "permissions": {"cross_app_access": "none", "share_with_apps": "none"},
  }
  work, bare, _ = _make_clone_fixture(
    tmp_path, CLONE_INDEX_V1, CLONE_CARDS_V1, manifest,
  )
  r1 = _install_clone_fixture(
    client, auth, base, manifest, CLONE_INDEX_V1, CLONE_CARDS_V1, bare,
  )
  assert r1.status_code == 201, r1.text

  index_v2 = CLONE_INDEX_V1.replace("TITLE_V1", "TITLE_V2")
  cards_v2 = CLONE_CARDS_V1.replace("CARD_V1", "CARD_V2")
  new_head = _push_clone_fixture(
    work, bare, index_v2, cards_v2, {**manifest, "version": "2.0.0"},
  )
  r2 = _install_clone_fixture(
    client, auth, base, {**manifest, "version": "2.0.0"},
    index_v2, CLONE_CARDS_V1, bare,
  )

  assert r2.status_code == 201, r2.text
  assert r2.json()["mode"] == "update"
  assert r2.json()["divergence"] == "fast_forward"
  src = Path(get_settings().data_dir) / "apps" / "clone-ff"
  assert (src / "index.jsx").read_text() == index_v2
  assert (src / "cards.js").read_text() == cards_v2
  assert app_git.head_sha(src, app_git.UPSTREAM_BRANCH) == new_head
  assert app_git.head_sha(src, app_git.FETCHED_REF) == new_head
  origin_head = app_git._run(src, "rev-parse", "origin/main").stdout.strip()
  assert origin_head == new_head
  assert app_git.local_diverged_from(src, new_head) is False


def test_clone_update_diverged_clean_merge_carries_local_and_origin(
  client, auth, tmp_path, bypass_url_validation,
):
  """A cloned diverged update cleanly merges local edits with origin changes."""
  base = "https://raw.githubusercontent.com/acme/clone-clean/main/"
  manifest = {
    "id": "clone-clean",
    "name": "Clone Clean",
    "version": "1.0.0",
    "description": "Clone clean merge",
    "entry": "index.jsx",
    "permissions": {"cross_app_access": "none", "share_with_apps": "none"},
  }
  work, bare, _ = _make_clone_fixture(
    tmp_path, CLONE_INDEX_V1, CLONE_CARDS_V1, manifest,
  )
  r1 = _install_clone_fixture(
    client, auth, base, manifest, CLONE_INDEX_V1, CLONE_CARDS_V1, bare,
  )
  assert r1.status_code == 201, r1.text
  src = Path(get_settings().data_dir) / "apps" / "clone-clean"
  (src / "index.jsx").write_text(
    CLONE_INDEX_V1.replace("TITLE_V1", "TITLE_LOCAL"),
    encoding="utf-8",
  )

  cards_v2 = CLONE_CARDS_V1.replace("FOOTER_V1", "FOOTER_V2")
  _push_clone_fixture(
    work, bare, CLONE_INDEX_V1, cards_v2, {**manifest, "version": "2.0.0"},
  )
  r2 = _install_clone_fixture(
    client, auth, base, {**manifest, "version": "2.0.0"},
    CLONE_INDEX_V1, CLONE_CARDS_V1, bare,
  )

  assert r2.status_code == 201, r2.text
  assert r2.json()["mode"] == "update"
  assert r2.json()["divergence"] == "clean_merge"
  assert "TITLE_LOCAL" in (src / "index.jsx").read_text()
  assert (src / "cards.js").read_text() == cards_v2
  assert "<<<<<<<" not in (src / "index.jsx").read_text()


def test_clone_update_conflict_keeps_served_old_source(
  client, auth, tmp_path, bypass_url_validation,
):
  """A cloned same-line local/origin edit returns conflict and leaves the DB
  source on the previously served version."""
  base = "https://raw.githubusercontent.com/acme/clone-conflict/main/"
  manifest = {
    "id": "clone-conflict",
    "name": "Clone Conflict",
    "version": "1.0.0",
    "description": "Clone conflict",
    "entry": "index.jsx",
    "permissions": {"cross_app_access": "none", "share_with_apps": "none"},
  }
  work, bare, _ = _make_clone_fixture(
    tmp_path, CLONE_INDEX_V1, CLONE_CARDS_V1, manifest,
  )
  r1 = _install_clone_fixture(
    client, auth, base, manifest, CLONE_INDEX_V1, CLONE_CARDS_V1, bare,
  )
  assert r1.status_code == 201, r1.text
  src = Path(get_settings().data_dir) / "apps" / "clone-conflict"
  local_index = CLONE_INDEX_V1.replace("TITLE_V1", "TITLE_LOCAL")
  (src / "index.jsx").write_text(local_index, encoding="utf-8")

  upstream_index = CLONE_INDEX_V1.replace("TITLE_V1", "TITLE_UPSTREAM")
  _push_clone_fixture(
    work, bare, upstream_index, CLONE_CARDS_V1, {**manifest, "version": "2.0.0"},
  )
  r2 = _install_clone_fixture(
    client, auth, base, {**manifest, "version": "2.0.0"},
    upstream_index, CLONE_CARDS_V1, bare,
  )

  assert r2.status_code == 201, r2.text
  assert r2.json()["mode"] == "conflict"
  assert "index.jsx" in r2.json()["conflict_paths"]
  worktree_source = (src / "index.jsx").read_text()
  assert worktree_source == local_index
  assert "<<<<<<<" not in worktree_source and ">>>>>>>" not in worktree_source
  assert not (src / ".git" / "MERGE_HEAD").exists()
  from app.database import SessionLocal
  from app.models import App
  db = SessionLocal()
  try:
    app = db.query(App).filter(App.slug == "clone-conflict").first()
    assert app.jsx_source == CLONE_INDEX_V1
    assert app.version == "1.0.0"
  finally:
    db.close()


def test_clone_update_fetch_failure_preserves_installed_git_revision(
  client, auth, tmp_path, bypass_url_validation,
):
  """A failed origin fetch never creates a parallel synthetic update."""
  base = "https://raw.githubusercontent.com/acme/clone-fallback/main/"
  manifest = {
    "id": "clone-fallback",
    "name": "Clone Fallback",
    "version": "1.0.0",
    "description": "Clone fallback",
    "entry": "index.jsx",
    "source_files": ["cards.js"],
    "permissions": {"cross_app_access": "none", "share_with_apps": "none"},
  }
  work, bare, _ = _make_clone_fixture(
    tmp_path, CLONE_INDEX_V1, CLONE_CARDS_V1, manifest,
  )
  r1 = _install_clone_fixture(
    client, auth, base, manifest, CLONE_INDEX_V1, CLONE_CARDS_V1, bare,
    include_source_file=True,
  )
  assert r1.status_code == 201, r1.text

  index_v2 = CLONE_INDEX_V1.replace("TITLE_V1", "TITLE_HTTP_V2")
  cards_v2 = CLONE_CARDS_V1.replace("CARD_V1", "CARD_HTTP_V2")
  _push_clone_fixture(
    work, bare, index_v2, cards_v2, {**manifest, "version": "2.0.0"},
  )
  with patch("app.app_git.import_staged", side_effect=RuntimeError("offline")):
    r2 = _install_clone_fixture(
      client, auth, base, {**manifest, "version": "2.0.0"},
      index_v2, cards_v2, bare, include_source_file=True,
    )

  assert r2.status_code == 409, r2.text
  assert r2.json()["detail"]["code"] == "git_update_unavailable"
  src = Path(get_settings().data_dir) / "apps" / "clone-fallback"
  assert (src / "index.jsx").read_text() == CLONE_INDEX_V1
  assert (src / "cards.js").read_text() == CLONE_CARDS_V1


@pytest.mark.parametrize("drift_kind", ["source", "permissions"])
def test_real_git_review_drift_does_not_advance_installed_upstream(
  client, auth, db, tmp_path, bypass_url_validation, drift_kind,
):
  """The Git package an update adopts must match every byte the owner reviewed."""
  from app import install

  base = f"https://raw.githubusercontent.com/acme/review-drift-{drift_kind}/main/"
  manifest_v1 = {
    "id": f"review-drift-{drift_kind}",
    "name": "Review Drift",
    "version": "1.0.0",
    "description": "Git review drift",
    "entry": "index.jsx",
    "permissions": {"manage_apps": False},
  }
  work = tmp_path / f"drift-{drift_kind}-work"
  bare = tmp_path / f"drift-{drift_kind}.git"
  subprocess.run(["git", "init", "-q", "-b", "main", str(work)], check=True)
  (work / "mobius.json").write_text(json.dumps(manifest_v1), encoding="utf-8")
  (work / "index.jsx").write_text(JSX_MULTI, encoding="utf-8")
  first = _fixture_commit(work, "v1")
  subprocess.run(["git", "clone", "-q", "--bare", str(work), str(bare)], check=True)

  def responses(manifest, source):
    return {
      base + "mobius.json": (200, json.dumps(manifest).encode()),
      base + "index.jsx": (200, source.encode()),
    }

  with patch(
    "app.install._derive_repo_ref", return_value=(bare.as_uri(), "main"),
  ), patch(
    "app.install.httpx.AsyncClient",
    side_effect=_fake_async_client(responses(manifest_v1, JSX_MULTI)),
  ):
    installed = client.post("/api/apps/install", headers=auth, json={
      "manifest_url": base + "mobius.json",
    })
  assert installed.status_code == 201, installed.text

  source_dir = Path(get_settings().data_dir) / "apps" / manifest_v1["id"]
  local = JSX_MULTI.replace("ORIGINAL TITLE", "TITLE_LOCAL")
  (source_dir / "index.jsx").write_text(local, encoding="utf-8")
  reviewed_manifest = {
    **manifest_v1,
    "version": "2.0.0",
    "permissions": {"manage_apps": True},
  }
  git_manifest = (
    reviewed_manifest if drift_kind == "source" else {
      **reviewed_manifest,
      "permissions": {"manage_apps": False},
    }
  )
  git_source = (
    JSX_MULTI.replace("ORIGINAL TITLE", "TITLE_GIT_DRIFT")
    if drift_kind == "source" else JSX_MULTI
  )
  (work / "mobius.json").write_text(json.dumps(git_manifest), encoding="utf-8")
  (work / "index.jsx").write_text(git_source, encoding="utf-8")
  _fixture_commit(work, "drift")
  subprocess.run(
    ["git", "-C", str(work), "push", "-q", str(bare), "main"],
    check=True, env=app_git._git_env(work),
  )
  reviewed_digest = install.package_content_digest(
    manifest=reviewed_manifest,
    entry_bytes=JSX_MULTI.encode(),
    bundled_job=None,
    source_files={},
    icon_processed=None,
    static_assets={},
    seeds={},
  )
  with patch(
    "app.install._derive_repo_ref", return_value=(bare.as_uri(), "main"),
  ), patch(
    "app.install.httpx.AsyncClient",
    side_effect=_fake_async_client(responses(reviewed_manifest, JSX_MULTI)),
  ):
    rejected = client.post("/api/apps/install", headers=auth, json={
      "manifest_url": base + "mobius.json",
      "reviewed_source_digest": reviewed_digest,
    })

  assert rejected.status_code == 409, rejected.text
  assert rejected.json()["detail"]["code"] == "update_changed"
  assert app_git.head_sha(source_dir, "upstream") == first
  assert (source_dir / "index.jsx").read_text() == local
  row = db.query(models.App).populate_existing().filter_by(
    id=installed.json()["id"],
  ).one()
  assert row.version == "1.0.0"


def test_untrusted_synthetic_origin_fails_without_rewriting_history(
  client, auth, tmp_path, bypass_url_validation,
):
  """An older synthetic-history app may have picked up an origin remote later.

  If a failed cloned-update attempt moved its installer-owned upstream ref onto
  unrelated origin history, the next update restores the DB-recorded baseline
  and stops. It must not manufacture another synthetic upstream from downloaded
  files now that the app declares a Git origin.
  """
  base = "https://synthetic-origin.test/repo/"
  manifest = {
    "id": "synthetic-origin",
    "name": "Synthetic Origin",
    "version": "1.0.0",
    "description": "Synthetic app with stray origin",
    "entry": "index.jsx",
    "source_files": ["cards.js"],
    "permissions": {"cross_app_access": "none", "share_with_apps": "none"},
  }
  index_v1 = "import './cards.js'\nexport default () => <div>HTTP_V1</div>\n"
  cards_v1 = "export const card = 'HTTP_CARD_V1'\n"
  responses_v1 = {
    base + "mobius.json": (200, json.dumps(manifest).encode()),
    base + "index.jsx": (200, index_v1.encode()),
    base + "cards.js": (200, cards_v1.encode()),
  }
  with patch(
    "app.install.httpx.AsyncClient",
    side_effect=_fake_async_client(responses_v1),
  ):
    r1 = client.post("/api/apps/install", headers=auth, json={
      "manifest_url": base + "mobius.json",
    })
  assert r1.status_code == 201, r1.text

  src = Path(get_settings().data_dir) / "apps" / "synthetic-origin"
  from app.database import SessionLocal
  from app.models import App
  db = SessionLocal()
  try:
    app = db.query(App).filter(App.slug == "synthetic-origin").first()
    db_upstream = app.upstream_commit
  finally:
    db.close()
  assert db_upstream == app_git.head_sha(src, app_git.UPSTREAM_BRANCH)

  # Add a real origin that is unrelated to the synthetic install history, then
  # simulate the exact failed-attempt residue: upstream was moved to origin/main
  # while the DB row still points at the synthetic commit.
  work, bare, real_head = _make_clone_fixture(
    tmp_path,
    "import './cards.js'\nexport default () => <div>REAL_REPO</div>\n",
    "export const card = 'REAL_CARD'\n",
    {**manifest, "version": "2.0.0"},
  )
  app_git._run(src, "remote", "add", "origin", bare.as_uri())
  app_git._run(src, "fetch", "--depth", "1", "origin", "main")
  app_git._run(src, "branch", "-f", app_git.UPSTREAM_BRANCH, "origin/main")
  assert app_git.head_sha(src, app_git.UPSTREAM_BRANCH) == real_head

  index_v2 = index_v1.replace("HTTP_V1", "HTTP_V2")
  cards_v2 = cards_v1.replace("HTTP_CARD_V1", "HTTP_CARD_V2")
  responses_v2 = {
    base + "mobius.json": (200, json.dumps({
      **manifest, "version": "2.0.0",
    }).encode()),
    base + "index.jsx": (200, index_v2.encode()),
    base + "cards.js": (200, cards_v2.encode()),
  }
  with patch(
    "app.install._derive_repo_ref", return_value=(bare.as_uri(), "main"),
  ), patch(
    "app.install.httpx.AsyncClient",
    side_effect=_fake_async_client(responses_v2),
  ):
    r2 = client.post("/api/apps/install", headers=auth, json={
      "manifest_url": base + "mobius.json",
    })

  assert r2.status_code == 409, r2.text
  # Unrelated history is an undeclared restart: the owner may only accept it
  # explicitly, through a reviewed update of this exact commit.
  assert r2.json()["detail"]["code"] == "upstream_history_restarted"
  assert r2.json()["detail"]["history_restart"]["declared"] is False
  assert (src / "index.jsx").read_text() == index_v1
  assert (src / "cards.js").read_text() == cards_v1
  assert app_git.head_sha(src, app_git.UPSTREAM_BRANCH) == db_upstream


def test_catalog_app_rebinds_equal_local_tree_from_synthetic_history(
  client, auth, tmp_path, bypass_url_validation,
):
  """An installed catalog app may gain its real origin after a synthetic install.

  When its complete local tree already equals the canonical origin tip, that
  equality is sufficient to repair the unrelated installer lineage without
  discarding a byte or falling back to another synthetic update.
  """
  base = (
    "https://raw.githubusercontent.com/mobius-os/"
    "app-catalog-rebind/main/"
  )
  manifest = {
    "id": "catalog-rebind",
    "name": "Catalog rebind",
    "version": "1.0.0",
    "description": "Catalog app with legacy installer history",
    "entry": "index.jsx",
    "source_files": ["cards.js"],
    "permissions": {"cross_app_access": "none", "share_with_apps": "none"},
  }
  index_v1 = "import './cards.js'\nexport default () => <div>V1</div>\n"
  cards_v1 = "export const card = 'V1'\n"
  responses_v1 = {
    base + "mobius.json": (200, json.dumps(manifest).encode()),
    base + "index.jsx": (200, index_v1.encode()),
    base + "cards.js": (200, cards_v1.encode()),
  }
  with patch(
    "app.install.httpx.AsyncClient",
    side_effect=_fake_async_client(responses_v1),
  ), patch("app.install._derive_repo_ref", return_value=None):
    installed = client.post(
      "/api/apps/install", headers=auth,
      json={"manifest_url": base + "mobius.json"},
    )
  assert installed.status_code == 201, installed.text

  src = Path(get_settings().data_dir) / "apps" / "catalog-rebind"
  synthetic_upstream = app_git.head_sha(src, app_git.UPSTREAM_BRANCH)
  index_v2 = index_v1.replace("V1", "V2")
  cards_v2 = cards_v1.replace("V1", "V2")
  (src / "index.jsx").write_text(index_v2)
  (src / "cards.js").write_text(cards_v2)
  app_git.commit_local(src, "apply accepted source")

  work, bare, real_head = _make_clone_fixture(
    tmp_path, index_v2, cards_v2,
  )
  # Managed app repositories include the platform-owned ignore file. Mirror
  # that complete tree in the real origin so this exercises the same exact-tree
  # proof used to repair an installed catalog app's lineage.
  (work / ".gitignore").write_bytes((src / ".gitignore").read_bytes())
  (work / "mobius.json").write_text(
    json.dumps({**manifest, "version": "2.0.0"}), encoding="utf-8",
  )
  real_head = _fixture_commit(work, "match managed app tree")
  subprocess.run(
    ["git", "-C", str(work), "push", "-q", str(bare), "main"],
    check=True,
    env=app_git._git_env(work),
  )
  app_git._run(src, "remote", "add", "origin", bare.as_uri())
  responses_v2 = {
    base + "mobius.json": (200, json.dumps({
      **manifest, "version": "2.0.0",
    }).encode()),
    base + "index.jsx": (200, index_v2.encode()),
    base + "cards.js": (200, cards_v2.encode()),
  }
  canonical_origin = (
    "https://github.com/mobius-os/app-catalog-rebind.git"
  )
  with _serve_github_from(bare, canonical_origin), patch(
    "app.install.httpx.AsyncClient",
    side_effect=_fake_async_client(responses_v2),
  ), patch(
    "app.install._derive_repo_ref", return_value=(canonical_origin, "main"),
  ), patch(
    "app.install.app_git.origin_url", return_value=canonical_origin,
  ):
    updated = client.post(
      "/api/apps/install", headers=auth,
      json={"manifest_url": base + "mobius.json"},
    )

  assert updated.status_code == 201, updated.text
  assert updated.json()["mode"] == "update"
  assert (src / "index.jsx").read_text() == index_v2
  assert (src / "cards.js").read_text() == cards_v2
  assert json.loads((src / "mobius.json").read_text())["version"] == "2.0.0"
  assert app_git.head_sha(src, app_git.UPSTREAM_BRANCH) == real_head
  assert real_head != synthetic_upstream
  assert app_git._run(
    src, "merge-base", "--is-ancestor", real_head, app_git.LOCAL_BRANCH,
    check=False,
  ).returncode == 0


def test_multifile_install_writes_siblings_and_bundles(
  client, auth, bypass_url_validation,
):
  """A fresh multi-file install writes index.jsx + the declared sibling to
  the source dir and the compiled bundle inlines the sibling's export — proof
  Rolldown resolved the `./cards.js` import from the on-disk source tree."""
  base = "https://multi.test/repo/"
  r = _install_multi(
    client, auth, base, MANIFEST_MULTI, JSX_IMPORTS_CARDS, CARDS_V1,
  )
  assert r.status_code == 201, r.text
  payload = r.json()
  assert payload["mode"] == "install"
  app_id = payload["id"]

  data_dir = Path(get_settings().data_dir)
  src = data_dir / "apps" / "multi-app"
  assert (src / "index.jsx").read_text() == JSX_IMPORTS_CARDS
  assert (src / "cards.js").read_text() == CARDS_V1

  bundle = Path(payload["compiled_path"])
  assert bundle.exists()
  bundle_text = bundle.read_text()
  assert len(bundle_text) > 0
  # The sibling was bundled in, not left as an unresolved import.
  assert "CARDS_ORIGINAL" in bundle_text
  assert "./cards.js" not in bundle_text


# index.jsx imports a sibling the manifest's source_files never declares. The
# synthetic-fetch path won't fetch it, so the install ships a tree that can't
# resolve the import — the exact shape the Editor launch bug had. The
# source-completeness check must reject it BEFORE Rolldown, with its own 422.
JSX_IMPORTS_UNDECLARED = (
  "import { CARD_LABEL } from './cards.js'\n"
  "import { EXTRA } from './extra.js'\n"
  "export default function App() {\n"
  "  return <div>{CARD_LABEL}{EXTRA}</div>\n"
  "}\n"
)

MANIFEST_MULTI_INCOMPLETE = {
  **MANIFEST_MULTI,
  "id": "multi-incomplete",
  # ./extra.js is imported but omitted here — the defect under test.
  "source_files": ["cards.js"],
}


def _install_package(client, auth, base, manifest, files):
  responses = {base + "mobius.json": (200, json.dumps(manifest).encode())}
  responses.update({base + rel: (200, body) for rel, body in files.items()})
  with patch(
    "app.install.httpx.AsyncClient",
    side_effect=_fake_async_client(responses),
  ):
    return client.post("/api/apps/install", headers=auth, json={
      "manifest_url": base + "mobius.json",
    })


def test_install_accepts_a_bundled_dataset_larger_than_the_old_per_file_cap(
  client, auth, bypass_url_validation,
):
  """An entry that imports a multi-megabyte JSON dataset, which a copied
  1 MiB per-file cap used to refuse. Only the whole package is bounded."""
  dataset = json.dumps([{"case": i, "note": "x" * 40} for i in range(30_000)])
  assert len(dataset) > 1024 * 1024
  jsx = (
    "import cases from './data/cases.json'\n"
    "export default function App() { return <div>{cases.length}</div> }\n"
  )
  manifest = {
    **MANIFEST_MULTI,
    "id": "bundled-dataset",
    "source_files": ["data/cases.json"],
  }

  r = _install_package(
    client, auth, "https://bundled-dataset.test/", manifest,
    {"index.jsx": jsx.encode(), "data/cases.json": dataset.encode()},
  )

  assert r.status_code == 201, r.text
  src = Path(get_settings().data_dir) / "apps" / "bundled-dataset"
  assert (src / "data" / "cases.json").read_text() == dataset


def test_install_package_budget_spans_every_declared_file_kind(
  client, auth, bypass_url_validation, monkeypatch,
):
  from app import install

  files = {
    "index.jsx": JSX.encode(),
    "cards.js": b"export const CARD = 1\n",
    "extra.txt": b"served as a static asset",
    "prompt.md": b"a seeded prompt",
  }
  manifest = {
    **MANIFEST_MULTI,
    "id": "package-budget",
    "source_files": ["cards.js"],
    "static_assets": {"extra.txt": "extra.txt"},
    # The inline seed lives in the manifest and is not downloaded.
    "storage_seeds": {"prompt.md": "prompt.md", "inline.json": {"on": True}},
  }
  monkeypatch.setattr(
    install, "_PACKAGE_MAX_BYTES", sum(map(len, files.values())) - 1,
  )

  r = _install_package(
    client, auth, "https://package-budget.test/", manifest, files,
  )

  assert r.status_code == 413, r.text
  assert "app package limit (reached while downloading prompt.md)" in (
    r.json()["detail"]
  )


def test_install_charges_every_declaration_of_a_shared_file(
  client, auth, bypass_url_validation, monkeypatch,
):
  """Each static-asset destination and file seed is written separately, so a
  manifest cannot point many destinations at one file to multiply what one
  download writes. The shared file is still downloaded once."""
  from app import install
  from app.manifest_contract import package_bytes

  shared = b'{"rows": [1, 2, 3]}'
  files = {"index.jsx": JSX.encode(), "data.json": shared}
  manifest = {
    **MANIFEST_MULTI,
    "id": "shared-path",
    "source_files": ["data.json"],
    "static_assets": {f"copy-{n}.json": "data.json" for n in range(3)},
    "storage_seeds": {f"seed-{n}.json": "data.json" for n in range(2)},
  }
  declared = package_bytes(manifest, lambda rel: len(files[rel]))
  assert declared == len(JSX) + 6 * len(shared)

  monkeypatch.setattr(install, "_PACKAGE_MAX_BYTES", declared - 1)
  refused = _install_package(
    client, auth, "https://shared-path.test/", manifest, files,
  )
  assert refused.status_code == 413, refused.text
  assert "reached while downloading data.json" in refused.json()["detail"]

  monkeypatch.setattr(install, "_PACKAGE_MAX_BYTES", declared)
  accepted = _install_package(
    client, auth, "https://shared-path.test/", manifest, files,
  )
  assert accepted.status_code == 201, accepted.text


def test_install_budget_binds_the_optional_icon(
  client, auth, bypass_url_validation, monkeypatch,
):
  """A broken icon only warns, but an icon past the package budget fails the
  install, as it fails local apply and validation."""
  from app import install

  files = {"index.jsx": JSX.encode(), "icon.png": b"x" * 64}
  manifest = {
    **MANIFEST_MULTI, "id": "icon-budget", "source_files": [], "icon": "icon.png",
  }
  monkeypatch.setattr(install, "_PACKAGE_MAX_BYTES", len(JSX) + 63)

  r = _install_package(client, auth, "https://icon-budget.test/", manifest, files)

  assert r.status_code == 413, r.text
  assert "reached while downloading icon.png" in r.json()["detail"]


@pytest.mark.parametrize("static_assets,static_sources", [
  ({"first.bin": "shared.bin", "second.bin": "shared.bin"}, ["shared.bin"] * 2),
  (["shared.bin", "shared.bin"], ["shared.bin"]),
])
def test_package_input_paths_counts_static_destinations_in_declaration_order(
  static_assets, static_sources,
):
  from app.manifest_contract import (
    package_bytes, package_input_paths, validate_manifest_contract,
  )

  manifest = {
    **MANIFEST_MULTI,
    "icon": "icon.png", "schedule": {"job": "job.sh", "default": "* * * * *"},
    "source_files": ["shared.bin", "prompt.md"],
    "static_assets": static_assets,
    "storage_seeds": {
      "inline.json": {"text": "not-a-source.txt"},
      "first.json": "seed.json", "second.json": "shared.bin",
    },
    "description": "README.md", "system_prompt": "prompt.md",
  }
  expected = [
    "index.jsx", "icon.png", "job.sh", "shared.bin", "prompt.md",
    *static_sources, "seed.json", "shared.bin",
  ]
  validate_manifest_contract(manifest)
  assert list(package_input_paths(manifest)) == expected
  sized_paths = []

  def size_of(rel):
    sized_paths.append(rel)
    return 1

  assert package_bytes(manifest, size_of) == len(expected)
  assert sized_paths == expected


def _spy_git_materialized_paths(monkeypatch):
  """Observe materialization without mistaking Git's disk spool for RAM reads."""
  paths = {}
  materialized = []
  open_tree = app_git.open_ref_tree
  read_bytes = app_git.GitTreeBlob.read_bytes

  @contextmanager
  def tracked_tree(*args, **kwargs):
    with open_tree(*args, **kwargs) as tree:
      paths.update({id(blob): rel for rel, blob in tree.items() if blob is not None})
      yield tree

  def tracked_read(blob):
    materialized.append(paths[id(blob)])
    return read_bytes(blob)

  monkeypatch.setattr(app_git, "open_ref_tree", tracked_tree)
  monkeypatch.setattr(app_git.GitTreeBlob, "read_bytes", tracked_read)
  return materialized


@pytest.mark.parametrize("strict", [True, False])
@pytest.mark.parametrize("reader", ["read_git_install_candidate", "read_git_package_summary"])
def test_git_manifest_is_bounded_before_materialization(tmp_path, monkeypatch, strict, reader):
  from app import install

  repo, commit = _commit_package(tmp_path, {
    "mobius.json": b"x" * (install._MANIFEST_MAX_BYTES + 1),
    "index.jsx": JSX.encode(),
  })
  materialized = _spy_git_materialized_paths(monkeypatch)
  args = [repo, commit]
  if reader == "read_git_install_candidate":
    args.append("https://raw.githubusercontent.com/acme/budget/main/mobius.json")
  with pytest.raises(install.PackageTooLarge, match="manifest limit"):
    getattr(install, reader)(*args, strict=strict)
  assert materialized == []


def test_git_manifest_accepts_exact_size_boundary(tmp_path):
  from app import install

  raw = json.dumps({**MANIFEST_MULTI, "source_files": []}).encode()
  raw += b" " * (install._MANIFEST_MAX_BYTES - len(raw))
  repo, commit = _commit_package(tmp_path, {"mobius.json": raw, "index.jsx": JSX.encode()})
  summary = install.read_git_package_summary(repo, commit, strict=True)
  assert summary.manifest["id"] == MANIFEST_MULTI["id"]


def test_git_candidate_inputs_are_bounded_like_http_installs(monkeypatch):
  from app import install

  manifest = {
    **MANIFEST_MULTI,
    "id": "git-budget",
    "source_files": [],
    "static_assets": {f"copy-{n}.bin": "data.bin" for n in range(4)},
  }
  tree = {
    "mobius.json": json.dumps(manifest).encode(),
    "index.jsx": JSX.encode(),
    "data.bin": b"x" * 100,
  }
  monkeypatch.setattr(install, "_PACKAGE_MAX_BYTES", len(JSX) + 399)

  with pytest.raises(install.PackageTooLarge, match="MiB app package limit"):
    install._read_git_candidate_inputs(tree, strict=True)

  monkeypatch.setattr(install, "_PACKAGE_MAX_BYTES", len(JSX) + 400)
  assert install._read_git_candidate_inputs(tree, strict=True).static_assets


def _commit_package(root: Path, files: dict[str, bytes]) -> tuple[Path, str]:
  repo = root / "package"
  for rel, body in files.items():
    (repo / rel).parent.mkdir(parents=True, exist_ok=True)
    (repo / rel).write_bytes(body)
  git = ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t.test"]
  subprocess.run(["git", "init", "-q", str(repo)], check=True)
  subprocess.run([*git, "add", "-A"], check=True)
  subprocess.run([*git, "commit", "-qm", "package"], check=True)
  commit = subprocess.run(
    [*git, "rev-parse", "HEAD"], check=True, capture_output=True, text=True,
  ).stdout.strip()
  return repo, commit


def test_git_install_candidate_spools_the_tree_and_materializes_only_declared_files(
  tmp_path, monkeypatch,
):
  """Git still copies the whole tree to disk; only declared bodies enter RAM."""
  from app import install

  manifest = {
    **MANIFEST_MULTI, "id": "git-stream", "source_files": [],
    "static_assets": {"data.bin": "data.bin"},
  }
  repo, commit = _commit_package(tmp_path, {
    "mobius.json": json.dumps(manifest).encode(),
    "index.jsx": JSX.encode(),
    "data.bin": b"x" * 100,
    "undeclared.bin": b"y" * 5000,
  })
  materialized = _spy_git_materialized_paths(monkeypatch)
  source_url = "https://raw.githubusercontent.com/acme/git-stream/main/mobius.json"

  read = install.read_git_install_candidate(repo, commit, source_url)
  assert read.candidate.static_assets == {"data.bin": b"x" * 100}
  assert set(materialized) == {"mobius.json", "index.jsx", "data.bin"}

  materialized.clear()
  monkeypatch.setattr(install, "_PACKAGE_MAX_BYTES", len(JSX) + 99)
  with pytest.raises(install.PackageTooLarge, match="MiB app package limit"):
    install.read_git_install_candidate(repo, commit, source_url)
  assert materialized == ["mobius.json"]


def _record_baseline_commit(app_repo: Path, tmp: Path, files: dict[str, bytes]) -> str:
  pkg, commit = _commit_package(tmp, files)
  subprocess.run(
    ["git", "-C", str(app_repo), "fetch", "-q", str(pkg), commit], check=True,
  )
  subprocess.run(
    ["git", "-C", str(app_repo), "update-ref", f"refs/heads/{app_git.UPSTREAM_BRANCH}", commit],
    check=True,
  )
  return commit


def _install_baseline_app(client, auth, db, slug):
  r = _install_v1(
    client, auth, f"https://{slug}.test/repo/", {**MANIFEST_NEWS, "id": slug}, JSX,
  )
  assert r.status_code == 201, r.text
  app_id = r.json()["id"]
  return app_id, Path(db.get(models.App, app_id).source_dir)


@pytest.mark.parametrize("baseline", ["missing_name", "big_manifest", "bad_json"])
def test_preview_with_old_or_odd_recorded_baseline_manifest(
  client, auth, db, bypass_url_validation, tmp_path, monkeypatch, baseline,
):
  slug = f"baseline-{baseline.replace('_', '-')}"
  app_id, repo = _install_baseline_app(client, auth, db, slug)
  old = {**MANIFEST_MULTI, "id": slug, "source_files": ["removed.js"]}
  if baseline == "missing_name":
    old.pop("name")
    raw = json.dumps(old).encode()
  elif baseline == "big_manifest":
    raw = json.dumps(old).encode() + b" " * (64 * 1024)
  else:
    raw = b"{not json"
  _record_baseline_commit(repo, tmp_path, {
    "mobius.json": raw, "index.jsx": JSX.encode(), "removed.js": b"old src",
  })
  materialized = _spy_git_materialized_paths(monkeypatch)
  candidate = _git_candidate({**MANIFEST_MULTI, "id": slug, "source_files": []}, JSX)
  with _git_update_source(candidate):
    preview = client.get(f"/api/apps/{app_id}/update-candidate-preview", headers=auth)
  assert preview.status_code == 200, preview.text
  diff = preview.json()["upstream_diff"]
  assert ("removed.js" in diff) == (baseline == "missing_name")
  expected = {"index.jsx"}
  if baseline != "big_manifest":
    expected.add("mobius.json")
  if baseline == "missing_name":
    expected.add("removed.js")
  assert set(materialized) == expected


@pytest.mark.parametrize("failure", [None, "baseline", "origin"])
def test_update_check_legacy_baseline_over_bound_degrades(
  client, auth, db, bypass_url_validation, tmp_path, monkeypatch, failure,
):
  slug = "legacy-check"
  app_id, repo = _install_baseline_app(client, auth, db, slug)
  _record_baseline_commit(repo, tmp_path, {"index.jsx": JSX.encode(), "big.js": b"x" * 5000})
  manifest = {**MANIFEST_MULTI, "id": slug, "source_files": []}
  candidate = _git_candidate(manifest, JSX)
  materialized = _spy_git_materialized_paths(monkeypatch)
  monkeypatch.setattr(
    "app.routes.apps._fetch_update_commit", AsyncMock(return_value=candidate.commit),
  )
  monkeypatch.setattr(install, "read_git_package_summary", lambda *a, **k: candidate)
  monkeypatch.setattr(install, "read_git_install_candidate", lambda *a, **k: candidate)
  monkeypatch.setattr(install, "trusted_catalog_checkout", lambda *a, **k: None)
  monkeypatch.setattr(install, "_PACKAGE_MAX_BYTES", 1000)
  if failure == "origin":
    monkeypatch.setattr(
      install, "trusted_catalog_checkout", MagicMock(side_effect=RuntimeError("Git failed")),
    )
  if failure == "baseline":
    monkeypatch.setattr(
      install, "read_recorded_update_source", MagicMock(side_effect=RuntimeError("unreadable baseline")),
    )
  from fastapi.testclient import TestClient
  from app.main import app as fastapi_app
  quiet = TestClient(fastapi_app, raise_server_exceptions=False)
  r = quiet.get(f"/api/apps/{app_id}/update-check", headers=auth)
  assert r.status_code == 200, r.text
  assert (r.json()["update_available"] is None) == (failure is not None)
  assert set(materialized) == (set() if failure == "baseline" else {"index.jsx", "big.js"})


@pytest.mark.parametrize("raw_manifest", [b"[]", b'{"source_files": 1}', b"\xff", b"unreadable"])
def test_recorded_update_source_falls_back_when_old_manifest_is_unusable(
  tmp_path, monkeypatch, raw_manifest,
):
  repo, commit = _commit_package(tmp_path, {
    "mobius.json": raw_manifest, "index.jsx": b"old entry",
    "added.js": b"old added source", "undeclared.bin": b"not runtime",
  })
  app_git._run(repo, "branch", app_git.UPSTREAM_BRANCH, commit)
  materialized = _spy_git_materialized_paths(monkeypatch)
  if raw_manifest == b"unreadable":
    read_bytes = app_git.GitTreeBlob.read_bytes

    def fail_manifest(blob):
      if blob.size == len(raw_manifest):
        raise OSError("manifest cannot be read")
      return read_bytes(blob)

    monkeypatch.setattr(app_git.GitTreeBlob, "read_bytes", fail_manifest)
  recorded = install.read_recorded_update_source(repo, {"added.js": b"new source"})
  assert recorded == {"index.jsx": b"old entry", "added.js": b"old added source"}
  assert "undeclared.bin" not in materialized


def test_recorded_update_source_keeps_old_job_without_validating_manifest(tmp_path):
  repo, commit = _commit_package(tmp_path, {
    "mobius.json": b'{"source_files": ["removed.js", 1], "schedule": {"job": "old.sh"}}',
    "index.jsx": b"entry", "removed.js": b"removed", "old.sh": b"old job",
  })
  app_git._run(repo, "branch", app_git.UPSTREAM_BRANCH, commit)
  assert install.read_recorded_update_source(repo, {"index.jsx": b"new entry"}) == {
    "index.jsx": b"entry", "removed.js": b"removed", "old.sh": b"old job",
  }


@pytest.mark.parametrize("manifest_present", [False, True])
def test_reviewed_commit_manifest_presence_without_reading_blobs(tmp_path, monkeypatch, manifest_present):
  files = {"index.jsx": JSX.encode()}
  if manifest_present:
    files["mobius.json"] = b"not parsed for a presence check"
  repo, commit = _commit_package(tmp_path, files)
  materialized = _spy_git_materialized_paths(monkeypatch)
  assert install._reviewed_commit_has_manifest(repo, commit) is manifest_present
  assert materialized == []
  tree = app_git._run(repo, "rev-parse", f"{commit}^{{tree}}").stdout.strip()
  for unavailable_commit in ("0" * 40, tree):
    with pytest.raises(subprocess.CalledProcessError):
      install._reviewed_commit_has_manifest(repo, unavailable_commit)


def test_reviewed_manifest_probe_does_not_hide_git_failure(tmp_path, monkeypatch):
  repo, commit = _commit_package(tmp_path, {"mobius.json": b"{}"})
  run = app_git._run

  def fail_manifest_probe(source_dir, *args, **kwargs):
    if "ls-tree" in args or f"{commit}:mobius.json" in args:
      raise subprocess.CalledProcessError(128, "git", stderr="Git failed")
    return run(source_dir, *args, **kwargs)

  monkeypatch.setattr(app_git, "_run", fail_manifest_probe)
  with pytest.raises(subprocess.CalledProcessError):
    install._reviewed_commit_has_manifest(repo, commit)


@pytest.mark.parametrize("legacy", [False, True])
def test_update_preview_materializes_only_needed_baseline_paths(
  client, auth, bypass_url_validation, monkeypatch, tmp_path, legacy,
):
  from app.routes import apps

  manifest = {**MANIFEST_MULTI, "id": "baseline-preview", "source_files": ["removed.js"]}
  files = {
    "index.jsx": JSX.encode(), "removed.js": b"removed runtime source",
    "added.js": b"old newly declared source", ".gitignore": b"ignored",
  }
  if not legacy:
    # A historical package can have large declared assets; preview needs only
    # runtime source, not those old payloads or unrelated repository files.
    manifest["static_assets"] = {"old-data.bin": "old-data.bin"}
    files.update({
      "mobius.json": json.dumps(manifest).encode(),
      "old-data.bin": b"historical declared asset" * 5000,
      "undeclared.bin": b"repository-only data" * 5000,
    })
  repo, commit = _commit_package(tmp_path, files)
  app_git._run(repo, "branch", app_git.UPSTREAM_BRANCH, commit)
  response = _install_v1(
    client, auth, "https://baseline-preview.test/repo/",
    {**MANIFEST_NEWS, "id": "baseline-preview"}, JSX,
  )
  assert response.status_code == 201, response.text
  materialized = _spy_git_materialized_paths(monkeypatch)
  monkeypatch.setattr(
    install, "_PACKAGE_MAX_BYTES",
    sum(len(files[rel]) for rel in ("index.jsx", "removed.js", "added.js")),
  )
  read_baseline = install.read_recorded_update_source
  monkeypatch.setattr(
    install, "read_recorded_update_source", lambda _repo, candidate: read_baseline(repo, candidate),
  )
  candidate = _git_candidate(
    {**manifest, "source_files": ["added.js"], "static_assets": {}}, JSX,
    sources={"added.js": b"new declared source"},
  )
  monkeypatch.setattr(apps, "_fetch_update_commit", AsyncMock(return_value=candidate.commit))
  monkeypatch.setattr(install, "read_git_install_candidate", lambda *a, **k: candidate)
  preview = client.get(
    f"/api/apps/{response.json()['id']}/update-candidate-preview", headers=auth,
  )
  assert preview.status_code == 200, preview.text
  diff = preview.json()["upstream_diff"]
  assert "removed.js" in diff and "removed runtime source" in diff
  assert "added.js" in diff and "old newly declared source" in diff
  assert "undeclared.bin" not in diff
  expected = {"index.jsx", "removed.js", "added.js"}
  if not legacy:
    expected.add("mobius.json")
  assert set(materialized) == expected


@pytest.mark.parametrize("oversized", ["manifest", "declared", "new_path", "legacy"])
def test_update_preview_does_not_apply_candidate_limits_to_installed_source(
  client, auth, bypass_url_validation, monkeypatch, tmp_path, oversized,
):
  from app import install
  from app.routes import apps

  manifest = {**MANIFEST_MULTI, "id": "baseline-budget", "source_files": []}
  files = {"index.jsx": JSX.encode()}
  if oversized != "legacy":
    files["mobius.json"] = json.dumps(manifest).encode()
  if oversized == "manifest":
    files["mobius.json"] += b" " * install._MANIFEST_MAX_BYTES
  else:
    files["big.js"] = b"x" * 5000
    if oversized == "declared":
      manifest["source_files"] = ["big.js"]
      files["mobius.json"] = json.dumps(manifest).encode()
  repo, commit = _commit_package(tmp_path, files)
  app_git._run(repo, "branch", app_git.UPSTREAM_BRANCH, commit)
  response = _install_v1(
    client, auth, "https://baseline-budget.test/repo/",
    {**MANIFEST_NEWS, "id": "baseline-budget"}, JSX,
  )
  assert response.status_code == 201, response.text
  materialized = _spy_git_materialized_paths(monkeypatch)
  monkeypatch.setattr(install, "_PACKAGE_MAX_BYTES", len(JSX) + 4999)
  read_baseline = install.read_recorded_update_source
  monkeypatch.setattr(
    install, "read_recorded_update_source", lambda _repo, candidate: read_baseline(repo, candidate),
  )
  candidate = _git_candidate(
    {**manifest, "source_files": ["big.js"] if oversized == "new_path" else []}, JSX,
    sources={"big.js": b"small new source"} if oversized == "new_path" else {},
  )
  monkeypatch.setattr(apps, "_fetch_update_commit", AsyncMock(return_value=candidate.commit))
  monkeypatch.setattr(install, "read_git_install_candidate", lambda *a, **k: candidate)
  preview = client.get(
    f"/api/apps/{response.json()['id']}/update-candidate-preview", headers=auth,
  )
  assert preview.status_code == 200, preview.text
  expected = {"index.jsx"}
  if oversized in ("declared", "new_path"):
    expected.update({"mobius.json", "big.js"})
    assert "big.js" in preview.json()["upstream_diff"]
  if oversized == "legacy":
    expected.add("big.js")
  assert set(materialized) == expected


def test_update_preview_says_an_oversized_release_is_too_large(
  client, auth, bypass_url_validation,
):
  from app import install

  base = "https://oversized-preview.test/repo/"
  r1 = _install_v1(client, auth, base, {**MANIFEST_NEWS, "id": "oversized-preview"}, JSX)
  assert r1.status_code == 201, r1.text
  reason = install.package_limit_message(65 * 1024 * 1024)
  with _git_update_source(read_error=install.PackageTooLarge(reason)):
    preview = client.get(
      f"/api/apps/{r1.json()['id']}/update-candidate-preview", headers=auth,
    )

  assert preview.status_code == 413, preview.text
  assert preview.json()["detail"] == {"code": "package_too_large", "message": reason}


def test_applying_an_oversized_reviewed_update_says_it_is_too_large(
  client, auth, bypass_url_validation,
):
  from app import install

  app = create_local_app(client, auth, name="Oversized reviewed update")
  reason = install.package_limit_message(65 * 1024 * 1024)
  with patch("app.install._reviewed_commit_has_manifest", return_value=True), patch(
    "app.install.fetch_app_commit", AsyncMock(return_value="f" * 40),
  ), patch(
    "app.install.read_git_install_candidate",
    side_effect=install.PackageTooLarge(reason),
  ):
    rejected = client.post("/api/apps/install", headers=auth, json={
      "manifest_url": (
        "https://raw.githubusercontent.com/acme/oversized/main/mobius.json"
      ),
      "reviewed_source_digest": "0" * 64,
      "update_app_id": app["id"],
      "reviewed_upstream_commit": "f" * 40,
    })

  assert rejected.status_code == 413, rejected.text
  assert rejected.json()["detail"] == {
    "code": "package_too_large", "message": reason,
  }


def test_multifile_install_rejects_incomplete_source_files(
  client, auth, bypass_url_validation,
):
  """A manifest whose entry imports an undeclared sibling is rejected with a
  422 that names the completeness gap, and the source dir is not left behind
  (the outer HTTPException handler rolls the writes back)."""
  base = "https://multi-incomplete.test/repo/"
  r = _install_multi(
    client, auth, base, MANIFEST_MULTI_INCOMPLETE,
    JSX_IMPORTS_UNDECLARED, CARDS_V1,
  )
  assert r.status_code == 422, r.text
  detail = r.json()["detail"]
  assert "source_files" in detail
  assert "extra.js" in detail
  data_dir = Path(get_settings().data_dir)
  assert not (data_dir / "apps" / "multi-incomplete").exists()


def test_multifile_update_delivers_new_sibling_bytes(
  client, auth, bypass_url_validation,
):
  """An update that bumps a sibling (no local edits) delivers the new sibling
  bytes to disk via a clean fast-forward — no spurious conflict — and the new
  bundle reflects the bumped export."""
  base = "https://multi2.test/repo/"
  r1 = _install_multi(
    client, auth, base, MANIFEST_MULTI, JSX_IMPORTS_CARDS, CARDS_V1,
  )
  assert r1.status_code == 201, r1.text
  app_id = r1.json()["id"]
  bundle_v1 = Path(r1.json()["compiled_path"])
  assert bundle_v1.is_file()
  data_dir = Path(get_settings().data_dir)
  src = data_dir / "apps" / "multi-app"

  cards_v2 = CARDS_V1.replace("CARDS_ORIGINAL", "CARDS_V2")
  r2 = _install_multi(
    client, auth, base,
    {**MANIFEST_MULTI, "version": "2.0.0"}, JSX_IMPORTS_CARDS, cards_v2,
  )
  assert r2.status_code == 201, r2.text
  payload = r2.json()
  assert payload["mode"] == "update"
  # No local edits → upstream wins outright, not a three-way merge conflict.
  assert payload["divergence"] == "fast_forward"
  assert (src / "cards.js").read_text() == cards_v2
  bundle_v2 = Path(payload["compiled_path"])
  assert bundle_v2 != bundle_v1
  assert bundle_v2.is_file()
  assert not bundle_v1.exists()
  assert "CARDS_V2" in bundle_v2.read_text()


def test_multifile_update_merges_local_sibling_edit(
  client, auth, bypass_url_validation,
):
  """A local edit to a sibling + a DISJOINT upstream edit to the same sibling
  merges cleanly: the merged tree (read via read_merged_tree) carries BOTH
  changes to disk, the same way the entry file's clean merge does."""
  base = "https://multi3.test/repo/"
  r1 = _install_multi(
    client, auth, base, MANIFEST_MULTI, JSX_IMPORTS_CARDS, CARDS_V1,
  )
  assert r1.status_code == 201, r1.text
  data_dir = Path(get_settings().data_dir)
  cards_file = data_dir / "apps" / "multi-app" / "cards.js"

  # Agent edits the label region of the sibling locally.
  cards_file.write_text(CARDS_V1.replace("CARDS_ORIGINAL", "AGENT_LABEL"))

  # Upstream v2 edits the disjoint footer region of the SAME sibling.
  cards_v2 = CARDS_V1.replace("FOOTER_ORIGINAL", "FOOTER_UPSTREAM")
  r2 = _install_multi(
    client, auth, base,
    {**MANIFEST_MULTI, "version": "2.0.0"}, JSX_IMPORTS_CARDS, cards_v2,
  )
  assert r2.status_code == 201, r2.text
  assert r2.json()["mode"] == "update"
  assert r2.json()["divergence"] == "clean_merge"
  merged = cards_file.read_text()
  assert "AGENT_LABEL" in merged       # local sibling edit carried forward
  assert "FOOTER_UPSTREAM" in merged   # upstream sibling change applied
  assert "<<<<<<<" not in merged


def test_multifile_update_validates_published_tree_not_local_extensions(
  client, auth, bypass_url_validation,
):
  """A clean update merge may retain a locally applied sibling module.

  The upstream manifest cannot declare that local-only module. Source package
  completeness therefore belongs to the exact fetched release tree, not the
  later reconciled tree that is compiled and served.
  """
  base = "https://multi-local-extension.test/repo/"
  r1 = _install_multi(
    client, auth, base, MANIFEST_MULTI, JSX_IMPORTS_CARDS, CARDS_V1,
  )
  assert r1.status_code == 201, r1.text

  data_dir = Path(get_settings().data_dir)
  src = data_dir / "apps" / "multi-app"
  local_index = (
    "import { LOCAL_LABEL } from './local.js'\n" + JSX_IMPORTS_CARDS
  ).replace(
    "<div>{CARD_LABEL}</div>",
    "<div>{CARD_LABEL}{LOCAL_LABEL}</div>",
  )
  (src / "index.jsx").write_text(local_index, encoding="utf-8")
  (src / "local.js").write_text(
    "export const LOCAL_LABEL = 'LOCAL_ONLY'\n", encoding="utf-8",
  )
  (src / "mobius.json").write_text(
    json.dumps({
      **MANIFEST_MULTI,
      "source_files": ["cards.js", "local.js"],
    }),
    encoding="utf-8",
  )

  cards_v2 = CARDS_V1.replace("FOOTER_ORIGINAL", "FOOTER_UPSTREAM")
  r2 = _install_multi(
    client, auth, base,
    {**MANIFEST_MULTI, "version": "2.0.0"}, JSX_IMPORTS_CARDS, cards_v2,
  )

  assert r2.status_code == 201, r2.text
  assert r2.json()["mode"] == "update"
  assert r2.json()["divergence"] == "clean_merge"
  assert (src / "index.jsx").read_text() == local_index
  assert (src / "local.js").read_text() == (
    "export const LOCAL_LABEL = 'LOCAL_ONLY'\n"
  )
  bundle = Path(r2.json()["compiled_path"]).read_text()
  assert "LOCAL_ONLY" in bundle
  assert "FOOTER_UPSTREAM" in (src / "cards.js").read_text()


def test_singlefile_install_unchanged_without_source_files(
  client, auth, bypass_url_validation,
):
  """Regression: a manifest with no `source_files` installs exactly as before
  — only index.jsx in the source dir, no stray sibling, bundle non-empty."""
  base = "https://single.test/repo/"
  manifest = {
    "id": "single-app",
    "name": "Single App",
    "version": "1.0.0",
    "description": "Single-file app",
    "entry": "index.jsx",
    "permissions": {"cross_app_access": "none", "share_with_apps": "none"},
  }
  responses = {
    base + "mobius.json": (200, json.dumps(manifest).encode()),
    base + "index.jsx": (200, JSX.encode()),
  }
  with patch(
    "app.install.httpx.AsyncClient",
    side_effect=_fake_async_client(responses),
  ):
    r = client.post("/api/apps/install", headers=auth, json={
      "manifest_url": base + "mobius.json",
    })
  assert r.status_code == 201, r.text
  app_id = r.json()["id"]
  data_dir = Path(get_settings().data_dir)
  src = data_dir / "apps" / "single-app"
  assert (src / "index.jsx").read_text() == JSX
  # Only the entry (+ managed .git) — no sibling source files materialized.
  jsx_siblings = [
    p.name for p in src.iterdir()
    if p.is_file() and p.suffix in (".js", ".jsx") and p.name != "index.jsx"
  ]
  assert jsx_siblings == []
  bundle = Path(r.json()["compiled_path"])
  assert bundle.exists() and bundle.stat().st_size > 0


def test_multifile_manifest_rejects_unsafe_source_file(
  client, auth, bypass_url_validation,
):
  """Schema guard: a `source_files` entry that escapes the repo, names the
  entry / managed .gitignore, or collides with an install-managed path (static/,
  dist/, the cron/job scripts, .bak snapshots, the numeric storage tree) is a
  clean 400, not a surprising fetch or a write that fights another phase."""
  base = "https://multibad.test/repo/"
  bad_paths = (
    "../escape.js", "index.jsx", ".gitignore", "/abs.js",
    "static/x.js", "dist/x.js", ".build/x.js", "node_modules/x.js",
    "init-cron.sh", "cards.js.bak", "5/data.js", "fetch.sh",
  )
  for bad in bad_paths:
    # fetch.sh is the declared job; the rest collide with managed prefixes.
    manifest = {**MANIFEST_MULTI, "source_files": [bad],
                "schedule": {"job": "fetch.sh"}}
    responses = {base + "mobius.json": (200, json.dumps(manifest).encode())}
    with patch(
      "app.install.httpx.AsyncClient",
      side_effect=_fake_async_client(responses),
    ):
      r = client.post("/api/apps/install", headers=auth, json={
        "manifest_url": base + "mobius.json",
      })
    assert r.status_code == 400, (bad, r.text)
    assert "source_files" in r.json()["detail"], (bad, r.text)


def test_assert_within_rejects_symlinked_parent_escape(tmp_path):
  """The realpath guard rejects a write that resolves outside the source dir
  through a symlinked parent — the catastrophic case lexical validation misses
  (a nested `lib/cards.js` where `lib` symlinks to a dir outside the app)."""
  from app.install import _assert_within
  from fastapi import HTTPException

  src = tmp_path / "apps" / "victim"
  src.mkdir(parents=True)
  outside = tmp_path / "shared"
  outside.mkdir()
  # `lib` inside the source dir is actually a symlink to /shared.
  (src / "lib").symlink_to(outside)

  # A file under the symlinked parent resolves outside the source dir.
  with pytest.raises(HTTPException) as exc:
    _assert_within(src, src / "lib" / "cards.js", "source_files lib/cards.js")
  assert exc.value.status_code == 400

  # A genuine in-tree path is accepted.
  _assert_within(src, src / "real" / "cards.js", "source_files real/cards.js")


def test_multifile_update_deletes_dropped_sibling(
  client, auth, bypass_url_validation,
):
  """A v2 that drops a sibling the v1 shipped removes it from disk AND from git
  tracking, with no spurious divergence on a later update — the worktree is
  reconciled to the new tree, not left with a stale sibling that git re-records
  onto `main` as permanent local divergence."""
  base = "https://multidrop.test/repo/"
  # v1 ships index.jsx + cards.js, where index.jsx imports the sibling.
  r1 = _install_multi(
    client, auth, base, MANIFEST_MULTI, JSX_IMPORTS_CARDS, CARDS_V1,
  )
  assert r1.status_code == 201, r1.text
  data_dir = Path(get_settings().data_dir)
  src = data_dir / "apps" / "multi-app"
  assert (src / "cards.js").exists()

  # v2 drops the sibling: a self-contained index.jsx, no source_files.
  jsx_v2 = "export default function App() { return <div>standalone</div> }"
  m2 = {
    "id": "multi-app", "name": "Multi App", "version": "2.0.0",
    "description": "Multi-file app", "entry": "index.jsx",
    "permissions": {"cross_app_access": "none", "share_with_apps": "none"},
  }
  responses = {
    base + "mobius.json": (200, json.dumps(m2).encode()),
    base + "index.jsx": (200, jsx_v2.encode()),
  }
  with patch(
    "app.install.httpx.AsyncClient",
    side_effect=_fake_async_client(responses),
  ):
    r2 = client.post("/api/apps/install", headers=auth, json={
      "manifest_url": base + "mobius.json",
    })
  assert r2.status_code == 201, r2.text
  assert r2.json()["mode"] == "update"
  # The dropped sibling is gone from disk AND from git tracking.
  assert not (src / "cards.js").exists(), "dropped sibling lingered on disk"
  tracked = subprocess.run(
    ["git", "-C", str(src), "ls-files"],
    capture_output=True, text=True, check=True,
  ).stdout.split()
  assert "cards.js" not in tracked, f"dropped sibling still tracked: {tracked}"

  # A subsequent no-op re-install of v2 must NOT report a spurious conflict —
  # the worktree already matches the recorded tree (no lingering divergence).
  with patch(
    "app.install.httpx.AsyncClient",
    side_effect=_fake_async_client(responses),
  ):
    r3 = client.post("/api/apps/install", headers=auth, json={
      "manifest_url": base + "mobius.json",
    })
  assert r3.status_code == 201, r3.text
  assert r3.json()["mode"] == "update"
  assert r3.json()["divergence"] != "conflict"
  assert r3.json()["conflict_paths"] == []


# --------------------------------------------------------------------------
# GET /{app_id}/update-check — read-only, git-native update detection.
#
# Content-compares the CURRENT upstream source (fetched the same way install
# does) against the pristine `upstream` branch the last install recorded, so a
# push that changed code WITHOUT bumping the version still reads as an update.
# --------------------------------------------------------------------------


def _install_with_sources(client, auth, base, manifest, jsx, sources):
  """Install a manifest whose `source_files` need extra fetched bytes.

  `_install_v1` only maps the entry/icon/seed/job set; a multi-file manifest
  also has to serve each declared source_files sibling, which this adds."""
  responses = {
    base + "mobius.json": (200, json.dumps(manifest).encode()),
    base + "index.jsx": (200, jsx.encode()),
    base + "icon.png": (200, _png_bytes()),
    base + "prompt.md": (200, PROMPT.encode()),
    base + "fetch.sh": (200, b""),
  }
  for rel, data in sources.items():
    responses[base + rel] = (200, data if isinstance(data, bytes) else data.encode())
  with patch(
    "app.install.httpx.AsyncClient",
    side_effect=_fake_async_client(responses),
  ):
    return client.post("/api/apps/install", headers=auth, json={
      "manifest_url": base + "mobius.json",
    })


def _check_responses(base, manifest, jsx, sources=None, job=b""):
  """Response map for the upstream fetch a GET /update-check performs.

  update-check fetches ONLY tracked source — the manifest, the entry, declared
  source_files, and the job — never the icon or storage seeds, so only those
  are mapped (a stray unmapped fetch would 404 → degrade to unknown)."""
  responses = {
    base + "mobius.json": (200, json.dumps(manifest).encode()),
    base + "index.jsx": (200, jsx.encode()),
  }
  sched = manifest.get("schedule")
  if isinstance(sched, dict) and sched.get("job"):
    responses[base + sched["job"]] = (200, job)
  for rel, data in (sources or {}).items():
    responses[base + rel] = (200, data if isinstance(data, bytes) else data.encode())
  return responses


def _git_candidate(manifest, jsx, sources=None, job=b"#!/bin/sh\n"):
  """One immutable Git package projection returned by the route helper."""
  from types import SimpleNamespace
  from app import install

  source_files = {
    rel: data if isinstance(data, bytes) else data.encode()
    for rel, data in (sources or {}).items()
  }
  tree = {"index.jsx": jsx.encode(), **source_files}
  bundled_job = None
  schedule = manifest.get("schedule") if isinstance(manifest, dict) else None
  if isinstance(schedule, dict) and schedule.get("job"):
    bundled_job = job
    tree[schedule["job"]] = job
  digest = install.package_content_digest(
    manifest=manifest,
    entry_bytes=jsx.encode(),
    icon_processed=None,
    bundled_job=bundled_job,
    static_assets={},
    source_files=source_files,
    seeds={},
  )
  return SimpleNamespace(
    manifest=manifest,
    runtime_tree=tree,
    commit="f" * 40,
    source_digest=digest,
  )


@contextmanager
def _git_update_source(candidate=None, *, fetch=None, read_error=None):
  """Serve one update: the unlocked commit fetch, then the locked read."""
  commit = AsyncMock(return_value="f" * 40, side_effect=fetch)
  read = MagicMock(return_value=candidate, side_effect=read_error)
  with patch("app.routes.apps._fetch_update_commit", commit), patch(
    "app.install.read_git_install_candidate", read,
  ), patch("app.install.read_git_package_summary", read):
    yield commit


def _update_check(
  client, headers, base, app_id, manifest, jsx, sources=None,
  job=b"#!/bin/sh\n",
  candidate_manifest_url=None,
):
  candidate = _git_candidate(manifest, jsx, sources=sources, job=job)
  with _git_update_source(candidate):
    return client.get(
      f"/api/apps/{app_id}/update-check",
      headers=headers,
      params=(
        {"manifest_url": candidate_manifest_url}
        if candidate_manifest_url else None
      ),
    )





def test_repeat_update_checks_reuse_one_fetch_until_the_recorded_upstream_moves(
  client, auth, bypass_url_validation,
):
  """Store opens re-check every app; only discovery reuses a recent fetch.

  A changed recorded upstream (install, update, reinstall) fetches afresh,
  and the candidate preview the owner acts on always fetches.
  """
  base = "https://uc-reuse.test/repo/"
  manifest_v1 = {**MANIFEST_NEWS, "id": "uc-reuse"}
  installed = _install_v1(client, auth, base, manifest_v1, JSX_MULTI)
  assert installed.status_code == 201, installed.text
  app_id = installed.json()["id"]
  repo = Path(get_settings().data_dir) / "apps" / "uc-reuse"
  manifest_v2 = {**manifest_v1, "version": "2.0.0"}
  upstream_v2 = JSX_MULTI.replace("ORIGINAL TITLE", "UPSTREAM TITLE")

  with _git_update_source(_git_candidate(manifest_v2, upstream_v2)) as fetch:
    for _ in range(2):
      res = client.get(f"/api/apps/{app_id}/update-check", headers=auth)
      assert res.status_code == 200, res.text
      assert res.json()["update_available"] is True
    assert fetch.await_count == 1

    client.get(f"/api/apps/{app_id}/update-candidate-preview", headers=auth)
    assert fetch.await_count == 2

    app_git.record_upstream(
      repo, {"index.jsx": upstream_v2.encode()}, base + "mobius.json", "2.0.0",
    )
    res = client.get(f"/api/apps/{app_id}/update-check", headers=auth)
    assert res.status_code == 200, res.text
    assert fetch.await_count == 3


def test_known_origin_check_never_falls_back_to_http(tmp_path):
  """An origin outage cannot silently change the source being reviewed."""
  from app.routes.apps import _fetch_update_commit
  app_git.ensure_repo(tmp_path)
  app_git._run(tmp_path, "remote", "add", "origin", "https://github.com/acme/source.git")
  with patch("app.app_git._transfer", side_effect=RuntimeError("offline")), patch(
    "app.install._http_get", new_callable=AsyncMock,
  ) as http_get:
    with pytest.raises(RuntimeError, match="offline"):
      asyncio.run(_fetch_update_commit(
        tmp_path, "https://raw.githubusercontent.com/acme/source/main/mobius.json", None,
        github_sign_in=True,
      ))
  http_get.assert_not_called()


def test_git_update_candidate_reads_one_commit_without_advancing_managed_refs(
  tmp_path,
):
  from app.install import fetch_app_commit, read_git_install_candidate

  work = tmp_path / "candidate-work"
  bare = tmp_path / "candidate.git"
  installed = tmp_path / "installed"
  subprocess.run(["git", "init", "-q", "-b", "main", str(work)], check=True)
  manifest = {
    "id": "git-candidate",
    "name": "Git Candidate",
    "version": "1.0.0",
    "description": "One-commit package",
    "entry": "index.jsx",
    "source_files": ["cards.js"],
    "schedule": {"job": "fetch.sh"},
    "permissions": {"cross_app_access": "none", "share_with_apps": "none"},
  }
  (work / "mobius.json").write_text(json.dumps(manifest), encoding="utf-8")
  (work / "index.jsx").write_text(JSX, encoding="utf-8")
  (work / "cards.js").write_text("export const cards = ['v1']", encoding="utf-8")
  (work / "fetch.sh").write_text("#!/bin/sh\necho v1\n", encoding="utf-8")
  first = _fixture_commit(work, "v1")
  subprocess.run(
    ["git", "clone", "-q", "--bare", str(work), str(bare)], check=True,
  )
  staged = app_git.stage_clone(bare.as_uri(), "main", tmp_path / "transfers")
  app_git.adopt_clone(staged, installed)
  assert staged.sha == first

  manifest["version"] = "2.0.0"
  (work / "mobius.json").write_text(json.dumps(manifest), encoding="utf-8")
  (work / "index.jsx").write_text(
    JSX.replace("ok", "from one git commit"), encoding="utf-8",
  )
  (work / "cards.js").write_text("export const cards = ['v2']", encoding="utf-8")
  (work / "fetch.sh").write_text("#!/bin/sh\necho v2\n", encoding="utf-8")
  second = _fixture_commit(work, "v2")
  subprocess.run(
    ["git", "-C", str(work), "push", "-q", str(bare), "main"], check=True,
  )

  commit = asyncio.run(fetch_app_commit(installed, "main"))
  candidate = read_git_install_candidate(
    installed, commit, "https://example.invalid/mobius.json", strict=True,
  )

  assert candidate.commit == second
  assert candidate.manifest["version"] == "2.0.0"
  assert candidate.runtime_tree == {
    "index.jsx": JSX.replace("ok", "from one git commit").encode(),
    "cards.js": b"export const cards = ['v2']",
    "fetch.sh": b"#!/bin/sh\necho v2\n",
  }
  assert app_git.head_sha(installed, "main") == first
  assert app_git.head_sha(installed, "upstream") == first


def test_update_check_unchanged_upstream_is_false(
  client, auth, bypass_url_validation,
):
  """Byte-identical upstream → update_available is a real False, not null."""
  base = "https://uc-unchanged.test/repo/"
  m = {**MANIFEST_NEWS, "id": "uc-unchanged"}
  r1 = _install_v1(client, auth, base, m, JSX)
  assert r1.status_code == 201, r1.text
  app_id = r1.json()["id"]

  res = _update_check(client, auth, base, app_id, m, JSX)
  assert res.status_code == 200, res.text
  payload = res.json()
  assert payload["update_available"] is False
  assert payload["pending_update_state"] == "none"
  assert payload["needs_resolution"] is False
  assert payload["upstream_version"] == "1.0.0"
  assert payload["local_version"] == "1.0.0"
  assert payload["installed_source_revision"]
  assert len(payload["candidate_source_digest"]) == 64
  assert payload["checked_at"]


def test_update_check_uses_identity_matched_live_candidate_for_pinned_install(
  client, auth, bypass_url_validation,
):
  """A pinned provenance URL must not hide a newer catalog candidate."""
  pinned_base = (
    "https://raw.githubusercontent.com/mobius-os/app-pinned/"
    "1111111111111111111111111111111111111111/"
  )
  live_base = (
    "https://raw.githubusercontent.com/mobius-os/app-pinned/main/"
  )
  manifest_v1 = {**MANIFEST_NEWS, "id": "uc-pinned", "version": "1.0.0"}
  # Model a migrated local baseline; clone correctness has its own real-Git test.
  with patch("app.install._derive_repo_ref", return_value=None):
    installed = _install_v1(client, auth, pinned_base, manifest_v1, JSX)
  assert installed.status_code == 201, installed.text

  manifest_v2 = {**manifest_v1, "version": "2.0.0"}
  response = _update_check(
    client,
    auth,
    live_base,
    installed.json()["id"],
    manifest_v2,
    JSX.replace("ok", "NEW RELEASE"),
    candidate_manifest_url=live_base + "mobius.json",
  )

  assert response.status_code == 200, response.text
  assert response.json()["update_available"] is True
  assert response.json()["upstream_version"] == "2.0.0"


@pytest.mark.parametrize("route", ["update-check", "update-candidate-preview"])
def test_update_discovery_resolves_identity_off_the_event_loop(
  client, auth, bypass_url_validation, route,
):
  """Its database (and legacy Git origin) reads never block the loop."""
  base = "https://uc-off-loop.test/repo/"
  manifest = {**MANIFEST_NEWS, "id": "uc-off-loop"}
  installed = _install_v1(client, auth, base, manifest, JSX)
  assert installed.status_code == 201, installed.text
  on_loop = []
  resolve = install.resolve_update_row

  def recording_resolve(*args, **kwargs):
    try:
      asyncio.get_running_loop()
      on_loop.append(True)
    except RuntimeError:
      on_loop.append(False)
    return resolve(*args, **kwargs)

  with _git_update_source(_git_candidate(manifest, JSX)), patch(
    "app.install.resolve_update_row", recording_resolve,
  ):
    response = client.get(
      f"/api/apps/{installed.json()['id']}/{route}", headers=auth,
    )
  assert response.status_code == 200, response.text
  assert on_loop == [False]


def test_update_check_ignores_candidate_from_different_package(
  client, auth, bypass_url_validation,
):
  pinned_base = (
    "https://raw.githubusercontent.com/mobius-os/app-pinned/"
    "1111111111111111111111111111111111111111/"
  )
  other_base = "https://raw.githubusercontent.com/mobius-os/app-other/main/"
  manifest = {**MANIFEST_NEWS, "id": "uc-pinned"}
  # Model a migrated local baseline; clone correctness has its own real-Git test.
  with patch("app.install._derive_repo_ref", return_value=None):
    installed = _install_v1(client, auth, pinned_base, manifest, JSX)
  assert installed.status_code == 201, installed.text

  response = _update_check(
    client,
    auth,
    other_base,
    installed.json()["id"],
    manifest,
    JSX,
    candidate_manifest_url=other_base + "mobius.json",
  )

  assert response.status_code == 200, response.text
  assert response.json()["update_available"] is None
  assert response.json()["upstream_version"] is None


def test_update_check_degrades_cross_owner_predecessor_to_unknown(
  client, auth, bypass_url_validation,
):
  pinned_base = (
    "https://raw.githubusercontent.com/mobius-os/app-pinned/"
    "1111111111111111111111111111111111111111/"
  )
  live_base = "https://raw.githubusercontent.com/mobius-os/app-renamed/main/"
  manifest = {**MANIFEST_NEWS, "id": "uc-pinned"}
  # Model a migrated local baseline; clone correctness has its own real-Git test.
  with patch("app.install._derive_repo_ref", return_value=None):
    installed = _install_v1(client, auth, pinned_base, manifest, JSX)
  assert installed.status_code == 201, installed.text

  candidate = {
    **manifest,
    "id": "uc-renamed",
    "previous_id": "uc-pinned",
    "previous_manifest_url": (
      "https://raw.githubusercontent.com/other-owner/app-pinned/"
      "main/mobius.json"
    ),
  }
  response = _update_check(
    client,
    auth,
    live_base,
    installed.json()["id"],
    candidate,
    JSX,
    candidate_manifest_url=live_base + "mobius.json",
  )

  assert response.status_code == 200, response.text
  assert response.json()["update_available"] is None
  assert response.json()["upstream_version"] is None


@pytest.mark.parametrize("recorded_manifest", [None, b"invalid recorded JSON"])
def test_update_check_final_fence_preserves_concurrent_pending_conflict(
  client, auth, bypass_url_validation, monkeypatch, recorded_manifest,
):
  """A conflict receipt created during fetch wins over the stale comparison.

  The DB snapshot intentionally remains on v1 while the simulated concurrent
  installer advances the locked repo ref to v2 and journals its receipt. Without
  the final identity fence, comparing the just-fetched v2 bytes to that v2 ref
  returns False and overwrites the App Store's already-observed blocked state.
  """
  from app import install

  base = "https://uc-race.test/repo/"
  manifest_v1 = {**MANIFEST_NEWS, "id": "uc-race"}
  installed = _install_v1(client, auth, base, manifest_v1, JSX_MULTI)
  assert installed.status_code == 201, installed.text
  app_id = installed.json()["id"]
  repo = Path(get_settings().data_dir) / "apps" / "uc-race"

  local = JSX_MULTI.replace("ORIGINAL TITLE", "LOCAL TITLE")
  (repo / "index.jsx").write_text(local)
  assert app_git.commit_local(repo, "local edit before raced update")
  upstream_v2 = JSX_MULTI.replace("ORIGINAL TITLE", "UPSTREAM TITLE")
  manifest_v2 = {**manifest_v1, "version": "2.0.0"}

  def advance_during_fetch(_repo, _manifest_url, _source_identity, **_):
    recorded_tree = {"index.jsx": upstream_v2.encode()}
    if recorded_manifest is not None:
      recorded_tree["mobius.json"] = recorded_manifest
    current_upstream = app_git.record_upstream(
      repo,
      recorded_tree,
      base + "mobius.json",
      "2.0.0",
    )
    pending_update.stage_pending_conflict_update(
      repo,
      app_id=app_id,
      upstream_commit=current_upstream,
      manifest=manifest_v2,
      raw_base=base,
      capability_digest="test-capability-digest",
      candidate_digest="0" * 64,
    )
    return "f" * 40

  with _git_update_source(
    _git_candidate(manifest_v2, upstream_v2), fetch=advance_during_fetch,
  ):
    res = client.get(f"/api/apps/{app_id}/update-check", headers=auth)
  assert res.status_code == 200, res.text
  payload = res.json()
  assert payload["update_available"] is True
  assert payload["pending_update_state"] == "needs_resolution"
  assert payload["needs_resolution"] is True
  assert payload["upstream_version"] == "2.0.0"


def test_update_check_ignores_invalid_preview_metadata_but_install_rejects_it(
  client, auth, bypass_url_validation,
):
  """Unused preview metadata cannot hide source changes or permit installs."""
  base = "https://uc-nit.test/repo/"
  m = {**MANIFEST_NEWS, "id": "uc-nit"}
  r1 = _install_v1(client, auth, base, m, JSX)
  assert r1.status_code == 201, r1.text
  app_id = r1.json()["id"]

  # Upstream now carries a project-template preview with no source/builder.
  # This fails the full manifest contract but is otherwise fetch-shaped.
  bad_preview_manifest = {
    **m,
    "project_templates": [{
      "id": "doc",
      "name": "Doc",
      "previews": [{"id": "p", "name": "Preview"}],
    }],
  }
  # Same-bytes entry → a real False, never a null degrade.
  same = _update_check(client, auth, base, app_id, bad_preview_manifest, JSX)
  assert same.status_code == 200, same.text
  assert same.json()["update_available"] is False
  assert same.json()["upstream_version"] == "1.0.0"

  # Changed entry → a real True; the comparison ran despite the manifest nit.
  changed = _update_check(
    client, auth, base, app_id, bad_preview_manifest, JSX.replace("ok", "NEW"),
  )
  assert changed.status_code == 200, changed.text
  assert changed.json()["update_available"] is True

  from fastapi import HTTPException

  responses = _check_responses(base, bad_preview_manifest, JSX)
  with patch(
    "app.install.httpx.AsyncClient",
    side_effect=_fake_async_client(responses),
  ), _git_update_source(
    read_error=HTTPException(400, "previews[0].source is required"),
  ):
    preview = client.get(
      f"/api/apps/{app_id}/update-candidate-preview", headers=auth,
    )
    install = client.post("/api/apps/install", headers=auth, json={
      "manifest_url": base + "mobius.json",
    })
  assert preview.status_code == 400, preview.text
  assert install.status_code == 400, install.text
  assert "previews[0].source" in preview.json()["detail"]
  assert "previews[0].source" in install.json()["detail"]


@pytest.mark.parametrize("invalid", [
  None, [], "manifest", 1,
  {"id": None}, {"id": []}, {"version": {}},
  {"entry": "other.jsx"}, {"entry": "../index.jsx"},
  {"source_files": "utils.js"}, {"source_files": [None]},
  {"source_files": ["https://other.test/utils.js"]},
  {"source_files": ["../utils.js"]},
  {"source_files": ["%2e%2e/utils.js"]},
  {"source_files": ["lib%2futils.js"]},
  {"source_files": ["index.jsx"]},
  {"source_files": [".gitignore"]},
  {"source_files": ["static/private.js"]},
  {"source_files": ["utils.js"] * 51},
  {"source_files": ["job.py"], "schedule": {"job": "job.py"}},
  {"schedule": []}, {"schedule": {"job": []}},
  {"schedule": {"job": "../job.py"}},
  {"previous_id": []}, {"previous_manifest_url": []},
  {"previous_id": "old-id", "previous_manifest_url": "http://other.test/"},
  {"package_id": {}}, {"moved_to": {}},
])
def test_discovery_rejects_malformed_identity_and_source(invalid):
  from fastapi import HTTPException
  from app import install

  manifest = {**MANIFEST_NEWS, **invalid} if isinstance(invalid, dict) else invalid
  with pytest.raises(HTTPException) as exc:
    install._validate_discovery_manifest(manifest)
  assert exc.value.status_code == 400


@pytest.mark.parametrize("invalid", [
  [], {"id": None}, {"version": {}}, {"source_files": ["../private.js"]},
  {"previous_id": "old-id", "previous_manifest_url": []},
])
def test_update_check_malformed_candidate_degrades_to_unknown(
  client, auth, bypass_url_validation, invalid,
):
  base = "https://invalid-candidate.test/repo/"
  manifest = {**MANIFEST_NEWS, "id": "uc-malformed"}
  installed = _install_v1(client, auth, base, manifest, JSX)
  assert installed.status_code == 201, installed.text
  candidate = {**manifest, **invalid} if isinstance(invalid, dict) else invalid
  with _git_update_source(
    read_error=ValueError(f"invalid candidate: {candidate!r}"),
  ):
    response = client.get(
      f"/api/apps/{installed.json()['id']}/update-check",
      headers=auth,
      params={"manifest_url": base + "mobius.json"},
    )
  assert response.status_code == 200, response.text
  assert response.json()["update_available"] is None
  assert response.json()["upstream_version"] is None


def test_update_check_highlights_widening_without_applying_the_release(
  client, auth, bypass_url_validation,
):
  base = "https://uc-access-change.test/repo/"
  manifest = {**MANIFEST_NEWS, "id": "uc-access-change"}
  installed = _install_v1(client, auth, base, manifest, JSX)
  assert installed.status_code == 201, installed.text
  app_id = installed.json()["id"]

  proposed = {
    **manifest, "version": "2.0.0",
    "permissions": {**manifest.get("permissions", {}), "chat_log_access": "summary"},
  }
  response = _update_check(client, auth, base, app_id, proposed, JSX)
  assert response.status_code == 200, response.text
  assert response.json()["update_available"] is True
  assert response.json()["access_change"] == "widens"

  current = client.get(f"/api/apps/{app_id}", headers=auth).json()
  assert current["version"] == manifest["version"]
  assert current["chat_log_access"] != "summary"


def test_update_check_version_unchanged_content_changed_is_true(
  client, auth, bypass_url_validation,
):
  """The whole point: version string identical, content changed → True."""
  base = "https://uc-samever.test/repo/"
  m = {**MANIFEST_NEWS, "id": "uc-samever"}
  r1 = _install_v1(client, auth, base, m, JSX)
  assert r1.status_code == 201, r1.text
  app_id = r1.json()["id"]

  # Same manifest (same version "1.0.0"), different entry bytes.
  res = _update_check(
    client, auth, base, app_id, m, JSX.replace("ok", "SILENT PUSH"),
  )
  assert res.status_code == 200, res.text
  payload = res.json()
  assert payload["update_available"] is True
  assert payload["upstream_version"] == payload["local_version"] == "1.0.0"
  assert payload["access_change"] == "unchanged"


def test_update_check_added_file_is_true(
  client, auth, bypass_url_validation,
):
  """A new source_files sibling upstream → update_available True."""
  base = "https://uc-added.test/repo/"
  m = {**MANIFEST_NEWS, "id": "uc-added"}
  r1 = _install_v1(client, auth, base, m, JSX)
  assert r1.status_code == 201, r1.text
  app_id = r1.json()["id"]

  m2 = {**m, "source_files": ["helper.js"]}
  res = _update_check(
    client, auth, base, app_id, m2, JSX,
    sources={"helper.js": b"export const x = 1\n"},
  )
  assert res.status_code == 200, res.text
  assert res.json()["update_available"] is True


def test_update_check_removed_file_is_true(
  client, auth, bypass_url_validation,
):
  """A source file dropped from the manifest upstream → update_available True."""
  base = "https://uc-removed.test/repo/"
  m1 = {**MANIFEST_NEWS, "id": "uc-removed", "source_files": ["helper.js"]}
  r1 = _install_with_sources(
    client, auth, base, m1, JSX, {"helper.js": b"export const x = 1\n"},
  )
  assert r1.status_code == 201, r1.text
  app_id = r1.json()["id"]

  # Upstream drops the sibling — same entry bytes, no more source_files.
  m2 = {**MANIFEST_NEWS, "id": "uc-removed"}
  res = _update_check(client, auth, base, app_id, m2, JSX)
  assert res.status_code == 200, res.text
  assert res.json()["update_available"] is True


def test_update_check_no_manifest_url_is_null(client, auth, db, tmp_path):
  """An app with no manifest_url can't be checked git-natively → null."""
  from app import models
  app = models.App(
    name="uc-nomani", description="", jsx_source="export default () => null",
    source_dir=str(tmp_path / "nomani"), slug="uc-nomani",
    manifest_url=None, version="3.0.0",
    cross_app_access="none", share_with_apps="none",
    offline_capable=False, manage_apps=False,
  )
  db.add(app)
  db.commit()

  res = client.get(f"/api/apps/{app.id}/update-check", headers=auth)
  assert res.status_code == 200, res.text
  payload = res.json()
  assert payload["update_available"] is None
  # Version still flows through as a display label, but cannot become a
  # substitute update signal when the source is unverifiable.
  assert payload["local_version"] == "3.0.0"
  assert payload["upstream_version"] is None
  assert payload["installed_source_revision"] is None
  assert payload["candidate_source_digest"] is None


def test_update_check_no_git_repo_is_null(client, auth, db, tmp_path):
  """A manifest_url'd app whose source_dir isn't a git repo → null."""
  from app import models
  plain = tmp_path / "norepo"
  plain.mkdir()
  app = models.App(
    name="uc-norepo", description="", jsx_source="export default () => null",
    source_dir=str(plain), slug="uc-norepo",
    manifest_url="https://uc-norepo.test/repo#manifest-id=uc-norepo",
    version="1.0.0",
    cross_app_access="none", share_with_apps="none",
    offline_capable=False, manage_apps=False,
  )
  db.add(app)
  db.commit()

  res = client.get(f"/api/apps/{app.id}/update-check", headers=auth)
  assert res.status_code == 200, res.text
  assert res.json()["update_available"] is None


def test_update_check_no_upstream_branch_is_null(client, auth, db, tmp_path):
  """A git repo with no recorded `upstream` branch → null (nothing to diff)."""
  from app import models
  repo = tmp_path / "bare-repo"
  repo.mkdir()
  subprocess.run(["git", "init", "-q", str(repo)], check=True)
  app = models.App(
    name="uc-noups", description="", jsx_source="export default () => null",
    source_dir=str(repo), slug="uc-noups",
    manifest_url="https://uc-noups.test/repo#manifest-id=uc-noups",
    version="1.0.0",
    cross_app_access="none", share_with_apps="none",
    offline_capable=False, manage_apps=False,
  )
  db.add(app)
  db.commit()

  res = client.get(f"/api/apps/{app.id}/update-check", headers=auth)
  assert res.status_code == 200, res.text
  assert res.json()["update_available"] is None


def test_update_check_network_failure_degrades_to_null(
  client, auth, bypass_url_validation,
):
  """An unreachable upstream is a 200 + null (store open must degrade)."""
  base = "https://uc-netfail.test/repo/"
  m = {**MANIFEST_NEWS, "id": "uc-netfail"}
  r1 = _install_v1(client, auth, base, m, JSX)
  assert r1.status_code == 201, r1.text
  app_id = r1.json()["id"]

  # A failed Git fetch degrades to unknown rather than breaking Store refresh.
  with _git_update_source(fetch=RuntimeError("synthetic origin outage")):
    res = client.get(f"/api/apps/{app_id}/update-check", headers=auth)
  assert res.status_code == 200, res.text
  assert res.json()["update_available"] is None


def test_update_check_releases_db_connection_before_remote_fetch(
  client, auth, bypass_url_validation,
):
  """A slow fan-out check must not pin one pooled connection per request."""
  from fastapi import HTTPException
  from app.database import checked_out_connections

  base = "https://uc-pool.test/repo/"
  manifest = {**MANIFEST_NEWS, "id": "uc-pool"}
  installed = _install_v1(client, auth, base, manifest, JSX)
  assert installed.status_code == 201, installed.text
  app_id = installed.json()["id"]

  baseline = checked_out_connections()

  entered = []

  def _slow_remote_fetch(_repo, _url, _source_identity, **_):
    entered.append(True)
    assert checked_out_connections() <= baseline, (
      "update-check kept its request DB connection checked out while "
      "starting remote work"
    )
    raise RuntimeError("synthetic upstream outage")

  with _git_update_source(fetch=_slow_remote_fetch):
    res = client.get(f"/api/apps/{app_id}/update-check", headers=auth)

  assert res.status_code == 200, res.text
  assert res.json()["update_available"] is None
  assert entered == [True], "The DB-release assertion must actually run"


def test_update_check_unknown_app_id_is_404(client, auth):
  """A genuinely invalid request keeps its normal HTTP error — not a degrade."""
  res = client.get("/api/apps/9999999/update-check", headers=auth)
  assert res.status_code == 404, res.text


def test_update_check_accepts_app_token_with_manage_apps_for_other_app(
  client, db, auth, bypass_url_validation,
):
  """A manage_apps token (the App Store) may check apps it manages."""
  base = "https://uc-manager.test/repo/"
  m = {**MANIFEST_NEWS, "id": "uc-manager-target"}
  r1 = _install_v1(client, auth, base, m, JSX)
  assert r1.status_code == 201, r1.text
  target_app_id = r1.json()["id"]

  manager_app_id = _seed_app_with_perms(
    db, perms_cross_write="none", manage_apps=True,
  )
  db.commit()
  token = mint_app_token(manager_app_id)

  res = _update_check(
    client, {"Authorization": f"Bearer {token}"}, base, target_app_id, m, JSX,
  )
  assert res.status_code == 200, res.text
  payload = res.json()
  assert payload["update_available"] is False
  assert payload["upstream_version"] == "1.0.0"


def test_static_only_store_reinstall_publishes_a_distinct_runtime(client, auth, db, bypass_url_validation):
  """Generated assets have their own publication identity, not the source SHA."""
  from app.applied_app_runtime import runtime_root

  base = "https://packages.test/x/runtime-static/main/"
  manifest = {
    "id": "runtime-static", "name": "Runtime static", "version": "1.0.0",
    "description": "Generated assets", "entry": "index.jsx", "permissions": {},
    "static_assets": {"asset.txt": "build/asset.txt"},
  }

  def install(content):
    responses = {
      base + "mobius.json": (200, json.dumps(manifest).encode()),
      base + "index.jsx": (200, JSX.encode()),
      base + "build/asset.txt": (200, content),
    }
    with patch("app.install.httpx.AsyncClient", side_effect=_fake_async_client(responses)):
      result = client.post("/api/apps/install", headers=auth,
                           json={"manifest_url": base + "mobius.json"})
    assert result.status_code == 201, result.text
    return result.json()["id"]

  app_id = install(b"first assets")
  row = db.get(models.App, app_id)
  first_runtime = runtime_root(row)
  first_source_tree = app_git.read_ref_tree(row.source_dir, row.source_commit)
  install(b"second assets")
  db.refresh(row)
  assert app_git.read_ref_tree(row.source_dir, row.source_commit) == first_source_tree
  assert runtime_root(row) != first_runtime
  assert (first_runtime / "static" / "asset.txt").read_bytes() == b"first assets"
  response = client.get(f"/app-assets/by-id/{app_id}/asset.txt")
  assert response.status_code == 200
  assert response.content == b"second assets"


def test_ordinary_store_source_apply_preserves_package_assets_and_runtime_manifest(client, auth, db, bypass_url_validation):
  from app.applied_app_runtime import runtime_root

  base = "https://packages.test/x/runtime-store-apply/main/"
  manifest = {
    "id": "runtime-store-apply", "name": "Runtime store apply", "version": "1.0.0",
    "description": "Generated assets", "entry": "index.jsx", "permissions": {},
    "static_assets": {"asset.txt": "build/asset.txt"},
  }
  responses = {
    base + "mobius.json": (200, json.dumps(manifest).encode()),
    base + "index.jsx": (200, JSX.encode()),
    base + "build/asset.txt": (200, b"accepted static"),
  }
  with patch("app.install.httpx.AsyncClient", side_effect=_fake_async_client(responses)):
    installed = client.post("/api/apps/install", headers=auth,
                            json={"manifest_url": base + "mobius.json"})
  assert installed.status_code == 201, installed.text
  row = db.get(models.App, installed.json()["id"])
  old_manifest = (runtime_root(row) / "mobius.json").read_bytes()
  source = Path(row.source_dir)
  (source / "index.jsx").write_text("export default () => <div>new code</div>")
  (source / "mobius.json").write_text(json.dumps({**manifest, "name": "Unaccepted metadata"}))
  (source / "static" / "asset.txt").write_text("draft static output")
  applied = client.post("/api/apps/apply", headers=auth, json={"source_dir": str(source)})
  assert applied.status_code == 200, applied.text
  db.refresh(row)
  assert (runtime_root(row) / "mobius.json").read_bytes() == old_manifest
  assert client.get(f"/app-assets/by-id/{row.id}/asset.txt").content == b"accepted static"


def _legacy_bridge_update_check(client, auth, db, owner):
  """Install a legacy bridge, attach its catalog origin, check an update."""
  base = "https://uc-legacy.test/repo/"
  m = {**MANIFEST_NEWS, "id": "uc-legacy"}
  r1 = _install_v1(client, auth, base, m, JSX)
  assert r1.status_code == 201, r1.text
  app_id = r1.json()["id"]
  row = db.query(models.App).filter(models.App.id == app_id).one()
  repo = row.source_dir
  # The migration records the app's root GitHub manifest identity.
  row.manifest_url = install._canonical_identity_key(
    f"https://raw.githubusercontent.com/{owner}/app-uc-legacy/main/mobius.json",
    "uc-legacy",
  )
  db.commit()
  assert "mobius.json" not in app_git.read_ref_tree(Path(repo), "upstream")

  unchanged = _update_check(
    client, auth, base, app_id, {**m, "version": "1.0.1"}, JSX,
  )
  # Without an origin there is no bridge to replace: compare code.
  assert unchanged.json()["update_available"] is False

  # The migration attaches the repository as origin.
  subprocess.run(
    ["git", "-C", repo, "remote", "add", "origin",
     f"https://github.com/{owner}/app-uc-legacy.git"],
    check=True,
  )
  res = _update_check(client, auth, base, app_id, {**m, "version": "1.0.1"}, JSX)
  assert res.status_code == 200, res.text
  return res.json()["update_available"]


def test_update_check_offers_manifest_only_release_over_legacy_baseline(
  client, auth, db, bypass_url_validation,
):
  """A trusted catalog bridge without mobius.json cannot hide a release.

  The legacy bridge records only code, so a release that changes nothing but
  the manifest (version, offline metadata) must still be offered once;
  installing it replaces the bridge with an exact package record.
  """
  assert _legacy_bridge_update_check(client, auth, db, "mobius-os") is True


def test_update_check_offers_only_bridges_install_can_replace(
  client, auth, db, bypass_url_validation,
):
  """An origin install cannot adopt keeps the code comparison.

  Install replaces a migration bridge only for a trusted catalog origin, so
  offering a manifest-only release elsewhere would be an Update that always
  fails and never goes away.
  """
  assert _legacy_bridge_update_check(client, auth, db, "example") is False



def _code_only_apply(client, auth, source: Path, marker: str):
  (source / "index.jsx").write_text(
    f"export default function App() {{ return <div>{marker}</div> }}\n"
  )
  return client.post(
    "/api/apps/apply", headers=auth, json={"source_dir": str(source)},
  )


def _install_git_store_app(client, auth, db, tmp_path, slug):
  """Install a Store app whose Git repository carries its mobius.json."""
  base = f"https://raw.githubusercontent.com/acme/{slug}/main/"
  manifest = {
    "id": slug, "name": "Git store app", "version": "1.0.0",
    "description": "Store package with a manifest", "entry": "index.jsx",
    "permissions": {"cross_app_access": "none", "share_with_apps": "none"},
  }
  work, bare, _ = _make_clone_fixture(tmp_path, JSX_MULTI, "")
  # Author formatting differs from install's own serialization on purpose.
  (work / "mobius.json").write_text(json.dumps(manifest, indent=4))
  _fixture_commit(work, "manifest")
  subprocess.run(
    ["git", "-C", str(work), "push", "-q", str(bare), "main"],
    check=True, env=app_git._git_env(work),
  )
  installed = _install_clone_fixture(
    client, auth, base, manifest, JSX_MULTI, "", bare,
  )
  assert installed.status_code == 201, installed.text
  source = Path(db.get(models.App, installed.json()["id"]).source_dir)
  assert "mobius.json" in app_git.read_ref_tree(source, app_git.LOCAL_BRANCH)
  return base, manifest, work, bare, source


def test_store_install_then_code_only_apply_does_not_warn(
  client, auth, db, tmp_path, bypass_url_validation,
):
  """An untouched Store manifest never reads as a dropped local edit."""
  *_, source = _install_git_store_app(client, auth, db, tmp_path, "quiet-store")

  applied = _code_only_apply(client, auth, source, "code only")

  assert applied.status_code == 200, applied.text
  assert applied.json()["warnings"] == []


def test_store_install_then_manifest_edit_apply_warns(
  client, auth, db, tmp_path, bypass_url_validation,
):
  """The same install path reports a real dropped manifest edit."""
  *_, source = _install_git_store_app(client, auth, db, tmp_path, "loud-store")
  local = json.loads((source / "mobius.json").read_text())
  (source / "mobius.json").write_text(json.dumps({**local, "version": "9.9.9"}))

  applied = _code_only_apply(client, auth, source, "code and manifest")

  assert applied.status_code == 200, applied.text
  assert applied.json()["warnings"] == [
    app_apply.STORE_LOCAL_PACKAGE_DIVERGED
  ]


def test_store_merge_replay_then_code_only_apply_does_not_warn(
  client, auth, db, tmp_path, bypass_url_validation,
):
  """A merged Store update without manifest edits stays quiet on apply."""
  base, manifest, work, bare, source = _install_git_store_app(
    client, auth, db, tmp_path, "quiet-merge",
  )
  (source / "index.jsx").write_text(
    JSX_MULTI.replace("ORIGINAL TITLE", "LOCAL TITLE"),
  )
  next_manifest = {**manifest, "version": "2.0.0"}
  jsx_v2 = JSX_MULTI.replace("ORIGINAL FOOTER", "UPSTREAM FOOTER")
  (work / "mobius.json").write_text(json.dumps(next_manifest, indent=4))
  _push_clone_fixture(work, bare, jsx_v2, "")
  updated = _install_clone_fixture(
    client, auth, base, next_manifest, jsx_v2, "", bare,
  )
  assert updated.status_code == 201, updated.text
  assert updated.json()["divergence"] == "clean_merge"
  from app.applied_app_runtime import runtime_root
  row = db.get(models.App, updated.json()["id"])
  db.refresh(row)
  accepted = json.loads((runtime_root(row) / "mobius.json").read_text())
  assert accepted["version"] == "2.0.0"

  applied = client.post(
    "/api/apps/apply", headers=auth, json={"source_dir": str(source)},
  )

  assert applied.status_code == 200, applied.text
  assert applied.json()["warnings"] == []


@pytest.mark.parametrize("state", ["unchanged", "changed", "missing-entry"])
def test_update_check_modern_package_never_materializes_recorded_tree(
  client, auth, bypass_url_validation, monkeypatch, state,
):
  """The real route streams modern baselines and fails closed on missing input."""
  base = "https://uc-streamed.test/repo/"
  manifest = {
    "id": "uc-streamed", "name": "Streamed", "version": "1.0.0",
    "description": "Complete recorded package", "entry": "index.jsx",
  }
  installed = _install_v1(client, auth, base, manifest, JSX)
  assert installed.status_code == 201, installed.text
  repo = Path(get_settings().data_dir) / "apps" / manifest["id"]
  recorded_tree = {
    "mobius.json": json.dumps(manifest).encode(),
    "index.jsx": JSX.encode(),
    "undeclared.bin": b"\x00\xff" * 100000,
  }
  if state == "missing-entry":
    recorded_tree.pop("index.jsx")
  app_git.record_upstream(repo, recorded_tree, base + "mobius.json", "1.0.0")

  def forbidden(*args, **kwargs):
    pytest.fail("A modern recorded package must not materialize its full tree")

  monkeypatch.setattr(app_git, "read_ref_tree", forbidden)
  incoming = JSX.replace("ok", "changed") if state == "changed" else JSX
  response = _update_check(
    client, auth, base, installed.json()["id"], manifest, incoming,
  )
  assert response.status_code == 200, response.text
  expected = None if state == "missing-entry" else state == "changed"
  assert response.json()["update_available"] is expected


@pytest.mark.parametrize("git_path", [".git/config", "lib/.GIT/hooks/post-checkout"])
def test_install_rejects_source_files_inside_git_metadata(
  client, auth, bypass_url_validation, git_path,
):
  """Git refuses to track paths inside `.git`, so such a package can never
  install. The manifest check names the problem instead of the install
  failing later inside Git with an unexplained 500."""
  base = "https://git-metadata.test/repo/"
  manifest = {
    **MANIFEST_MULTI, "id": "git-metadata-app",
    "source_files": ["cards.js", git_path],
  }
  r = _install_multi(client, auth, base, manifest, JSX_IMPORTS_CARDS, CARDS_V1)
  assert r.status_code == 400, r.text
  assert "`.git` directory" in r.json()["detail"]
  data_dir = Path(get_settings().data_dir)
  assert not (data_dir / "apps" / "git-metadata-app").exists()


@pytest.mark.parametrize("route", ["update-check", "update-candidate-preview"])
def test_update_discovery_preserves_stored_address_binding(
  client, auth, tmp_path, bypass_url_validation, route,
):
  manifest = {
    "id": "bound-update", "name": "Bound update", "version": "1.0.0",
    "description": "Binding", "entry": "index.jsx", "source_files": ["cards.js"],
  }
  base, work, bare, app_id, _ = _install_readme_fixture(
    client, auth, tmp_path, manifest["id"], manifest,
  )
  _publish_clone_files(work, bare, {"mobius.json": json.dumps({**manifest, "version": "2.0.0"})})
  with patch("app.install._derive_repo_ref", return_value=(bare.as_uri(), "main")):
    response = client.get(f"/api/apps/{app_id}/{route}", headers=auth, params={
      "manifest_url": base.rstrip("/") + "#manifest-id=another-app",
    })
  if route == "update-check":
    assert response.status_code == 200, response.text
    assert response.json()["update_available"] is None
    rejection = response.json()["candidate_rejected"]
  else:
    assert response.status_code == 409, response.text
    rejection = response.json()["detail"]
  assert rejection["code"] == "identity_mismatch"
  assert "another-app" in rejection["message"]


@pytest.mark.parametrize("route", ["update-check", "update-candidate-preview"])
def test_update_discovery_fallback_follows_package_id_across_id_change(
  client, auth, tmp_path, bypass_url_validation, route,
):
  """A package_id app keeps update discovery after renaming its manifest id."""
  manifest = {
    "id": "pkg-update", "name": "Package update", "version": "1.0.0",
    "description": "Binding", "entry": "index.jsx", "source_files": ["cards.js"],
    "package_id": "urn:uuid:3b7f0f8e-2d1c-5a7e-9a4b-0c6d2e1f8a90",
  }
  base = "https://pkg-update.test/repo/"
  work, bare, _ = _make_clone_fixture(tmp_path, CLONE_INDEX_V1, CLONE_CARDS_V1)
  _publish_clone_files(work, bare, {"mobius.json": json.dumps(manifest)})
  installed = _install_clone_fixture(
    client, auth, base, manifest, CLONE_INDEX_V1, CLONE_CARDS_V1, bare,
    include_source_file=True,
  )
  assert installed.status_code == 201, installed.text
  app_id = installed.json()["id"]
  renamed = {**manifest, "id": "pkg-update-renamed", "version": "2.0.0"}
  _publish_clone_files(work, bare, {"mobius.json": json.dumps(renamed)})
  with patch("app.install._derive_repo_ref", return_value=(bare.as_uri(), "main")):
    response = client.get(f"/api/apps/{app_id}/{route}", headers=auth)
  assert response.status_code == 200, response.text
  if route == "update-check":
    assert response.json()["update_available"] is True
  else:
    assert response.json()["upstream_commit"]


@pytest.mark.parametrize("route", ["update-check", "update-candidate-preview"])
def test_update_discovery_explicit_stored_address_follows_package_id(
  client, auth, tmp_path, bypass_url_validation, route,
):
  """The row's own address finds its package after a manifest id rename."""
  manifest = {
    "id": "pkg-explicit", "name": "Package explicit", "version": "1.0.0",
    "description": "Binding", "entry": "index.jsx", "source_files": ["cards.js"],
    "package_id": "urn:uuid:9d4e2b1a-6c3f-5d8e-a2b7-1f0e9c8d7b6a",
  }
  base = "https://pkg-explicit.test/repo/"
  work, bare, _ = _make_clone_fixture(tmp_path, CLONE_INDEX_V1, CLONE_CARDS_V1)
  _publish_clone_files(work, bare, {"mobius.json": json.dumps(manifest)})
  installed = _install_clone_fixture(
    client, auth, base, manifest, CLONE_INDEX_V1, CLONE_CARDS_V1, bare,
    include_source_file=True,
  )
  assert installed.status_code == 201, installed.text
  renamed = {**manifest, "id": "pkg-explicit-renamed", "version": "2.0.0"}
  _publish_clone_files(work, bare, {"mobius.json": json.dumps(renamed)})
  with patch("app.install._derive_repo_ref", return_value=(bare.as_uri(), "main")):
    response = client.get(
      f"/api/apps/{installed.json()['id']}/{route}", headers=auth,
      params={"manifest_url": installed.json()["manifest_url"]},
    )
  assert response.status_code == 200, response.text
  if route == "update-check":
    assert response.json()["update_available"] is True
  else:
    assert response.json()["upstream_commit"]


@pytest.mark.parametrize("route", ["update-check", "update-candidate-preview"])
@pytest.mark.parametrize("candidate_package_id", [None, "urn:uuid:another-package"])
@pytest.mark.parametrize("catalog_address", [False, True])
def test_update_discovery_never_offers_what_install_refuses(
  client, auth, tmp_path, bypass_url_validation, route, candidate_package_id,
  catalog_address,
):
  """With or without a catalog address, discovery applies install's package rule."""
  manifest = {
    "id": "pkg-strict", "name": "Package strict", "version": "1.0.0",
    "description": "Binding", "entry": "index.jsx", "source_files": ["cards.js"],
    "package_id": "urn:uuid:7a1c3e5f-2b4d-5f6a-8c9e-0d1f2a3b4c5d",
  }
  base = "https://pkg-strict.test/repo/"
  work, bare, _ = _make_clone_fixture(tmp_path, CLONE_INDEX_V1, CLONE_CARDS_V1)
  _publish_clone_files(work, bare, {"mobius.json": json.dumps(manifest)})
  installed = _install_clone_fixture(
    client, auth, base, manifest, CLONE_INDEX_V1, CLONE_CARDS_V1, bare,
    include_source_file=True,
  )
  assert installed.status_code == 201, installed.text
  republished = {**manifest, "version": "2.0.0"}
  republished.pop("package_id")
  if candidate_package_id:
    republished["package_id"] = candidate_package_id
  _publish_clone_files(work, bare, {"mobius.json": json.dumps(republished)})
  params = {"manifest_url": base + "mobius.json"} if catalog_address else {}
  with patch("app.install._derive_repo_ref", return_value=(bare.as_uri(), "main")):
    response = client.get(
      f"/api/apps/{installed.json()['id']}/{route}", headers=auth, params=params,
    )
  if route == "update-check":
    assert response.status_code == 200, response.text
    assert response.json()["update_available"] is None
    rejection = response.json()["candidate_rejected"]
  else:
    assert response.status_code == 409, response.text
    rejection = response.json()["detail"]
  assert rejection["code"] == "identity_mismatch"
  assert "permanent package identity" in rejection["message"].lower()


def test_reviewed_update_applies_package_id_rename_through_stored_address(
  client, auth, db, tmp_path, bypass_url_validation,
):
  """An update offered after an id rename can also be applied by address."""
  manifest = {
    "id": "pkg-apply", "name": "Package apply", "version": "1.0.0",
    "description": "Binding", "entry": "index.jsx", "source_files": ["cards.js"],
    "package_id": "urn:uuid:5c2a7d1e-8f3b-5e6a-b1c4-7d9e0f2a3b4c",
  }
  base = "https://pkg-apply.test/repo/"
  work, bare, _ = _make_clone_fixture(tmp_path, CLONE_INDEX_V1, CLONE_CARDS_V1)
  _publish_clone_files(work, bare, {"mobius.json": json.dumps(manifest)})
  installed = _install_clone_fixture(
    client, auth, base, manifest, CLONE_INDEX_V1, CLONE_CARDS_V1, bare,
    include_source_file=True,
  )
  assert installed.status_code == 201, installed.text
  app_id = installed.json()["id"]
  stored_address = db.get(models.App, app_id).manifest_url
  assert stored_address == base.rstrip("/") + "#manifest-id=pkg-apply"
  renamed = {**manifest, "id": "pkg-apply-renamed", "version": "2.0.0"}
  _publish_clone_files(work, bare, {"mobius.json": json.dumps(renamed)})

  with patch("app.install._derive_repo_ref", return_value=(bare.as_uri(), "main")):
    preview = client.get(
      f"/api/apps/{app_id}/update-candidate-preview", headers=auth,
    )
  assert preview.status_code == 200, preview.text
  with patch("app.install.httpx.AsyncClient"):
    applied = client.post("/api/apps/install", headers=auth, json={
      "manifest_url": stored_address,
      "reviewed_source_digest": preview.json()["source_digest"],
      "update_app_id": app_id,
      "reviewed_upstream_commit": preview.json()["upstream_commit"],
    })

  assert applied.status_code == 201, applied.text
  assert applied.json()["id"] == app_id
  assert applied.json()["version"] == "2.0.0"


@pytest.mark.parametrize("manifest_id,previous_id,allowed", [
  ("current", None, True), ("renamed", "current", True), ("other", None, False),
])
def test_stored_address_binding_accepts_only_the_package_or_its_predecessor(
  manifest_id, previous_id, allowed,
):
  from app.manifest_identity import require_bound_manifest

  manifest = {"id": manifest_id, "previous_id": previous_id}
  if allowed:
    require_bound_manifest(manifest, "current")
  else:
    with pytest.raises(ValueError, match="no longer"):
      require_bound_manifest(manifest, "current")


def test_stored_address_binding_accepts_the_rows_package_id():
  from app.manifest_identity import require_bound_manifest

  manifest = {"id": "renamed", "package_id": "urn:uuid:p"}
  require_bound_manifest(manifest, "current", "urn:uuid:p")
  with pytest.raises(ValueError, match="identity changed"):
    require_bound_manifest(manifest, "current", "urn:uuid:other")
  with pytest.raises(ValueError, match="requires its permanent package"):
    require_bound_manifest({"id": "current"}, "current", "urn:uuid:p")
  with pytest.raises(ValueError, match="no longer"):
    require_bound_manifest(manifest, "current")


@pytest.mark.parametrize("reference,bypass_scan", [
  ("import(`./helper.js`)", False),
  ("new URL('./helper.js', import.meta.url)", False),
  ("import(`./helper.js`)", True),
])
def test_update_does_not_keep_an_undeclared_runtime_dependency(
  client, auth, tmp_path, bypass_url_validation, reference, bypass_scan,
):
  manifest = {
    "id": "runtime-dependency", "name": "Runtime dependency", "version": "1.0.0",
    "description": "Dependency conflict", "entry": "index.jsx",
    "source_files": ["cards.js"],
  }
  index = CLONE_INDEX_V1 + "\nexport const dependency = " + reference + ";\n"
  base, work, bare, app_id, source_dir = _install_readme_fixture(
    client, auth, tmp_path, manifest["id"], manifest,
    {"index.jsx": index, "helper.js": "export const helper = 'HELPER_V1';\n"},
  )
  local = "export const helper = 'HELPER_LOCAL';\n"
  (source_dir / "helper.js").write_text(local)
  _publish_clone_files(work, bare, {
    "mobius.json": json.dumps({**manifest, "version": "2.0.0"}),
    "index.jsx": index.replace("TITLE_V1", "TITLE_V2"),
    "helper.js": "export const helper = 'HELPER_UPSTREAM';\n",
  })
  if bypass_scan:
    # Even if the static scanner misses a dependency, real bundler inputs
    # prevent dropping upstream edits to it.
    with patch("app.install._source_completeness", return_value=install.SourceCheckResult()):
      updated = _press_reviewed_update(client, auth, app_id, bare, base + "mobius.json")
  else:
    updated = _press_reviewed_update(client, auth, app_id, bare, base + "mobius.json")
  assert updated.status_code == 201, updated.text
  assert updated.json()["mode"] == "conflict"
  assert (source_dir / "helper.js").read_text() == local
  assert "TITLE_V1" in (source_dir / "index.jsx").read_text()


def test_committed_resolution_keeps_late_edits_outside_the_package(
  client, auth, tmp_path, bypass_url_validation,
):
  manifest = {
    "id": "late-ancillary", "name": "Late ancillary", "version": "1.0.0",
    "description": "Resolution", "entry": "index.jsx", "source_files": ["cards.js"],
  }
  base, work, bare, app_id, app_dir = _install_readme_fixture(
    client, auth, tmp_path, manifest["id"], manifest,
  )
  (app_dir / "index.jsx").write_text(CLONE_INDEX_V1.replace("TITLE_V1", "LOCAL_TITLE"))
  _publish_clone_files(work, bare, {
    "mobius.json": json.dumps({**manifest, "version": "2.0.0"}),
    "index.jsx": CLONE_INDEX_V1.replace("TITLE_V1", "UPSTREAM_TITLE"),
  })
  parked = _press_reviewed_update(client, auth, app_id, bare, base + "mobius.json")
  assert parked.json()["mode"] == "conflict", parked.text
  opened = client.post(f"/api/apps/{app_id}/conflict-resolver-chat", headers=auth)
  assert opened.status_code == 200, opened.text
  checkout = pending_update.pending_update_worktree(app_dir)
  _resolve_in(checkout, {
    "index.jsx": CLONE_INDEX_V1.replace("TITLE_V1", "RESOLVED_TITLE"),
    "README.md": "resolution\n",
  })
  (app_dir / "README.md").write_text("late local\n")
  finished = _press_reviewed_update(client, auth, app_id, bare, base + "mobius.json")
  assert finished.status_code == 201, finished.text
  assert "README.md" in finished.json()["reconciliation"]["kept_local_paths"]
  assert (app_dir / "README.md").read_text() == "late local\n"
  assert "RESOLVED_TITLE" in (app_dir / "index.jsx").read_text()
  assert not checkout.exists()


@pytest.mark.parametrize("installed", [False, True])
def test_stored_address_follows_only_an_installed_permanent_package(
  client, auth, bypass_url_validation, installed,
):
  base = "https://raw.githubusercontent.com/alice/app-rename/main/"
  manifest = _simple_manifest("before-rename")
  manifest["package_id"] = "urn:uuid:9e136d55-9631-585a-aa75-a745a5dc8f2e"
  responses = {
    base + "mobius.json": (200, json.dumps(manifest).encode()),
    base + "index.jsx": (200, JSX.encode()),
    "https://api.github.com/repos/alice/app-rename": (
      200, json.dumps({"id": 100, "full_name": "alice/app-rename"}).encode(),
    ),
  }
  with patch("app.install.httpx.AsyncClient", side_effect=_fake_async_client(responses)), patch(
    "app.install._derive_repo_ref", return_value=None,
  ):
    if installed:
      first = client.post("/api/apps/install", headers=auth, json={
        "manifest_url": base + "mobius.json",
      })
      assert first.status_code == 201, first.text
    renamed = {**manifest, "id": "after-rename", "version": "2.0.0"}
    responses[base + "mobius.json"] = (200, json.dumps(renamed).encode())
    address = base.rstrip("/") + "#manifest-id=before-rename"
    preview = client.post("/api/apps/preview", headers=auth, json={
      "manifest_url": address,
    })
    assert preview.status_code == (200 if installed else 409), preview.text
    result = client.post("/api/apps/install", headers=auth, json={
      "manifest_url": address,
    })
  if installed:
    assert result.status_code == 201, result.text
    assert result.json()["id"] == first.json()["id"]
  else:
    assert result.status_code == 409, result.text


@pytest.mark.asyncio
async def test_ancillary_build_never_materializes_undeclared_parent_paths(tmp_path):
  import tempfile

  manifest = _simple_manifest("safe-bundle")
  index = JSX
  tree = {
    "index.jsx": index.encode(), "../escaped.js": b"must not escape",
    "helper.js": b"export default 1",
  }
  temporary_directory = tempfile.TemporaryDirectory
  with patch("app.install.tempfile.TemporaryDirectory", side_effect=lambda **kw:
    temporary_directory(dir=tmp_path, **kw)
  ), patch("app.install._source_completeness", return_value=install.SourceCheckResult()):
    complete = await install._kept_local_bundle_unchanged(
      tree, manifest, {}, {}, ["helper.js"],
    )
  # Unsafe paths fail closed before either build can escape its root.
  assert not complete
  assert not (tmp_path / "escaped.js").exists()


def test_nonstandard_manifest_filename_preserves_package_source_identity(
  client, auth, db, bypass_url_validation,
):
  manifest_url = "https://custom-manifest.test/package/app.json"
  manifest = _simple_manifest("custom-manifest")
  manifest["package_id"] = "urn:uuid:9e136d55-9631-585a-aa75-a745a5dc8f2e"
  responses = {
    manifest_url: (200, json.dumps(manifest).encode()),
    "https://custom-manifest.test/package/index.jsx": (200, JSX.encode()),
  }
  with patch("app.install.httpx.AsyncClient", side_effect=_fake_async_client(responses)):
    first = client.post("/api/apps/install", headers=auth, json={
      "manifest_url": manifest_url,
    })
    assert first.status_code == 201, first.text
    app_id = first.json()["id"]
    original_identity = db.get(models.App, app_id).source_identity
    expected = "url:" + hashlib.sha256(manifest_url.encode()).hexdigest()
    assert original_identity == expected
    responses[manifest_url] = (200, json.dumps({**manifest, "version": "2.0.0"}).encode())
    updated = client.post("/api/apps/install", headers=auth, json={
      "manifest_url": manifest_url,
    })
    assert updated.status_code == 201, updated.text
    assert updated.json()["id"] == app_id
    assert updated.json()["version"] == "2.0.0"


def test_fetch_install_accepts_interpolated_module_url(
  client, auth, bypass_url_validation,
):
  base = "https://interpolated-url.test/package/"
  manifest = _simple_manifest("interpolated-url")
  source = JSX + (
    "\nconst x = 'icon';"
    " export const image = new URL(`./a/${x}.png`, import.meta.url);"
  )
  responses = {
    base + "mobius.json": (200, json.dumps(manifest).encode()),
    base + "index.jsx": (200, source.encode()),
  }
  with patch("app.install.httpx.AsyncClient", side_effect=_fake_async_client(responses)):
    installed = client.post("/api/apps/install", headers=auth, json={
      "manifest_url": base + "mobius.json",
    })
  assert installed.status_code == 201, installed.text


@pytest.mark.parametrize("shadow", ["extension", "package-main"])
def test_update_shadowing_outside_declared_package_requires_resolver(
  client, auth, tmp_path, bypass_url_validation, shadow,
):
  manifest = {
    "id": "shadowing", "name": "Shadowing", "version": "1.0.0",
    "description": "Dependency conflict", "entry": "index.jsx",
    "source_files": ["cards.js"],
  }
  if shadow == "extension":
    manifest["source_files"].append("util.jsx")
    index = CLONE_INDEX_V1 + "\nimport util from './util'; export const u = util;\n"
    files = {
      "index.jsx": index, "util.jsx": "export default 'DECLARED';\n",
      "util.ts": "export default 'BASE';\n",
    }
    path, local, upstream = "util.ts", "export default 'LOCAL';\n", "export default 'UPSTREAM';\n"
  else:
    manifest["source_files"].extend(["lib/index.js", "lib/local.js", "lib/upstream.js"])
    index = CLONE_INDEX_V1 + "\nimport util from './lib'; export const u = util;\n"
    files = {
      "index.jsx": index, "lib/index.js": "export default 'BASE';\n",
      "lib/local.js": "export default 'LOCAL';\n",
      "lib/upstream.js": "export default 'UPSTREAM';\n",
      "lib/package.json": '{"main":"index.js"}',
    }
    path, local, upstream = "lib/package.json", '{"main":"local.js"}', '{"main":"upstream.js"}'
  base, work, bare, app_id, source_dir = _install_readme_fixture(
    client, auth, tmp_path, manifest["id"], manifest, files,
  )
  (source_dir / path).write_text(local)
  _publish_clone_files(work, bare, {
    "mobius.json": json.dumps({**manifest, "version": "2.0.0"}),
    "index.jsx": index.replace("TITLE_V1", "TITLE_V2"), path: upstream,
  })
  updated = _press_reviewed_update(client, auth, app_id, bare, base + "mobius.json")
  assert updated.status_code == 201, updated.text
  assert updated.json()["mode"] == "conflict"
  assert (source_dir / path).read_text() == local
  assert "TITLE_V1" in (source_dir / "index.jsx").read_text()


@pytest.mark.parametrize("busy_build", [1, 2])
def test_ancillary_build_slot_timeout_is_transient_not_a_conflict(
  client, auth, tmp_path, bypass_url_validation, busy_build,
):
  from app.build_admission import BuildLeaseUnavailable

  manifest = {**_simple_manifest("busy-build"), "source_files": ["cards.js"]}
  base, work, bare, app_id, source_dir = _install_readme_fixture(
    client, auth, tmp_path, manifest["id"], manifest,
  )
  (source_dir / "README.md").write_text("local\n")
  _publish_clone_files(work, bare, {
    "mobius.json": json.dumps({**manifest, "version": "2.0.0"}),
    "README.md": "upstream\n",
  })
  compile_jsx = install.compile_jsx
  builds = 0

  async def busy(*args, **kwargs):
    nonlocal builds
    builds += 1
    if builds == busy_build:
      raise BuildLeaseUnavailable("busy")
    return await compile_jsx(*args, **kwargs)

  with patch("app.install.compile_jsx", side_effect=busy):
    updated = _press_reviewed_update(client, auth, app_id, bare, base + "mobius.json")
  assert updated.status_code == 503, updated.text
  assert not pending_update.pending_conflict_update_receipt_present(source_dir)
  assert (source_dir / "README.md").read_text() == "local\n"
  retried = _press_reviewed_update(client, auth, app_id, bare, base + "mobius.json")
  assert retried.status_code == 201, retried.text
  assert retried.json()["mode"] == "update"


@pytest.mark.parametrize("operation", ["preview", "install"])
def test_stored_address_binding_does_not_borrow_another_installed_package(
  client, auth, bypass_url_validation, operation,
):
  base = "https://raw.githubusercontent.com/alice/bound-app/main/"
  other_base = "https://raw.githubusercontent.com/alice/other-app/main/"
  manifest = {**_simple_manifest("bound-app"), "package_id": "urn:uuid:9e136d55-9631-585a-aa75-a745a5dc8f2e"}
  other = {**_simple_manifest("other-app"), "package_id": "urn:uuid:9e136d55-9631-585a-aa75-a745a5dc8f2f"}
  responses = {
    base + "mobius.json": (200, json.dumps(manifest).encode()),
    other_base + "mobius.json": (200, json.dumps(other).encode()),
    base + "index.jsx": (200, JSX.encode()),
    other_base + "index.jsx": (200, JSX.encode()),
    "https://api.github.com/repos/alice/bound-app": (200, b'{"id":101,"full_name":"alice/bound-app"}'),
    "https://api.github.com/repos/alice/other-app": (200, b'{"id":102,"full_name":"alice/other-app"}'),
  }
  with patch("app.install.httpx.AsyncClient", side_effect=_fake_async_client(responses)), patch(
    "app.install._derive_repo_ref", return_value=None,
  ):
    for source in (base, other_base):
      installed = client.post("/api/apps/install", headers=auth, json={
        "manifest_url": source + "mobius.json",
      })
      assert installed.status_code == 201, installed.text
    responses[base + "mobius.json"] = (200, json.dumps(other).encode())
    result = client.post(f"/api/apps/{operation}", headers=auth, json={
      "manifest_url": base.rstrip("/") + "#manifest-id=bound-app",
    })
  assert result.status_code == 409, result.text


@pytest.mark.parametrize("operation", ["preview", "install"])
def test_live_row_wins_a_stored_address_shared_with_a_tombstone(
  client, auth, db, bypass_url_validation, operation,
):
  """The live app binds an address it shares with an earlier tombstone."""
  manifest = {**_simple_manifest("duplicate-proof"), "package_id": "app.example.duplicate"}
  base = "https://duplicate-proof.test/repo/"
  responses = {
    base + "mobius.json": (200, json.dumps(manifest).encode()),
    base + "index.jsx": (200, JSX.encode()),
  }
  shared = base.rstrip("/") + "#manifest-id=duplicate-proof"
  # The tombstone gets the lower id, so an unordered lookup could return it.
  old = models.App(
    name="Old duplicate", slug="old-duplicate",
    source_dir="/tmp/unused-duplicate-proof",
    manifest_url="https://elsewhere.test/repo#manifest-id=old-duplicate",
    deleted_at=datetime(2026, 1, 1, tzinfo=UTC),
  )
  db.add(old)
  db.commit()
  with patch("app.install.httpx.AsyncClient", side_effect=_fake_async_client(responses)):
    live = client.post("/api/apps/install", headers=auth, json={
      "manifest_url": base + "mobius.json",
    })
  assert live.status_code == 201, live.text
  assert live.json()["manifest_url"] == shared and live.json()["id"] > old.id
  old.manifest_url = shared
  db.commit()
  with patch("app.install.httpx.AsyncClient", side_effect=_fake_async_client(responses)):
    result = client.post(f"/api/apps/{operation}", headers=auth, json={
      "manifest_url": shared,
    })
  assert result.status_code in (200, 201), result.text
  if operation == "install":
    assert result.json()["id"] == live.json()["id"]


@pytest.mark.asyncio
async def test_ancillary_bundle_comparison_uses_same_root_and_upstream_deletions(tmp_path):
  manifest = _simple_manifest("compare-bundle")
  tree = {"index.jsx": JSX.encode(), "README.md": b"owner", "bundle.js": b"source"}
  entries = []

  async def compile_tree(source, *, source_path, source_root, out_path):
    entries.append(source_path)
    assert (source_path.parent / "bundle.js").read_bytes() == b"source"
    assert (source_path.parent / "README.md").exists() is (len(entries) == 1)
    Path(out_path).write_bytes(b"identical bundle")

  with patch("app.install.compile_jsx", side_effect=compile_tree):
    assert await install._kept_local_bundle_unchanged(tree, manifest, {}, {}, ["README.md"])
  assert entries[0] == entries[1]


@pytest.mark.parametrize("selection", ["exact", "single"])
def test_busy_resolver_retry_does_not_recreate_aborted_checkout(
  client, auth, bypass_url_validation, monkeypatch, selection,
):
  apps = _prepare_conflict_resolver_apps(client, auth, ("one", "two"))
  ids = [item[0] for item in apps]
  opened = client.post("/api/apps/conflict-resolver-batch", headers=auth,
                       json={"app_ids": ids})
  assert opened.status_code == 200, opened.text
  chat_id = opened.json()["chat_id"]
  monkeypatch.setattr("app.chat.is_chat_running", lambda cid: cid == chat_id)
  checkout = pending_update.pending_update_worktree(apps[0][1])
  app_git.remove_overlay_worktree(apps[0][1], checkout)
  retry = client.post(
    "/api/apps/conflict-resolver-batch" if selection == "exact" else
    f"/api/apps/{ids[0]}/conflict-resolver-chat", headers=auth,
    json={"app_ids": ids} if selection == "exact" else {},
  )
  assert retry.status_code == 200, retry.text
  assert retry.json() == {"chat_id": chat_id, "created": False, "started": False}
  assert not checkout.exists()


@pytest.mark.parametrize("state", ["idle", "live", "owner_question", "live_question"])
def test_stale_resolver_binding_blocks_current_revision_only_while_busy(
  client, auth, bypass_url_validation, monkeypatch, state,
):
  from app.database import SessionLocal
  apps = _prepare_conflict_resolver_apps(client, auth, ("one", "two"))
  app_id = apps[0][0]
  opened = client.post("/api/apps/conflict-resolver-batch", headers=auth,
                       json={"app_ids": [item[0] for item in apps]})
  assert opened.status_code == 200, opened.text
  chat_id = opened.json()["chat_id"]
  with SessionLocal() as db:
    db.get(models.App, app_id).conflict_resolver_upstream_commit = "old-revision"
    if state == "owner_question":
      db.get(models.Chat, chat_id).pending_question_id = "open-owner-question"
    db.commit()
  busy = state != "idle"
  monkeypatch.setattr("app.chat.is_chat_running", lambda cid: state == "live" and cid == chat_id)
  monkeypatch.setattr("app.questions.is_waiting", lambda cid: state == "live_question" and cid == chat_id)
  retry = client.post(f"/api/apps/{app_id}/conflict-resolver-chat", headers=auth)
  if busy:
    assert retry.status_code == 409, retry.text
    detail = retry.json()["detail"]
    assert detail["chat_id"] == chat_id
    assert apps[0][2] in detail["message"]
    assert "earlier update" in detail["message"]
    assert "open or stop" in detail["message"]
  else:
    assert retry.status_code == 200, retry.text
    assert retry.json()["created"] is True
    assert retry.json()["chat_id"] != chat_id
  with SessionLocal() as db:
    assert db.get(models.App, apps[1][0]).conflict_resolver_chat_id == (
      chat_id if busy else None
    )


@pytest.mark.parametrize("app_count", [1, 50])
def test_conflict_resolver_prompt_bounds_paths_and_total_size(app_count):
  from app.routes import apps as routes

  paths = [f"{i:04}-" + "x" * 250 for i in range(1000)]
  items = [
    (models.App(name=f"App {i}"), Path(f"/data/apps/app-{i}"), paths, "2.0")
    for i in range(app_count)
  ]
  prompt = routes._conflict_resolver_prompt(items)

  assert len(prompt) <= routes._CONFLICT_RESOLVER_MAX_PROMPT_CHARS
  assert "Run `git status` in each private checkout for the complete conflict list." in prompt
  sections = prompt.split("## ")[1:]
  assert len(sections) == app_count
  shown_total = 0
  for section, (_, repo, _, _) in zip(sections, items):
    shown = sum(line.startswith("  - ") and "paths omitted" not in line
                for line in section.splitlines())
    assert shown <= routes._CONFLICT_RESOLVER_MAX_PATHS_PER_APP
    assert f"({len(paths) - shown} paths omitted; use git status.)" in section
    assert f"Finish with: python \"$SCRIPTS_DIR/resolve_app_update.py\" {repo}" in section
    shown_total += shown
  if app_count == 1:
    assert shown_total == routes._CONFLICT_RESOLVER_MAX_PATHS_PER_APP
  else:
    assert shown_total < app_count * routes._CONFLICT_RESOLVER_MAX_PATHS_PER_APP


def test_conflict_resolver_finish_command_preserves_complete_shell_quoted_path():
  from app.routes import apps as routes

  repo = Path("/data/owner's apps; $(touch unwanted)/" + "/".join(["x" * 100] * 3))
  prompt = routes._conflict_resolver_prompt([
    (models.App(name="App"), repo, [], None),
  ])
  command = next(line.removeprefix("Finish with: ") for line in prompt.splitlines()
                 if line.startswith("Finish with: "))
  assert len(str(repo)) > 240
  assert command.endswith(shlex.quote(str(repo)))
  assert shlex.split(command) == ["python", "$SCRIPTS_DIR/resolve_app_update.py", str(repo)]
  assert "Nothing left to reconcile; just finish it." in prompt


def test_conflict_resolver_prompt_rejects_oversized_metadata_without_truncating_commands():
  from fastapi import HTTPException
  from app.routes import apps as routes

  items = [
    (models.App(name=f"App {i}"), Path("/data/" + "/".join(["x" * 100] * 10) + f"/{i}"), [], None)
    for i in range(50)
  ]
  with pytest.raises(HTTPException) as exc:
    routes._conflict_resolver_prompt(items)
  assert exc.value.status_code == 413
  assert "select fewer apps" in exc.value.detail


def test_conflict_resolver_rejects_oversized_prompt_before_parking_any_checkout(
  client, auth, bypass_url_validation, monkeypatch,
):
  from app.database import SessionLocal
  from app.routes import apps as routes

  apps = _prepare_conflict_resolver_apps(client, auth, ("one", "two"))
  ids = [app_id for app_id, _repo, _name in apps]
  monkeypatch.setattr(routes, "_CONFLICT_RESOLVER_MAX_PROMPT_CHARS", 1)

  def cannot_park(*args):
    pytest.fail("Prompt budgeting must reject the batch before any checkout is parked")

  monkeypatch.setattr(routes, "_park_pending_update", cannot_park)
  rejected = client.post(
    "/api/apps/conflict-resolver-batch", headers=auth, json={"app_ids": ids},
  )
  assert rejected.status_code == 413, rejected.text
  assert "select fewer apps" in rejected.json()["detail"]
  assert all(not pending_update.pending_update_worktree(repo).exists()
             for _app_id, repo, _name in apps)
  with SessionLocal() as db:
    assert all(db.get(models.App, app_id).conflict_resolver_chat_id is None
               for app_id in ids)


def test_install_git_transfer_has_the_transfer_ceiling(
  client, auth, db, bypass_url_validation, monkeypatch,
):
  """An overlong clone is reported as a timeout and installs nothing."""
  base = "https://raw.githubusercontent.com/acme/unopened/main/"
  manifest = {
    "id": "unopened", "name": "Unopened", "version": "1.0.0",
    "description": "Connection never opens", "entry": "index.jsx",
  }
  responses = {
    base + "mobius.json": (200, json.dumps(manifest).encode()),
    base + "index.jsx": (200, JSX.encode()),
  }
  seen = []
  real_popen = app_git.subprocess.Popen

  class SlowTransfer(real_popen):
    timed_out = False

    def communicate(self, *args, **kwargs):
      if not self.timed_out and "fetch" in self.args:
        self.timed_out = True
        seen.append(kwargs["timeout"])
        raise subprocess.TimeoutExpired(self.args, kwargs["timeout"])
      return super().communicate(*args, **kwargs)

  monkeypatch.setattr(app_git.subprocess, "Popen", SlowTransfer)
  with patch(
    "app.install.httpx.AsyncClient", side_effect=_fake_async_client(responses),
  ):
    failed = client.post("/api/apps/install", headers=auth, json={
      "manifest_url": base + "mobius.json",
    })
  assert seen == [app_git._GIT_TRANSFER_TIMEOUT]
  assert failed.status_code == 409, failed.text
  assert failed.json()["detail"]["code"] == "git_transfer_timeout"
  assert db.query(models.App).filter_by(slug="unopened").first() is None


def test_update_git_transfer_timeout_preserves_installed_revision(
  client, auth, tmp_path, bypass_url_validation, monkeypatch,
):
  base = "https://raw.githubusercontent.com/acme/fetch-ceiling/main/"
  manifest = {
    "id": "fetch-ceiling", "name": "Fetch ceiling", "version": "1.0.0",
    "description": "Locked update transfer", "entry": "index.jsx",
  }
  _, bare, first = _make_clone_fixture(
    tmp_path, CLONE_INDEX_V1, CLONE_CARDS_V1, manifest,
  )
  installed = _install_clone_fixture(
    client, auth, base, manifest, CLONE_INDEX_V1, CLONE_CARDS_V1, bare,
  )
  assert installed.status_code == 201, installed.text
  seen = []
  real_popen = app_git.subprocess.Popen

  class SlowTransfer(real_popen):
    timed_out = False

    def communicate(self, *args, **kwargs):
      if not self.timed_out and ("fetch" in self.args):
        self.timed_out = True
        seen.append(kwargs["timeout"])
        raise subprocess.TimeoutExpired(self.args, kwargs["timeout"])
      return super().communicate(*args, **kwargs)

  monkeypatch.setattr(app_git.subprocess, "Popen", SlowTransfer)
  failed = _install_clone_fixture(
    client, auth, base, {**manifest, "version": "2.0.0"},
    CLONE_INDEX_V1, CLONE_CARDS_V1, bare,
  )
  assert seen == [app_git._GIT_TRANSFER_TIMEOUT]
  assert failed.status_code == 409, failed.text
  assert failed.json()["detail"]["code"] == "git_transfer_timeout"
  src = Path(get_settings().data_dir) / "apps" / "fetch-ceiling"
  assert app_git.head_sha(src, app_git.UPSTREAM_BRANCH) == first
  assert (src / "index.jsx").read_text() == CLONE_INDEX_V1


@pytest.mark.parametrize("operation", ["update", "resolver"])
def test_shallow_history_never_transfers_under_locks_and_preserves_installed_app(
  client, auth, db, bypass_url_validation, monkeypatch, operation,
):
  from app import install

  base = "https://unshallow-timeout.test/repo/"
  manifest = {**MANIFEST_NEWS, "id": "unshallow-timeout"}
  installed = _install_v1(client, auth, base, manifest, JSX_MULTI)
  assert installed.status_code == 201, installed.text
  app_id = installed.json()["id"]
  repo = Path(get_settings().data_dir) / "apps" / manifest["id"]
  local = JSX_MULTI.replace("ORIGINAL TITLE", "LOCAL TITLE")
  (repo / "index.jsx").write_text(local)
  incoming = JSX_MULTI.replace("ORIGINAL TITLE", "UPSTREAM TITLE")
  upstream_before = app_git.head_sha(repo, app_git.UPSTREAM_BRANCH)

  def hide_merge_base(source_dir):
    # Model a depth-one upstream graft left by an earlier fetch. The update's
    # merge refuses it locally; the resolver completes history before locking.
    app_git._run(source_dir, "remote", "add", "origin", base)
    upstream = app_git.head_sha(source_dir, app_git.UPSTREAM_BRANCH)
    (Path(source_dir) / ".git" / "shallow").write_text(upstream + "\n")

  real_merge = app_git.merge_upstream
  if operation == "update":
    def merge_with_hidden_base(source_dir, **kwargs):
      hide_merge_base(source_dir)
      return real_merge(source_dir, **kwargs)

    monkeypatch.setattr(app_git, "merge_upstream", merge_with_hidden_base)
  else:
    conflict = _update_v2(
      client, auth, base, {**manifest, "version": "2.0.0"}, incoming,
    )
    assert conflict.status_code == 201, conflict.text
    assert conflict.json()["mode"] == "conflict"
    hide_merge_base(repo)
    upstream_before = app_git.head_sha(repo, app_git.UPSTREAM_BRANCH)

  seen = []
  real_popen = app_git.subprocess.Popen

  class SlowTransfer(real_popen):
    timed_out = False

    def communicate(self, *args, **kwargs):
      if not self.timed_out and ("--unshallow" in self.args):
        self.timed_out = True
        seen.append(kwargs["timeout"])
        raise subprocess.TimeoutExpired(self.args, kwargs["timeout"])
      return super().communicate(*args, **kwargs)

  monkeypatch.setattr(app_git.subprocess, "Popen", SlowTransfer)
  if operation == "update":
    failed = _update_v2(
      client, auth, base, {**manifest, "version": "2.0.0"}, incoming,
    )
  else:
    failed = client.post(
      f"/api/apps/{app_id}/conflict-resolver-chat", headers=auth,
    )

  assert failed.status_code == 409, failed.text
  if operation == "update":
    assert seen == []
    assert failed.json()["detail"]["code"] == "git_update_unavailable"
  else:
    assert seen == [app_git._GIT_TRANSFER_TIMEOUT]
    assert failed.json()["detail"]["code"] == "git_transfer_timeout"
  assert (repo / "index.jsx").read_text() == local
  assert app_git.head_sha(repo, app_git.UPSTREAM_BRANCH) == upstream_before
  assert not pending_update.pending_update_worktree(repo).exists()
  db.expire_all()
  assert db.get(models.App, app_id).version == manifest["version"]


def test_git_source_error_without_failure_has_no_leading_space():
  error = install.git_source_error("The app was not changed.", RuntimeError("unavailable"))
  assert error.detail["message"] == "The app was not changed."


@pytest.mark.asyncio
async def test_ancillary_source_check_and_tree_writes_leave_event_loop(monkeypatch):
  import threading

  event_loop_thread = threading.get_ident()
  manifest = _simple_manifest("threaded-ancillary")
  tree = {"index.jsx": JSX.encode(), "README.md": b"owner"}
  checked = []
  writes = []
  entries = []
  write_bytes = Path.write_bytes

  def check_source(*args):
    checked.append(threading.get_ident())
    return install.SourceCheckResult()

  def record_write(path, data):
    if path.name != "bundle.js":
      writes.append(threading.get_ident())
    return write_bytes(path, data)

  async def compile_tree(source, *, source_path, source_root, out_path):
    assert threading.get_ident() == event_loop_thread
    entries.append(source_path)
    expected = b"owner" if len(entries) == 1 else b"upstream"
    assert (source_path.parent / "README.md").read_bytes() == expected
    Path(out_path).write_bytes(b"identical bundle")

  removed = []
  rmtree = install.shutil.rmtree

  def record_rmtree(path, *args, **kwargs):
    removed.append(threading.get_ident())
    return rmtree(path, *args, **kwargs)

  monkeypatch.setattr(install, "_source_completeness", check_source)
  monkeypatch.setattr(Path, "write_bytes", record_write)
  monkeypatch.setattr(install, "compile_jsx", compile_tree)
  monkeypatch.setattr(install.shutil, "rmtree", record_rmtree)
  assert await install._kept_local_bundle_unchanged(
    tree, manifest, {}, {"README.md": b"upstream"}, ["README.md"],
  )
  assert len(removed) == 1 and removed[0] != event_loop_thread
  assert len(checked) == 1 and checked[0] != event_loop_thread
  assert len(writes) == 3 and all(thread != event_loop_thread for thread in writes)
  assert len(entries) == 2 and entries[0] == entries[1]


@pytest.mark.parametrize("url", [
  "https://raw.githubusercontent.com/Alice/App-Notes/main/mobius.json",
  "https://raw.githubusercontent.com:443/alice/app-notes/main/mobius.json",
  "https://RAW.GitHubUserContent.com/alice/app-notes/main/mobius.json",
  "https://raw.githubusercontent.com/alice/app-notes/main#manifest-id=notes",
])
def test_raw_github_address_forms_agree_on_one_package(url):
  """Identity, origin and clone eligibility read a root address one way."""
  assert install._github_root_manifest_identity(url) == ("alice", "app-notes")
  assert app_git.same_origin(
    install._github_origin_url(url), "https://github.com/alice/app-notes.git",
  )
  clone_url, ref = install._derive_repo_ref(url)
  assert app_git.same_origin(clone_url, "https://github.com/alice/app-notes.git")
  assert ref == "main"


@pytest.mark.parametrize("url", [
  "https://raw.githubusercontent.com/alice/app-notes/feature/x/mobius.json",
  "https://raw.githubusercontent.com/alice/app-notes/main/apps/mobius.json",
  "https://raw.githubusercontent.com/alice/app-notes/main/app.json",
  "http://raw.githubusercontent.com/alice/app-notes/main/mobius.json",
  "https://user@raw.githubusercontent.com/alice/app-notes/main/mobius.json",
  "https://raw.githubusercontent.com:8443/alice/app-notes/main/mobius.json",
  "https://raw.githubusercontent.com/alice/../main/mobius.json",
  "https://raw.githubusercontent.com/-alice/app-notes/main/mobius.json",
  "https://raw.githubusercontent.com/alice/app%2Fnotes/main/mobius.json",
  "https://raw.githubusercontent.com/alice/app-notes/feature%2Fx/mobius.json",
  "https://example.test/alice/app-notes/main/mobius.json",
])
def test_non_root_addresses_are_neither_identities_nor_clones(url):
  assert install._github_root_manifest_identity(url) is None
  assert install._derive_repo_ref(url) is None
  assert install._trusted_catalog_origin_url(url) is None


def test_trusted_catalog_origin_compares_case_insensitively(tmp_path):
  """GitHub names are case-insensitive; a recorded origin's case is not identity."""
  app_git.ensure_repo(tmp_path)
  app_git._run(
    tmp_path, "remote", "add", "origin", "https://github.com/Mobius-OS/App-Notes.git",
  )
  assert install._trusted_catalog_origin_matches(
    tmp_path,
    "https://raw.githubusercontent.com/mobius-os/app-notes/main/mobius.json",
  )
  assert not install._trusted_catalog_origin_matches(
    tmp_path,
    "https://raw.githubusercontent.com/mobius-os/app-other/main/mobius.json",
  )


def test_staged_clone_binds_identity_only_from_the_bounded_manifest(
  tmp_path, monkeypatch,
):
  """An oversized manifest is refused before any identity request is made."""
  manifest = {
    "id": "huge-manifest", "name": "Huge", "version": "1.0.0",
    "description": "x" * (80 * 1024), "entry": "index.jsx",
    "package_id": "urn:uuid:2c4e6a8b-1d3f-5a7c-9e0b-2d4f6a8c0e1b",
  }
  _, bare, _ = _make_clone_fixture(tmp_path, JSX, "export const cards = []", manifest)
  resolved = []

  async def resolve(*args):
    resolved.append(args)
    raise AssertionError("identity resolved from an unbounded manifest read")

  monkeypatch.setattr(install, "_resolve_package_identity", resolve)
  staged = app_git.stage_clone(bare.as_uri(), "main", tmp_path / "transfers")
  try:
    with pytest.raises(HTTPException) as refused:
      asyncio.run(install._staged_clone_candidate(
        "https://raw.githubusercontent.com/acme/huge/main/mobius.json",
        staged, db=None,
      ))
  finally:
    git_transfers.discard_staged(staged)
  assert refused.value.status_code in (413, 422), refused.value.detail
  assert resolved == []


def test_install_without_a_reviewed_commit_requires_its_prepared_package(db):
  """No caller fetches a package under the lifecycle lock any more."""
  fetch = AsyncMock()
  with patch("app.install._fetch_install_candidate", fetch):
    with pytest.raises(ValueError, match="prepared package"):
      asyncio.run(install.install_from_manifest(
        db, manifest_url="https://prepared.test/repo/mobius.json",
        manifest=None, raw_base=None,
      ))
  fetch.assert_not_called()


def test_changed_source_on_a_fresh_install_asks_for_a_new_review(
  client, auth, bypass_url_validation,
):
  """A fresh install has no update preview to refresh."""
  base = "https://fresh-review.test/repo/"
  manifest = {**MANIFEST_NEWS, "id": "fresh-review"}
  responses = {
    base + "mobius.json": (200, json.dumps(manifest).encode()),
    base + "index.jsx": (200, JSX.encode()),
    base + "icon.png": (200, _png_bytes()),
    base + "prompt.md": (200, PROMPT.encode()),
    base + "fetch.sh": (200, b""),
  }
  with patch(
    "app.install.httpx.AsyncClient", side_effect=_fake_async_client(responses),
  ):
    refused = client.post("/api/apps/install", headers=auth, json={
      "manifest_url": base + "mobius.json",
      "reviewed_source_digest": "0" * 64,
    })
  assert refused.status_code == 409, refused.text
  detail = refused.json()["detail"]
  assert detail["code"] == "update_changed"
  assert "update preview" not in detail["message"]
  assert "Review the app again" in detail["message"]


_PARITY_ALICE = "https://raw.githubusercontent.com/alice/app-notes/main/"
_PARITY_BOB = "https://raw.githubusercontent.com/bob/app-notes/main/"
_PARITY_MOVED = "https://raw.githubusercontent.com/alice/app-notes-moved/main/"
_PARITY_MANIFEST = {
  "id": "parity-notes", "name": "Parity notes", "version": "1.0.0",
  "description": "Identity parity", "entry": "index.jsx",
  "source_files": ["cards.js"],
}


@contextmanager
def _github_transport(
  repositories: dict[str, Path], manifests: dict[str, dict] | None = None,
):
  """Serve GitHub repositories from local bare ones, and raw manifests from
  ``manifests``, patching only the network transfer: addresses, origins and
  origin checks stay production's."""
  real = app_git._transfer

  def transfer(stage, url, ref, **kwargs):
    for name, bare in repositories.items():
      if app_git.same_origin(url, f"https://github.com/{name}.git"):
        return real(stage, bare.as_uri(), ref, **kwargs)
    raise AssertionError(f"unexpected Git transfer from {url}")

  with patch.object(app_git, "_transfer", transfer), patch(
    "app.install.httpx.AsyncClient", side_effect=_fake_async_client({
      url: (200, json.dumps(manifest).encode())
      for url, manifest in (manifests or {}).items()
    }),
  ):
    yield


def _install_parity_app(client, auth, tmp_path):
  """Install the parity app from alice/app-notes, as a real Store install."""
  work, bare, _ = _make_clone_fixture(tmp_path, CLONE_INDEX_V1, CLONE_CARDS_V1)
  _publish_clone_files(work, bare, {"mobius.json": json.dumps(_PARITY_MANIFEST)})
  with _github_transport(
    {"alice/app-notes": bare},
    {_PARITY_ALICE + "mobius.json": _PARITY_MANIFEST},
  ):
    installed = client.post("/api/apps/install", headers=auth, json={
      "manifest_url": _PARITY_ALICE + "mobius.json",
    })
  assert installed.status_code == 201, installed.text
  source_dir = Path(get_settings().data_dir) / "apps" / "parity-notes"
  assert app_git.origin_url(source_dir) == "https://github.com/alice/app-notes.git"
  return installed.json()["id"], work, bare


@pytest.mark.parametrize("candidate_fields, catalog_base, verdict", [
  # The same package, one release later.
  ({}, _PARITY_ALICE, "offered"),
  # Another app's package in this app's own repository: install would add a
  # new app, so discovery reports it.
  ({"id": "parity-other"}, _PARITY_ALICE, "identity_mismatch"),
  # A listing in another owner's repository is never fetched into this app,
  # with or without a permanent identity naming this app as predecessor.
  (
    {
      "id": "parity-renamed", "previous_id": "parity-notes",
      "package_id": "urn:uuid:6a1f0c2e-7b3d-5e4f-9a8b-1c2d3e4f5a6b",
      "previous_manifest_url": _PARITY_ALICE + "mobius.json",
    },
    _PARITY_BOB, "repository_moved",
  ),
  (
    {
      "id": "parity-renamed", "previous_id": "parity-notes",
      "previous_manifest_url": _PARITY_ALICE + "mobius.json",
    },
    _PARITY_BOB, "repository_moved",
  ),
  ({"id": "parity-other"}, _PARITY_BOB, "repository_moved"),
])
def test_update_discovery_and_install_resolve_the_same_row(
  client, auth, db, tmp_path, bypass_url_validation, candidate_fields,
  catalog_base, verdict,
):
  """Update-check, the update preview and the reviewed install share one verdict."""
  app_id, work, bare = _install_parity_app(client, auth, tmp_path)
  candidate = {**_PARITY_MANIFEST, "version": "2.0.0", **candidate_fields}
  head = _publish_clone_files(work, bare, {"mobius.json": json.dumps(candidate)})
  catalog_url = catalog_base + "mobius.json"

  # Each repository serves the same published commit; only the app's own
  # origin may be fetched for discovery.
  with _github_transport({"alice/app-notes": bare, "bob/app-notes": bare}):
    check = client.get(
      f"/api/apps/{app_id}/update-check", headers=auth,
      params={"manifest_url": catalog_url},
    )
    preview = client.get(
      f"/api/apps/{app_id}/update-candidate-preview", headers=auth,
      params={"manifest_url": catalog_url},
    )
  assert check.status_code == 200, check.text
  if verdict == "offered":
    assert check.json()["update_available"] is True, check.text
    assert preview.status_code == 200, preview.text
  else:
    assert check.json()["update_available"] is None
    assert check.json()["candidate_rejected"]["code"] == verdict
    assert preview.status_code == 409, preview.text
    assert preview.json()["detail"] == check.json()["candidate_rejected"]

  # Install the same reviewed commit as an update of this row.
  reviewed_digest = install.read_git_package_summary(bare, head).source_digest
  with _github_transport({"alice/app-notes": bare, "bob/app-notes": bare}):
    applied = client.post("/api/apps/install", headers=auth, json={
      "manifest_url": catalog_url,
      "reviewed_source_digest": reviewed_digest,
      "update_app_id": app_id,
      "reviewed_upstream_commit": head,
    })
  if verdict == "offered":
    assert applied.status_code == 201, applied.text
    assert applied.json()["id"] == app_id
    assert applied.json()["version"] == "2.0.0"
  else:
    assert applied.status_code in (400, 409), applied.text
    db.expire_all()
    assert db.get(models.App, app_id).version == "1.0.0"


@pytest.mark.parametrize("fields, code, words", [
  ({"capabilities": {"future.sense": {"version": 1}}}, "needs_newer_mobius", "Unknown capability `future.sense`"),
  ({"requires": ["future_power"]}, "needs_newer_mobius", "future_power"),
  ({"capabilities": {"workspace.screen-control": {"version": 99}}}, "needs_newer_mobius", "needs a newer Möbius"),
  ({"permissions": {"job_secret_read": True}}, "app_outdated", "has been removed"),
  # A release built for a newer Möbius also uses values this one does not know.
  ({"requires": ["future_power"], "agent": {"scope": "future"}}, "needs_newer_mobius", "future_power"),
  ({"requires": ["future_power"], "permissions": {"shared_memory": "future"}}, "needs_newer_mobius", "future_power"),
  # Updating Möbius does not help an app that uses something it removed.
  ({"requires": ["future_power"], "permissions": {"job_secret_read": True}}, "app_outdated", "has been removed"),
])
def test_a_release_this_mobius_cannot_run_is_not_offered_and_says_which_side_is_behind(
  client, auth, tmp_path, bypass_url_validation, fields, code, words,
):
  app_id, work, bare = _install_parity_app(client, auth, tmp_path)
  _publish_clone_files(work, bare, {
    "mobius.json": json.dumps({**_PARITY_MANIFEST, "version": "2.0.0", **fields}),
  })
  with _github_transport({"alice/app-notes": bare}):
    check = client.get(
      f"/api/apps/{app_id}/update-check", headers=auth,
      params={"manifest_url": _PARITY_ALICE + "mobius.json"},
    )
    preview = client.get(
      f"/api/apps/{app_id}/update-candidate-preview", headers=auth,
      params={"manifest_url": _PARITY_ALICE + "mobius.json"},
    )
  assert check.status_code == 200, check.text
  assert check.json()["update_available"] is None
  rejection = check.json()["candidate_rejected"]
  assert rejection["code"] == code
  assert words in rejection["message"]
  assert preview.status_code == 400, preview.text
  assert preview.json()["detail"] == rejection


@pytest.mark.parametrize("fields", [
  {"model_provider": {
    "name": "P", "base_url": "https://[x/v1", "models": [], "default_model": "m", "secret_name": "k",
  }},
  {"project_templates": [{"id": "t", "name": "T", "artifact_types": [{"id": ["list"]}]}]},
])
def test_a_malformed_release_never_breaks_the_update_check(
  client, auth, tmp_path, bypass_url_validation, fields,
):
  app_id, work, bare = _install_parity_app(client, auth, tmp_path)
  _publish_clone_files(work, bare, {
    "mobius.json": json.dumps({**_PARITY_MANIFEST, "version": "2.0.0", **fields}),
  })
  with _github_transport({"alice/app-notes": bare}):
    check = client.get(
      f"/api/apps/{app_id}/update-check", headers=auth,
      params={"manifest_url": _PARITY_ALICE + "mobius.json"},
    )
  assert check.status_code == 200, check.text
  assert check.json()["candidate_rejected"] is None


def test_an_up_to_date_app_is_not_rejected_for_what_its_own_release_declares(
  client, auth, tmp_path, bypass_url_validation, monkeypatch,
):
  """A release installed before Möbius removed something stays up to date."""
  app_id, _work, bare = _install_parity_app(client, auth, tmp_path)
  monkeypatch.setattr(
    "app.routes.apps.mobius_mismatch",
    lambda manifest: pytest.fail("only a release that would be offered is checked"),
  )
  with _github_transport({"alice/app-notes": bare}):
    check = client.get(
      f"/api/apps/{app_id}/update-check", headers=auth,
      params={"manifest_url": _PARITY_ALICE + "mobius.json"},
    )
  assert check.json()["update_available"] is False, check.text
  assert check.json()["candidate_rejected"] is None


def test_repository_move_is_reported_by_discovery_and_followed_by_reinstall(
  client, auth, db, tmp_path, bypass_url_validation,
):
  """A same-owner repository move and rename without `package_id` (the shape
  the pages and integrations apps shipped). Discovery reads only the app's own
  origin, so it says the repository moved; reinstalling from the Store follows
  the reviewed predecessor address onto the same row."""
  app_id, work, bare = _install_parity_app(client, auth, tmp_path)
  storage_file = Path(get_settings().data_dir) / "apps" / str(app_id) / "data.json"
  storage_file.parent.mkdir(parents=True, exist_ok=True)
  storage_file.write_text('{"kept": true}')
  moved = {
    **_PARITY_MANIFEST, "version": "2.0.0", "id": "parity-renamed",
    "previous_id": "parity-notes",
    "previous_manifest_url": _PARITY_ALICE + "mobius.json",
  }
  _publish_clone_files(work, bare, {"mobius.json": json.dumps(moved)})
  transport = {"alice/app-notes": bare, "alice/app-notes-moved": bare}

  with _github_transport(transport):
    check = client.get(
      f"/api/apps/{app_id}/update-check", headers=auth,
      params={"manifest_url": _PARITY_MOVED + "mobius.json"},
    )
    preview = client.get(
      f"/api/apps/{app_id}/update-candidate-preview", headers=auth,
      params={"manifest_url": _PARITY_MOVED + "mobius.json"},
    )
  assert check.status_code == 200, check.text
  assert check.json()["update_available"] is None
  rejection = check.json()["candidate_rejected"]
  assert rejection["code"] == "repository_moved"
  assert "reinstalling it from the Store" in rejection["message"]
  assert preview.status_code == 409, preview.text
  assert preview.json()["detail"] == rejection

  with _github_transport(transport, {_PARITY_MOVED + "mobius.json": moved}):
    reinstalled = client.post("/api/apps/install", headers=auth, json={
      "manifest_url": _PARITY_MOVED + "mobius.json",
    })
  assert reinstalled.status_code == 201, reinstalled.text
  assert reinstalled.json()["mode"] == "update"
  assert reinstalled.json()["id"] == app_id
  assert reinstalled.json()["slug"] == "parity-renamed"
  assert storage_file.read_text() == '{"kept": true}'
  db.expire_all()
  assert app_git.same_origin(
    app_git.origin_url(db.get(models.App, app_id).source_dir),
    "https://github.com/alice/app-notes-moved.git",
  )


def test_install_preview_resolves_its_row_off_the_event_loop(
  client, auth, bypass_url_validation,
):
  """Its database (and legacy Git origin) reads never block the loop."""
  base = "https://preview-off-loop.test/repo/"
  manifest = {**MANIFEST_NEWS, "id": "preview-off-loop"}
  installed = _install_v1(client, auth, base, manifest, JSX)
  assert installed.status_code == 201, installed.text
  on_loop = []
  resolve = install.resolve_package_row

  def recording_resolve(*args, **kwargs):
    try:
      asyncio.get_running_loop()
      on_loop.append(True)
    except RuntimeError:
      on_loop.append(False)
    return resolve(*args, **kwargs)

  responses = {base + "mobius.json": (200, json.dumps(manifest).encode())}
  with patch(
    "app.install.httpx.AsyncClient", side_effect=_fake_async_client(responses),
  ), patch("app.install.resolve_package_row", recording_resolve):
    preview = client.post("/api/apps/preview", headers=auth, json={
      "manifest_url": base + "mobius.json",
    })
  assert preview.status_code == 200, preview.text
  assert preview.json()["installed_contract"] is not None
  assert on_loop == [False]


# MANIFEST_NEWS minus its icon, job and seed files, so a test names every file.
_MANIFEST_WITHOUT_FILES = {
  key: value for key, value in MANIFEST_NEWS.items()
  if key not in ("icon", "schedule", "storage_seeds")
}


def _intercepting_client(responses: dict, intercept):
  """`_fake_async_client` whose requests first pass through `intercept`.

  `intercept(method, url, headers)` returns a response context to answer that
  request itself, or None to leave it to the canned `responses`.
  """
  make = _fake_async_client(responses)

  def factory(*args, **kwargs):
    client = make()
    canned_stream = client.stream

    def stream(method, url, **kw):
      answer = intercept(method, url, dict(kw.get("headers") or {}))
      return answer if answer is not None else canned_stream(method, url, **kw)

    client.stream = stream
    return client

  return factory


def _recording_client(responses: dict, requests: list):
  """`_fake_async_client`, also recording each request's method, url and headers."""
  def record(method, url, headers):
    requests.append((method, url, headers))

  return _intercepting_client(responses, record)


class _StalledResponse:
  """A response that never arrives; counts the lookups that get cancelled."""

  def __init__(self, cancelled: list):
    self._cancelled = cancelled

  async def __aenter__(self):
    try:
      await asyncio.sleep(30)
    except asyncio.CancelledError:
      self._cancelled.append(1)
      raise

  async def __aexit__(self, *exc):
    return False


@pytest.fixture
def empty_size_cache(monkeypatch):
  """File sizes learned by one test must not answer another's lookups."""
  monkeypatch.setattr(install, "_FILE_SIZE_CACHE", {})


def test_install_preview_reports_download_size_without_fetching_app_code(
  client, auth, bypass_url_validation, empty_size_cache,
):
  """The Store shows this before install, so only headers are read."""
  base = "https://preview-size.test/repo/"
  manifest = {
    **_MANIFEST_WITHOUT_FILES, "id": "preview-size", "entry": "index.jsx",
    "source_files": ["lib.js"], "static_assets": {"a.png": "static/a.png"},
  }
  sized = lambda size: (200, b"", {"Content-Length": str(size)})
  responses = {
    base + "mobius.json": (200, json.dumps(manifest).encode()),
    base + "index.jsx": sized(1000),
    base + "lib.js": sized(200),
    base + "static/a.png": sized(30),
  }
  requests: list = []
  with patch("app.install.httpx.AsyncClient", side_effect=_recording_client(responses, requests)):
    preview = client.post("/api/apps/preview", headers=auth, json={
      "manifest_url": base + "mobius.json",
    })
  assert preview.status_code == 200, preview.text
  assert preview.json()["download_bytes"] == 1230
  file_requests = [r for r in requests if not r[1].endswith("mobius.json")]
  assert {method for method, _url, _h in file_requests} == {"HEAD"}
  assert all(h["Accept-Encoding"] == "identity" for _m, _u, h in file_requests)


def test_install_preview_omits_download_size_when_a_file_size_is_unknown(
  client, auth, bypass_url_validation, empty_size_cache,
):
  """A missing size hides the number instead of showing a wrong one."""
  base = "https://preview-size-unknown.test/repo/"
  manifest = {
    **_MANIFEST_WITHOUT_FILES, "id": "preview-size-unknown", "entry": "index.jsx",
    "source_files": ["lib.js"],
  }
  responses = {
    base + "mobius.json": (200, json.dumps(manifest).encode()),
    base + "index.jsx": (200, b"", {"Content-Length": "1000"}),
    # lib.js is absent: the fake answers 404.
  }
  with patch("app.install.httpx.AsyncClient", side_effect=_fake_async_client(responses)):
    preview = client.post("/api/apps/preview", headers=auth, json={
      "manifest_url": base + "mobius.json",
    })
  assert preview.status_code == 200, preview.text
  assert preview.json()["download_bytes"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize("headers", [
  {"Content-Length": "40", "Content-Encoding": "gzip"},
  {},
])
async def test_remote_file_size_never_reports_a_compressed_or_missing_length(
  headers, bypass_url_validation, empty_size_cache,
):
  class _Client:
    def stream(self, method, url, **kwargs):
      return _StreamCtx(200, b"", headers=headers)

  assert await install._remote_file_size(_Client(), "https://x.test/a.js") is None


def test_install_preview_gives_up_on_stalled_size_lookups_instead_of_waiting(
  client, auth, bypass_url_validation, empty_size_cache, monkeypatch,
):
  """Install waits on this preview, so optional sizes get a bounded wait."""
  monkeypatch.setattr(install, "_SIZE_LOOKUP_DEADLINE", 0.2)
  base = "https://preview-size-stalled.test/repo/"
  manifest = {
    **_MANIFEST_WITHOUT_FILES, "id": "preview-size-stalled", "entry": "index.jsx",
    "source_files": ["lib.js"],
  }
  responses = {base + "mobius.json": (200, json.dumps(manifest).encode())}
  cancelled: list = []
  stall_heads = lambda method, url, headers: (
    _StalledResponse(cancelled) if method == "HEAD" else None
  )
  started = time.monotonic()
  with patch("app.install.httpx.AsyncClient", side_effect=_intercepting_client(responses, stall_heads)):
    preview = client.post("/api/apps/preview", headers=auth, json={
      "manifest_url": base + "mobius.json",
    })
  assert preview.status_code == 200, preview.text
  assert preview.json()["download_bytes"] is None
  assert preview.json()["capability_digest"]
  assert time.monotonic() - started < 10
  assert len(cancelled) == 2


def test_install_preview_sizes_files_while_reading_the_installed_contract(
  client, auth, bypass_url_validation, empty_size_cache,
):
  """Hides the size lookup's latency behind the database read."""
  import threading

  base = "https://preview-size-overlap.test/repo/"
  manifest = {**_MANIFEST_WITHOUT_FILES, "id": "preview-size-overlap"}
  sizing_started = threading.Event()

  async def sizing(_manifest, _raw_base, *, github_sign_in=False):
    sizing_started.set()
    return 1234

  def read_installed_contract(_manifest, _source):
    # Awaited one after the other, the lookup would only start once this returns.
    assert sizing_started.wait(timeout=5)
    return None, False

  with patch.object(install, "package_download_bytes", sizing), patch(
    "app.routes.apps._installed_contract_for_preview", read_installed_contract,
  ):
    preview = client.post("/api/apps/preview", headers=auth, json={
      "manifest": manifest, "raw_base": base,
    })
  assert preview.status_code == 200, preview.text
  assert preview.json()["download_bytes"] == 1234


def test_install_preview_reuses_file_sizes_it_learned_moments_ago(
  client, auth, bypass_url_validation, empty_size_cache, monkeypatch,
):
  """Reopening a listing must not spend the request budget installs share."""
  base = "https://preview-size-cached.test/repo/"
  manifest = {
    **_MANIFEST_WITHOUT_FILES, "id": "preview-size-cached", "entry": "index.jsx",
    "source_files": ["lib.js"],
  }
  responses = {
    base + "mobius.json": (200, json.dumps(manifest).encode()),
    base + "index.jsx": (200, b"", {"Content-Length": "1000"}),
    base + "lib.js": (200, b"", {"Content-Length": "200"}),
  }
  requests: list = []

  def preview_download_bytes():
    with patch("app.install.httpx.AsyncClient", side_effect=_recording_client(responses, requests)):
      preview = client.post("/api/apps/preview", headers=auth, json={
        "manifest_url": base + "mobius.json",
      })
    assert preview.status_code == 200, preview.text
    return preview.json()["download_bytes"]

  heads = lambda: [r for r in requests if r[0] == "HEAD"]
  assert preview_download_bytes() == 1200
  assert len(heads()) == 2
  assert preview_download_bytes() == 1200
  assert len(heads()) == 2
  monkeypatch.setattr(install, "_FILE_SIZE_TTL", 0.0)
  assert preview_download_bytes() == 1200
  assert len(heads()) == 4


def test_file_size_cache_forgets_the_oldest_size_past_its_bound(
  empty_size_cache, monkeypatch,
):
  monkeypatch.setattr(install, "_FILE_SIZE_CACHE_MAX", 2)
  for name, size in (("a", 1), ("b", 2), ("a", 3), ("c", 4)):
    install._remember_file_size((f"https://x.test/{name}", False), size)
  assert {url.rsplit("/", 1)[1]: size for (url, _), (_t, size) in install._FILE_SIZE_CACHE.items()} == {
    "a": 3, "c": 4,
  }


def test_staged_clone_binds_identity_before_its_one_package_read(
  db, tmp_path, monkeypatch,
):
  """A permanent package's identity comes from its bounded manifest, so the
  package is read and its digests derived once, already bound."""
  manifest = {
    "id": "staged-once", "name": "Staged once", "version": "1.0.0",
    "description": "Identity", "entry": "index.jsx",
    "source_files": ["cards.js"],
    "package_id": "urn:uuid:8e1a3c5d-7f9b-5d2e-a4c6-8e0a2c4e6b8d",
  }
  work, bare, _ = _make_clone_fixture(tmp_path, CLONE_INDEX_V1, CLONE_CARDS_V1)
  _publish_clone_files(work, bare, {"mobius.json": json.dumps(manifest)})

  async def resolve(_client, resolved_manifest, source_url, *, github_sign_in=False):
    assert resolved_manifest["package_id"] == manifest["package_id"]
    return "github:42", None, source_url

  built = []
  new_candidate = install._new_candidate

  def counting_new_candidate(**kwargs):
    built.append(kwargs["source_identity"])
    return new_candidate(**kwargs)

  monkeypatch.setattr(install, "_resolve_package_identity", resolve)
  monkeypatch.setattr(install, "_new_candidate", counting_new_candidate)
  staged = app_git.stage_clone(bare.as_uri(), "main", tmp_path / "transfers")
  try:
    candidate = asyncio.run(install._staged_clone_candidate(
      "https://raw.githubusercontent.com/acme/staged-once/main/mobius.json",
      staged, db=None,
    ))
  finally:
    git_transfers.discard_staged(staged)
  assert built == ["github:42"]
  assert candidate.source_identity == "github:42"


@pytest.mark.parametrize("address", [
  "https://raw.githubusercontent.com/mobius-os/app-store/fix%231/mobius.json",
  "https://raw.githubusercontent.com/mobius-os/app-store/v1%2B2/",
])
def test_resolved_source_address_keeps_an_encoded_ref_one_segment(address):
  """The canonical address re-encodes what the parser decoded: a ref `fix#1`
  must not turn into the ref `fix` with a fragment."""
  from app.manifest_identity import parse_root_manifest

  root = parse_root_manifest(address)
  assert root.url == address
  assert parse_root_manifest(root.url) == root
  identity, canonical = asyncio.run(
    install._resolve_source_identity(None, address),
  )
  assert identity == "github:1253755424"
  assert canonical == address


def test_staged_clone_binds_identity_when_only_the_bounded_read_fails(
  db, tmp_path, monkeypatch,
):
  """A failed bounded manifest read is not a permanent 422: the full read's
  accepted manifest binds the identity instead."""
  manifest = {
    "id": "staged-fallback", "name": "Staged fallback", "version": "1.0.0",
    "description": "Identity", "entry": "index.jsx",
    "source_files": ["cards.js"],
    "package_id": "urn:uuid:4b6d8f0a-2c4e-5a6b-8d0f-2a4c6e8a0b2d",
  }
  work, bare, _ = _make_clone_fixture(tmp_path, CLONE_INDEX_V1, CLONE_CARDS_V1)
  _publish_clone_files(work, bare, {"mobius.json": json.dumps(manifest)})
  resolved = []

  async def resolve(_client, resolved_manifest, source_url, *, github_sign_in=False):
    resolved.append(resolved_manifest["package_id"])
    return "github:42", None, source_url

  monkeypatch.setattr(app_git, "read_committed_file", lambda *a, **k: None)
  monkeypatch.setattr(install, "_resolve_package_identity", resolve)
  staged = app_git.stage_clone(bare.as_uri(), "main", tmp_path / "transfers")
  try:
    candidate = asyncio.run(install._staged_clone_candidate(
      "https://raw.githubusercontent.com/acme/staged-fallback/main/mobius.json",
      staged, db=None,
    ))
  finally:
    git_transfers.discard_staged(staged)
  assert resolved == [manifest["package_id"]]
  assert candidate.source_identity == "github:42"


def _restart_published_history(work: Path, bare: Path, files: dict, message: str) -> str:
  """The publisher rewrites history: a parentless root, force-pushed as main."""
  env = app_git._git_env(work)
  subprocess.run(
    ["git", "-C", str(work), "checkout", "-q", "--orphan", "rewritten"],
    check=True, env=env,
  )
  for rel, text in files.items():
    (work / rel).write_text(text, encoding="utf-8")
  head = _fixture_commit(work, message)
  subprocess.run(
    ["git", "-C", str(work), "push", "-q", "--force", str(bare), "rewritten:main"],
    check=True, env=env,
  )
  return head


def test_store_update_across_a_history_restart_needs_the_owners_acceptance(
  client, auth, db, tmp_path, bypass_url_validation,
):
  """A release on rewritten history is explained, refused until the owner
  accepts that exact release, and then keeps their local edits by merging
  with the previously installed upstream as the base."""
  base = "https://raw.githubusercontent.com/example/app-restarted/main/"
  manifest = {
    "id": "restarted-history",
    "name": "Restarted history",
    "version": "1.0.0",
    "description": "Its publisher rewrote its history",
    "entry": "index.jsx",
  }
  work, bare, _ = _make_clone_fixture(tmp_path, JSX_MULTI, "", manifest)
  subprocess.run(
    ["git", "-C", str(work), "push", "-q", str(bare), "main"],
    check=True, env=app_git._git_env(work),
  )
  installed = _install_clone_fixture(
    client, auth, base, manifest, JSX_MULTI, "", bare,
  )
  assert installed.status_code == 201, installed.text
  app_id = installed.json()["id"]
  source_dir = Path(get_settings().data_dir) / "apps" / manifest["id"]
  (source_dir / "index.jsx").write_text(
    JSX_MULTI.replace("ORIGINAL TITLE", "LOCAL TITLE"),
  )
  previous = app_git.head_sha(source_dir, app_git.UPSTREAM_BRANCH)
  restarted = _restart_published_history(work, bare, {
    "mobius.json": json.dumps({**manifest, "version": "2.0.0"}),
    "index.jsx": JSX_MULTI.replace("ORIGINAL FOOTER", "SCRUBBED FOOTER"),
  }, "Scrubbed\n\n" + app_git.history_restart_message("Removed private data"))

  with patch("app.install._derive_repo_ref", return_value=(bare.as_uri(), "main")):
    preview = client.get(
      f"/api/apps/{app_id}/update-candidate-preview", headers=auth,
    )
  assert preview.status_code == 200, preview.text
  reviewed = preview.json()
  assert reviewed["upstream_commit"] == restarted
  assert reviewed["history_restart"] == {
    "declared": True, "reason": "Removed private data",
  }
  # Still the tree diff from the installed upstream, histories aside.
  assert "SCRUBBED FOOTER" in reviewed["upstream_diff"]
  assert "ORIGINAL FOOTER" in reviewed["upstream_diff"]

  def press_update(**extra):
    with patch("app.install.httpx.AsyncClient"):
      return client.post("/api/apps/install", headers=auth, json={
        "manifest_url": base + "mobius.json",
        "reviewed_source_digest": reviewed["source_digest"],
        "update_app_id": app_id,
        "reviewed_upstream_commit": reviewed["upstream_commit"],
        **extra,
      })

  refused = press_update()
  assert refused.status_code == 409, refused.text
  detail = refused.json()["detail"]
  assert detail["code"] == "upstream_history_restarted"
  assert detail["retryable"] is False
  assert "restarted this app's history" in detail["message"]
  # Untrusted publisher text stays in its own field, out of the message.
  assert "Removed private data" not in detail["message"]
  assert detail["history_restart"] == {
    "declared": True,
    "reason": "Removed private data",
    "previous_upstream_commit": previous,
    "upstream_commit": restarted,
  }
  assert app_git.head_sha(source_dir, app_git.UPSTREAM_BRANCH) == previous
  assert "LOCAL TITLE" in (source_dir / "index.jsx").read_text()

  # Acceptance binds to the exact reviewed release and never stands alone.
  unbound = client.post("/api/apps/install", headers=auth, json={
    "manifest_url": base + "mobius.json",
    "accept_history_restart": True,
  })
  assert unbound.status_code == 422
  mismatched = press_update(
    accept_history_restart=True, reviewed_upstream_commit="f" * 40,
  )
  assert mismatched.status_code == 409, mismatched.text
  assert app_git.head_sha(source_dir, app_git.UPSTREAM_BRANCH) == previous

  accepted = press_update(accept_history_restart=True)
  assert accepted.status_code == 201, accepted.text
  assert accepted.json()["mode"] == "update"
  assert accepted.json()["version"] == "2.0.0"
  merged = (source_dir / "index.jsx").read_text()
  assert "LOCAL TITLE" in merged
  assert "SCRUBBED FOOTER" in merged
  assert app_git.head_sha(source_dir, app_git.UPSTREAM_BRANCH) == restarted
  # The adopted history is the base of the next update.
  assert app_git.ref_is_ancestor(source_dir, restarted, app_git.LOCAL_BRANCH)


def test_store_update_across_an_undeclared_history_restart_says_so(
  client, auth, db, tmp_path, bypass_url_validation,
):
  base = "https://raw.githubusercontent.com/example/app-undeclared/main/"
  manifest = {
    "id": "undeclared-restart",
    "name": "Undeclared restart",
    "version": "1.0.0",
    "description": "Its publisher rewrote its history silently",
    "entry": "index.jsx",
  }
  work, bare, _ = _make_clone_fixture(tmp_path, JSX_MULTI, "", manifest)
  installed = _install_clone_fixture(
    client, auth, base, manifest, JSX_MULTI, "", bare,
  )
  assert installed.status_code == 201, installed.text
  app_id = installed.json()["id"]
  _restart_published_history(work, bare, {
    "mobius.json": json.dumps({**manifest, "version": "2.0.0"}),
  }, "Rewritten")

  refused = _press_reviewed_update(client, auth, app_id, bare, base + "mobius.json")

  assert refused.status_code == 409, refused.text
  detail = refused.json()["detail"]
  assert detail["code"] == "upstream_history_restarted"
  assert detail["history_restart"]["declared"] is False
  assert detail["history_restart"]["reason"] is None
  assert "doesn't continue your installed version's history" in detail["message"]
  assert "publisher restarted" not in detail["message"]
