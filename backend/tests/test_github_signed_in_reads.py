"""Installs and update checks read GitHub signed in as the owner, and only GitHub."""

from __future__ import annotations

import asyncio
import base64
import shutil
import subprocess

import httpx
import pytest
from fastapi import HTTPException

from app import app_git, install, models, private_shares


TOKEN = "owner-token-123"
BASIC = base64.b64encode(f"x-access-token:{TOKEN}".encode()).decode()


@pytest.fixture
def signed_in(monkeypatch):
  from app import github_auth

  monkeypatch.setattr(github_auth, "get_token", lambda: TOKEN)


def _fetch(url: str, answer, *, github_sign_in: bool = True) -> list[httpx.Request]:
  """GET ``url`` through the installer's fetcher; ``answer`` maps a request to a response."""
  seen: list[httpx.Request] = []

  def handle(request: httpx.Request) -> httpx.Response:
    seen.append(request)
    return answer(request)

  async def run() -> bytes:
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
      return await install._http_get(client, url, 1024, github_sign_in=github_sign_in)

  asyncio.run(run())
  return seen


@pytest.fixture(autouse=True)
def _no_dns(monkeypatch):
  def validate(url):
    host = httpx.URL(url).host
    return url, host, host

  monkeypatch.setattr(install, "_validate_url_safe", validate)


def _authorization(request: httpx.Request) -> str | None:
  return request.headers.get("Authorization")


@pytest.mark.parametrize("url", [
  "https://raw.githubusercontent.com/octo/app/main/mobius.json",
  "https://api.github.com/repos/octo/app",
  "https://github.com/octo/app/raw/main/mobius.json",
])
def test_github_reads_carry_the_owner_token(signed_in, url):
  seen = _fetch(url, lambda _request: httpx.Response(200, content=b"{}"))
  assert [_authorization(request) for request in seen] == [f"Bearer {TOKEN}"]


@pytest.mark.parametrize("url", [
  "https://example.test/app/mobius.json",
  "http://raw.githubusercontent.com/octo/app/main/mobius.json",
  "https://raw.githubusercontent.com:8443/octo/app/main/mobius.json",
  "https://raw.githubusercontent.com.evil.test/octo/app/main/mobius.json",
])
def test_other_hosts_and_plain_http_never_see_the_token(signed_in, url):
  seen = _fetch(url, lambda _request: httpx.Response(200, content=b"{}"))
  assert [_authorization(request) for request in seen] == [None]


def test_reads_outside_app_installs_never_carry_the_owner_token(signed_in):
  # Skills and catalogs fetch through the same helper; only app installs and
  # updates read GitHub signed in.
  seen = _fetch(
    "https://raw.githubusercontent.com/octo/private-notes/main/SKILL.md",
    lambda _request: httpx.Response(200, content=b"{}"),
    github_sign_in=False,
  )
  assert [_authorization(request) for request in seen] == [None]


def test_no_github_connection_reads_anonymously(monkeypatch):
  from app import github_auth

  monkeypatch.setattr(github_auth, "get_token", lambda: None)
  seen = _fetch(
    "https://raw.githubusercontent.com/octo/app/main/mobius.json",
    lambda _request: httpx.Response(200, content=b"{}"),
  )
  assert [_authorization(request) for request in seen] == [None]


def test_a_redirect_off_github_drops_the_token_for_the_rest_of_the_chain(signed_in):
  hops = {
    "raw.githubusercontent.com": "https://cdn.example.test/blob",
    "cdn.example.test": "https://api.github.com/repos/octo/app",
  }

  def answer(request: httpx.Request) -> httpx.Response:
    target = hops.get(request.url.host)
    if target:
      return httpx.Response(302, headers={"Location": target})
    return httpx.Response(200, content=b"{}")

  seen = _fetch("https://raw.githubusercontent.com/octo/app/main/mobius.json", answer)

  assert [(request.url.host, _authorization(request)) for request in seen] == [
    ("raw.githubusercontent.com", f"Bearer {TOKEN}"),
    ("cdn.example.test", None),
    ("api.github.com", None),
  ]


def test_a_redirect_within_github_stays_signed_in(signed_in):
  def answer(request: httpx.Request) -> httpx.Response:
    if request.url.host == "api.github.com":
      return httpx.Response(301, headers={
        "Location": "https://raw.githubusercontent.com/octo/renamed/main/mobius.json",
      })
    return httpx.Response(200, content=b"{}")

  seen = _fetch("https://api.github.com/repos/octo/app", answer)

  assert [_authorization(request) for request in seen] == [f"Bearer {TOKEN}"] * 2


def test_a_refused_token_still_reads_public_apps_anonymously(signed_in):
  def answer(request: httpx.Request) -> httpx.Response:
    if _authorization(request):
      return httpx.Response(401, json={"message": "Bad credentials"})
    return httpx.Response(200, content=b"{}")

  seen = _fetch("https://raw.githubusercontent.com/octo/app/main/mobius.json", answer)

  assert [_authorization(request) for request in seen] == [f"Bearer {TOKEN}", None]


def test_app_manifest_and_package_size_reads_are_signed_in(signed_in):
  seen: list[httpx.Request] = []

  def handle(request: httpx.Request) -> httpx.Response:
    seen.append(request)
    return httpx.Response(200, content=b"not json", headers={"Content-Length": "8"})

  async def run():
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
      size = await install._remote_file_size(
        client, "https://raw.githubusercontent.com/octo/shared/main/index.jsx",
      )
      with pytest.raises(HTTPException):
        await install._fetch_and_validate_manifest(
          client, manifest_url="https://raw.githubusercontent.com/octo/shared/main/mobius.json",
          manifest=None, raw_base=None,
        )
      return size

  assert asyncio.run(run()) == 8
  assert [(request.method, _authorization(request)) for request in seen] == [
    ("HEAD", f"Bearer {TOKEN}"), ("GET", f"Bearer {TOKEN}"),
  ]


def test_repository_identity_lookup_is_signed_in(signed_in):
  seen: list[httpx.Request] = []

  def handle(request: httpx.Request) -> httpx.Response:
    seen.append(request)
    return httpx.Response(200, json={"id": 42, "full_name": "Octo/Private-App"})

  async def run():
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
      return await install._fetch_github_repository(client, "octo", "private-app")

  assert asyncio.run(run()) == (42, "Octo", "Private-App")
  assert [_authorization(request) for request in seen] == [f"Bearer {TOKEN}"]


# --- Git transfers ------------------------------------------------------------


def test_only_https_github_transfers_are_signed_in(signed_in, monkeypatch):
  monkeypatch.delenv("GIT_CONFIG_COUNT", raising=False)
  config = app_git._github_transfer_config("https://github.com/octo/app.git")
  assert config == {
    "GIT_CONFIG_COUNT": "3",
    "GIT_CONFIG_KEY_0": "credential.helper",
    "GIT_CONFIG_VALUE_0": "",
    "GIT_CONFIG_KEY_1": "http.followRedirects",
    "GIT_CONFIG_VALUE_1": "false",
    "GIT_CONFIG_KEY_2": "http.https://github.com/.extraheader",
    "GIT_CONFIG_VALUE_2": f"Authorization: Basic {BASIC}",
  }
  for url in (
    "http://github.com/octo/app.git",
    "https://gitlab.com/octo/app.git",
    "https://github.com.evil.test/octo/app.git",
    "https://user:pass@github.com/octo/app.git",
    "https://github.com:8443/octo/app.git",
    "git@github.com:octo/app.git",
    "/srv/repos/app.git",
  ):
    assert app_git._github_transfer_config(url) == {}, url


def test_signing_in_keeps_config_already_in_the_environment(signed_in, monkeypatch):
  monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
  config = app_git._github_transfer_config("https://github.com/octo/app.git")
  assert config["GIT_CONFIG_COUNT"] == "4"
  assert "GIT_CONFIG_KEY_0" not in config
  assert config["GIT_CONFIG_KEY_3"] == "http.https://github.com/.extraheader"


def _upstream(tmp_path):
  """A local repository standing in for https://github.com/octo/shared."""
  remote = tmp_path / "remote"
  remote.mkdir()
  for args in (
    ("init", "-q", "-b", "main"),
    ("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "one"),
  ):
    subprocess.run(["git", "-C", str(remote), *args], check=True, capture_output=True)
  sha = subprocess.run(
    ["git", "-C", str(remote), "rev-parse", "HEAD"],
    check=True, capture_output=True, text=True,
  ).stdout.strip()
  return remote, sha


@pytest.fixture
def github_stand_in(tmp_path, monkeypatch):
  """Point https://github.com/octo/shared.git at a local repository."""
  import os

  remote, sha = _upstream(tmp_path)
  with open(os.environ["GIT_CONFIG_GLOBAL"], "a", encoding="utf-8") as config:
    config.write(f'[url "{remote}"]\n\tinsteadOf = https://github.com/octo/shared.git\n')
  return sha


def _record_git(monkeypatch) -> list[tuple[list[str], dict]]:
  commands: list[tuple[list[str], dict]] = []
  real = app_git.subprocess.Popen

  def popen(cmd, *args, **kwargs):
    commands.append((list(cmd), dict(kwargs.get("env") or {})))
    return real(cmd, *args, **kwargs)

  monkeypatch.setattr(app_git.subprocess, "Popen", popen)
  return commands


def test_a_signed_in_clone_keeps_the_token_out_of_argv_and_the_checkout(
  signed_in, github_stand_in, tmp_path, monkeypatch,
):
  commands = _record_git(monkeypatch)

  staged = app_git.stage_clone(
    "https://github.com/octo/shared.git", github_stand_in, tmp_path / "stage",
  )
  try:
    assert staged.sha == github_stand_in
    fetches = [env for cmd, env in commands if "fetch" in cmd]
    assert len(fetches) == 1
    assert f"Authorization: Basic {BASIC}" in fetches[0].values()
    assert not any(TOKEN in arg or BASIC in arg for cmd, _ in commands for arg in cmd)
    assert not any(
      BASIC in value for cmd, env in commands if "fetch" not in cmd for value in env.values()
    )
    saved = (staged.path / ".git" / "config").read_text()
    assert BASIC not in saved and "extraheader" not in saved.lower()
    assert "https://github.com/octo/shared.git" in saved
  finally:
    shutil.rmtree(staged.path, ignore_errors=True)


def _failing_signed_in_fetch(monkeypatch, stderr: str) -> list[dict]:
  attempts: list[dict] = []
  real = app_git._run

  def run(repo, *args, env=None, **kwargs):
    if "fetch" in args:
      attempts.append(dict(env or {}))
      if any("extraheader" in value for value in (env or {}).values()):
        raise subprocess.CalledProcessError(128, ["git", "fetch"], "", stderr)
    return real(repo, *args, env=env, **kwargs)

  monkeypatch.setattr(app_git, "_run", run)
  return attempts


@pytest.mark.parametrize("stderr", [
  # What Git prints for a refused token when no helper or prompt may answer.
  "error: unable to read askpass response from '/bin/false'\n"
  "fatal: could not read Username for 'https://github.com': terminal prompts disabled",
  "fatal: unable to access 'https://github.com/octo/shared.git/': The requested URL returned error: 401",
  "remote: Invalid username or token.\nfatal: Authentication failed for 'https://github.com/octo/shared.git/'",
  "fatal: unable to access 'https://github.com/octo/shared.git/': The requested URL returned error: 301",
])
def test_a_refused_token_or_redirect_retries_the_transfer_anonymously(
  signed_in, github_stand_in, tmp_path, monkeypatch, stderr,
):
  attempts = _failing_signed_in_fetch(monkeypatch, stderr)

  staged = app_git.stage_clone(
    "https://github.com/octo/shared.git", github_stand_in, tmp_path / "stage",
  )

  shutil.rmtree(staged.path, ignore_errors=True)
  assert staged.sha == github_stand_in
  assert len(attempts) == 2
  assert not any("extraheader" in value for value in attempts[1].values())


def test_a_repository_github_hides_is_reported_as_access_denied(
  signed_in, github_stand_in, tmp_path, monkeypatch,
):
  attempts = _failing_signed_in_fetch(
    monkeypatch,
    "remote: Repository not found.\n"
    "fatal: repository 'https://github.com/octo/shared.git/' not found",
  )

  with pytest.raises(app_git.GitTransferFailed) as raised:
    app_git.stage_clone(
      "https://github.com/octo/shared.git", github_stand_in, tmp_path / "stage",
    )

  assert raised.value.access_denied is True
  assert raised.value.transient is False
  assert len(attempts) == 1


# --- Update checks ------------------------------------------------------------


def _installed_shared_app(db, tmp_path, repository: str) -> models.App:
  source = tmp_path / "installed"
  source.mkdir()
  for args in (
    ("init", "-q", "-b", "main"),
    ("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "one"),
    ("branch", app_git.UPSTREAM_BRANCH),
  ):
    subprocess.run(["git", "-C", str(source), *args], check=True, capture_output=True)
  row = models.App(
    name="Pocket List", description="", jsx_source="", source_dir=str(source),
    slug="pocket-list", cross_app_access="none", share_with_apps="none",
    offline_capable=False,
    manifest_url=f"https://raw.githubusercontent.com/{repository}/main/mobius.json",
  )
  db.add(row)
  db.commit()
  return row


@pytest.mark.parametrize("received", [True, False])
def test_update_check_says_when_a_shared_apps_access_was_removed(
  client, auth, db, tmp_path, monkeypatch, received,
):
  from app.routes import apps

  shutil.rmtree(private_shares._root(), ignore_errors=True)
  row = _installed_shared_app(db, tmp_path, "sharer/mobius-pocket-list")
  if received:
    private_shares.write_received(private_shares.new_received(
      repository="sharer/mobius-pocket-list", repository_id=77,
      from_login="sharer", from_avatar_url="",
    ))

  async def refused(*_args, **_kwargs):
    raise app_git.GitTransferFailed(
      "fatal: repository not found", transient=False, access_denied=True,
    )

  monkeypatch.setattr(apps, "_fetch_update_commit", refused)
  try:
    response = client.get(f"/api/apps/{row.id}/update-check", headers=auth)
  finally:
    shutil.rmtree(private_shares._root(), ignore_errors=True)

  assert response.status_code == 200, response.text
  assert response.json()["update_available"] is None
  assert response.json()["source_access"] == ("removed" if received else None)


# --- Only the sharer's pushes reach the people they invited --------------------

SHARER_ID = 7
SHARED = "sharer/mobius-pocket-list"
SENT = "c" * 40


@pytest.fixture
def github_activity(signed_in, monkeypatch):
  """GitHub's repository and activity answers; set ``latest`` to the branch's last change."""
  state = {
    "latest": {"actor": {"login": "sharer", "id": SHARER_ID}, "after": SENT},
    "status": 200,
    "seen": [],
  }

  def handle(request: httpx.Request) -> httpx.Response:
    state["seen"].append(request)
    if state["status"] != 200:
      return httpx.Response(state["status"], json={"message": "Unavailable"})
    if request.url.path == "/repositories/77":
      # Renamed since the invitation: the owner id still matches.
      return httpx.Response(200, json={
        "full_name": "Sharer-Renamed/mobius-pocket-list",
        "owner": {"login": "Sharer-Renamed", "id": SHARER_ID},
      })
    if request.url.path == "/repos/Sharer-Renamed/mobius-pocket-list/activity":
      return httpx.Response(200, json=[state["latest"]] if state["latest"] else [])
    return httpx.Response(404, json={"message": "Not Found"})

  def client(token, *, timeout=30):
    assert token == TOKEN
    return httpx.AsyncClient(
      base_url="https://api.github.com", transport=httpx.MockTransport(handle),
    )

  monkeypatch.setattr(private_shares, "github_api_client", client)
  shutil.rmtree(private_shares._root(), ignore_errors=True)
  private_shares.write_received(private_shares.new_received(
    repository=SHARED, repository_id=77, from_login="sharer", from_avatar_url="",
  ))
  yield state
  shutil.rmtree(private_shares._root(), ignore_errors=True)


def _received() -> private_shares.ReceivedRecord:
  return private_shares.find_received(SHARED)


def test_a_head_the_sharer_pushed_is_confirmed_from_githubs_activity_log(github_activity):
  asyncio.run(private_shares.confirm_sharer_pushed(_received(), "main", SENT))

  assert github_activity["seen"][-1].url.params["ref"] == "refs/heads/main"


@pytest.mark.parametrize("latest", [
  # An invitee pushed it, whatever its commit claims about its author.
  {"actor": {"login": "friend", "id": 8}, "after": SENT},
  # The sharer's push is not the branch's latest change.
  {"actor": {"login": "sharer", "id": SHARER_ID}, "after": "d" * 40},
  # A login alone is not the owner: someone could take a released name.
  {"actor": {"login": "Sharer-Renamed", "id": 99}, "after": SENT},
  {"actor": None, "after": SENT},
  None,
])
def test_a_head_the_sharer_did_not_push_is_not_confirmed(github_activity, latest):
  github_activity["latest"] = latest
  with pytest.raises(private_shares.UnconfirmedSharedSource):
    asyncio.run(private_shares.confirm_sharer_pushed(_received(), "main", SENT))


def test_an_unanswered_github_confirms_nothing(github_activity):
  github_activity["status"] = 502
  with pytest.raises(private_shares.UnconfirmedSharedSource):
    asyncio.run(private_shares.confirm_sharer_pushed(_received(), "main", SENT))


def _upstream_repo(tmp_path) -> tuple:
  """An installed app's checkout with its recorded ``upstream`` commit."""
  repo = tmp_path / "checkout"
  repo.mkdir()
  for args in (
    ("init", "-q", "-b", "main"),
    ("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "one"),
    ("branch", app_git.UPSTREAM_BRANCH),
  ):
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)
  return repo, app_git.head_sha(repo, app_git.UPSTREAM_BRANCH)


def _fetched(monkeypatch, commit: str = SENT) -> None:
  async def fetch(_repo, _ref, *, expected_origin=None):
    return commit

  monkeypatch.setattr(install, "fetch_app_commit", fetch)


@pytest.mark.parametrize("pusher", ["sharer", "invitee"])
def test_a_shared_apps_update_source_is_only_what_the_sharer_pushed(
  github_activity, monkeypatch, tmp_path, pusher,
):
  from app.routes import apps

  _fetched(monkeypatch)
  if pusher == "invitee":
    github_activity["latest"] = {"actor": {"login": "friend", "id": 8}, "after": SENT}
  repo, _ = _upstream_repo(tmp_path)
  fetch = apps._fetch_update_commit(
    repo, f"https://raw.githubusercontent.com/{SHARED}/main/mobius.json", None,
  )

  if pusher == "sharer":
    assert asyncio.run(fetch) == SENT
  else:
    with pytest.raises(private_shares.UnconfirmedSharedSource):
      asyncio.run(fetch)


def test_other_apps_update_sources_never_ask_who_pushed(github_activity, monkeypatch, tmp_path):
  from app.routes import apps

  _fetched(monkeypatch)
  repo, _ = _upstream_repo(tmp_path)
  commit = asyncio.run(apps._fetch_update_commit(
    repo, "https://raw.githubusercontent.com/octo/public-app/main/mobius.json", None,
  ))

  assert commit == SENT
  assert github_activity["seen"] == []


def test_the_installed_head_of_a_shared_app_needs_no_confirmation(
  github_activity, monkeypatch, tmp_path,
):
  from app.routes import apps

  repo, installed = _upstream_repo(tmp_path)
  _fetched(monkeypatch, installed)
  github_activity["latest"] = None
  commit = asyncio.run(apps._fetch_update_commit(
    repo, f"https://raw.githubusercontent.com/{SHARED}/main/mobius.json", None,
  ))

  assert commit == installed
  assert github_activity["seen"] == []


def test_an_invitees_push_is_neither_offered_nor_previewed_as_an_update(
  client, auth, db, tmp_path, monkeypatch, github_activity,
):
  row = _installed_shared_app(db, tmp_path, SHARED)
  _fetched(monkeypatch)
  github_activity["latest"] = {"actor": {"login": "friend", "id": 8}, "after": SENT}

  checked = client.get(f"/api/apps/{row.id}/update-check", headers=auth)
  previewed = client.get(f"/api/apps/{row.id}/update-candidate-preview", headers=auth)

  assert checked.status_code == 200, checked.text
  assert checked.json()["update_available"] is None
  assert checked.json()["candidate_rejected"] is None
  assert previewed.status_code == 409
  assert previewed.json()["detail"]["code"] == "shared_update_unconfirmed"


@pytest.mark.parametrize("pusher", ["sharer", "invitee"])
def test_a_shared_app_installs_only_at_a_head_the_sharer_pushed(
  github_activity, pusher,
):
  if pusher == "invitee":
    github_activity["latest"] = {"actor": {"login": "friend", "id": 8}, "after": SENT}
  check = install._require_sharer_pushed(
    f"https://raw.githubusercontent.com/{SHARED}/main/mobius.json", "main", SENT,
  )

  if pusher == "sharer":
    asyncio.run(check)
  else:
    with pytest.raises(HTTPException) as refused:
      asyncio.run(check)
    assert refused.value.status_code == 409
    assert refused.value.detail["code"] == "shared_install_unconfirmed"
