"""Low-level Git/GitHub validation for reviewed contribution actions."""

from __future__ import annotations

import codecs
import errno
import hashlib
import json
import os
import re
import signal
import subprocess
import tempfile
import threading
import time
import unicodedata
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import IO, Callable, Iterable, Iterator
from urllib.parse import quote

from app import app_git, github_auth
from app.contribution_errors import ContributionSubmitError, push_gate_refused
from app.github_contribution_contract import (
  BRANCH_NAME as _BRANCH_NAME,
  COAUTHOR_TRAILER as _COAUTHOR_TRAILER,
  GITHUB_LOGIN as _GITHUB_LOGIN,
  GITHUB_REPO as _GITHUB_REPO,
  GIT_SHA as _GIT_SHA,
  PUSH_TIMEOUT_SECONDS as _PUSH_TIMEOUT,
  SUBMIT_TIMEOUT_SECONDS as _SUBMIT_TIMEOUT,
  coauthor_trailer_required,
)
from app.server_git import (
  ServerRepo, _git_env, _run_cmd, _scratch_home, _server_scratch, approved_account, scratch_root,
)
from app.terminal_output import readable_output


_FETCH_ATTEMPTS = 2
_FULL_GIT_OID = re.compile(r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")


def _is_transient_transport_error(message: str) -> bool:
  """Classify failures worth one safe retry before any public mutation.

  Rate limiting (429) is deliberately absent. The preflight retry below is
  sleepless, and GitHub answers a throttled caller with Retry-After, so an
  immediate second attempt would spend the only retry on a near-certain
  second rejection and add one more request to the throttle.
  """
  detail = str(message or "").lower()
  transient_markers = (
    "could not resolve host",
    "failed to connect",
    "connection reset",
    "connection timed out",
    "operation timed out",
    "remote end hung up unexpectedly",
    "remote hung up unexpectedly",
    "temporarily unavailable",
    "empty reply from server",
    "early eof",
    "http 500",
    "http 502",
    "http 503",
    "http 504",
    "the requested url returned error: 500",
    "the requested url returned error: 502",
    "the requested url returned error: 503",
    "the requested url returned error: 504",
  )
  return any(marker in detail for marker in transient_markers)

def _validate_repo_slug(value: object) -> str:
  repo = str(value or "")
  if not _GITHUB_REPO.match(repo):
    raise ContributionSubmitError("The staged GitHub repo is invalid.")
  return repo


def _validate_branch(value: object) -> str:
  branch = str(value or "")
  if (
    not _BRANCH_NAME.match(branch)
    or branch.startswith("-")
    or ".." in branch
    or "//" in branch
    or branch.endswith(("/", ".", ".lock"))
  ):
    raise ContributionSubmitError("The staged branch name is invalid.")
  return branch


def assert_publication_account() -> None:
  """Before a step of an approved publication: stop once another account is connected.

  Its writes already use the approved account's own token
  (server_git.approved_account); this stops them early and in plain words.
  Called before the write's own receipt phase is recorded, so a refusal here
  sent nothing; an earlier write's receipt stays for its reconciliation.
  """
  expected = approved_account.get()
  if expected is not None and github_auth.connected_user_id() != expected[0]:
    raise ContributionSubmitError(
      "The connected GitHub account changed after this was approved, so nothing "
      "more was sent. Review it again with the account you want to use.",
      status_code=409,
      code="github_account_changed",
    )


# The Git commands that talk to GitHub, and so get its credentials.
_NETWORK_GIT = frozenset({("fetch",), ("push",), ("ls-remote",)})


def _git(
  repo: Path,
  *args: str,
  check: bool = True,
) -> subprocess.CompletedProcess:
  timeout = _PUSH_TIMEOUT if args[:1] == ("push",) else _SUBMIT_TIMEOUT
  if args[:1] in _NETWORK_GIT:
    if not isinstance(repo, ServerRepo):
      return _network_git(repo, args, check=check, timeout=timeout)
  return _run_cmd(
    ["git", "-C", str(repo), *args],
    cwd=repo,
    check=check,
    timeout=timeout,
    env=_git_env(repo, network=args[:1] in _NETWORK_GIT),
  )


def _refs(repo: Path) -> dict[str, str]:
  listed = _git(repo, "for-each-ref", "--format=%(objectname) %(refname)")
  return dict(reversed(line.split(" ", 1)) for line in listed.stdout.splitlines() if line)


# The options contribution fetches and pushes use, all in ``--name[=value]``
# form. Anything else is refused rather than guessed at, so the positional
# arguments (URL, then refspecs) are always read correctly.
_NETWORK_OPTIONS = {
  "fetch": {"--no-tags", "--force", "--quiet", "--depth", "--filter", "--no-recurse-submodules"},
  "push": {"--force-with-lease", "--porcelain"},
  "ls-remote": set(),
}


def _network_args(args: tuple[str, ...]) -> list[str]:
  """The positional arguments of a fetch, push or ls-remote, checked."""
  command, rest = args[0], args[1:]
  positional = []
  for arg in rest:
    if arg.startswith("-"):
      if arg.split("=", 1)[0] not in _NETWORK_OPTIONS[command]:
        raise ContributionSubmitError(f"Contribution Git does not run {command} {arg}.")
    else:
      positional.append(arg)
  # A remote name or a relative path would be resolved through the checkout:
  # callers pass the URL they verified.
  if not positional or not ("/" in positional[0] or ":" in positional[0]):
    raise ContributionSubmitError(f"A contribution {command} must name its URL.")
  if command == "fetch" and (
      len(positional) < 2
      or any(not refspec.partition(":")[2] for refspec in positional[1:])):
    raise ContributionSubmitError("A contribution fetch must name each destination ref.")
  return positional


def _network_git(
  checkout: Path, args: tuple[str, ...], *, check: bool, timeout: int,
) -> subprocess.CompletedProcess:
  """Run one token-bearing fetch, push or ls-remote for ``checkout``.

  It runs in a scratch repository the server creates, reading the checkout's
  objects through an alternates file the server writes. With the alternate's
  ref listing switched off, no process that holds the token reads the
  checkout's config, hooks or attributes. A fetch names each destination
  ref: it starts from the checkout's refs, and a local, credential-free
  fetch hands what it fetched back to the checkout.
  """
  _network_args(args)
  objects = _git(
    checkout, "rev-parse", "--path-format=absolute", "--git-path", "objects",
  ).stdout.strip()

  def failed(proc: subprocess.CompletedProcess) -> subprocess.CompletedProcess:
    if check:
      detail = (proc.stderr or proc.stdout or "command failed").strip()
      raise ContributionSubmitError(detail[:600] or "GitHub command failed.")
    return proc

  with _server_scratch() as scratch:
    (scratch / "objects" / "info").mkdir(parents=True, exist_ok=True)
    (scratch / "objects" / "info" / "alternates").write_text(objects + "\n")
    before = {}
    if args[0] == "fetch":
      before = _refs(checkout)
      seeded = _run_cmd(
        ["git", "-C", str(scratch), "update-ref", "--stdin"], cwd=scratch,
        check=False, env=_git_env(scratch),
        input_text="".join(f"create {ref} {sha}\n" for ref, sha in before.items()),
      )
      if seeded.returncode != 0:
        return failed(seeded)
    proc = _run_cmd(
      ["git", "-C", str(scratch), *args], cwd=scratch, check=False,
      timeout=timeout, env=_git_env(scratch, network=True),
    )
    if args[0] == "fetch" and proc.returncode == 0:
      fetched = [ref for ref, sha in _refs(scratch).items() if before.get(ref) != sha]
      if fetched:
        # Local and credential-free: the checkout copies what it fetched.
        copied = _run_cmd(
          ["git", "-C", str(checkout), "fetch", "--quiet", "--no-tags", "--force",
           "--no-write-fetch-head", str(scratch), *(f"+{ref}:{ref}" for ref in fetched)],
          cwd=checkout, check=False, timeout=timeout,
          env={**_git_env(checkout), "GIT_ALLOW_PROTOCOL": "file"},
        )
        if copied.returncode != 0:
          return failed(copied)
  return proc if proc.returncode == 0 else failed(proc)


class PushWithheld(ContributionSubmitError):
  """A push stopped here right before it was sent, so nothing reached GitHub."""


class PushGateRefused(PushWithheld):
  """The repository's pre-push gate refused, timed out or could not start."""

  def __init__(self, transcript: str):
    refused = push_gate_refused(transcript)
    super().__init__(refused.message, code=refused.code, detail=refused.detail)


def push(
  repo: Path, remote: str, commit: str, ref: str, *, lease: str,
  before_send: Callable[[], None] | None = None,
) -> subprocess.CompletedProcess:
  """Push one exact commit to ``ref`` behind the repository's pre-push gate.

  The gate runs once, as its own local step, then the token-bearing push
  sends the same commit id. ``lease`` is the expected remote tip ("" for
  absent). Raises ``PushGateRefused`` when the gate refuses, times out or
  cannot start, and otherwise returns the push's result unchecked. The gate
  can run for minutes: ``before_send`` is the approval's last check, after it,
  and its refusal raises ``PushWithheld``.
  """
  _pre_push_gate(repo, remote, commit, ref, lease)
  if before_send is not None:
    try:
      before_send()
    except ContributionSubmitError as exc:
      raise PushWithheld(exc.message, exc.status_code, code=exc.code, detail=exc.detail) from exc
  return _send_push(repo, remote, commit, ref, lease)


def _exact_commit(commit: str) -> str:
  if not _FULL_GIT_OID.match(commit):
    raise ContributionSubmitError("Only an exact commit id can be pushed.")
  return commit


def _send_push(
  repo: Path, remote: str, commit: str, ref: str, lease: str,
) -> subprocess.CompletedProcess:
  """The network push alone, hooks inert; callers run the gate first."""
  return _git(
    repo, "push", f"--force-with-lease={ref}:{lease}", remote, f"{_exact_commit(commit)}:{ref}",
    check=False,
  )


def _executable(path: Path) -> bool:
  return path.is_file() and os.access(path, os.X_OK)


def _pre_push_hook(repo: Path) -> Path | None:
  """The pre-push hook Git would run in ``repo``, or None when there is none."""
  common = Path(_git(
    repo, "rev-parse", "--path-format=absolute", "--git-common-dir",
  ).stdout.strip())
  default = common / "hooks" / "pre-push"
  # Only the checkout's own scopes: command scope carries the inert override.
  listed = _git(repo, "config", "--show-scope", "--get-all", "core.hooksPath", check=False)
  if listed.returncode not in (0, 1):
    raise PushGateRefused("Git could not read where this checkout keeps its hooks.")
  configured = [
    value for scope, _, value in
    (line.partition("\t") for line in listed.stdout.splitlines())
    if scope in ("local", "worktree")
  ]
  if not configured:
    return default if _executable(default) else None
  # Git runs hooks from the worktree root, so a relative path starts there.
  top = _git(repo, "rev-parse", "--show-toplevel", check=False).stdout.strip()
  hooks = Path(configured[-1])
  hook = (hooks if hooks.is_absolute() else Path(top or common) / hooks) / "pre-push"
  if _executable(hook):
    return hook
  if _executable(default):
    raise PushGateRefused(
      "This checkout points its hooks away from the repository's pre-push "
      "checks, so they could not run."
    )
  return None


def _pre_push_gate(
  repo: Path, remote: str, commit: str, ref: str, lease: str,
) -> None:
  """Run the pre-push hook Git would run, as a pre-push hook, without credentials.

  The hook is found as Git finds it: under the checkout's own core.hooksPath
  when set, otherwise in the common hooks directory, where the platform
  installs its gate. A hooksPath without a pre-push hook while the common
  one exists is refused rather than skipping the gate. Like Git, it passes
  the pushed commit on stdin; checks the hook
  makes of HEAD or the working tree see the checkout as it is, as they did
  inside a push. It runs in its own process group, which is killed when it
  ends; a child that starts its own session leaves that group and can
  outlive it, though it never had credentials in its environment.
  """
  try:
    hook = _pre_push_hook(repo)
    if hook is None:
      return
    named = _git(repo, "remote", "get-url", remote, check=False)
  except (subprocess.TimeoutExpired, OSError, ContributionSubmitError) as exc:
    # Still local: nothing was sent, so this is a refusal, never ambiguous.
    if isinstance(exc, PushGateRefused):
      raise
    raise PushGateRefused(f"Git could not prepare the pre-push checks: {exc}") from exc
  url = named.stdout.strip() if named.returncode == 0 else remote
  line = f"{_exact_commit(commit)} {commit} {ref} {lease or '0' * 40}\n"
  with _scratch_home(_git_env(repo)) as env, \
      tempfile.TemporaryFile("w+") as stdin, tempfile.TemporaryFile("w+") as output:
    stdin.write(line)
    stdin.seek(0)
    def start(argv: list[str]) -> subprocess.Popen:
      return subprocess.Popen(
        argv, cwd=str(repo), env=env, stdin=stdin,
        stdout=output, stderr=subprocess.STDOUT, text=True, start_new_session=True,
      )

    try:
      try:
        proc = start([str(hook), remote, url])
      except OSError as exc:
        if exc.errno != errno.ENOEXEC:
          raise
        # Like Git, run a hook without an interpreter line through sh.
        proc = start(["/bin/sh", str(hook), remote, url])
    except OSError as exc:
      raise PushGateRefused(f"The pre-push checks could not start: {exc}") from exc
    try:
      returncode = proc.wait(timeout=_PUSH_TIMEOUT)
    except subprocess.TimeoutExpired:
      returncode = None
    finally:
      try:
        os.killpg(proc.pid, signal.SIGKILL)
      except ProcessLookupError:
        pass
      proc.wait()
    output.seek(0)
    transcript = output.read()
  if returncode is None:
    raise PushGateRefused(
      f"{transcript}\nThe pre-push checks did not finish within {_PUSH_TIMEOUT} seconds."
    )
  if returncode != 0:
    raise PushGateRefused(transcript)


def _gh(cwd: Path, *args: str, check: bool = True,
        input_text: str | None = None,
        workdir: Path | None = None) -> subprocess.CompletedProcess:
  """Run gh with the token, never in a contribution checkout.

  Every call names its repository (-R or an API path), so gh runs in an
  empty directory. Only a ``ServerRepo`` is used as gh's directory: the
  in-repo fork command needs one whose origin is upstream. Any other
  ``cwd`` is ignored; it keeps the ``gh(cwd, *args)`` shape the review
  modules share. ``workdir`` is a server-owned folder holding the files a
  command names relative to itself (``--attach ./shot.png``).
  """
  if isinstance(cwd, ServerRepo):
    return _run_cmd(["gh", *args], cwd=cwd, check=check, input_text=input_text,
                    env=_git_env(cwd, network=True))
  if workdir is not None:
    return _run_cmd(["gh", *args], cwd=workdir, check=check, input_text=input_text,
                    env=_git_env(workdir, network=True))
  with tempfile.TemporaryDirectory(prefix="gh-", dir=scratch_root()) as empty:
    return _run_cmd(["gh", *args], cwd=Path(empty), check=check, input_text=input_text,
                    env=_git_env(Path(empty), network=True))


def _assert_clean_worktree(repo: Path) -> None:
  status = _git(
    repo, "status", "--porcelain", "--ignore-submodules=none",
  ).stdout.strip()
  if status:
    raise ContributionSubmitError(
      "This staged branch has uncommitted source changes. Ask your agent "
      "to prepare the PR again before submitting.",
      code="working_changes",
    )


_GITHUB_WEB_COMMITTER = "noreply@github.com"


def _assert_coauthor_trailer(
  repo: Path, branch: str, record: dict | None = None,
) -> None:
  if not coauthor_trailer_required(record):
    return
  body = _git(repo, "log", "-1", "--format=%B", branch).stdout
  if _COAUTHOR_TRAILER in body:
    return
  committer = _git(repo, "log", "-1", "--format=%ce", branch).stdout.strip()
  if committer == _GITHUB_WEB_COMMITTER:
    # GitHub's own commits (Update branch, web edits) cannot carry the
    # trailer, which otherwise reads as a defect in the agent's commit.
    message = (
      "The newest commit on this pull request was added on GitHub (for "
      "example by Update branch) and doesn't carry the Möbius co-author "
      "line. Nothing was changed. Ask your agent to prepare it again."
    )
  else:
    message = (
      "This staged commit is missing the Möbius Agent co-author trailer. "
      "Leave feedback so your agent can prepare it again."
    )
  raise ContributionSubmitError(message, code="missing_coauthor")


def _connected_git_identity(state: dict, login: str) -> tuple[str, str]:
  if not _GITHUB_LOGIN.match(login):
    raise ContributionSubmitError("Reconnect GitHub before approving this PR.", 401)
  user_id = str(state.get("user_id") or "").strip()
  if user_id and not user_id.isdigit():
    raise ContributionSubmitError("Reconnect GitHub before approving this PR.", 401)
  return login, github_auth.noreply_email(login, user_id)


def _head_commit_metadata(repo: Path, branch: str) -> dict:
  out = _git(
    repo,
    "show", "-s",
    "--format=%H%x00%T%x00%an%x00%ae%x00%cn%x00%ce%x00%aI",
    branch,
  ).stdout.rstrip("\n")
  parts = out.split("\x00")
  if len(parts) != 7:
    raise ContributionSubmitError(
      "Could not inspect the staged commit attribution. Ask your agent "
      "to prepare this PR again."
    )
  return {
    "sha": parts[0],
    "tree": parts[1],
    "author_name": parts[2],
    "author_email": parts[3],
    "committer_name": parts[4],
    "committer_email": parts[5],
    "author_date": parts[6],
  }


def _head_sha_patch(record: dict, old_head: str, new_head: str) -> dict:
  if old_head == new_head:
    return {}
  plan = record.get("plan") if isinstance(record.get("plan"), dict) else {}
  return {
    "head_sha": new_head,
    "plan": {
      **plan,
      "head_sha": new_head,
      "attribution_normalized_from": old_head,
    },
  }


def _merge_error_patch(exc: ContributionSubmitError, patch: dict) -> ContributionSubmitError:
  if not patch:
    return exc
  return ContributionSubmitError(
    exc.message,
    exc.status_code,
    record_patch={**patch, **exc.record_patch},
    code=exc.code,
    detail=exc.detail,
  )


def _nothing_published(
  exc: ContributionSubmitError, record_patch: dict,
) -> ContributionSubmitError:
  """Send's wording for a shared check that refused before any public step."""
  return ContributionSubmitError(
    f"{exc.message} Nothing was published.",
    exc.status_code,
    record_patch=record_patch,
    code=exc.code,
    detail=exc.detail,
  )


def _record_patch_with(base: dict, extra: dict) -> dict:
  if not extra:
    return base
  if not base:
    return extra
  return {**base, **extra}


def _normalize_head_attribution(
  repo: Path,
  branch: str,
  *,
  author_name: str,
  author_email: str,
  base_sha: str,
  expected_diff: str,
  record: dict,
  before_amend: Callable[[dict], None] | None = None,
) -> dict:
  before = _head_commit_metadata(repo, branch)
  if head_attribution_matches(
    before, author_name=author_name, author_email=author_email,
  ):
    return {}

  parents = _git(
    repo, "show", "-s", "--format=%P", before["sha"],
  ).stdout.strip().split()
  raw_commit = _git(repo, "cat-file", "-p", before["sha"]).stdout
  _headers, separator, message = raw_commit.partition("\n\n")
  if not separator:
    raise ContributionSubmitError(
      "Could not inspect the staged commit before normalizing attribution."
    )

  identity_env = _git_env(repo)
  identity_env.update({
    "GIT_AUTHOR_NAME": author_name,
    "GIT_AUTHOR_EMAIL": author_email,
    "GIT_AUTHOR_DATE": before["author_date"],
    "GIT_COMMITTER_NAME": author_name,
    "GIT_COMMITTER_EMAIL": author_email,
    "GIT_COMMITTER_DATE": before["author_date"],
  })
  author_ident = _run_cmd(
    ["git", "-C", str(repo), "var", "GIT_AUTHOR_IDENT"],
    cwd=repo,
    env=identity_env,
  ).stdout.strip()
  committer_ident = _run_cmd(
    ["git", "-C", str(repo), "var", "GIT_COMMITTER_IDENT"],
    cwd=repo,
    env=identity_env,
  ).stdout.strip()
  canonical_lines = [f"tree {before['tree']}"]
  canonical_lines.extend(f"parent {parent}" for parent in parents)
  canonical_lines.extend((
    f"author {author_ident}",
    f"committer {committer_ident}",
  ))
  canonical_commit = "\n".join(canonical_lines) + "\n\n" + message
  expected_normalized_head = _run_cmd(
    ["git", "-C", str(repo), "hash-object", "-t", "commit", "--stdin"],
    cwd=repo,
    input_text=canonical_commit,
  ).stdout.strip()
  if not re.fullmatch(r"[0-9a-f]{40,64}", expected_normalized_head):
    raise ContributionSubmitError(
      "Could not derive the deterministic normalized commit identity."
    )

  if before_amend is not None:
    before_amend({
      **before,
      "parents": parents,
      "expected_normalized_head_sha": expected_normalized_head,
    })

  written_head = _run_cmd(
    [
      "git", "-C", str(repo), "hash-object", "-t", "commit", "-w", "--stdin",
    ],
    cwd=repo,
    input_text=canonical_commit,
  ).stdout.strip()
  if written_head != expected_normalized_head:
    raise ContributionSubmitError(
      "Writing the normalized commit produced an unexpected identity."
    )
  _git(
    repo,
    "update-ref",
    f"refs/heads/{branch}",
    expected_normalized_head,
    before["sha"],
  )

  after = _head_commit_metadata(repo, branch)
  if after["sha"] != expected_normalized_head:
    raise ContributionSubmitError(
      "Normalizing commit attribution produced an unexpected commit identity. "
      "Ask your agent to prepare this PR again."
    )
  if after["tree"] != before["tree"]:
    raise ContributionSubmitError(
      "Normalizing commit attribution changed the staged source tree. "
      "Ask your agent to prepare this PR again."
    )
  if not head_attribution_matches(
    after, author_name=author_name, author_email=author_email,
  ):
    raise ContributionSubmitError(
      "Could not normalize the staged commit attribution. Ask your agent "
      "to prepare this PR again."
    )
  branch_hash = hashlib.sha256(
    _reviewed_branch_diff(repo, base_sha, after["sha"])
  ).hexdigest()
  if branch_hash != expected_diff:
    raise ContributionSubmitError(
      "Normalizing commit attribution changed the reviewed diff. Ask your "
      "agent to prepare this PR again."
    )
  return _head_sha_patch(record, before["sha"], after["sha"])


def commit_identity_mismatch() -> ContributionSubmitError:
  """The shared review/Send refusal for a direct commit with another identity."""
  return ContributionSubmitError(
    "The reviewed commit's author or committer is not the connected GitHub "
    "account. It is published directly to the target repository, where "
    "reviewed commits are never rewritten, so nothing was published. Ask the "
    "agent to recommit it with the connected identity and stage it again.",
    code="commit_identity_mismatch",
  )


def publishes_to_target_repository(
  upstream_repo: str,
  login: str,
  *,
  direct_base: bool,
  existing_head_repository: str | None,
  push_permission: Callable[[], bool | None],
) -> bool | None:
  """Whether a reviewed PR's branch is pushed to the target repository itself.

  The reviewed commit is then published as-is: rewriting it would break an
  existing PR's public history. Its author and committer must already be the
  connected account. A fork publication instead normalizes the one reviewed
  commit before push. ``None`` means the push permission that decides it could
  not be read.
  """
  if existing_head_repository is not None:
    # A known PR's live head repository fixes the destination regardless of
    # the connected account's generic upstream permission.
    return existing_head_repository.casefold() == upstream_repo.casefold()
  if direct_base or upstream_repo.split("/", 1)[0].casefold() == login.casefold():
    return True
  return push_permission()


def head_attribution_matches(
  metadata: dict, *, author_name: str, author_email: str,
) -> bool:
  return (
    metadata["author_name"] == author_name
    and metadata["author_email"] == author_email
    and metadata["committer_name"] == author_name
    and metadata["committer_email"] == author_email
  )


def _assert_head_attribution(
  repo: Path,
  branch: str,
  *,
  author_name: str,
  author_email: str,
) -> None:
  """Require a directly published commit to carry the connected identity.

  Review applies the same rule, so this repeats it only for an account or
  branch that changed after review.
  """
  if not head_attribution_matches(
    _head_commit_metadata(repo, branch),
    author_name=author_name,
    author_email=author_email,
  ):
    raise commit_identity_mismatch()


def _upstream_default_branch(repo: Path, upstream_repo: str) -> str:
  proc = _gh(
    repo,
    "repo", "view", upstream_repo,
    "--json", "defaultBranchRef",
    "--jq", ".defaultBranchRef.name",
    check=False,
  )
  branch = (proc.stdout or "").strip() if proc.returncode == 0 else ""
  if not branch:
    branch = "main"
  return _validate_branch(branch)


@dataclass(frozen=True)
class PublicationTarget:
  """Where a new pull request goes: its branch to the target repository itself or to the owner's fork,
  and the branch it asks to merge into."""
  to_target: bool
  base_branch: str


def publication_target(upstream_repo: str, login: str) -> PublicationTarget | None:
  """The target of a new standalone pull request, read once for the owner's approval; ``None`` if unreadable.

  Send then publishes exactly there (github_contributions._submit_prepared_pr)
  instead of deciding again.
  """
  proc = _gh(Path("/"), "api", f"repos/{upstream_repo}",
             "--jq", "[.permissions.push, .default_branch] | @json", check=False)
  try:
    push, base = json.loads(proc.stdout) if proc.returncode == 0 else (None, None)
  except ValueError:
    return None
  if not isinstance(push, bool) or not isinstance(base, str) or not base:
    return None
  return PublicationTarget(bool(publishes_to_target_repository(
    upstream_repo, login, direct_base=False, existing_head_repository=None, push_permission=lambda: push,
  )), _validate_branch(base))


def upstream_push_permission(repo: Path, upstream_repo: str) -> bool | None:
  """Read the connected account's push permission; ``None`` if unreadable."""
  proc = _gh(
    repo,
    "api", f"repos/{upstream_repo}",
    "--jq", ".permissions.push",
    check=False,
  )
  value = (proc.stdout or "").strip().lower()
  if proc.returncode != 0 or value not in ("true", "false"):
    return None
  return value == "true"


def repository_private(repo: Path, slug: str) -> bool | None:
  """Whether GitHub says ``slug`` is private, read with the connected
  account; ``None`` if unreadable."""
  proc = _gh(repo, "api", f"repos/{slug}", "--jq", ".private", check=False)
  value = (proc.stdout or "").strip().lower()
  if proc.returncode != 0 or value not in ("true", "false"):
    return None
  return value == "true"


def _has_upstream_push_permission(repo: Path, upstream_repo: str) -> bool:
  return upstream_push_permission(repo, upstream_repo) is True


def _assert_upstream_push_permission(repo: Path, upstream_repo: str) -> None:
  """A same-repository publication pushes its branch to the target itself."""
  if not _has_upstream_push_permission(repo, upstream_repo):
    raise ContributionSubmitError(
      f"This account cannot push branches to {upstream_repo}, so nothing was "
      "sent. Use an account with push access there."
    )


def _upstream_branch_sha(
  repo: Path, upstream_repo: str, branch: str,
) -> str | None:
  """Read one upstream branch tip, returning ``None`` on an invalid response."""
  branch = _validate_branch(branch)
  proc = _gh(
    repo,
    "api",
    f"repos/{upstream_repo}/git/ref/heads/{quote(branch, safe='')}",
    "--jq", ".object.sha",
    check=False,
  )
  actual_sha = (proc.stdout or "").strip() if proc.returncode == 0 else ""
  return actual_sha if _GIT_SHA.match(actual_sha) else None


def _authoritative_upstream_branch_sha(
  repo: Path, upstream_repo: str, branch: str,
) -> str | None:
  """Read one branch tip, distinguishing absence from an unreadable remote.

  Publication uses the result as a force-with-lease precondition.  Treating a
  transport/auth/parser failure as an absent branch would turn that lease into
  a blind create, so only GitHub's explicit 404 maps to ``None``.
  """
  upstream_repo = _validate_repo_slug(upstream_repo)
  branch = _validate_branch(branch)
  proc = _gh(
    repo,
    "api",
    f"repos/{upstream_repo}/git/ref/heads/{quote(branch, safe='')}",
    "--jq", ".object.sha",
    check=False,
  )
  detail = (proc.stderr or proc.stdout or "").strip()
  if proc.returncode != 0:
    if "404" in detail and "not found" in detail.lower():
      return None
    raise ContributionSubmitError(
      "Could not verify the current GitHub branch before pushing. Nothing "
      "was sent; try again once GitHub is reachable.",
      detail=readable_output(detail),
    )
  actual_sha = (proc.stdout or "").strip()
  if not _FULL_GIT_OID.fullmatch(actual_sha):
    raise ContributionSubmitError(
      "GitHub returned an invalid branch commit. Nothing was pushed."
    )
  return actual_sha


def fetch_upstream_head(
  repo: Path, upstream_repo: str, upstream_branch: str,
) -> str:
  """Fetch one upstream branch tip into ``repo``'s objects and return its sha.

  The tip is fetched through a unique temporary ref that is removed again, so
  concurrent callers never race on a shared remote-tracking ref. Transient
  transport failures get one fresh attempt; failures carry
  ``upstream_fetch_unavailable`` (transient) or ``upstream_fetch_failed``.
  """
  remote_url = f"https://github.com/{upstream_repo}.git"
  ref_key = hashlib.sha256(
    f"{upstream_repo}\0{upstream_branch}\0{time.time_ns()}".encode("utf-8")
  ).hexdigest()[:24]
  upstream_ref = f"refs/mobius-submit/upstream-{ref_key}"
  try:
    fetch_detail = ""
    fetched = None
    fetch_was_transient = False
    for attempt in range(_FETCH_ATTEMPTS):
      fetched = None
      try:
        fetched = _git(
          repo,
          "fetch", "--no-tags", "--force",
          remote_url,
          f"+refs/heads/{upstream_branch}:{upstream_ref}",
          check=False,
        )
      except subprocess.TimeoutExpired as exc:
        fetch_detail = readable_output(
          exc.stderr or exc.stdout or
          f"Git fetch timed out after {exc.timeout} seconds."
        )
        fetch_was_transient = True
        if attempt + 1 < _FETCH_ATTEMPTS:
          continue
        break
      if fetched.returncode == 0:
        break
      observed_detail = readable_output(fetched.stderr or fetched.stdout or "")
      if observed_detail:
        fetch_detail = observed_detail
      fetch_was_transient = _is_transient_transport_error(fetch_detail)
      if not fetch_was_transient:
        break
      # Starting a fresh git process is the recovery boundary. There is no
      # sleep here: callers remain bounded, and deterministic rejections never
      # consume a second attempt.
      if attempt + 1 >= _FETCH_ATTEMPTS:
        break
    if fetched is None or fetched.returncode != 0:
      raise ContributionSubmitError(
        f"GitHub could not provide upstream {upstream_branch}.",
        code=(
          "upstream_fetch_unavailable" if fetch_was_transient
          else "upstream_fetch_failed"
        ),
        detail=fetch_detail or "Git fetch failed without diagnostic output.",
      )
    upstream_sha = _git(
      repo, "rev-parse", "--verify", f"{upstream_ref}^{{commit}}",
    ).stdout.strip()
    if not _GIT_SHA.match(upstream_sha):
      raise ContributionSubmitError(
        f"Could not resolve upstream {upstream_branch}.",
        code="upstream_unresolved",
      )
    return upstream_sha
  finally:
    _git(repo, "update-ref", "-d", upstream_ref, check=False)


def published_tip(repo: Path, upstream_repo: str, upstream_branch: str) -> str:
  """An upstream branch's tip as GitHub itself names it, with its commits fetched into ``repo``.

  ``fetch_upstream_head`` reads the tip back from a ref in the checkout, which
  an agent can write to; what the owner is shown must not rest on that. Asked
  before the fetch, so a branch that moves in between still holds this tip.
  """
  listed = _git(repo, "ls-remote", f"https://github.com/{upstream_repo}.git", f"refs/heads/{upstream_branch}")
  tip = (listed.stdout.split() or [""])[0]
  if not _FULL_GIT_OID.fullmatch(tip):
    raise ContributionSubmitError(f"Could not resolve upstream {upstream_branch}.", code="upstream_unresolved")
  fetch_upstream_head(repo, upstream_repo, upstream_branch)
  return tip


@dataclass(frozen=True)
class UpstreamMerge:
  """The exact upstream tip a branch was checked against, and whether it merges."""

  branch: str
  sha: str
  conflicts: bool

  @property
  def record_patch(self) -> dict:
    return {
      "last_submit_upstream_branch": self.branch,
      "last_submit_upstream_sha": self.sha,
    }


def inspect_upstream_merge(
  repo: Path, upstream_repo: str, branch: str,
) -> UpstreamMerge:
  """Fetch today's upstream default tip and report whether ``branch`` merges.

  A conflict is a fact about two exact commits, returned rather than raised.
  Failing to learn that fact (transport, unresolved ref, auth, or a
  ``merge-tree`` that could not run) still raises with its own code, so it is
  never mislabelled as a conflict.
  """
  upstream_branch = _upstream_default_branch(repo, upstream_repo)
  preflight_patch = {"last_submit_upstream_branch": upstream_branch}
  try:
    upstream_sha = fetch_upstream_head(repo, upstream_repo, upstream_branch)
  except ContributionSubmitError as exc:
    if exc.code == "upstream_unresolved":
      raise ContributionSubmitError(
        "Could not resolve the upstream branch for this PR. Leave feedback "
        "so your agent can refresh it.",
        record_patch=preflight_patch,
      ) from None
    raise ContributionSubmitError(
      (
        "GitHub was temporarily unreachable while Contribute checked "
        f"upstream {upstream_branch}. Nothing was published. Try Send "
        "again; leave feedback only if it keeps failing."
        if exc.code == "upstream_fetch_unavailable" else
        f"GitHub could not provide upstream {upstream_branch} while "
        "Contribute checked mergeability. Nothing was published. Leave "
        "feedback so your agent can inspect it."
      ),
      record_patch=preflight_patch,
      code=exc.code,
      detail=exc.detail,
    ) from None
  try:
    return merge_with_upstream(repo, upstream_branch, upstream_sha, branch)
  except ContributionSubmitError as exc:
    raise _nothing_published(exc, exc.record_patch) from None


def merge_with_upstream(
  repo: Path, upstream_branch: str, upstream_sha: str, branch: str,
) -> UpstreamMerge:
  """Report whether ``branch`` merges with one exact, already-local upstream tip.

  Raises ``upstream_merge_unavailable`` when the merge cannot be judged, for
  example when either commit is not available locally. Callers that refuse to
  publish on that say so themselves.
  """
  def unknown(detail: str) -> ContributionSubmitError:
    return ContributionSubmitError(
      f"Contribute could not check whether this PR merges with upstream "
      f"{upstream_branch}. Leave feedback so your agent can inspect it.",
      record_patch=UpstreamMerge(upstream_branch, upstream_sha, False).record_patch,
      code="upstream_merge_unavailable",
      detail=readable_output(detail),
    )

  # ``merge-tree`` exits 1 both for a conflict and for a commit it cannot
  # find, so both commits must exist before its exit code means anything.
  for rev in (upstream_sha, branch):
    if _git(
      repo, "rev-parse", "--verify", "--quiet", f"{rev}^{{commit}}",
      check=False,
    ).returncode != 0:
      raise unknown(f"Commit {rev} is not available locally.")
  # ``--no-messages`` leaves only the tree id and the conflicted-file list,
  # whose paths git quotes by default. A repository that turns
  # ``core.quotePath`` off can still print a path that is not UTF-8, which
  # leaves the verdict unknown rather than crashing.
  try:
    merged = _git(
      repo, "merge-tree", "--write-tree", "--no-messages", upstream_sha, branch,
      check=False,
    )
  except UnicodeDecodeError:
    raise unknown("git merge-tree printed a path that is not UTF-8.") from None
  # ``merge-tree --write-tree`` exits 0 when clean and 1 when conflicted.
  # Histories with no common ancestor cannot merge at all (git refuses them
  # fatally), which is a deterministic fact about the two commits, proven
  # structurally rather than from localized stderr. Anything else (a fatal
  # 128, a usage error, unreadable objects) is an unknown merge verdict, not a
  # conflict, and never a licence to publish.
  if merged.returncode in (0, 1):
    return UpstreamMerge(upstream_branch, upstream_sha, merged.returncode == 1)
  if _git(repo, "merge-base", upstream_sha, branch, check=False).returncode == 1:
    return UpstreamMerge(upstream_branch, upstream_sha, True)
  raise unknown(
    merged.stderr or merged.stdout or
    f"git merge-tree exited {merged.returncode} without diagnostic output."
  )


def _upstream_conflict_error(merge: UpstreamMerge) -> ContributionSubmitError:
  return ContributionSubmitError(
    (
      f"This PR no longer merges cleanly with upstream {merge.branch}. "
      "Leave feedback so your agent can refresh the branch before it is "
      "pushed."
    ),
    record_patch=merge.record_patch,
    code="upstream_conflict",
  )


def _assert_merges_with_upstream(
  repo: Path, upstream_repo: str, branch: str,
) -> dict:
  """Refuse a branch that conflicts with today's upstream (updates)."""
  merge = inspect_upstream_merge(repo, upstream_repo, branch)
  if merge.conflicts:
    raise _upstream_conflict_error(merge)
  return merge.record_patch


def opens_new_standalone_pr(
  plan: dict, *, existing_pr_number: int | None = None,
  direct_base: str | None = None,
) -> bool:
  """Whether publishing ``plan`` opens a new PR against the default branch.

  Only such a PR may open over an upstream overlap, and only it is shown by
  GitHub as ``merge-base..head``. An existing PR's update must still merge
  cleanly before anything is pushed.
  """
  return (
    existing_pr_number is None
    and direct_base is None
    and plan.get("action") == "pr"
  )


def reviewed_base_is_sole_merge_base(
  run: Callable[..., subprocess.CompletedProcess],
  upstream_sha: str, head: str, base_sha: str,
) -> bool:
  """Whether GitHub would show a new PR as exactly its reviewed diff.

  GitHub shows a new PR as ``merge-base..head``. That is byte-for-byte the
  reviewed ``base..head`` only when the reviewed base is the SOLE merge base
  of upstream and head. Ancestry alone is not enough: upstream may already
  hold some of the head's own commits (moving the merge base and shrinking
  the diff), or the histories may criss-cross. ``run`` executes one git
  command without raising, so Send and the read-only status card share this
  one proof. A git failure is an unknown answer and raises.
  """
  bases = run("merge-base", "--all", upstream_sha, head)
  if bases.returncode not in (0, 1):
    raise ContributionSubmitError(
      "Could not compare this PR's reviewed base with upstream.",
      code="upstream_merge_unavailable",
      detail=readable_output(bases.stderr or bases.stdout or ""),
    )
  return bases.returncode == 0 and (bases.stdout or "").split() == [
    str(base_sha).lower()
  ]


def upstream_merge_for_new_pr(
  repo: Path, upstream_repo: str, branch: str, base_sha: str, head_sha: str,
) -> dict:
  """Preflight a NEW standalone PR: publish only the exact reviewed diff.

  The PR may open even while it conflicts with newer upstream, because the
  owner approved this exact change and resolving the overlap is its next
  update. The returned patch then carries ``last_submit_upstream_conflict``,
  which Send records only once the PR is open, so Contribute and agents see
  that it needs upstream merged in (GitHub runs no PR workflows while it
  conflicts). Clean or not, a reviewed base that is not the sole merge base
  refuses. Existing-PR updates keep ``_assert_merges_with_upstream``.
  """
  merge = inspect_upstream_merge(repo, upstream_repo, branch)
  try:
    exact = reviewed_base_is_sole_merge_base(
      lambda *args: _git(repo, *args, check=False), merge.sha, branch, base_sha,
    )
  except ContributionSubmitError as exc:
    raise _nothing_published(exc, merge.record_patch) from None
  if not exact:
    raise _upstream_conflict_error(merge) if merge.conflicts else (
      ContributionSubmitError(
        f"This PR's reviewed base is not its only merge base with upstream "
        f"{merge.branch}, so GitHub would not show the reviewed diff. Nothing "
        "was published. Leave feedback so your agent can refresh the branch "
        "before it is pushed.",
        record_patch=merge.record_patch,
        code="upstream_base_moved",
      )
    )
  return {**merge.record_patch, **upstream_overlap_patch(merge, head_sha)}


def upstream_overlap_patch(merge: UpstreamMerge, head_sha: str) -> dict:
  """The ``last_submit_upstream_conflict`` a new PR opened over ``merge`` records."""
  if not merge.conflicts:
    return {}
  return {
    "last_submit_upstream_conflict": {
      "upstream_branch": merge.branch,
      "upstream_sha": merge.sha,
      "head_sha": str(head_sha).lower(),
      "next_pr_action": "merge_upstream_into_pr",
    },
  }


def _canonical_reviewed_oid(value: object, label: str) -> str:
  """Require the exact canonical object id the review actually named."""
  raw = str(value or "")
  if not raw:
    raise ContributionSubmitError(
      f"This record needs to be prepared again: it has no reviewed {label}."
    )
  if not _FULL_GIT_OID.fullmatch(raw):
    raise ContributionSubmitError(
      f"The reviewed {label} is not a full canonical Git object id. Ask the "
      "agent to refresh and review this contribution again."
    )
  return raw


def _resolve_reviewed_commit(repo: Path, value: object, label: str) -> str:
  raw = _canonical_reviewed_oid(value, label)
  try:
    resolved = _git(
      repo, "rev-parse", "--verify", f"{raw}^{{commit}}"
    ).stdout.strip()
  except ContributionSubmitError:
    raise ContributionSubmitError(
      f"The reviewed {label} is not present in the staged repo."
    )
  if not _FULL_GIT_OID.fullmatch(resolved) or resolved != raw:
    raise ContributionSubmitError(f"The reviewed {label} resolved incorrectly.")
  return resolved


def _reviewed_branch_diff(repo: Path, base_sha: str, head_sha: str) -> bytes:
  """The byte-exact canonical diff that staging, review status and Send hash.

  One definition only: decoding it as text would rewrite CR line endings and
  fail on non-UTF-8 source, so Send would refuse a correctly staged record.
  """
  diff = app_git._canonical_diff(repo, base_sha, head_sha)
  if diff is None:
    raise ContributionSubmitError(
      "Git could not compute the reviewed branch diff."
    )
  return diff


# What an owner approving a publication is shown of its changes, read from a
# server-owned copy of the reviewed commits (reviewed_copy) and never from a
# record: a record's stats, paths and patches are written by the app.
MAX_SHOWN_FILES = 1000
# The most commits one publication may send: each is read for paths the net diff leaves out (sent_history).
MAX_SENT_COMMITS = 1000
PATCH_PAGE_CHARS = 60_000
_RAW_STATUS = {"A": "added", "D": "deleted", "M": "modified", "T": "type_changed"}
# --text: whether a file is binary is decided by its content (_binary_blobs).
_SHOWN_DIFF = ("diff", "--text", "--no-ext-diff", "--no-textconv", "--no-color", "--no-renames", "--no-relative",
               "--ignore-submodules=none", "--src-prefix=a/", "--dst-prefix=b/")
# Git's own test: a NUL byte in a file's first 8000 bytes makes it binary.
_BINARY_PROBE = 8000
_NULL_OID = "0" * 40


def _read_git(repo: Path, *args: str | bytes, stdin: bytes | IO = b"", stdout: int | IO = subprocess.PIPE) -> bytes:
  """One local, credential-free Git command's raw output; a failure refuses in the route's words."""
  given = {"input": stdin} if isinstance(stdin, bytes) else {"stdin": stdin}
  try:
    proc = subprocess.run(["git", "-C", str(repo), *args], stdout=stdout, stderr=subprocess.PIPE, **given,
                          timeout=_SUBMIT_TIMEOUT, check=False, env=app_git._git_env(repo, read_only=True))
  except (OSError, subprocess.SubprocessError) as exc:
    raise ContributionSubmitError("Git could not read the reviewed changes.") from exc
  if proc.returncode != 0:
    raise ContributionSubmitError("Git could not read the reviewed changes.")
  return proc.stdout


def _copy_objects(checkout: Path, copy: ServerRepo, oids: Iterable[bytes]) -> None:
  """Copy exactly these objects. The copy names each by its content, so one the checkout altered is simply missing."""
  listed = b"".join(oid + b"\n" for oid in oids)
  if not listed:
    return
  # Through a file, so a large change is never held in memory.
  with tempfile.TemporaryFile(dir=copy) as pack:
    _read_git(checkout, "pack-objects", "--stdout", "-q", stdin=listed, stdout=pack)
    pack.seek(0)
    _read_git(copy, "index-pack", "--stdin", stdin=pack)


@contextmanager
def reviewed_copy(checkout: Path, base_sha: object, head_sha: object, public: tuple[str, ...] = (), *,
                  history: bool = True) -> Iterator[ServerRepo]:
  """A server-owned repository with the reviewed commits, to read what a push of them sends.

  An agent can write to the checkout, and its ``.git`` can make Git show other
  history or content than a push sends (a shallow marker, a swapped object
  file, a replace ref, attributes). None of that reaches this copy: the
  checkout only names objects to copy, and whatever it leaves out or altered
  is missing here, where every read of it refuses. A checkout cloned with a
  short history still reads, since only commits already public lack parents.

  It holds the commits behind base, head and ``public`` (just base and head
  without ``history``), the trees each sent commit is compared by, and the
  contents that differ between base and head.
  """
  base, head = _canonical_reviewed_oid(base_sha, "base sha"), _canonical_reviewed_oid(head_sha, "head sha")
  walk = ("rev-list", "--ignore-missing")
  public = tuple(oid for oid in public if _FULL_GIT_OID.fullmatch(oid))
  commits, compared = [base.encode(), head.encode()], {base.encode(), head.encode()}
  if history:
    commits = _read_git(checkout, *walk, base, head, *public, "--").split()
    compared.update(_read_git(checkout, *walk, "--parents", f"--max-count={MAX_SENT_COMMITS + 1}", head,
                              *(f"^{oid}" for oid in (base, *public)), "--").split())
  with _server_scratch() as copy:
    _copy_objects(checkout, copy, commits)
    _copy_objects(checkout, copy, _read_git(checkout, *walk, "--objects", "--no-object-names", "--filter=blob:none",
                                            "--no-walk", "--stdin", stdin=b"\n".join(compared) + b"\n").split())
    changed = _read_git(copy, *_SHOWN_DIFF, "--raw", "-z", "--no-abbrev", base, head).split(b"\0")[0::2]
    sides = [side.split(b" ") for side in changed if side]
    _copy_objects(checkout, copy, {oid for old_mode, new_mode, old, new, _status in sides
                                   for mode, oid in ((old_mode.lstrip(b":"), old), (new_mode, new))
                                   if mode not in (b"160000", b"000000")})
    yield copy


def _binary_blobs(repo: Path, oids: set[str]) -> tuple[set[str], dict[str, int]]:
  """(the blobs that cannot be shown as text, every blob's size), streaming each blob.

  A blob that is not valid UTF-8 counts too: shown with stand-in characters,
  two different contents could read the same."""
  binary, sizes = set(), {}
  if not oids:
    return binary, sizes
  proc = subprocess.Popen(["git", "-C", str(repo), "cat-file", "--batch"], stdin=subprocess.PIPE,
                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                          env=app_git._git_env(repo, read_only=True))
  # A killed Git reads as cut short below, so a stuck one refuses instead of hanging the request.
  watchdog = threading.Timer(_SUBMIT_TIMEOUT, proc.kill)
  watchdog.start()
  try:
    for asked in sorted(oids):
      # One object at a time: cat-file answers each line before reading the next.
      proc.stdin.write(f"{asked}\n".encode())
      proc.stdin.flush()
      oid, kind, size = proc.stdout.readline().decode().split()
      size = int(size)
      sizes[oid] = size
      left, probe, text = size + 1, b"", codecs.getincrementaldecoder("utf-8")()
      while left:
        chunk = proc.stdout.read(min(left, 1 << 16))
        if not chunk:
          raise ValueError("cut short")
        if len(probe) < _BINARY_PROBE:
          probe += chunk[:_BINARY_PROBE - len(probe)]
        left -= len(chunk)
        if text is not None:
          try:
            # The last byte read is the newline cat-file adds, not the blob's.
            text.decode(chunk, final=not left)
          except UnicodeDecodeError:
            text = None
      if kind != "blob" or b"\0" in probe or text is None:
        binary.add(oid)
  except (OSError, ValueError) as exc:
    raise ContributionSubmitError("Git could not read the reviewed changes.") from exc
  finally:
    watchdog.cancel()
    proc.kill()
    proc.wait()
  return binary, sizes


def _shown_path(raw: bytes) -> str:
  """A changed file's name as the owner reads it; refuses one that would show as another name."""
  try:
    path = raw.decode()
  except UnicodeDecodeError:
    path = ""
  # Control and invisible formatting characters (a line or paragraph break, a direction change).
  if not path or any(unicodedata.category(char) in {"Cc", "Cf", "Zl", "Zp"} for char in path):
    raise ContributionSubmitError(
      f"This change has a file whose name cannot be shown as it is: {ascii(raw)[1:]}. Ask the agent to rename it.",
      code="unreadable_file_name")
  return path


def _changed_entries(repo: Path, base: str, head: str, only: str | None = None) -> list[dict]:
  """Every changed file, or just the one named ``only``, whose contents alone are then read."""
  raw = _read_git(repo, *_SHOWN_DIFF, "--raw", "-z", "--no-abbrev", base, head).split(b"\0")
  counts = _read_git(repo, *_SHOWN_DIFF, "--numstat", "-z", base, head).split(b"\0")
  entries = []
  # --raw -z: ":<old mode> <new mode> <old oid> <new oid> <status>" then the path.
  for meta, path in zip(raw[0::2], raw[1::2]):
    if not meta.startswith(b":") or (only is not None and path != only.encode("utf-8", "replace")):
      continue
    old_mode, new_mode, old_oid, new_oid, status = meta[1:].decode().split(" ")
    entries.append({"raw_path": path, "path": _shown_path(path),
                    "status": _RAW_STATUS.get(status[:1], "modified"),
                    "submodule": "160000" in (old_mode, new_mode),
                    "blobs": [oid for oid in (old_oid, new_oid) if oid != _NULL_OID],
                    "blob": old_oid if status.startswith("D") else new_oid})
  # --numstat -z: "<added>\t<removed>\t<path>".
  by_path = {}
  for line in counts:
    added, _, rest = line.partition(b"\t")
    removed, _, path = rest.partition(b"\t")
    if path:
      by_path[path] = (added, removed)
  binary, sizes = _binary_blobs(repo, {oid for entry in entries if not entry["submodule"] for oid in entry["blobs"]})
  for entry in entries:
    added, removed = by_path.get(entry["raw_path"], (b"-", b"-"))
    entry["binary"] = not entry["submodule"] and any(oid in binary for oid in entry["blobs"])
    entry["size"] = sizes.get(entry["blob"])
    entry["added"] = None if entry["binary"] or added == b"-" else int(added)
    entry["removed"] = None if entry["binary"] or removed == b"-" else int(removed)
  return entries


def _file_patch(repo: Path, base: str, head: str, raw_path: bytes) -> str:
  # Both contents are valid UTF-8 (_binary_blobs); only Git's own copy of a
  # function name after "@@", cut to a byte length, can end inside a character.
  return _read_git(repo, *_SHOWN_DIFF, base, head, "--", b":(literal)" + raw_path).decode("utf-8", "replace")


def reviewed_changes(repo: Path, base_sha: object, head_sha: object) -> list[dict]:
  """Every file the reviewed commits change, by path.

  Each entry has the path, its status (added, deleted, modified,
  type_changed), the added and removed line counts (None for a binary file),
  ``binary`` with the blob's ``size`` in bytes, and ``submodule``. A rename
  shows as a deletion and an addition.
  """
  base = _resolve_reviewed_commit(repo, base_sha, "base sha")
  head = _resolve_reviewed_commit(repo, head_sha, "head sha")
  entries = _changed_entries(repo, base, head)
  if len(entries) > MAX_SHOWN_FILES:
    raise ContributionSubmitError(
      f"This change touches more than {MAX_SHOWN_FILES} files, too many to show for approval. "
      "Ask the agent to split it.", code="changes_too_large")
  shown = [{"path": entry["path"], "status": entry["status"], "added": entry["added"],
            "removed": entry["removed"], "binary": entry["binary"], "submodule": entry["submodule"],
            **({"size": entry["size"]} if entry["binary"] else {})} for entry in entries]
  return sorted(shown, key=lambda entry: entry["path"])


def assert_base_published(repo: Path, base_sha: object, public: tuple[str, ...]) -> None:
  """Refuse a send whose reviewed base holds a commit that is not public yet.

  ``public`` is the tip of the branch it goes into and, for an update, the
  pull request's current head. The owner is shown base..head, but a push sends
  every commit GitHub lacks: a base carrying an unpublished commit would send
  changes nobody was shown. A commit Git cannot read refuses too.
  """
  try:
    listed = _git(repo, "rev-list", "--max-count=1", _canonical_reviewed_oid(base_sha, "base sha"),
                  *(f"^{_canonical_reviewed_oid(sha, 'public commit')}" for sha in public), "--", check=False)
  except ContributionSubmitError:
    listed = None
  if listed is None or listed.returncode != 0:
    raise ContributionSubmitError(
      "This checkout does not have the current version of the branch it goes into, so what it sends cannot be "
      "checked. Nothing was sent. Ask the agent to prepare it again.",
      code="unpublished_base")
  if listed.stdout.strip():
    raise ContributionSubmitError(
      "This was prepared from a version that the branch it goes into does not have, so some of what it sends "
      "would not be shown. Nothing was sent. Ask the agent to prepare it again from that branch's current version.",
      code="unpublished_base")


def sent_history(repo: Path, base_sha: object, head_sha: object, public: tuple[str, ...] = ()) -> dict:
  """What a push sends beyond the net diff: its ``commits`` count, and in ``earlier`` each path one of them touches
  that the reviewed base and head leave alike (status ``removed_again`` or ``changed_back``).

  Commits already public (``public``, and the base) are not sent, so a merge
  of upstream lists nothing of upstream's own; a merge's own changes are read
  as a combined diff, which also catches content written in the merge.
  """
  base = _resolve_reviewed_commit(repo, base_sha, "base sha")
  head = _resolve_reviewed_commit(repo, head_sha, "head sha")
  sent = [head, *(f"^{oid}" for oid in (base, *public)), "--"]
  # Counting stops past the bound, so a huge history is refused without walking all of it.
  commits = int(_read_git(repo, "rev-list", "--count", f"--max-count={MAX_SENT_COMMITS + 1}", *sent))
  if commits > MAX_SENT_COMMITS:
    raise ContributionSubmitError(
      f"This change sends more than {MAX_SENT_COMMITS} commits, too many to check for approval. Ask the agent to "
      "squash its commits.", code="changes_too_large")
  touched = set(_read_git(repo, "log", "--format=", "--name-only", "-z", "--no-renames", "--no-relative",
                          "--ignore-submodules=none", "--root", "-c", *sent).split(b"\0"))
  net = set(_read_git(repo, *_SHOWN_DIFF, "--name-only", "-z", base, head).split(b"\0"))
  earlier = sorted(touched - net - {b""})
  if len(earlier) > MAX_SHOWN_FILES:
    raise ContributionSubmitError(
      f"This change's commits touch more than {MAX_SHOWN_FILES} files they later undo, too many to show for "
      "approval. Ask the agent to squash its commits.", code="changes_too_large")
  shown = [_shown_path(raw) for raw in earlier]
  kept = set(_read_git(repo, "--literal-pathspecs", "ls-tree", "-r", "-z", "--name-only", head, "--",
                       *earlier).split(b"\0")) if earlier else set()
  return {"commits": commits, "earlier": [{"path": path, "status": "changed_back" if raw in kept else "removed_again"}
                                          for raw, path in zip(earlier, shown)]}


def reviewed_file_patch(repo: Path, base_sha: object, head_sha: object, path: str, page: int) -> dict:
  """One page of one changed file's patch, as Git shows it between the reviewed base and head.

  ``path`` must name a changed file exactly as ``reviewed_changes`` lists it.
  A binary file or a submodule has no text to show: its entry says so.
  """
  base = _resolve_reviewed_commit(repo, base_sha, "base sha")
  head = _resolve_reviewed_commit(repo, head_sha, "head sha")
  entry = next((entry for entry in _changed_entries(repo, base, head, only=path) if entry["path"] == path), None)
  if entry is None:
    raise ContributionSubmitError("That file is not part of the reviewed changes.", code="not_changed")
  if entry["binary"] or entry["submodule"]:
    return {"path": path, "page": 1, "pages": 1, "patch": None}
  patch = _file_patch(repo, base, head, entry["raw_path"])
  pages = max(1, -(-len(patch) // PATCH_PAGE_CHARS))
  if not 1 <= page <= pages:
    raise ContributionSubmitError("That page of the patch does not exist.", code="not_changed")
  start = (page - 1) * PATCH_PAGE_CHARS
  return {"path": path, "page": page, "pages": pages, "patch": patch[start:start + PATCH_PAGE_CHARS]}


def _assert_fresh(
  record: dict, diff_path: Path, repo: Path, branch: str,
) -> tuple[str, str, str]:
  plan = record.get("plan") or {}
  expected_base = _resolve_reviewed_commit(repo, plan.get("base_sha"), "base sha")
  expected_head = _resolve_reviewed_commit(
    repo, plan.get("head_sha") or record.get("head_sha"), "head sha"
  )
  ancestry = _git(
    repo,
    "merge-base",
    "--is-ancestor",
    expected_base,
    expected_head,
    check=False,
  )
  if ancestry.returncode != 0:
    raise ContributionSubmitError(
      "The reviewed branch is no longer based on its recorded parent. Ask "
      "your agent to prepare this contribution again.",
      code="invalid_ancestry",
    )
  actual_head = _git(repo, "rev-parse", branch).stdout.strip()
  if actual_head != expected_head:
    raise ContributionSubmitError(
      "This branch changed after review. Ask your agent to refresh the "
      "Contribute card before submitting.",
      code="branch_moved",
    )
  expected_diff = str(plan.get("diff_sha256") or "").strip()
  if not expected_diff:
    raise ContributionSubmitError(
      "This record needs to be prepared again: it has no reviewed diff hash.",
      code="missing_diff_hash",
    )
  try:
    diff_bytes = diff_path.read_bytes()
  except OSError:
    raise ContributionSubmitError(
      "The reviewed diff is missing. Ask your agent to prepare this again.",
      code="missing_diff",
    )
  stored_hash = hashlib.sha256(diff_bytes).hexdigest()
  if stored_hash != expected_diff:
    raise ContributionSubmitError(
      "The reviewed diff changed. Ask your agent to refresh the "
      "Contribute card before submitting.",
      code="review_changed",
    )
  branch_hash = hashlib.sha256(
    _reviewed_branch_diff(repo, expected_base, expected_head)
  ).hexdigest()
  if branch_hash != expected_diff:
    raise reviewed_diff_mismatch()
  return expected_base, expected_head, expected_diff


def reviewed_diff_mismatch() -> ContributionSubmitError:
  """The stored review is not the branch's canonical diff, so nothing it proves
  (freshness, source provenance) can hold until it is prepared again."""
  return ContributionSubmitError(
    "The reviewed diff does not match the branch that would be pushed. "
    "Ask your agent to prepare this PR again.",
    code="diff_mismatch",
  )
