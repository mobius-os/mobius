"""Per-project artifact builders and their build lifecycle.

A project artifact is a buildable output whose source lives in the project
tree and whose build status is persisted on ``Project.artifacts_json``. An
installed app contributes a reviewed on-demand build script through its
project template; the platform retains only its own inert app preview. This
module owns that one dispatch boundary, the in-memory
registry of live build tasks, and the common build lifecycle.

Concurrency model (single uvicorn worker, single event loop):
  - ``run_build`` holds the per-project build lock for its whole duration, so a
    project runs one build at a time (a Möbius user pays for their own build
    CPU/RAM — one build per project).
  - Every write to ``Project.artifacts_json`` — the status transitions here and
    the CRUD writes in ``routes/projects.py`` — is a synchronous read-update-
    commit with no ``await`` inside it, run on the one event loop. The loop
    therefore orders them and no update is lost, even while a build holds the
    build lock across its subprocess ``await``.
  - ``_LIVE`` maps ``(project_id, artifact_id)`` to the running task. A stored
    status of ``building`` with no live task is a stale marker from a process
    that died mid-build: reads reconcile it to ``error`` and a rebuild is
    allowed (never a 409).
"""

from __future__ import annotations

import asyncio
import contextlib
import errno
import functools
import hashlib
import logging
import json
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import time
import tempfile
import unicodedata
from pathlib import Path
from typing import Any, Callable

from app import build_confinement, project_git, project_member_storage, workspace_files
from app.agent_roles import FENCE_SCRIPT
from app.project_templates import linked_app_id
from app.terminal_output import strip_terminal_noise
from app.timeutil import now_naive_utc

log = logging.getLogger(__name__)

# Artifact ids are slugs used verbatim as ``artifacts/<id>/`` path components,
# so the character set is deliberately narrow.
ARTIFACT_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")

VALID_STATUSES = ("idle", "building", "ok", "error")

BUILTIN_ARTIFACT_TYPES: dict[str, dict[str, Any]] = {
  "app": {
    "id": "app", "name": "App", "extensions": ["jsx", "tsx"],
    "preview": "html", "script": None, "output": "index.html",
  },
}

# A provider build that has not finished in this many seconds is killed.
_BUILD_TIMEOUT_SECS = 180

# The most results a project member may bring a project to. Every result is
# rebuilt after a change (``project_autobuild``) and keeps its own output, and
# each has at most one build queued, so this also bounds the builds a
# member's edits can queue in one project.
MEMBER_RESULTS_MAX = 20

# A shared project's build (``confined``) is held to the free-space reserve
# members' writes are (``project_member_storage.has_room_for``): it does not
# start, and is stopped, while less than the reserve is free, and its output
# is not kept if it took the volume there. A member may have written what it
# builds, so its output must not fill the owner's disk.
_ROOM_CHECK_SECS = 2.0
# Logged as "Build failed: ..." to the owner and members alike.
LOW_DISK_BUILD = "this Möbius is low on disk space. Once some space is free, build again."

# The on-disk build.log is capped so a pathologically chatty build cannot fill
# the volume. The log-read endpoint tails a smaller window on top of this.
_LOG_MAX_BYTES = 256 * 1024
_LOG_CHUNK = 32 * 1024

# Provider-contributed artifact scripts need an ordinary command runtime, not
# the API worker's credentials.  Keep the small process environment needed to
# locate tools, caches, and temporary files; project-specific capabilities are
# added explicitly by ``_provider_script_env`` below.
_SAFE_SCRIPT_ENV_KEYS = frozenset({
  "PATH", "HOME", "LANG", "LC_ALL", "TMPDIR", "TMP", "TEMP",
  "USER", "LOGNAME", "SHELL", "XDG_CACHE_HOME", "XDG_RUNTIME_DIR",
})

# In-memory registry of live build tasks, keyed by (project_id, artifact_id).
# A task is removed by its own done-callback. Reads use ``live_task`` which
# also treats a finished-but-not-yet-reaped task as absent.
_LIVE: dict[tuple[str, str], asyncio.Task] = {}


def _now_iso() -> str:
  return now_naive_utc().isoformat()


def slug_artifact_id(name: str) -> str:
  """Derive a valid artifact id from a display name.

  Accents are folded (NFKD, combining marks dropped) so a Latin-script title
  reads as itself and one visible title gives one id whether it arrived NFC
  or NFD. ASCII titles keep the ids they always had.
  """
  title = unicodedata.normalize("NFC", name or "").lower()
  folded = "".join(
    ch for ch in unicodedata.normalize("NFKD", title)
    if not unicodedata.combining(ch)
  )
  slug = "".join(
    ch if (ch.isalnum() or ch in "-_") else "-" for ch in folded
  ).strip("-_")
  while "--" in slug:
    slug = slug.replace("--", "-")
  slug = (slug or "artifact")[:64]
  if slug.isascii():
    return slug

  # Folding cannot represent every letter (CJK, Đ). Replace what remains with
  # an ASCII stem plus a stable suffix of the whole title, so distinct titles
  # that reduce to the same stem do not all register as the same result.
  suffix = hashlib.sha256(title.encode("utf-8")).hexdigest()[:12]
  stem = re.sub(r"[^a-z0-9_-]+", "-", slug)[:64 - 1 - len(suffix)].strip("-_")
  return f"{stem or 'artifact'}-{suffix}"


def _clean_artifact_type(value: Any) -> dict[str, Any] | None:
  """Narrow one template declaration before it can select executable code."""
  if not isinstance(value, dict):
    return None
  artifact_type_id = value.get("id")
  name = value.get("name")
  extensions = value.get("extensions")
  preview = value.get("preview")
  script = value.get("script")
  output = value.get("output")
  if not (
    isinstance(artifact_type_id, str)
    and ARTIFACT_ID_RE.match(artifact_type_id)
    and isinstance(name, str)
    and name.strip()
    and isinstance(extensions, list)
    and extensions
    and all(
      isinstance(ext, str) and re.fullmatch(r"[a-z0-9]{1,16}", ext)
      for ext in extensions
    )
    and preview in ("html", "pdf", "image")
    and isinstance(script, str)
    and script.endswith(".sh")
    and not Path(script).is_absolute()
    and "\\" not in script
    and all(part not in ("", ".", "..") for part in Path(script).parts)
    and isinstance(output, str)
    and output
  ):
    return None
  return {
    "id": artifact_type_id,
    "name": name.strip(),
    "extensions": list(dict.fromkeys(extensions)),
    "preview": preview,
    "script": script,
    "output": output,
  }


def template_artifact_types(template: Any) -> list[dict[str, Any]]:
  """Read validated artifact types from a snapshotted project template."""
  raw = template.get("artifact_types") if isinstance(template, dict) else None
  if not isinstance(raw, list):
    return []
  return [clean for value in raw if (clean := _clean_artifact_type(value))]


def resolve_artifact_type(project, builder: str) -> dict[str, Any] | None:
  """Resolve one project-owned builder id to its snapshotted provider contract."""
  if builder == "app" and linked_app_id(getattr(project, "template_snapshot_json", None)):
    # Installed app revisions have one owner: app_apply, never the HTML builder.
    return None
  for artifact_type in template_artifact_types(
    getattr(project, "template_snapshot_json", None),
  ):
    if artifact_type["id"] == builder:
      return artifact_type
  builtin = BUILTIN_ARTIFACT_TYPES.get(builder)
  return dict(builtin) if builtin is not None else None


def output_entry(artifact_type: dict[str, Any], source: str) -> str | None:
  """Render and confine one provider-declared output entry template."""
  source_path = Path(source.lstrip("/"))
  values = {"{source}": source_path.as_posix(), "{stem}": source_path.stem}
  # Expand the template once: a literal token in the filename is just text.
  rendered = re.sub(
    r"\{(?:source|stem)\}", lambda m: values[m[0]], str(artifact_type.get("output") or ""),
  )
  candidate = Path(rendered)
  if (
    not rendered
    or candidate.is_absolute()
    or "\\" in rendered
    or any(part in ("", ".", "..") for part in candidate.parts)
  ):
    return None
  return candidate.as_posix()


def default_output_rel(
  artifact_id: str, source: str, artifact_type: dict[str, Any],
) -> str:
  """Project-relative path of the artifact's output entry file.

  Provider templates declare the relative output shape; the platform merely
  confines it beneath this artifact's output directory.
  """
  base = f"artifacts/{artifact_id}/output"
  rendered = output_entry(artifact_type, source)
  if rendered is None:
    raise ValueError("artifact type has no confined output declaration")
  return f"{base}/{rendered}"


def default_log_rel(artifact_id: str) -> str:
  return f"artifacts/{artifact_id}/build.log"


def artifact_path_has_symlink(root: Path, artifact_id: str, *parts: str) -> bool:
  """Whether any literal component of ``artifacts/<id>/<parts...>`` is a symlink.

  The project tree is agent- and repository-authored, so a link anywhere in the
  managed area would redirect reads, writes and deletes outside the project.
  """
  cursor = root
  for part in ("artifacts", artifact_id, *parts):
    cursor = cursor / part
    if cursor.is_symlink():
      return True
  return False


# Every member's agent can rename anything inside the project tree, so a
# checked path can become a link before it is used. These helpers walk from
# the project root without following links and hand back a descriptor; the
# caller then works through that descriptor and never reopens the path.
_NOFOLLOW_DIR = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC


def open_project_dir(root: Path, *names: str, create: bool = False) -> int:
  """Open the directory ``root/<names...>`` without following any link.

  Raises ``OSError`` (``ELOOP`` for a link) when a component is not a plain
  directory; ``create`` makes missing components first.
  """
  fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
  try:
    for name in names:
      if create:
        try:
          os.mkdir(name, dir_fd=fd)
        except FileExistsError:
          pass
      try:
        child = os.open(name, _NOFOLLOW_DIR, dir_fd=fd)
      except NotADirectoryError:
        # Linux reports a link opened with O_DIRECTORY as not a directory.
        if stat.S_ISLNK(os.stat(name, dir_fd=fd, follow_symlinks=False).st_mode):
          raise OSError(errno.ELOOP, os.strerror(errno.ELOOP), name) from None
        raise
      os.close(fd)
      fd = child
  except BaseException:
    os.close(fd)
    raise
  return fd


def open_project_file(root: Path, *names: str) -> int:
  """Open the regular file ``root/<names...>`` for reading without following any link.

  ``FileNotFoundError`` also covers a directory or special file at that name.
  """
  parent = open_project_dir(root, *names[:-1])
  try:
    # Non-blocking, so a FIFO planted under the name cannot hang the caller.
    fd = os.open(
      names[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC,
      dir_fd=parent,
    )
  finally:
    os.close(parent)
  if not stat.S_ISREG(os.fstat(fd).st_mode):
    os.close(fd)
    raise FileNotFoundError(f"not a regular file: {names[-1]}")
  return fd


def remove_entry(dir_fd: int, name: str) -> None:
  """Remove ``name`` from a held directory; a link is removed, never followed."""
  try:
    info = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
  except FileNotFoundError:
    return
  if stat.S_ISDIR(info.st_mode):
    shutil.rmtree(name, dir_fd=dir_fd)
  else:
    os.unlink(name, dir_fd=dir_fd)


def new_artifact_entry(
  artifact_id: str, name: str, builder: str, source: str,
  artifact_type: dict[str, Any],
) -> dict[str, Any]:
  """Build a fresh registry entry in the canonical shape."""
  return {
    "id": artifact_id,
    "name": name,
    "builder": builder,
    "source": source,
    "output_rel": default_output_rel(artifact_id, source, artifact_type),
    "preview": artifact_type["preview"],
    "type_name": artifact_type["name"],
    "status": "idle",
    "updated_at": _now_iso(),
    "duration_ms": None,
    "log_rel": default_log_rel(artifact_id),
  }


# A source fingerprint walks the project tree on demand. Past this many files
# it reports "unknown" rather than slow every results listing.
_FINGERPRINT_MAX_FILES = 5000


def source_fingerprint(root: Path) -> str | None:
  """Digest of every source file's path, size, and modification time.

  A successful build records the fingerprint taken before it read the tree;
  a later mismatch means some source changed since that build, so the result
  is out of date. It covers the whole tree, not one entry file, because a
  build also reads styles, images, and included files. The reserved
  ``artifacts/`` area and Git metadata are not source. ``None`` means the
  tree could not be fingerprinted completely and cheaply (too many files, or
  a folder or file that could not be read): its freshness is unknown.
  """
  digest = hashlib.sha256()
  count = 0
  complete = True

  def unreadable(_error: OSError) -> None:
    nonlocal complete
    complete = False

  def excluded(base: Path, name: str) -> bool:
    return name in workspace_files.GIT_METADATA_NAMES or (
      base == root and name in project_git.PROJECT_VISIBILITY.hidden_root_dirs
    )

  for dirpath, dirnames, filenames in os.walk(root, onerror=unreadable):
    base = Path(dirpath)
    dirnames[:] = sorted(name for name in dirnames if not excluded(base, name))
    for name in sorted(filenames):
      path = base / name
      try:
        info = path.lstat()
      except OSError:
        return None
      if stat.S_ISDIR(info.st_mode) and not excluded(base, name):
        # os.walk lists a folder it could not classify as a file, without
        # calling onerror; skipping it would leave out its whole subtree.
        return None
      if not stat.S_ISREG(info.st_mode):
        continue
      count += 1
      if count > _FINGERPRINT_MAX_FILES:
        return None
      rel = path.relative_to(root).as_posix()
      # POSIX names may contain undecodable bytes that Python round-trips as
      # surrogate escapes. Hash those original bytes, just like UTF-8 names.
      digest.update(os.fsencode(rel))
      digest.update(f"\0{info.st_size}\0{info.st_mtime_ns}\n".encode())
  return digest.hexdigest() if complete else None


def is_out_of_date(entry: dict[str, Any], current: str | None) -> bool:
  """Whether a built result predates the current source tree."""
  built = entry.get("built_fingerprint")
  return isinstance(built, str) and current is not None and built != current


def freshness_unknown(
  entry: dict[str, Any], current: str | None, *, scanned: bool,
) -> bool:
  """Whether a built result's freshness cannot be told.

  ``current`` is this scan of the tree (``None`` when it was incomplete), and
  ``scanned`` says whether the tree was scanned at all. A build that could not
  fingerprint the tree it read records an explicit ``None``: no later scan can
  say what it read. A known build fingerprint cannot be compared with an
  incomplete scan. A result built before fingerprints (no field at all) is
  reported as built, as it always was.
  """
  if "built_fingerprint" not in entry:
    return False
  if not isinstance(entry["built_fingerprint"], str):
    return True
  return scanned and current is None


def read_artifacts(project) -> list[dict[str, Any]]:
  """Tolerantly read the artifact registry; never raise on agent-authored data.

  The agent owns the project tree and may hand-edit ``artifacts_json`` into a
  malformed value. A bad top-level value reads as no artifacts, and an entry
  without a usable id is skipped rather than crashing the listing. Individual
  field problems (a missing source, an unknown builder) are surfaced to the
  reader by the view layer, not filtered here.
  """
  raw = getattr(project, "artifacts_json", None)
  if not isinstance(raw, list):
    return []
  entries: list[dict[str, Any]] = []
  for item in raw:
    if not isinstance(item, dict):
      continue
    artifact_id = item.get("id")
    if not isinstance(artifact_id, str) or not ARTIFACT_ID_RE.match(artifact_id):
      continue
    entries.append(item)
  return entries


def live_task(project_id: str, artifact_id: str) -> asyncio.Task | None:
  """Return the running build task for this artifact, or None.

  A task that has finished but whose done-callback has not yet run reads as
  absent so a completed build never blocks a rebuild.
  """
  task = _LIVE.get((project_id, artifact_id))
  if task is None or task.done():
    return None
  return task


def is_build_live(project_id: str, artifact_id: str) -> bool:
  return live_task(project_id, artifact_id) is not None


def effective_status(project_id: str, entry: dict[str, Any]) -> str:
  """Reconcile a stored status against the live task registry.

  A live task always reads as ``building`` (running or queued behind the build
  lock). A stored ``building`` with no live task is stale — the process that
  owned it died — so it reads as ``error`` and a rebuild is allowed.
  """
  artifact_id = entry.get("id")
  if isinstance(artifact_id, str) and is_build_live(project_id, artifact_id):
    return "building"
  stored = entry.get("status")
  if stored == "building":
    return "error"
  if stored in VALID_STATUSES:
    return stored
  return "idle"


# What an agent is shown of failed builds: the newest few, each log's end.
_FAILED_BUILDS_SHOWN = 3
_FAILED_BUILD_LOG_BYTES = 2000


def failed_builds(project, root: Path) -> list[dict[str, Any]]:
  """The project's newest failed builds with the end of each build log.

  An agent in a shared project works in a copy without ``artifacts``, so this
  is the only way it can learn why a build failed.
  """
  failed = sorted(
    (e for e in read_artifacts(project) if effective_status(project.id, e) == "error"),
    key=lambda entry: str(entry.get("updated_at") or ""), reverse=True,
  )
  shown = []
  for entry in failed[:_FAILED_BUILDS_SHOWN]:
    try:
      log_fd = open_project_file(root, "artifacts", entry["id"], "build.log")
    except OSError:
      tail = b""
    else:
      try:
        size = os.fstat(log_fd).st_size
        tail = os.pread(log_fd, _FAILED_BUILD_LOG_BYTES, max(0, size - _FAILED_BUILD_LOG_BYTES))
      finally:
        os.close(log_fd)
    shown.append({
      "artifact": str(entry.get("name") or entry["id"])[:200],
      "source": str(entry.get("source") or "")[:500],
      # Still stored as building: the server stopped before it could finish.
      "interrupted": entry.get("status") == "building",
      "log_end": strip_terminal_noise(tail.decode("utf-8", errors="replace")).strip(),
    })
  return shown


def start_build(project_id: str, artifact_id: str) -> asyncio.Task:
  """Schedule ``run_build`` and register it in the live task registry.

  The check-then-register is atomic on the single event loop (no ``await``
  between them), so a concurrent second request for the same artifact returns
  the same task rather than starting a duplicate. Callers gate a 409 on
  ``is_build_live`` before calling this.
  """
  key = (project_id, artifact_id)
  existing = live_task(project_id, artifact_id)
  if existing is not None:
    return existing
  task = asyncio.create_task(run_build(project_id, artifact_id))
  _LIVE[key] = task

  def _reap(finished: asyncio.Task, key: tuple[str, str] = key) -> None:
    # Identity-checked so a newer task for the same key is never dropped.
    if _LIVE.get(key) is finished:
      _LIVE.pop(key, None)

  task.add_done_callback(_reap)
  return task


def _write_status(
  project_id: str, artifact_id: str, *, status: str, duration_ms: int | None,
  built_fingerprint: str | None = None, output_rel: str | None = None,
) -> None:
  """Read-update-commit one artifact's status on ``Project.artifacts_json``.

  Its own short-lived session, a fresh read, a single reassignment, one commit
  — the synchronous shape the single-event-loop ordering relies on. A vanished
  project or artifact is a no-op: a build that outlived its artifact (deleted
  mid-build) must not resurrect it.
  """
  from sqlalchemy.orm.attributes import flag_modified

  from app import models
  from app.database import SessionLocal

  with SessionLocal() as db:
    project = db.query(models.Project).filter(
      models.Project.id == project_id,
      models.Project.deleted_at.is_(None),
    ).first()
    if project is None:
      return
    entries = read_artifacts(project)
    changed = False
    for entry in entries:
      if entry.get("id") == artifact_id:
        entry["status"] = status
        entry["updated_at"] = _now_iso()
        if duration_ms is not None:
          entry["duration_ms"] = duration_ms
        if status == "ok":
          # Refresh the entry path with the published output, including
          # results registered with a previously misrendered filename.
          if output_rel is not None:
            entry["output_rel"] = output_rel
          # Only a successful build says what its output was made from;
          # ``None`` records that it read a tree it could not fingerprint.
          entry["built_fingerprint"] = built_fingerprint
        changed = True
        break
    if not changed:
      return
    project.artifacts_json = entries
    flag_modified(project, "artifacts_json")
    project.updated_at = now_naive_utc()
    db.commit()


def _build_context(
  project_id: str, artifact_id: str,
) -> tuple[Path, str, str, dict[str, Any], Path | None, bool] | None:
  """Resolve the project, provider, and source for one build, and whether it
  is confined (``project_agent_access.is_confined``)."""
  from app import models, project_agent_access
  from app.config import get_settings
  from app.database import SessionLocal

  with SessionLocal() as db:
    project = db.query(models.Project).filter(
      models.Project.id == project_id,
      models.Project.deleted_at.is_(None),
    ).first()
    if project is None:
      return None
    entry = next(
      (e for e in read_artifacts(project) if e.get("id") == artifact_id), None,
    )
    if entry is None:
      return None
    data_root = Path(get_settings().data_dir).resolve()
    stored = Path(project.root_path)
    root = (stored if stored.is_absolute() else data_root / stored).resolve()
    builder = entry.get("builder")
    source = entry.get("source")
    artifact_type = resolve_artifact_type(project, str(builder))
    if artifact_type is None:
      return None
    app_source = None
    if artifact_type.get("script"):
      app = db.query(models.App).filter(
        models.App.id == project.source_app_id,
        models.App.deleted_at.is_(None),
      ).first()
      if app is not None:
        app_source = Path(app.source_dir).resolve()
    confined = project_agent_access.is_confined(db, project)
  return (
    root,
    str(builder),
    str(source) if isinstance(source, str) else "",
    artifact_type,
    app_source,
    confined,
  )


def _write_log(log_path: Path, text: str) -> None:
  try:
    log_path.parent.mkdir(parents=True, exist_ok=True)
    log_path.write_text(text, encoding="utf-8", errors="backslashreplace")
  except OSError:
    log.warning("Could not write build log at %s", log_path)


def _append_log(log_path: Path, text: str) -> None:
  try:
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with open(log_path, "a", encoding="utf-8", errors="backslashreplace") as handle:
      handle.write(text)
  except OSError:
    log.warning("Could not append build log at %s", log_path)


async def _drain_to_log(stream: asyncio.StreamReader, log_file) -> None:
  """Copy combined subprocess output to the log file with a byte cap.

  The pipe is always fully drained so the child never blocks on a full buffer,
  but writes stop at ``_LOG_MAX_BYTES`` so one build cannot fill the volume.
  """
  written = 0
  truncated = False
  while True:
    chunk = await stream.read(_LOG_CHUNK)
    if not chunk:
      break
    if truncated:
      continue
    remaining = _LOG_MAX_BYTES - written
    log_file.write(chunk[:remaining])
    log_file.flush()
    written += min(remaining, len(chunk))
    if len(chunk) > remaining:
      truncated = True
      log_file.write(b"\n...build log truncated...\n")
      log_file.flush()


class _OutOfRoom(Exception):
  """Less than the free-space reserve was left during a shared build."""


def _disk_has_room() -> bool:
  return project_member_storage.has_room_for(0)


async def _watched(work: Any, *, watch_disk: bool) -> Any:
  """Await ``work``; with ``watch_disk``, raise ``_OutOfRoom`` (and cancel
  it) once less than the free-space reserve is left."""
  task = asyncio.ensure_future(work)
  try:
    while watch_disk:
      done, _pending = await asyncio.wait({task}, timeout=_ROOM_CHECK_SECS)
      if done:
        break
      if not await asyncio.to_thread(_disk_has_room):
        raise _OutOfRoom
    return await task
  finally:
    if not task.done():
      task.cancel()
      await asyncio.gather(task, return_exceptions=True)


async def _run_provider_script(
  *, script: Path, app_source: Path, project_id: str, root: Path, source: str,
  output_dir: Path, artifact_id: str, log_path: Path, confined: bool = False,
) -> None:
  """Run one manifest-reviewed on-demand app job for a Project artifact.

  A confined project's build (``confined``) runs in a room instead
  (``_room_command``): a member, or a member's agent, may have written the
  code it runs."""
  if not (
    await asyncio.to_thread(_rooms_available) if confined
    else build_confinement.available()
  ):
    # Fail closed: collaborator-authored source never builds unconfined.
    _write_log(log_path, "")
    raise RuntimeError(build_confinement.UNAVAILABLE_MESSAGE)
  env = _provider_script_env(
    root=root, source=source, output_dir=output_dir, artifact_id=artifact_id,
  )
  if output_dir.exists():
    shutil.rmtree(output_dir)
  output_dir.mkdir(parents=True, exist_ok=True)
  from app.config import get_settings

  # The build's own cache, one per project: never the server user's cache, and
  # never shared, so one project's build cannot change what another one reads.
  cache = Path(get_settings().data_dir) / "run" / "project-build-cache" / project_id
  cache.mkdir(parents=True, exist_ok=True)
  build_tmp = Path(tempfile.mkdtemp(prefix="mobius-build-"))
  env.update({
    "TMPDIR": str(build_tmp), "TMP": str(build_tmp), "TEMP": str(build_tmp),
    "XDG_CACHE_HOME": str(cache), "TECTONIC_CACHE_DIR": str(cache / "tectonic"),
  })
  # The server's own Python environment (a virtualenv outside /usr in CI or
  # development) stays readable so builders can run python3 from PATH.
  read_only = [root, app_source, *{Path(sys.prefix), Path(sys.base_prefix)}]
  # The staging directory's private wrapper, not ``artifacts/<id>``: the
  # unconfined server later reads and writes there, so a link the build
  # could plant beside ``output`` or ``build.log`` would redirect it.
  read_write = [output_dir.parent, cache, build_tmp]
  try:
    if confined:
      cmd = await asyncio.to_thread(
        _room_command, ["bash", str(script)], env=env, root=root,
        read_only=read_only, read_write=read_write, home=build_tmp,
      )
    else:
      cmd = build_confinement.confined_command(
        ["bash", str(script)], read_only=read_only, read_write=read_write,
      )
    await _run_confined(
      cmd, script=script, root=root, env=env, log_path=log_path, watch_disk=confined,
    )
  finally:
    shutil.rmtree(build_tmp, ignore_errors=True)


@functools.cache
def _rooms_available() -> bool:
  """Whether this host can build agent rooms; only its own answer is cached."""
  try:
    answer = subprocess.run(
      [sys.executable, "-I", str(FENCE_SCRIPT), "--check"],
      stdin=subprocess.DEVNULL, capture_output=True, text=True, check=True, timeout=10,
    )
    available = json.loads(answer.stdout).get("available")
  except (OSError, subprocess.SubprocessError, ValueError, AttributeError) as exc:
    raise RuntimeError("Möbius could not check whether this host can confine builds.") from exc
  return available is True


def _room_command(
  cmd: list[str], *, env: dict[str, str], root: Path, read_only: list[Path],
  read_write: list[Path], home: Path,
) -> list[str]:
  """``cmd`` in an agent room (``scripts/mobius_fence.py``) with the guest
  limits: the folders above, and only the download exit (``egress_proxy``) as
  its network, which public HTTPS sites reach. Adds what it needs to ``env``.
  The room also cannot signal or inspect the server, which the Landlock
  allow-list of other builds (``build_confinement``) does not prevent."""
  from app import egress_proxy

  host, port = egress_proxy.address()
  proxy = f"http://{host}:{port}"
  env.update({"HTTPS_PROXY": proxy, "https_proxy": proxy})
  room = [
    sys.executable, "-I", str(FENCE_SCRIPT), "--home", str(home), "--tmp", str(home),
    "--cwd", str(root), "--door", f"{host}:{port}", "--guest-limits",
  ]
  for path in read_only:
    room += ["--ro", str(path)]
  for path in read_write:
    room += ["--rw", str(path)]
  # The fence keeps only its own basics: the safe names it lacks would be
  # dropped, and without XDG_CACHE_HOME every build would refetch into a
  # temporary home instead of the project's mounted cache.
  kept = (set(env) - _SAFE_SCRIPT_ENV_KEYS) | (set(env) & {"XDG_CACHE_HOME"})
  for name in sorted(kept):
    room += ["--keep-env", name]
  return [*room, "--", *cmd]


async def _run_confined(
  cmd: list[str], *, script: Path, root: Path, env: dict[str, str], log_path: Path,
  watch_disk: bool = False,
) -> None:
  with open(log_path, "wb") as log_file:
    log_file.write(f"$ {script.name}\n".encode())
    log_file.flush()
    proc = await asyncio.create_subprocess_exec(
      *cmd,
      cwd=str(root),
      env=env,
      stdout=asyncio.subprocess.PIPE,
      stderr=asyncio.subprocess.STDOUT,
      # Its own process group, so a stopped build leaves nothing running.
      start_new_session=True,
    )
    try:
      async with asyncio.timeout(_BUILD_TIMEOUT_SECS):
        await _watched(_drain_to_log(proc.stdout, log_file), watch_disk=watch_disk)
        await _watched(proc.wait(), watch_disk=watch_disk)
    except asyncio.TimeoutError:
      await _stop(proc)
      raise RuntimeError(
        f"project builder timed out after {_BUILD_TIMEOUT_SECS}s",
      )
    except _OutOfRoom:
      await _stop(proc)
      raise RuntimeError(LOW_DISK_BUILD) from None
    except (asyncio.CancelledError, OSError):
      await _stop(proc)
      raise
  if proc.returncode:
    raise RuntimeError(f"project builder exited with status {proc.returncode}")


async def _stop(proc: asyncio.subprocess.Process) -> None:
  with contextlib.suppress(ProcessLookupError):
    os.killpg(proc.pid, signal.SIGKILL)
  # Nothing is logged after a stop, so close our end of the output pipe
  # instead of waiting for its EOF: a process that left the group can hold
  # the pipe open, and after a failed log write it may be full. ``wait()``
  # only returns once every pipe is closed.
  output = proc._transport.get_pipe_transport(1)
  if output is not None:
    output.close()
  await proc.wait()


def _provider_script_env(
  *, root: Path, source: str, output_dir: Path, artifact_id: str,
) -> dict[str, str]:
  """Build the least-privilege environment for an app artifact script."""
  env = {
    key: value for key, value in os.environ.items()
    if key in _SAFE_SCRIPT_ENV_KEYS
  }
  env.update({
    "PROJECT_ROOT": str(root),
    "PROJECT_SOURCE": source,
    "PROJECT_OUTPUT_DIR": str(output_dir),
    "PROJECT_ARTIFACT_ID": artifact_id,
  })
  return env


def _copy_project_sources(
  root: Path, output_dir: Path, *, excluded_dirs: frozenset[str] = frozenset(), room: int | None = None,
) -> int:
  """Copy preview assets without repository metadata, prior outputs, symlink
  targets or anything the project's ``.gitignore`` leaves out.

  The output is served to everyone who may open the result, members
  included, so a git-ignored folder (a project's held-back answers, local
  secrets) must never ride along into it. With ``room``, a file that would
  take the copy past that many bytes stops it before it is written.
  """
  from app.project_scan import IgnoreRules

  rules = IgnoreRules.for_root(root)
  left = room

  def take(source) -> None:
    nonlocal left
    if left is not None:
      left -= os.lstat(source).st_size
      if left < 0:
        raise RuntimeError(LOW_DISK_BUILD)

  def copy(source, dest, *, follow_symlinks=True):
    take(source)
    return shutil.copy2(source, dest, follow_symlinks=follow_symlinks)

  def ignored(path: Path) -> bool:
    rel = path.relative_to(root).as_posix()
    # ``ignores`` treats every part but the last as a folder, so a folder is
    # asked about through a child path.
    return rules.ignores(f"{rel}/-" if path.is_dir() else rel)

  if output_dir.exists():
    shutil.rmtree(output_dir)
  output_dir.mkdir(parents=True, exist_ok=True)
  copied = 0
  for child in sorted(root.iterdir(), key=lambda p: p.name):
    if (
      child.name == "artifacts"
      or child.name in excluded_dirs
      or child.name in workspace_files.GIT_METADATA_NAMES
      or child.is_symlink()
      or ignored(child)
    ):
      continue
    dest = output_dir / child.name
    if child.is_dir():
      shutil.copytree(
        child,
        dest,
        symlinks=True,
        copy_function=copy,
        ignore=lambda directory, names: [
          name for name in names
          if (
            name in workspace_files.GIT_METADATA_NAMES
            or name in excluded_dirs
            or (Path(directory) / name).is_symlink()
            or ignored(Path(directory) / name)
          )
        ],
      )
    else:
      take(child)
      shutil.copyfile(child, dest, follow_symlinks=False)
    copied += 1
  return copied


async def build_app(
  *, root: Path, source: str, output_dir: Path, log_path: Path, room: int | None = None,
) -> None:
  """Build an inert app-source preview with the same compiler as installed
  apps. ``room``: the bytes its copy of the project may take (a shared
  project's build, held to the free-space reserve)."""
  from app.compiler import CompileError, compile_jsx

  copied = _copy_project_sources(root, output_dir, excluded_dirs=frozenset({"node_modules"}), room=room)
  _write_log(log_path, f"Building App: copied {copied} source entries for preview.\n")
  # Compile from the confined copy, never from a symlink back into owner data.
  fd, entry_name = tempfile.mkstemp(prefix="mobius-preview-", suffix=".jsx", dir=output_dir)
  os.close(fd)
  entry = Path(entry_name)
  entry.write_text(
    "import React from 'react';\n"
    "import { createRoot } from 'react-dom/client';\n"
    f"import App from {json.dumps('./' + source)};\n"
    "createRoot(document.getElementById('root')).render(React.createElement(App, "
    "{appId: 'project-preview'}));\nexport default App;\n",
    encoding="utf-8",
  )
  bundle = entry.with_suffix(".js")
  try:
    await compile_jsx(
      entry.read_text(), out_path=bundle, source_path=entry,
      source_root=output_dir,
    )
    code = re.sub(r"</script", r"<\\/script", bundle.read_text(), flags=re.IGNORECASE)
    (output_dir / "index.html").write_text(
      '<!doctype html><html lang="en"><meta charset="utf-8">'
      '<meta name="viewport" content="width=device-width,initial-scale=1">'
      '<title>App preview</title><div id="root"></div>'
      f'<script type="module">{code}</script></html>', encoding="utf-8",
    )
    _append_log(log_path, "App preview compiled with the platform app compiler.\n")
  except CompileError as exc:
    _append_log(log_path, strip_terminal_noise(exc.stderr) + "\n")
    raise
  finally:
    entry.unlink(missing_ok=True)
    bundle.unlink(missing_ok=True)


BUILDERS: dict[str, Callable[..., Any]] = {
  "app": build_app,
}


def _publish_build_event(project_id: str, artifact_id: str, status: str) -> None:
  """Broadcast an artifact build status change on the system broadcast.

  Modeled on the real system-broadcast payloads already published from
  ``routes/projects.py`` (``project_deleted`` / ``project_recovered`` —
  ``{type, projectId, ...}``) and ``routes/notify.py``'s ``build_phase``
  (``{type, ..., ts}``). The open workspace subscribes to the system broadcast,
  so build status reaches it regardless of which view is active — no polling.
  """
  from app.broadcast import get_system_broadcast

  try:
    get_system_broadcast().publish({
      "type": "project_artifact_build",
      "projectId": str(project_id),
      "artifactId": str(artifact_id),
      "status": status,
      "ts": int(time.time() * 1000),
    })
  except Exception:
    # A broadcast failure must never fail the build it is only reporting on.
    log.warning("Could not publish build event for %s/%s", project_id, artifact_id)
  # Members following the project from their own Möbius see it too.
  from app import project_feed
  project_feed.touch(project_id, "results")


def _open_build_target(root: Path, artifact_id: str) -> tuple[int, int]:
  """Hold ``artifacts/<id>`` and a new ``build.log`` inside it for one build.

  Whatever holds the log name is removed and the file is created exclusively,
  so a link or hard link left there is never written through.
  """
  artifact_fd = open_project_dir(root, "artifacts", artifact_id, create=True)
  try:
    try:
      os.unlink("build.log", dir_fd=artifact_fd)
    except FileNotFoundError:
      pass
    log_fd = os.open(
      "build.log", os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC, 0o666,
      dir_fd=artifact_fd,
    )
  except BaseException:
    os.close(artifact_fd)
    raise
  return artifact_fd, log_fd


def _new_build_dir() -> Path:
  """A private directory to stage one build in, outside every project tree.

  Builders write their output by path, so staging where project members can
  plant links would let a link redirect those writes. It lives in the data
  volume's runtime area so publication is a rename into the artifact directory.
  """
  from app.config import get_settings

  parent = Path(get_settings().data_dir) / "run" / "project-builds"
  parent.mkdir(parents=True, exist_ok=True)
  return Path(tempfile.mkdtemp(prefix="build-", dir=parent))


def _publish_build_output(staged: Path, artifact_fd: int) -> None:
  """Replace a complete Creation, restoring its previous files if publication fails.

  Names are resolved in the held ``artifacts/<id>`` directory and renames
  move a link itself, so a link swapped in here is replaced, never followed.
  """
  def exists(name: str) -> bool:
    try:
      os.stat(name, dir_fd=artifact_fd, follow_symlinks=False)
    except FileNotFoundError:
      return False
    return True

  def move(source: str, target: str) -> None:
    os.rename(source, target, src_dir_fd=artifact_fd, dst_dir_fd=artifact_fd)

  # A prior process may have stopped between these two directory renames.
  if exists("output-previous") and not exists("output"):
    move("output-previous", "output")
  else:
    remove_entry(artifact_fd, "output-previous")
  if exists("output"):
    move("output", "output-previous")
  try:
    os.rename(staged, "output", dst_dir_fd=artifact_fd)
  except OSError:
    if exists("output-previous") and not exists("output"):
      move("output-previous", "output")
    raise
  try:
    remove_entry(artifact_fd, "output-previous")
  except OSError:
    # The new output is already served. The next build retries cleanup
    # before moving it aside.
    log.warning("Could not remove previous build output", exc_info=True)


async def run_build(project_id: str, artifact_id: str) -> None:
  """Run one artifact build under the per-project build lock.

  Sets ``building``, runs the builder, then records ``ok``/``error`` with the
  elapsed duration, broadcasting each transition. Holding the lock across the
  whole build enforces one build per project. All errors (unknown builder,
  missing source, builder failure) resolve to ``error`` with a log line rather
  than propagating — the task is fire-and-forget.
  """
  from app.fs_locks import project_build_lock

  async with project_build_lock(project_id):
    context = _build_context(project_id, artifact_id)
    if context is None:
      # The project or artifact vanished between scheduling and running.
      return
    root, builder_name, source, artifact_type, app_source, confined = context

    started = time.monotonic()
    # Taken before the builder reads the tree, so an edit made during the
    # build leaves the new output marked out of date.
    built_fingerprint = await asyncio.to_thread(source_fingerprint, root)  # unsettled: read-only (source file metadata)
    _write_status(project_id, artifact_id, status="building", duration_ms=None)
    _publish_build_event(project_id, artifact_id, "building")

    try:
      artifact_fd, log_fd = _open_build_target(root, artifact_id)
    except OSError:
      # Never write a log or publish through a link out of the project.
      log.warning(
        "Refusing to build %s/%s: its folder is not a plain directory",
        project_id, artifact_id,
      )
      _write_status(project_id, artifact_id, status="error", duration_ms=None)
      _publish_build_event(project_id, artifact_id, "error")
      return
    # Every log write reopens the held inode, whatever the name now points to.
    log_path = Path(f"/proc/self/fd/{log_fd}")
    status = "error"
    build_dir = None
    moved = None
    try:
      source_path = (root / source).resolve() if source else None
      if (
        not source
        or source_path is None
        or not source_path.is_relative_to(root)
        or source_path.is_symlink()
        or not source_path.is_file()
      ):
        _write_log(log_path, f"Source file is missing: {source or '(none)'}\n")
      else:
        if confined and not await asyncio.to_thread(_disk_has_room):  # unsettled: read-only (free disk space)
          raise RuntimeError(LOW_DISK_BUILD)
        build_dir = _new_build_dir()
        staged = build_dir / "output"
        staged.mkdir()
        script_rel = artifact_type.get("script")
        if script_rel:
          script = (app_source / script_rel).resolve() if app_source else None
          if (
            script is None
            or app_source is None
            or not script.is_relative_to(app_source)
            or not script.is_file()
            or script.is_symlink()
          ):
            raise RuntimeError("artifact provider is unavailable")
          await _run_provider_script(
            script=script,
            app_source=app_source,
            project_id=project_id,
            root=root,
            source=source,
            output_dir=staged,
            artifact_id=artifact_id,
            log_path=log_path,
            confined=confined,
          )
        else:
          builder = BUILDERS.get(builder_name)
          if builder is None:
            raise RuntimeError(f"unknown builder: {builder_name}")
          # A shared project's in-process build writes no more than the room
          # above the reserve (``project_member_storage``); the checks
          # around it stay as a second line.
          bounded = {}
          if confined:
            bounded["room"] = await asyncio.to_thread(project_member_storage.room_above_reserve)  # unsettled: read-only (free disk space)
          await builder(
            root=root, source=source, output_dir=staged, log_path=log_path, **bounded,
          )
        # A process the build left running keeps its write grant on the
        # wrapper, so it could swap ``output`` for a link after any check made
        # there. Move the output out of the wrapper first (a link moves as the
        # link); the confined build cannot write where it lands.
        moved = build_dir.with_name(f"{build_dir.name}-out")
        try:
          staged.rename(moved)
        except FileNotFoundError:
          raise RuntimeError("builder output is not a directory") from None
        if moved.is_symlink() or not moved.is_dir():
          raise RuntimeError("builder output is not a directory")
        entry = output_entry(artifact_type, source)
        if entry is None or not (moved / entry).is_file():
          raise RuntimeError("builder finished without its declared output")
        # Its output is already on the volume: kept only while there is room.
        if confined and not await asyncio.to_thread(_disk_has_room):  # unsettled: read-only (free disk space)
          raise RuntimeError(LOW_DISK_BUILD)
        _publish_build_output(moved, artifact_fd)
        status = "ok"
    except asyncio.CancelledError:
      _append_log(log_path, "\nBuild cancelled.\n")
      duration_ms = int((time.monotonic() - started) * 1000)
      _write_status(project_id, artifact_id, status="error", duration_ms=duration_ms)
      _publish_build_event(project_id, artifact_id, "error")
      raise
    except Exception as exc:
      _append_log(log_path, f"\nBuild failed: {exc}\n")
    finally:
      os.close(log_fd)
      os.close(artifact_fd)
      # A leftover build process may still be writing in the wrapper; a
      # failed cleanup must not skip the final status below.
      if build_dir is not None:
        shutil.rmtree(build_dir, ignore_errors=True)
      if moved is not None and (moved.is_symlink() or moved.exists()):
        if moved.is_symlink() or not moved.is_dir():
          with contextlib.suppress(OSError):
            moved.unlink()
        else:
          shutil.rmtree(moved, ignore_errors=True)

    duration_ms = int((time.monotonic() - started) * 1000)
    _write_status(
      project_id, artifact_id, status=status, duration_ms=duration_ms,
      built_fingerprint=built_fingerprint,
      output_rel=default_output_rel(artifact_id, source, artifact_type) if status == "ok" else None,
    )
  _publish_build_event(project_id, artifact_id, status)


def reset_for_tests() -> None:
  """Drop any live build tasks between tests."""
  _LIVE.clear()
