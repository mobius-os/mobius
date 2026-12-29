"""Password hashing and JWT utilities."""

import hashlib
import hmac
import os
import tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Optional

import bcrypt
import jwt
from jwt.exceptions import InvalidTokenError

from app import launcher_side
from app.browser_access import BrowserLineage
from app.config import get_settings

# The launcher a token's sign-in belongs to (launcher_side.session_issuer).
ISSUER_CLAIM = "idp"


# A tool-using turn can legitimately stay alive for many hours: long builds,
# local model runs, and restart-gated platform work all keep the same provider
# subprocess and therefore the same injected token.  Two hours stranded those
# turns mid-build even though the owner session and logical chat run were still
# valid.  Keep this much shorter than the 30-day login token, but long enough
# for a full-day agent run plus ordinary scheduling/cleanup overhead. The
# exact-run check in deps._resolve_owner revokes it as soon as that run ends.
AGENT_RUN_TOKEN_TTL = timedelta(hours=26)


# bcrypt ignores bytes after the first 72. Pre-hashing new passwords makes the
# full UTF-8 input significant while retaining bcrypt's salt and work factor.
# The prefix makes the format self-describing so hashes created by older Mobius
# versions can still be verified and upgraded after a successful login.
PASSWORD_HASH_PREFIX = "bcrypt-sha256$v1$"

# bcrypt work factor for new hashes (about 0.2 s of CPU each). Verification
# reads the cost from the stored hash, so changing this never affects existing
# credentials. The backend test suite lowers it to bcrypt's minimum in
# tests/conftest.py; test_password_hashing.py guards the shipped value.
BCRYPT_ROUNDS = 12

# Stored for an owner that has no browser password yet (a desktop-bootstrapped
# machine, where sign-in goes through the desktop pass). Real hashes always
# start with ``PASSWORD_HASH_PREFIX`` or a legacy ``$2`` bcrypt string, so a '!'
# can never collide with one. ``verify_password`` already returns False for it,
# so browser login stays closed until the owner sets a password; it is the
# marker ``update-owner-credentials.py`` reads to allow that first password with
# no current one to verify.
UNUSABLE_PASSWORD_HASH = "!"


def password_is_set(hashed: str) -> bool:
  """False only for the unusable marker left when no password was ever set."""
  return not hashed.startswith("!")


def _password_digest(password: str) -> bytes:
  """Returns a fixed-width bcrypt input derived from the full password."""
  return hashlib.sha256(password.encode("utf-8")).hexdigest().encode("ascii")


def hash_password(password: str) -> str:
  """Returns a versioned bcrypt hash covering the full password."""
  bcrypt_hash = bcrypt.hashpw(
    _password_digest(password), bcrypt.gensalt(rounds=BCRYPT_ROUNDS)
  ).decode("ascii")
  return PASSWORD_HASH_PREFIX + bcrypt_hash


def verify_password(plain: str, hashed: str) -> bool:
  """Verifies current hashes and legacy raw-bcrypt hashes."""
  try:
    if hashed.startswith(PASSWORD_HASH_PREFIX):
      bcrypt_hash = hashed[len(PASSWORD_HASH_PREFIX):]
      candidate = _password_digest(plain)
    else:
      # Older Mobius releases passed the raw first 72 bytes to bcrypt. Keep
      # this path indefinitely so existing local installations can sign in.
      bcrypt_hash = hashed
      candidate = plain.encode("utf-8")[:72]
    return bcrypt.checkpw(candidate, bcrypt_hash.encode("ascii"))
  except (AttributeError, TypeError, ValueError):
    return False


def password_needs_rehash(hashed: str) -> bool:
  """Returns True for a legacy hash that should migrate after login."""
  return not hashed.startswith(PASSWORD_HASH_PREFIX)


def create_access_token(
  data: dict,
  expires_delta: Optional[timedelta] = None,
  token_epoch: Optional[int] = None,
  *,
  browser: BrowserLineage | None = None,
) -> str:
  """Creates and returns a signed JWT from the given payload.

  When `token_epoch` is given it is stamped as the `epoch` claim so the
  owner-resolving dependency can revoke the token by bumping the
  owner's `token_epoch` (see models.Owner.token_epoch and
  deps._resolve_owner). Every token that acts for the owner must carry
  it: the resolver rejects a token without one. Only tokens that never
  reach the resolver omit it (the mobius.you sign-in handoff cookie and
  the anonymous public-app token).
  """
  settings = get_settings()
  payload = data.copy()
  if browser is not None:
    # Every bearer derived from a guest keeps its grant (and session) lineage;
    # deps._resolve_owner rechecks it on every use.
    payload.update(browser.claims())
  expire = datetime.now(UTC) + (
    expires_delta or timedelta(days=30)
  )
  payload["exp"] = expire
  if token_epoch is not None:
    payload["epoch"] = token_epoch
  payload[ISSUER_CLAIM] = launcher_side.session_issuer()
  return jwt.encode(
    payload, settings.secret_key, algorithm="HS256"
  )


def write_service_token(username: str, token_epoch: int) -> None:
  """Re-mint the 90-day owner token at /data/service-token.txt (mode 0600).

  The Host controller authenticates its cutover drain with this file. It is
  stamped with the owner's token_epoch so "sign out everywhere" revokes it
  too, which is why callers re-mint it instead of trusting the boot copy.
  Rename-over-temp keeps readers from ever seeing a truncated token.
  """
  token = create_access_token(
    {"sub": username},
    expires_delta=timedelta(days=90),
    token_epoch=token_epoch,
  )
  data_dir = get_settings().data_dir
  fd, temp = tempfile.mkstemp(dir=data_dir, prefix=".service-token-")
  try:
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
      handle.write(token)
      handle.flush()
      os.fsync(handle.fileno())
    os.replace(temp, os.path.join(data_dir, "service-token.txt"))
  finally:
    Path(temp).unlink(missing_ok=True)


def refresh_service_token(username: str, token_epoch: int) -> bool:
  """Re-mint the saved service token unless it is current and has a month left.

  Runs at every start, once the launcher sign-in is settled: the token names
  its launcher. Also how it comes back after "sign out everywhere".
  """
  try:
    saved = launcher_side.read_control_file(
      Path(get_settings().data_dir, "service-token.txt"), 4096,
    )
  except (OSError, ValueError):
    saved = ""
  claims = decode_access_token(saved) or {}
  month_ahead = (datetime.now(UTC) + timedelta(days=30)).timestamp()
  if (
    claims.get("sub") == username and claims.get("epoch") == token_epoch
    and claims.get("exp", 0) > month_ahead
  ):
    return False
  write_service_token(username, token_epoch)
  return True


def create_agent_token(
  chat_id: str,
  owner_username: str,
  token_epoch: int,
  *,
  run_id: str | None = None,
  delegation_id: str | None = None,
  delegation_chat: str | None = None,
  expires_delta: timedelta = AGENT_RUN_TOKEN_TTL,
  browser: BrowserLineage | None = None,
  grant: dict[str, Any] | None = None,
) -> str:
  """Create the owner bearer used by one ordinary interactive chat agent.

  The token deliberately remains owner-scoped for the platform's existing
  agent API surface.  ``agent_chat`` is an additional binding used only by
  capabilities where the browser grants authority to the agent in one exact
  chat, such as live screen control.  A normal owner login or service token
  lacks that claim and therefore cannot impersonate the chat-side participant
  at those narrow routes. ``agent_run`` additionally expires this bearer with
  its physical run.
  """
  if (delegation_id is None) != (delegation_chat is None):
    raise ValueError("delegation identity and chat must be supplied together")
  if delegation_chat is not None and delegation_chat != chat_id:
    raise ValueError("delegation chat must match the agent chat")
  claims = {"sub": owner_username, "agent_chat": chat_id}
  if run_id is not None:
    claims["agent_run"] = run_id
  if delegation_id is not None:
    # Keep the bearer owner-scoped so a delegated agent receives the same
    # owner-approved tools as its parent.  These extra claims do not reduce
    # generic owner authority; they let the delegation control plane preserve
    # direct-child and read-to-write-escalation rules when this bearer
    # calls back into /api/delegations.
    claims["delegation_id"] = delegation_id
    claims["delegation_chat"] = delegation_chat
  if grant is not None:
    # A confined project room's grant (agent_roles.AgentKey): the key
    # allow-list and the Agent Gateway hold this bearer to it.
    claims.update({k: v for k, v in grant.items() if k not in claims})
  return create_access_token(
    claims,
    expires_delta=expires_delta,
    token_epoch=token_epoch,
    browser=browser,
  )


# The JWT scope of a token minted for an app service answering an anonymous
# public request (create_app_token(service="public")).
PUBLIC_SERVICE_SCOPE = "public_service"


def create_app_token(
  app_id: int,
  owner_username: str,
  token_epoch: int,
  app_nonce: str,
  *,
  consent: str | None = None,
  expires_delta: timedelta = timedelta(hours=8),
  delegation_id: str | None = None,
  delegation_chat: str | None = None,
  service: str | None = None,
  browser: BrowserLineage | None = None,
  via_agent_chat: str | None = None,
) -> str:
  """Creates a short-lived JWT scoped to a specific mini-app.

  Carries the owner's `token_epoch` so a "sign out everywhere" revokes
  outstanding app tokens too — an app token resolves to the Owner row
  and acts on the owner's behalf, so an exfiltrated one is the same
  threat as an exfiltrated login token (only shorter-lived).

  `app_nonce` is the target app's `token_nonce`. Stamping it lets the
  resolver reject a token whose app was deleted and whose integer id was
  reused by a different app (the new app has a different nonce). The
  resolver rejects an app token without it.

  `via_agent_chat` is the chat of the agent bearer that asked for this token. It
  is provenance, not identity: the token stays an app credential, but a route
  that wants the owner's own tap (``_require_owner_hands``) refuses it, so an
  agent cannot turn its bearer into a clean app token for that route.

  `service` marks a token minted only for one invocation of the app's own
  server-side service (see app_services.service_environment), never for the
  browser frame. `"private"` is an invocation by an authenticated caller: the
  token keeps the app's authority and additionally lets deps.Principal tell the
  app's reviewed backend from its untrusted frame. `"public"`
  is an invocation by an anonymous visitor: the token gets its own scope, which
  every principal resolver refuses except
  deps.get_principal_or_public_service, so it can reach only the few routes a
  public service needs and never the owner's chats, agents, or accounts.
  """
  scope = PUBLIC_SERVICE_SCOPE if service == "public" else "app"
  claims = {
    "sub": owner_username, "scope": scope, "app_id": app_id,
    "app_nonce": app_nonce,
  }
  if consent is not None:
    # The acceptance this credential was issued under (app_consent.session_id).
    claims["consent"] = consent
  if service == "private":
    claims["service"] = True
  if (delegation_id is None) != (delegation_chat is None):
    raise ValueError("delegation identity and chat must be supplied together")
  if delegation_id is not None:
    claims["delegation_id"] = delegation_id
    claims["delegation_chat"] = delegation_chat
  if via_agent_chat is not None:
    claims["via_agent_chat"] = via_agent_chat
  return create_access_token(
    claims,
    expires_delta=expires_delta,
    token_epoch=token_epoch,
    browser=browser,
  )


def create_app_agent_token(
  app_id: int,
  owner_username: str,
  token_epoch: int,
  *,
  app_nonce: str,
  consent: str | None,
  chat_id: str,
  run_id: str,
  grant: dict[str, Any],
  browser: BrowserLineage | None = None,
) -> str:
  """The key of one confined app agent run (``agent_roles.AgentKey``).

  It is the app's own credential, with nonce and consent checked like the
  app's frame token, bound to the run like ``create_agent_token`` so it
  expires with the physical run. ``grant`` names the role, tools and provider
  the run's room was built for; the key allow-list and the Agent Gateway
  enforce them.
  """
  claims = {
    "sub": owner_username, "scope": "app", "app_id": app_id,
    "agent_chat": chat_id, "agent_run": run_id, **grant,
    "app_nonce": app_nonce,
  }
  if consent is not None:
    claims["consent"] = consent
  return create_access_token(
    claims,
    expires_delta=AGENT_RUN_TOKEN_TTL,
    token_epoch=token_epoch,
    browser=browser,
  )


PROJECT_COLLABORATOR_TTL = timedelta(days=30)


def create_project_collaborator_token(
  *,
  owner_username: str,
  owner_epoch: int,
  project_id: str,
  member_id: str,
  member_epoch: int,
  expires_delta: timedelta = PROJECT_COLLABORATOR_TTL,
) -> str:
  """Mint a bearer confined to one revocable Project membership."""
  return create_access_token(
    {
      "sub": owner_username,
      "scope": "project_collaborator",
      "project_id": project_id,
      "project_member": member_id,
      "member_epoch": member_epoch,
    },
    expires_delta=expires_delta,
    token_epoch=owner_epoch,
  )


CHAT_GUEST_SCOPE = "chat_guest"
CHAT_GUEST_TTL = timedelta(days=30)


def create_chat_guest_token(
  *,
  owner_username: str,
  owner_epoch: int,
  chat_id: str,
  member_id: str,
  expires_delta: timedelta = CHAT_GUEST_TTL,
) -> str:
  """Mint a shared chat guest's pass: it only mints that guest's short
  embedded sessions of that one chat (``routes/chat_shares``). Every other
  resolver refuses its scope; removal, deletion and the owner's sign-out
  everywhere end it."""
  return create_access_token(
    {
      "sub": owner_username,
      "scope": CHAT_GUEST_SCOPE,
      "chat_id": chat_id,
      "chat_member": member_id,
    },
    expires_delta=expires_delta,
    token_epoch=owner_epoch,
  )


def create_shared_app_collaborator_token(
  *,
  owner_username: str,
  owner_epoch: int,
  instance_id: str,
  member_id: str,
  member_epoch: int,
  expires_delta: timedelta = timedelta(days=30),
) -> str:
  """Mint a bearer confined to one revocable shared-app membership."""
  return create_access_token(
    {
      "sub": owner_username,
      "scope": "shared_app_collaborator",
      "shared_app_instance": instance_id,
      "shared_app_member": member_id,
      "member_epoch": member_epoch,
    },
    expires_delta=expires_delta,
    token_epoch=owner_epoch,
  )


def create_delegation_token(
  delegation_id: str,
  app_id: int,
  chat_id: str,
  owner_username: str,
  token_epoch: int,
  *,
  expires_delta: timedelta = timedelta(hours=8),
  browser: BrowserLineage | None = None,
) -> str:
  """Create a bearer confined to one delegated agent and direct children."""
  return create_access_token(
    {
      "sub": owner_username,
      "scope": "delegation",
      "delegation_id": delegation_id,
      "app_id": app_id,
      "delegation_chat": chat_id,
    },
    expires_delta=expires_delta,
    token_epoch=token_epoch,
    browser=browser,
  )


def create_public_app_token(
  app_id: int,
  publication_nonce: str,
  *,
  expires_delta: timedelta = timedelta(hours=8),
) -> str:
  """Create a short-lived anonymous capability for one published app.

  It intentionally carries no owner identity or epoch: the bearer can only
  fetch the matching app module and its manifest-declared public GET targets.
  The publication nonce is rechecked on every use, so stopping access or
  publishing a new snapshot revokes every token for the previous revision.
  """
  return create_access_token(
    {
      "scope": "public_app",
      "app_id": app_id,
      "publication_nonce": publication_nonce,
    },
    expires_delta=expires_delta,
  )


def create_media_token(chat_id: str, owner_username: str, token_epoch: int, *,
  browser: BrowserLineage | None = None,
) -> str:
  """Creates a short-lived JWT scoped to uploads and media for one chat.

  The token's `scope` is "media" and `media_chat` carries the chat_id so the
  serve routes can verify the token is for the exact resource being requested.
  TTL is 15 minutes — long enough for a page session to render all images,
  short enough that a URL leaking into logs expires quickly.

  Signed with the same SECRET_KEY as all other tokens; revocable via
  token_epoch so a "sign out everywhere" invalidates outstanding media tokens.
  """
  return create_access_token(
    {"sub": owner_username, "scope": "media", "media_chat": chat_id},
    expires_delta=timedelta(minutes=15),
    token_epoch=token_epoch,
    browser=browser,
  )


def create_chat_embed_media_token(
  *,
  owner_username: str,
  token_epoch: int,
  app_id: int | None,
  app_nonce: str | None,
  chat_id: str,
  session_id: str,
  expires_delta: timedelta = timedelta(minutes=15),
  browser: BrowserLineage | None = None,
) -> str:
  """Create a URL-safe media token chained to one live embed session."""
  return create_access_token(
    {
      "sub": owner_username,
      "scope": "chat_embed_media",
      "app_id": app_id,
      "app_nonce": app_nonce,
      "media_chat": chat_id,
      "embed_session": session_id,
    },
    expires_delta=expires_delta,
    token_epoch=token_epoch,
    browser=browser,
  )


def create_chat_embed_session_token(
  *,
  owner_username: str,
  token_epoch: int,
  app_id: int | None,
  app_nonce: str | None,
  chat_id: str,
  instance_id: str,
  session_id: str,
  role: str,
  operations: list[str],
  expires_delta: timedelta = timedelta(minutes=15),
  browser: BrowserLineage | None = None,
  delegation_id: str | None = None,
  delegation_chat: str | None = None,
  via_agent_chat: str | None = None,
) -> str:
  """Mint the in-memory bearer used by one authorized chat embed.

  The one-time bootstrap grant is a random opaque secret stored hashed in the
  database; after exchange, this signed session is what ChatView presents on
  API requests. It is deliberately narrower than an app token: exact app
  installation (none for a project member's grant), chat, embed instance,
  role and operation set are claims, and the dependency layer re-checks the
  live grant and its app or member and chat on every use.

  The minting app token's agent lineage (``delegation_id``/``delegation_chat``
  and ``via_agent_chat``) is stamped when present, so the exchange never turns
  a helper's or agent's embed into owner input. An owner-opened embed has none.
  """
  claims = {
    "sub": owner_username,
    "scope": "chat_embed",
    "app_id": app_id,
    "app_nonce": app_nonce,
    "chat_id": chat_id,
    "embed_instance": instance_id,
    "embed_session": session_id,
    "embed_role": role,
    "embed_ops": operations,
  }
  if (delegation_id is None) != (delegation_chat is None):
    raise ValueError("delegation identity and chat must be supplied together")
  if delegation_id is not None:
    claims["delegation_id"] = delegation_id
    claims["delegation_chat"] = delegation_chat
  if via_agent_chat is not None:
    claims["via_agent_chat"] = via_agent_chat
  return create_access_token(
    claims,
    expires_delta=expires_delta,
    token_epoch=token_epoch,
    browser=browser,
  )


def decode_access_token(token: str) -> Optional[dict]:
  """Decodes a JWT and returns the payload, or None if invalid.

  A token issued under another launcher is invalid here, whatever else it
  says: switching an instance between production and staging must never let
  a session from one side in on the other. A token from before tokens named
  their launcher is accepted only on an instance that has one launcher.
  """
  settings = get_settings()
  try:
    payload = jwt.decode(
      token, settings.secret_key, algorithms=["HS256"]
    )
  except InvalidTokenError:
    return None
  issuer = payload.get(ISSUER_CLAIM)
  if issuer is None:
    return None if launcher_side.is_developer_instance() else payload
  if not isinstance(issuer, str) or not hmac.compare_digest(
    issuer, launcher_side.session_issuer(),
  ):
    return None
  return payload
