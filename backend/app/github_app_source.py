"""Push one app's accepted source tree to a repository on the owner's GitHub.

Public Store publishing (``routes/community.py``) and private sharing
(``routes/private_shares.py``) both send the exact snapshot
``community_publish`` built from the accepted commit. They differ only in the
repository's visibility, its description, and whose identity the managed
markers are bound to, which ``SourceDestination`` carries.

The markers make a repository safely continuable: a later push only extends a
``main`` branch that an earlier push from this app marked, or one that is
already part of the app's accepted history, and an interrupted push resumes
instead of repeating itself.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
import hashlib
import re
from typing import Any
from urllib.parse import quote

import httpx
from fastapi import HTTPException

from app import models
from app.community_publish import accepted_history_contains


GITHUB_API = "https://api.github.com"
_SHA1 = re.compile(r"[0-9a-f]{40}")


def github_api_client(
  token: str, *, timeout: float = 30, before_write: Callable[[], None] | None = None,
) -> httpx.AsyncClient:
  """A client for the GitHub REST API signed in as the owner; never redirects.

  ``before_write`` runs right before each request that can change GitHub;
  what it raises stops that request.
  """
  async def ask(request: httpx.Request) -> None:
    if before_write is not None and request.method != "GET":
      before_write()

  return httpx.AsyncClient(
    base_url=GITHUB_API,
    headers={
      "Authorization": f"Bearer {token}",
      "Accept": "application/vnd.github+json",
      "User-Agent": "mobius-app-store",
    },
    follow_redirects=False,
    timeout=timeout,
    event_hooks={"request": [ask]},
  )


async def github_json(
  client: httpx.AsyncClient, method: str, path: str,
  *, body: dict[str, Any] | None = None, allow_not_found: bool = False,
) -> tuple[dict[str, Any] | None, int]:
  """One GitHub API call answering a JSON object; any error is an HTTPException."""
  response = await client.request(method, path, json=body)
  if allow_not_found and response.status_code == 404:
    return None, 404
  if response.is_error:
    try:
      detail = str(response.json().get("message") or "GitHub request failed.")
    except (ValueError, AttributeError):
      detail = "GitHub request failed."
    raise HTTPException(response.status_code, detail[:400])
  try:
    payload = response.json()
  except ValueError as exc:
    raise HTTPException(502, "GitHub returned an invalid response.") from exc
  if not isinstance(payload, dict):
    raise HTTPException(502, "GitHub returned an invalid response.")
  return payload, response.status_code


def repository_marker(
  *, issuer: str, subject: str, repository: str, local_app_id: str,
) -> str:
  """Marks a repository as this app's, for this identity, in commit messages."""
  material = "\n".join((
    issuer, subject, "local-app", repository.casefold(), local_app_id,
  ))
  return "[mobius-store-repository:" + hashlib.sha256(
    material.encode("utf-8"),
  ).hexdigest()[:32] + "]"


def release_marker(*, repository_marker: str, accepted_commit: str) -> str:
  """Marks the commit that carries one exact accepted revision."""
  return "[mobius-store-source:" + hashlib.sha256(
    f"{repository_marker}\n{accepted_commit}".encode("utf-8"),
  ).hexdigest()[:32] + "]"


@dataclass(frozen=True)
class SourceDestination:
  """Where one app's accepted source goes, and who the markers belong to.

  ``issuer`` and ``subject`` name the identity that owns the managed markers:
  the linked Möbius identity for a public Store publication, the GitHub
  account itself for a private share. ``description`` is used only when the
  repository is created here. ``commit_verb`` begins the source commit's title.
  ``owned_head`` is the commit this destination last pushed, for a repository
  other people may also write to (a private share, where GitHub gives every
  collaborator on a personal repository write access). When ``main`` has moved
  past it, the push replaces their changes: the new commit's tree is the whole
  accepted source, on top of whatever they pushed.

  ``owned_repository_id`` is GitHub's id of the repository ``owned_head`` was
  pushed to. A name alone is not that repository: one deleted on GitHub can
  be followed by an unrelated one of the same name. An existing repository
  with any other id is refused, so ``owned_head`` never replaces anything
  outside the repository it was pushed to; a missing one is created afresh.
  """

  repository_name: str
  private: bool
  description: str
  issuer: str
  subject: str
  commit_verb: str = "Publish"
  owned_head: str = ""
  owned_repository_id: int | None = None


@dataclass(frozen=True)
class PushedSource:
  repository: str
  commit_sha: str
  repository_payload: dict[str, Any]
  created_repository: bool


async def push_accepted_source(
  github: httpx.AsyncClient,
  *,
  user: dict[str, Any],
  app: models.App,
  destination: SourceDestination,
  local_app_id: str,
  accepted_commit: str,
  files: list[dict[str, str]],
  before_first_write: Callable[[], Awaitable[None]] | None = None,
) -> PushedSource:
  """Push one accepted source tree, or reuse its managed GitHub commit.

  ``user`` is the connected account (``GET /user``); the repository is
  created under it when absent. An existing repository is continued only when
  it has the requested visibility, belongs to that account, and its ``main``
  is provably this app's.

  ``before_first_write`` runs once, after every read this push needs and right
  before it first changes GitHub; what it raises stops the push with nothing
  sent. It never runs when this exact revision is already there.
  """
  wrote = False

  async def write(method: str, path: str, body: dict[str, Any]) -> dict[str, Any]:
    nonlocal wrote
    if not wrote and before_first_write is not None:
      await before_first_write()
    wrote = True
    payload, _ = await github_json(github, method, path, body=body)
    return payload

  login = str(user.get("login") or "")
  if not login or not isinstance(user.get("id"), int):
    raise HTTPException(502, "GitHub did not return the connected account.")
  repository = f"{login}/{destination.repository_name}"
  encoded_repo = quote(repository, safe="/")
  repo, repo_status = await github_json(
    github, "GET", f"/repos/{encoded_repo}", allow_not_found=True,
  )
  created_repository = repo_status == 404
  if created_repository:
    repo = await write(
      "POST", "/user/repos",
      body={
        "name": destination.repository_name,
        "description": destination.description,
        "private": destination.private,
        "auto_init": False,
      },
    )
  if (
    str(repo.get("full_name") or "").casefold() != repository.casefold()
    or (repo.get("private") is True) is not destination.private
    or (repo.get("owner") or {}).get("id") != user.get("id")
  ):
    raise HTTPException(409, "That GitHub repository is not reusable for this app.")
  if (
    destination.owned_repository_id is not None and not created_repository
    and repo.get("id") != destination.owned_repository_id
  ):
    raise HTTPException(
      409,
      f"{repository} on GitHub is no longer the repository this app was sent to. "
      "Nothing was sent.",
    )

  managed = repository_marker(
    issuer=destination.issuer, subject=destination.subject,
    repository=repository, local_app_id=local_app_id,
  )
  release = release_marker(
    repository_marker=managed, accepted_commit=accepted_commit,
  )
  ref_path = f"/repos/{encoded_repo}/git/ref/heads/main"
  # GitHub answers 409 (not 404) when this newly-created repository has no
  # commits yet. More importantly, we already know no branch can exist: skip
  # the inconsistent read and create the first commit directly.
  if created_repository:
    ref, ref_status = None, 404
  else:
    try:
      ref, ref_status = await github_json(
        github, "GET", ref_path, allow_not_found=True,
      )
    except HTTPException as exc:
      # A push may resume after repository creation but before its first
      # commit. GitHub reports that unborn branch as 409, rather than the 404
      # it uses for an absent branch in an initialized repository.
      if exc.status_code != 409:
        raise
      ref, ref_status = None, 404
  parent_sha = ""
  parent_message = ""
  replacing = False
  if ref_status != 404:
    parent_sha = str((ref.get("object") or {}).get("sha") or "").lower()
    if not _SHA1.fullmatch(parent_sha):
      raise HTTPException(409, "GitHub could not resolve the repository main branch.")
    parent, _ = await github_json(
      github, "GET", f"/repos/{encoded_repo}/commits/{parent_sha}",
    )
    parent_message = str((parent.get("commit") or {}).get("message") or "")
    # Someone else moved main past the commit this destination last pushed:
    # replace their changes rather than refusing or trusting their message.
    replacing = (
      bool(destination.owned_head)
      and destination.owned_repository_id is not None
      and repo.get("id") == destination.owned_repository_id
      and parent_sha != destination.owned_head.lower()
    )
    # A repository is continued only when it is provably this app's: either
    # an earlier push marked it, or its main branch is already part of the
    # app's accepted history, so the fast-forward below keeps everything on
    # GitHub. Anything else is someone else's code.
    if not replacing and managed not in parent_message and not await asyncio.to_thread(
      accepted_history_contains, app, accepted_commit, parent_sha,
    ):
      raise HTTPException(
        409,
        "That repository already exists, and its latest version is not part of this app's history. Choose another name.",
      )
  else:
    # GitHub rejects every Git Database write while a repository has no
    # commits. Seed it with one real source file through the Contents API;
    # the managed marker makes an interrupted push safely resumable, and the
    # full accepted tree below replaces this partial seed atomically.
    seed = next(
      (item for item in files if item["path"] == "mobius.json"), files[0],
    )
    seed_path = quote(seed["path"], safe="/")
    initialized = await write(
      "PUT",
      f"/repos/{encoded_repo}/contents/{seed_path}",
      body={
        "message": f"Initialize {app.name} publication\n\n{managed}",
        "content": seed["content_base64"],
        "branch": "main",
      },
    )
    parent_sha = str((initialized.get("commit") or {}).get("sha") or "").lower()
    if not _SHA1.fullmatch(parent_sha):
      raise HTTPException(502, "GitHub did not initialize the source repository.")
    parent_message = managed

  if release in parent_message and not replacing:
    return PushedSource(repository, parent_sha, repo, created_repository)

  tree_items = []
  for item in files:
    blob = await write(
      "POST", f"/repos/{encoded_repo}/git/blobs",
      body={
        "content": item["content_base64"],
        "encoding": "base64",
      },
    )
    blob_sha = str(blob.get("sha") or "").lower()
    if not _SHA1.fullmatch(blob_sha):
      raise HTTPException(502, "GitHub did not return a source blob.")
    tree_items.append({
      "path": item["path"],
      "mode": item["mode"],
      "type": "blob",
      "sha": blob_sha,
    })
  tree = await write(
    "POST", f"/repos/{encoded_repo}/git/trees",
    body={"tree": tree_items},
  )
  tree_sha = str(tree.get("sha") or "").lower()
  if not _SHA1.fullmatch(tree_sha):
    raise HTTPException(502, "GitHub did not return the source tree.")
  commit = await write(
    "POST", f"/repos/{encoded_repo}/git/commits",
    body={
      "message": (
        f"{destination.commit_verb} {app.name} from Möbius\n\n"
        f"{managed}\n{release}"
      ),
      "tree": tree_sha,
      "parents": [parent_sha] if parent_sha else [],
    },
  )
  source_commit_sha = str(commit.get("sha") or "").lower()
  if not _SHA1.fullmatch(source_commit_sha):
    raise HTTPException(502, "GitHub did not return the source commit.")
  await write(
    "PATCH", f"/repos/{encoded_repo}/git/refs/heads/main",
    body={"sha": source_commit_sha, "force": False},
  )
  return PushedSource(repository, source_commit_sha, repo, created_repository)
