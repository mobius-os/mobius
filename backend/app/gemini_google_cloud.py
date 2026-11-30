"""Google Cloud sign-in for the built-in Gemini provider, without gcloud.

It reuses the connectors' Google-account sign-in (``connector_oauth``): the
Cloud SDK's published installed-app client and Google's hosted "copy this code"
page, exactly as ``gcloud auth login --no-launch-browser`` does, so Möbius
neither ships gcloud nor registers a Google app of its own. The owner opens the
link, approves, pastes the code, then picks the Cloud project Gemini bills to.
Requests reach Gemini on that project's Agent Platform with a Bearer token.

The grant is one small file: the project and the sealed access and refresh
tokens. Tokens are refreshed here, before they expire, with the same refresh
call the connectors use. A new sign-in waits as ``pending`` until the owner
picks a project, and the project is proven with one Gemini call before the
pending grant replaces anything, so signing in again never drops a working
connection. A grant Möbius stops using is revoked at Google.

The lock guards only the grant file's reads and writes, never a network call:
async routes take it on the event loop, so holding it across a slow token
refresh would freeze the whole server.
"""

from __future__ import annotations

import asyncio
import json
import threading
import time
from pathlib import Path
from typing import Any

from app import connector_oauth as oauth
from app import connectors as core
from app.storage_io import atomic_write

_FLOW_PURPOSE = "gemini-google-cloud"
_TOKEN_RESOURCE = "https://aiplatform.googleapis.com"
_REFRESH_SKEW_SECONDS = 120
_DEFAULT_TTL_SECONDS = 3600
# Google answers these for a project or sign-in it will not serve; any other
# status (a 429, a 5xx, a missing route) says nothing about the project.
_REFUSED_STATUSES = frozenset({400, 401, 403})
_lock = threading.Lock()


class GoogleCloudSignInError(RuntimeError):
  """A sign-in step failed; the message is shown to the owner."""


def _grant_file(data_dir: str) -> Path:
  return Path(data_dir) / "cli-auth" / "gemini" / "google-cloud.json"


def _read(data_dir: str) -> dict[str, Any]:
  try:
    record = json.loads(_grant_file(data_dir).read_text())
  except (OSError, ValueError):
    return {}
  return record if isinstance(record, dict) else {}


def _write(data_dir: str, record: dict[str, Any]) -> None:
  path = _grant_file(data_dir)
  path.parent.mkdir(parents=True, exist_ok=True)
  atomic_write(path, json.dumps(record))


def _sealed(tokens: dict, previous: dict[str, Any]) -> dict[str, Any]:
  """The stored token fields for a token response; a refresh keeps the old refresh token."""
  expires_in = tokens.get("expires_in")
  ttl = expires_in if isinstance(expires_in, (int, float)) and 0 < expires_in <= 86400 else _DEFAULT_TTL_SECONDS
  refresh = tokens.get("refresh_token")
  return {
    "access": core.encrypt_oauth(str(tokens["access_token"])),
    "refresh": core.encrypt_oauth(str(refresh)) if refresh else previous.get("refresh"),
    "expires_at": time.time() + ttl,
  }


def start() -> str:
  """Google's sign-in link. The PKCE verifier travels sealed in ``state``."""
  verifier, challenge = oauth.generate_pkce()
  state = oauth.seal_flow({"purpose": _FLOW_PURPOSE, "verifier": verifier})
  client_id, _ = oauth.gcloud_client_identity()
  return oauth.gcloud_authorization_url(client_id, challenge, state)


async def accept_code(data_dir: str, code: str, state: str) -> list[dict]:
  """Exchange the pasted code and return the owner's Cloud projects to pick from."""
  flow = oauth.open_flow(state)
  if not flow or flow.get("purpose") != _FLOW_PURPOSE:
    raise GoogleCloudSignInError("The sign-in expired. Start it again.")
  client_id, client_secret = oauth.gcloud_client_identity()
  try:
    tokens = await oauth.gcloud_exchange_code(client_id, client_secret, code, flow["verifier"])
  except oauth.OAuthError as exc:
    raise GoogleCloudSignInError("Google did not accept that code. Start the sign-in again.") from exc
  except core.ConnectorError as exc:
    raise GoogleCloudSignInError("Could not reach Google. Please try again.") from exc
  if not tokens.get("refresh_token"):
    raise GoogleCloudSignInError("Google did not grant lasting access. Start the sign-in again.")
  with _lock:
    record = _read(data_dir)
    replaced = record.get("pending")
    _write(data_dir, {**record, "pending": _sealed(tokens, {})})
  await _revoke(replaced)
  return await oauth.list_google_projects(str(tokens["access_token"]))


async def choose_project(data_dir: str, project_id: str, name: str | None = None) -> None:
  """Finish the sign-in: the pending grant replaces any earlier one, which is revoked.

  One Gemini call on the chosen project proves it works first; a refused or
  unreachable check leaves the current connection and the pending sign-in as
  they were.
  """
  project_id = project_id.strip()
  label = (name or "").strip()[:200] or project_id
  if not oauth.valid_gcloud_project_id(project_id):
    raise GoogleCloudSignInError("Choose a Google Cloud project, such as my-project-123.")
  with _lock:
    pending = _read(data_dir).get("pending")
  if not pending:
    raise GoogleCloudSignInError("The sign-in expired. Start it again.")
  await _check_project(_pending_token(pending), project_id)
  with _lock:
    record = _read(data_dir)
    if record.get("pending") != pending:
      raise GoogleCloudSignInError("The sign-in changed. Start it again.")
    _write(data_dir, {"project": project_id, "project_name": label, **pending})
  if record.get("refresh") != pending.get("refresh"):
    await _revoke(record)


def _pending_token(pending: dict[str, Any]) -> str:
  """The pending grant's access token, which only has to last until the project is checked."""
  try:
    if float(pending.get("expires_at") or 0) - time.time() > _REFRESH_SKEW_SECONDS:
      return core.decrypt_oauth(pending["access"])
  except (core.ConnectorError, KeyError, ValueError):
    pass
  raise GoogleCloudSignInError("The sign-in expired. Start it again.")


async def _check_project(token: str, project_id: str) -> None:
  """Count one token on the project's Agent Platform, as the relay will call it."""
  from app.providers import GEMINI_DECLARATION
  url = f"{endpoint_root(project_id)}/models/{GEMINI_DECLARATION['default_model']}:countTokens"
  try:
    status, _, _ = await oauth.oauth_json_request(
      "POST", url,
      headers={"Authorization": f"Bearer {token}", "x-goog-user-project": project_id},
      json_body={"contents": [{"role": "user", "parts": [{"text": "hi"}]}]},
      timeout_seconds=15.0,
    )
  except core.ConnectorError as exc:
    raise GoogleCloudSignInError("Could not check the project with Google. Please try again.") from exc
  if status in _REFUSED_STATUSES:
    raise GoogleCloudSignInError(
      f"Google did not accept {project_id} for Gemini. The project needs billing and the "
      "Agent Platform API turned on, and your account needs access to it."
    )
  if not 200 <= status < 300:
    raise GoogleCloudSignInError("Could not check the project with Google. Please try again.")


def project(data_dir: str) -> str | None:
  """The signed-in project, or None when Google Cloud is not connected."""
  record = _read(data_dir)
  value = record.get("project")
  if record.get("refresh") and isinstance(value, str) and oauth.valid_gcloud_project_id(value):
    return value
  return None


def project_label(data_dir: str) -> dict[str, str] | None:
  """The connected project's id and display name, for Settings."""
  project_id = project(data_dir)
  if project_id is None:
    return None
  name = _read(data_dir).get("project_name")
  return {"id": project_id, "name": name if isinstance(name, str) and name else project_id}


def endpoint_root(project_id: str) -> str:
  return f"https://aiplatform.googleapis.com/v1/projects/{project_id}/locations/global/publishers/google"


def access_token(data_dir: str) -> str | None:
  """A current access token, refreshed when it is about to expire.

  Runs on a worker thread (the relay reads credentials off the event loop), so
  the connectors' async refresh call runs in its own short loop, outside the
  lock. The new token is stored only if the grant is still the one that was
  refreshed; a sign-out or a new sign-in meanwhile wins. A revoked or
  undecryptable grant signs Gemini out; a transient failure keeps the last token.
  """
  with _lock:
    record = _read(data_dir)
  if not record.get("refresh") or not record.get("project"):
    return None
  try:
    if float(record.get("expires_at") or 0) - time.time() > _REFRESH_SKEW_SECONDS:
      return core.decrypt_oauth(record["access"])
    tokens = _refresh(record)
  except oauth.OAuthError:
    return _signed_out(data_dir, record)
  except core.ConnectorError as exc:
    if exc.transient:
      return core.decrypt_oauth(record["access"])
    return _signed_out(data_dir, record)
  with _lock:
    current = _read(data_dir)
    if current.get("refresh") == record["refresh"]:
      _write(data_dir, {**current, **_sealed(tokens, current)})
      return str(tokens["access_token"])
  return access_token(data_dir)


def _refresh(record: dict[str, Any]) -> dict:
  client_id, client_secret = oauth.gcloud_client_identity()
  return asyncio.run(oauth.refresh_tokens(
    oauth.gcloud_discovery(_TOKEN_RESOURCE), client_id, client_secret,
    core.decrypt_oauth(record["refresh"]),
  ))


def _signed_out(data_dir: str, record: dict[str, Any]) -> None:
  """Remove a grant Google refused, unless it was replaced while that was being found out."""
  with _lock:
    if _read(data_dir).get("refresh") == record.get("refresh"):
      _grant_file(data_dir).unlink(missing_ok=True)


async def forget(data_dir: str) -> None:
  """Remove the sign-in and revoke it at Google; other Gemini keys are untouched."""
  with _lock:
    record = _read(data_dir)
    _grant_file(data_dir).unlink(missing_ok=True)
  await _revoke(record)
  await _revoke(record.get("pending"))


async def _revoke(grant: dict[str, Any] | None) -> None:
  """Best-effort revoke of a sealed grant at Google; revoking the refresh token ends the grant."""
  sealed = (grant or {}).get("refresh")
  if not sealed:
    return
  try:
    token = core.decrypt_oauth(sealed)
    await oauth.oauth_json_request(
      "POST", oauth.gcloud_discovery(_TOKEN_RESOURCE).revocation_endpoint,
      form={"token": token}, timeout_seconds=10.0,
    )
  except core.ConnectorError:
    return
