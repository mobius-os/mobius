"""Keep a live copy of a shared project in step with the shared project.

Someone invited this Möbius's owner to a project by @handle. When the inviting
Möbius offers it (``live_copy`` in its invitation ``/check``), accepting makes
an ordinary local project here — same type, a snapshot of the files — and
this module keeps both sides' files equal from then on, in both directions,
at once. The owner of this Möbius works in it like any project: their own
agent, tools, builds and models. Towards the shared project this Möbius holds
only the member's project-only token (sealed on the accepted
``ReceivedProjectInvite``) and uses only the member file API plus
``routes/live_copy_source``.

When passes run: at once when the shared project's change stream says it
changed (``routes.project_change_stream``) or this copy's own change log
moves (``project_feed``); otherwise every ``FAST_S`` while things change,
slowing to ``IDLE_MAX_S`` when idle and backing off to ``OFFLINE_MAX_S``
while the shared project cannot be reached; ``nudge`` runs one at once. The
idle cap stays ``IDLE_MAX_S`` even with the stream open, since the idle pass
is also the only local-file scan.

One sync pass (``sync_once``), for one copy:

1. *Pull.* Read the shared project's change log after the stored ``cursor``.
   Saved files name their new revision, so this copy's own echoes are
   recognised without a download. A change with no path (an owner agent's
   finished run edits files directly), a truncated log, a folder delete or
   move, and every ``SWEEP_S`` seconds, read the full revision manifest
   instead: that catches everything the log cannot name.
2. *Scan.* Hash the local files (cached by size and mtime) under the shared
   rules in ``project_scan``.
3. *Reconcile each path* against its *base*, the version both sides last
   agreed on (``ProjectLiveCopyFile``): only remote changed -> apply it here;
   only local changed -> save it there with ``expected_revision`` = base;
   both changed -> combine line by line (``line_merge.merge_lines``) and save
   the result on both sides. Where both changed the same lines (or the file
   is not text), the copy reports the clash (``live_copy_source``): the
   newer edit stays on both sides at once, and the shared project tells the
   person whose edit was replaced. A save that meets a newer revision is
   merged and retried; a deletion against an edit keeps the edit; a local rename
   becomes a move. Local writes happen only if the local file is still what
   was read (the local agent may be writing).
4. Store the new cursor. Bases and cursor are durable, so a restart resumes
   exactly here; the first pass after start always sweeps.

Commits: nothing here commits in the shared project. Saved edits stay
uncommitted there, credited in its change log, until someone presses Commit.

Access: the project-only token lasts 30 days. Within ``RENEW_WITHIN`` of its
expiry a pass exchanges it for a fresh one (``live-copy/renew``), which the
shared project grants only while the person is still a member.

Replaced edits: the shared project shows the person whose edit the newer
one replaced a small note. This copy fetches its owner's notes every
``NOTES_S`` (``replaced_notes``), pushes each new one once, and passes the
answer ("Bring mine back" or "OK") on (``answer_replaced_note``).

Safety: a copy never deletes on the shared project because its own files
vanished — a missing root, or every tracked file gone at once, pauses the
copy instead; an incomplete scan never implies a deletion; ignored,
oversized or unreadable paths leave the sync rather than reading as deleted
(``project_scan.Scan.gone``). Access that
ended (revoked, expired, project deleted) stops syncing and keeps the files.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import json
import logging
import re
import time
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Callable

import httpx
from fastapi import HTTPException

from app import file_checks, fs_locks, line_merge, models, project_scan, project_versions, settled, storage_io, workspace_files
from app.database import SessionLocal
from app.federation_transport import FederationTransportError, federation_request, federation_websocket
from app.timeutil import now_naive_utc

log = logging.getLogger(__name__)

FAST_S = 2.0
IDLE_MAX_S = 10.0
PUSH_IDLE_MAX_S = 30.0
PUSH_RETRY_MAX_S = 60.0
OFFLINE_MAX_S = 120.0
SWEEP_S = 60.0
SUPERVISE_S = 30.0
PEER_TIMEOUT_S = 20.0
SNAPSHOT_TIMEOUT_S = 90.0
SNAPSHOT_MAX_RESPONSE = 16 * 1024 * 1024
FILE_MAX_RESPONSE = project_scan.MAX_FILE_BYTES + 1024
MAX_PATHS_PER_PASS = 200
RENEW_WITHIN = timedelta(days=10)
NOTES_S = 20.0
MAX_NOTES = 20
# Files larger than this are never reported as clashes (the shared project
# keeps every version of one).
CLASH_MAX_BYTES = 256 * 1024
_PROJECT_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


class _Marker:
  def __init__(self, name: str):
    self.name = name

  def __repr__(self) -> str:
    return self.name


# What a pass knows about a shared file, besides a known revision (str) or
# known absence (None): SAME = nothing says it changed since its base;
# UNKNOWN = it changed and must be read.
SAME: Any = _Marker("SAME")
UNKNOWN: Any = _Marker("UNKNOWN")


# -- the shared project, as this copy reaches it ----------------------------

class PeerUnavailable(Exception):
  """The shared project's Möbius cannot be reached right now; try later."""


class AccessEnded(Exception):
  """Access to the shared project ended: revoked, expired, or deleted."""


class PeerRefused(Exception):
  """The shared project refused one request; other paths continue."""


class WriteConflict(Exception):
  """The shared file is no longer the revision this copy expected."""


@dataclass(frozen=True)
class Author:
  """Who made a change the shared project's log names, as recorded on this
  copy: their name and ``remote:<their actor key there>`` (never the
  generic copy actor), so a copy-side check can tell people apart."""
  name: str
  actor_key: str

  def __bool__(self) -> bool:
    return bool(self.name)

  @classmethod
  def from_change(cls, change: dict, fallback: str) -> "Author":
    name = change.get("display_name") if isinstance(change.get("display_name"), str) else ""
    actor = change.get("actor_key") if isinstance(change.get("actor_key"), str) else ""
    return cls(name or fallback, f"remote:{actor or 'unknown'}"[:72])


@dataclass(frozen=True)
class Feed:
  cursor: int
  changes: list[dict]
  truncated: bool


@dataclass(frozen=True)
class Manifest:
  cursor: int
  files: dict[str, str]
  oversized: frozenset[str]
  complete: bool


OPENED_REVISION_HEADER = "X-Mobius-Opened-Revision"
EDITED_BY_HEADER = "X-Mobius-Edited-By"
TRANSACTION_HEADER = "X-Mobius-Transaction"


def _detail_code(response: httpx.Response) -> str | None:
  try:
    detail = response.json().get("detail")
  except (ValueError, AttributeError):
    return None
  return detail.get("code") if isinstance(detail, dict) else None


def _edited_by_header(edited_by: str | None) -> dict[str, str]:
  return {EDITED_BY_HEADER: edited_by[:80]} if edited_by else {}


def _revision_or_none(data: bytes | None) -> str | None:
  return project_versions.revision_of(data) if data is not None else None


def _local_edit_origin(project_id: str, path: str, base: str | None) -> tuple[str | None, str | None, str | None]:
  """What this copy's local edits of ``path`` since the agreed ``base``
  started from, and the assistant that made the latest of them (None for a
  person). The earliest local edit after the agreed version names what its
  typing (or the agent's write) was based on in ``opened_revision`` when
  that was older than the version it replaced; the shared project checks
  the upload against it."""
  with SessionLocal() as db:
    rows = db.query(models.ProjectChange).filter(
      models.ProjectChange.project_id == project_id, models.ProjectChange.path == path,
    ).order_by(models.ProjectChange.id.desc()).limit(200).all()
  local = []
  for row in rows:
    if row.actor_key.startswith("remote:") or (base is not None and row.revision == base and local):
      break
    local.append(row)
  if not local:
    return base, None, None
  earliest, latest = local[-1], local[0]
  opened = earliest.opened_revision or base
  edited_by = latest.display_name if latest.actor_key.startswith("agent:") else None
  return opened, edited_by, latest.txn_id


def _kept_or_base(project_id: str, path: str, revision: str | None) -> bytes | None:
  """The version ``revision`` of a file, from this copy's kept versions
  (its agreed bases are kept there too)."""
  return project_versions.read(project_id, revision) if revision is not None else None


def _detail(response: httpx.Response) -> str:
  try:
    detail = response.json().get("detail")
  except (ValueError, AttributeError):
    return ""
  if isinstance(detail, dict):
    detail = detail.get("message") or detail.get("code")
  return detail[:300] if isinstance(detail, str) else ""


def _revision(value: object) -> str | None:
  return value if isinstance(value, str) and workspace_files.REVISION_RE.fullmatch(value) else None


class Peer:
  """The shared project's collaborator API, called with the project-only
  token. Everything it returns is untrusted and validated here."""

  def __init__(self, host: str, project_id: str, token: str):
    self.base = f"https://{host}/api/projects/{project_id}"
    self._auth = {"Authorization": f"Bearer {token}"}
    # The shared project's file ids heard from its answers (read, write).

  async def _call(
    self, method: str, path: str, *, params=None, json=None, content=None,
    headers=None, binary=False, max_bytes=2 * 1024 * 1024, timeout=PEER_TIMEOUT_S,
  ) -> httpx.Response:
    try:
      response = await federation_request(
        method, self.base + path, params=params, json=json, content=content,
        headers={**self._auth, **(headers or {})}, max_response_bytes=max_bytes,
        response_format="binary" if binary else "json", timeout_seconds=timeout,
      )
    except (FederationTransportError, ValueError, httpx.HTTPError, HTTPException) as exc:
      # HTTPException: the address check refused or could not resolve the host.
      raise PeerUnavailable(f"Couldn’t reach the shared project ({type(exc).__name__}).") from exc
    if response.status_code == 401:
      raise AccessEnded(_detail(response) or "Your access to this project ended.")
    if response.status_code == 404 and _detail(response) == "Project not found.":
      raise AccessEnded("The shared project was deleted or you were removed from it.")
    if response.status_code == 429 or response.status_code >= 500:
      raise PeerUnavailable(f"The shared project is busy ({response.status_code}).")
    return response

  async def snapshot(self) -> dict:
    response = await self._call(
      "GET", "/live-copy/snapshot", max_bytes=SNAPSHOT_MAX_RESPONSE, timeout=SNAPSHOT_TIMEOUT_S,
    )
    if response.status_code != 200:
      raise PeerRefused(_detail(response) or "The shared project couldn’t be copied.")
    payload = response.json()
    files = payload.get("files")
    if (
      payload.get("format") != "mobius-live-copy-v1"
      or not isinstance(payload.get("name"), str) or not 1 <= len(payload["name"].strip()) <= 256
      or not isinstance(payload.get("project_type"), str) or len(payload["project_type"]) > 128
      or type(payload.get("cursor")) is not int or payload["cursor"] < 0
      or not isinstance(files, list) or len(files) > project_scan.MAX_TRACKED_FILES
    ):
      raise PeerRefused("The shared project sent an unreadable copy.")
    out: list[tuple[str, bytes]] = []
    seen: set[str] = set()
    for item in files:
      path = item.get("path") if isinstance(item, dict) else None
      if not isinstance(path, str) or path in seen or not project_scan.eligible(path):
        raise PeerRefused("The shared project sent a file path this copy can’t use.")
      try:
        data = base64.b64decode(item.get("content") or "", validate=True)
      except (ValueError, binascii.Error) as exc:
        raise PeerRefused("The shared project sent unreadable file content.") from exc
      seen.add(path)
      out.append((path, data))
    if any(a.startswith(b + "/") for a in seen for b in seen if a != b):
      raise PeerRefused("The shared project sent conflicting file paths.")
    return {"name": payload["name"].strip(), "project_type": payload["project_type"],
            "cursor": payload["cursor"], "files": out}

  async def changes(self, after: int | None) -> Feed:
    response = await self._call("GET", "/changes", params={"after": after} if after is not None else None)
    if response.status_code == 403:
      raise AccessEnded(_detail(response) or "You can no longer change this project.")
    if response.status_code != 200:
      raise PeerUnavailable(_detail(response) or "The project’s changes couldn’t be read.")
    payload = response.json()
    cursor = payload.get("cursor")
    changes = payload.get("changes")
    if type(cursor) is not int or cursor < 0 or not isinstance(changes, list):
      raise PeerUnavailable("The project’s changes were unreadable.")
    return Feed(cursor, [item for item in changes if isinstance(item, dict)], bool(payload.get("truncated")))

  async def manifest(self) -> Manifest:
    response = await self._call("GET", "/live-copy/manifest")
    if response.status_code != 200:
      raise PeerUnavailable(_detail(response) or "The project’s files couldn’t be listed.")
    payload = response.json()
    files = payload.get("files")
    if type(payload.get("cursor")) is not int or not isinstance(files, dict):
      raise PeerUnavailable("The project’s file list was unreadable.")
    clean = {path: rev for path, rev in files.items() if project_scan.eligible(path) and _revision(rev)}
    oversized = payload.get("oversized") if isinstance(payload.get("oversized"), list) else []
    return Manifest(
      payload["cursor"], clean, frozenset(p for p in oversized if isinstance(p, str)),
      payload.get("complete") is True and len(clean) == len(files),
    )

  async def read(self, path: str) -> bytes | None:
    response = await self._call(
      "GET", "/file", params={"path": path, "download": "true"}, binary=True, max_bytes=FILE_MAX_RESPONSE,
    )
    if response.status_code == 404:
      return None
    if response.status_code != 200:
      raise PeerRefused(_detail(response) or f"{path} couldn’t be read.")
    if len(response.content) > project_scan.MAX_FILE_BYTES:
      # It grew past what a copy keeps since the manifest listed it; the
      # next manifest names it oversized.
      raise PeerRefused(f"{path} is too large to sync.")
    return response.content

  async def write(
    self, path: str, data: bytes, expected: str | None, *, opened: str | None = None,
    edited_by: str | None = None, txn_id: str | None = None,
    opened_content: Callable[[], bytes | None] | None = None,
  ) -> str:
    """Save one file over ``expected`` (None: create). ``opened`` is what the
    content was made from (the agreed base, or what a local editor's typing
    or agent's write started from), so the shared project checks that it
    keeps every edit it replaces. When the shared project does not hold that
    version, ``opened_content`` supplies it once."""
    headers = {"If-Match": expected} if expected else {"If-None-Match": "*"}
    headers["Content-Type"] = "application/octet-stream"
    if expected or opened:
      # What the content was made from, also for a file the copy saves back
      # as new after the shared project deleted it: that is how the shared
      # project knows the edit was made on the deleted file.
      headers[OPENED_REVISION_HEADER] = opened or expected
    headers.update(_edited_by_header(edited_by))
    if txn_id:
      # The local transaction this edit was part of, kept on the owner's side.
      headers[TRANSACTION_HEADER] = txn_id[:64]
    for attempt in range(2):
      response = await self._call("PUT", "/file-bytes", params={"path": path}, content=data, headers=headers)
      code = _detail_code(response)
      if response.status_code == 409 and code == "opened_revision_unavailable":
        content = opened_content() if (attempt == 0 and opened_content is not None) else None
        if content is None or project_versions.revision_of(content) != headers[OPENED_REVISION_HEADER]:
          raise PeerRefused(f"{path} couldn’t be checked against what it was made from.")
        await self.keep_version(headers[OPENED_REVISION_HEADER], content)
        continue
      if response.status_code == 409:
        raise WriteConflict(path)
      if response.status_code != 200:
        raise PeerRefused(_detail(response) or f"{path} couldn’t be saved.")
      return project_versions.revision_of(data)
    raise PeerRefused(f"{path} couldn’t be saved.")

  async def changeset(
    self, txn_id: str, entries: list[dict], *, edited_by: str | None = None,
  ) -> list[dict] | None:
    """Send several files changed together as one transaction (the shared
    project's ``/changeset``). Returns each file's outcome, or None when the
    shared project is an older Möbius without the route (send them one by
    one then). ``entries``: path, content (bytes or None), base, opened."""
    body = {"txn_id": txn_id, "changes": [{
      "path": e["path"],
      "content": base64.b64encode(e["content"]).decode("ascii") if e["content"] is not None else None,
      "base_revision": e["base"], "opened_revision": e.get("opened"),
      **({"from_path": e["from_path"]} if e.get("from_path") else {}),
    } for e in entries]}
    renames = any(e.get("from_path") for e in entries)
    for attempt in range(2):
      response = await self._call(
        "POST", "/changeset", json=body, headers=_edited_by_header(edited_by),
        max_bytes=FILE_MAX_RESPONSE * 2,
      )
      if response.status_code in (404, 405) or (response.status_code == 422 and renames):
        return None  # an older Möbius (or one without renames in changesets)
      detail = {}
      try:
        detail = response.json().get("detail") or {}
      except (ValueError, AttributeError):
        pass
      if response.status_code == 409 and isinstance(detail, dict) and detail.get("code") == "opened_revision_unavailable" and attempt == 0:
        entry = next((e for e in entries if e["path"] == detail.get("path")), None)
        content = entry.get("opened_content")() if entry and entry.get("opened_content") else None
        revision = detail.get("opened_revision")
        if content is None or project_versions.revision_of(content) != revision:
          raise PeerRefused("A changed file couldn’t be checked against what it was made from.")
        await self.keep_version(revision, content)
        continue
      if response.status_code != 200:
        raise PeerRefused(_detail(response) or "The change couldn’t be saved.")
      outcomes = response.json().get("outcomes")
      if not isinstance(outcomes, list):
        raise PeerRefused("The shared project answered the change unreadably.")
      return outcomes
    raise PeerRefused("The change couldn’t be saved.")

  async def keep_version(self, revision: str, content: bytes) -> None:
    """Hand the shared project a version it does not hold (see ``write``)."""
    response = await self._call(
      "PUT", f"/versions/{revision}", content=content,
      headers={"Content-Type": "application/octet-stream"},
    )
    if response.status_code != 204:
      raise PeerRefused(_detail(response) or "A file version couldn’t be sent.")

  async def delete(self, path: str, expected: str) -> None:
    params = {"path": path, "expected_revision": expected}
    response = await self._call("DELETE", "/file", params=params)
    if response.status_code == 409:
      raise WriteConflict(path)
    if response.status_code not in (200, 404):
      raise PeerRefused(_detail(response) or f"{path} couldn’t be deleted.")

  async def move(self, source: str, dest: str) -> bool:
    """Move a file or folder on the shared project (a repeat of a move it
    already made is a success too). False when refused, or when the file is
    no longer there: it is then sent as edits."""
    response = await self._call("POST", "/move", json={"from_path": source, "to_path": dest})
    return response.status_code == 200

  async def renew(self) -> str:
    response = await self._call("POST", "/live-copy/renew")
    if response.status_code == 403:
      raise AccessEnded(_detail(response) or "Your access to this project ended.")
    token = response.json().get("access_token") if response.status_code == 200 else None
    if not isinstance(token, str) or not 20 <= len(token) <= 4096:
      raise PeerRefused(_detail(response) or "Access couldn’t be renewed.")
    return token

  async def report_clash(
    self, path: str, base: bytes | None, ours: bytes, theirs_revision: str, ours_changed_at: datetime,
    *, edited_by: str | None = None,
  ) -> str:
    """Hand a same-lines clash (or a combination that broke the file) to
    the shared project. Returns which side it kept ("ours" or "theirs")."""
    response = await self._call("POST", "/live-copy/clashes", headers=_edited_by_header(edited_by), json={
      "path": path,
      "base": base64.b64encode(base).decode("ascii") if base is not None else None,
      "ours": base64.b64encode(ours).decode("ascii"),
      "theirs_revision": theirs_revision,
      "ours_changed_at": ours_changed_at.replace(tzinfo=UTC).isoformat(),
    })
    if response.status_code == 409:
      raise WriteConflict(path)
    kept = response.json().get("kept") if response.status_code == 200 else None
    if kept not in ("ours", "theirs"):
      raise PeerRefused(_detail(response) or f"{path} couldn’t be settled.")
    return kept

  async def replaced_notes(self) -> list[dict]:
    response = await self._call("GET", "/clashes")
    if response.status_code != 200:
      raise PeerRefused(_detail(response) or "Notes couldn’t be read.")
    rows = response.json().get("notes")
    return [note for note in map(_clean_note, rows if isinstance(rows, list) else []) if note][:MAX_NOTES]

  async def answer_note(self, note_id: str, action: str) -> None:
    response = await self._call("POST", f"/clashes/{note_id}", json={"action": action})
    if response.status_code != 200:
      raise PeerRefused(_detail(response) or "That didn’t work.")


_NOTE_ID_RE = re.compile(r"^[A-Za-z0-9-]{1,64}$")


def _clean_note(row: object) -> dict | None:
  """One replaced-edit note from the shared project: plain bounded text."""
  if not isinstance(row, dict) or not isinstance(row.get("id"), str) or not _NOTE_ID_RE.fullmatch(row["id"]):
    return None
  path = row.get("path")
  if not isinstance(path, str) or not 1 <= len(path) <= 2048:
    return None

  def text(key: str, limit: int) -> str:
    value = row.get(key)
    return " ".join(value.split())[:limit] if isinstance(value, str) else ""

  return {
    "id": row["id"], "path": path, "kept_by": text("kept_by", 256) or "Someone",
    **{key: text(key, 64) or None for key in ("kept_at", "replaced_at", "created_at")},
  }


# -- local state -------------------------------------------------------------

@dataclass
class _Runtime:
  """In-process state of one copy; everything durable is in the database."""
  cache: project_scan.RevisionCache = field(default_factory=project_scan.RevisionCache)
  lock: asyncio.Lock = field(default_factory=asyncio.Lock)
  wake: asyncio.Event = field(default_factory=asyncio.Event)
  swept_at: float = 0.0
  sweep_needed: bool = True
  # The owner's notes about replaced edits, as last fetched.
  notes: list[dict] = field(default_factory=list)
  notes_at: float = 0.0
  # The shared project's change stream is open and has pushed its first page.
  pushed: bool = False


_runtimes: dict[str, _Runtime] = {}
_supervisor_wake: asyncio.Event | None = None


def _runtime(project_id: str) -> _Runtime:
  runtime = _runtimes.get(project_id)
  if runtime is None:
    runtime = _runtimes[project_id] = _Runtime()
  return runtime


def nudge(project_id: str | None = None) -> None:
  """Sync this copy now (or, with no id, look for new copies now)."""
  if project_id is not None:
    _runtime(project_id).wake.set()
  if _supervisor_wake is not None:
    _supervisor_wake.set()


@dataclass(frozen=True)
class _Copy:
  project_id: str
  root: Path
  host: str
  remote_project_id: str
  from_handle: str
  cursor: int | None
  token: str | None
  live: bool
  invite_id: str | None = None
  expires_at: datetime | None = None


def _load_copy(project_id: str) -> _Copy | None:
  from app.routes.project_handle_invites import _unseal
  from app.routes.projects import _project_root
  with SessionLocal() as db:
    link = db.get(models.ProjectLiveCopy, project_id)
    project = db.get(models.Project, project_id)
    if link is None or project is None:
      return None
    invite = db.get(models.ReceivedProjectInvite, link.invite_id) if link.invite_id else None
    token = _unseal(invite.access_token_sealed) if invite is not None and invite.status == "accepted" else None
    if invite is not None and invite.access_expires_at is not None and invite.access_expires_at <= now_naive_utc():
      token = None
    return _Copy(
      project_id=project_id, root=_project_root(project), host=link.remote_host,
      remote_project_id=link.remote_project_id, from_handle=link.from_handle,
      cursor=link.cursor, token=token, live=project.deleted_at is None,
      invite_id=link.invite_id, expires_at=invite.access_expires_at if invite is not None else None,
    )


def _set_state(project_id: str, state: str, detail: str | None = None, *, cursor: int | None = None, synced: bool = False) -> None:
  with SessionLocal() as db:
    link = db.get(models.ProjectLiveCopy, project_id)
    if link is None:
      return
    link.state = state
    link.detail = (detail or None) and detail[:300]
    if cursor is not None:
      link.cursor = cursor
    if synced:
      link.last_synced_at = now_naive_utc()
    db.commit()


def _token_expiry(token: str) -> datetime | None:
  """Read a renewed token's ``exp`` for display; the issuing host still
  enforces it."""
  try:
    part = token.split(".")[1]
    claims = json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))
    return datetime.fromtimestamp(int(claims["exp"]), UTC).replace(tzinfo=None)
  except (IndexError, KeyError, TypeError, ValueError):
    return None


def _store_token(invite_id: str, token: str) -> None:
  from app.routes.project_handle_invites import _seal
  with SessionLocal() as db:
    invite = db.get(models.ReceivedProjectInvite, invite_id)
    if invite is not None and invite.status == "accepted":
      invite.access_token_sealed = _seal(token)
      invite.access_expires_at = _token_expiry(token)
      db.commit()


async def _renewed(copy: _Copy, peer: Peer) -> Peer:
  """The peer to use, with a fresh token when this one expires soon."""
  if copy.expires_at is None or copy.invite_id is None or copy.expires_at - now_naive_utc() > RENEW_WITHIN:
    return peer
  try:
    token = await peer.renew()
  except (PeerUnavailable, PeerRefused) as exc:
    log.info("live copy %s could not renew access yet: %s", copy.project_id, exc)
    return peer
  await asyncio.to_thread(_store_token, copy.invite_id, token)
  return Peer(copy.host, copy.remote_project_id, token)


def _bases(project_id: str) -> dict[str, str]:
  with SessionLocal() as db:
    return dict(db.query(models.ProjectLiveCopyFile.path, models.ProjectLiveCopyFile.revision).filter(
      models.ProjectLiveCopyFile.project_id == project_id,
    ).all())


def _base_bytes(project_id: str, path: str) -> bytes | None:
  with SessionLocal() as db:
    row = db.get(models.ProjectLiveCopyFile, (project_id, path))
    revision = row.revision if row is not None else None
  return project_versions.read(project_id, revision) if revision else None


def _set_base(project_id: str, path: str, data: bytes | None) -> None:
  # Kept before the record that names it (``project_versions``).
  revision = project_versions.keep(project_id, data) if data is not None else None
  with SessionLocal() as db:
    row = db.get(models.ProjectLiveCopyFile, (project_id, path))
    if revision is None:
      if row is not None:
        db.delete(row)
    elif row is None:
      db.add(models.ProjectLiveCopyFile(project_id=project_id, path=path, revision=revision))
    else:
      row.revision = revision
    db.commit()


def _read_local(root: Path, path: str) -> bytes | None:
  try:
    target = workspace_files.resolve_path(root, path, hidden_dirs=workspace_files.GIT_METADATA_NAMES)
  except (workspace_files.InvalidWorkspacePath, workspace_files.UnavailableWorkspacePath):
    return None
  try:
    return target.read_bytes() if target.is_file() else None
  except OSError:
    return None


def _prune_empty_folders(root: Path, folder: Path) -> None:
  root = root.resolve()
  while folder != root and folder.is_relative_to(root):
    try:
      folder.rmdir()
    except OSError:
      return
    folder = folder.parent


async def _apply_local(copy: _Copy, path: str, expected: bytes | None, data: bytes | None) -> bool:
  """Make the local file ``data`` (None: absent) if it is still ``expected``.

  False means something changed it meanwhile: the next pass sees that edit."""
  try:
    target = workspace_files.resolve_path(copy.root, path, hidden_dirs=workspace_files.GIT_METADATA_NAMES)
  except (workspace_files.InvalidWorkspacePath, workspace_files.UnavailableWorkspacePath):
    return False
  async with fs_locks.source_dir_lock(str(copy.root)):
    current = _read_local(copy.root, path)
    if current != expected:
      return False
    # This copy's own version is kept before the shared project's replaces it.
    project_versions.keep_file(copy.project_id, target)
    if data is None:
      if target.is_file():
        target.unlink()
        _prune_empty_folders(copy.root, target.parent)
      return True
    try:
      project_versions.keep(copy.project_id, data)
      storage_io.atomic_write(target, data)
    except (OSError, ValueError) as exc:
      log.warning("live copy %s could not write %s: %s", copy.project_id, path, exc)
      return False
  return True


def _announce(project_id: str, applied: list[tuple[str, bytes | None, "Author", str | None]]) -> None:
  """Record files the shared project changed, and tell this Möbius's open
  views about them."""
  if not applied:
    return
  from app.project_activity import append_project_change
  with SessionLocal() as db:
    rows = [
      append_project_change(
        db, project_id=project_id,
        kind="path_deleted" if data is None else "file_saved", path=path,
        revision=None if data is None else project_versions.revision_of(data), base_revision=replaced,
        actor_key=who.actor_key, display_name=who.name[:256],
      )
      for path, data, who, replaced in applied
    ]
    project = db.get(models.Project, project_id)
    if project is not None:
      project.updated_at = now_naive_utc()
    db.commit()
    ids = [row.id for row in rows]
  _publish(project_id, ids)


def _publish(project_id: str, change_ids: list[int]) -> None:
  """Tell this Möbius's open views about change rows a pass recorded."""
  if not change_ids:
    return
  from app.routes.projects import _publish_change_rows
  with SessionLocal() as db:
    _publish_change_rows(db, project_id, change_ids)


# -- one pass ------------------------------------------------------------------

@dataclass(frozen=True)
class Outcome:
  """What one pass did. ``state`` is the copy's state afterwards; ``moved``
  counts files that changed on either side."""
  state: str
  moved: int = 0
  detail: str | None = None


class _Pass:
  """Reconciles the paths of one sync pass. Holds what the pass learned."""

  def __init__(
    self, copy: _Copy, peer: Peer, bases: dict[str, str], local: project_scan.Scan,
  ):
    self.copy = copy
    self.peer = peer
    self.bases = bases
    self.local = local
    self.reported = False
    self.applied: list[tuple[str, bytes | None, str]] = []
    self.moved = 0
    self.failed_remote = False

  async def _base(self, path: str, data: bytes | None) -> None:
    await asyncio.to_thread(_set_base, self.copy.project_id, path, data)
    if data is None:
      self.bases.pop(path, None)
    else:
      self.bases[path] = project_versions.revision_of(data)

  async def push_transaction(self, txn_id: str, paths: list[str], renamed: dict[str, str] | None = None) -> set[str]:
    """Send the local changes of one transaction as one changeset, so the
    shared project takes all of it at once, renames (``renamed``: new path
    -> old path) included. Returns the paths it settled (none when the
    shared project cannot take the changeset: the ordinary per-file pass
    then handles them)."""
    renamed = renamed or {}
    entries, edited_by = [], None
    for path in paths:
      data = await asyncio.to_thread(_read_local, self.copy.root, path) if path in self.local.files else None
      if data is not None and project_versions.revision_of(data) != self.local.files.get(path):
        return set()  # still changing; the next pass sends it whole
      made_on = renamed.get(path, path)
      opened, by, _txn = await asyncio.to_thread(_local_edit_origin, self.copy.project_id, path, self.bases.get(made_on))
      edited_by = edited_by or by
      entries.append({
        "path": path, "content": data, "base": self.bases.get(made_on), "opened": opened,
        "from_path": renamed.get(path),
        "opened_content": (lambda path=made_on, opened=opened: _kept_or_base(self.copy.project_id, path, opened)),
        "local": data,
      })
    outcomes = await self.peer.changeset(txn_id, entries, edited_by=edited_by)
    if outcomes is None:
      return set()
    by_path = {entry["path"]: entry for entry in entries}
    settled: set[str] = set()
    for outcome in outcomes:
      path = outcome.get("path")
      entry = by_path.get(path)
      if entry is None:
        continue
      result = outcome.get("result")
      old = entry.get("from_path")
      if old and result in ("applied", "merged", "clash", "unchanged"):
        # Moved there as here: the old name is gone.
        await self._base(old, None)
        settled.add(old)
      if result in ("applied", "merged", "clash", "unchanged"):
        landed = entry["local"]
        if outcome.get("content") is not None:
          landed = base64.b64decode(outcome["content"])
          # The shared project combined it with edits this copy lacked.
          if not await _apply_local(self.copy, path, entry["local"], landed):
            landed = entry["local"]  # changed again here; the next pass combines
        await self._base(path, landed if landed is not None else None)
        settled.add(path)
        self.moved += 1
      elif result == "kept":
        self.failed_remote = True  # their edit stands; the next sweep brings it here
        settled.add(path)
    return settled

  async def apply_remote_group(self, changes: list[dict], fallback: Author) -> tuple[set[str], bool]:
    """Apply one of the shared project's transactions (with the others
    joined to it) here whole: read every file it changed, check each is the
    version the log names, then write them all, moves included, as one local
    transaction (``project_writes.land_many``). A file this copy changed
    too is combined line by line when the lines differ; one that cannot be
    combined (or edited here and deleted there) is left out for the ordinary
    per-file handling, which keeps both. Returns the paths settled and
    whether the whole group waits for the next pass (a file not yet as the
    log says, or one changing here right now)."""
    from app import project_writes
    final: dict[str, Any] = {}
    moves: dict[str, str] = {}  # new path -> its path here before
    who: dict[str, Author] = {}
    for change in changes:
      kind, path, prior = change.get("kind"), change["path"], change.get("prior_path")
      author = Author.from_change(change, fallback.name)
      if kind == "path_moved":
        if not isinstance(prior, str) or not prior or prior in moves or path in moves.values():
          return set(), False  # chained or folder moves: the ordinary way
        if prior not in self.bases:
          return set(), False
        moves[path] = prior
        final[prior] = None
        final[path] = _revision(change.get("revision")) or UNKNOWN
      elif kind == "path_deleted":
        final[path] = None
      else:
        final[path] = _revision(change.get("revision")) or UNKNOWN
      who[path] = author
    if any(value is UNKNOWN for value in final.values()):
      return set(), False
    origin = {path: moves.get(path, path) for path in final}
    involved = set(final) | set(moves.values())
    if any(self.local.unknown(path) for path in involved):
      return set(), False
    if all(final[path] == self.bases.get(path) for path in final if path not in moves.values()) and not any(
        old in self.bases for old in moves.values()):
      return involved, False  # this copy's own transaction, echoed back
    # Stage: every new version read and checked before anything is written.
    remote: dict[str, bytes] = {}
    for path, revision in final.items():
      if revision is None or revision == self.bases.get(origin[path]) and path not in moves:
        continue
      try:
        data = await self.peer.read(path)
      except PeerRefused:
        data = None
      if data is None or project_versions.revision_of(data) != revision:
        self.failed_remote = True
        return involved, True
      remote[path] = data
    writes, left_out, new_bases = [], set(), {}
    for path, revision in final.items():
      if path in moves.values() and path not in moves:
        continue  # moved: handled at its new path
      source = origin[path]
      base, local_rev = self.bases.get(source), self.local.files.get(source)
      if revision is None:
        if local_rev is None:
          new_bases[path] = None
        elif local_rev == base:
          writes.append(project_writes.Write(
            project_id=self.copy.project_id, root=self.copy.root, path=path, content=b"", deletes=True,
            actor_key=who[path].actor_key, display_name=who[path].name))
          new_bases[path] = None
        else:
          left_out.add(path)  # edited here, deleted there
        continue
      data = remote.get(path)
      if data is None:
        continue  # the version this copy already has

      content = data
      if local_rev is not None and local_rev != base and local_rev != revision:
        mine = await asyncio.to_thread(_read_local, self.copy.root, source)
        base_bytes = await asyncio.to_thread(_base_bytes, self.copy.project_id, source) if base else b""
        combined = (await asyncio.to_thread(
          file_checks.combine, source, base_bytes or b"", mine, data)) if mine is not None else None
        if combined is None:
          if path in moves:
            return set(), False  # a rename and a clash together: the ordinary way
          left_out.add(path)
          continue
        content = combined
      moving = source if path in moves and local_rev is not None else None
      if moving is None and path in moves and self.local.files.get(path) is not None:
        return set(), False  # something is already at the new name here
      if moving is None and local_rev == revision:
        new_bases[path] = data
        continue
      writes.append(project_writes.Write(
        project_id=self.copy.project_id, root=self.copy.root, path=path, content=content,
        actor_key=who[path].actor_key, display_name=who[path].name, moves_from=moving))
      new_bases[path] = data
    root = self.copy.root

    def land() -> list | None:
      # Nothing here may have changed since this pass looked.
      for path in involved:
        try:
          target = workspace_files.resolve_path(root, path, hidden_dirs=workspace_files.GIT_METADATA_NAMES)
        except (workspace_files.InvalidWorkspacePath, workspace_files.UnavailableWorkspacePath):
          return None
        if path not in left_out and workspace_files.file_revision(target) != self.local.files.get(path):
          return None
      # Named after the latest of the joined transactions: what the files hold.
      txn = [c.get("txn_id") for c in changes if c.get("txn_id")][-1]
      return project_writes.land_many(writes, txn) if writes else []

    async with fs_locks.source_dir_lock(str(root)):
      landed = await settled.run_settled(land)
    if landed is None:
      return involved, True  # changing here right now: all of it next pass
    await asyncio.to_thread(_publish, self.copy.project_id, [
      change_id for done in landed for change_id in (done.move_change_id, done.change_id) if change_id is not None
    ])
    for new, old in moves.items():
      if old in self.bases:
        await self._base(old, None)
    for path, data in new_bases.items():
      await self._base(path, data)
    self.moved += len(landed)
    return involved - left_out, False

  async def _take_remote(self, path: str, local: bytes | None, remote: bytes | None, who: Author) -> None:
    if await _apply_local(self.copy, path, local, remote):
      await self._base(path, remote)
      self.applied.append((path, remote, who, _revision_or_none(local)))
      self.moved += 1

  async def _push(self, path: str, data: bytes | None, expected: str | None, made_on: str | None = None) -> None:
    if data is None:
      await self.peer.delete(path, expected)  # expected is the base here
    else:
      opened, edited_by, txn_id = await asyncio.to_thread(_local_edit_origin, self.copy.project_id, path, expected)
      opened = opened or made_on
      await self.peer.write(
        path, data, expected, opened=opened, edited_by=edited_by, txn_id=txn_id,
        opened_content=lambda: _kept_or_base(self.copy.project_id, path, opened),
      )
    await self._base(path, data)
    self.moved += 1

  async def reconcile(self, path: str, known: Any, who: Author) -> None:
    """Bring one path to the same content on both sides. ``known`` is what
    the pass knows of the shared file: SAME, UNKNOWN, None or a revision."""
    base = self.bases.get(path)
    local_rev = self.local.files.get(path)
    remote_rev = base if known is SAME else known
    if local_rev == base and remote_rev == base:
      return
    local = await asyncio.to_thread(_read_local, self.copy.root, path) if local_rev is not None else None
    if local is not None and project_versions.revision_of(local) != local_rev:
      return  # changing right now; the next pass reads it settled
    remote: bytes | None = None
    if remote_rev is UNKNOWN or (remote_rev is not None and remote_rev != base):
      remote = await self.peer.read(path)
      remote_rev = project_versions.revision_of(remote) if remote is not None else None
      if remote_rev == base and local_rev == base:
        return
    if local_rev == base:
      await self._take_remote(path, local, remote, who)
      return
    if remote_rev == base:
      try:
        await self._push(path, local, base)
        return
      except WriteConflict:
        remote = await self.peer.read(path)
        remote_rev = project_versions.revision_of(remote) if remote is not None else None
    await self._combine(path, base, local, local_rev, remote, remote_rev, who)

  async def _combine(self, path, base, local, local_rev, remote, remote_rev, who) -> None:
    """Both sides changed ``path`` since its base."""
    if local_rev == remote_rev:
      await self._base(path, local)
      return
    if local is None:
      # Deleted here, edited there: the edit is kept.
      await self._take_remote(path, None, remote, who)
      return
    if remote is None:
      # Edited here, deleted there: sent as made on the deleted file. The
      # shared project keeps the deletion and the edit as a note to its
      # author ("Bring mine back"); this copy then lets the file go.
      await self._push(path, local, None, made_on=base)
      return
    base_bytes = await asyncio.to_thread(_base_bytes, self.copy.project_id, path) if base is not None else None
    # Combined line by line and checked (``file_checks``): one that breaks
    # the file is settled by the shared project like a same-lines clash.
    merged = await asyncio.to_thread(file_checks.combine, path, base_bytes or b"", local, remote)
    if merged is None and await self._settled_by_shared_project(
        path, base_bytes, local, remote, remote_rev, who):
      return
    if merged is None:
      merged = await asyncio.to_thread(line_merge.merge_text, base_bytes or b"", local, remote)
    # Combined from the agreed base: the shared project checks it from there.
    await self.peer.write(
      path, merged, remote_rev, opened=base,
      opened_content=lambda: base_bytes,
    )
    self.moved += 1
    if merged == local or await _apply_local(self.copy, path, local, merged):
      await self._base(path, merged)
      if merged != local:
        self.applied.append((path, merged, who, project_versions.revision_of(local)))
    else:
      # The local file changed again while merging. Its common ancestor
      # with what the shared project now holds is the version read here.
      await self._base(path, local)

  async def _settled_by_shared_project(self, path, base, local, remote, remote_rev, who) -> bool:
    """Hand a same-lines clash to the shared project, which keeps the newer
    edit on its side; this copy then holds the same. False when the shared
    project does not take the clash: the file is too large for it."""
    if max(len(base or b""), len(local), len(remote)) > CLASH_MAX_BYTES:
      return False
    try:
      target = workspace_files.resolve_path(self.copy.root, path, hidden_dirs=workspace_files.GIT_METADATA_NAMES)
      changed_at = datetime.fromtimestamp(target.stat().st_mtime, UTC).replace(tzinfo=None)
    except (OSError, workspace_files.InvalidWorkspacePath, workspace_files.UnavailableWorkspacePath):
      changed_at = now_naive_utc()
    _opened, edited_by, _txn = await asyncio.to_thread(_local_edit_origin, self.copy.project_id, path, None)
    kept = await self.peer.report_clash(path, base, local, remote_rev, changed_at, edited_by=edited_by)
    self.reported = True
    self.moved += 1
    if kept == "ours":
      await self._base(path, local)
    elif await _apply_local(self.copy, path, local, remote):
      await self._base(path, remote)
      self.applied.append((path, remote, who, project_versions.revision_of(local)))
    else:
      # The local file changed again meanwhile; it differs from the shared
      # file (now ``remote``) and the next pass takes it from there.
      await self._base(path, remote)
    return True

  async def _folder_renames(self, deleted: set[str], moved_here: dict[str, str]) -> set[str]:
    """A folder renamed here (every file in it gone to the same new folder,
    same names) goes as one move of the folder: the shared project moves it
    whole, each file keeping its identity. Returns the paths settled."""
    folders: dict[tuple[str, str], list[str]] = {}
    for old, new in moved_here.items():
      if old not in deleted:
        continue
      old_parts, new_parts = old.split("/"), new.split("/")
      # The deepest differing folder pair with the rest of the path equal.
      for depth in range(1, min(len(old_parts), len(new_parts))):
        if old_parts[depth:] == new_parts[depth:] and old_parts[:depth] != new_parts[:depth]:
          folders.setdefault(("/".join(old_parts[:depth]), "/".join(new_parts[:depth])), []).append(old)
          break
    settled: set[str] = set()
    for (old_folder, new_folder), paths in sorted(folders.items()):
      inside = [path for path in self.bases if path.startswith(old_folder + "/")]
      if sorted(paths) != sorted(inside):
        continue  # not the whole folder: its files go one by one
      if not await self.peer.move(old_folder, new_folder):
        continue
      for old in paths:
        new = new_folder + old[len(old_folder):]
        data = await asyncio.to_thread(_base_bytes, self.copy.project_id, old)
        await self._base(old, None)
        await self._base(new, data)
        settled.add(old)
        if self.local.files.get(new) == self.bases.get(new):
          settled.add(new)
      self.moved += 1
    return settled

  async def renames(self, deleted: set[str], created: set[str], moved_here: dict[str, str] | None = None) -> set[str]:
    """Send local renames as moves (identified by this copy's own record of
    its files, so a rename with edits, or several renames, is one move;
    else by identical content). The file's edits, if any, follow at its new
    path. Returns the paths settled."""
    by_revision: dict[str, list[str]] = {}
    for path in created:
      by_revision.setdefault(self.local.files[path], []).append(path)
    settled: set[str] = set()
    settled |= await self._folder_renames(deleted, moved_here or {})
    for old in sorted(deleted - settled):
      new = (moved_here or {}).get(old)
      if new is None:
        matches = by_revision.get(self.bases[old]) or []
        if len(matches) != 1:
          continue
        new = matches.pop()
      if not await self.peer.move(old, new):
        continue
      data = await asyncio.to_thread(_base_bytes, self.copy.project_id, old)
      await self._base(old, None)
      settled.add(old)
      self.moved += 1
      await self._base(new, data)
      if self.local.files.get(new) == self.bases.get(new):
        settled.add(new)  # unchanged: nothing more to send
    return settled


def _feed_paths(feed: Feed, bases: dict[str, str]) -> tuple[dict[str, Any], dict[str, str], bool]:
  """What the change log says about each path it names, in log order so the
  last word wins: a revision, None for gone, or UNKNOWN when it does not say.
  Also who changed each path, and whether the log needs a full manifest to
  be understood (a change with no path, a truncated log, a folder removed
  or moved as a whole)."""
  known: dict[str, Any] = {}
  who: dict[str, Author] = {}
  sweep = feed.truncated

  def is_folder(value: object) -> bool:
    return isinstance(value, str) and value not in bases and any(
      key.startswith(value + "/") for key in bases)

  for change in feed.changes:
    kind, path, prior = change.get("kind"), change.get("path"), change.get("prior_path")
    name = Author.from_change(change, "")
    if not isinstance(path, str) or not path:
      sweep = True
      continue
    if kind in ("path_deleted", "path_moved") and (is_folder(path) or is_folder(prior)):
      sweep = True
      continue
    if kind == "path_deleted":
      known[path] = None
    else:
      known[path] = _revision(change.get("revision")) or UNKNOWN
    if kind == "path_moved" and isinstance(prior, str) and prior:
      known[prior] = None
      who[prior] = name
    who[path] = name
  return known, who, sweep


def _remote_groups(feed: Feed) -> list[list[dict]]:
  """The shared project's transactions in this feed that change several
  paths (or move a file), each joined with every other transaction of the
  feed touching the same paths, in log order. Each is applied here whole
  (``_Pass.apply_remote_group``)."""
  by_txn: dict[str, list[dict]] = {}
  for change in feed.changes:
    txn = change.get("txn_id")
    if isinstance(txn, str) and txn and isinstance(change.get("path"), str) and change.get("path"):
      by_txn.setdefault(txn, []).append(change)
  parent = {txn: txn for txn in by_txn}

  def find(txn: str) -> str:
    while parent[txn] != txn:
      parent[txn] = parent[parent[txn]]
      txn = parent[txn]
    return txn

  holder: dict[str, str] = {}
  for txn, changes in by_txn.items():
    for change in changes:
      for path in (change.get("path"), change.get("prior_path")):
        if isinstance(path, str) and path:
          if path in holder:
            parent[find(txn)] = find(holder[path])
          holder[path] = txn
  joined: dict[str, list[dict]] = {}
  for txn, changes in by_txn.items():
    joined.setdefault(find(txn), []).extend(changes)
  groups = []
  for changes in joined.values():
    if len(changes) > 1 and any(len(by_txn[c["txn_id"]]) > 1 or c.get("kind") == "path_moved" for c in changes):
      groups.append(sorted(changes, key=lambda c: c.get("id") or 0))
  return sorted(groups, key=lambda changes: changes[0].get("id") or 0)


def _moved_here(project_id: str, deleted: set[str], local) -> dict[str, str]:
  """Files gone from their agreed path because they were renamed here (this
  Möbius's record of its files), and where they are now."""
  from app import project_files
  moved: dict[str, str] = {}
  with SessionLocal() as db:
    for old in deleted:
      now_at = project_files.follow(db, project_id, old)
      if now_at and now_at != old and now_at in local.files:
        moved[old] = now_at
  return moved


async def _apply_remote_moves(copy: _Copy, feed, skip: set = frozenset()) -> int:
  """Make the shared project's renames here as renames (see ``_sync``);
  ``skip``: change ids applied with their transaction instead.

  The feed comes from another person's server, so a rename moves only files
  this copy already syncs (they have an agreed base) onto paths it may sync
  (``project_scan.included``): a crafted rename can never turn an excluded
  local file, such as a credential or ignored output, into a synced one."""
  from app import project_writes
  moved = 0
  for change in feed.changes:
    if change.get("id") in skip:
      continue
    prior, path = change.get("prior_path"), change.get("path")
    if change.get("kind") != "path_moved" or not isinstance(prior, str) or not isinstance(path, str) or not prior or not path:
      continue
    author = Author.from_change(change, f"@{copy.from_handle}")

    def _move() -> list[int]:
      rules = project_scan.IgnoreRules.for_root(copy.root)
      with SessionLocal() as db:
        agreed = [path_ for (path_,) in db.query(models.ProjectLiveCopyFile.path).filter(
          models.ProjectLiveCopyFile.project_id == copy.project_id,
        )]
      writes, pairs = [], []
      for old in agreed:
        if old != prior and not old.startswith(prior + "/"):
          continue
        new = path + old[len(prior):]
        if not (project_scan.included(old, rules) and project_scan.included(new, rules)):
          continue
        try:
          source = workspace_files.resolve_path(copy.root, old, hidden_dirs=workspace_files.GIT_METADATA_NAMES)
          dest = workspace_files.resolve_path(copy.root, new, hidden_dirs=workspace_files.GIT_METADATA_NAMES)
        except (workspace_files.InvalidWorkspacePath, workspace_files.UnavailableWorkspacePath):
          continue
        if source.is_symlink() or not source.is_file() or dest.exists():
          continue  # already here (this copy's own rename echoed back), or nothing to move
        writes.append(project_writes.Write(
          project_id=copy.project_id, root=copy.root, path=new, content=source.read_bytes(),
          actor_key=author.actor_key, display_name=author.name, moves_from=old,
          executable=bool(source.stat().st_mode & 0o111),
        ))
        pairs.append((old, new))
      if not writes:
        return []
      landed = project_writes.land_many(writes)
      with SessionLocal() as db:
        for old, new in pairs:
          row = db.get(models.ProjectLiveCopyFile, (copy.project_id, old))
          if row is not None:
            # Replaces any base still recorded for the new name (a file both
            # sides deleted before this rename took its name).
            db.merge(models.ProjectLiveCopyFile(project_id=copy.project_id, path=new, revision=row.revision))
            db.delete(row)
        db.commit()
      for old, _new in pairs:
        _prune_empty_folders(copy.root, (copy.root / old).parent)
      return [change_id for done in landed for change_id in (done.move_change_id, done.change_id) if change_id is not None]

    async with fs_locks.source_dir_lock(str(copy.root)):
      try:
        change_ids = await settled.run_settled(_move)
      except (OSError, project_writes.ChangedMeanwhile) as exc:
        log.info("live copy %s could not rename %s here: %s", copy.project_id, prior, exc)
        continue
    if change_ids:
      await settled.run_settled(_publish, copy.project_id, change_ids)
      moved += 1
  return moved


async def sync_once(project_id: str, *, sweep: bool = False) -> Outcome:
  """One full pull-scan-reconcile pass for one copy."""
  runtime = _runtime(project_id)
  async with runtime.lock:
    copy = await settled.run_settled(_load_copy, project_id)
    if copy is None or not copy.live:
      return Outcome("stopped")
    if not copy.token:
      await settled.run_settled(_set_state, project_id, "ended", "Your access to this project ended.")
      return Outcome("ended", detail="Your access to this project ended.")
    peer = Peer(copy.host, copy.remote_project_id, copy.token)
    try:
      peer = await _renewed(copy, peer)
      outcome = await _sync(copy, peer, runtime, sweep or runtime.sweep_needed)
    except AccessEnded as exc:
      await settled.run_settled(_set_state, project_id, "ended", str(exc))
      return Outcome("ended", detail=str(exc))
    except PeerUnavailable as exc:
      runtime.sweep_needed = True
      await settled.run_settled(_set_state, project_id, "offline", str(exc))
      return Outcome("offline", detail=str(exc))
    if time.monotonic() - runtime.notes_at >= NOTES_S:
      try:
        await _fetch_notes(project_id, peer, runtime)
      except (PeerUnavailable, PeerRefused) as exc:
        log.info("live copy %s could not read notes: %s", project_id, exc)
      except AccessEnded as exc:
        await settled.run_settled(_set_state, project_id, "ended", str(exc))
        return Outcome("ended", detail=str(exc))
    return outcome


# -- notes about replaced edits ------------------------------------------------------

async def _fetch_notes(project_id: str, peer: Peer, runtime: _Runtime) -> None:
  notes = await peer.replaced_notes()
  runtime.notes, runtime.notes_at = notes, time.monotonic()
  if notes:
    await asyncio.to_thread(_push_new_notes, project_id, notes)


def _push_new_notes(project_id: str, notes: list[dict]) -> None:
  """One push per note, ever: the notification history remembers it."""
  from app.push import notify_owner
  with SessionLocal() as db:
    owner = db.query(models.Owner).first()
    if owner is None:
      return
    for note in notes:
      source_id = f"clash:{note['id']}"
      if db.query(models.Notification.id).filter(models.Notification.source_id == source_id).first():
        continue
      try:
        notify_owner(
          db, owner.id, title=f"Your edit in {note['path']} was replaced",
          body=f"{note['kept_by']} changed it after your edit. Both are kept in the file’s versions.",
          source_type="system", source_id=source_id,
          target=f"/shell/?project={project_id}", tag=f"project-clash:{note['id']}",
        )
      except Exception:
        log.exception("could not send the replaced-edit note for live copy %s", project_id)


def replaced_notes(project_id: str) -> list[dict]:
  """This owner's open notes in the shared project, as last fetched."""
  return list(_runtime(project_id).notes)


async def answer_replaced_note(project_id: str, note_id: str, action: str) -> None:
  """Pass "Bring mine back" (``restore``) or "OK" (``dismiss``) on to the
  shared project, then sync so a brought-back edit arrives here now."""
  if not _NOTE_ID_RE.fullmatch(note_id) or action not in ("restore", "dismiss"):
    raise PeerRefused("That note was not found.")
  copy = await asyncio.to_thread(_load_copy, project_id)
  if copy is None or not copy.token:
    raise AccessEnded("Your access to this project ended.")
  runtime = _runtime(project_id)
  peer = Peer(copy.host, copy.remote_project_id, copy.token)
  await peer.answer_note(note_id, action)
  runtime.notes = [note for note in runtime.notes if note["id"] != note_id]
  runtime.notes_at = 0.0
  nudge(project_id)


async def _sync(copy: _Copy, peer: Peer, runtime: _Runtime, sweep: bool) -> Outcome:
  project_id = copy.project_id
  feed = await peer.changes(copy.cursor)
  # The shared project's multi-file transactions are applied here whole,
  # below; the rest of its renames are made here as renames, first: the file
  # (with any edits made here) moves, and nothing is deleted and recreated.
  groups = _remote_groups(feed)
  await _apply_remote_moves(copy, feed, {change.get("id") for group in groups for change in group})
  bases = await asyncio.to_thread(_bases, project_id)
  hints, who, needs_sweep = _feed_paths(feed, bases)
  manifest = await peer.manifest() if (sweep or needs_sweep) else None
  rules = await asyncio.to_thread(project_scan.IgnoreRules.for_root, copy.root)
  local = await asyncio.to_thread(project_scan.scan, copy.root, rules, runtime.cache)
  if "" in local.unread or (bases and not local.files and local.complete):
    detail = ("This copy’s files are missing or can’t be read, so syncing is paused. "
              "Nothing was deleted from the shared project.")
    await asyncio.to_thread(_set_state, project_id, "paused", detail)
    return Outcome("paused", detail=detail)

  def tracked(path: str) -> bool:
    return project_scan.included(path, rules) and not local.unknown(path)

  # What is known of each shared file that may differ from its base; a path
  # not in here is SAME. Revisions equal to the base are this copy's echoes.
  remote: dict[str, Any] = {
    path: value for path, value in hints.items()
    if value is UNKNOWN or value != bases.get(path)
  }
  if manifest is not None:
    for path, revision in manifest.files.items():
      remote[path] = revision
    if manifest.complete:
      for path in bases:
        if path not in manifest.files and path not in manifest.oversized:
          remote[path] = None
    for path in manifest.oversized:
      remote.pop(path, None)
  local_changed = {path for path, revision in local.files.items() if revision != bases.get(path)}
  local_deleted = {path for path in bases if local.gone(path)}
  candidates = {path for path in (set(remote) | local_changed | local_deleted) if tracked(path)}

  work = _Pass(copy, peer, bases, local)
  # The shared project's transactions: every file staged (read and checked)
  # first, then all applied here in one local transaction, or none of it
  # this pass (read again from the first of them next pass).
  deferred_from = None
  for group in groups:
    fallback = Author(f"@{copy.from_handle}", f"remote:@{copy.from_handle}"[:72])
    done, deferred = await work.apply_remote_group(group, fallback)
    if deferred and deferred_from is None:
      deferred_from = min(change.get("id") or 0 for change in group) - 1
    candidates -= done
    local_changed -= done
    local_deleted -= done
  untouched_remote = {path for path in candidates if path not in remote or remote[path] == bases.get(path)}
  moved_here = await asyncio.to_thread(_moved_here, project_id, local_deleted, local)
  deleted_here = {path for path in local_deleted if path in candidates and (path in moved_here or path in untouched_remote)}
  # A folder renamed here goes as one move of the folder.
  settled = await work._folder_renames(deleted_here, moved_here)
  # Local changes made together (one transaction here, a multi-file agent
  # step say) go to the shared project as one changeset, renames included,
  # so it never holds part of one. The shared project's gateway combines
  # each file with whatever changed there meanwhile, so a transaction goes
  # whole even when some of its files changed on both sides.
  renamed = {new: old for old, new in moved_here.items() if old in deleted_here and old not in settled}
  changed_here = sorted(path for path in (local_changed | local_deleted) if path in candidates and path not in settled)
  groups = await asyncio.to_thread(_transaction_groups, project_id, changed_here, set(renamed))
  for txn_id, paths in groups.items():
    paths = [path for path in paths if path not in renamed.values()]
    moves = {new: old for new, old in renamed.items() if new in paths}
    try:
      done = await work.push_transaction(txn_id, paths, moves)
    except (PeerRefused, OSError) as exc:
      log.info("live copy %s left transaction %s for the next pass: %s", project_id, txn_id, exc)
      settled |= set(paths) | set(moves.values())  # never send part of it one by one
      continue
    settled |= done
    if done:
      settled |= set(moves.values())
  # Other renames: one move each, the file's edits following at its new path.
  settled |= await work.renames(
    deleted_here - settled,
    {path for path in local_changed & untouched_remote if path not in bases and path in candidates and path not in settled},
    {old: new for old, new in moved_here.items() if old not in settled},
  )
  ordered = sorted(candidates - settled)
  # A bounded pass; the rest is found again by the next pass's sweep.
  deferred = len(ordered) > MAX_PATHS_PER_PASS
  ordered = ordered[:MAX_PATHS_PER_PASS]
  for path in ordered:
    try:
      await work.reconcile(
        path, remote.get(path, SAME),
        who.get(path) or Author(f"@{copy.from_handle}", f"remote:@{copy.from_handle}"[:72]),
      )
    except (PeerRefused, WriteConflict, OSError) as exc:
      log.info("live copy %s left %s for the next pass: %s", project_id, path, exc)
      if path in remote:
        work.failed_remote = True
  await asyncio.to_thread(_announce, project_id, work.applied)
  if manifest is not None:
    runtime.swept_at = time.monotonic()
  runtime.sweep_needed = work.failed_remote or deferred or (runtime.sweep_needed and manifest is None)
  detail = None if local.complete else (
    f"Only the first {project_scan.MAX_TRACKED_FILES} files of this copy are synced."
  )
  if work.reported:
    runtime.notes_at = 0.0  # look for a note soon
  cursor = feed.cursor if deferred_from is None else max(deferred_from, copy.cursor or 0)
  await asyncio.to_thread(_set_state, project_id, "connected", detail, cursor=cursor, synced=True)
  return Outcome("connected", moved=work.moved, detail=detail)


class CopyUnavailable(Exception):
  """A live copy could not be made; the shared workspace still works."""


@dataclass(frozen=True)
class _Invite:
  id: str
  host: str
  remote_project_id: str
  handle: str
  token: str


def _accepted_invite(invite_id: str) -> _Invite:
  from app.routes.project_handle_invites import _unseal
  with SessionLocal() as db:
    row = db.get(models.ReceivedProjectInvite, invite_id)
    token = _unseal(row.access_token_sealed) if row is not None else None
    if row is None or row.status != "accepted" or not token or not row.remote_project_id:
      raise CopyUnavailable("Accept this invitation first.")
    if row.access_expires_at is not None and row.access_expires_at <= now_naive_utc():
      raise CopyUnavailable(f"Your access expired. Ask @{row.from_handle} to invite you again.")
    if not _PROJECT_ID_RE.fullmatch(row.remote_project_id):
      raise CopyUnavailable("The shared project has an unusable id.")
    return _Invite(row.id, row.from_host, row.remote_project_id, row.from_handle, token)


def copy_for_invite(db, invite: models.ReceivedProjectInvite) -> str | None:
  """The live local copy of the project this invitation shared, if any."""
  if not invite.remote_project_id:
    return None
  row = db.query(models.ProjectLiveCopy).join(
    models.Project, models.Project.id == models.ProjectLiveCopy.project_id,
  ).filter(
    models.ProjectLiveCopy.remote_host == invite.from_host,
    models.ProjectLiveCopy.remote_project_id == invite.remote_project_id,
    models.Project.deleted_at.is_(None),
  ).order_by(models.ProjectLiveCopy.created_at.desc()).first()
  return row.project_id if row is not None else None


def _relink(invite: _Invite) -> str | None:
  """Reuse this Möbius's copy of the same shared project (for example after
  being invited again): it continues with the new access, merging what
  changed on either side meanwhile."""
  with SessionLocal() as db:
    row = db.get(models.ReceivedProjectInvite, invite.id)
    project_id = copy_for_invite(db, row) if row is not None else None
    if project_id is None:
      return None
    link = db.get(models.ProjectLiveCopy, project_id)
    if link.invite_id != invite.id:
      link.invite_id = invite.id
      link.state, link.detail = "syncing", None
    db.commit()
  _runtime(project_id).sweep_needed = True
  return project_id


def _create_copy(invite: _Invite, snapshot: dict, files: list[tuple[str, bytes]]) -> str:
  from app.project_activity import append_project_change
  from app.project_retention import PROJECT_LIFECYCLE_LOCK
  from app.routes.project_copies import create_project_from_files
  project_id = str(uuid.uuid4())
  with PROJECT_LIFECYCLE_LOCK, SessionLocal() as db:
    project, _warning = create_project_from_files(
      db, project_id=project_id, name=snapshot["name"], project_type=snapshot["project_type"],
      files=files, origin={"live_copy": {"from_handle": invite.handle}},
    )
    try:
      db.add(models.ProjectLiveCopy(
        project_id=project.id, invite_id=invite.id, from_handle=invite.handle,
        remote_host=invite.host, remote_project_id=invite.remote_project_id,
        cursor=snapshot["cursor"], state="syncing",
      ))
      for path, data in files:
        db.add(models.ProjectLiveCopyFile(project_id=project.id, path=path, revision=project_versions.revision_of(data)))
        # Each file's starting version, kept and in this copy's change log:
        # what its first edits are made on, and the first of its versions.
        project_versions.keep(project.id, data)
        append_project_change(
          db, project_id=project.id, kind="file_saved", path=path, revision=project_versions.revision_of(data),
          actor_key=f"remote:@{invite.handle}"[:72], display_name=f"@{invite.handle}",
        )
      db.commit()
    except Exception:
      db.rollback()
      project.deleted_at = now_naive_utc()
      db.commit()
      raise
  return project_id


_creating: dict[str, asyncio.Lock] = {}


async def create_live_copy(invite_id: str) -> str:
  """Make (or find) this Möbius's live copy of an accepted invitation's
  project and start keeping it in step. Returns the local project id."""
  lock = _creating.setdefault(invite_id, asyncio.Lock())
  async with lock:
    invite = await settled.run_settled(_accepted_invite, invite_id)
    project_id = await settled.run_settled(_relink, invite)
    if project_id is None:
      peer = Peer(invite.host, invite.remote_project_id, invite.token)
      try:
        snapshot = await peer.snapshot()
      except (PeerUnavailable, PeerRefused, AccessEnded) as exc:
        raise CopyUnavailable(str(exc)) from exc
      gitignore = next((data for path, data in snapshot["files"] if path == ".gitignore"), b"")
      rules = project_scan.IgnoreRules(gitignore.decode("utf-8", errors="replace"))
      files = [
        (path, data) for path, data in snapshot["files"]
        if project_scan.included(path, rules) and len(data) <= project_scan.MAX_FILE_BYTES
      ]
      project_id = await settled.run_settled(_create_copy, invite, snapshot, files)
  nudge(project_id)
  return project_id


# -- keeping copies in step ------------------------------------------------------

def _active_copy_ids() -> set[str]:
  with SessionLocal() as db:
    return {project_id for (project_id,) in db.query(models.ProjectLiveCopy.project_id).join(
      models.Project, models.Project.id == models.ProjectLiveCopy.project_id,
    ).filter(
      models.Project.deleted_at.is_(None),
      models.ProjectLiveCopy.state != "ended",
    ).all()}


async def _listen_for_pushes(project_id: str) -> None:
  """Hold the shared project's change stream open and sync the moment it
  says the project changed. Only a wake: each pass reads the shared change
  log from this copy's own cursor, so a dropped or repeated push loses or
  doubles nothing. Polling in ``_sync_until_done`` goes on underneath, more
  slowly while pushes arrive. A shared project without the stream (an older
  Möbius), an unreachable one, or one that ended the stream (a pass then
  finds out why, renewing an expired pass if it can) is retried with
  growing waits; a copy that is no longer live stops it."""
  runtime = _runtime(project_id)
  delay = 1.0
  while True:
    copy = await asyncio.to_thread(_load_copy, project_id)
    if copy is None or not copy.live or not copy.token:
      return
    url = f"https://{copy.host}/api/projects/{copy.remote_project_id}/changes/stream"
    try:
      async with federation_websocket(url) as stream:
        await stream.send(json.dumps({"type": "hello", "token": copy.token, "after": None}))
        async for raw in stream:
          message = json.loads(raw) if isinstance(raw, str) else {}
          if message.get("type") == "ended":
            break
          if message.get("type") != "changes":
            continue
          if not runtime.pushed:
            runtime.pushed = True  # the first page only fixes the cursor
            delay = 1.0
            continue
          runtime.wake.set()
    except asyncio.CancelledError:
      raise
    except Exception as exc:  # unreachable, refused, closed or malformed
      log.info("live copy %s change stream unavailable: %s", project_id, type(exc).__name__)
    finally:
      if runtime.pushed:
        runtime.wake.set()  # pushes stopped: a pass looks now, polling resumes
      runtime.pushed = False
    await asyncio.sleep(delay)
    delay = min(delay * 2, PUSH_RETRY_MAX_S)


async def _follow_local_changes(project_id: str) -> None:
  """Sync the moment this copy's own change log moves (an edit made here by
  a person, an agent or a pull), so local edits reach the shared project at
  once rather than at the next poll. A pass with nothing to move adds no
  rows, so this never feeds itself."""
  from app import project_feed
  runtime = _runtime(project_id)
  with project_feed.Follow(project_id) as follow:
    while True:
      if await follow.changed(PUSH_IDLE_MAX_S):
        runtime.wake.set()


async def _keep_in_step(project_id: str) -> None:
  """Sync one copy until its access ends or it is deleted: at once when
  either side's change log moves, quickly while things change, slowing down
  when idle, backing off while offline."""
  runtime = _runtime(project_id)
  helpers = [
    asyncio.create_task(_listen_for_pushes(project_id), name=f"live-copy-push-{project_id}"),
    asyncio.create_task(_follow_local_changes(project_id), name=f"live-copy-local-{project_id}"),
  ]
  try:
    await _sync_until_done(project_id, runtime)
  finally:
    for helper in helpers:
      helper.cancel()
    await asyncio.gather(*helpers, return_exceptions=True)


async def _sync_until_done(project_id: str, runtime: _Runtime) -> None:
  delay = FAST_S
  first = True
  while True:
    sweep = first or time.monotonic() - runtime.swept_at >= SWEEP_S
    first = False
    # Clear the wake we are about to consume *before* the pass, so an edit
    # that arrives while the pass runs (after it has read the feed or scanned
    # files) stays signalled and triggers an immediate next pass instead of
    # waiting out the idle interval.
    runtime.wake.clear()
    try:
      outcome = await sync_once(project_id, sweep=sweep)
    except asyncio.CancelledError:
      raise
    except Exception as exc:  # one bad pass must not end the copy
      log.error("live copy %s sync failed: %s", project_id, exc, exc_info=True)
      runtime.sweep_needed = True
      await asyncio.to_thread(_set_state, project_id, "offline", "Syncing hit a problem; retrying.")
      outcome = Outcome("offline")
    if outcome.state in ("ended", "stopped"):
      return
    if outcome.state == "connected":
      # The idle cap stays at IDLE_MAX_S even while the stream is open: a push
      # only reports the *remote* side, but this pass is also the only thing
      # that scans local files, and a project agent's direct edits write no
      # change-log row (so _follow_local_changes never wakes) until its turn
      # ends. Slowing the pass would delay those edits reaching the shared
      # project, against this module's promise that either side syncs at once.
      delay = FAST_S if outcome.moved else min(delay * 1.5, IDLE_MAX_S)
    else:
      delay = min(max(delay * 2, 5.0), OFFLINE_MAX_S)
    try:
      await asyncio.wait_for(runtime.wake.wait(), delay)
    except TimeoutError:
      pass


async def supervise() -> None:
  """Run one sync loop per live copy, from boot on. New copies start when
  ``nudge`` is called; deleted or ended ones stop."""
  global _supervisor_wake
  _supervisor_wake = asyncio.Event()
  tasks: dict[str, asyncio.Task] = {}
  try:
    while True:
      try:
        wanted = await asyncio.to_thread(_active_copy_ids)
      except Exception as exc:
        log.error("live copy supervisor could not list copies: %s", exc, exc_info=True)
        wanted = set(tasks)
      for project_id, task in list(tasks.items()):
        if task.done() or project_id not in wanted:
          task.cancel()
          tasks.pop(project_id)
      for project_id in wanted - set(tasks):
        tasks[project_id] = asyncio.create_task(_keep_in_step(project_id), name=f"live-copy-{project_id}")
      _supervisor_wake.clear()
      try:
        await asyncio.wait_for(_supervisor_wake.wait(), SUPERVISE_S)
      except TimeoutError:
        pass
  finally:
    for task in tasks.values():
      task.cancel()
    await asyncio.gather(*tasks.values(), return_exceptions=True)


def _transaction_groups(project_id: str, paths: list[str], renamed: set[str] = frozenset()) -> dict[str, list[str]]:
  """Local changes that belong to one transaction here, by transaction id:
  the latest local change of each path names it. A transaction of one file
  counts when that file was renamed in it (``renamed``: new paths), so the
  rename and its edits go together."""
  groups: dict[str, list[str]] = {}
  with SessionLocal() as db:
    for path in paths:
      row = db.query(models.ProjectChange).filter(
        models.ProjectChange.project_id == project_id, models.ProjectChange.path == path,
      ).order_by(models.ProjectChange.id.desc()).first()
      if row is not None and row.txn_id and not row.actor_key.startswith("remote:"):
        groups.setdefault(row.txn_id, []).append(path)
  return {txn: sorted(group) for txn, group in groups.items() if len(group) > 1 or set(group) & renamed}

