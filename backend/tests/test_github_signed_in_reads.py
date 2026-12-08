"""Installs and update checks read GitHub signed in as the owner, and only GitHub."""

from __future__ import annotations

import asyncio
import base64
from pathlib import Path
import shutil
import subprocess
from types import SimpleNamespace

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


@pytest.mark.parametrize("github_sign_in", [True, False])
def test_app_manifest_and_package_size_reads_sign_in_only_when_asked(
  signed_in, monkeypatch, github_sign_in,
):
  monkeypatch.setattr(install, "_FILE_SIZE_CACHE", {})
  seen: list[httpx.Request] = []

  def handle(request: httpx.Request) -> httpx.Response:
    seen.append(request)
    return httpx.Response(200, content=b"not json", headers={"Content-Length": "8"})

  async def run():
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
      size = await install._remote_file_size(
        client, "https://raw.githubusercontent.com/octo/shared/main/index.jsx",
        github_sign_in=github_sign_in,
      )
      with pytest.raises(HTTPException):
        await install._fetch_and_validate_manifest(
          client, manifest_url="https://raw.githubusercontent.com/octo/shared/main/mobius.json",
          manifest=None, raw_base=None, github_sign_in=github_sign_in,
        )
      return size

  assert asyncio.run(run()) == 8
  expected = f"Bearer {TOKEN}" if github_sign_in else None
  assert [(request.method, _authorization(request)) for request in seen] == [
    ("HEAD", expected), ("GET", expected),
  ]


def test_a_size_read_signed_in_is_never_answered_to_an_anonymous_read(
  signed_in, monkeypatch,
):
  monkeypatch.setattr(install, "_FILE_SIZE_CACHE", {})

  def handle(request: httpx.Request) -> httpx.Response:
    if _authorization(request):
      return httpx.Response(200, headers={"Content-Length": "8"})
    return httpx.Response(404)

  async def run():
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
      url = "https://raw.githubusercontent.com/octo/private-app/main/index.jsx"
      return (
        await install._remote_file_size(client, url, github_sign_in=True),
        await install._remote_file_size(client, url),
      )

  assert asyncio.run(run()) == (8, None)


def test_repository_identity_lookup_signs_in_when_asked(signed_in):
  seen: list[httpx.Request] = []

  def handle(request: httpx.Request) -> httpx.Response:
    seen.append(request)
    return httpx.Response(200, json={"id": 42, "full_name": "Octo/Private-App"})

  async def run():
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
      return (
        await install._fetch_github_repository(
          client, "octo", "private-app", github_sign_in=True,
        ),
        await install._fetch_github_repository(client, "octo", "private-app"),
      )

  assert asyncio.run(run()) == ((42, "Octo", "Private-App"),) * 2
  assert [_authorization(request) for request in seen] == [f"Bearer {TOKEN}", None]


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
    github_sign_in=True,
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


def test_a_clone_is_anonymous_unless_the_caller_may_sign_in(
  signed_in, github_stand_in, tmp_path, monkeypatch,
):
  commands = _record_git(monkeypatch)

  staged = app_git.stage_clone(
    "https://github.com/octo/shared.git", github_stand_in, tmp_path / "stage",
  )

  shutil.rmtree(staged.path, ignore_errors=True)
  assert staged.sha == github_stand_in
  assert not any(BASIC in value for _, env in commands for value in env.values())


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
    github_sign_in=True,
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
      github_sign_in=True,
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
    # The id GitHub answers as the shared repository.
    "repository_id": 77,
  }

  def handle(request: httpx.Request) -> httpx.Response:
    state["seen"].append(request)
    if state["status"] != 200:
      return httpx.Response(state["status"], json={"message": "Unavailable"})
    if request.url.path == f"/repositories/{state['repository_id']}":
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

  async def metadata(_client, owner, repo, *, github_sign_in=False):
    # The recorded share is still the repository at its name.
    assert (f"{owner}/{repo}", github_sign_in) == (SHARED, True)
    return _share_metadata()

  monkeypatch.setattr(private_shares, "github_api_client", client)
  monkeypatch.setattr(install, "_fetch_github_repository_metadata", metadata)
  shutil.rmtree(private_shares._root(), ignore_errors=True)
  private_shares.write_received(private_shares.new_received(
    repository=SHARED, repository_id=77, from_login="sharer", from_avatar_url="",
  ))
  yield state
  shutil.rmtree(private_shares._root(), ignore_errors=True)


def _received() -> private_shares.ReceivedRecord:
  return private_shares.find_received(SHARED)


def _share_metadata(**changes) -> dict:
  """GitHub's description of the shared repository, as an invitee reads it."""
  return {
    "id": 77, "full_name": SHARED, "private": True,
    "description": "Möbius app · Pocket List: A small shared list.",
    "owner": {"login": "sharer", "id": SHARER_ID, "type": "User"},
    **changes,
  }


@pytest.fixture
def repository_metadata(monkeypatch):
  """GitHub's repository metadata by ``owner/name``; anything else is public."""
  from app import github_auth

  monkeypatch.setattr(github_auth, "read_state", lambda: {
    "token": TOKEN, "login": "friend", "user_id": 8,
  })
  state = {"repositories": {SHARED: _share_metadata()}, "asked": [], "failing": None}

  async def metadata(_client, owner, repo, *, github_sign_in=False):
    state["asked"].append((f"{owner}/{repo}", github_sign_in))
    if state["failing"]:
      raise HTTPException(state["failing"], "GitHub is unavailable.")
    return state["repositories"].get(f"{owner}/{repo}") or {
      "id": 5, "full_name": f"{owner}/{repo}", "private": False,
      "owner": {"login": owner, "id": 5, "type": "User"},
    }

  monkeypatch.setattr(install, "_fetch_github_repository_metadata", metadata)
  return state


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
  async def fetch(_repo, _ref, *, expected_origin=None, github_sign_in=False):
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
    github_sign_in=True,
  )

  if pusher == "sharer":
    assert asyncio.run(fetch) == SENT
  else:
    with pytest.raises(private_shares.UnconfirmedSharedSource):
      asyncio.run(fetch)


def test_other_apps_update_sources_never_ask_who_pushed(
  github_activity, repository_metadata, monkeypatch, tmp_path,
):
  from app.routes import apps

  _fetched(monkeypatch)
  repo, _ = _upstream_repo(tmp_path)
  commit = asyncio.run(apps._fetch_update_commit(
    repo, "https://raw.githubusercontent.com/octo/public-app/main/mobius.json", None,
    github_sign_in=True,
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
    github_sign_in=True,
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
    github_sign_in=True,
  )

  if pusher == "sharer":
    asyncio.run(check)
  else:
    with pytest.raises(HTTPException) as refused:
      asyncio.run(check)
    assert refused.value.status_code == 409
    assert refused.value.detail["code"] == "shared_install_unconfirmed"


# --- Whether a source is a share is decided fail-closed -------------------------

SHARED_URL = f"https://raw.githubusercontent.com/{SHARED}/main/mobius.json"


def _no_records() -> None:
  shutil.rmtree(private_shares._root(), ignore_errors=True)


@pytest.mark.parametrize("pusher", ["sharer", "invitee"])
def test_an_install_from_a_pasted_address_checks_a_share_nobody_recorded(
  github_activity, repository_metadata, pusher,
):
  # Accepted from GitHub's invitation email and installed from the app's
  # address before the Store ever listed received apps: no record yet.
  _no_records()
  if pusher == "invitee":
    github_activity["latest"] = {"actor": {"login": "friend", "id": 8}, "after": SENT}

  check = install._require_sharer_pushed(SHARED_URL, "main", SENT, github_sign_in=True)

  if pusher == "sharer":
    asyncio.run(check)
  else:
    with pytest.raises(HTTPException) as refused:
      asyncio.run(check)
    assert refused.value.status_code == 409
    assert refused.value.detail["code"] == "shared_install_unconfirmed"
  assert repository_metadata["asked"] == [(SHARED, True)]
  assert any(r.url.path.endswith("/activity") for r in github_activity["seen"])
  # The share now has its record: who shared it, matched by repository id.
  adopted = _received()
  assert (adopted.repository_id, adopted.from_login, adopted.app_name) == (
    77, "sharer", "Pocket List",
  )


@pytest.mark.parametrize("metadata, shared", [
  (_share_metadata(), True),
  (_share_metadata(private=False), False),
  (_share_metadata(description="Private notes"), False),
  # The connected account's own app repository, by id or by login.
  (_share_metadata(owner={"login": "someone", "id": 8, "type": "User"}), False),
  (_share_metadata(owner={"login": "Friend", "id": 1, "type": "User"}), False),
  # An organization's private app repository is not someone's share.
  (_share_metadata(owner={"login": "sharer", "id": SHARER_ID, "type": "Organization"}), False),
])
def test_without_a_record_githubs_description_of_the_repository_decides(
  signed_in, repository_metadata, metadata, shared,
):
  _no_records()
  repository_metadata["repositories"][SHARED] = metadata

  found = asyncio.run(install.shared_source(SHARED_URL, github_sign_in=True))

  assert (found is not None) == shared
  assert (private_shares.find_received(SHARED) is not None) == shared
  _no_records()


def test_a_source_read_anonymously_is_public_and_needs_no_question(
  signed_in, repository_metadata,
):
  _no_records()
  assert asyncio.run(install.shared_source(SHARED_URL, github_sign_in=False)) is None
  assert repository_metadata["asked"] == []


def test_a_share_recorded_by_its_repository_id_needs_no_question(
  github_activity, repository_metadata,
):
  found = asyncio.run(install.shared_source(SHARED_URL, "github:77", github_sign_in=True))

  assert found == _received()
  assert repository_metadata["asked"] == []


def test_a_share_recorded_by_name_stands_while_github_gives_it_that_id(
  github_activity, repository_metadata,
):
  # Its description no longer says it's a share; the id still makes it one.
  repository_metadata["repositories"][SHARED] = _share_metadata(description="")

  found = asyncio.run(install.shared_source(SHARED_URL, github_sign_in=True))

  assert found == _received()
  assert repository_metadata["asked"] == [(SHARED, True)]


@pytest.mark.parametrize("pusher", ["sharer", "invitee"])
def test_a_deleted_repositorys_record_gives_way_to_the_share_made_again(
  github_activity, repository_metadata, pusher,
):
  # Shared again under the same name and accepted on github.com: only the
  # deleted repository's record (id 77) is saved yet.
  repository_metadata["repositories"][SHARED] = _share_metadata(id=78)
  github_activity["repository_id"] = 78
  if pusher == "invitee":
    github_activity["latest"] = {"actor": {"login": "friend", "id": 8}, "after": SENT}

  check = install._require_sharer_pushed(SHARED_URL, "main", SENT, github_sign_in=True)

  if pusher == "sharer":
    asyncio.run(check)
  else:
    with pytest.raises(HTTPException) as refused:
      asyncio.run(check)
    assert refused.value.detail["code"] == "shared_install_unconfirmed"
  assert [record.repository_id for record in private_shares.list_received()] == [78]
  assert any(r.url.path == "/repositories/78" for r in github_activity["seen"])


def _unreadable_records() -> None:
  _no_records()
  directory = private_shares._root() / "received"
  directory.mkdir(parents=True)
  (directory / "repository-77.json").write_text("{not json", encoding="utf-8")


def test_unreadable_records_refuse_an_install_instead_of_skipping_the_check(
  signed_in, repository_metadata,
):
  _unreadable_records()
  try:
    with pytest.raises(HTTPException) as refused:
      asyncio.run(install._require_sharer_pushed(
        SHARED_URL, "main", SENT, github_sign_in=True,
      ))
  finally:
    _no_records()

  assert refused.value.status_code == 409
  assert refused.value.detail["code"] == "private_share_state_invalid"
  assert repository_metadata["asked"] == []


def test_unreadable_records_refuse_an_update_instead_of_skipping_the_check(
  client, auth, db, tmp_path, monkeypatch, signed_in, repository_metadata,
):
  from app.routes import apps

  row = _installed_shared_app(db, tmp_path, SHARED)
  _fetched(monkeypatch)
  _unreadable_records()
  try:
    with pytest.raises(private_shares.PrivateShareStateError):
      asyncio.run(apps._fetch_update_commit(
        Path(row.source_dir), SHARED_URL, None, github_sign_in=True,
      ))
    checked = client.get(f"/api/apps/{row.id}/update-check", headers=auth)
    previewed = client.get(f"/api/apps/{row.id}/update-candidate-preview", headers=auth)
  finally:
    _no_records()

  assert checked.status_code == 200, checked.text
  assert checked.json()["update_available"] is None
  assert previewed.status_code == 409, previewed.text
  assert previewed.json()["detail"]["code"] == "private_share_state_invalid"


def test_a_repository_github_cannot_describe_is_neither_installed_nor_updated(
  signed_in, repository_metadata, monkeypatch, tmp_path,
):
  from app.routes import apps

  _no_records()
  repository_metadata["failing"] = 502
  with pytest.raises(HTTPException) as refused:
    asyncio.run(install._require_sharer_pushed(
      SHARED_URL, "main", SENT, github_sign_in=True,
    ))
  assert refused.value.status_code == 502

  _fetched(monkeypatch)
  repo, _ = _upstream_repo(tmp_path)
  with pytest.raises(private_shares.UnconfirmedSharedSource):
    asyncio.run(apps._fetch_update_commit(repo, SHARED_URL, None, github_sign_in=True))


@pytest.mark.parametrize("pusher", ["sharer", "invitee"])
def test_an_update_checks_a_share_nobody_recorded(
  github_activity, repository_metadata, monkeypatch, tmp_path, pusher,
):
  from app.routes import apps

  _no_records()
  _fetched(monkeypatch)
  if pusher == "invitee":
    github_activity["latest"] = {"actor": {"login": "friend", "id": 8}, "after": SENT}
  repo, _ = _upstream_repo(tmp_path)
  fetch = apps._fetch_update_commit(repo, SHARED_URL, None, github_sign_in=True)

  if pusher == "sharer":
    assert asyncio.run(fetch) == SENT
  else:
    with pytest.raises(private_shares.UnconfirmedSharedSource):
      asyncio.run(fetch)
  assert _received().repository_id == 77


# --- Only callers with the GitHub grant read the owner's repositories ----------

PRIVATE_MANIFEST = "https://raw.githubusercontent.com/octo/private-app/main/mobius.json"
MISSING_MANIFEST = "https://raw.githubusercontent.com/octo/missing-app/main/mobius.json"
PUBLIC_MANIFEST = "https://raw.githubusercontent.com/octo/public-app/main/mobius.json"
APP_MANIFEST = {
  "id": "private-app",
  "name": "Private App",
  "version": "1.0.0",
  "description": "Readable only with the owner's GitHub sign-in.",
  "entry": "index.jsx",
  "permissions": {"cross_app_access": "none", "share_with_apps": "none"},
  "runtime": {"imports": ["react"], "esm_deps": []},
}


@pytest.fixture
def owner_github(signed_in, monkeypatch):
  """GitHub, where octo/private-app answers only the owner's token."""
  import json

  monkeypatch.setattr(install, "_FILE_SIZE_CACHE", {})
  seen: list[httpx.Request] = []

  def handle(request: httpx.Request) -> httpx.Response:
    seen.append(request)
    path = request.url.path
    private = path.startswith("/octo/private-app/")
    if "/missing-app/" in path or private and not _authorization(request):
      return httpx.Response(404, text="404: Not Found")
    if path.endswith("/mobius.json"):
      manifest = {**APP_MANIFEST, "id": path.split("/")[2]}
      return httpx.Response(200, content=json.dumps(manifest).encode())
    return httpx.Response(200, headers={"Content-Length": "60"})

  monkeypatch.setattr(
    install, "pinned_client",
    lambda **kwargs: httpx.AsyncClient(transport=httpx.MockTransport(handle)),
  )
  return seen


def _caller(db, *, github_access: bool) -> dict[str, str]:
  from app.auth import create_access_token

  slug = "store-shaped" if github_access else "manage-apps-only"
  app = models.App(
    name=slug, description="", jsx_source="export default function App() { return null }",
    source_dir=f"/tmp/{slug}", slug=slug, cross_app_access="none",
    share_with_apps="none", offline_capable=False,
    manage_apps=True, github_access=github_access,
  )
  db.add(app)
  db.commit()
  return {"Authorization": "Bearer " + create_access_token({
    "sub": "test", "scope": "app", "app_id": app.id,
  })}


def test_an_app_with_only_manage_apps_cannot_tell_a_private_repository_from_a_missing_one(
  client, db, owner_token, owner_github,
):
  headers = _caller(db, github_access=False)

  answers = {
    url: client.post("/api/apps/preview", headers=headers, json={"manifest_url": url})
    for url in (PRIVATE_MANIFEST, MISSING_MANIFEST)
  }
  installs = {
    url: client.post("/api/apps/install", headers=headers, json={"manifest_url": url})
    for url in (PRIVATE_MANIFEST, MISSING_MANIFEST)
  }

  for responses in (answers, installs):
    private, missing = responses[PRIVATE_MANIFEST], responses[MISSING_MANIFEST]
    assert private.status_code == missing.status_code == 404, private.text
    assert private.json()["detail"].replace("private-app", "X") == (
      missing.json()["detail"].replace("missing-app", "X")
    )
  assert not any(_authorization(request) for request in owner_github)


@pytest.mark.parametrize("caller", ["owner", "store"])
def test_the_owner_and_the_store_preview_a_private_repository(
  client, auth, db, owner_github, caller,
):
  headers = auth if caller == "owner" else _caller(db, github_access=True)

  previewed = client.post(
    "/api/apps/preview", headers=headers, json={"manifest_url": PRIVATE_MANIFEST},
  )

  assert previewed.status_code == 200, previewed.text
  assert previewed.json()["manifest"]["name"] == "Private App"
  assert previewed.json()["download_bytes"] == 60
  assert owner_github and all(
    _authorization(request) == f"Bearer {TOKEN}" for request in owner_github
  )


@pytest.mark.parametrize("caller, signed", [
  ("owner", True), ("store", True), ("manage_apps_only", False),
])
def test_an_install_clones_signed_in_only_for_a_caller_with_the_github_grant(
  client, auth, db, owner_github, monkeypatch, caller, signed,
):
  from unittest.mock import patch

  headers = {
    "owner": lambda: auth,
    "store": lambda: _caller(db, github_access=True),
    "manage_apps_only": lambda: _caller(db, github_access=False),
  }[caller]()

  with patch(
    "app.install.app_git.stage_clone",
    side_effect=app_git.GitTransferFailed("stop here", transient=False),
  ) as clone:
    response = client.post(
      "/api/apps/install", headers=headers, json={"manifest_url": PUBLIC_MANIFEST},
    )

  assert response.status_code == 409, response.text
  assert clone.call_args.kwargs == {"github_sign_in": signed}
  assert {_authorization(request) for request in owner_github} == {
    f"Bearer {TOKEN}" if signed else None,
  }


# --- A shared app installs only from its root address ---------------------------

SHARED_INLINE_MANIFEST = {**APP_MANIFEST, "id": "pocket-list"}


async def _read_candidate(*, manifest_url, raw_base, **_kwargs):
  """A package read over HTTP, its files taken from ``raw_base`` as given or derived."""
  return SimpleNamespace(raw_base=raw_base or install._derive_raw_base(manifest_url))


@pytest.mark.parametrize("manifest_url, manifest, raw_base", [
  # A manifest in a subdirectory of the shared repository.
  (f"https://raw.githubusercontent.com/{SHARED}/main/x/mobius.json", None, None),
  # A branch whose name has a slash, which someone invited could push.
  (f"https://raw.githubusercontent.com/{SHARED}/fix/x/mobius.json", None, None),
  # An inline manifest whose files come from the shared repository.
  (None, SHARED_INLINE_MANIFEST, f"https://raw.githubusercontent.com/{SHARED}/fix/x/"),
  # A github.com address GitHub redirects, signed in, to the same files.
  (f"https://github.com/{SHARED}/raw/fix/x/mobius.json", None, None),
  # A public repository's manifest whose files come from the shared repository.
  (
    "https://raw.githubusercontent.com/octo/public-app/main/x/mobius.json", None,
    f"https://raw.githubusercontent.com/{SHARED}/fix/x/",
  ),
])
@pytest.mark.parametrize("recorded", [True, False])
def test_a_shared_repository_never_installs_over_http(
  github_activity, repository_metadata, monkeypatch, manifest_url, manifest, raw_base,
  recorded,
):
  if not recorded:
    _no_records()

  monkeypatch.setattr(install, "_fetch_install_candidate", _read_candidate)
  with pytest.raises(HTTPException) as refused:
    asyncio.run(install.prepare_package(
      manifest_url, manifest, raw_base, github_sign_in=True,
    ))

  assert refused.value.status_code == 409
  assert refused.value.detail["code"] == "shared_install_unconfirmed"
  assert "root address" in refused.value.detail["message"]
  public = [("octo/public-app", True)] if "public-app" in (manifest_url or "") else []
  assert repository_metadata["asked"] == public + ([] if recorded else [(SHARED, True)])


@pytest.mark.parametrize("github_sign_in, asked", [
  (True, [("octo/public-app", True)]),
  # Read anonymously, a private share answers as missing: nothing to check.
  (False, []),
])
def test_other_http_installs_are_not_refused(
  signed_in, repository_metadata, monkeypatch, github_sign_in, asked,
):
  _no_records()
  fetched = []

  async def fetch(**kwargs):
    fetched.append(kwargs["manifest_url"])
    return await _read_candidate(**kwargs)

  monkeypatch.setattr(install, "_fetch_install_candidate", fetch)
  url = "https://raw.githubusercontent.com/octo/public-app/main/x/mobius.json"
  prepared = asyncio.run(install.prepare_package(url, github_sign_in=github_sign_in))

  assert prepared.candidate.raw_base == url.removesuffix("mobius.json")
  assert fetched == [url]
  assert repository_metadata["asked"] == asked


def test_unreadable_records_refuse_an_http_install_of_a_github_repository(
  signed_in, repository_metadata, monkeypatch,
):
  monkeypatch.setattr(install, "_fetch_install_candidate", _read_candidate)
  _unreadable_records()
  try:
    with pytest.raises(HTTPException) as refused:
      asyncio.run(install.prepare_package(
        f"https://raw.githubusercontent.com/{SHARED}/main/x/mobius.json",
        github_sign_in=True,
      ))
  finally:
    _no_records()

  assert refused.value.status_code == 409
  assert refused.value.detail["code"] == "private_share_state_invalid"


# --- A reviewed update applies only a head the sharer pushed ---------------------


@pytest.mark.parametrize("pusher", ["sharer", "invitee"])
def test_a_reviewed_update_of_a_shared_app_checks_who_pushed_it(
  db, tmp_path, monkeypatch, github_activity, pusher,
):
  row = _installed_shared_app(db, tmp_path, SHARED)
  if pusher == "invitee":
    github_activity["latest"] = {"actor": {"login": "friend", "id": 8}, "after": SENT}
  fetched, installed = [], []

  async def fetch(_repo, ref, *, expected_origin=None, github_sign_in=False):
    fetched.append((ref, github_sign_in))
    return ref

  async def apply(_db, **kwargs):
    installed.append(kwargs["reviewed_upstream_commit"])
    return "updated"

  monkeypatch.setattr(install, "fetch_app_commit", fetch)
  monkeypatch.setattr(install, "install_from_manifest", apply)
  update = install.install_requested_app(
    db, manifest_url=SHARED_URL, update_app_id=row.id,
    reviewed_upstream_commit=SENT, github_sign_in=True,
  )

  if pusher == "sharer":
    assert asyncio.run(update) == "updated"
    assert installed == [SENT]
  else:
    with pytest.raises(HTTPException) as refused:
      asyncio.run(update)
    assert refused.value.status_code == 409
    assert refused.value.detail["code"] == "shared_update_unconfirmed"
    assert installed == []
  assert fetched == [(SENT, True)]
  assert any(r.url.path.endswith("/activity") for r in github_activity["seen"])


def test_a_reviewed_update_to_the_installed_head_needs_no_confirmation(
  db, tmp_path, monkeypatch, github_activity,
):
  row = _installed_shared_app(db, tmp_path, SHARED)
  installed_head = app_git.head_sha(row.source_dir, app_git.UPSTREAM_BRANCH)
  github_activity["latest"] = None

  async def fetch(_repo, ref, **_kwargs):
    return ref

  async def apply(_db, **_kwargs):
    return "updated"

  monkeypatch.setattr(install, "fetch_app_commit", fetch)
  monkeypatch.setattr(install, "install_from_manifest", apply)
  assert asyncio.run(install.install_requested_app(
    db, manifest_url=SHARED_URL, update_app_id=row.id,
    reviewed_upstream_commit=installed_head, github_sign_in=True,
  )) == "updated"
  assert github_activity["seen"] == []


# --- Update fetches sign in only for callers that may read the owner's repos -----


def _app_token(app_id: int) -> dict[str, str]:
  from app.auth import create_access_token

  return {"Authorization": "Bearer " + create_access_token({
    "sub": "test", "scope": "app", "app_id": app_id,
  })}


@pytest.mark.parametrize("route", ["update-check", "update-candidate-preview"])
@pytest.mark.parametrize("caller, signed", [
  ("owner", True), ("store", True), ("manage_apps_only", False), ("itself", True),
])
def test_update_fetches_sign_in_only_for_a_caller_that_may_read_private_sources(
  client, auth, db, tmp_path, monkeypatch, route, caller, signed,
):
  from app.routes import apps

  _no_records()
  row = _installed_shared_app(db, tmp_path, "octo/public-app")
  headers = {
    "owner": lambda: auth,
    "store": lambda: _caller(db, github_access=True),
    "manage_apps_only": lambda: _caller(db, github_access=False),
    "itself": lambda: _app_token(row.id),
  }[caller]()
  monkeypatch.setattr(apps, "_discovered_commits", {})
  fetched = []

  async def fetch(_repo, _ref, *, expected_origin=None, github_sign_in=False):
    fetched.append(github_sign_in)
    raise app_git.GitTransferFailed("stop here", transient=False)

  monkeypatch.setattr(install, "fetch_app_commit", fetch)
  client.get(f"/api/apps/{row.id}/{route}", headers=headers)

  assert fetched == [signed]


def test_an_anonymous_update_check_never_reuses_a_signed_in_discovery(
  tmp_path, monkeypatch,
):
  from app.routes import apps

  repo, _ = _upstream_repo(tmp_path)
  monkeypatch.setattr(apps, "_discovered_commits", {})
  fetched = []

  async def fetch(_repo, _ref, *, expected_origin=None, github_sign_in=False):
    fetched.append(github_sign_in)
    return SENT

  monkeypatch.setattr(install, "fetch_app_commit", fetch)
  monkeypatch.setattr(install, "confirm_shared_update", _confirmed)
  url = "https://raw.githubusercontent.com/octo/private-app/main/mobius.json"
  for github_sign_in in (True, False, False):
    asyncio.run(apps._discover_update_commit(
      repo, url, None, github_sign_in=github_sign_in,
    ))

  assert fetched == [True, False]


async def _confirmed(*_args, **_kwargs) -> None:
  return None


def test_signed_in_and_anonymous_fetches_never_share_one_transfer(tmp_path, monkeypatch):
  from app import git_transfers

  repo, _ = _upstream_repo(tmp_path)
  subprocess.run(
    ["git", "-C", str(repo), "remote", "add", "origin", "https://github.com/octo/app.git"],
    check=True, capture_output=True,
  )
  started = []

  async def transfer(_repo, _url, _ref, *, github_sign_in):
    started.append(github_sign_in)
    await asyncio.sleep(0.01)
    return SENT

  monkeypatch.setattr(git_transfers, "_fetch_and_import", transfer)

  async def both():
    return await asyncio.gather(
      git_transfers.fetch_app_commit(repo, "main", github_sign_in=True),
      git_transfers.fetch_app_commit(repo, "main"),
    )

  assert asyncio.run(both()) == [SENT, SENT]
  assert sorted(started) == [False, True]


@pytest.mark.parametrize("github_sign_in", [True, False])
def test_an_update_fetch_signs_in_only_when_asked(
  signed_in, tmp_path, monkeypatch, github_sign_in,
):
  repo, _ = _upstream_repo(tmp_path)
  transfers = []

  def transfer(stage, url, ref, *, unshallow, github_sign_in=False):
    transfers.append(github_sign_in)
    raise app_git.GitTransferFailed("stop here", transient=False)

  monkeypatch.setattr(app_git, "_transfer", transfer)
  kwargs = {"github_sign_in": True} if github_sign_in else {}
  with pytest.raises(app_git.GitTransferFailed):
    app_git.stage_fetch(
      repo, "https://github.com/octo/app.git", "main", tmp_path / "t", **kwargs,
    )

  assert transfers == [github_sign_in]


def test_a_transfer_reads_anonymously_unless_asked():
  import inspect

  assert inspect.signature(app_git._transfer).parameters["github_sign_in"].default is False


def test_the_owner_reviewed_update_batch_reads_signed_in(monkeypatch):
  from app import app_update_batches
  from types import SimpleNamespace

  seen = []

  async def requested(_db, **kwargs):
    seen.append(kwargs["github_sign_in"])
    return SimpleNamespace(mode="update", app=SimpleNamespace(version="2"), warnings=[])

  monkeypatch.setattr(install, "install_requested_app", requested)
  asyncio.run(app_update_batches.install_reviewed_update({
    "manifest_url": PUBLIC_MANIFEST, "capability_digest": "c" * 64,
    "source_digest": "b" * 64, "app_id": 1, "upstream_commit": SENT,
  }))

  assert seen == [True]
