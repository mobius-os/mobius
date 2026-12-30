"""Private app sharing: one private GitHub repository per shared app.

The sharer's accepted source goes to a private repository on their GitHub
account (``github_app_source``), and the people they invite become
collaborators on it. GitHub owns who has access; this module keeps only what
GitHub cannot answer:

- a share record per shared app (which repository, which accepted revision
  was last sent, when each person was invited), under ``private-shares/shares``;
- a received record per accepted invitation (who shared it), under
  ``private-shares/received``, so an installed shared app can say who it came
  from and tell lost access apart from a network failure.

GitHub gives every collaborator on a personal repository write access, so an
invitee could push to a share. An app installed from a share therefore takes
only a branch head the sharer pushed (``confirm_sharer_pushed``).

An invitee recognises an app invitation before they can read the repository
by its description, which starts with ``DESCRIPTION_PREFIX``.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
import json
import logging
from pathlib import Path
import re
from typing import Any
from urllib.parse import quote

import httpx

from app import github_auth
from app.config import get_settings
from app.github_app_source import github_api_client
from app.manifest_identity import parse_root_manifest, requested_manifest_source
from app.storage_io import atomic_write


log = logging.getLogger(__name__)

DESCRIPTION_PREFIX = "Möbius app · "
# GitHub refuses longer repository descriptions.
DESCRIPTION_MAX_CHARS = 350
# GitHub expires an unanswered repository invitation after seven days.
INVITATION_LIFETIME_DAYS = 7
REPOSITORY = re.compile(r"^[A-Za-z0-9_.-]{1,100}/[A-Za-z0-9_.-]{1,100}$")
REPOSITORY_NAME = re.compile(r"^[A-Za-z0-9_.-]{1,100}$")
GITHUB_LOGIN = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})$")
_SHA1 = re.compile(r"^[0-9a-f]{40}$")
_OID = re.compile(r"^[0-9a-f]{40,64}$")
_MAX_RECORD_BYTES = 64 * 1024
_MAX_RECORDS = 1000
_MAX_PEOPLE = 200


def default_repository_name(app_slug: str) -> str:
  """The private repository a first share creates when no name is given: ``mobius-<slug>``."""
  slug = re.sub(r"[^A-Za-z0-9_.-]+", "-", str(app_slug or "")).strip("-.") or "app"
  return f"mobius-{slug}"[:100].lower()


class PrivateShareStateError(RuntimeError):
  """A saved share or received record is unreadable or invalid."""


def _root() -> Path:
  return Path(get_settings().data_dir) / "private-shares"


def _directory(kind: str) -> Path:
  directory = _root() / kind
  for path in (_root(), directory):
    if path.is_symlink() or path.exists() and not path.is_dir():
      raise PrivateShareStateError("The saved private-sharing state is invalid.")
  return directory


def _now() -> str:
  return datetime.now(UTC).isoformat()


def _read_json(path: Path) -> dict[str, Any] | None:
  try:
    if path.is_symlink() or path.stat().st_size > _MAX_RECORD_BYTES:
      raise PrivateShareStateError("The saved private-sharing state is invalid.")
    payload = json.loads(path.read_text(encoding="utf-8"))
  except FileNotFoundError:
    return None
  except (OSError, ValueError) as exc:
    raise PrivateShareStateError("The saved private-sharing state is invalid.") from exc
  if not isinstance(payload, dict):
    raise PrivateShareStateError("The saved private-sharing state is invalid.")
  return payload


def _write_json(path: Path, payload: dict[str, Any]) -> None:
  path.parent.mkdir(parents=True, exist_ok=True)
  atomic_write(path, json.dumps(payload, ensure_ascii=False, sort_keys=True) + "\n")


def _record_paths(kind: str) -> list[Path]:
  directory = _directory(kind)
  if not directory.is_dir():
    return []
  paths = sorted(directory.glob("*.json"))
  if len(paths) > _MAX_RECORDS:
    raise PrivateShareStateError("There are too many saved private-sharing records.")
  return paths


# --- Repository description: how an invitee recognises an app invite ---------


def _one_line(value: object) -> str:
  return " ".join(str(value or "").split())


def share_description(app_name: str, summary: str) -> str:
  """``Möbius app · <name>: <summary>``, within GitHub's description limit.

  The name loses any ``": "`` so the first one always ends it.
  """
  name = _one_line(app_name).replace(": ", " - ") or "App"
  text = f"{DESCRIPTION_PREFIX}{name}"
  summary = _one_line(summary)
  if summary:
    text = f"{text}: {summary}"
  if len(text) > DESCRIPTION_MAX_CHARS:
    text = text[:DESCRIPTION_MAX_CHARS - 1].rstrip() + "…"
  return text


def parse_share_description(description: object) -> tuple[str, str] | None:
  """The app name and summary of a shared app's repository, else None."""
  if not isinstance(description, str) or not description.startswith(DESCRIPTION_PREFIX):
    return None
  name, _, summary = description[len(DESCRIPTION_PREFIX):].partition(": ")
  name = name.strip()
  return (name, summary.strip()) if name else None


# --- Share records (sharer) ---------------------------------------------------


@dataclass
class ShareRecord:
  """One app this owner shares privately, and what was last sent."""

  app_id: int
  app_slug: str
  repository_name: str
  repository: str
  repository_id: int
  sent_commit: str
  source_commit: str
  sent_at: str
  created_at: str
  # Lowercased login -> {"login", "invited_at"}; GitHub stays the authority
  # on who is invited or joined, this only remembers when.
  invited: dict[str, dict[str, str]] = field(default_factory=dict)

  @property
  def owner_login(self) -> str:
    return self.repository.split("/", 1)[0]

  def validate(self) -> None:
    valid_people = (
      isinstance(self.invited, dict)
      and len(self.invited) <= _MAX_PEOPLE
      and all(
        isinstance(key, str) and isinstance(value, dict)
        and GITHUB_LOGIN.fullmatch(str(value.get("login") or ""))
        and key == str(value.get("login")).casefold()
        and isinstance(value.get("invited_at"), str)
        and len(value["invited_at"]) <= 64
        for key, value in self.invited.items()
      )
    )
    if (
      not isinstance(self.app_id, int) or self.app_id <= 0
      or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", self.app_slug)
      or not REPOSITORY_NAME.fullmatch(self.repository_name)
      or not REPOSITORY.fullmatch(self.repository)
      or self.repository.split("/", 1)[1].casefold() != self.repository_name.casefold()
      or not isinstance(self.repository_id, int) or self.repository_id <= 0
      or not _OID.fullmatch(self.sent_commit)
      or not _SHA1.fullmatch(self.source_commit)
      or not 1 <= len(self.sent_at) <= 64
      or not 1 <= len(self.created_at) <= 64
      or not valid_people
    ):
      raise PrivateShareStateError("The saved private share is invalid.")


def _share_path(app_id: int) -> Path:
  return _directory("shares") / f"app-{int(app_id)}.json"


def _decode_share(payload: dict[str, Any]) -> ShareRecord:
  try:
    record = ShareRecord(
      app_id=payload["app_id"],
      app_slug=str(payload["app_slug"]),
      repository_name=str(payload["repository_name"]),
      repository=str(payload["repository"]),
      repository_id=payload["repository_id"],
      sent_commit=str(payload["sent_commit"]),
      source_commit=str(payload["source_commit"]),
      sent_at=str(payload["sent_at"]),
      created_at=str(payload["created_at"]),
      invited=payload.get("invited") or {},
    )
  except (KeyError, TypeError) as exc:
    raise PrivateShareStateError("The saved private share is invalid.") from exc
  record.validate()
  return record


def read_share(app_id: int, app_slug: str) -> ShareRecord | None:
  """This app's share record; one left by a deleted app of the same id is not."""
  payload = _read_json(_share_path(app_id))
  if payload is None:
    return None
  record = _decode_share(payload)
  return record if record.app_slug == app_slug else None


def list_shares() -> list[ShareRecord]:
  return [
    _decode_share(payload)
    for payload in (_read_json(path) for path in _record_paths("shares"))
    if payload is not None
  ]


def write_share(record: ShareRecord) -> None:
  record.validate()
  _write_json(_share_path(record.app_id), asdict(record))


def delete_share(app_id: int) -> None:
  try:
    _share_path(app_id).unlink()
  except FileNotFoundError:
    pass


def new_share(
  *,
  app_id: int,
  app_slug: str,
  repository_name: str,
  repository: str,
  repository_id: int,
  sent_commit: str,
  source_commit: str,
) -> ShareRecord:
  now = _now()
  return ShareRecord(
    app_id=app_id,
    app_slug=app_slug,
    repository_name=repository_name,
    repository=repository,
    repository_id=repository_id,
    sent_commit=sent_commit,
    source_commit=source_commit,
    sent_at=now,
    created_at=now,
  )


def remember_invited(record: ShareRecord, login: str, invited_at: str) -> None:
  record.invited[login.casefold()] = {"login": login, "invited_at": invited_at[:64]}


def forget_invited(record: ShareRecord, login: str) -> None:
  record.invited.pop(login.casefold(), None)


# --- Received records (invitee) -----------------------------------------------


@dataclass
class ReceivedRecord:
  """One accepted invitation: which repository, who shared it, and the app's
  name from the repository description (empty in records from before it was
  kept)."""

  repository: str
  repository_id: int
  from_login: str
  from_avatar_url: str
  accepted_at: str
  left_at: str = ""
  app_name: str = ""

  def validate(self) -> None:
    if (
      not REPOSITORY.fullmatch(self.repository)
      or not isinstance(self.repository_id, int) or self.repository_id <= 0
      or not GITHUB_LOGIN.fullmatch(self.from_login)
      or len(self.from_avatar_url) > 512
      or not 1 <= len(self.accepted_at) <= 64
      or len(self.left_at) > 64
      or len(self.app_name) > DESCRIPTION_MAX_CHARS
    ):
      raise PrivateShareStateError("The saved shared app is invalid.")


def _received_path(repository_id: int) -> Path:
  return _directory("received") / f"repository-{int(repository_id)}.json"


def _decode_received(payload: dict[str, Any]) -> ReceivedRecord:
  try:
    record = ReceivedRecord(
      repository=str(payload["repository"]),
      repository_id=payload["repository_id"],
      from_login=str(payload["from_login"]),
      from_avatar_url=str(payload.get("from_avatar_url") or ""),
      accepted_at=str(payload["accepted_at"]),
      left_at=str(payload.get("left_at") or ""),
      app_name=str(payload.get("app_name") or ""),
    )
  except (KeyError, TypeError) as exc:
    raise PrivateShareStateError("The saved shared app is invalid.") from exc
  record.validate()
  return record


def list_received() -> list[ReceivedRecord]:
  return [
    _decode_received(payload)
    for payload in (_read_json(path) for path in _record_paths("received"))
    if payload is not None
  ]


def write_received(record: ReceivedRecord) -> None:
  """Save one received record, replacing any for an earlier repository of its name.

  A sharer whose repository was deleted shares the app again into a new
  repository of the same name, with a new id. The earlier record names a
  repository that no longer exists, so it would refuse installs of the new
  one and list it a second time; installed apps are matched by name. The
  record accepted last holds the name, so re-saving an older one (a left
  share, or a name filled in) never replaces a newer share.
  """
  record.validate()
  name = record.repository.casefold()
  replaced = []
  for path in _record_paths("received"):
    try:
      payload = _read_json(path)
      earlier = _decode_received(payload) if payload is not None else None
    except PrivateShareStateError:
      continue  # Unreadable: never this repository's record to replace.
    if (
      earlier is not None and earlier.repository_id != record.repository_id
      and earlier.repository.casefold() == name
      and earlier.accepted_at <= record.accepted_at
    ):
      replaced.append(path)
  _write_json(_received_path(record.repository_id), asdict(record))
  for path in replaced:
    try:
      path.unlink()
    except FileNotFoundError:
      pass


def new_received(
  *, repository: str, repository_id: int, from_login: str, from_avatar_url: str,
  app_name: str = "",
) -> ReceivedRecord:
  return ReceivedRecord(
    repository=repository,
    repository_id=repository_id,
    from_login=from_login,
    from_avatar_url=from_avatar_url[:512],
    accepted_at=_now(),
    app_name=app_name[:DESCRIPTION_MAX_CHARS],
  )


def shared_with_owner(
  repository: Any, *, account: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
  """A Möbius app someone shared with the owner, from GitHub's repository
  metadata, else None.

  A share is a private repository on the sharer's personal account whose
  description starts with ``DESCRIPTION_PREFIX``. One owned by the connected
  ``account`` (``github_auth.read_state()``) is the owner's own, and one owned
  by an organization is an ordinary private app repository.
  """
  if not isinstance(repository, dict) or repository.get("private") is not True:
    return None
  described = parse_share_description(repository.get("description"))
  full_name = str(repository.get("full_name") or "")
  repository_id = repository.get("id")
  owner = repository.get("owner") if isinstance(repository.get("owner"), dict) else {}
  login = str(owner.get("login") or full_name.split("/", 1)[0])
  if (
    described is None or not REPOSITORY.fullmatch(full_name)
    or not isinstance(repository_id, int) or repository_id <= 0
    or not GITHUB_LOGIN.fullmatch(login)
    or str(owner.get("type") or "User") != "User"
  ):
    return None
  if account:
    account_id = str(account.get("user_id") or "")
    account_login = str(account.get("login") or "").casefold()
    if (
      account_id and str(owner.get("id") or "") == account_id
      or account_login and login.casefold() == account_login
    ):
      return None
  return {
    "repository": full_name,
    "repository_id": repository_id,
    "from_login": login,
    "from_avatar_url": str(owner.get("avatar_url") or ""),
    "app_name": described[0],
    "default_branch": str(repository.get("default_branch") or "main"),
  }


def adopt_received(share: dict[str, Any]) -> ReceivedRecord:
  """The received record for one share (``shared_with_owner``), kept if new.

  An invitation accepted on github.com never passes through the accept
  route, so an install from its address may be the first this instance hears
  of it.
  """
  for record in list_received():
    if record.repository_id == share["repository_id"]:
      return record
  record = new_received(
    repository=share["repository"],
    repository_id=share["repository_id"],
    from_login=share["from_login"],
    from_avatar_url=share["from_avatar_url"],
    app_name=share["app_name"],
  )
  write_received(record)
  return record


def find_received(repository: str) -> ReceivedRecord | None:
  wanted = repository.casefold()
  return next(
    (record for record in list_received() if record.repository.casefold() == wanted),
    None,
  )


def received_for_source(
  manifest_url: str | None, source_identity: str | None,
  records: list[ReceivedRecord] | None = None,
) -> ReceivedRecord | None:
  """The accepted share an installed app came from, matched by its source.

  A permanent ``github:<id>`` source identity survives a repository rename;
  otherwise the raw GitHub manifest address names the repository.

  Unreadable records answer None here, which suits listing shared apps.
  Installs and updates decide whether to check a source, so they read the
  records themselves and pass them (``install.shared_source``): an
  unreadable record refuses them instead.
  """
  try:
    candidates = list_received() if records is None else records
  except PrivateShareStateError:
    log.warning("private shares: the received records are unreadable")
    return None
  if not candidates:
    return None
  identity = str(source_identity or "")
  if identity.startswith("github:") and identity[7:].isdigit():
    repository_id = int(identity[7:])
    for record in candidates:
      if record.repository_id == repository_id:
        return record
  root = (
    parse_root_manifest(requested_manifest_source(manifest_url)[0])
    if manifest_url else None
  )
  if root is None:
    return None
  owner, repo = root.repository
  wanted = f"{owner}/{repo}"
  return next(
    (record for record in candidates if record.repository.casefold() == wanted),
    None,
  )


# --- Sharer-pushed heads (invitee) --------------------------------------------


class UnconfirmedSharedSource(Exception):
  """GitHub does not confirm that the sharer pushed a shared app's branch head.

  Someone else the sharer invited may have pushed it, or GitHub could not be
  asked. Either way it is not the sharer's version, so it is neither offered
  as an update nor installed.
  """


async def confirm_sharer_pushed(record: ReceivedRecord, ref: str, commit: str) -> None:
  """Raise ``UnconfirmedSharedSource`` unless the sharer pushed ``commit`` to ``ref``.

  GitHub's activity log records who moved each branch, whatever a commit's
  author fields claim. The branch's latest change must have set it to
  ``commit``, and its actor must be the repository's owner. Comparing account
  ids, not logins, keeps a renamed account or repository working.
  """
  token = github_auth.get_token()
  if not token:
    raise UnconfirmedSharedSource("GitHub is not connected.")
  branch = ref if ref.startswith("refs/") else f"refs/heads/{ref}"
  try:
    async with github_api_client(token, timeout=20) as github:
      repository = await github.get(f"/repositories/{record.repository_id}")
      repository.raise_for_status()
      details = repository.json()
      full_name = str(details.get("full_name") or "")
      owner_id = (details.get("owner") or {}).get("id")
      if not REPOSITORY.fullmatch(full_name) or not isinstance(owner_id, int):
        raise UnconfirmedSharedSource("GitHub did not describe the repository.")
      activity = await github.get(
        f"/repos/{quote(full_name, safe='/')}/activity",
        params={"ref": branch, "direction": "desc", "per_page": 1},
      )
      activity.raise_for_status()
      latest = activity.json()
  except (httpx.HTTPError, ValueError, AttributeError) as exc:
    raise UnconfirmedSharedSource("GitHub could not confirm who pushed it.") from exc
  entry = latest[0] if isinstance(latest, list) and latest else None
  actor = entry.get("actor") if isinstance(entry, dict) else None
  if (
    not isinstance(actor, dict)
    or actor.get("id") != owner_id
    or str(entry.get("after") or "").lower() != commit.lower()
  ):
    raise UnconfirmedSharedSource(
      "The sharer did not push this version of the shared app.",
    )
