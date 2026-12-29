"""Routes for per-app and shared file storage.

PUT body shapes:

  1. JSON inner object for `.json` files (`Content-Type:
     application/json`). Body IS the data:
       PUT /api/storage/apps/7/notes.json
       {"title": "hi", "items": [1, 2, 3]}
     Server stringifies and writes `{"title":"hi","items":[1,2,3]}`.

  2. JSON envelope for non-JSON files (`Content-Type:
     application/json`):
       PUT /api/storage/apps/7/notes.txt
       {"content": "plain text body"}
     Server writes the inner string as-is.

  3. Raw text for non-JSON files (`Content-Type: text/*`):
       PUT /api/storage/apps/7/notes.txt
       plain text body
     Server decodes the request body as UTF-8 and writes it directly.

  4. Raw bytes for any path (`Content-Type: application/octet-stream`,
     or any other non-JSON, non-text MIME type):
       PUT /api/storage/apps/7/blob.bin
       <bytes>
     Server writes the bytes directly.

For JSON requests, a body that is exactly `{"content": "<str>"}` is
treated as the envelope; anything else is the inner object and is only
accepted for `.json` paths.
"""

import asyncio
import base64
import datetime
import heapq
import json
import mimetypes
import os
import re
import shutil
import subprocess
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.resource_access import recheck_app_identity
from app import activity, fs_locks, models, providers
from app.config import get_settings
from app.database import get_db
from app import storage_io
from app.settled import run_settled
from app.storage_response import StorageFileResponse
from app.theme import THEME_CSS_LOCK, save_theme_css
from app.storage_io import (
  app_dir_usage,
  atomic_write,
  file_version_token,
  etag_matches,
  delete_content_type,
  delete_content_type_tree,
  move_content_type,
  read_capped_body,
  read_content_type,
  write_content_type,
)
from app.deps import (
  Principal,
  get_current_owner,
  get_current_owner_or_app,
  get_principal,
  is_installation_owner_control,
  reject_cross_site,
)
from app.path_utils import has_overlong_segment, validate_path_within_base
from app.publication import PublicationRecord
from app.routes.app_publication import (
  live_publications_in_folder,
  revoke_publications,
)

router = APIRouter(prefix="/api/storage", tags=["storage"])

_SAFE_RE = re.compile(r"^[\w.\-\/]+$")
_GIT_COMMIT_RE = re.compile(r"^[0-9a-f]{40}$")
_GIT_BLOB_READ_MAX = 8 * 1024 * 1024


_LEVELS = {"none": 0, "read": 1, "write": 2}


# The only /data/shared entries an app token may read. Agents write arbitrary
# files (credentials included) under /data/shared, so apps get an allowlist,
# never a denylist. Shared writes and deletes are owner-only regardless.
_APP_SHARED_READ_ROOTS = frozenset({"skills", "memory", "self-reminders.jsonl"})


def _require_shared_read(
  path: str,
  principal: Principal,
  db: Session,
) -> None:
  """Confine app reads to the allowlisted shared entries.

  Decide on the normalized first segment, the same one ``_resolve`` serves:
  ``./memory/x`` and ``memory/x`` name the same file. ``memory`` additionally
  needs the app's live ``shared_memory`` read contract.
  """
  if principal.app_id is None:
    return
  parts = Path(path).parts
  top = parts[0] if parts else ""
  if top not in _APP_SHARED_READ_ROOTS:
    raise HTTPException(
      status_code=403, detail="Apps cannot read this shared path.",
    )
  if top != "memory":
    return
  app = (
    db.query(models.App)
    .filter(
      models.App.id == principal.app_id,
      models.App.deleted_at.is_(None),
    )
    .first()
  )
  contract = app.capability_contract if app else None
  data = contract.get("data") if isinstance(contract, dict) else None
  level = data.get("shared_memory", "none") if isinstance(data, dict) else "none"
  if _LEVELS.get(level, 0) < _LEVELS["read"]:
    raise HTTPException(
      status_code=403,
      detail="This app did not declare shared-memory read access.",
    )


def _check_cross_app(
  db: Session, principal: Principal, target_app_id: int, mode: str
) -> models.App:
  """Enforces declared cross-app access on /api/storage/apps/{id}/...

  Owner tokens always pass. App tokens accessing their OWN app always
  pass. App tokens accessing a DIFFERENT app pass only when BOTH:
    - the caller's `cross_app_access` permits the mode, AND
    - the target's `share_with_apps` permits the mode.

  Subject-side is the primary check (threat model: "one app is
  compromised; what stops it from ransacking the others"); object-
  side is defense-in-depth.

  mode: 'read' or 'write'.
  """
  # The target app row must exist for any storage access. A SOFT-DELETED
  # (tombstoned) app's row and /data/apps/<id> tree are preserved for recovery.
  # Only an OWNER token may address that preserved storage (owner-owned, useful
  # for recovery). The uninstalled app's own token is already refused at the
  # token layer (deps._enforce_app_scope filters `deleted_at IS NULL` and checks
  # token_nonce); every other app token is refused here, because uninstalling
  # ends the app's sharing. Load the row once up front so every branch below
  # can assume it's real.
  target = (
    db.query(models.App).filter(models.App.id == target_app_id).first()
  )
  if not target:
    raise HTTPException(status_code=404, detail="App not found.")
  if principal.app_id is None:
    return target  # owner token
  if target.deleted_at is not None:
    raise HTTPException(status_code=404, detail="App not found.")
  if principal.app_id == target_app_id:
    return target  # app accessing its own data
  need = _LEVELS[mode]
  caller = (
    db.query(models.App).filter(models.App.id == principal.app_id).first()
  )
  caller_level = _LEVELS.get(
    (caller.cross_app_access or "none").lower() if caller else "none", 0
  )
  if caller_level < need:
    raise HTTPException(
      status_code=403,
      detail=(
        f"This app's cross_app_access is "
        f"'{(caller.cross_app_access if caller else 'none')}' — "
        f"insufficient for {mode}."
      ),
    )
  target_level = _LEVELS.get(
    (target.share_with_apps or "none").lower(), 0
  )
  if target_level < need:
    raise HTTPException(
      status_code=403,
      detail=(
        f"App {target_app_id} share_with_apps is "
        f"'{target.share_with_apps}' — insufficient for {mode}."
      ),
    )
  return target


async def _load_changed_model_choice(app: models.App, data_dir: str, *paths: str) -> None:
  """After a committed change to ``paths``: when one is the file holding the
  owner's chosen models, load it now, which tells open pickers.

  Without this an idle workspace keeps offering the old list until something
  else reads the registry. The anonymous public lane needs no such step: it
  writes only below ``public/``, never the top-level file.
  """
  chosen = providers.chosen_models_file(app.capability_contract)
  if chosen is not None and Path(chosen) in map(Path, paths):
    await providers.refresh_app_model_providers(data_dir, force=True)


# The write/delete core shared by the owner routes and the anonymous public
# lane. Each function runs UNDER the caller's per-app storage lock, after the
# caller has re-verified that the app is still the same one it authorized
# (`recheck_app_identity` / public `_same_live_grant`): the lock is what makes
# the CAS check and the quota computation atomic against a concurrent same-app
# write or an interleaved uninstall.

def check_write_precondition(
  file_path: Path, if_match: str | None, if_none_match: str | None,
) -> int:
  """Reject a directory destination or a failed CAS precondition.

  Returns the destination's current size (0 when absent) so the quota check
  charges an overwrite only for its delta.
  """
  if file_path.is_dir():
    raise HTTPException(status_code=400, detail="Destination is a directory.")
  if if_none_match is not None and if_none_match.strip() == "*":
    if file_path.exists():
      raise HTTPException(status_code=412, detail="Storage precondition failed.")
  elif if_match is not None:
    if not file_path.is_file() or not etag_matches(
      file_version_token(file_path), if_match
    ):
      raise HTTPException(status_code=412, detail="Storage precondition failed.")
  try:
    return file_path.stat().st_size if file_path.is_file() else 0
  except OSError:
    return 0


def commit_write(
  data_dir: str,
  app_id: int,
  path: str,
  file_path: Path,
  content: str | bytes,
  stored_mime: str | None,
  *,
  before_size: int,
) -> str:
  """Quota-check, atomically write, and record the MIME sidecar for one file.

  Returns the written file's version token. `app_dir_usage` re-walks the tree
  on every call so the quota can never drift from a stale counter; the cap is
  read from the module so a test can shrink it.
  """
  base = Path(data_dir) / "apps" / str(app_id)
  new_size = len(
    content.encode("utf-8") if isinstance(content, str) else content
  )
  projected = app_dir_usage(base) - before_size + new_size
  if projected > storage_io.MAX_APP_STORAGE_BYTES:
    raise HTTPException(
      status_code=413,
      detail=(
        "App storage quota exceeded — this write would bring the app "
        f"to {projected} bytes, over the "
        f"{storage_io.MAX_APP_STORAGE_BYTES}-byte per-app limit. Delete "
        "unused files or store large media outside per-app storage."
      ),
    )
  atomic_write(file_path, content)
  version = file_version_token(file_path)
  # Inside the lock so the sidecar can't outlive a racing delete.
  write_content_type(data_dir, Path("apps") / str(app_id), path, stored_mime)
  return version


def remove_file(data_dir: str, app_id: int, path: str, file_path: Path) -> int:
  """Unlink one stored file and its MIME sidecar; returns the freed bytes."""
  if not file_path.exists():
    raise HTTPException(status_code=404, detail="File not found.")
  if not file_path.is_file():
    raise HTTPException(status_code=400, detail="Path is not a file.")
  try:
    deleted_size = file_path.stat().st_size
  except OSError:
    deleted_size = 0
  file_path.unlink()
  # Dropped in lockstep so a later write to the same path with a different
  # type isn't shadowed by the stale stored MIME.
  delete_content_type(data_dir, Path("apps") / str(app_id), path)
  return deleted_size


def _published_projects_in(
  principal: Principal, app_id: int, app_gen: str, base: Path, target: Path,
) -> list[PublicationRecord]:
  """Live public links whose project folder is in ``target``.

  Call under ``app_storage_lock(app_id)``. Moving or deleting such a folder
  takes its link down for good, so it needs the authority the unpublish route
  requires: write access to the folder alone is not enough.
  """
  records = live_publications_in_folder(
    get_settings(), app_id, app_gen, target.relative_to(base.resolve()),
  )
  if records and (
    not is_installation_owner_control(principal)
    or principal.app_id not in (None, app_id)
  ):
    raise HTTPException(
      status_code=403,
      detail=(
        "This project has a public link. Ask the owner to stop sharing it "
        "first."
      ),
    )
  return records


async def _revoke_published_projects(
  app_id: int, app_gen: str, records: list[PublicationRecord],
) -> None:
  """Take the links down before their folder leaves its path, refusing the
  operation while any is still live, so no published page outlives its
  project folder."""
  if records and not await revoke_publications(
    get_settings(), app_id, app_gen, records,
  ):
    raise HTTPException(
      status_code=500,
      detail=(
        "The folder was kept, but some public links in it may already be "
        "down. Try again."
      ),
    )


def _resolve(base: Path, rel: str) -> Path:
  """Returns a path within base, raising 400 on traversal attempts.

  Layers a strict character-set whitelist over the shared
  validate_path_within_base check. The whitelist rejects spaces,
  quotes, control bytes, and other shell-metacharacters before the
  resolution step ever sees them, which keeps mini-app storage paths
  to the same shape (`[\\w.\\-/]+`) the app source and slug contracts use.
  """
  if not _SAFE_RE.match(rel):
    raise HTTPException(status_code=400, detail="Invalid path.")
  if ".." in Path(rel).parts:
    raise HTTPException(status_code=400, detail="Path traversal not allowed.")
  if has_overlong_segment(rel):
    raise HTTPException(status_code=400, detail="A path name is too long.")
  resolved = validate_path_within_base(rel, base)
  # Reject a symlink ANYWHERE in the path. validate_path_within_base resolves
  # symlinks before its containment check, so an in-tree symlink (target also
  # under base) passes containment — yet listings already omit symlinks
  # (_list_entry), so letting read/PUT/DELETE follow one is an inconsistent,
  # surprising policy (a DELETE through a link removes the TARGET, not the
  # link). Walk the literal, unresolved path and reject any existing symlink
  # component so the resolve-based routes match the listing's no-symlink
  # contract. is_symlink() is lstat-based (never follows)
  # and is False for not-yet-created components, so a write that creates new
  # dirs/files is unaffected.
  walk = base
  for part in Path(rel).parts:
    walk = walk / part
    if walk.is_symlink():
      raise HTTPException(
        status_code=400, detail="Symlinks are not allowed in storage paths."
      )
  return resolved


# Text MIME types that are safe to read as UTF-8.
_TEXT_PREFIXES = ("text/", "application/json", "application/xml")

# Text/JSON files at or below this size are read into memory and served inline
# (PlainTextResponse) for low latency; larger ones (and all binaries) stream
# from disk via FileResponse so a big read never buffers whole.
_INLINE_READ_MAX = 256 * 1024

# Listing page size: the default when the caller omits `?limit`, and
# the hard cap so a single request can't be made to walk an unbounded
# directory in one shot.
_LIST_DEFAULT_LIMIT = 100
_LIST_MAX_LIMIT = 500

# Opt-in JSON content on app listings replaces the common list-then-GET-every-
# file fan-out without turning directory enumeration into an unbounded bulk
# read. Only small JSON files are eligible, and the raw bytes included across a
# page share one ceiling. Metadata-only listing remains the default.
_LIST_CONTENT_FILE_MAX = 64 * 1024
_LIST_CONTENT_PAGE_MAX = 1024 * 1024


def _is_listable_dirent(entry: os.DirEntry) -> bool:
  """Whether a directory entry may appear in a listing.

  Mirrors `_list_entry`'s skip rules WITHOUT a stat (the DirEntry's cached
  type answers `is_symlink`; the name answers the whitelist), so the
  paginator can exclude symlinks and unsafe names DURING the scan instead
  of after selecting them — see `_list_directory_page`.
  """
  try:
    if entry.is_symlink():
      return False
  except OSError:
    return False
  return bool(_SAFE_RE.match(entry.name))


def _list_entry(child: Path, prefix: str, mime_override=None) -> dict | None:
  """Builds one listing entry for an immediate child of a directory.

  `prefix` is the request's prefix (relative to the app dir), used to
  compose each entry's `path`. Directories report no size of their own
  (the byte count is the file's; a directory's is meaningless here) and
  no mime_type; files carry both. `modified_at` is ISO-8601 UTC with a
  trailing `Z`, derived from the child's mtime.

  `mime_override`, when given, is called with the entry's scope-relative
  path and returns the stored sidecar MIME (or None). A stored type wins
  over the filename guess so a listing reports the same type a read would
  serve — chiefly for extensionless or custom-MIME blobs.

  Returns None for any child the listing must not surface, so the caller
  filters it out: a symlink (following it with stat() could leak the
  mtime/size of a target outside the storage tree, and a read of that
  path is rejected anyway), a name the read/PUT whitelist rejects (so
  every listed entry round-trips back through get()/put()), or one that
  can't be stat'd (e.g. a dangling link). One bad dirent never 500s the
  whole listing.
  """
  if child.is_symlink() or not _SAFE_RE.match(child.name):
    return None
  try:
    stat = child.stat()
  except OSError:
    return None
  modified = datetime.datetime.fromtimestamp(
    stat.st_mtime, tz=datetime.timezone.utc
  )
  # Compose the entry's path from the request prefix so the caller can
  # round-trip it straight back into a storage read without
  # reconstructing the join itself.
  rel = f"{prefix.rstrip('/')}/{child.name}" if prefix else child.name
  is_dir = child.is_dir()
  entry = {
    "name": child.name,
    "path": rel,
    "type": "directory" if is_dir else "file",
    "size": 0 if is_dir else stat.st_size,
    "modified_at": modified.isoformat().replace("+00:00", "Z"),
  }
  if not is_dir:
    stored = mime_override(rel) if mime_override else None
    entry["mime_type"] = stored or mimetypes.guess_type(child.name)[0]
  return entry


def _decode_cursor(cursor: str | None) -> str | None:
  """Decodes the opaque pagination cursor back to the last-seen name.

  The cursor is just the base64 of the last entry's `name` from the
  previous page; an unparseable cursor is treated as no cursor (start
  from the top) rather than an error, so a stale or hand-edited cursor
  degrades to a fresh listing instead of a 400.
  """
  if not cursor:
    return None
  try:
    return base64.urlsafe_b64decode(cursor.encode("ascii")).decode("utf-8")
  except Exception:
    return None


def _encode_cursor(name: str) -> str:
  """Encodes a last-seen name into the opaque next-page cursor."""
  return base64.urlsafe_b64encode(name.encode("utf-8")).decode("ascii")


def _list_directory_page(
  dir_path: Path, prefix: str, limit: int, cursor: str | None,
  mime_override=None,
) -> tuple[list[dict], str | None]:
  """Returns one keyset page `(entries, next_cursor)` of a directory.

  Shared by the app and shared listing routes so both enforce the SAME
  contract: symlinks and names that can't round-trip
  through `_resolve` are excluded (a listing never advertises a child a
  read/PUT would reject), one un-stat-able dirent drops out instead of
  500-ing the page, and pagination is identical.

  Selection uses a bounded heap: the smallest `limit`+1 VALID child names
  strictly greater than the decoded cursor, walked in O(n log limit) time
  and O(limit) memory — it never materializes or sorts the whole directory
  per page, so a large directory can't be turned into a repeated expensive
  full scan. Validity (not a symlink, name passes the
  whitelist) is checked DURING the scan, so excluded entries don't consume
  page slots — a page returns `limit` real entries and the cursor advances
  past the skipped ones, rather than selecting raw dirents and filtering
  after (which produced short/empty pages while valid entries remained
  further along — Codex review #5). `limit` is clamped to `_LIST_MAX_LIMIT`.
  """
  limit = max(1, min(limit, _LIST_MAX_LIMIT))
  after = _decode_cursor(cursor)
  # Missing directories are normal, but a failed read is not proof of an
  # empty directory: callers persist successful listings for offline use.
  try:
    try:
      scan = os.scandir(dir_path)
    except (FileNotFoundError, NotADirectoryError):
      return [], None
    with scan:
      # Filter to listable entries (cheap: dirent type cache + name regex, no
      # stat) BEFORE selection, so symlinks/unsafe names never occupy a page
      # slot. nsmallest then keeps only limit+1 in a heap → O(limit) memory
      # even for a directory of millions; the +1 tells us a next page exists
      # without a second pass.
      candidates = (
        Path(e.path) for e in scan
        if (after is None or e.name > after) and _is_listable_dirent(e)
      )
      page_plus = heapq.nsmallest(limit + 1, candidates, key=lambda c: c.name)
  except OSError as exc:
    raise HTTPException(status_code=503, detail="Directory listing unavailable.") from exc
  has_more = len(page_plus) > limit
  page = page_plus[:limit]
  # _list_entry still runs (it does the stat for size/mtime and re-checks the
  # same predicates); a dirent that vanished between scan and stat drops out.
  entries = [
    e for e in (_list_entry(c, prefix, mime_override) for c in page) if e
  ]
  next_cursor = _encode_cursor(page[-1].name) if has_more and page else None
  return entries, next_cursor


def _with_json_listing_content(
  entries: list[dict], next_cursor: str | None, base: Path,
) -> tuple[list[dict], str | None]:
  """Adds parsed ``content`` to eligible JSON entries; returns the page.

  Every candidate is resolved again through the storage path guard, so a
  listing can never make a symlink readable. Oversized files, invalid JSON,
  and files that changed type/size after the directory scan remain
  metadata-only; callers can fall back to an ordinary ``get`` for those
  exceptional entries.

  The aggregate byte budget ENDS the page instead of silently stripping
  content from later eligible entries: when the next small JSON file would
  not fit, the page stops before it and ``next_cursor`` resumes there. So a
  caller may ask for a full-size page and still receive every eligible body
  — a large collection costs a handful of budget-sized requests rather than
  many tiny ones, each of which rescans the directory. Every page reads at
  least one candidate, so pagination always advances.
  """
  # This is an I/O budget, not merely a response-size budget. Invalid JSON
  # must consume it too; otherwise a page of 500 malformed 64 KiB files could
  # still force ~32 MiB of reads before returning no content at all.
  read_bytes = 0
  for index, entry in enumerate(entries):
    if (
      entry.get("type") != "file"
      or not str(entry.get("name", "")).endswith(".json")
      or entry.get("size", _LIST_CONTENT_FILE_MAX + 1)
         > _LIST_CONTENT_FILE_MAX
    ):
      continue
    try:
      file_path = _resolve(base, entry["path"])
      if not file_path.is_file():
        continue
      size = file_path.stat().st_size
      if size > _LIST_CONTENT_FILE_MAX:
        continue
      remaining = _LIST_CONTENT_PAGE_MAX - read_bytes
      if size > remaining and index > 0:
        # Budget spent: this body belongs to the next page.
        return entries[:index], _encode_cursor(entries[index - 1]["name"])
      # Read one byte beyond the stat'd size when the page budget permits, so
      # a file that grows during the scan is detected without an unbounded
      # read_bytes() allocation. The page budget remains a strict ceiling.
      cap = min(_LIST_CONTENT_FILE_MAX + 1, remaining, size + 1)
      with file_path.open("rb") as stream:
        raw = stream.read(cap)
      read_bytes += len(raw)
      if len(raw) != size:
        continue
      content = json.loads(raw)
      # Python accepts non-finite numbers and escaped lone surrogates that
      # the HTTP JSON response cannot emit. Isolate them like malformed JSON,
      # rather than letting one raw file break the whole listing page.
      json.dumps(content, ensure_ascii=False, allow_nan=False).encode("utf-8")
      entry["content"] = content
    except (HTTPException, OSError, UnicodeError, ValueError,
            RecursionError):
      # RecursionError (deeply nested content) is a RuntimeError, so without it
      # a list-with-content read would 500 instead of just skipping the entry.
      continue
  return entries, next_cursor


def _serve_file(file_path: Path, stored_mime: str | None = None):
  """Serve a file with the right content type, STREAMING large reads.

  Binary types and any file past the inline threshold are served via
  FileResponse, which streams from disk (no in-process buffer). Only small
  text/JSON is read into memory (PlainTextResponse) so the common small-doc
  read stays inline + low-latency. This bounds the per-read memory to the
  threshold rather than the full file size — a 50 MB doc no longer buffers
  whole on the memory-tight host.

  `stored_mime` (from the MIME sidecar) OVERRIDES the filename guess when
  present — that's how a cold read of an extensionless or custom-MIME blob
  serves the type the app declared instead of `text/plain`. The text/binary
  branch decision uses the effective type so a sidecar marking a file as,
  say, `image/png` streams it as binary even if the name looks text-y.
  """
  mime = stored_mime or mimetypes.guess_type(file_path.name)[0]
  is_text = mime is None or mime.startswith(tuple(_TEXT_PREFIXES))
  if not is_text:
    return StorageFileResponse(file_path, media_type=mime)
  try:
    with file_path.open("rb") as source:
      source_stat = os.fstat(source.fileno())
      if source_stat.st_size > _INLINE_READ_MAX:
        raw = None
      else:
        raw = source.read(_INLINE_READ_MAX + 1)
    if raw is not None and len(raw) <= _INLINE_READ_MAX:
      return PlainTextResponse(
        raw.decode("utf-8"), media_type=(mime or "text/plain"),
        headers={"etag": file_version_token(file_path, stat_result=source_stat)},
      )
  except (FileNotFoundError, IsADirectoryError):
    raise HTTPException(status_code=404, detail="File not found.")
  except UnicodeDecodeError:
    pass
  return StorageFileResponse(
    file_path, media_type=(mime or "application/octet-stream"),
  )


def _git_read_env() -> dict[str, str]:
  """Minimal deterministic environment for read-only Git object commands."""
  return {
    "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
    "LANG": "C.UTF-8",
    "LC_ALL": "C.UTF-8",
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_CONFIG_GLOBAL": "/dev/null",
    "GIT_NO_REPLACE_OBJECTS": "1",
    "HOME": "/nonexistent",
  }


def _git_read(
  repo: Path, *args: str, timeout: int = 10,
) -> subprocess.CompletedProcess:
  return subprocess.run(
    [
      "git", "--no-pager", f"--git-dir={repo / '.git'}",
      f"--work-tree={repo}", *args,
    ],
    env=_git_read_env(), capture_output=True, timeout=timeout,
  )


def _is_envelope(body) -> bool:
  """True iff body is the legacy `{"content": "<string>"}` shape."""
  return (
    isinstance(body, dict)
    and set(body.keys()) == {"content"}
    and isinstance(body["content"], str)
  )


async def _decode_write_body(
  request: Request, file_path: Path
) -> tuple[str | bytes, str | None]:
  """Decodes a PUT body into `(content, stored_mime)`.

  `content` is the text or bytes to write; `stored_mime` is the
  Content-Type to record in the MIME sidecar, or None to record none
  (clearing any prior sidecar). Only a raw-bytes write carries a
  stored_mime — that's the case where the served type must come from the
  app's declared `setBlob` Content-Type rather than the filename guess
  (an extensionless or custom-MIME blob). Text and JSON writes leave it
  None: their type is recovered from the extension (`text/plain`,
  `application/json`), so a sidecar would only add a stale override.

  Accepts JSON inner objects for `.json` files, the legacy JSON
  envelope for text files, raw text for non-JSON files, and raw bytes
  for any path.
  """
  raw = await read_capped_body(request)
  content_type = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
  is_json_path = file_path.suffix.lower() == ".json"

  if content_type != "application/json":
    if content_type.startswith("text/"):
      if is_json_path:
        raise HTTPException(
          status_code=415,
          detail="Raw text writes are only accepted for non-JSON paths.",
        )
      try:
        return raw.decode("utf-8"), None
      except UnicodeDecodeError:
        raise HTTPException(
          status_code=400,
          detail="Text storage writes must be valid UTF-8.",
        )
    # Raw bytes: keep the declared MIME so a cold read serves the app's
    # type. A blank content-type records nothing (read falls back to the
    # extension guess).
    return raw, (content_type or None)

  try:
    body = json.loads(raw)
  except json.JSONDecodeError:
    raise HTTPException(status_code=400, detail="Invalid JSON body.")
  except RecursionError:
    # Deeply nested input exhausts the decoder's stack. RecursionError is a
    # RuntimeError, so without this it escapes as an unhandled 500 instead of
    # the 400 that every other malformed body gets.
    raise HTTPException(
      status_code=400, detail="JSON body is nested too deeply.",
    )

  # For .json paths the body IS the document — never sniff for the
  # legacy envelope. Otherwise a mini-app that legitimately stores
  # `{"content": "..."}` (single-field forms, markdown notes, etc.)
  # gets silently unwrapped: the file ends up containing the raw
  # string instead of the JSON object, and the next read returns a
  # string where the app expected a dict. The envelope shape is only
  # meaningful when the path is non-JSON (the envelope was added so
  # text files could be PUT via a JSON body, not the other way).
  if is_json_path:
    return json.dumps(body, ensure_ascii=False), None

  if _is_envelope(body):
    return body["content"], None

  raise HTTPException(
    status_code=400,
    detail=(
      "Non-JSON paths require an envelope body: "
      "{\"content\": \"<text>\"}."
    ),
  )


@router.get("/apps/{app_id}/{path:path}")
def read_app_file(
  app_id: int,
  path: str,
  db: Session = Depends(get_db),
  principal: Principal = Depends(get_principal),
):
  """Returns a file from an app's data directory."""
  _check_cross_app(db, principal, app_id, mode="read")
  data_dir = get_settings().data_dir
  base = Path(data_dir) / "apps" / str(app_id)
  file_path = _resolve(base, path)
  # is_file() (not exists()) so a directory path 404s cleanly instead of
  # reaching _serve_file, which would try to read a directory and 500
  #.
  if not file_path.is_file():
    raise HTTPException(status_code=404, detail="File not found.")
  stored = read_content_type(data_dir, Path("apps") / str(app_id), path)
  response = _serve_file(file_path, stored)
  # One URL must have one validator. Large files are streamed by FileResponse,
  # which otherwise supplies its own transport ETag while small inline reads do
  # not. A browser may cache that plain-read ETag and later reuse it for a CAS
  # read of the same URL, producing an If-Match token the storage route can
  # never accept. Always expose the canonical storage version and keep mutable
  # private app data out of the browser HTTP cache; the app runtime owns its
  # explicit offline/read-through cache.
  response.headers["Cache-Control"] = "no-store"
  return response


class _MoveBody(BaseModel):
  """Source + destination relative paths for a storage move/rename."""

  # `from` is a Python keyword, so the field is `from_path` with the wire
  # alias `from` (the FileExplorer sends `{from, to}`).
  from_path: str
  to: str

  model_config = {"populate_by_name": True}

  def __init__(self, **data):
    if "from" in data and "from_path" not in data:
      data["from_path"] = data.pop("from")
    super().__init__(**data)


@router.post(
  "/apps/{app_id}/move",
  status_code=204,
  dependencies=[Depends(reject_cross_site)],
)
async def move_app_file(
  app_id: int,
  body: _MoveBody,
  db: Session = Depends(get_db),
  principal: Principal = Depends(get_principal),
):
  """Moves (renames) a file or directory within an app's storage tree.

  Both `from` and `to` go through the same hardened `_resolve` every other
  storage path does — the character whitelist, the `..` traversal reject,
  the absolute-path / out-of-tree containment check, and the no-symlink-
  component rule — so a move can neither read nor write outside the app's
  own `/data/apps/<id>` dir. Serialized under the per-app storage lock and
  re-verified against the app's `token_nonce` (the same uninstall / freed-
  id-reuse defense `write_app_file` uses), since a move that paused could
  otherwise land in a replacement app's tree.

  Parent directories of the destination are created as needed (a move INTO
  a new folder is a normal FileExplorer action). An existing destination is
  rejected with 409 rather than silently overwritten — the FileExplorer
  asks before clobbering.
  """
  app = _check_cross_app(db, principal, app_id, mode="write")
  expected_nonce = app.token_nonce
  data_dir = get_settings().data_dir
  base = Path(data_dir) / "apps" / str(app_id)
  src = _resolve(base, body.from_path)
  dst = _resolve(base, body.to)
  async with fs_locks.app_storage_lock(app_id):
    recheck_app_identity(db, app_id, expected_nonce)
    if not src.exists():
      raise HTTPException(status_code=404, detail="Source not found.")
    if dst.exists():
      raise HTTPException(status_code=409, detail="Destination already exists.")
    if src in dst.parents:
      raise HTTPException(
        status_code=400, detail="Cannot move a folder into itself.",
      )
    published = _published_projects_in(principal, app_id, expected_nonce, base, src)
    # The last check on the destination runs before the links go down, so a
    # refused move keeps them.
    storage_io.make_parent_folders(dst)
    await _revoke_published_projects(app_id, expected_nonce, published)
    shutil.move(str(src), str(dst))
    # Carry the MIME sidecar(s) to the new path so the moved bytes keep their
    # stored type, and the old path keeps no stale sidecar.
    move_content_type(
      data_dir, Path("apps") / str(app_id), body.from_path, body.to
    )
  await _load_changed_model_choice(app, data_dir, body.from_path, body.to)
  if activity.should_emit_storage_write(app_id, body.to):
    activity.log_event(
      "storage_write", app_id=app_id, path=body.to, size_delta=0
    )
  return Response(status_code=204)


# Registered BEFORE the catch-all `delete_app_file` so a `DELETE
# /apps/{id}/folder/<path>` matches this recursive-folder route rather than
# being swallowed by the single-file `{path:path}` catch-all (FastAPI
# resolves DELETE routes in registration order, and both share the method).
@router.delete(
  "/apps/{app_id}/folder/{path:path}",
  status_code=204,
  dependencies=[Depends(reject_cross_site)],
)
async def delete_app_folder(
  app_id: int,
  path: str,
  db: Session = Depends(get_db),
  principal: Principal = Depends(get_principal),
):
  """Recursively deletes a directory (and its contents) from an app's tree.

  The per-file `DELETE /apps/{id}/{path}` route only removes a single file;
  the FileExplorer also needs to drop a whole folder. The path goes through
  the same `_resolve` hardening (whitelist, `..` reject, containment, no
  symlink component) so the recursive removal can never escape the app's
  own storage dir. Serialized + nonce-rechecked under the per-app lock like
  every other mutating storage route.

  Deleting the app's storage ROOT (an empty path) is rejected — the root is
  the app's own directory, owned by install/uninstall, not a folder the
  FileExplorer may blow away. A missing path 404s; a path that is a FILE
  rather than a directory 400s (use the per-file DELETE for that).
  """
  expected_nonce = _check_cross_app(db, principal, app_id, mode="write").token_nonce
  data_dir = get_settings().data_dir
  base = Path(data_dir) / "apps" / str(app_id)
  target = _resolve(base, path)
  async with fs_locks.app_storage_lock(app_id):
    recheck_app_identity(db, app_id, expected_nonce)
    if target.resolve() == base.resolve():
      raise HTTPException(
        status_code=400, detail="Cannot delete the app storage root."
      )
    if not target.exists():
      raise HTTPException(status_code=404, detail="Folder not found.")
    if not target.is_dir():
      raise HTTPException(
        status_code=400, detail="Path is not a directory."
      )
    published = _published_projects_in(principal, app_id, expected_nonce, base, target)
    await _revoke_published_projects(app_id, expected_nonce, published)
    shutil.rmtree(target)
    # Drop the mirrored sidecar subtree so no stale stored MIME survives a
    # folder removal to shadow a future file recreated at the same path.
    delete_content_type_tree(data_dir, Path("apps") / str(app_id), path)
  if activity.should_emit_storage_write(app_id, path):
    activity.log_event(
      "storage_write", app_id=app_id, path=path, size_delta=0
    )
  return Response(status_code=204)


@router.put(
  "/apps/{app_id}/{path:path}",
  status_code=204,
  dependencies=[Depends(reject_cross_site)],
)
async def write_app_file(
  app_id: int,
  path: str,
  request: Request,
  db: Session = Depends(get_db),
  principal: Principal = Depends(get_principal),
):
  """Writes content to a file in an app's data directory."""
  app = _check_cross_app(db, principal, app_id, mode="write")
  expected_nonce = app.token_nonce
  data_dir = get_settings().data_dir
  base = Path(data_dir) / "apps" / str(app_id)
  file_path = _resolve(base, path)
  content, stored_mime = await _decode_write_body(request, file_path)
  if_match = request.headers.get("if-match")
  if_none_match = request.headers.get("if-none-match")
  wants_cas = if_match is not None or if_none_match is not None
  # Serialize the write against this app's uninstall AND re-verify, under the
  # lock, that this is still the SAME app (its token_nonce is unchanged). A
  # write that paused to read its body could otherwise land after an
  # interleaved uninstall — recreating /data/apps/<id> as an orphan tree, or
  # worse, writing into a DIFFERENT app that reused the freed id (Codex review
  # round-6 #3, round-9 #1). Möbius runs one uvicorn worker, so this in-process
  # lock fully serializes write vs uninstall.
  async with fs_locks.app_storage_lock(app_id):
    recheck_app_identity(db, app_id, expected_nonce)
    before_size = check_write_precondition(file_path, if_match, if_none_match)
    # The save waits for the disk, which can take most of a second.
    version = await run_settled(
      commit_write, data_dir, app_id, path, file_path, content, stored_mime,
      before_size=before_size,
    )
  await _load_changed_model_choice(app, data_dir, path)
  # storage_write: debounced per (app_id, path) to ≤1 event per
  # minute. Agents writing many small files in a single chat shouldn't
  # flood the log. size_delta uses post-write size minus pre-write
  # size — negative when a file shrank.
  if activity.should_emit_storage_write(app_id, path):
    try:
      after_size = file_path.stat().st_size
    except OSError:
      after_size = 0
    activity.log_event(
      "storage_write",
      app_id=app_id,
      path=path,
      size_delta=after_size - before_size,
    )
  response = Response(status_code=204)
  if wants_cas:
    response.headers["ETag"] = version
  return response


@router.delete(
  "/apps/{app_id}/{path:path}",
  status_code=204,
  dependencies=[Depends(reject_cross_site)],
)
async def delete_app_file(
  app_id: int,
  path: str,
  db: Session = Depends(get_db),
  principal: Principal = Depends(get_principal),
):
  """Deletes a file from an app's data directory. 404 if missing."""
  app = _check_cross_app(db, principal, app_id, mode="write")
  expected_nonce = app.token_nonce
  data_dir = get_settings().data_dir
  base = Path(data_dir) / "apps" / str(app_id)
  file_path = _resolve(base, path)
  # Serialize with this app's uninstall + re-verify, under the per-app lock,
  # that this is still the SAME app (token_nonce unchanged), exactly like
  # write_app_file: a delayed DELETE for a reused SQLite id could otherwise
  # unlink a file belonging to the REPLACEMENT app that recycled the id (Codex
  # review round-8 #1, round-9 #1).
  async with fs_locks.app_storage_lock(app_id):
    recheck_app_identity(db, app_id, expected_nonce)
    deleted_size = remove_file(data_dir, app_id, path, file_path)
  await _load_changed_model_choice(app, data_dir, path)
  if activity.should_emit_storage_write(app_id, path):
    activity.log_event(
      "storage_write",
      app_id=app_id,
      path=path,
      size_delta=-deleted_size,
    )
  return Response(status_code=204)


@router.get("/shared-git/{repo:path}")
def read_shared_git_file(
  repo: str,
  revision: str,
  file: str,
  principal: Principal = Depends(get_principal),
  db: Session = Depends(get_db),
):
  """Read one regular file from a pinned commit in a shared-data Git repo.

  This is a generic immutable-read surface, not a Memory-specific router. The
  Memory namespace keeps its ordinary live capability gate. The repository and
  file are confined below ``/data/shared``; revisions must be full commit SHAs
  reachable from ``refs/heads/main``; symlinks, submodules, replacement refs,
  hooks and external Git configuration are never consulted.
  """
  _require_shared_read(f"{repo}/{file}", principal, db)
  if not _GIT_COMMIT_RE.fullmatch(revision):
    raise HTTPException(status_code=400, detail="Invalid Git revision.")
  if (
    not file
    or not _SAFE_RE.fullmatch(file)
    or ".." in Path(file).parts
    or any(part.startswith(".") for part in Path(file).parts)
  ):
    raise HTTPException(status_code=400, detail="Invalid Git file path.")
  base = Path(get_settings().data_dir) / "shared"
  repo_path = _resolve(base, repo)
  git_dir = repo_path / ".git"
  if (
    repo_path.is_symlink()
    or not repo_path.is_dir()
    or git_dir.is_symlink()
    or not git_dir.is_dir()
  ):
    raise HTTPException(status_code=404, detail="Git repository not found.")
  try:
    reachable = _git_read(
      repo_path, "merge-base", "--is-ancestor", revision, "refs/heads/main",
    )
    if reachable.returncode != 0:
      raise HTTPException(status_code=404, detail="Git revision not found.")
    entry = _git_read(
      repo_path, "ls-tree", "-z", "--full-tree", revision, "--", file,
    )
  except (OSError, subprocess.TimeoutExpired):
    raise HTTPException(status_code=503, detail="Git storage unavailable.")
  if entry.returncode != 0 or not entry.stdout.endswith(b"\0"):
    raise HTTPException(status_code=404, detail="Git file not found.")
  record = entry.stdout[:-1]
  try:
    metadata, raw_path = record.split(b"\t", 1)
    mode, object_type, object_sha = metadata.decode("ascii").split(" ")
    listed_path = raw_path.decode("utf-8")
  except (ValueError, UnicodeError):
    raise HTTPException(status_code=404, detail="Git file not found.")
  if (
    listed_path != file
    or mode not in ("100644", "100755")
    or object_type != "blob"
    or not _GIT_COMMIT_RE.fullmatch(object_sha)
  ):
    raise HTTPException(status_code=404, detail="Git file not found.")
  try:
    sized = _git_read(repo_path, "cat-file", "-s", object_sha)
    size = int(sized.stdout.strip()) if sized.returncode == 0 else -1
  except (OSError, ValueError, subprocess.TimeoutExpired):
    raise HTTPException(status_code=503, detail="Git storage unavailable.")
  if size < 0:
    raise HTTPException(status_code=404, detail="Git file not found.")
  # Unlike an ordinary storage read, ``git cat-file`` is captured from a
  # subprocess rather than streamed by FileResponse. Keep that allocation
  # comfortably below the general 50 MiB write limit; Memory graphs and notes
  # are already bounded far below this ceiling.
  if size > _GIT_BLOB_READ_MAX:
    raise HTTPException(status_code=413, detail="Stored Git object too large.")
  try:
    blob = _git_read(repo_path, "cat-file", "blob", object_sha)
  except (OSError, subprocess.TimeoutExpired):
    raise HTTPException(status_code=503, detail="Git storage unavailable.")
  if blob.returncode != 0 or len(blob.stdout) != size:
    raise HTTPException(status_code=503, detail="Git storage unavailable.")
  media_type = mimetypes.guess_type(file)[0] or "text/plain"
  response = Response(content=blob.stdout, media_type=media_type)
  response.headers["ETag"] = f'"{revision}-{object_sha}"'
  response.headers["Cache-Control"] = "private, max-age=31536000, immutable"
  return response


@router.get("/shared/{path:path}")
def read_shared_file(
  path: str,
  principal: Principal = Depends(get_principal),
  db: Session = Depends(get_db),
):
  """Returns a file from the shared data directory."""
  _require_shared_read(path, principal, db)
  base = Path(get_settings().data_dir) / "shared"
  file_path = _resolve(base, path)
  # is_file() so a directory path 404s instead of 500-ing in _serve_file
  # — same contract as the per-app read above.
  if not file_path.is_file():
    raise HTTPException(status_code=404, detail="File not found.")
  return _serve_file(file_path)


@router.put(
  "/shared/{path:path}",
  status_code=204,
  dependencies=[Depends(reject_cross_site)],
)
async def write_shared_file(
  path: str,
  request: Request,
  _: models.Owner = Depends(get_current_owner),
):
  """Writes content to a file in the shared data directory.

  Auto-snapshots the prior `theme.css` to `theme.css.bak-<unix-ts>`
  on every overwrite, so a theme that breaks the UI can always be
  rolled back from an operator shell or via `?reset-theme=1`. The
  snapshot is BEST-EFFORT — a snapshot failure must not block the
  agent's write, since the write itself is the fault source.

  Also emits a `storage_write` activity event with `app_id=0` and
  `scope="shared"` so the reflection agent sees theme + experience-file
  edits as platform activity. Per-app writes already emit; without
  this branch shared/* changes were invisible.
  """
  settings = get_settings()
  base = Path(settings.data_dir) / "shared"
  file_path = _resolve(base, path)
  # Reject a directory destination explicitly rather than 500-ing on the
  # write below — same contract as the per-app write.
  if file_path.is_dir():
    raise HTTPException(status_code=400, detail="Destination is a directory.")
  # Snapshot pre-write size for size_delta. Same best-effort pattern
  # as the per-app write path: missing file or stat failure = 0.
  try:
    before_size = file_path.stat().st_size if file_path.is_file() else 0
  except OSError:
    before_size = 0
  # Shared storage carries no MIME sidecar (its files — theme.css, skills,
  # memory — are always extensioned text the filename guess recovers), so the
  # stored-mime half of the decode result is discarded here.
  content, _ = await _decode_write_body(request, file_path)
  if file_path == base.resolve() / "theme.css":
    # Snapshots the prior theme and waits for a light/dark switch in progress,
    # off the event loop.
    await asyncio.to_thread(save_theme_css, settings.data_dir, content)
  else:
    await run_settled(atomic_write, file_path, content)
  # storage_write for shared/* — debounced per (0, path) to match the
  # per-app rate-limit. app_id=0 is the documented platform-level
  # sentinel (see activity.py docstring); scope="shared" disambiguates
  # in the consumer (a future per-app event with id=0 would still be
  # distinguishable by absence of the scope field).
  if activity.should_emit_storage_write(0, path):
    try:
      after_size = file_path.stat().st_size
    except OSError:
      after_size = 0
    activity.log_event(
      "storage_write",
      app_id=0,
      scope="shared",
      path=path,
      size_delta=after_size - before_size,
    )
  return Response(status_code=204)


@router.delete(
  "/shared/{path:path}",
  status_code=204,
  dependencies=[Depends(reject_cross_site)],
)
def delete_shared_file(
  path: str,
  _: models.Owner = Depends(get_current_owner),
):
  """Deletes a file from the shared data directory. 404 if missing.

  Emits a `storage_write` event with negative size_delta so the
  reflection agent sees shared-file removals symmetrically with
  creations / updates.
  """
  base = Path(get_settings().data_dir) / "shared"
  file_path = _resolve(base, path)
  if not file_path.exists():
    raise HTTPException(status_code=404, detail="File not found.")
  if not file_path.is_file():
    raise HTTPException(status_code=400, detail="Path is not a file.")
  try:
    deleted_size = file_path.stat().st_size
  except OSError:
    deleted_size = 0
  if file_path == base.resolve() / "theme.css":
    with THEME_CSS_LOCK:  # so the light/dark switch cannot write it back
      file_path.unlink()
  else:
    file_path.unlink()
  if activity.should_emit_storage_write(0, path):
    activity.log_event(
      "storage_write",
      app_id=0,
      scope="shared",
      path=path,
      size_delta=-deleted_size,
    )
  return Response(status_code=204)


@router.get("/apps-list/{app_id}/{prefix:path}")
def list_app_dir(
  app_id: int,
  prefix: str,
  limit: int = _LIST_DEFAULT_LIMIT,
  cursor: str | None = None,
  include_content: bool = False,
  db: Session = Depends(get_db),
  principal: Principal = Depends(get_principal),
):
  """Lists the immediate children of an app-storage directory.

  Lives under a separate `apps-list` namespace so the route does not
  collide with the catch-all `GET /apps/{app_id}/{path}` file read.
  Authorization mirrors a file read exactly (`_check_cross_app` in read
  mode), so owner, own-app, and declared cross-app callers all behave
  the same as they would fetching a file.

  Listing is NON-recursive — only direct children of `prefix` are
  returned, each as a `_list_entry` with name, path, type, size,
  modified_at, and (for files) mime_type. Entries sort lexically by
  name, which is also what makes the `cursor` pagination deterministic:
  the cursor is the last name returned, and the next page resumes at the
  first name strictly greater than it.

  With the opt-in ``include_content=true``, small, valid direct-child ``.json``
  files also carry parsed ``content``. Both per-file and aggregate page byte
  ceilings keep this a bounded batch read; ineligible entries remain metadata-
  only so clients can fall back to an ordinary file read. The default response
  is unchanged.

  A `prefix` that does not resolve to an existing directory returns an
  empty listing rather than a 404 — enumerating a not-yet-created
  directory (the first run of an app before it has written anything) is
  a normal, expected call, not an error. The response is API metadata
  and is NOT subject to the stored-file JSON-envelope rules.
  """
  _check_cross_app(db, principal, app_id, mode="read")
  # Authorization is complete and the bounded filesystem batch below needs no
  # ORM state. Release the pooled connection before any stat/read/JSON work so
  # a slow disk cannot make unrelated API requests wait for a DB session.
  db.close()
  data_dir = get_settings().data_dir
  base = Path(data_dir) / "apps" / str(app_id)
  # An empty prefix means the app's root dir; _resolve's whitelist
  # rejects the empty string, so short-circuit to base here. A
  # non-empty prefix goes through the same containment + traversal
  # checks every file path does.
  dir_path = base if prefix == "" else _resolve(base, prefix)
  if not dir_path.is_dir():
    return {"entries": [], "next_cursor": None}
  # Resolve each file's stored MIME from its sidecar so the listing reports
  # the same type a read would serve (extensionless/custom-MIME blobs).
  scope = Path("apps") / str(app_id)
  entries, next_cursor = _list_directory_page(
    dir_path, prefix, limit, cursor,
    mime_override=lambda rel: read_content_type(data_dir, scope, rel),
  )
  if include_content:
    entries, next_cursor = _with_json_listing_content(
      entries, next_cursor, base,
    )
  return {"entries": entries, "next_cursor": next_cursor}


@router.get("/shared-list/{path:path}")
def list_shared_dir(
  path: str,
  limit: int = _LIST_DEFAULT_LIMIT,
  cursor: str | None = None,
  principal: Principal = Depends(get_principal),
  db: Session = Depends(get_db),
):
  """Lists the immediate children of a shared-storage directory.

  Same hardened contract and `{entries, next_cursor}` shape as the
  per-app `apps-list` route: symlinks and unsafe names
  are dropped by `_list_entry`, `OSError` on a racing dirent can't 500 the
  page, and the listing is keyset-paginated. An empty `path` is the shared
  root; a path that doesn't resolve to a directory returns an empty
  listing rather than 404, matching `apps-list` (enumerating a not-yet-
  created directory is a normal call).
  """
  _require_shared_read(path, principal, db)
  base = Path(get_settings().data_dir) / "shared"
  dir_path = base if path == "" else _resolve(base, path)
  if not dir_path.is_dir():
    return {"entries": [], "next_cursor": None}
  entries, next_cursor = _list_directory_page(dir_path, path, limit, cursor)
  return {"entries": entries, "next_cursor": next_cursor}
