"""Bounded Git operations scoped to one Project root.

Reads may project a project nested inside the platform repository. Writes are
stricter: Projects can initialize or commit only when their own root is the
repository root, so an owner action can never stage unrelated Möbius files.

In a confined project (``untrusted_settings``: shared now, or since the
owner last trusted it) the repository's own settings are not the owner's: a
project agent's room can write ``.git`` (``project_agent_access``), and Git
starts programs its settings name (hooks, the file-system monitor, filters,
drivers, a submodule's ssh command, a local push URL's receiving hooks). So no
process outside a room reads those settings:

- every local command runs inside an agent room (``scripts/mobius_fence.py``):
  the repository writable only when the command writes, no network, and no
  settings file but the repository's own, so a program Git starts there
  reaches no more than the agent that could have named it;
- GitHub fetch and push run in a scratch repository the server creates
  (``server_git``, as contribution checkouts do): no system or
  global settings, https only, and only the repository the owner connected or
  imported (``Project.github_repository``), never one the room's origin names.
  The project's objects are read through an alternates file. A local command
  in the room then copies fetched refs into the project;
- a host that cannot build rooms runs none of a confined project's Git: its
  ``.git`` may have been written on a host that could, before its data moved.
"""

from __future__ import annotations

import contextlib
import contextvars
import functools
import os
import json
import re
import selectors
import subprocess
import sys
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath

from app import github_auth


_GIT_TIMEOUT_SECONDS = 5
_STATUS_OUTPUT_MAX = 512 * 1024
_DIFF_OUTPUT_MAX = 1024 * 1024
_CHANGED_PATHS_MAX = 32 * 1024 * 1024
_TREE_OUTPUT_MAX = 16 * 1024 * 1024
_CHANGE_LIMIT = 1000
_LINE_LIMIT = 5000
_HUNK_RE = re.compile(
  r"^@@ -(?P<old_start>\d+)(?:,(?P<old_count>\d+))? "
  r"\+(?P<new_start>\d+)(?:,(?P<new_count>\d+))? @@",
)
_GITHUB_REPOSITORY_RE = re.compile(
  r"^[A-Za-z0-9](?:[A-Za-z0-9_.-]{0,98}[A-Za-z0-9])?/"
  r"[A-Za-z0-9](?:[A-Za-z0-9_.-]{0,98}[A-Za-z0-9])?$"
)


@dataclass(frozen=True)
class SourceVisibility:
  """Which workspace paths Git review treats as non-source.

  ``hidden_dirs`` hide a folder name at any depth; ``hidden_root_dirs`` hide it
  only directly under the workspace root, matching ``workspace_files.list_entries``.
  """

  hidden_dirs: frozenset[str] = frozenset()
  hidden_root_dirs: frozenset[str] = frozenset()

  def hides(self, relative: PurePosixPath) -> bool:
    parts = relative.parts
    return bool(parts) and (
      parts[0] in self.hidden_root_dirs
      or any(part in self.hidden_dirs for part in parts)
    )


# The one project-root folder of managed build output. Review, commit staging,
# the file tree and build fingerprints all reserve exactly this folder, so a
# nested `src/artifacts/` is ordinary, reviewable source.
PROJECT_VISIBILITY = SourceVisibility(hidden_root_dirs=frozenset({"artifacts"}))


class GitProjectError(RuntimeError):
  """An owner-actionable repository error safe to surface at the route."""


_untrusted = contextvars.ContextVar("project_git_untrusted", default=False)
_pinned = contextvars.ContextVar("project_git_pinned_repository", default=None)
# Switched off for every command in an untrusted repository; they would
# otherwise run on a plain status read. Git's own upkeep would detach from the
# command that starts it and outlive its room (see ``_tidy``).
_INERT_CONFIG = (
  "-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null", "-c", "maintenance.auto=false",
)


@contextlib.contextmanager
def untrusted_settings(untrusted: bool, *, repository: str | None = None):
  """Within this block, treat the repository's own settings as untrusted
  when ``untrusted`` (a confined project): see the module docstring.
  ``repository`` is the GitHub repository its owner connected or imported,
  the only one an untrusted repository's fetch and push reach."""
  token = _untrusted.set(untrusted)
  pinned = _pinned.set(repository)
  try:
    yield
  finally:
    _pinned.reset(pinned)
    _untrusted.reset(token)


# Commands that talk to a remote; in a shared project only the scratch
# repository runs them (``_fetch_origin``, ``_push_origin``).
_NETWORK_COMMANDS = frozenset({"fetch", "push", "pull", "ls-remote"})


def _confined() -> bool:
  if not _untrusted.get():
    return False
  if not _rooms_available():
    raise GitProjectError(
      "This project has been shared, and this Möbius cannot confine Git, so its "
      "Git stays off here until you trust the project again."
    )
  return True


def _git(cwd: Path, *args: str, writes: bool = False, reads: tuple[Path, ...] = ()) -> list[str]:
  """The command line for one Möbius Git command in ``cwd`` (``writes``:
  it changes the repository; ``reads``: other folders it reads)."""
  if not _confined():
    return ["git", "-C", str(cwd), *args]
  # The one fetch here is local: from the scratch repository it may read.
  local_fetch = args[0] == "fetch" and any(str(path) in args for path in reads)
  if args[0] in _NETWORK_COMMANDS and not local_fetch:
    raise GitProjectError("A shared project's Git reaches GitHub only through Möbius's own copy.")
  repo = str(cwd.resolve())
  return [
    sys.executable, "-I", str(_FENCE), "--home", _room_home(repo),
    "--rw" if writes else "--ro", repo, "--cwd", repo,
    *[arg for path in reads for arg in ("--ro", str(path))],
    *[arg for name in _ROOM_ENV for arg in ("--keep-env", name)],
    # No settings file in the room's home applies.
    "--", "env", "GIT_CONFIG_GLOBAL=/dev/null",
    "git", "-C", str(cwd), *_INERT_CONFIG, *args,
  ]


# The settings Möbius's Git commands set, kept inside the room.
_ROOM_ENV = ("GIT_OPTIONAL_LOCKS", "GIT_TERMINAL_PROMPT", "LC_ALL")


_FENCE = Path(__file__).resolve().parent.parent / "scripts" / "mobius_fence.py"


@functools.cache
def _rooms_available() -> bool:
  """Only the host's own answer means "no rooms". A check that cannot run
  refuses the command instead, and is not cached, so one transient failure
  cannot take shared projects out of their rooms until the next restart."""
  try:
    answer = subprocess.run(
      [sys.executable, "-I", str(_FENCE), "--check"],
      stdin=subprocess.DEVNULL, capture_output=True, text=True, check=True, timeout=10,
    )
    available = json.loads(answer.stdout).get("available")
  except (OSError, subprocess.SubprocessError, ValueError, AttributeError) as exc:
    raise GitProjectError("Möbius could not check whether this host can confine Git.") from exc
  if not isinstance(available, bool):
    raise GitProjectError("Möbius could not check whether this host can confine Git.")
  return available


def _room_home(repo: str) -> str:
  """A home of its own for Git in this repository's rooms."""
  import hashlib
  import tempfile
  home = (
    Path(tempfile.gettempdir()) / "mobius-project-git-room"
    / hashlib.sha256(repo.encode()).hexdigest()[:16]
  )
  home.mkdir(mode=0o700, parents=True, exist_ok=True)
  return str(home)


def _safe_git_error(value: str) -> str:
  value = re.sub(r"https://[^/@\s]+@", "https://***@", value)
  return value[:400]


def _run_git_write(
  cwd: Path, *args: str, timeout: int = 15, reads: tuple[Path, ...] = (),
) -> str:
  env = {
    **os.environ,
    "GIT_TERMINAL_PROMPT": "0",
    "LC_ALL": "C",
  }
  try:
    result = subprocess.run(
      _git(cwd, *args, writes=True, reads=reads),
      stdin=subprocess.DEVNULL,
      capture_output=True,
      env=env,
      timeout=timeout,
      check=False,
    )
  except (OSError, subprocess.TimeoutExpired) as exc:
    raise GitProjectError("Git did not finish in time.") from exc
  if result.returncode != 0:
    detail = result.stderr.decode("utf-8", "replace").strip().splitlines()
    message = detail[-1] if detail else "Git could not complete that action."
    raise GitProjectError(_safe_git_error(message))
  return result.stdout.decode("utf-8", "replace").strip()


def _tidy(repo: Path) -> None:
  """Let Git pack a confined project's objects when it is due, in the
  background as after any commit, but in a room of its own: past the end of
  its room a program can open no file, and Git would give up unnoticed."""
  if not _confined():
    return  # its commands do this themselves
  with contextlib.suppress(OSError):  # what came before it is done either way
    subprocess.Popen(
      _git(repo, "-c", "maintenance.autoDetach=false", "-c", "gc.autoDetach=false",
           "maintenance", "run", "--auto", "--quiet", writes=True),
      stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
      start_new_session=True,
    )


def _stage_project(root: Path) -> None:
  excluded = (f":(exclude){name}" for name in sorted(PROJECT_VISIBILITY.hidden_root_dirs))
  _run_git_write(root, "add", "-A", "--", ".", *excluded)


def _ensure_commit_identity(root: Path) -> None:
  for key, fallback in (
    ("user.name", "Möbius Owner"),
    ("user.email", "owner@mobius.local"),
  ):
    code, output, _ = _run_git(root, "config", "--get", key, limit=1024)
    if code != 0 or not output.strip():
      _run_git_write(root, "config", key, fallback)


@dataclass(frozen=True)
class MemberEdit:
  """A change a project member saved at ``at`` (naive UTC). ``paths``: what a
  commit that carries it changes, under the names files have now."""
  name: str
  paths: tuple[str, ...]
  at: datetime


def _commit_staged(root: Path, message: str, member_edits: Sequence[MemberEdit]) -> None:
  """Commit what is staged as the owner, naming the members it carries."""
  who: list[str] = []
  if _confined() and (account := github_auth.commit_identity()):
    # A room sees neither the owner's global settings nor a trustworthy
    # identity in the repository's own. Git takes a person's name from
    # ``author`` and ``committer`` before ``user``, wherever each is set.
    who = [arg for person in ("user", "author", "committer")
           for arg in ("-c", f"{person}.name={account[0]}", "-c", f"{person}.email={account[1]}")]
  _run_git_write(root, *who, "commit", "-m", _naming(message, _staged_editors(root, member_edits)))
  _tidy(root)


_TRAILER_RE = re.compile(r"[A-Za-z0-9-]+: \S")


def _naming(message: str, editors: Sequence[str]) -> str:
  """``message`` with an ``Edited-by`` trailer for each editor. Written here:
  Git's own ``--trailer`` obeys ``trailer.*`` settings in the repository,
  which can drop these lines or add others."""
  if not editors:
    return message
  message = message.rstrip()
  _, gap, last = message.rpartition("\n\n")
  # Trailers count only in the last paragraph, so these join any already there.
  joins = gap and all(_TRAILER_RE.match(line) for line in last.splitlines())
  return message + ("\n" if joins else "\n\n") + "\n".join(f"Edited-by: {name}" for name in editors)


def last_commit_at(root: Path) -> datetime:
  """When the last commit was made (naive UTC), or the start of time."""
  code, output, _ = _run_git(root, "log", "-1", "--format=%ct", limit=1024)
  if code != 0:
    return datetime.min
  try:
    return datetime.fromtimestamp(int(output), UTC).replace(tzinfo=None)
  except (OverflowError, OSError, ValueError):
    # Git takes dates no calendar here holds. That far off, every edit is older.
    return datetime.max


def _staged_editors(root: Path, member_edits: Sequence[MemberEdit]) -> list[str]:
  """Who edited a staged file since the last commit."""
  if not member_edits:
    return []
  # Commit times are whole seconds; an edit saved within that second counts.
  since = last_commit_at(root)
  code, output, _ = _run_git(root, "diff", "--cached", "--name-only", "--no-renames", "-z")
  if code != 0:
    raise GitProjectError("Git could not inspect the staged changes.")
  staged: set[str] = set()
  for name in output.decode("utf-8", "surrogateescape").split("\0")[:-1]:
    # A folder's move or removal is one edit, named by the folder.
    staged.update((name, *(parent.as_posix() for parent in PurePosixPath(name).parents)))
  return sorted({" ".join(edit.name.split()) for edit in member_edits
                 if edit.at >= since and staged.intersection(edit.paths)})


def _leave_out_credentials(root: Path) -> None:
  """What a project never shares (``project_scan``) is not committed either,
  so sending the project to GitHub cannot take it along."""
  from app import credential_files, project_scan
  patterns = [
    *map(credential_files.in_any_case, sorted(project_scan.EXCLUDED - {".git"})),
    *(credential_files.in_any_case(f"*{end}") for end in project_scan.CREDENTIAL_SUFFIXES),
    *credential_files.ignore_patterns(),
  ]
  with (root / ".git" / "info" / "exclude").open("a", encoding="utf-8") as exclude:
    exclude.write("\n".join([*patterns, ""]))


def initialize_project(root: Path, member_edits: Sequence[MemberEdit] = ()) -> dict:
  """Create a project-owned repository and its first local snapshot."""
  root = root.resolve()
  # Project roots normally sit beneath /data's safety-net repository. A parent
  # repository is not project versioning: initialize a nested, project-owned
  # repository and let future commits resolve to that nearest root.
  if (root / ".git").exists():
    raise GitProjectError("This project already has its own repository.")
  _run_git_write(root, "init", "-b", "main")
  _leave_out_credentials(root)
  _ensure_commit_identity(root)
  _stage_project(root)
  staged = subprocess.run(
    _git(root, "diff", "--cached", "--quiet"),
    stdin=subprocess.DEVNULL, capture_output=True, check=False, timeout=10,
  )
  if staged.returncode == 1:
    _commit_staged(root, "Start project", member_edits)
  elif staged.returncode not in (0, 1):
    raise GitProjectError("Git could not inspect the first snapshot.")
  return project_status(root)


def commit_project(
  root: Path, message: str, expected_head: str | None = None, member_edits: Sequence[MemberEdit] = (),
) -> dict:
  """Commit the current project tree without ever staging a parent repo."""
  root = root.resolve()
  context = _discover(root)
  if context is None:
    raise GitProjectError("This project has no Git repository to commit to yet.")
  if context.repo != root:
    raise GitProjectError(
      "This project is inside a shared repository and cannot be committed here."
    )
  _ensure_commit_identity(root)
  _current_branch, current_head = _branch_and_head(context)
  if expected_head is not None and expected_head != current_head:
    raise GitProjectError("The project changed since this view was loaded. Refresh and try again.")
  _stage_project(root)
  staged = subprocess.run(
    _git(root, "diff", "--cached", "--quiet"),
    stdin=subprocess.DEVNULL, capture_output=True, check=False, timeout=10,
  )
  if staged.returncode == 0:
    raise GitProjectError("There are no changes to commit.")
  if staged.returncode != 1:
    raise GitProjectError("Git could not inspect the staged changes.")
  _commit_staged(root, message, member_edits)
  return project_status(root)


@dataclass(frozen=True)
class DiscardStep:
  """One changed file going back to the last commit: what it holds now and
  what the commit holds (None where the file is absent), and whether Git's
  index holds a change of it too."""
  path: str
  current: bytes | None
  committed: bytes | None
  executable: bool
  staged: bool


def discard_plan(root: Path, paths: list[str], *, max_bytes: int) -> list[DiscardStep]:
  """What taking changes back to the last commit does for the changed project
  files among ``paths`` (unchanged paths are ignored). A
  new file goes away, a removed one comes back, a changed one gets the
  commit's content. It changes nothing; the caller lands the steps through
  the project's write path and then ``unstage``s them."""
  root = root.resolve()
  context = _discover(root)
  if context is None:
    raise GitProjectError("This project has no Git repository, so there is no commit to go back to.")
  if context.repo != root:
    raise GitProjectError("This project is inside a shared repository and cannot discard changes here.")
  code, _output, _truncated = _run_git(context.repo, "rev-parse", "-q", "--verify", "HEAD^{commit}", limit=512)
  if code != 0:
    raise GitProjectError("Commit something first: there is no commit to go back to.")
  status = project_status(root)
  if status["truncated"]:
    raise GitProjectError("This project has too many changes to discard here.")
  wanted = set(paths)
  steps = []
  for row in status["changes"]:
    path = row["path"]
    if path not in wanted:
      continue
    if row["status"] == "conflict":
      raise GitProjectError(f"Finish the merge of {path} before discarding its changes.")
    target = root / path
    if target.is_symlink() or (target.exists() and not target.is_file()):
      raise GitProjectError(f"{path} is not a regular file, so it cannot be discarded here.")
    if target.exists() and target.stat().st_size > max_bytes:
      raise GitProjectError(f"{path} is too large to discard here.")
    committed, executable = _committed_file(context, path, max_bytes)
    current = target.read_bytes() if target.exists() else None
    steps.append(DiscardStep(path, current, committed, executable, row["staged"]))
  return steps


def in_last_commit(root: Path, paths: Sequence[str]) -> set[str]:
  """Which of these project files the last commit holds, so that discarding
  would bring that version back."""
  context = _discover(root)
  if context is None:
    return set()
  prefix = "" if context.scope == "." else f"{context.scope}/"
  code, output, _truncated = _run_git(
    context.repo, "ls-tree", "-r", "-z", "--name-only", "--full-tree", "HEAD", "--", *(prefix + path for path in paths),
  )
  held = {path.decode("utf-8", "surrogateescape") for path in output.split(b"\0")} if code == 0 else set()
  return {path for path in paths if prefix + path in held}


def _committed_file(context: _GitContext, path: str, max_bytes: int) -> tuple[bytes | None, bool]:
  """A file's content in HEAD and whether it is executable there; (None,
  False) when HEAD does not have it."""
  code, output, _truncated = _run_git(
    context.repo, "ls-tree", "-z", "-l", "HEAD", "--", f":(literal){path}", limit=4096,
  )
  record = output.split(b"\0")[0] if code == 0 else b""
  if not record:
    return None, False
  mode, kind, blob, size = record.split(b"\t", 1)[0].split()
  if kind != b"blob" or mode not in (b"100644", b"100755"):
    raise GitProjectError(f"{path} is not a regular file in the last commit, so it cannot be discarded here.")
  if int(size) > max_bytes:
    raise GitProjectError(f"{path} is too large to discard here.")
  code, content, truncated = _run_git(
    context.repo, "cat-file", "blob", blob.decode("ascii"), limit=max_bytes + 1,
  )
  if code != 0 or truncated:
    raise GitProjectError(f"Git could not read {path} from the last commit.")
  return content, mode == b"100755"


def unstage(root: Path, paths: list[str]) -> None:
  """Take ``paths`` out of Git's index, back to the last commit's entries,
  so a discarded file is not left staged."""
  for start in range(0, len(paths), 100):
    _run_git_write(
      root.resolve(), "reset", "-q", "HEAD", "--",
      *(f":(literal){path}" for path in paths[start:start + 100]),
    )


def _owned_context(root: Path) -> _GitContext:
  root = root.resolve()
  context = _discover(root)
  if context is None:
    raise GitProjectError("Connect a GitHub repository first.")
  if context.repo != root:
    raise GitProjectError(
      "This project has no Git repository of its own. Connect a GitHub repository first."
    )
  return context


def _github_repository(remote_url: str) -> str | None:
  value = remote_url.strip()
  match = re.fullmatch(
    r"(?:https://github\.com/|git@github\.com:)([^/\s]+/[^/\s]+?)(?:\.git)?/?",
    value,
    flags=re.IGNORECASE,
  )
  if match is None:
    return None
  repository = match.group(1).removesuffix(".git")
  return repository if _GITHUB_REPOSITORY_RE.fullmatch(repository) else None


def connect_github_remote(root: Path, repository: str, member_edits: Sequence[MemberEdit] = ()) -> str:
  """Attach one validated GitHub origin and return its ``owner/name``. A
  private project's existing remote is the owner's and is never replaced; a
  confined project's origin is whatever its room wrote, so the owner's choice
  replaces it. A project with no Git of its own gets it here."""
  repository = repository.strip().removesuffix(".git").strip("/")
  if not _GITHUB_REPOSITORY_RE.fullmatch(repository):
    raise GitProjectError("Use a GitHub repository in owner/name form.")
  context = _discover(root.resolve())
  if context is None or context.repo != root.resolve():
    # Nothing to press first: the project as it is now becomes the first
    # commit to send. What Möbius saved by itself until here stays in its own
    # history (``project_history``).
    initialize_project(root, member_edits)
  context = _owned_context(root)
  origin = _origin_url(context)
  if origin and not _untrusted.get():
    if _github_repository(origin) == repository:
      return repository
    raise GitProjectError(
      "This project already has an origin. Remove or change it outside this flow first."
    )
  _run_git_write(
    context.repo, "remote", "set-url" if origin else "add", "origin",
    f"https://github.com/{repository}.git",
  )
  return repository


def _origin_url(context: "_GitContext") -> str | None:
  code, output, _truncated = _run_git(
    context.repo, "config", "--get", "remote.origin.url", limit=4096,
  )
  value = output.decode("utf-8", "replace").strip() if code == 0 else ""
  return value or None


def _connected_repository(context: "_GitContext") -> str | None:
  """The GitHub repository fetch and push reach. In a private project, its
  origin's. In a confined one, the repository the owner connected, and only
  while origin still names it: the room can rewrite origin, so a different
  one shows the project as not connected until the owner connects it again."""
  origin = _origin_url(context)
  repository = _github_repository(origin) if origin else None
  if not _untrusted.get():
    return repository
  pinned = _pinned.get()
  return pinned if pinned is not None and repository == pinned else None


def _branch_upstream(context: _GitContext, branch: str) -> tuple[str | None, str | None, str | None]:
  """Return ``(comparison ref, display name, push branch)`` from the branch's upstream config.

  The push branch is the branch on ``origin`` that Push updates. Git's own
  upstream config names it (``branch.<b>.remote`` and ``branch.<b>.merge``);
  never reverse-map it from a tracking-ref name, which a local branch or a
  custom fetch refspec can imitate. An upstream on another remote, a local
  branch, or a remote Git cannot resolve has no GitHub destination: its push
  branch is ``None`` and Push refuses rather than guess one.
  """
  code, output, _truncated = _run_git(
    context.repo, "for-each-ref",
    "--format=%(upstream:remotename)%00%(upstream:remoteref)%00%(upstream)%00%(upstream:short)",
    f"refs/heads/{branch}", limit=4096,
  )
  fields = output.decode("utf-8", "replace").rstrip("\n").split("\0") if code == 0 else []
  remote, remote_ref, tracking_ref, tracking = (fields + ["", "", "", ""])[:4]
  if not remote:
    code, _output, _truncated = _run_git(
      context.repo, "config", "--get", f"branch.{branch}.merge", limit=1024,
    )
    if code == 0:
      return None, None, None
    tracking_ref, tracking = f"refs/remotes/origin/{branch}", f"origin/{branch}"
    push_branch: str | None = branch
  elif remote == "origin" and remote_ref.startswith("refs/heads/"):
    push_branch = remote_ref.removeprefix("refs/heads/")
  else:
    push_branch = None
  # A configured upstream that has not been fetched yet still names the push
  # branch; there is just nothing local to compare with until the next fetch.
  if not tracking_ref or not tracking:
    return None, None, push_branch
  code, _output, _truncated = _run_git(
    context.repo, "show-ref", "--verify", "--quiet", tracking_ref, limit=128,
  )
  if code != 0:
    return None, None, push_branch
  return tracking_ref, tracking, push_branch


def _revision_count(context: _GitContext, revision: str) -> int:
  code, output, _truncated = _run_git(
    context.repo, "rev-list", "--count", revision, "--", limit=128,
  )
  if code != 0:
    return 0
  try:
    return max(0, int(output.strip() or b"0"))
  except ValueError:
    return 0


def project_remote_status(root: Path) -> dict:
  """Fetch-free, credential-free GitHub synchronization projection."""
  status, _ref = _remote_status(root)
  return status


def _remote_status(root: Path) -> tuple[dict, str | None]:
  """Keep the exact ref for Git operations, separate from its display name."""
  root = root.resolve()
  context = _discover(root)
  if context is None or context.repo != root:
    return {
      "available": False,
      "repository_scope": None if context is None else "shared",
      "connected": False,
      "repository": None,
      "web_url": None,
      "branch": None,
      "head": None,
      "upstream": None,
      "push_branch": None,
      "ahead": 0,
      "behind": 0,
      "diverged": False,
      "commits": [],
      "dirty": False,
    }, None
  branch, head = _branch_and_head(context)
  status = project_status(root)
  repository = _connected_repository(context)
  tracking_ref, upstream, push_branch = (
    _branch_upstream(context, branch) if branch else (None, None, None)
  )
  ahead = 0
  behind = 0
  commits: list[dict[str, str]] = []
  if tracking_ref:
    code, counts, _truncated = _run_git(
      context.repo, "rev-list", "--left-right", "--count",
      f"HEAD...{tracking_ref}", "--", limit=128,
    )
    if code == 0:
      try:
        ahead, behind = [int(value) for value in counts.split()[:2]]
      except (TypeError, ValueError):
        ahead = behind = 0
    revision_range = f"{tracking_ref}..HEAD"
  else:
    ahead = _revision_count(context, "HEAD") if repository else 0
    revision_range = "HEAD"
  if repository and ahead:
    code, output, _truncated = _run_git(
      context.repo, "log", "-n", "20", "--encoding=UTF-8", "--format=%h%x09%s",
      revision_range, "--",
      limit=32 * 1024,
    )
    if code == 0:
      # Git terminates each row with LF. Other text separators belong
      # to the subject; the output limit can also cut the last row short.
      for line in output.decode("utf-8", "replace").split("\n")[:-1]:
        commit, _, subject = line.partition("\t")
        if commit:
          commits.append({"id": commit[:16], "subject": subject[:240]})
  return {
    "available": True,
    "repository_scope": "project",
    "connected": repository is not None,
    "repository": repository,
    "web_url": f"https://github.com/{repository}" if repository else None,
    "branch": branch,
    "head": head,
    "upstream": upstream,
    "push_branch": push_branch,
    "ahead": ahead,
    "behind": behind,
    "diverged": ahead > 0 and behind > 0,
    "commits": commits,
    "dirty": bool(status.get("changes")),
  }, tracking_ref


def fetch_project(root: Path) -> dict:
  """Refresh remote refs without changing the working project."""
  context = _owned_context(root)
  status = project_remote_status(root)
  if not status["connected"]:
    raise GitProjectError("Connect a GitHub repository before fetching.")
  _fetch_origin(context)
  return project_remote_status(root)


def pull_project(
  root: Path, expected_head: str | None = None, *,
  before_replacing: Callable[[list[str]], None] = lambda _paths: None,
) -> dict:
  """Fast-forward a clean project; never merge, rebase, or discard work.
  ``before_replacing`` is told every path the pull adds, changes or removes,
  before it does."""
  context = _owned_context(root)
  status = project_remote_status(root)
  if status["dirty"]:
    raise GitProjectError("Commit or discard local changes before pulling.")
  if expected_head is not None and status["head"] != expected_head:
    raise GitProjectError("The project changed since this view was loaded. Refresh and try again.")
  if not status["connected"]:
    raise GitProjectError("Connect a GitHub repository before pulling.")
  _fetch_origin(context)
  status, tracking_ref = _remote_status(root)
  if status["diverged"]:
    raise GitProjectError("Local and GitHub history diverged. Review them outside the fast-forward flow.")
  if not status["behind"]:
    return status
  if not tracking_ref:
    raise GitProjectError("Choose an upstream branch before pulling.")
  before_replacing(_changed_paths(context, tracking_ref))
  _run_git_write(context.repo, "merge", "--ff-only", tracking_ref, timeout=60)
  return project_remote_status(root)


def _changed_paths(context: _GitContext, revision: str) -> list[str]:
  """Every path that differs between the last commit and ``revision``."""
  code, output, truncated = _run_git(
    context.repo, "diff-tree", "-r", "-z", "--name-only", "--no-renames", "HEAD", revision, "--",
    limit=_CHANGED_PATHS_MAX,
  )
  if code != 0 or truncated:
    raise GitProjectError("Git could not list what this pull would change.")
  return [path.decode("utf-8", "surrogateescape") for path in output.split(b"\0") if path]


def push_project(
  root: Path,
  expected_head: str | None = None,
  expected_push_branch: str | None = None,
  expected_repository: str | None = None,
) -> dict:
  """Publish the reviewed commit to the reviewed origin branch.

  ``expected_repository`` and ``expected_push_branch`` are the destination
  the owner confirmed. Push never force-pushes, and it pushes the verified
  commit rather than the moving branch name, so a commit made after the check
  cannot ride along.
  """
  context = _owned_context(root)
  status = project_remote_status(root)
  if status["dirty"]:
    raise GitProjectError("Commit local changes before pushing.")
  if expected_head is not None and status["head"] != expected_head:
    raise GitProjectError("The project changed since this view was loaded. Refresh and try again.")
  if not status["connected"]:
    raise GitProjectError("Connect a GitHub repository before pushing.")
  branch = status["branch"]
  if not branch:
    raise GitProjectError("Switch to a named branch before pushing.")
  destination = status["push_branch"]
  if not destination:
    raise GitProjectError("Track a branch on the connected GitHub remote before pushing.")
  if expected_push_branch is not None and expected_push_branch != destination:
    raise GitProjectError("The project changed since this view was loaded. Refresh and try again.")
  if expected_repository is not None and expected_repository != status["repository"]:
    raise GitProjectError("The project changed since this view was loaded. Refresh and try again.")
  code, output, _truncated = _run_git(
    context.repo, "rev-parse", "--verify", "--quiet", "HEAD^{commit}", limit=128,
  )
  commit = output.decode("ascii", "replace").strip() if code == 0 else ""
  if not commit or not status["head"] or not commit.startswith(status["head"]):
    raise GitProjectError("The project changed since this view was loaded. Refresh and try again.")
  _fetch_origin(context)
  refreshed = project_remote_status(root)
  reviewed = (status["repository"], branch, status["head"], destination)
  if (refreshed["repository"], refreshed["branch"], refreshed["head"], refreshed["push_branch"]) != reviewed:
    raise GitProjectError("The project changed since this view was loaded. Refresh and try again.")
  if refreshed["behind"]:
    raise GitProjectError("GitHub has newer commits. Pull and review them before pushing.")
  _push_origin(context, commit, destination)
  # A commit refspec cannot carry --set-upstream; record the same destination
  # so the next status compares with the branch that was just updated.
  _run_git_write(context.repo, "config", f"branch.{branch}.remote", "origin")
  _run_git_write(context.repo, "config", f"branch.{branch}.merge", f"refs/heads/{destination}")
  return project_remote_status(root)


def _fetch_origin(context: "_GitContext") -> None:
  """``git fetch --prune origin``; in a shared project, through a scratch
  repository the server creates (see the module docstring)."""
  if not _confined():
    _run_git_write(context.repo, "fetch", "--prune", "origin", timeout=60)
    return
  with _github_scratch(context) as (scratch, url, run):
    tracking = "refs/remotes/origin/"
    # A clone's origin/HEAD names another branch. Pruning it would delete that one.
    before = {ref: sha for ref, sha in _room_refs(context.repo).items()
              if ref.startswith(tracking) and ref != f"{tracking}HEAD"}
    run(["update-ref", "--stdin"], network=False,
        input_text="".join(f"create {ref} {sha}\n" for ref, sha in before.items()))
    run(["fetch", "--prune", "--no-tags", url, f"+refs/heads/*:{tracking}*"], network=True)
    after = {
      ref: sha for ref, sha in (
        line.split(" ", 1)[::-1] for line in run(
          ["for-each-ref", "--format=%(objectname) %(refname)", tracking], network=False,
        ).splitlines() if line
      )
    }
    fetched = [ref for ref, sha in after.items() if before.get(ref) != sha]
    if fetched:
      # Local and credential-free, inside the room: the project copies them.
      _run_git_write(
        context.repo, "fetch", "--quiet", "--no-tags", "--force", "--no-write-fetch-head",
        "--no-recurse-submodules", str(scratch), *(f"+{ref}:{ref}" for ref in fetched),
        timeout=60, reads=(scratch,),
      )
    for ref in sorted(set(before) - set(after)):
      _run_git_write(context.repo, "update-ref", "-d", ref)
    if fetched:
      _tidy(context.repo)


def _push_origin(context: "_GitContext", commit: str, destination: str) -> None:
  """Push ``commit`` to ``destination`` on origin; in a shared project from
  a scratch repository the server creates, then record the pushed ref."""
  if not _confined():
    _run_git_write(context.repo, "push", "origin", f"{commit}:refs/heads/{destination}", timeout=60)
    return
  with _github_scratch(context) as (_scratch, url, run):
    run(["push", url, f"{commit}:refs/heads/{destination}"], network=True)
  _run_git_write(context.repo, "update-ref", f"refs/remotes/origin/{destination}", commit)


def _room_refs(repo: Path) -> dict[str, str]:
  code, output, _truncated = _run_git(repo, "for-each-ref", "--format=%(objectname) %(refname)")
  if code != 0:
    raise GitProjectError("Git could not list this project's branches.")
  lines = output.decode("utf-8", "replace").splitlines()
  return {ref: sha for sha, _, ref in (line.partition(" ") for line in lines if line)}


def _shallow_commits(path: Path) -> list[str]:
  """Where a shallow history starts. A room may have written the file, so it
  is never followed as a link and only commit ids are taken from it."""
  try:
    with open(path, "rb", opener=lambda name, flags: os.open(name, flags | os.O_NOFOLLOW | os.O_NONBLOCK)) as source:
      # A pipe nothing was written to yet reads as None.
      text = (source.read(1024 * 1024) or b"").decode("ascii", "replace")
  except OSError:
    return []
  return re.findall(r"^[0-9a-f]{40}$", text, re.MULTILINE)


@contextlib.contextmanager
def _github_scratch(context: "_GitContext"):
  """A scratch repository the server creates, reading the project's objects
  through an alternates file, with the address of the repository the owner
  connected and a runner for Git in it. No process that can reach GitHub
  reads the project's settings, hooks or attributes, and the room's origin
  never chooses where the owner's GitHub sign-in goes."""
  from app.server_git import _git_env, _run_cmd, _server_scratch
  repository = _connected_repository(context)
  if repository is None:
    raise GitProjectError(
      "Connect this project's GitHub repository again to confirm where it syncs."
    )
  code, output, _truncated = _run_git(
    context.repo, "rev-parse", "--path-format=absolute", "--git-path", "objects", limit=4096,
  )
  objects = output.decode("utf-8", "replace").strip()
  if code != 0 or not objects:
    raise GitProjectError("Git could not read this project's history.")
  with _server_scratch() as scratch:
    (scratch / "objects" / "info").mkdir(parents=True, exist_ok=True)
    (scratch / "objects" / "info" / "alternates").write_text(objects + "\n")
    # Without it Git looks for the parents a shallow import never fetched.
    if shallow := _shallow_commits(Path(objects).parent / "shallow"):
      (scratch / "shallow").write_text("".join(f"{sha}\n" for sha in shallow))

    def run(args: list[str], *, network: bool, input_text: str | None = None) -> str:
      proc = _run_cmd(
        ["git", "-C", str(scratch), *args], cwd=scratch, check=False, timeout=60,
        env=_git_env(scratch, network=network), input_text=input_text,
      )
      if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip().splitlines()
        raise GitProjectError(_safe_git_error(detail[-1] if detail else "GitHub did not accept that."))
      return proc.stdout

    yield scratch, f"https://github.com/{repository}.git", run


@dataclass(frozen=True)
class _GitContext:
  repo: Path
  root: Path
  scope: str


def _run_git(
  cwd: Path, *args: str, limit: int = _STATUS_OUTPUT_MAX,
) -> tuple[int, bytes, bool]:
  """Run one fetch-free Git read with bounded output and wall time."""
  env = {
    **os.environ,
    "GIT_OPTIONAL_LOCKS": "0",
    "GIT_TERMINAL_PROMPT": "0",
    "LC_ALL": "C",
  }
  try:
    process = subprocess.Popen(
      _git(cwd, *args),
      stdin=subprocess.DEVNULL,
      stdout=subprocess.PIPE,
      stderr=subprocess.DEVNULL,
      env=env,
    )
  except OSError:
    return 127, b"", False
  assert process.stdout is not None
  selector = selectors.DefaultSelector()
  selector.register(process.stdout, selectors.EVENT_READ)
  deadline = time.monotonic() + _GIT_TIMEOUT_SECONDS
  output = bytearray()
  truncated = False
  timed_out = False
  try:
    os.set_blocking(process.stdout.fileno(), False)
    while True:
      remaining = deadline - time.monotonic()
      if remaining <= 0:
        timed_out = True
        truncated = True
        process.kill()
        break
      events = selector.select(timeout=min(remaining, 0.1))
      if not events:
        if process.poll() is not None:
          break
        continue
      try:
        chunk = os.read(
          process.stdout.fileno(), min(64 * 1024, limit + 1 - len(output)),
        )
      except BlockingIOError:
        continue
      if not chunk:
        break
      output.extend(chunk)
      if len(output) > limit:
        del output[limit:]
        truncated = True
        process.terminate()
        break
    try:
      returncode = process.wait(timeout=max(0.1, deadline - time.monotonic()))
    except subprocess.TimeoutExpired:
      process.kill()
      process.wait()
      returncode = 124
      truncated = True
    # Hitting our output ceiling is an honest partial projection, not a Git
    # failure. Callers surface `truncated` and parse only complete records.
    if truncated and not timed_out:
      returncode = 0
    return returncode, bytes(output), truncated
  finally:
    selector.close()
    process.stdout.close()


def _discover(root: Path) -> _GitContext | None:
  root = root.resolve()
  code, output, _truncated = _run_git(
    root, "rev-parse", "--show-toplevel", limit=4096,
  )
  if code != 0:
    return None
  try:
    repo = Path(output.decode("utf-8").strip()).resolve()
    relative = root.relative_to(repo)
  except (UnicodeDecodeError, ValueError):
    return None
  return _GitContext(
    repo=repo,
    root=root,
    scope=relative.as_posix() if relative.parts else ".",
  )


def _context_path(context: _GitContext, path: Path) -> str:
  relative = path.resolve().relative_to(context.root).as_posix()
  return relative if context.scope == "." else f"{context.scope}/{relative}"


def _project_relative(
  context: _GitContext,
  repo_path: str,
  *,
  visibility: SourceVisibility,
) -> str | None:
  value = PurePosixPath(repo_path)
  if context.scope == ".":
    relative = value
  else:
    try:
      relative = value.relative_to(PurePosixPath(context.scope))
    except ValueError:
      return None
  path = relative.as_posix()
  if not path or path == "." or visibility.hides(relative):
    return None
  return path


def _hidden_pathspecs(context: _GitContext, visibility: SourceVisibility) -> tuple[str, ...]:
  """Exclude hidden output from a Git read, so it never spends the read budget.

  Mirrors ``SourceVisibility.hides`` for paths under ``context.scope``.
  """
  prefix = "" if context.scope == "." else f"{context.scope}/"
  glob_prefix = re.sub(r"([*?\[\\])", r"\\\1", prefix)
  specs = [f":(exclude,literal){prefix}{name}" for name in sorted(visibility.hidden_root_dirs)]
  for name in sorted(visibility.hidden_dirs):
    name = re.sub(r"([*?\[\\])", r"\\\1", name)
    specs += [f":(exclude,glob){glob_prefix}**/{name}", f":(exclude,glob){glob_prefix}**/{name}/**"]
  return tuple(specs)


def _unseen(context: _GitContext, seen: frozenset[tuple[str, str]] | None) -> Callable[[str, str], bool]:
  """Whether a changed file (its project path and status) tells of something
  the reader never saw: the last commit's version of it, or a new file that
  went away before it was committed. ``seen``: every file they may have seen,
  as its project path and Git's id for its content; None for a reader who may
  see all of it."""
  if seen is None:
    return lambda _path, _status: False
  held: dict[str, str] = {}
  code, output, truncated = _run_git(
    context.repo, "ls-tree", "-r", "-z", "--full-tree", "HEAD", limit=_TREE_OUTPUT_MAX)
  if code == 0:
    for record in output.split(b"\0")[:-1]:
      about, path = record.split(b"\t", 1)
      held[path.decode("utf-8", "replace")] = about.split()[2].decode("ascii")
  prefix = "" if context.scope == "." else f"{context.scope}/"

  def unseen(path: str, status: str) -> bool:
    if status in {"untracked", "added"}:
      return not os.path.lexists(context.root / path)
    # What the read did not reach is not known to be theirs to see.
    return (path, held.get(prefix + path)) not in seen
  return unseen


def _status_name(code: str) -> str:
  if "U" in code or code in {"AA", "DD"}:
    return "conflict"
  if code == "??":
    return "untracked"
  if "A" in code:
    return "added"
  if "D" in code:
    return "deleted"
  return "modified"


def _branch_and_head(context: _GitContext) -> tuple[str | None, str | None]:
  # --short can return "heads/main" for the branch "main" when a tag
  # shares its name. Branch configuration uses the literal local name.
  code, output, truncated = _run_git(
    context.repo, "symbolic-ref", "--quiet", "HEAD", limit=4096,
  )
  ref = output.decode("utf-8", "replace").rstrip("\n")
  branch = None
  if code == 0 and not truncated and ref.startswith("refs/heads/"):
    branch = ref.removeprefix("refs/heads/")
  code, output, _truncated = _run_git(
    context.repo, "rev-parse", "--short=8", "HEAD", limit=512,
  )
  head = output.decode("ascii", "replace").strip() if code == 0 else None
  return branch, head


def project_status(
  root: Path,
  *,
  visibility: SourceVisibility = PROJECT_VISIBILITY,
  seen: frozenset[tuple[str, str]] | None = None,
) -> dict:
  """Return repository identity and working changes confined to ``root``.
  ``seen`` leaves out files whose last commit its reader may not see
  (``_unseen``)."""
  context = _discover(root)
  if context is None:
    return {
      "available": False,
      "branch": None,
      "head": None,
      "repository_scope": None,
      "changes": [],
      "counts": {},
      "truncated": False,
    }
  code, output, truncated = _run_git(
    context.repo,
    "status", "--porcelain=v1", "-z", "--untracked-files=all",
    "--no-renames", "--", context.scope, *_hidden_pathspecs(context, visibility),
  )
  if code != 0:
    return {
      "available": False,
      "branch": None,
      "head": None,
      "repository_scope": None,
      "changes": [],
      "counts": {},
      "truncated": truncated,
    }
  # Tracked totals come from numstat, but new files require a status entry.
  incomplete_untracked = truncated
  changes = []
  counts: dict[str, int] = {}
  unseen = _unseen(context, seen)
  records = output.split(b"\0")
  if truncated and output and not output.endswith(b"\0"):
    records = records[:-1]
  for raw in records:
    if len(raw) < 4:
      continue
    record = raw.decode("utf-8", "replace")
    code_value = record[:2]
    path = _project_relative(context, record[3:], visibility=visibility)
    if path is None:
      continue
    status = _status_name(code_value)
    if unseen(path, status):
      continue
    counts[status] = counts.get(status, 0) + 1
    if len(changes) < _CHANGE_LIMIT:
      changes.append({
        "path": path,
        "status": status,
        "staged": code_value[0] not in (" ", "?"),
      })
    else:
      truncated = True
      if status == "untracked":
        incomplete_untracked = True
  changes.sort(key=lambda row: row["path"].lower())
  branch, head = _branch_and_head(context)
  line_stats = _status_line_stats(context, changes, visibility=visibility, listed_only=seen is not None)
  if incomplete_untracked:
    line_stats["truncated"] = True
  return {
    "line_stats": line_stats,
    "available": True,
    "branch": branch,
    "head": head,
    "repository_scope": "project" if context.repo == context.root else "shared",
    "changes": changes,
    "counts": counts,
    "truncated": truncated,
  }


def _decode_utf8_prefix(content: bytes, limit: int) -> str | None:
  """Decode at most ``limit`` bytes of UTF-8, or return None when it is not text.

  The limit may end inside a character. That character is left out only when the
  bytes after the limit complete it validly; any other bad sequence means binary.
  """
  head = content[:limit]
  try:
    return head.decode("utf-8")
  except UnicodeDecodeError as error:
    start = error.start
  if len(content) <= limit:
    return None
  lead = content[start]
  size = 2 if lead < 0xE0 else 3 if lead < 0xF0 else 4
  if start + size <= limit:
    return None
  try:
    content[start:start + size].decode("utf-8")
  except UnicodeDecodeError:
    return None
  return head[:start].decode("utf-8")


def _untracked_diff(
  target: Path, status: str, *, limit: int | None = None,
) -> dict:
  if limit is None:
    limit = _DIFF_OUTPUT_MAX
  read_failed = False
  try:
    if target.is_symlink():
      content = os.fsencode(os.readlink(target))
    else:
      with target.open("rb") as stream:
        # Three bytes past the limit are enough to validate a character that crosses it.
        content = stream.read(limit + 3)
  except OSError:
    content = b""
    read_failed = True
  truncated = read_failed or len(content) > limit
  text = _decode_utf8_prefix(content, limit)
  content = content[:limit]
  if text is None or b"\0" in content:
    return {
      "status": status,
      "additions": 0,
      "deletions": 0,
      "changed_lines": [],
      "binary": True,
      "patch": "",
      "truncated": truncated,
    }
  # Git counts LF-delimited lines. Other separators are file content.
  lines = text.removesuffix("\n").split("\n") if text else []
  count = len(lines)
  return {
    "status": status,
    "patch_lines": lines,
    "additions": count,
    "deletions": 0,
    "changed_lines": list(range(1, min(count, _LINE_LIMIT) + 1)),
    "binary": False,
    "truncated": truncated or count > _LINE_LIMIT,
  }


def project_file_diff(
  root: Path,
  target: Path,
  *,
  visibility: SourceVisibility = PROJECT_VISIBILITY,
  seen: frozenset[tuple[str, str]] | None = None,
) -> dict:
  """Return compact line annotations for one confined Project file.
  ``seen``: see ``project_status``."""
  context = _discover(root)
  if context is None:
    return {
      "available": False,
      "status": "clean",
      "additions": 0,
      "deletions": 0,
      "changed_lines": [],
      "binary": False,
      "truncated": False,
    }
  repo_path = _context_path(context, target)
  relative = _project_relative(context, repo_path, visibility=visibility)
  pathspec = f":(literal){repo_path}"
  status = None
  status_truncated = False
  if relative is not None:
    code, output, status_truncated = _run_git(
      context.repo, "status", "--porcelain=v1", "-z", "--untracked-files=all",
      "--no-renames", "--", pathspec,
    )
    if code == 0:
      for record in output.split(b"\0")[:-1]:
        if record[3:] == os.fsencode(repo_path):
          status = _status_name(record[:2].decode("ascii"))
          if _unseen(context, seen)(relative, status):
            status = None
          break
    else:
      status_truncated = True
  if status is None:
    return {
      "available": True,
      "status": "clean",
      "additions": 0,
      "deletions": 0,
      "changed_lines": [],
      "binary": False,
      "truncated": status_truncated,
    }
  if status == "untracked":
    diff = _untracked_diff(target, status)
    lines = diff.pop("patch_lines", [])
    old_name, new_name = json.dumps("a/" + relative), json.dumps("b/" + relative)
    diff["patch"] = (f"diff --git {old_name} {new_name}\nnew file mode 100644\n--- /dev/null\n+++ {new_name}\n@@ -0,0 +1,{len(lines)} @@\n"
                     + "".join("+" + line + "\n" for line in lines)) if lines else ""
    return {"available": True, **diff}

  code, output, truncated = _run_git(
    context.repo,
    "diff", "--no-ext-diff", "--no-color", "--unified=3", "HEAD",
    "--", pathspec,
    limit=_DIFF_OUTPUT_MAX,
  )
  if code != 0:
    return {
      "available": True,
      "status": status,
      "additions": 0,
      "deletions": 0,
      "changed_lines": [],
      "binary": False,
      "truncated": True,
    }
  text = output.decode("utf-8", "replace")
  binary = re.search(r"^(?:Binary files .* differ|GIT binary patch)$", text, re.MULTILINE) is not None
  additions = deletions = 0
  changed_lines: list[int] = []
  number = None
  for line in text.split("\n"):
    match = _HUNK_RE.match(line)
    if match:
      number = int(match.group("new_start"))
    elif number is not None and line.startswith("+"):
      additions += 1
      if len(changed_lines) < _LINE_LIMIT:
        changed_lines.append(number)
      else:
        truncated = True
      number += 1
    elif number is not None and line.startswith("-"):
      deletions += 1
    elif number is not None and line.startswith(" "):
      number += 1
  return {
    "available": True,
    "status": status,
    "patch": text,
    "additions": additions,
    "deletions": deletions,
    "changed_lines": sorted(set(changed_lines)),
    "binary": binary,
    "truncated": truncated,
  }


def applied_source_status(
  root: Path,
  accepted_commit: str | None,
  status: dict,
  *,
  visibility: SourceVisibility = PROJECT_VISIBILITY,
) -> dict:
  """Compare saved source with the accepted build, not merely with local HEAD.

  A local commit is not a deployment. Unknown baselines and bounded read failures
  must remain unknown, never report a clean working tree as a current build.
  """
  unknown = {"state": "unknown"}
  if not status.get("available") or status.get("truncated"):
    return unknown
  if not isinstance(accepted_commit, str) or not re.fullmatch(r"[0-9a-f]{40}", accepted_commit):
    return unknown
  context = _discover(root)
  if context is None or context.repo != context.root:
    return unknown
  # A yes/no answer over visible source only: listing paths could exceed the
  # read budget. Without renames, a move out of visible source is a deletion.
  code, _output, truncated = _run_git(
    root, "diff", "--quiet", "--no-renames", "--no-ext-diff", accepted_commit,
    "--", ".", *_hidden_pathspecs(context, visibility), limit=4096,
  )
  if code not in (0, 1) or truncated:
    return unknown
  changed = code == 1
  # Git diff omits new, untracked source files. The existing bounded status read
  # already includes them and applies the Project's source visibility boundary.
  added = any(row["status"] == "untracked" for row in status.get("changes", []))
  return {"state": "pending" if changed or added else "current"}


def _status_line_stats(context, changes, *, visibility: SourceVisibility, listed_only: bool = False) -> dict:
  """One bounded numstat read plus a shared read budget for untracked text."""
  code, output, truncated = _run_git(
    context.repo, "diff", "--numstat", "-z", "--no-renames", "--no-ext-diff", "HEAD", "--", context.scope,
  )
  by_path = {}
  # Only NUL-terminated paths are complete; a prefix can name another file.
  for record in output.split(b"\0")[:-1]:
    fields = record.split(b"\t", 2)
    if len(fields) != 3:
      continue
    path = _project_relative(context, fields[2].decode("utf-8", "replace"), visibility=visibility)
    if path is None:
      continue
    binary = fields[0] == b"-"
    if not binary and not (fields[0].isdigit() and fields[1].isdigit()):
      truncated = True
      continue
    by_path[path] = {"additions": 0 if binary else int(fields[0]), "deletions": 0 if binary else int(fields[1]), "binary": binary}
  if listed_only:
    by_path = {row["path"]: by_path[row["path"]] for row in changes if row["path"] in by_path}
  budget = _DIFF_OUTPUT_MAX
  for row in changes:
    if row["status"] == "untracked":
      target = context.root / row["path"]
      if budget <= 0 or not target.resolve().is_relative_to(context.root):
        truncated = True
        continue
      diff = _untracked_diff(target, "untracked", limit=budget)
      try:
        budget -= min(target.lstat().st_size, budget)
      except OSError:
        truncated = True
      truncated = truncated or diff["truncated"]
      by_path[row["path"]] = {key: diff[key] for key in ("additions", "deletions", "binary")}
    if row["path"] in by_path:
      row.update(by_path[row["path"]])
  return {"available": code == 0, "additions": sum(row["additions"] for row in by_path.values()),
          "deletions": sum(row["deletions"] for row in by_path.values()), "truncated": truncated}
