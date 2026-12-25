"""Every default first-boot app installs on an empty instance.

First boot only logs a failed default-app install, so a platform contract change
that an app's `main` no longer satisfies would otherwise ship silently. The
install test fetches the packages from GitHub, so the hermetic suite skips it;
CI runs it as its own step with MOBIUS_LIVE_BOOTSTRAP=1.

Installing a package that declares `package_id` needs its GitHub repository
id. The platform's own catalog repositories are listed in
`_TRUSTED_CATALOG_REPOSITORY_IDS`, so first boot needs no API call; the table
check below asks api.github.com so that list cannot drift from the default
apps. Shared CI runners exhaust GitHub's unauthenticated rate limit, so CI
passes its workflow token as GITHUB_TOKEN and the tests send it on
api.github.com requests only.

GitHub also answers a read with a passing gateway error now and then. A new
instance retries those (`retry_bootstrap_apps`), so these tests do too; any
other failure, or one that outlasts the waits, still fails them.
"""

import asyncio
import logging
import os
import time

import httpx
import pytest

from app import models
from app.bootstrap import _CORE_BOOTSTRAP_APPS, ensure_bootstrap_apps_installed
from app.install import (
  _TRANSIENT_STATUS_CODES,
  _TRUSTED_CATALOG_REPOSITORY_IDS,
)
from app.manifest_identity import parse_root_manifest

_LIVE = pytest.mark.skipif(
  os.environ.get("MOBIUS_LIVE_BOOTSTRAP") != "1",
  reason="fetches the first-boot apps from GitHub",
)
_RETRY_WAITS_SECS = (5, 20, 60)


class _GitHubApiToken(httpx.Auth):
  """Bearer token for requests whose TLS server name is api.github.com.

  The installer connects to a pinned IP and names the real host through the
  `sni_hostname` extension, so that is the host the certificate is checked
  against. Raw-content and redirect hops to other hosts never see the token.
  """

  def __init__(self, token: str):
    self._token = token

  def auth_flow(self, request):
    if request.extensions.get("sni_hostname") == "api.github.com":
      request.headers["Authorization"] = f"Bearer {self._token}"
    yield request


def _authenticate_github_api(monkeypatch, token: str) -> None:
  auth = _GitHubApiToken(token)

  class AuthenticatedClient(httpx.AsyncClient):
    def __init__(self, *args, **kwargs):
      kwargs.setdefault("auth", auth)
      super().__init__(*args, **kwargs)

  monkeypatch.setattr(httpx, "AsyncClient", AuthenticatedClient)


def _get(cli: httpx.Client, url: str, **kwargs) -> httpx.Response:
  for wait in (*_RETRY_WAITS_SECS, None):
    try:
      response = cli.get(url, **kwargs)
    except httpx.TransportError:
      if wait is None:
        raise
    else:
      if wait is None or response.status_code not in _TRANSIENT_STATUS_CODES:
        return response.raise_for_status()
    time.sleep(wait)


@pytest.mark.parametrize("answers, waits", [
  ([503, 200], [5]),
  ([httpx.ConnectError("refused"), 200], [5]),
  ([404], []),
  ([503, 503, 503, 503], [5, 20, 60]),
])
def test_only_a_passing_failure_is_read_again(monkeypatch, answers, waits):
  slept = []
  monkeypatch.setattr(time, "sleep", slept.append)
  left = list(answers)

  def answer(_request: httpx.Request) -> httpx.Response:
    result = left.pop(0)
    if isinstance(result, Exception):
      raise result
    return httpx.Response(result)

  with httpx.Client(transport=httpx.MockTransport(answer)) as cli:
    if answers[-1] == 200:
      assert _get(cli, "https://example.test/").status_code == 200
    else:
      with pytest.raises(httpx.HTTPStatusError):
        _get(cli, "https://example.test/")
  assert (left, slept) == ([], waits)


def test_github_api_token_reaches_only_api_github_com(monkeypatch):
  seen: dict[str, str | None] = {}

  def record(request: httpx.Request) -> httpx.Response:
    seen[request.extensions["sni_hostname"]] = request.headers.get(
      "Authorization",
    )
    return httpx.Response(200)

  async def fetch_from_both_hosts():
    async with httpx.AsyncClient(transport=httpx.MockTransport(record)) as cli:
      for host in ("api.github.com", "raw.githubusercontent.com"):
        await cli.get(
          "https://192.0.2.1/", headers={"Host": host},
          extensions={"sni_hostname": host},
        )

  _authenticate_github_api(monkeypatch, "workflow-token")
  asyncio.run(fetch_from_both_hosts())

  assert seen == {
    "api.github.com": "Bearer workflow-token",
    "raw.githubusercontent.com": None,
  }


@_LIVE
def test_empty_instance_installs_every_bootstrap_app(
  db, monkeypatch, caplog,
):
  monkeypatch.delenv("MOEBIUS_SKIP_BOOTSTRAP", raising=False)
  token = os.environ.get("GITHUB_TOKEN")
  if token:
    _authenticate_github_api(monkeypatch, token)
  caplog.set_level(logging.ERROR, logger="mobius.bootstrap")

  outcome = asyncio.run(ensure_bootstrap_apps_installed(db))
  for wait in _RETRY_WAITS_SECS:
    if not outcome.pending:
      break
    # Only the apps still pending are tried again, as in the product; one that
    # failed for good stays missing, which the check below sees.
    time.sleep(wait)
    caplog.clear()
    outcome = asyncio.run(
      ensure_bootstrap_apps_installed(db, retry=outcome.pending),
    )

  assert [record.getMessage() for record in caplog.records] == []
  installed = {
    row.slug
    for row in db.query(models.App).filter(models.App.deleted_at.is_(None))
  }
  assert {app.manifest_id for app in _CORE_BOOTSTRAP_APPS} <= installed


@_LIVE
def test_every_default_package_identity_is_in_the_trusted_table():
  """A default app that declares `package_id` must not need the API on boot."""
  headers = {}
  token = os.environ.get("GITHUB_TOKEN")
  if token:
    headers["Authorization"] = f"Bearer {token}"
  expected = {}
  with httpx.Client(timeout=30, follow_redirects=True) as cli:
    for app in _CORE_BOOTSTRAP_APPS:
      root = parse_root_manifest(app.manifest_url)
      owner, repo = root.repository
      api = f"https://api.github.com/repos/{owner}/{repo}"
      # The manifest comes from the host asked for the id, so this check does
      # not also need the raw-content host.
      manifest = _get(
        cli, f"{api}/contents/{root.filename}", params={"ref": root.ref},
        headers={**headers, "Accept": "application/vnd.github.raw+json"},
      )
      if not manifest.json().get("package_id"):
        continue
      metadata = _get(cli, api, headers=headers)
      assert metadata.json()["full_name"].lower() == f"{owner}/{repo}"
      expected[(owner, repo)] = metadata.json()["id"]

  assert expected
  assert {
    key: _TRUSTED_CATALOG_REPOSITORY_IDS.get(key) for key in expected
  } == expected
