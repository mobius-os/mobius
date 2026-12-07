"""Validated wire and repository primitives for contribution services."""

from __future__ import annotations

import re

GITHUB_REPO = re.compile(
  r"^[A-Za-z0-9_.-]{1,100}/[A-Za-z0-9_.-]{1,100}$"
)
BRANCH_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,160}$")
GIT_SHA = re.compile(r"^[0-9a-fA-F]{7,64}$")
GITHUB_LOGIN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]{0,38}$")
COAUTHOR_TRAILER = (
  "Co-authored-by: Möbius Agent <mobius-agent@users.noreply.github.com>"
)


def coauthor_trailer_required(record: dict | None) -> bool:
  """Whether the reviewed commits must carry ``COAUTHOR_TRAILER``.

  Disclosure is the default. Only an explicit ``plan.coauthor_trailer: false``
  in the reviewed plan opts out, for a target project whose contribution policy
  forbids the trailer or at the owner's request.
  """
  plan = (record or {}).get("plan")
  return not (isinstance(plan, dict) and plan.get("coauthor_trailer") is False)


def can_push_pull_head(head_repo: dict, pull: dict, base_repo: dict) -> bool:
  """Whether the connected account can push to a pull request's head branch.

  GitHub allows it with push rights on the head repository, or, when the
  author of a fork pull request allowed edits by maintainers, with push rights
  on the base repository; that grant covers only this pull request's branch.
  """
  def writable(repo: dict) -> bool:
    return isinstance(repo, dict) and not (repo.get("archived") or repo.get("disabled"))

  def pushes(repo: dict) -> bool:
    permissions = repo.get("permissions") or {}
    return writable(repo) and any(permissions.get(name) is True for name in ("push", "maintain", "admin"))

  return writable(head_repo) and (
    pushes(head_repo) or (pull.get("maintainer_can_modify") is True and pushes(base_repo))
  )


SUBMIT_TIMEOUT_SECONDS = 90
# A reviewed push first runs the repository's mandatory pre-push gate as its
# own local step, without credentials, then sends the push. Each step gets
# this deadline, so one push can take up to twice it. It is distinct from
# ordinary GitHub reads: the full frontend unit gate takes about five minutes
# on a busy live platform, and a large first push can be slow, while a
# stalled read should still fail fast enough to remain actionable.
PUSH_TIMEOUT_SECONDS = 900
