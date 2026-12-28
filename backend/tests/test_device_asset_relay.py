"""The device-asset relay is bounded, owner-only, and never retains bytes."""

import re
import shutil
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest
from test_app_fixtures import create_local_app, release_before_asset_sites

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
  assert response.json()["detail"]["code"] == "origin_not_reviewed"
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
  assert response.json()["detail"]["code"] == "origin_not_reviewed"
  assert requested == ["assets.example.com"]


def test_only_origin_refusals_carry_the_origin_not_reviewed_code(client, auth, monkeypatch):
  """The shell reads the code, so no other relay failure may borrow it."""
  app = _create_reviewed_host_app(client, auth)
  monkeypatch.setattr(
    app_runtime, "pinned_client",
    lambda **_kw: httpx.AsyncClient(
      transport=httpx.MockTransport(lambda _request: httpx.Response(500)),
    ),
  )
  monkeypatch.setattr(
    app_runtime, "validate_url_safe",
    lambda url: (url, url.split("/")[2], url.split("/")[2]),
  )

  upstream_error = _relay(client, auth, app, "https://assets.example.com/model.bin")
  not_https = _relay(client, auth, app, "http://assets.example.com/model.bin")
  oversize = client.get(
    f"/api/apps/{app['id']}/device-assets/relay",
    headers=auth,
    params={"url": "https://assets.example.com/model.bin", "offset": 0, "length": 10**9},
  )

  assert upstream_error.status_code == 502
  assert not_https.status_code == 400
  assert oversize.status_code == 413
  for response in (upstream_error, not_https, oversize):
    assert "origin_not_reviewed" not in response.text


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
  assert response.json()["detail"]["code"] == "origin_not_reviewed"


_VOICE_RELEASE = "https://github.com/mobius-os/app-voice/releases/download/models-v2"


def _create_asset_and_speech_app(client, auth):
  """An app holding both grants, reviewing only its own asset host."""
  return create_local_app(
    client, auth, name="Both Grants",
    capabilities={
      "device.asset-cache": {
        "version": 1, "reason": "Keep a public model.",
        "origins": ["https://assets.example.com"], "limits": _LIMITS,
      },
      "device.speech-models": {"version": 1, "reason": "Manage verified local voices."},
    },
  )


def _use_mock_upstream(monkeypatch, handler):
  monkeypatch.setattr(
    app_runtime, "pinned_client",
    lambda **_kw: httpx.AsyncClient(transport=httpx.MockTransport(handler)),
  )
  monkeypatch.setattr(
    app_runtime, "validate_url_safe",
    lambda url: (url, url.split("/")[2], url.split("/")[2]),
  )


def test_speech_model_relay_is_limited_to_the_voice_release_files(client, auth):
  app = _create_speech_model_app(client, auth)

  async def fake_open(url, *_args):
    return _FakeCloser(), _FakeUpstream(b"hello"), 100

  with patch("app.routes.app_runtime._open_device_asset_range", side_effect=fake_open):
    release = _relay(client, auth, app, f"{_VOICE_RELEASE}/english-q8.gguf")
    other = _relay(client, auth, app, "https://attacker.example.net/c")
    other_repo = _relay(client, auth, app, "https://github.com/attacker/repo/releases/download/v1/m.bin")

  assert release.status_code == 200, release.text
  assert other.status_code == 403
  assert other_repo.status_code == 403


def test_speech_model_install_follows_the_release_redirect_to_the_cdn(client, auth, monkeypatch):
  app = _create_speech_model_app(client, auth)
  requested = []

  def handler(request: httpx.Request) -> httpx.Response:
    requested.append(request.headers["host"])
    if request.headers["host"] == "github.com":
      return httpx.Response(
        302, headers={"location": "https://release-assets.githubusercontent.com/blob/1"},
      )
    return httpx.Response(
      206, stream=httpx.ByteStream(b"hello"),
      headers={"content-range": "bytes 0-4/100", "content-length": "5"},
    )

  _use_mock_upstream(monkeypatch, handler)
  response = _relay(client, auth, app, f"{_VOICE_RELEASE}/english-q8.gguf")

  assert response.status_code == 200, response.text
  assert response.content == b"hello"
  assert requested == ["github.com", "release-assets.githubusercontent.com"]


@pytest.mark.parametrize("path", [
  "/../../attacker/repo/releases/download/v1/m.bin",
  "/nested/english-q8.gguf",
  "/english-q8.gguf?x=1",
  "/.hidden",
  # Looks like a catalog file under the right release but is not in it.
  "/english-q4.gguf",
  "/french-q8.gguf",
  "/english-q8.gguf.exe",
])
def test_speech_catalog_match_is_exact_catalog_membership(path):
  assert app_runtime._origins_for_download(f"{_VOICE_RELEASE}{path}", [], True) == []


def test_speech_policy_is_only_for_catalog_files_of_a_speech_app():
  url = f"{_VOICE_RELEASE}/english-q8.gguf"

  assert app_runtime._origins_for_download(url, [], True) == list(app_runtime._SPEECH_MODEL_ORIGINS)
  assert app_runtime._origins_for_download(url, [], False) == []


def test_a_valid_looking_release_file_outside_the_catalog_is_refused(client, auth):
  app = _create_speech_model_app(client, auth)
  reached = []

  async def fake_open(url, *_args):
    reached.append(url)
    return _FakeCloser(), _FakeUpstream(b"hello"), 100

  with patch("app.routes.app_runtime._open_device_asset_range", side_effect=fake_open):
    unlisted = _relay(client, auth, app, f"{_VOICE_RELEASE}/english-q4.gguf")
    listed = _relay(client, auth, app, f"{_VOICE_RELEASE}/english-q8.gguf")

  assert unlisted.status_code == 403
  assert listed.status_code == 200
  assert reached == [f"{_VOICE_RELEASE}/english-q8.gguf"]


def test_speech_catalog_list_matches_the_shell_catalog():
  """The backend list and `speechModelAssets.js` cannot drift apart."""
  source = (
    Path(app_runtime.__file__).resolve().parents[3]
    / "frontend/src/lib/speech/speechModelAssets.js"
  ).read_text()
  root = re.search(r"const SPEECH_RELEASE_ROOT = '([^']+)'", source).group(1)
  # Each catalog entry is keyed by its file name and builds its url from the root.
  names = re.findall(r'^  "([^"]+)": Object\.freeze\(\{\n    url: `\$\{SPEECH_RELEASE_ROOT\}/\1`', source, re.M)

  assert root == app_runtime._SPEECH_RELEASE_ROOT
  assert len(names) == len(set(names)) == len(re.findall(r"^    url: ", source, re.M))
  assert sorted(names) == sorted(app_runtime._SPEECH_MODEL_FILES)
  assert app_runtime._SPEECH_MODEL_URLS == {f"{root}/{name}" for name in names}


def test_phonon_list_matches_the_shell_catalog():
  source = (
    Path(app_runtime.__file__).resolve().parents[3]
    / "frontend/src/lib/speech/phononModelAssets.js"
  ).read_text()
  roots = dict(re.findall(r"const (\w+_ROOT) = '([^']+)'", source))
  urls = re.findall(r"^    url: `\$\{(\w+)\}/([^`]+)`", source, re.M)

  assert len(urls) == len(re.findall(r"^    url: ", source, re.M))
  assert {f"{roots[root]}/{name}" for root, name in urls} == app_runtime._PHONON_URLS


def test_phonon_downloads_only_its_catalog_files():
  origins = app_runtime._origins_for_download
  for url in app_runtime._PHONON_URLS:
    assert origins(url, [], True) == list(app_runtime._PHONON_ORIGINS)
    assert origins(url, [], False) == []
    assert origins(f"{url}?x=1", [], True) == []
  assert origins(f"{app_runtime._PHONON_MODEL_ROOT}/model.safetensors", [], True) == []
  moving = app_runtime._PHONON_MODEL_ROOT.rsplit("/", 1)[0] + "/main/model.q8.gguf"
  assert origins(moving, [], True) == []


@pytest.mark.parametrize(("location", "status"), [
  ("https://us.aws.cdn.hf.co/blob/1", 200),
  ("https://cdn-lfs-eu-1.hf.co/blob/1", 200),
  ("https://nothf.co/blob/1", 403),
  ("https://hf.co.attacker.example.net/blob/1", 403),
  ("https://us.aws.cdn.hf.co:8443/blob/1", 403),
  ("https://release-assets.githubusercontent.com/blob/1", 403),
])
def test_phonon_redirects_stay_with_hugging_face(client, auth, monkeypatch, location, status):
  app = _create_speech_model_app(client, auth)

  def handler(request: httpx.Request) -> httpx.Response:
    if request.headers["host"] == "huggingface.co":
      return httpx.Response(302, headers={"location": location})
    return httpx.Response(
      206, stream=httpx.ByteStream(b"hello"),
      headers={"content-range": "bytes 0-4/100", "content-length": "5"},
    )

  _use_mock_upstream(monkeypatch, handler)
  response = _relay(client, auth, app, f"{app_runtime._PHONON_MODEL_ROOT}/model.q8.gguf")

  assert response.status_code == status, response.text


def test_app_with_both_grants_cannot_fetch_other_github_urls(client, auth):
  app = _create_asset_and_speech_app(client, auth)
  reached = []

  async def fake_open(url, *_args):
    reached.append(url)
    return _FakeCloser(), _FakeUpstream(b"hello"), 100

  with patch("app.routes.app_runtime._open_device_asset_range", side_effect=fake_open):
    github = _relay(client, auth, app, "https://github.com/attacker/repo/raw/main/payload.bin")
    cdn = _relay(client, auth, app, "https://objects.githubusercontent.com/attacker/payload.bin")
    own = _relay(client, auth, app, "https://assets.example.com/model.bin")
    catalog = _relay(client, auth, app, f"{_VOICE_RELEASE}/english-q8.gguf")

  assert github.status_code == 403
  assert cdn.status_code == 403
  assert own.status_code == 200
  assert catalog.status_code == 200
  assert reached == [
    "https://assets.example.com/model.bin",
    f"{_VOICE_RELEASE}/english-q8.gguf",
  ]


def test_app_with_both_grants_gets_no_release_cdn_redirects_on_its_own_asset(
  client, auth, monkeypatch,
):
  app = _create_asset_and_speech_app(client, auth)
  requested = []

  def handler(request: httpx.Request) -> httpx.Response:
    requested.append(request.headers["host"])
    return httpx.Response(
      302, headers={"location": "https://release-assets.githubusercontent.com/blob/1"},
    )

  _use_mock_upstream(monkeypatch, handler)
  response = _relay(client, auth, app, "https://assets.example.com/model.bin")

  assert response.status_code == 403, response.text
  assert requested == ["assets.example.com"]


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


_NAMED = "https://models.example.com/model.bin"
_NETWORK = "https://assets.example.com/model.bin"


def _save_with_the_previous_release(client, auth, monkeypatch, app):
  """Rename the app as a rolled-back release would, and return what it stored."""
  with monkeypatch.context() as older_release:
    release_before_asset_sites(older_release)
    renamed = client.patch(f"/api/apps/{app['id']}", headers=auth, json={"name": "Renamed"})
  assert renamed.status_code == 200, renamed.text
  return renamed.json()["capability_contract"]["runtime"]


def _relay_statuses(client, auth, app, *urls):
  async def fake_open(*_args):
    return _FakeCloser(), _FakeUpstream(b"hello"), 100

  with patch("app.routes.app_runtime._open_device_asset_range", side_effect=fake_open):
    return [_relay(client, auth, app, url).status_code for url in urls]


@pytest.mark.parametrize("has_network_sites", [True, False])
def test_named_sites_stay_the_grant_after_the_previous_release_saves_the_app(
  client, auth, monkeypatch, has_network_sites,
):
  capabilities = {
    "device.asset-cache": {
      "version": 1, "limits": _LIMITS, "origins": ["https://models.example.com"],
    },
  }
  if has_network_sites:
    capabilities["network.direct"] = {
      "version": 1, "origins": ["https://assets.example.com"],
    }
  app = create_local_app(client, auth, name="Models", capabilities=capabilities)

  saved = _save_with_the_previous_release(client, auth, monkeypatch, app)

  assert "download_origins" not in saved["device.asset-cache"]
  assert _relay_statuses(client, auth, app, _NAMED, _NETWORK) == [200, 403]


def test_an_app_that_never_named_sites_keeps_its_network_sites_after_that_save(
  client, auth, monkeypatch,
):
  app = _create_reviewed_host_app(client, auth)

  _save_with_the_previous_release(client, auth, monkeypatch, app)

  assert _relay_statuses(client, auth, app, _NETWORK, _NAMED) == [200, 403]


def test_nothing_is_downloadable_until_reapply_when_the_applied_source_is_unreadable(
  client, auth, monkeypatch,
):
  app = _create_reviewed_host_app(client, auth, origins=["https://models.example.com"])
  _save_with_the_previous_release(client, auth, monkeypatch, app)
  shutil.rmtree(Path(app["source_dir"]) / ".git")

  assert _relay_statuses(client, auth, app, _NAMED, _NETWORK) == [403, 403]

  reapplied = client.post(
    "/api/apps/apply", headers=auth, json={"source_dir": app["source_dir"]},
  )
  assert reapplied.status_code == 200, reapplied.text
  assert _relay_statuses(client, auth, app, _NAMED, _NETWORK) == [200, 403]
