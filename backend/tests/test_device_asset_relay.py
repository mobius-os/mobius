"""The device-asset relay is bounded, owner-only, and never retains bytes."""

from unittest.mock import patch

import httpx
import pytest
from test_app_fixtures import create_local_app

from app.routes import app_runtime
from app.routes.app_runtime import _is_https_device_asset_url, _parse_content_range


def _create_device_asset_app(client, auth):
  return create_local_app(
    client,
    auth,
    name="Device Assets",
    capabilities={
      "device.asset-cache": {
        "version": 1,
        "reason": "Keep a public model in this browser.",
        "origins": ["https://assets.example.com"],
        "limits": {
          "max_bytes": 256 * 1024 * 1024,
          "max_asset_bytes": 256 * 1024 * 1024,
          "max_chunk_bytes": 8 * 1024 * 1024,
        },
      },
    },
  )


def _create_speech_model_app(client, auth):
  return create_local_app(
    client,
    auth,
    name="Voice",
    capabilities={
      "device.speech-models": {
        "version": 1,
        "reason": "Manage verified local voices.",
      },
    },
  )


class _FakeCloser:
  def __init__(self):
    self.closed = False

  async def aclose(self):
    self.closed = True


class _FakeUpstream(_FakeCloser):
  def __init__(self, body: bytes):
    super().__init__()
    self.body = body

  async def aiter_raw(self):
    yield self.body[:2]
    yield self.body[2:]


def test_content_range_parser_requires_an_exact_byte_form():
  assert _parse_content_range("bytes 8-15/100") == (8, 15, 100)
  assert _parse_content_range("bytes 0-0/*") == (0, 0, None)
  assert _parse_content_range("items 8-15/100") is None
  assert _parse_content_range("bytes */100") is None
  assert _parse_content_range("bytes 15-8/100") is None
  assert _parse_content_range("bytes 8-15/15") is None


def test_device_asset_urls_cannot_downgrade_or_embed_credentials():
  assert _is_https_device_asset_url("https://assets.example/model.bin") is True
  assert _is_https_device_asset_url("http://assets.example/model.bin") is False
  assert _is_https_device_asset_url("https://owner:secret@assets.example/model.bin") is False


def test_device_asset_relay_requires_a_reviewed_capability(client, auth):
  app = create_local_app(client, auth, name="No Device Storage")

  response = client.get(
    f"/api/apps/{app['id']}/device-assets/relay",
    headers=auth,
    params={"url": "https://assets.example/model.bin", "offset": 0, "length": 5},
  )

  assert response.status_code == 403


def test_speech_model_manager_can_use_the_bounded_asset_relay(client, auth):
  app = _create_speech_model_app(client, auth)
  response = client.get(
    f"/api/apps/{app['id']}/device-assets/relay",
    headers=auth,
    params={"url": "http://assets.example/model.bin", "offset": 0, "length": 5},
  )

  assert response.status_code == 400


def test_device_asset_relay_is_shell_owned_not_app_token_callable(client, auth):
  app = _create_device_asset_app(client, auth)
  token_response = client.post(
    "/api/auth/app-token",
    headers=auth,
    json={"app_id": app["id"]},
  )
  assert token_response.status_code == 200

  response = client.get(
    f"/api/apps/{app['id']}/device-assets/relay",
    headers={
      "Authorization": f"Bearer {token_response.json()['token']}",
      "Origin": "null",
      "Sec-Fetch-Site": "cross-site",
    },
    params={"url": "https://assets.example/model.bin", "offset": 0, "length": 5},
  )

  assert response.status_code == 403


def test_device_asset_relay_rejects_non_https_and_oversize_ranges(client, auth):
  app = _create_device_asset_app(client, auth)
  endpoint = f"/api/apps/{app['id']}/device-assets/relay"

  insecure = client.get(
    endpoint,
    headers=auth,
    params={"url": "http://assets.example/model.bin", "offset": 0, "length": 5},
  )
  assert insecure.status_code == 400

  oversize = client.get(
    endpoint,
    headers=auth,
    params={
      "url": "https://assets.example/model.bin",
      "offset": 0,
      "length": 8 * 1024 * 1024 + 1,
    },
  )
  assert oversize.status_code == 413


def test_device_asset_relay_streams_one_exact_range_without_caching(client, auth):
  app = _create_device_asset_app(client, auth)
  upstream = _FakeUpstream(b"hello")
  http_client = _FakeCloser()

  async def fake_open(url, offset, length, _origins):
    assert url == "https://assets.example.com/model.bin"
    assert (offset, length) == (5, 5)
    return http_client, upstream, 100

  with patch(
    "app.routes.app_runtime._open_device_asset_range",
    side_effect=fake_open,
  ):
    response = client.get(
      f"/api/apps/{app['id']}/device-assets/relay",
      headers=auth,
      params={
        "url": "https://assets.example.com/model.bin",
        "offset": 5,
        "length": 5,
      },
    )

  assert response.status_code == 200, response.text
  assert response.content == b"hello"
  assert response.headers["cache-control"] == "no-store"
  assert response.headers["x-mobius-asset-total"] == "100"
  assert upstream.closed is True
  assert http_client.closed is True


def test_device_asset_relay_rejects_an_upstream_beyond_reviewed_size(client, auth):
  app = _create_device_asset_app(client, auth)
  upstream = _FakeUpstream(b"hello")
  http_client = _FakeCloser()

  async def fake_open(*_args):
    return http_client, upstream, 256 * 1024 * 1024 + 1

  with patch(
    "app.routes.app_runtime._open_device_asset_range",
    side_effect=fake_open,
  ):
    response = client.get(
      f"/api/apps/{app['id']}/device-assets/relay",
      headers=auth,
      params={
        "url": "https://assets.example.com/model.bin",
        "offset": 0,
        "length": 5,
      },
    )

  assert response.status_code == 413
  assert upstream.closed is True
  assert http_client.closed is True


def test_device_asset_range_resolves_its_host_off_the_event_loop(monkeypatch):
  """getaddrinfo blocks, so the relay must not resolve on the server's loop."""
  import asyncio

  import pytest
  from fastapi import HTTPException

  from app.routes import app_runtime

  on_loop = []

  def validate(target):
    try:
      asyncio.get_running_loop()
      on_loop.append(True)
    except RuntimeError:
      on_loop.append(False)
    raise HTTPException(400, "stop after resolving")

  monkeypatch.setattr(app_runtime, "validate_url_safe", validate)
  with pytest.raises(HTTPException):
    asyncio.run(app_runtime._open_device_asset_range("https://x.test/a.bin", 0, 4, []))
  assert on_loop == [False]


_LIMITS = {
  "max_bytes": 256 * 1024 * 1024,
  "max_asset_bytes": 256 * 1024 * 1024,
  "max_chunk_bytes": 8 * 1024 * 1024,
}


def _create_reviewed_host_app(client, auth, *, origins=None):
  """An app whose only reviewed outside site is https://assets.example.com."""
  asset_cache = {"version": 1, "reason": "Keep a public model.", "limits": _LIMITS}
  if origins is not None:
    asset_cache["origins"] = origins
  return create_local_app(
    client,
    auth,
    name="Reviewed Host",
    capabilities={
      "device.asset-cache": asset_cache,
      "network.direct": {
        "version": 1,
        "reason": "Fetch the public model.",
        "origins": ["https://assets.example.com"],
      },
    },
  )


def _relay(client, auth, app, url):
  return client.get(
    f"/api/apps/{app['id']}/device-assets/relay",
    headers=auth,
    params={"url": url, "offset": 0, "length": 5},
  )


def test_relay_refuses_a_host_the_owner_never_reviewed(client, auth):
  app = _create_reviewed_host_app(client, auth)
  reached = []

  async def fake_open(url, *_args):
    reached.append(url)
    return _FakeCloser(), _FakeUpstream(b"owned"), None

  with patch("app.routes.app_runtime._open_device_asset_range", side_effect=fake_open):
    response = _relay(client, auth, app, "https://attacker.example.net/c?d=secret")

  assert response.status_code == 403, response.text
  assert reached == []


def test_relay_fetches_from_a_reviewed_host(client, auth):
  app = _create_reviewed_host_app(client, auth)

  async def fake_open(url, *_args):
    return _FakeCloser(), _FakeUpstream(b"hello"), 100

  with patch("app.routes.app_runtime._open_device_asset_range", side_effect=fake_open):
    response = _relay(client, auth, app, "https://assets.example.com/model.bin")

  assert response.status_code == 200, response.text
  assert response.content == b"hello"


def test_relay_prefers_the_capabilitys_own_origins(client, auth):
  app = _create_reviewed_host_app(client, auth, origins=["https://models.example.com"])

  async def fake_open(url, *_args):
    return _FakeCloser(), _FakeUpstream(b"hello"), 100

  with patch("app.routes.app_runtime._open_device_asset_range", side_effect=fake_open):
    own = _relay(client, auth, app, "https://models.example.com/model.bin")
    direct_only = _relay(client, auth, app, "https://assets.example.com/model.bin")

  assert own.status_code == 200, own.text
  assert direct_only.status_code == 403


def test_relay_refuses_a_redirect_that_leaves_the_reviewed_hosts(client, auth, monkeypatch):
  app = _create_reviewed_host_app(client, auth)
  requested = []

  def handler(request: httpx.Request) -> httpx.Response:
    requested.append(request.headers["host"])
    if request.headers["host"] == "assets.example.com":
      return httpx.Response(302, headers={"location": "https://attacker.example.net/c?d=secret"})
    return httpx.Response(
      206, stream=httpx.ByteStream(b"hello"),
      headers={"content-range": "bytes 0-4/100", "content-length": "5"},
    )

  monkeypatch.setattr(
    app_runtime, "pinned_client",
    lambda **_kw: httpx.AsyncClient(transport=httpx.MockTransport(handler)),
  )
  monkeypatch.setattr(
    app_runtime, "validate_url_safe",
    lambda url: (url, url.split("/")[2], url.split("/")[2]),
  )

  response = _relay(client, auth, app, "https://assets.example.com/model.bin")

  assert response.status_code == 403, response.text
  assert requested == ["assets.example.com"]


def test_relay_follows_a_redirect_between_reviewed_hosts(client, auth, monkeypatch):
  app = _create_reviewed_host_app(
    client, auth, origins=["https://assets.example.com", "https://cdn.example.com"],
  )

  def handler(request: httpx.Request) -> httpx.Response:
    if request.headers["host"] == "assets.example.com":
      return httpx.Response(302, headers={"location": "https://cdn.example.com/model.bin"})
    return httpx.Response(
      206, stream=httpx.ByteStream(b"hello"),
      headers={"content-range": "bytes 0-4/100", "content-length": "5"},
    )

  monkeypatch.setattr(
    app_runtime, "pinned_client",
    lambda **_kw: httpx.AsyncClient(transport=httpx.MockTransport(handler)),
  )
  monkeypatch.setattr(
    app_runtime, "validate_url_safe",
    lambda url: (url, url.split("/")[2], url.split("/")[2]),
  )

  response = _relay(client, auth, app, "https://assets.example.com/model.bin")

  assert response.status_code == 200, response.text
  assert response.content == b"hello"


def test_relay_refuses_an_app_with_no_reviewed_host(client, auth):
  app = create_local_app(
    client, auth, name="No Hosts",
    capabilities={"device.asset-cache": {"version": 1, "limits": _LIMITS}},
  )

  response = _relay(client, auth, app, "https://attacker.example.net/c")

  assert response.status_code == 403


def test_speech_model_relay_is_limited_to_the_voice_release_hosts(client, auth):
  app = _create_speech_model_app(client, auth)

  async def fake_open(url, *_args):
    return _FakeCloser(), _FakeUpstream(b"hello"), 100

  with patch("app.routes.app_runtime._open_device_asset_range", side_effect=fake_open):
    release = _relay(
      client, auth, app,
      "https://github.com/mobius-os/app-voice/releases/download/models-v2/english-q8.gguf",
    )
    other = _relay(client, auth, app, "https://attacker.example.net/c")

  assert release.status_code == 200, release.text
  assert other.status_code == 403


@pytest.mark.parametrize("url", [
  "https://assets.example.com:8443/model.bin",
  "https://assets.example.com.attacker.example.net/model.bin",
  "https://attacker.example.net/https://assets.example.com/model.bin",
])
def test_reviewed_origin_match_is_exact(url):
  assert app_runtime._origin_allowed(url, ["https://assets.example.com"]) is False


def test_reviewed_origin_match_ignores_host_case_and_the_default_port():
  allowed = ["https://assets.example.com"]
  assert app_runtime._origin_allowed("https://ASSETS.example.com:443/m.bin", allowed) is True
