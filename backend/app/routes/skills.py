"""Owner-facing skills surface: list, install-from-online, uninstall.

Skills are the agent's how-to knowledge under `/data/shared/skills/` — seeded
create-if-absent, agent-editable like memory. This router adds the missing two
verbs so the owner (or the Skills mini-app, holding `manage_skills`) can pull a
skill from the public ecosystem — Anthropic Agent Skills, the Hermes catalogs,
agentskills.io, awesome-lists — and remove one it installed.

  GET    /api/skills             list every installed skill + provenance + usage
  POST   /api/skills/install     fetch a SKILL.md (dir or single file) from GitHub
  DELETE /api/skills/{name}      remove an install-provenance skill (git-snapshot)

Design choices that match the codebase philosophy:
  - Fetching reuses `install._http_get` + `net_utils.validate_url_safe`, so the
    SSRF blocklist, redirect pinning, and byte caps are the exact same ones the
    app installer trusts. No second network path to audit.
  - Installed skills land in the DIRECTORY shape (`<name>/SKILL.md` + resources)
    — the external convention — recorded in an installer-owned
    `.installed-skills.json` sidecar, the same ownership pattern as
    `.app-skills.json`. A basename already taken by a seed / agent / app skill
    is a 409, never a silent overwrite: prevention lives in the flow, and the
    agent/owner renames or removes deliberately.
  - Uninstall only ever touches install-provenance skills; a seed or agent skill
    keeps its own lifecycle. The bytes are git-snapshotted into the `/data` repo
    before removal, so nothing the agent authored is lost.
  - There is no code validator on WHAT a skill instructs — a skill is prose the
    trusted agent chooses to read. The trust ritual (read it, summarize it,
    confirm) lives in the `finding-skills.md` seed skill, not here.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import pwd
import re
import shutil
import stat
import subprocess
import tempfile
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import quote

import httpx
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy.orm import Session

from app import (
  activity, app_skills, catalog_index, data_git, install, models, skills,
)
from app.config import get_settings
from app.database import get_db
from app.deps import (
  get_owner_or_app_with_manage_skills,
  get_principal,
  reject_cross_site,
  require_nondelegated_owner_or_app_control,
)
from app import fs_locks
from app.manifest_contract import SKILL_MAX_BYTES
from app.net_utils import pinned_client
from app.settled import run_settled
from app.storage_io import atomic_write

router = APIRouter(prefix="/api/skills", tags=["skills"])

log = logging.getLogger(__name__)

# A skill name is also a directory name under shared/skills/, so it obeys the
# same shape as an app slug: lowercase, no traversal, no leading punctuation.
_SKILL_NAME_OK = re.compile(r"^[a-z0-9][a-z0-9._-]*$")

# Resource files a directory skill may carry alongside SKILL.md (including in
# subdirectories — scripts/, references/, assets/ are common in the ecosystem).
# Bounded so an install can't smuggle a data payload through the skills tree —
# a skill is instruction prose plus a few references, not an app. Recovery
# reads these exact shared limits too.
_RESOURCE_COUNT_MAX = skills.RESOURCE_COUNT_MAX
_RESOURCE_TOTAL_MAX = skills.RESOURCE_TOTAL_MAX
_RESOURCE_MAX_DEPTH = skills.RESOURCE_MAX_DEPTH
# Only text/reference file types are stored; a package carrying anything else
# is rejected outright rather than materialized into the skills tree minus the
# files it declared.
_RESOURCE_SUFFIXES = skills.RESOURCE_SUFFIXES
# Resources are fetched in parallel under this cap so a large package installs
# in bounded wall-clock time without opening one connection per file.
_RESOURCE_FETCH_CONCURRENCY = 8

_GITHUB_API = "https://api.github.com"
_USAGE_WINDOW_DAYS = 30

_GIT_SHA = re.compile(r"[0-9a-f]{40}")
_GIT_REF_OK = re.compile(r"[A-Za-z0-9._/-]{1,100}")
_REPO_OK = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")


@dataclass(frozen=True)
class _GitHubSourceLocator:
  repo: str
  path: str
  ref: str | None


def _canonical_github_locator(
  repo: object,
  path: object,
  ref: object,
) -> _GitHubSourceLocator | None:
  """Return the one persisted and API-facing GitHub source shape.

  Older installs accepted leading, trailing, and repeated URL slashes because
  fetching treated them as separators. Collapse those empty segments so an
  already-valid source can cross the stricter update boundary. Dot segments,
  controls, and backslashes remain invalid rather than being reinterpreted.
  """
  if (
    not isinstance(repo, str)
    or _REPO_OK.fullmatch(repo) is None
    or not isinstance(path, str)
    or "\\" in path
    or any(ord(ch) < 32 for ch in path)
  ):
    return None
  if ref is not None and (
    not isinstance(ref, str)
    or _GIT_REF_OK.fullmatch(ref) is None
    or ".." in ref
    or ref.startswith("/")
    or ref.endswith("/")
  ):
    return None
  parts = [part for part in path.split("/") if part]
  canonical_path = "/".join(parts)
  if (
    not parts
    or any(part in (".", "..") for part in parts)
    or len(canonical_path) > 1000
  ):
    return None
  return _GitHubSourceLocator(repo=repo, path=canonical_path, ref=ref)


class SkillInstall(BaseModel):
  """Body for POST /api/skills/install.

  Two source shapes, mirroring how the app installer accepts either a repo or a
  raw URL:
    - `repo` + `path` (+ optional `ref`, default `main`): a GitHub path to a
      skill directory (containing SKILL.md) or a single markdown file.
    - `url`: a direct raw URL to a single SKILL.md / `<name>.md`.
  `name` optionally overrides the derived skill name (must match the skill-name
  charset).
  """

  repo: str | None = None
  path: str | None = None
  ref: str = "main"
  url: str | None = None
  name: str | None = None
  # Optional optimistic pin supplied by a catalog preview. ``ref`` remains the
  # mutable tracking ref (usually main); the install proceeds only when it
  # still resolves to these exact reviewed bytes.
  expected_commit: str | None = None


class GitHubSkillUpdateSource(BaseModel):
  """One reviewed GitHub snapshot and the mutable ref it was reviewed from."""

  model_config = ConfigDict(extra="forbid")

  kind: Literal["github"]
  repo: str = Field(pattern=r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
  path: str = Field(min_length=1, max_length=1000)
  ref: str = Field(min_length=1, max_length=100, pattern=r"^[A-Za-z0-9._/-]+$")
  commit: str = Field(pattern=r"^[0-9a-f]{40}$")

  @model_validator(mode="after")
  def validate_locator(self) -> "GitHubSkillUpdateSource":
    locator = _canonical_github_locator(self.repo, self.path, self.ref)
    if locator != _GitHubSourceLocator(self.repo, self.path, self.ref):
      raise ValueError(
        "repo, path, and ref must form a normalized GitHub source locator",
      )
    return self


class UrlSkillUpdateSource(BaseModel):
  """One reviewed raw SKILL.md, pinned by its exact content digest."""

  model_config = ConfigDict(extra="forbid")

  kind: Literal["url"]
  url: str = Field(min_length=1, max_length=4000)
  sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


SkillUpdateSource = Annotated[
  GitHubSkillUpdateSource | UrlSkillUpdateSource,
  Field(discriminator="kind"),
]


class SkillUpdate(BaseModel):
  """Replace one existing directory skill from a reviewed source snapshot.

  ``expected_tree_digest`` is the caller's compare-and-swap token from
  GET /api/skills. The discriminated ``source`` binds GitHub updates to the
  reviewed repo/path/ref/commit or raw updates to the reviewed content hash.
  ``adopt`` is required when the existing skill is owner/agent managed rather
  than already installer managed.
  """

  model_config = ConfigDict(extra="forbid")

  expected_tree_digest: str = Field(
    pattern=r"^sha256-tree-v1:[0-9a-f]{64}$",
  )
  source: SkillUpdateSource
  adopt: bool = False


def _skills_dir() -> Path:
  return Path(get_settings().data_dir) / "shared" / "skills"


def _file_mode(rel: str, executable_files: set[str]) -> int:
  """Base mode for a materialized skill file: launchers are executable."""
  return 0o755 if rel in executable_files else 0o644


def _chown_mobius(path: Path, executable_files: set[str] | None = None) -> None:
  """Best-effort: make an installed skill agent-editable (mirrors init_skills)."""
  try:
    m = pwd.getpwnam("mobius")
  except KeyError:
    return
  executable_files = executable_files or set()
  for p in [path, *(path.rglob("*") if path.is_dir() else [])]:
    try:
      os.chown(p, m.pw_uid, m.pw_gid)
      rel = p.relative_to(path).as_posix() if p != path else ""
      os.chmod(
        p,
        0o775 if p.is_dir() or rel in executable_files else 0o664,
      )
    except OSError:
      pass


def _load_installed_sidecar(skills_dir: Path) -> dict:
  """Strict shared sidecar read for mutating route paths."""
  return skills.load_installed_sidecar(skills_dir)


_CorruptSidecar = skills.CorruptInstalledSkillsSidecar


def _read_installed_sidecar(skills_dir: Path) -> dict:
  """Best-effort read for display paths: corruption degrades to {} here.

  Mutations must use `_load_installed_sidecar` instead so they fail closed
  rather than clobbering a recoverable sidecar.
  """
  try:
    return _load_installed_sidecar(skills_dir)
  except _CorruptSidecar:
    return {}


def _write_installed_sidecar(skills_dir: Path, records: dict) -> None:
  atomic_write(
    skills_dir / skills.INSTALLED_SKILLS_SIDECAR,
    json.dumps(records, indent=2, sort_keys=True) + "\n",
  )


def _entry_kind(path: Path) -> str:
  """lstat-based dirent type: 'absent' | 'dir' | 'file' | 'symlink' | 'other'.

  Never follows symlinks — for install/uninstall decisions a link is a link,
  wherever it points, so it can neither hide a collision nor redirect a write
  or delete outside the skills tree.
  """
  try:
    st = os.lstat(path)
  except OSError:
    return "absent"
  if stat.S_ISLNK(st.st_mode):
    return "symlink"
  if stat.S_ISDIR(st.st_mode):
    return "dir"
  if stat.S_ISREG(st.st_mode):
    return "file"
  return "other"


def _provenance_of(skills_dir: Path, base_name: str) -> str:
  """Provenance label for an existing basename (for a collision message)."""
  for skill in skills.enumerate_skills(skills_dir):
    disk_name = (
      skill.read_path.parent.name if skill.is_dir else skill.read_path.stem
    )
    if disk_name == base_name:
      return skill.provenance
  return "unknown"


def _derive_name(explicit: str | None, source_segments: list[str]) -> str:
  """Skill name from an explicit override, else the source path.

  For `.../<name>/SKILL.md` the name is `<name>`; for `.../<name>.md` it is the
  stem. Validated against the skill-name charset either way.
  """
  if explicit:
    candidate = explicit.strip().lower()
  else:
    segs = [s for s in source_segments if s]
    tail = segs[-1] if segs else ""
    if tail.upper() == "SKILL.MD" and len(segs) >= 2:
      candidate = segs[-2].lower()
    elif tail.lower().endswith(".md"):
      candidate = tail[:-3].lower()
    else:
      candidate = tail.lower()
  if _SKILL_NAME_OK.fullmatch(candidate) is None:
    raise HTTPException(
      400,
      f"Could not derive a valid skill name from {candidate!r}; pass an "
      "explicit `name` matching ^[a-z0-9][a-z0-9._-]*$.",
    )
  return candidate


async def _resolve_commit(client: httpx.AsyncClient, repo: str, ref: str) -> str:
  """Resolve a mutable ref to the immutable commit OID it points at right now.

  Contents, tree, and every raw-file fetch afterwards name this OID, so an
  install is one consistent snapshot even if the branch moves while requests
  are in flight — and the OID lands in provenance so the exact installed
  revision stays known. A 40-hex ref is already an OID and passes through.
  """
  if _GIT_SHA.fullmatch(ref):
    return ref
  if _GIT_REF_OK.fullmatch(ref) is None or ".." in ref:
    raise HTTPException(400, f"Invalid git ref {ref!r}.")
  url = f"{_GITHUB_API}/repos/{repo}/commits/{quote(ref, safe='')}"
  raw = await install._http_get(client, url, max_bytes=1 * 1024 * 1024)
  try:
    sha = json.loads(raw).get("sha")
  except (ValueError, AttributeError):
    sha = None
  if not isinstance(sha, str) or _GIT_SHA.fullmatch(sha) is None:
    raise HTTPException(
      502, f"Could not resolve ref {ref!r} to a commit in {repo}.",
    )
  return sha


async def _github_contents(
  client: httpx.AsyncClient, repo: str, path: str, ref: str,
) -> list | dict:
  """GitHub contents API for a repo path. Returns a list (dir) or dict (file)."""
  if not _REPO_OK.fullmatch(repo):
    raise HTTPException(400, f"`repo` must be `owner/name`, got {repo!r}.")
  clean = path.strip("/")
  if ".." in clean.split("/"):
    raise HTTPException(400, "`path` must not contain traversal segments.")
  url = f"{_GITHUB_API}/repos/{repo}/contents/{clean}?ref={ref}"
  raw = await install._http_get(client, url, max_bytes=1 * 1024 * 1024)
  try:
    return json.loads(raw)
  except ValueError as exc:
    raise HTTPException(502, f"GitHub contents API returned non-JSON: {exc}")


async def _github_tree(
  client: httpx.AsyncClient, repo: str, path: str, ref: str,
) -> list[dict]:
  """Recursive git-trees listing of ONE subtree (`<ref>:<path>`), one request.

  `<ref>:<path>` is git rev syntax resolving to the tree object at that path,
  so the response paths come back already relative to the skill directory —
  exactly the relpaths the installer materializes.
  """
  spec = quote(f"{ref}:{path}" if path else ref, safe="")
  url = f"{_GITHUB_API}/repos/{repo}/git/trees/{spec}?recursive=1"
  raw = await install._http_get(client, url, max_bytes=4 * 1024 * 1024)
  try:
    data = json.loads(raw)
  except ValueError as exc:
    raise HTTPException(502, f"GitHub trees API returned non-JSON: {exc}")
  tree = data.get("tree") if isinstance(data, dict) else None
  if not isinstance(tree, list):
    raise HTTPException(502, "GitHub trees API returned no tree for this path.")
  if data.get("truncated"):
    # An incomplete listing must not masquerade as the whole skill.
    raise HTTPException(
      502,
      "GitHub truncated the tree listing for this path — the skill directory "
      "cannot be enumerated completely, so nothing was installed.",
    )
  return [e for e in tree if isinstance(e, dict)]


def _resource_rel_ok(rel: str) -> bool:
  """Shared installer/recovery resource path contract."""
  return skills.resource_rel_ok(rel)


def _validate_text_files(files: dict[str, bytes]) -> None:
  """Reject any package member that is not UTF-8 text."""
  for rel, data in files.items():
    try:
      data.decode("utf-8")
    except UnicodeDecodeError as exc:
      raise HTTPException(
        400,
        f"Skill package resource {rel!r} is not UTF-8 text; nothing was installed.",
      ) from exc


async def _fetch_files(
  client: httpx.AsyncClient, body: SkillInstall,
) -> tuple[str, dict[str, bytes], str, str | None, set[str]]:
  """Resolve into (name, files, source, commit, executable relpaths).

  `relpath` is always relative to the skill directory (SKILL.md at the root;
  resources may live in subdirectories). Exactly one skill is produced; the
  SKILL.md file is required. For repo installs `commit` is the OID every fetch
  was pinned to; a raw-URL install has no commit to pin (None).
  """
  files: dict[str, bytes] = {}

  # Direct raw URL → a single markdown file becomes this skill's SKILL.md.
  if body.url:
    segments = body.url.split("?", 1)[0].split("/")
    name = _derive_name(body.name, segments)
    data = await install._http_get(client, body.url, max_bytes=SKILL_MAX_BYTES)
    files["SKILL.md"] = data
    _validate_text_files(files)
    return name, files, _source_label(body.url), None, set()

  if not (body.repo and body.path):
    raise HTTPException(
      400, "Provide either `url`, or both `repo` and `path`.",
    )
  locator = _canonical_github_locator(body.repo, body.path, body.ref)
  if locator is None or locator.ref is None:
    raise HTTPException(
      400,
      "`repo`, `path`, and `ref` must identify a normalized GitHub source.",
    )

  # Pin the whole install to one immutable revision before any content fetch.
  commit = await _resolve_commit(client, locator.repo, locator.ref)
  if body.expected_commit is not None:
    if _GIT_SHA.fullmatch(body.expected_commit) is None:
      raise HTTPException(400, "`expected_commit` must be a 40-character git SHA.")
    if commit != body.expected_commit:
      raise HTTPException(
        409,
        "The source changed after it was reviewed. Refresh the catalog and "
        "review the new revision before installing it.",
      )
  listing = await _github_contents(client, locator.repo, locator.path, commit)
  segments = locator.path.split("/")

  if isinstance(listing, dict):
    # A single file path. Treat as this skill's SKILL.md. download_url comes
    # from the ?ref=<commit> listing, so it names the pinned revision too.
    name = _derive_name(body.name, segments)
    download = listing.get("download_url")
    if not download:
      raise HTTPException(502, "GitHub file entry missing download_url.")
    files["SKILL.md"] = await install._http_get(
      client, download, max_bytes=SKILL_MAX_BYTES,
    )
    _validate_text_files(files)
    return name, files, _source_label(locator.repo), commit, set()

  # A directory: enumerate the WHOLE subtree with one scoped git-trees call —
  # the ecosystem keeps scripts/references in subdirectories, which the
  # top-level contents listing above cannot see — then fetch SKILL.md
  # (case-insensitive, root only) plus bounded resources.
  name = _derive_name(body.name, segments)
  tree = await _github_tree(client, locator.repo, locator.path, commit)

  def _raw_url(rel: str) -> str:
    prefix = f"{quote(locator.path, safe='/')}/"
    return (
      "https://raw.githubusercontent.com/"
      f"{locator.repo}/{commit}/{prefix}{quote(rel, safe='/')}"
    )

  skill_entries = [
    entry for entry in tree
    if entry.get("type") == "blob"
    and str(entry.get("path", "")).upper() == "SKILL.MD"
  ]
  if not skill_entries:
    raise HTTPException(
      400,
      f"No SKILL.md in {body.repo}/{body.path} — not a skill directory.",
    )
  if len(skill_entries) != 1:
    raise HTTPException(
      400,
      "The skill directory contains more than one case-variant of SKILL.md; "
      "nothing was installed.",
    )
  skill_rel = str(skill_entries[0]["path"])

  resources: list[tuple[str, int]] = []
  executables: set[str] = set()
  seen_resources: set[str] = set()
  for entry in tree:
    entry_type = entry.get("type")
    if entry_type == "tree":
      continue
    if entry_type != "blob":
      raise HTTPException(
        400,
        f"Skill package entry {entry.get('path')!r} is not a regular file; "
        "nothing was installed.",
      )
    rel = str(entry.get("path", ""))
    mode = entry.get("mode")
    if mode not in {"100644", "100755"}:
      raise HTTPException(
        400,
        f"Skill package entry {rel!r} is not a regular file; nothing was installed.",
      )
    declared = entry.get("size")
    if type(declared) is not int or declared < 0:
      raise HTTPException(
        502,
        f"GitHub tree entry for {rel!r} has no valid byte size; nothing was installed.",
      )
    if rel == skill_rel:
      if declared > SKILL_MAX_BYTES:
        raise HTTPException(
          413,
          f"SKILL.md is {declared} bytes; the limit is {SKILL_MAX_BYTES}. "
          "Nothing was installed.",
        )
      if mode == "100755":
        raise HTTPException(
          400,
          "SKILL.md is instruction text, not a scripts/ launcher; its "
          "executable mode cannot be installed.",
        )
      continue
    if not rel or not _resource_rel_ok(rel):
      raise HTTPException(
        400,
        f"Skill package path {rel!r} is not an installable resource — "
        "unsupported file type, unsafe path, or deeper than "
        f"{_RESOURCE_MAX_DEPTH} segments; nothing was installed.",
      )
    if rel in seen_resources:
      raise HTTPException(
        502,
        f"GitHub tree listed {rel!r} more than once; nothing was installed.",
      )
    seen_resources.add(rel)
    resources.append((rel, declared))
    if mode == "100755" and not skills.executable_rel_ok(rel):
      raise HTTPException(
        400,
        f"Skill package resource {rel!r} is executable but is not an allowed "
        "scripts/ launcher; nothing was installed.",
      )
    if mode == "100755":
      executables.add(rel)

  # A skill package is one reviewed instruction tree, not a best-effort bag of
  # files. Reject an unsupported or over-budget tree before fetching any
  # resource so callers never receive a successful install whose playbooks,
  # assets, or helpers were silently truncated.
  if len(resources) > _RESOURCE_COUNT_MAX:
    raise HTTPException(
      413,
      f"Skill package has {len(resources)} resources; the limit is "
      f"{_RESOURCE_COUNT_MAX}. Nothing was installed.",
    )
  declared_total = sum(size for _, size in resources)
  if declared_total > _RESOURCE_TOTAL_MAX:
    raise HTTPException(
      413,
      f"Skill package resources total {declared_total} bytes; the limit is "
      f"{_RESOURCE_TOTAL_MAX}. Nothing was installed.",
    )

  files["SKILL.md"] = await install._http_get(
    client, _raw_url(skill_rel), max_bytes=SKILL_MAX_BYTES,
  )

  fetch_slots = asyncio.Semaphore(_RESOURCE_FETCH_CONCURRENCY)
  fetch_failed = asyncio.Event()

  async def fetch_resource(
    rel: str,
    declared: int,
  ) -> tuple[str, bytes] | None:
    async with fetch_slots:
      if fetch_failed.is_set():
        return None
      try:
        data = await install._http_get(
          client,
          _raw_url(rel),
          # The immutable Git tree supplies the exact blob size. Capping each
          # response to that value keeps concurrent fetch memory within the
          # already-approved aggregate package budget.
          max_bytes=declared,
        )
      except BaseException:
        # Signal before releasing the semaphore so a queued task that acquires
        # this slot cannot begin another request during gather's error handoff.
        # (test_install_repo_dir_settles_parallel_fetches_before_returning_failure
        # pins that no request starts beyond the in-flight batch once one fails.)
        fetch_failed.set()
        raise
    return rel, data

  tasks = [
    asyncio.create_task(fetch_resource(rel, declared))
    for rel, declared in resources
  ]
  try:
    fetched = await asyncio.gather(*tasks)
  except BaseException:
    for task in tasks:
      task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
    raise
  files.update(item for item in fetched if item is not None)

  _validate_text_files(files)

  return name, files, _source_label(locator.repo), commit, executables


def _source_label(source: str) -> str:
  """A short provenance label: `owner/repo` for a repo, else the host."""
  if re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", source):
    return source
  from urllib.parse import urlparse

  return urlparse(source).hostname or source


def _install_record(
  body: SkillInstall,
  files: dict[str, bytes],
  source: str,
  commit: str | None,
  executables: set[str],
) -> dict:
  """Canonical provenance record for one fully fetched skill tree."""
  locator = (
    _canonical_github_locator(body.repo, body.path, body.ref)
    if body.url is None
    else None
  )
  return {
    "source": source,
    "repo": locator.repo if locator is not None else None,
    "path": locator.path if locator is not None else None,
    # Keep the tracking ref, not only the immutable revision fetched today, so
    # a later explicit update can resolve the same source again.
    "ref": locator.ref if locator is not None else None,
    "commit": commit,
    "url": body.url,
    "tree_digest": skills.tree_digest_from_files(files),
    "skill_sha256": hashlib.sha256(files["SKILL.md"]).hexdigest(),
    "files": sorted(files.keys()),
    "executables": sorted(executables),
    "installed_at": datetime.now(UTC).isoformat(),
  }


def _skill_row(
  skill: skills.Skill,
  installed_records: dict,
  counts: dict[str, int],
  *,
  is_owner: bool,
) -> dict:
  """One canonical mutation/list result shape for a skill."""
  disk_name = (
    skill.read_path.parent.name if skill.is_dir else skill.read_path.stem
  )
  row = {
    "name": skill.name,
    "id": disk_name,
    "description": skill.description,
    "provenance": skill.provenance,
    "is_dir": skill.is_dir,
    "uses_30d": counts.get(disk_name, 0),
    "update_supported": False,
    "update_unsupported_reason": "not_installer_managed",
  }
  if skill.seed_status is not None:
    row["seed_status"] = skill.seed_status
  if skill.is_dir:
    row["tree_digest"] = skills.tree_digest_on_disk(skill.read_path.parent)
  else:
    try:
      row["tree_digest"] = skills.tree_digest_from_files({
        "SKILL.md": skill.read_path.read_bytes(),
      })
    except OSError:
      row["tree_digest"] = None
  rec = installed_records.get(disk_name)
  if isinstance(rec, dict):
    commit = rec.get("commit")
    repo = rec.get("repo")
    source_path = rec.get("path")
    locator = _canonical_github_locator(repo, source_path, rec.get("ref"))
    safe_repo_locator = (
      isinstance(commit, str)
      and _GIT_SHA.fullmatch(commit) is not None
      and locator is not None
    )
    # Owners can inspect the exact repairable sidecar state. App callers only
    # receive a complete validated immutable GitHub locator, never arbitrary
    # strings an agent or damaged sidecar placed in provenance fields.
    app_safe_repo_locator = skill.is_dir and safe_repo_locator
    row["commit"] = commit if is_owner or app_safe_repo_locator else None
    row["source_repo"] = (
      locator.repo
      if locator is not None and (is_owner or app_safe_repo_locator)
      else repo if is_owner else None
    )
    row["source_path"] = (
      locator.path
      if locator is not None and (is_owner or app_safe_repo_locator)
      else source_path if is_owner else None
    )
    row["source_ref"] = (
      locator.ref
      if locator is not None and (is_owner or app_safe_repo_locator)
      else rec.get("ref") if is_owner else None
    )
    row["skill_sha256"] = rec.get("skill_sha256")
    files = rec.get("files")
    row["files"] = files if isinstance(files, list) else None
    # Raw source URLs are owner-only. Removing query/userinfo is insufficient:
    # signed and private locators may also carry secrets in path segments.
    row["source_url"] = rec.get("url") if is_owner else None
    settled = not rec.get("status")
    has_verified_identity = skills.record_tree_identity(rec) is not None
    source_is_updateable = (
      safe_repo_locator and locator is not None and locator.ref is not None
    ) or (
      is_owner
      and isinstance(rec.get("url"), str)
      and isinstance(rec.get("skill_sha256"), str)
      and re.fullmatch(r"[0-9a-f]{64}", rec["skill_sha256"]) is not None
    )
    unsupported_reason = None
    if not skill.is_dir:
      unsupported_reason = "directory_required"
    elif not settled:
      unsupported_reason = "unfinished_transition"
    elif not has_verified_identity:
      unsupported_reason = "unverified_identity"
    elif not source_is_updateable:
      unsupported_reason = "source_not_updateable"
    row["update_supported"] = unsupported_reason is None
    if unsupported_reason is None:
      row.pop("update_unsupported_reason", None)
    else:
      row["update_unsupported_reason"] = unsupported_reason
  return row


@router.get("")
def list_skills(principal=Depends(get_principal)) -> dict:
  """Every installed skill with metadata, provenance, and recent usage counts.

  Drives the Skills mini-app's "installed" view. Readable by the owner or any
  app token (browsing is not privileged; only install/uninstall are gated) —
  but a raw submitted `source_url` is owner-only because credentials may occur
  in userinfo, query strings, or path segments.
  """
  is_owner = getattr(principal, "scope", "app") == "owner"
  skills_dir = _skills_dir()
  now = datetime.now(UTC)
  try:
    counts = {
      row["skill"]: row["count"]
      for row in activity.most_used_skills(
        now - timedelta(days=_USAGE_WINDOW_DAYS), now,
      )
    }
  except Exception:  # pragma: no cover - usage is a non-critical enrichment
    counts = {}
  installed_records = _read_installed_sidecar(skills_dir)
  out = [
    _skill_row(skill, installed_records, counts, is_owner=is_owner)
    for skill in skills.enumerate_skills(skills_dir)
  ]
  return {
    "skills": out,
    "install_contract": {
      # v2 guarantees install review pinning (`expected_commit`) and the
      # discriminated, source-pinned update request used by the Skills app.
      "version": 2,
      "max_resources": _RESOURCE_COUNT_MAX,
      "max_total_resource_bytes": _RESOURCE_TOTAL_MAX,
      "max_depth": _RESOURCE_MAX_DEPTH,
      "max_skill_bytes": SKILL_MAX_BYTES,
    },
  }


@router.post(
  "/install", status_code=201,
  dependencies=[
    Depends(reject_cross_site),
    Depends(require_nondelegated_owner_or_app_control),
  ],
)
async def install_skill(
  body: SkillInstall,
  db: Session = Depends(get_db),
  _: models.Owner = Depends(get_owner_or_app_with_manage_skills),
) -> dict:
  """Fetch a skill (SKILL.md dir or single markdown) from GitHub into the tree.

  Basename collision with any existing skill (seed / agent / app / installed) is
  a 409 with the existing provenance — the agent or owner resolves it rather
  than an overwrite happening silently.
  """
  skills_dir = _skills_dir()
  skills_dir.mkdir(parents=True, exist_ok=True)

  # follow_redirects=False — install._http_get walks the chain itself so every
  # hop is SSRF-revalidated and IP-pinned.
  async with pinned_client(timeout=install._HTTP_TIMEOUT) as client:
    name, files, source, commit, executables = await _fetch_files(client, body)

  if "SKILL.md" not in files or not files["SKILL.md"].strip():
    raise HTTPException(400, "Resolved skill has no SKILL.md content.")

  async with fs_locks.shared_skills_lock():
    # Repair anything a previous crash left behind before deciding collisions.
    skills.reconcile_installed(skills_dir)

    # ANY existing dirent at either skill shape is a collision — including a
    # symlink or non-skill leftover. Deciding by lstat (never following the
    # entry) closes the redirect hole where a pre-existing link at the target
    # name could route install writes outside shared/skills.
    target_dir = skills_dir / name
    for existing in (target_dir, skills_dir / f"{name}.md"):
      if _entry_kind(existing) != "absent":
        raise HTTPException(
          409,
          f"A skill named {name!r} already exists "
          f"(provenance: {_provenance_of(skills_dir, name)}). Remove or "
          "rename it first, or install under a different `name`.",
        )
    if app_skills.holds_restorable_skill(db, skills_dir, name):
      raise HTTPException(
        409,
        f"A skill named {name!r} belongs to an app skill that is set aside "
        "and can still be restored (for example, a deleted app in its "
        "recovery window). Install under a different `name`.",
      )

    # One crash-recoverable transition, in four durable steps:
    #   1. stage the complete bounded tree in a fresh dot-prefixed dir
    #   2. persist an 'installing' intent (with the staging name) in the
    #      sidecar — from here on, ANY crash leaves a self-describing state
    #      that reconcile_installed() repairs on boot or the next mutation
    #   3. publish with a single atomic rename
    #   4. finalize the record (drop the intent markers)
    # A failure before 3 publishes nothing; a crash after 3 leaves a visible
    # skill WITH a record that reconciles to owned — never an orphan that
    # blocks retries and refuses uninstall.
    # Canonical identity of the COMPLETE reviewed tree — every path and byte,
    # not just SKILL.md. Recovery adopts a published dir only when it hashes to
    # exactly this, so a tampered resource can never inherit reviewed
    # provenance.
    record = _install_record(body, files, source, commit, executables)

    staged = Path(tempfile.mkdtemp(prefix=".staging-", dir=skills_dir))
    try:
      for rel, data in files.items():
        # rel is a validated relative path (SKILL.md at the root, or a vetted
        # resource path — _resource_rel_ok rejects traversal and dot
        # segments); atomic_write creates the intermediate directories.
        # The executable bit belongs to the reviewed package, so set it here
        # rather than in _chown_mobius, whose group-write pass is skipped
        # wherever the mobius user is absent (CI, minimal hosts).
        atomic_write(staged / rel, data, mode=_file_mode(rel, executables))
      _chown_mobius(staged, executables)
    except OSError as exc:
      shutil.rmtree(staged, ignore_errors=True)
      raise HTTPException(
        500,
        f"Install of {name!r} failed while staging files ({exc}); nothing "
        "was published.",
      )

    try:
      records = _load_installed_sidecar(skills_dir)
    except _CorruptSidecar as exc:
      shutil.rmtree(staged, ignore_errors=True)
      raise HTTPException(
        500,
        f"Refusing to install {name!r}: the installed-skills ownership record "
        f"is corrupt ({exc}). Repair or remove "
        f"shared/skills/{skills.INSTALLED_SKILLS_SIDECAR} first — overwriting "
        "it would orphan every already-installed skill. Nothing was published.",
      )
    records[name] = {**record, "status": "installing", "staging": staged.name}
    try:
      _write_installed_sidecar(skills_dir, records)
    except Exception as exc:  # noqa: BLE001
      shutil.rmtree(staged, ignore_errors=True)
      raise HTTPException(
        500,
        f"Install of {name!r} could not record its intent ({exc}); nothing "
        "was published.",
      )

    try:
      os.rename(staged, target_dir)
    except OSError as exc:
      records.pop(name, None)
      try:
        _write_installed_sidecar(skills_dir, records)
      except Exception:  # noqa: BLE001 — reconcile drops the intent later
        log.exception("could not withdraw install intent for %r", name)
      shutil.rmtree(staged, ignore_errors=True)
      raise HTTPException(
        500,
        f"Install of {name!r} failed to publish ({exc}); nothing was "
        "published.",
      )

    records[name] = record
    try:
      _write_installed_sidecar(skills_dir, records)
    except Exception as exc:  # noqa: BLE001
      # The skill IS published and its intent record IS durable — say exactly
      # that. reconcile_installed() finalizes it on the next operation; no
      # claim of a rollback that didn't happen.
      raise HTTPException(
        500,
        f"{name!r} was published but its install record could not be "
        f"finalized ({exc}); it will reconcile automatically on the next "
        "skills operation.",
      )

    warnings = _refresh_index_with_warning(skills_dir)
    installed = next(
      (
        item for item in skills.enumerate_skills(skills_dir)
        if item.is_dir and item.read_path.parent.name == name
      ),
      None,
    )
    # The mutation is already durable. A surprising readback failure must never
    # turn success into a retryable 500/collision; return a truthful minimal row.
    if installed is None:  # pragma: no cover - defensive filesystem failure
      row = {
        "name": name,
        "id": name,
        "description": "",
        "provenance": f"installed:{source}",
        "is_dir": True,
        "uses_30d": 0,
        "commit": commit,
        "source_repo": record["repo"],
        "source_path": record["path"],
        "source_url": None,
        "skill_sha256": record["skill_sha256"],
        "files": record["files"],
      }
    else:
      row = _skill_row(installed, records, {}, is_owner=False)

  log.info("installed skill %r from %s (%d file(s))", name, source, len(files))
  return {
    "skill": row,
    "warnings": warnings,
  }


@router.put(
  "/{name}",
  dependencies=[
    Depends(reject_cross_site),
    Depends(require_nondelegated_owner_or_app_control),
  ],
)
async def update_skill(
  name: str,
  body: SkillUpdate,
  _: models.Owner = Depends(get_owner_or_app_with_manage_skills),
) -> dict:
  """Atomically replace one existing directory skill from a reviewed source.

  The candidate is fetched and validated before the shared-skills lock is
  taken. Inside the lock, the caller's tree digest is compared with the exact
  current tree, locally modified installer-managed skills are refused, and the
  old bytes are git-snapshotted before a crash-recoverable rename exchange.
  """
  if _SKILL_NAME_OK.fullmatch(name) is None:
    raise HTTPException(400, "Invalid skill name.")
  if not body.expected_tree_digest.startswith("sha256-tree-v1:"):
    raise HTTPException(400, "Invalid `expected_tree_digest`.")
  if isinstance(body.source, GitHubSkillUpdateSource):
    source_body = SkillInstall(
      repo=body.source.repo,
      path=body.source.path,
      ref=body.source.ref,
      name=name,
      expected_commit=body.source.commit,
    )
  else:
    source_body = SkillInstall(url=body.source.url, name=name)
  async with pinned_client(timeout=install._HTTP_TIMEOUT) as client:
    fetched_name, files, source, commit, executables = await _fetch_files(
      client, source_body,
    )
  if fetched_name != name:  # pragma: no cover - name is forced above
    raise HTTPException(400, "Fetched skill name did not match the update target.")
  if "SKILL.md" not in files or not files["SKILL.md"].strip():
    raise HTTPException(400, "Resolved skill has no SKILL.md content.")
  if (
    isinstance(body.source, UrlSkillUpdateSource)
    and hashlib.sha256(files["SKILL.md"]).hexdigest() != body.source.sha256
  ):
    raise HTTPException(
      409,
      "The raw source changed after it was reviewed. Refresh and review the "
      "new bytes before updating it.",
    )
  new_record = _install_record(source_body, files, source, commit, executables)
  new_digest = new_record["tree_digest"]

  skills_dir = _skills_dir()
  data_dir = Path(get_settings().data_dir)
  warnings: list[str] = []
  changed = False
  adopted = False

  async with fs_locks.shared_skills_lock():
    skills.reconcile_installed(skills_dir)
    try:
      records = _load_installed_sidecar(skills_dir)
    except _CorruptSidecar as exc:
      raise HTTPException(
        500,
        f"Refusing to update {name!r}: the installed-skills ownership record "
        f"is corrupt ({exc}). Nothing was changed.",
      )

    target = skills_dir / name
    if _entry_kind(target) != "dir" or _entry_kind(skills_dir / f"{name}.md") != "absent":
      raise HTTPException(
        409,
        f"{name!r} is not one unambiguous directory skill; nothing was changed.",
      )
    current_identity = skills.tree_identity_on_disk(target)
    if current_identity is None:
      raise HTTPException(409, f"{name!r} could not be read as a safe skill tree.")
    current_digest = current_identity.digest
    if current_digest != body.expected_tree_digest:
      raise HTTPException(
        409,
        f"{name!r} changed after this update was opened. Refresh and review "
        "the current skill before replacing it.",
      )

    previous = records.get(name)
    if previous is not None:
      if not isinstance(previous, dict) or previous.get("status"):
        raise HTTPException(
          409,
          f"{name!r} has an unfinished install/update record; nothing was changed.",
        )
      if current_digest != previous.get("tree_digest"):
        raise HTTPException(
          409,
          f"{name!r} has local edits since it was installed. They were kept; "
          "review or preserve those edits before replacing the skill.",
        )
      previous_identity = skills.record_tree_identity(previous)
      if previous_identity is None:
        raise HTTPException(
          409,
          f"{name!r} has no verified permission identity. Nothing was changed.",
        )
      if previous_identity != current_identity:
        raise HTTPException(
          409,
          f"{name!r} has local permission edits since it was installed. "
          "They were kept; review or preserve those edits before replacing "
          "the skill.",
        )
      # An update may advance the commit on its tracking ref, but it may not
      # silently switch an installed skill to another repo/path or raw URL.
      previous_locator = _canonical_github_locator(
        previous.get("repo"),
        previous.get("path"),
        previous.get("ref"),
      )
      requested_locator = _canonical_github_locator(
        source_body.repo,
        source_body.path,
        source_body.ref,
      )
      same_repo_source = (
        previous_locator is not None
        and previous_locator == requested_locator
        and previous.get("url") is None
        and source_body.url is None
      )
      same_url_source = (
        previous.get("url") == source_body.url
        and previous.get("repo") is None
        and source_body.repo is None
      )
      if not (same_repo_source or same_url_source):
        raise HTTPException(
          409,
          f"{name!r} is managed from a different source. Nothing was changed.",
        )
    else:
      if not body.adopt or _provenance_of(skills_dir, name) != "agent":
        raise HTTPException(
          409,
          f"{name!r} is not managed by Skills. Replacing it requires an "
          "explicit catalog adoption of an agent-owned skill.",
        )
      adopted = True

    if (data_dir / ".git").is_dir():
      try:
        ok, detail = await run_settled(
          data_git.snapshot_path,
          data_dir,
          f"shared/skills/{name}",
          f"pre-update snapshot of skill {name}",
        )
      except Exception as exc:  # pragma: no cover - defensive
        ok, detail = False, repr(exc)
      if not ok:
        raise HTTPException(
          500,
          f"Refusing to update {name!r}: could not snapshot its current bytes "
          f"into git first ({detail}). Nothing was changed.",
        )

    new_identity = skills.TreeIdentity(new_digest, frozenset(executables))
    # If reviewed bytes AND launch permissions are identical, only
    # adopt/refresh provenance. A mode-only change still needs the same
    # crash-safe exchange as a content change.
    if current_identity == new_identity:
      records[name] = new_record
      _write_installed_sidecar(skills_dir, records)
    else:
      staged = Path(tempfile.mkdtemp(prefix=".staging-", dir=skills_dir))
      try:
        for rel, data in files.items():
          atomic_write(staged / rel, data, mode=_file_mode(rel, executables))
        _chown_mobius(staged, executables)
      except OSError as exc:
        shutil.rmtree(staged, ignore_errors=True)
        raise HTTPException(
          500,
          f"Update of {name!r} failed while staging files ({exc}); the current "
          "skill was kept.",
        )

      # Keep recovery names independent of the owner-chosen skill-name length;
      # one path component must remain below common filesystem name limits.
      backup = skills_dir / f".backup-{uuid.uuid4().hex}"
      intent = {
        **new_record,
        "status": "updating",
        "staging": staged.name,
        "backup": backup.name,
        "previous_record": previous,
        "previous_tree_digest": current_digest,
        "previous_executables": sorted(current_identity.executables),
      }
      records[name] = intent
      try:
        _write_installed_sidecar(skills_dir, records)
      except Exception as exc:  # noqa: BLE001
        shutil.rmtree(staged, ignore_errors=True)
        raise HTTPException(
          500,
          f"Update of {name!r} could not record its intent ({exc}); the "
          "current skill was kept.",
        )

      # The git snapshot above and candidate staging can take time while an
      # agent edits the shared tree outside this process lock. Recheck at the
      # last possible point before moving owner bytes aside.
      if skills.tree_identity_on_disk(target) != current_identity:
        if previous is None:
          records.pop(name, None)
        else:
          records[name] = previous
        try:
          _write_installed_sidecar(skills_dir, records)
        except Exception as exc:  # noqa: BLE001
          raise HTTPException(
            500,
            f"{name!r} changed before publication and the update intent could "
            f"not be withdrawn ({exc}); no tree was moved.",
          )
        shutil.rmtree(staged, ignore_errors=True)
        raise HTTPException(
          409,
          f"{name!r} changed while its safety snapshot was being prepared. "
          "The newer tree was kept; refresh and review it before updating.",
        )

      try:
        os.rename(target, backup)
        os.rename(staged, target)
      except OSError as exc:
        # Reconciliation understands every persisted transition. Run it now to
        # roll back when possible; if the filesystem itself prevents that, the
        # intent and both trees remain for a later safe retry.
        skills.reconcile_installed(skills_dir)
        raise HTTPException(
          500,
          f"Update of {name!r} could not publish ({exc}); its recorded "
          "transition will reconcile without discarding either tree.",
        )

      changed = True
      repaired = skills.reconcile_installed(skills_dir)
      records = _load_installed_sidecar(skills_dir)
      final = records.get(name)
      if not isinstance(final, dict) or final.get("status"):
        warnings.append(
          f"{name!r} was updated, but cleanup is still pending and will "
          "reconcile on the next skills operation.",
        )
      elif name not in repaired:
        warnings.append(
          f"{name!r} was updated; the recovery sweep reported no cleanup "
          "work, so its final state was re-read directly.",
        )

    warnings.extend(_refresh_index_with_warning(skills_dir))

    # Build the response from the same locked final state. Otherwise a second
    # update/uninstall can win between mutation and readback and make this
    # successful request report somebody else's result (or a false 500).
    installed = next(
      (
        item for item in skills.enumerate_skills(skills_dir)
        if item.is_dir and item.read_path.parent.name == name
      ),
      None,
    )
    if installed is None:  # pragma: no cover - defensive filesystem failure
      raise HTTPException(500, f"{name!r} was updated but could not be read back.")
    final_records = _read_installed_sidecar(skills_dir)
    row = _skill_row(installed, final_records, {}, is_owner=False)
  log.info(
    "updated skill %r from %s (%d file(s), changed=%s, adopted=%s)",
    name, source, len(files), changed, adopted,
  )
  return {
    "skill": row,
    "changed": changed,
    "adopted": adopted,
    "warnings": warnings,
  }


def _refresh_index_with_warning(skills_dir: Path) -> list[str]:
  """Regenerate skills-index.md from the locked final state.

  Runs INSIDE the skills lock so the written snapshot can never interleave
  with a concurrent mutation, and never raises: by the time it runs the
  install/uninstall has durably succeeded, so an index failure must degrade
  to a truthful warning in the response — not a 500 that makes the caller
  retry a mutation that already happened.
  """
  try:
    skills.write_index(skills_dir)
    return []
  except Exception as exc:  # noqa: BLE001
    log.warning("skills index regeneration failed", exc_info=True)
    return [
      f"skills-index.md regeneration failed ({exc}); the index will refresh "
      "on the next install, uninstall, or boot.",
    ]


class CatalogRefreshBody(BaseModel):
  force: bool = False


def _catalog_sources_override(db: Session) -> list[dict] | None:
  """The Skills app's saved Browse-source list, if it has one.

  The app's catalog sources are app data — a `sources.json` in its storage
  (`/data/apps/<id>/`) overrides its defaults. The cached catalog index should
  scan the same list the owner actually browses, so pick the override up here;
  None falls back to `catalog_index.CATALOG_SOURCES` (the mirror of the app's
  defaults).
  """
  try:
    app_row = db.query(models.App).filter(models.App.slug == "skills").first()
    if app_row is None:
      return None
    raw = (
      Path(get_settings().data_dir) / "apps" / str(app_row.id) / "sources.json"
    ).read_text(encoding="utf-8")
    data = json.loads(raw)
  except (OSError, ValueError):
    return None
  if not isinstance(data, list):
    return None
  cleaned = [s for s in data if isinstance(s, dict) and s.get("repo")]
  return cleaned or None


@router.post("/catalog-index/refresh", dependencies=[Depends(reject_cross_site)])
async def refresh_catalog_index(
  body: CatalogRefreshBody | None = None,
  db: Session = Depends(get_db),
  _: models.Owner = Depends(get_owner_or_app_with_manage_skills),
) -> dict:
  """Regenerate the agent's cached catalog index (shared/skills/catalog-index.md).

  Gated to once per 24h unless `force` — the Skills app fires this
  fire-and-forget whenever the owner opens the Browse screen, so the gate is
  what keeps casual browsing from hammering GitHub.
  """
  return await catalog_index.refresh(
    force=bool(body and body.force),
    sources=_catalog_sources_override(db),
  )


@router.delete(
  "/{name}",
  dependencies=[
    Depends(reject_cross_site),
    Depends(require_nondelegated_owner_or_app_control),
  ],
)
async def uninstall_skill(
  name: str,
  _: models.Owner = Depends(get_owner_or_app_with_manage_skills),
) -> dict:
  """Remove an install-provenance skill after git-snapshotting its bytes.

  Only skills recorded in `.installed-skills.json` can be removed here — a seed
  or agent-authored skill keeps its own lifecycle and returns 409.
  """
  if _SKILL_NAME_OK.fullmatch(name) is None:
    raise HTTPException(400, "Invalid skill name.")
  skills_dir = _skills_dir()
  data_dir = Path(get_settings().data_dir)

  async with fs_locks.shared_skills_lock():
    # A crash-interrupted install reconciles first, so its skill is either a
    # properly owned record (removable here) or gone — never a stuck orphan.
    skills.reconcile_installed(skills_dir)
    try:
      records = _load_installed_sidecar(skills_dir)
    except _CorruptSidecar as exc:
      raise HTTPException(
        500,
        f"Refusing to uninstall {name!r}: the installed-skills ownership "
        f"record is corrupt ({exc}). Repair or remove "
        f"shared/skills/{skills.INSTALLED_SKILLS_SIDECAR} first. Nothing was "
        "deleted.",
      )
    if name not in records:
      raise HTTPException(
        409,
        f"{name!r} is not an installed skill — only skills added via "
        "/api/skills/install can be uninstalled here.",
      )
    record = records[name]
    if not isinstance(record, dict) or record.get("status"):
      raise HTTPException(
        409,
        f"{name!r} has an unfinished install/update record; nothing was deleted.",
      )
    target = skills_dir / name
    flat = skills_dir / f"{name}.md"
    target_kind = _entry_kind(target)
    flat_kind = _entry_kind(flat)

    # Only the two expected shapes are ever deleted. A symlink (or any other
    # surprise dirent) is refused outright: rmtree on a link deletes nothing,
    # and dropping the ownership record anyway would report success while the
    # entry survives — or worse, a follow would delete through the link.
    if target_kind not in ("absent", "dir"):
      raise HTTPException(
        409,
        f"Refusing to remove {name!r}: shared/skills/{name} is a "
        f"{target_kind}, not an installed skill directory. Inspect and "
        "remove it manually; the install record was kept.",
      )
    if target_kind == "absent" and flat_kind not in ("absent", "file"):
      raise HTTPException(
        409,
        f"Refusing to remove {name!r}: shared/skills/{name}.md is a "
        f"{flat_kind}, not a regular file. Inspect and remove it manually; "
        "the install record was kept.",
      )

    removes_flat = target_kind == "absent" and flat_kind == "file"
    recorded_sha = record.get("skill_sha256")
    if removes_flat and isinstance(recorded_sha, str):
      # A flat file under an installed name may be the agent's own later skill
      # (the installed dir removed by hand). Delete only the recorded bytes;
      # a record without a digest still gets the snapshot below.
      try:
        current_sha = hashlib.sha256(flat.read_bytes()).hexdigest()
      except OSError as exc:
        raise HTTPException(
          500, f"Could not read {name!r} ({exc}); nothing was deleted.",
        )
      if current_sha != recorded_sha:
        raise HTTPException(
          409,
          f"Refusing to remove {name!r}: shared/skills/{name}.md is not the "
          "installed file. Inspect and remove it manually; the install record "
          "was kept.",
        )

    if (target_kind == "dir" or removes_flat) and (data_dir / ".git").is_dir():
      try:
        ok, detail = await run_settled(
          data_git.snapshot_path,
          data_dir,
          f"shared/skills/{name}" + (".md" if removes_flat else ""),
          f"pre-uninstall snapshot of skill {name}",
        )
      except Exception as exc:  # pragma: no cover - defensive
        ok, detail = False, repr(exc)
      if not ok:
        raise HTTPException(
          500,
          f"Refusing to remove {name!r}: could not snapshot its bytes into "
          f"git first ({detail}). Nothing was deleted.",
        )

    # Deletion failures surface as errors WITH the record kept — never a
    # success report for a deletion that didn't happen.
    try:
      if target_kind == "dir":
        shutil.rmtree(target)
      elif flat_kind == "file":
        # Defensive: an installed record for a flat file (older shape).
        flat.unlink()
    except OSError as exc:
      raise HTTPException(
        500,
        f"Could not delete {name!r} ({exc}); the install record was kept.",
      )

    # The ownership record goes only once the entry is provably gone.
    removed_kind = target_kind if target_kind == "dir" else flat_kind
    check = target if target_kind == "dir" else flat
    if removed_kind != "absent" and _entry_kind(check) != "absent":
      raise HTTPException(
        500,
        f"{name!r} is still present after deletion; the install record "
        "was kept.",
      )
    records.pop(name, None)
    _write_installed_sidecar(skills_dir, records)
    warnings = _refresh_index_with_warning(skills_dir)

  log.info("uninstalled skill %r", name)
  return {"removed": name, "warnings": warnings}
