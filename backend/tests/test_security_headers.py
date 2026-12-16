"""The origin owns response policy; Caddy passes it through unchanged."""

from pathlib import Path

from fastapi import Depends, FastAPI, Response
from fastapi.responses import HTMLResponse
from fastapi.testclient import TestClient

from app import main
from app.main import (
  _INERT_CONTENT_CSP, _PUBLISHED_SITE_CSP, _SHELL_CSP, _STATIC_EMBED_CSP,
  _CHAT_EMBED_CSP, app,
)
from app.response_policy import app_frame_csp, chat_embed_csp, serves_platform_code


def _headers(path="/api/health"):
  return TestClient(app).get(path).headers


def _publish_site(token, rel, body):
  import os
  from pathlib import Path
  p = Path(os.environ.get("DATA_DIR", "/tmp")) / "published" / token / rel
  p.parent.mkdir(parents=True, exist_ok=True)
  p.write_text(body, encoding="utf-8")


def test_published_site_runs_at_opaque_origin_but_keeps_frame_boundary():
  # A published /sites/ page must be sandboxed to an opaque origin (so its JS
  # cannot read the shell's localStorage/JWT) while keeping X-Frame-Options.
  token = "a1b2c3d4" * 4  # distinct 32-hex token; avoids other tests' fixtures
  _publish_site(token, "index.html", "<h1>live</h1>")
  h = TestClient(app).get(f"/sites/{token}/").headers
  assert h.get("content-security-policy") == _PUBLISHED_SITE_CSP
  assert "sandbox " in _PUBLISHED_SITE_CSP
  assert "allow-same-origin" not in _PUBLISHED_SITE_CSP
  # Do NOT lock resources to 'self' — /sites/ also serves external-asset sites.
  assert "default-src" not in _PUBLISHED_SITE_CSP
  # Frame boundary is kept for published pages (unlike the opaque embed).
  assert h.get("x-frame-options") == "SAMEORIGIN"
  assert h.get("x-content-type-options") == "nosniff"


def test_published_site_sandbox_survives_a_404_and_a_500(monkeypatch):
  # The boundary must ride the generic-404 and unhandled-500 paths too, not
  # only a successful serve — an error response must never drop the sandbox.
  h404 = TestClient(app).get("/sites/deadbeefdeadbeef/nope.html").headers
  assert h404.get("content-security-policy") == _PUBLISHED_SITE_CSP

  from app.routes import published as published_mod
  monkeypatch.setattr(
    published_mod, "_serve",
    lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError("serve boom")),
  )
  r500 = TestClient(app, raise_server_exceptions=False).get(
    "/sites/ffffffffffffffff/"
  )
  assert r500.status_code == 500
  assert r500.headers.get("content-security-policy") == _PUBLISHED_SITE_CSP


def test_bundled_caddy_does_not_override_published_site_sandbox():
  caddyfile = Path(__file__).resolve().parents[2] / "Caddyfile"
  primary = caddyfile.read_text(encoding="utf-8").split(
    "# Full backend web services", 1,
  )[0]
  assert "reverse_proxy app:8000" in primary
  assert "Content-Security-Policy" not in primary
  assert "X-Frame-Options" not in primary
  assert "sandbox allow-scripts" in _PUBLISHED_SITE_CSP
  assert "allow-same-origin" not in _PUBLISHED_SITE_CSP
  # external-asset sites must keep loading
  assert "default-src" not in _PUBLISHED_SITE_CSP


def test_speech_worker_revalidates_so_its_csp_cannot_go_stale():
  # A worker runs under the CSP of its OWN response. The speech worker carries
  # shell_csp (now with 'wasm-unsafe-eval'); if the browser cached it under
  # heuristic freshness, a device that fetched it before the WASM policy was
  # restored would keep running the stale, WASM-blocked policy. Force revalidation
  # like sw.js so the current CSP always applies.
  import os

  # The runtime serves this from the live Vite dist; the test floor is the baked
  # stub dir conftest seeds. Provide the worker there so the serving path — not a
  # 404 — is exercised.
  static = Path(os.environ["MOBIUS_BAKED_STATIC_DIR"])
  worker = static / "speech" / "pocket-tts-worker.js"
  worker.parent.mkdir(parents=True, exist_ok=True)
  if not worker.exists():
    worker.write_text("// test stub speech worker\n", encoding="utf-8")
  r = TestClient(app).get("/speech/pocket-tts-worker.js")
  assert r.status_code == 200
  assert r.headers.get("cache-control") == "no-cache, must-revalidate"
  assert "'wasm-unsafe-eval'" in (r.headers.get("content-security-policy") or "")


def test_speech_pitch_worklet_revalidates_its_stable_url():
  import os

  static = Path(os.environ["MOBIUS_BAKED_STATIC_DIR"])
  worklet = static / "speech" / "soundtouch-processor.js"
  worklet.parent.mkdir(parents=True, exist_ok=True)
  body = b"// test stub speech worklet\n"
  if not worklet.exists():
    worklet.write_bytes(body)
  else:
    body = worklet.read_bytes()

  r = TestClient(app).get(
    "/speech/soundtouch-processor.js",
    headers={"Range": "bytes=0-0"},
  )
  assert r.status_code == 200
  assert r.content == body
  assert r.headers.get("cache-control") == "no-cache, must-revalidate"


def test_speech_pitch_worklet_baked_fallback_keeps_worker_response_policy(
  monkeypatch, tmp_path,
):
  live = tmp_path / "live"
  baked = tmp_path / "baked"
  live.mkdir()
  worklet = baked / "speech" / "soundtouch-processor.js"
  worklet.parent.mkdir(parents=True)
  body = b"// baked speech worklet\n"
  worklet.write_bytes(body)
  monkeypatch.setattr(main, "_resolve_static_dir", lambda: live)
  monkeypatch.setattr(main, "_baked_dir", baked)

  r = TestClient(app).get(
    "/speech/soundtouch-processor.js",
    headers={"Range": "bytes=0-0"},
  )

  assert r.status_code == 200
  assert r.content == body
  assert r.headers.get("cache-control") == "no-cache, must-revalidate"
  assert r.headers.get("content-range") is None


def test_standard_security_headers_present():
  h = _headers()
  assert h.get("x-content-type-options") == "nosniff"
  assert h.get("x-frame-options") == "SAMEORIGIN"
  assert h.get("referrer-policy") == "strict-origin-when-cross-origin"
  assert h.get("permissions-policy") == "camera=(self), geolocation=(self)"
  assert "strict-transport-security" in h


def test_direct_shell_response_receives_the_origin_owned_policy():
  policy = _headers("/shell/").get("content-security-policy")
  assert policy == _SHELL_CSP
  assert "https://esm.sh" in policy
  assert "img-src 'self' data: blob:" in policy
  assert "'wasm-unsafe-eval'" in policy
  assert " 'unsafe-eval'" not in policy
  assert "worker-src 'self';" in policy
  assert "cross-origin-opener-policy" not in _headers()
  assert "cross-origin-embedder-policy" not in _headers()


def test_embedded_chat_allows_opaque_origin_app_ancestor():
  # Mini-apps intentionally run in an iframe without allow-same-origin. A chat
  # embed is nested below that opaque-origin ancestor, so X-Frame-Options:
  # SAMEORIGIN would make Chromium reject the otherwise same-site document.
  # The route itself is inert: no chat id or credential is accepted in its URL.
  h = _headers("/shell/embed/chat")
  assert "x-frame-options" not in h
  assert h.get("content-security-policy") == _CHAT_EMBED_CSP
  assert h.get("x-content-type-options") == "nosniff"
  assert h.get("strict-transport-security")


def test_frame_exception_is_exactly_scoped_to_embed_document():
  assert _headers("/shell/embed/chat/other").get("x-frame-options") == "SAMEORIGIN"


def test_static_embed_policy_authoritatively_replaces_route_headers(monkeypatch):
  monkeypatch.setattr(
    main,
    "_serve_app_static_asset",
    lambda *_args, **_kwargs: Response(
      status_code=418,
      headers={
        "Content-Security-Policy": "default-src 'none'",
        "X-Frame-Options": "DENY",
      },
    ),
  )

  response = TestClient(app).get("/app-embeds/by-id/999/index.html")

  assert response.status_code == 418
  policy = response.headers["content-security-policy"]
  assert policy == _STATIC_EMBED_CSP
  # A packaged app may opt into a user-opened destination tab at its own iframe
  # boundary. The destination must escape this opaque sandbox or signed-in
  # storage and same-origin requests on sites such as GitHub remain broken.
  assert "allow-popups-to-escape-sandbox" in policy
  assert "allow-same-origin" not in policy
  assert "allow-top-navigation" not in policy
  assert "'wasm-unsafe-eval'" in policy
  assert " 'unsafe-eval'" not in policy
  assert "x-frame-options" not in response.headers


def test_static_embed_names_loopback_delivery_origin_for_local_tools():
  # Starlette's in-process TestClient identifies its peer as ``testclient``;
  # production grants this exception only when BOTH the peer and Host are
  # loopback. Exercise that owning predicate directly rather than weakening it
  # to trust a spoofable Host header for the sake of the adapter fixture.
  policy = main._static_embed_csp_for_scope({
    "scheme": "http",
    "headers": [(b"host", b"127.0.0.1:8123")],
    "client": ("127.0.0.1", 49152),
  })

  assert "http://127.0.0.1:8123" in policy
  assert main.settings.frontend_origin.rstrip("/") in policy
  assert "allow-same-origin" not in policy


def test_static_embed_policy_survives_unhandled_route_exception(monkeypatch):
  def _raise(*_args, **_kwargs):
    raise RuntimeError("static asset failure")

  monkeypatch.setattr(main, "_serve_app_static_asset", _raise)

  response = TestClient(
    app,
    raise_server_exceptions=False,
  ).get("/app-embeds/by-id/999/index.html")

  assert response.status_code == 500
  assert response.headers["content-security-policy"] == _STATIC_EMBED_CSP
  assert "x-frame-options" not in response.headers


def test_bundled_caddy_keeps_only_gateway_specific_response_policy():
  """The primary proxy is pass-through; gateway host behavior stays exact."""
  caddyfile = Path(__file__).resolve().parents[2] / "Caddyfile"
  text = caddyfile.read_text(encoding="utf-8")
  primary, gateway = text.split("# Full backend web services", 1)
  assert "header" not in primary
  assert "reverse_proxy app:8000" in primary
  assert "@serviceSurface path /services/*" in gateway
  assert "?Content-Security-Policy" in gateway
  assert "frame-ancestors 'self' {$FRONTEND_ORIGIN}" in gateway
  assert "-X-Frame-Options" in gateway
  assert 'respond "Not found" 404' in gateway
  assert ">X-Content-Type-Options" not in gateway
  assert ">Permissions-Policy" not in gateway
  # Direct origin policies retain the exact scoped differences Caddy used to
  # mirror by hand.
  assert "frame-ancestors 'self'" in _SHELL_CSP
  assert "frame-ancestors" not in _CHAT_EMBED_CSP
  assert "sandbox allow-scripts" in _STATIC_EMBED_CSP
  assert "allow-same-origin" not in _STATIC_EMBED_CSP
  service_csp = next(
    line for line in (line.strip() for line in gateway.splitlines())
    if line.startswith("?Content-Security-Policy ")
  )
  assert "frame-ancestors 'self' {$FRONTEND_ORIGIN}" in service_csp
  assert "{$MOBIUS_SERVICE_GATEWAY_ORIGIN} {" in gateway


def test_backend_owns_complete_app_frame_policy():
  """Direct managed and proxied installs receive one exact frame policy."""
  gateway = "https://services.example.test"
  origin = main.settings.frontend_origin.rstrip("/")
  policy = app_frame_csp(origin, gateway)

  assert "sandbox allow-scripts" in policy
  assert "allow-popups-to-escape-sandbox" in policy
  assert "allow-same-origin" not in policy
  assert "'wasm-unsafe-eval'" in policy
  # Older WebKit-based installed apps ignore 'wasm-unsafe-eval' and gate Wasm on
  # 'unsafe-eval'; the isolated app-frame policy carries both so on-device speech
  # (Pocket TTS) can compile on those engines.
  assert "'unsafe-eval'" in policy
  assert f"frame-src {origin} {gateway}" in policy

  # The frame's origin is opaque, so 'self' matches nothing in fetch
  # directives. Every intentional same-site resource source must name the
  # origin explicitly, independent of the deployment's reverse proxy.
  for directive in (
    "default-src", "script-src", "style-src", "font-src", "connect-src",
    "img-src", "frame-src",
  ):
    sources = policy.split(f"{directive} ", 1)[1].split(";", 1)[0]
    assert origin in sources
    assert "'self'" not in sources


def test_app_frame_policy_allows_inline_fonts_like_inline_images():
  """A page previewed in the app frame may inline its font as it may its images."""
  policy = app_frame_csp("https://app.example.test")
  assert "data:" in policy.split("font-src ", 1)[1].split(";", 1)[0].split()
  for directive in (
    "default-src", "script-src", "style-src", "connect-src", "frame-src",
  ):
    sources = policy.split(f"{directive} ", 1)[1].split(";", 1)[0].split()
    assert "data:" not in sources


def test_app_frame_policy_allows_a_distinct_configured_api_origin():
  policy = app_frame_csp(
    "https://app.example.test",
    api_origin="http://localhost:8000",
  )
  assert (
    "connect-src https://app.example.test http://localhost:8000 "
    "wss://app.example.test ws://localhost:8000;"
  ) in policy
  assert "script-src https://app.example.test" in policy
  assert "img-src https://app.example.test data: blob:" in policy


def test_app_frame_live_socket_reaches_only_the_serving_origins():
  """Live rooms connect to the origin that served the frame; an accepted
  network.direct origin widens fetches and never gains a WebSocket form."""
  policy = app_frame_csp(
    "https://app.example.test", direct_origins=("https://media.example.com",),
  )
  connect = policy.split("connect-src ", 1)[1].split(";", 1)[0].split()
  assert "wss://app.example.test" in connect
  assert "https://media.example.com" in connect
  assert not any(source.startswith("ws") and "media" in source for source in connect)


def test_app_frame_policy_does_not_infer_the_backend_localhost_default():
  policy = app_frame_csp("https://app.example.test", api_origin="")
  # The ws(s) form of the origin is named too: live rooms are a WebSocket.
  assert "connect-src https://app.example.test wss://app.example.test;" in policy
  assert "localhost" not in policy


def test_app_frame_policy_drops_malformed_gateway_origin():
  policy = app_frame_csp(
    main.settings.frontend_origin,
    "https://services.example.test; script-src *",
  )
  assert "services.example.test" not in policy
  assert "script-src *" not in policy


def test_compose_keeps_optional_service_gateway_inert_by_default():
  compose = (
    Path(__file__).resolve().parents[2] / "docker-compose.yml"
  ).read_text(encoding="utf-8")
  assert (
    "MOBIUS_SERVICE_GATEWAY_ORIGIN=${MOBIUS_SERVICE_GATEWAY_ORIGIN:-}"
    in compose
  )
  assert (
    "MOBIUS_SERVICE_GATEWAY_ORIGIN=${MOBIUS_SERVICE_GATEWAY_ORIGIN:-http://services.invalid}"
    in compose
  )
  assert "https://tandoor.${DOMAIN}" not in compose


def test_opaque_embed_preflight_allows_scoped_instance_header():
  response = TestClient(app).options(
    "/api/chats/exact-chat",
    headers={
      "Origin": "null",
      "Access-Control-Request-Method": "GET",
      "Access-Control-Request-Headers": (
        "authorization,x-mobius-embed-instance"
      ),
    },
  )
  assert response.status_code == 200
  allowed = response.headers["access-control-allow-headers"].lower()
  assert "x-mobius-embed-instance" in allowed


def test_opaque_embed_preflight_allows_stream_snapshot_header():
  response = TestClient(app).options(
    "/api/chats/exact-chat/stream",
    headers={
      "Origin": "null",
      "Access-Control-Request-Method": "GET",
      "Access-Control-Request-Headers": (
        "authorization,x-mobius-embed-instance,x-mobius-stream-snapshot"
      ),
    },
  )
  assert response.status_code == 200
  allowed = response.headers["access-control-allow-headers"].lower()
  assert "x-mobius-stream-snapshot" in allowed


def test_opaque_app_preflight_allows_versioned_storage_requests():
  """Sandboxed apps can perform the runtime's versioned read/write flow.

  App frames intentionally have Origin:null. The runtime opts into an ETag
  read with X-Mobius-Version, then may send If-Match or If-None-Match on a
  conditional write. Every one of those headers must survive the browser's
  CORS preflight, and the returned ETag must be readable by app JavaScript.
  """
  client = TestClient(app)
  response = client.options(
    "/api/storage/apps/62/visited.json",
    headers={
      "Origin": "null",
      "Access-Control-Request-Method": "PUT",
      "Access-Control-Request-Headers": (
        "authorization,content-type,x-mobius-version,if-match,if-none-match"
      ),
    },
  )

  assert response.status_code == 200
  allowed = {
    header.strip().lower()
    for header in response.headers["access-control-allow-headers"].split(",")
  }
  assert {
    "authorization",
    "content-type",
    "x-mobius-version",
    "if-match",
    "if-none-match",
  } <= allowed
  # Starlette correctly puts Access-Control-Expose-Headers on the actual
  # response, not the preflight response. Check that half of the contract on a
  # simple opaque-origin request.
  actual = client.get("/api/health", headers={"Origin": "null"})
  assert actual.status_code == 200
  exposed = {
    header.strip().lower()
    for header in actual.headers["access-control-expose-headers"].split(",")
  }
  assert "etag" in exposed


def test_chat_embed_uses_absolute_sources_for_opaque_webkit_frame():
  origin = "https://app.example.test"
  policy = chat_embed_csp(origin)
  for directive in ("default-src", "script-src", "style-src", "font-src",
                    "connect-src", "img-src", "frame-src"):
    sources = policy.split(f"{directive} ", 1)[1].split(";", 1)[0].split()
    assert origin in sources
    assert "'self'" not in sources
    assert "*" not in sources
  assert "allow-same-origin" not in policy
  assert "frame-ancestors" not in policy
  assert "'unsafe-eval'" not in policy
  assert "localhost" not in policy


def test_chat_embed_loopback_delivery_is_exact_and_not_host_header_trusted():
  client = TestClient(app, base_url="http://127.0.0.1:8000",
                      client=("127.0.0.1", 50000))
  policy = client.get("/shell/embed/chat").headers["content-security-policy"]
  assert policy == chat_embed_csp(main.settings.frontend_origin, "http://127.0.0.1:8000")
  assert client.get("/shell/embed/chat", headers={"Host": "evil.example"}).headers["content-security-policy"] == _CHAT_EMBED_CSP
  remote = TestClient(app, base_url="http://127.0.0.1:8000", client=("203.0.113.4", 50000))
  assert remote.get("/shell/embed/chat").headers["content-security-policy"] == _CHAT_EMBED_CSP


def test_a_response_no_route_declared_as_platform_code_is_inert():
  # Safe by default: a route nobody classified (a new one, an API error, a
  # file download) must never run as the shell, whatever bytes it returns.
  # Only a handler that serves platform-authored code opts into the shell.
  probe = FastAPI()

  @probe.get("/new-route")
  def new_route():
    return HTMLResponse("<script>parent.stolen = localStorage</script>")

  @probe.get("/platform-page", dependencies=[Depends(serves_platform_code)])
  def platform_page():
    return HTMLResponse("<script>boot()</script>")

  probe.add_middleware(main._SecurityHeadersMiddleware)
  client = TestClient(probe)
  assert client.get("/new-route").headers["content-security-policy"] == _INERT_CONTENT_CSP
  assert client.get("/platform-page").headers["content-security-policy"] == _SHELL_CSP
  assert client.get("/missing").headers["content-security-policy"] == _INERT_CONTENT_CSP
  assert _INERT_CONTENT_CSP.startswith("sandbox;")
  assert "allow-scripts" not in _INERT_CONTENT_CSP
  assert "allow-same-origin" not in _INERT_CONTENT_CSP


def test_app_agent_chat_and_third_party_bytes_never_run_as_the_shell():
  # No path list names these any more; each is inert because its route is not
  # platform code. The API JSON routes are inert too, which changes nothing a
  # fetch() caller can observe.
  for path in (
    "/api/health",
    "/app-assets/some-app/x.html",
    "/app-assets/by-id/1/x.svg",
    "/api/proxy",
    "/api/proxy/favicon",
    "/api/chats/c1/uploads/page.html",
    "/api/chats/c1/generated-files/page.html",
    "/api/chats/c1/scratch-images/x.svg",
    "/api/community/publications/github/preview/assets/1/abc/x.svg",
    "/api/fs/read?path=/tmp/x.html",
    "/api/storage/apps/1/x.html",
    "/api/apps/7/module",
    "/api/apps/7/source/file?path=x.html",
    "/api/shared-apps/1/output/index.html",
    "/api/projects/p1/file?path=x.html",
  ):
    assert _headers(path).get("content-security-policy") == _INERT_CONTENT_CSP, path


def test_shell_document_and_platform_workers_run_under_the_shell_policy(
  monkeypatch, tmp_path,
):
  # A worker runs under the CSP of its own script response, so every worker
  # the shell constructs must come from a platform-code handler.
  (tmp_path / "index.html").write_text(
    '<script type="application/json" id="__mobius-theme__"></script>',
    encoding="utf-8",
  )
  for rel in (
    "sw.js", "sw-push.js", "vendor/pdfjs/pdf.worker.mjs",
    "speech/pocket-tts-worker.js", "speech/soundtouch-processor.js",
    "assets/worker-3f2a9c1b.js",
  ):
    (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
    (tmp_path / rel).write_text("// platform worker\n", encoding="utf-8")
  monkeypatch.setattr(main, "_resolve_static_dir", lambda: tmp_path)
  for path in (
    "/", "/shell/", "/shell/?chat=c1", "/sw.js", "/sw-push.js",
    "/vendor/pdfjs/pdf.worker.mjs", "/speech/pocket-tts-worker.js",
    "/speech/soundtouch-processor.js", "/assets/worker-3f2a9c1b.js",
    "/api/browser-bootstrap",
  ):
    response = TestClient(app).get(path)
    assert response.status_code == 200, path
    assert response.headers["content-security-policy"] == _SHELL_CSP, path


def test_app_service_documents_run_only_at_an_opaque_origin():
  for path in (
    "/api/app-services/svc/page", "/api/services/svc/page", "/api/apps/7/service/page",
  ):
    assert _headers(path).get("content-security-policy") == _PUBLISHED_SITE_CSP


def test_artifact_output_sandbox_rides_every_response_on_its_path():
  # The output route authenticates by header only, so an unauthenticated
  # direct open gets an error; that response must still carry the sandbox.
  csp = _headers("/api/projects/p1/artifacts/site/output/index.html").get(
    "content-security-policy",
  )
  assert csp.startswith("sandbox allow-scripts;")
  assert "allow-same-origin" not in csp
