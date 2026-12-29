"""FastAPI dependency functions."""

from dataclasses import dataclass, replace
from urllib.parse import urlparse

from fastapi import Depends, Header, HTTPException, Request
from fastapi.security import OAuth2PasswordBearer
from sqlalchemy.orm import Session
from starlette.requests import HTTPConnection

from app import access_signal, app_consent, auth, browser_access, connect_outbound, models
from app.agent_roles import PROJECT_CLAIM, AgentKey, confined_role_for_chat
from app.app_capabilities import storage_grant
from app.browser_access import BrowserLineage
from app.config import get_settings
from app.database import SessionLocal, get_db
from app.timeutil import now_naive_utc

_oauth2 = OAuth2PasswordBearer(tokenUrl="/api/auth/token")


def reject_cross_site(request: HTTPConnection) -> None:
  """Defense-in-depth CSRF guard for state-changing endpoints.

  Möbius's baseline CSRF posture is "Authorization: Bearer + CORS" —
  cross-origin JS can't read the token from localStorage without a
  preflight that fails (allow_credentials=False, allow_origins is
  pinned). This dependency adds a second layer: reject requests whose
  `Sec-Fetch-Site` claims a cross-site origin, except authenticated fetches
  from Möbius's deliberately opaque app sandbox. Sandboxed app frames have
  `Origin: null` and browsers label even their same-host API calls as
  `Sec-Fetch-Site: cross-site`; requiring a valid app-scoped Bearer token
  keeps that narrow exception on the same boundary as the app APIs themselves.
  On ancient clients without the header we fall back to a same-origin
  Referer check before allowing the request through.

  Apply to POST/PATCH/DELETE endpoints that mutate owner state. Read-
  only GETs don't need it (CORS already gates them).

  See CLAUDE.md "CSRF policy for state-changing endpoints" section.
  """
  sec_fetch_site = request.headers.get("sec-fetch-site")
  if sec_fetch_site is not None:
    # Browsers send "same-origin" for fetch from the page, "same-site"
    # for sibling subdomains, "none" for user-initiated navigations
    # (address-bar typing), "cross-site" for genuine cross-origin
    # attacks. Same-origin + none + same-site are all OK; only
    # cross-site is rejected.
    if sec_fetch_site == "cross-site":
      origin = request.headers.get("origin")
      authorization = request.headers.get("authorization", "")
      scheme, _, token = authorization.partition(" ")
      if origin == "null" and scheme.lower() == "bearer" and token:
        payload = auth.decode_access_token(token)
        if payload and payload.get("scope") in {"app", "chat_embed"}:
          return
      raise HTTPException(
        status_code=403,
        detail="Cross-site request blocked.",
      )
    return
  # Fallback for ancient browsers that don't send Sec-Fetch-Site.
  # Require the Referer (or Origin) to match the configured
  # frontend_origin. Missing both is allowed — same-origin GETs
  # often omit Referer, and a missing header is not by itself
  # evidence of cross-site abuse.
  referer = request.headers.get("referer") or request.headers.get("origin")
  if not referer:
    return
  expected = get_settings().frontend_origin
  try:
    ref_host = urlparse(referer).netloc
    exp_host = urlparse(expected).netloc
  except Exception:
    return
  if exp_host and ref_host and ref_host != exp_host:
    raise HTTPException(
      status_code=403,
      detail="Cross-origin referer blocked.",
    )


@dataclass
class Principal:
  """The authenticated caller, with the token's app scope if any.

  `owner` is always set. `app_id` is the `app_id` claim from an
  app-scoped JWT, or None for non-app tokens. `scope` preserves the JWT scope
  so a narrow media token cannot be mistaken for a full owner token. Routes
  that gate on cross-app access (storage, app-attributed chats) read `app_id`
  to decide whether the caller is the app itself, a different app, or the owner.

  `app_is_service` is set only for a token minted by app_services for an
  authenticated invocation of the app's own server-side service (the `service`
  JWT claim), never for the app's browser-frame bearer or a public invocation. It lets a route trust that the
  caller is the app's reviewed backend code, not its untrusted frame, without
  granting it anything beyond `app_id`'s existing app-scoped authority.

  `app_is_public_service` is set only by `get_principal_or_public_service`,
  for the app's service answering an anonymous visitor. Every other resolver
  refuses that lane, so a route reading it already chose to admit visitors.
  """
  owner: models.Owner
  app_id: int | None
  app_instance_id: str | None = None
  # The installation (``App.install_id``) of the row an app token's nonce was
  # checked against; None for any other caller. The key vault matches app
  # callers by it (routes/keys.py).
  app_install_id: str | None = None
  # The acceptance (``app_consent.session_id``) an app token was admitted
  # under, for a write that re-checks it on a locked row; None otherwise.
  app_consent: str | None = None
  scope: str = "owner"
  chat_id: str | None = None
  run_id: str | None = None
  embed_instance_id: str | None = None
  embed_session_id: str | None = None
  embed_role: str | None = None
  # Whose eyes a project chat is embedded for: ``owner`` or ``member:<id>``
  # (``agent_coordination.person_of``). None in an app's embed and for a
  # shared chat's guest, whose reads have their own allow-list (``chat_guest``).
  embed_reader: str | None = None
  operations: frozenset[str] = frozenset()
  delegation_id: str | None = None
  # Restrictive provenance, not the chat/run identity of an app caller.
  delegation_chat: str | None = None
  # The chat of the agent bearer that minted this app token (auth.create_app_token).
  # Kept apart from chat_id, which an app caller never has.
  via_agent_chat: str | None = None
  app_is_service: bool = False
  app_is_public_service: bool = False
  # Set when this bearer acts for a shared-browser guest (see browser_access).
  browser: BrowserLineage | None = None
  # Set for the key of one confined app agent run: the role, tools and
  # provider its room was built for (agent_roles.AgentKey).
  app_agent: AgentKey | None = None
  # Set for a guest of a shared chat (``models.ChatShareMember.id``): a
  # chat-only embed session that writes in the owner's chat but is never the
  # owner's input (``is_owner_input_principal``) or typing.
  chat_guest: str | None = None

  @property
  def browser_grant_id(self) -> str | None:
    """The guest grant that work started by this principal must carry."""
    return self.browser.grant_id if self.browser is not None else None


@dataclass(frozen=True)
class ProjectPrincipal:
  """Owner or a revocable human identity confined to one Project."""

  owner: models.Owner
  role: str
  project_id: str | None = None
  member_id: str | None = None
  display_name: str | None = None

  @property
  def is_owner(self) -> bool:
    return self.member_id is None


@dataclass(frozen=True)
class SharedAppPrincipal:
  """Owner or a revocable identity confined to one shared app instance."""

  owner: models.Owner
  role: str
  instance_id: str | None = None
  member_id: str | None = None
  display_name: str | None = None
  browser: BrowserLineage | None = None
  # A delegated helper's bearer; it may use the app, never administer access.
  delegation_id: str | None = None

  @property
  def is_owner(self) -> bool:
    return self.member_id is None


@dataclass(frozen=True)
class PublicAppAccess:
  """One live, anonymous, exact-app capability."""

  app: models.App

  @property
  def app_id(self) -> int:
    return self.app.id

  @property
  def network(self) -> list[dict]:
    contract = self.app.public_access_contract
    rules = contract.get("network") if isinstance(contract, dict) else None
    return rules if isinstance(rules, list) else []

  @property
  def storage(self) -> dict:
    contract = self.app.public_access_contract
    return storage_grant(
      contract.get("storage") if isinstance(contract, dict) else None
    )


def chat_embed_owner_reader(grant: models.ChatEmbedGrant) -> bool:
  """Whether a grant is the owner's own read-only view of a chat a project
  member shared (``routes/project_guest_chats``): it names neither an app, a
  project member nor a shared chat's guest."""
  return (
    grant.app_id is None and grant.project_member_id is None
    and grant.chat_share_member_id is None
  )


def chat_embed_holder_filter(grant: models.ChatEmbedGrant):
  """The grants held by the same embedder as ``grant``: its app, its member,
  or the owner's reader view."""
  if grant.chat_share_member_id is not None:
    return models.ChatEmbedGrant.chat_share_member_id == grant.chat_share_member_id
  if chat_embed_owner_reader(grant):
    return (
      models.ChatEmbedGrant.app_id.is_(None) & models.ChatEmbedGrant.project_member_id.is_(None)
      & models.ChatEmbedGrant.chat_share_member_id.is_(None)
    )
  if grant.project_member_id is None:
    return models.ChatEmbedGrant.app_id == grant.app_id
  return models.ChatEmbedGrant.project_member_id == grant.project_member_id


def chat_embed_grant_is_latest_consumed(
  db: Session,
  grant: models.ChatEmbedGrant | None,
) -> bool:
  """Whether no higher-order grant for this frame has ever been consumed.

  A merely minted replacement is not authority: the old session remains valid
  until refresh exchange succeeds. Once any higher-id grant is consumed, the
  older row can never become authoritative again—even after that replacement
  expires or is explicitly revoked. This is the correctness rule; eager
  revoked_at updates during exchange are only cleanup.
  """
  if grant is None:
    return False
  newer_consumed = db.query(models.ChatEmbedGrant.token_hash).filter(
    chat_embed_holder_filter(grant),
    models.ChatEmbedGrant.chat_id == grant.chat_id,
    models.ChatEmbedGrant.instance_id == grant.instance_id,
    models.ChatEmbedGrant.id > grant.id,
    models.ChatEmbedGrant.consumed_at.isnot(None),
  ).first()
  return newer_consumed is None


def chat_embed_embedder_live(db: Session, grant: models.ChatEmbedGrant) -> bool:
  """Whether whoever a grant names may still embed its chat: the app, still
  installed as the same installation and owning the chat; or the project
  member, still in the project, and the chat still
  theirs (``participant``) or shared in their project (``reader``)."""
  chat = db.query(models.Chat).filter(
    models.Chat.id == grant.chat_id, models.Chat.deleted_at.is_(None),
  ).first()
  if chat is None:
    return False
  if grant.chat_share_member_id is not None:
    # A shared chat's guest, while they are still in it (chat_shares).
    from app import chat_shares
    return grant.role == "guest" and chat_shares.guest_may_enter(db, chat, grant.chat_share_member_id)
  from app import project_guest_chats
  if chat_embed_owner_reader(grant):
    # The owner reads a member's chat only while it stays shared, read-only.
    found = project_guest_chats.row(db, chat.id)
    project = db.get(models.Project, chat.project_id) if chat.project_id else None
    return (
      grant.role == "reader" and found is not None and found.shared_at is not None
      and project is not None and project.deleted_at is None
    )
  if grant.project_member_id is None:
    app = db.query(models.App).filter(
      models.App.id == grant.app_id, models.App.deleted_at.is_(None),
    ).first()
    return (
      app is not None and app.token_nonce == grant.app_nonce
      # The app acceptance the embed was opened under: a revoke ends it, and
      # accepting again never revives it (``app_consent.session_valid``).
      and app_consent.session_valid(app, grant.consent_id)
      and chat.created_by_app_id == grant.app_id
    )
  member = db.get(models.ProjectMember, grant.project_member_id)
  project = db.get(models.Project, member.project_id) if member is not None else None
  if (
    member is None or member.revoked_at is not None
    or project is None or project.deleted_at is not None
  ):
    return False
  standing = project_guest_chats.readable_by(db, chat.id, member)
  if grant.role == "participant":
    return standing == "author" and project_guest_chats.may_write(member)
  return standing is not None


def _embedder_claims_match(payload: dict, grant: models.ChatEmbedGrant) -> bool:
  """An embed token names the same app (or none, for a member's grant) as
  the session row it points at."""
  app_id = payload.get("app_id")
  app_nonce = payload.get("app_nonce")
  if (
    grant.project_member_id is not None or grant.chat_share_member_id is not None
    or chat_embed_owner_reader(grant)
  ):
    return app_id is None and app_nonce is None
  return (
    isinstance(app_id, int) and isinstance(app_nonce, str)
    and grant.app_id == app_id and grant.app_nonce == app_nonce
  )


def _resolve_owner(
  token: str, db: Session
) -> tuple[models.Owner, dict]:
  """Decodes the JWT, loads the owner, and enforces token revocation.

  Returns the (owner, payload) pair every owner-resolving dependency
  needs. Centralizing the decode + lookup + epoch check here is what
  makes revocation unforgettable: there is no token-validation path
  that can skip the epoch comparison, because every dependency below
  goes through this one function.

  Revocation contract: a token carries the owner's `token_epoch` at
  mint time (see auth.create_access_token). "Sign out everywhere"
  bumps owner.token_epoch, so a stale token's stamped epoch falls
  behind and is rejected with 401 — the same status the frontend
  already treats as "clear token and return to login". A token without
  an `epoch` claim is rejected the same way.
  """
  payload = auth.decode_access_token(token)
  if not payload:
    raise HTTPException(status_code=401, detail="Invalid token.")
  owner = (
    db.query(models.Owner)
    .filter(models.Owner.username == payload.get("sub"))
    .first()
  )
  if not owner:
    raise HTTPException(status_code=401, detail="Owner not found.")
  if payload.get("epoch") != owner.token_epoch:
    raise HTTPException(status_code=401, detail="Token revoked.")
  # Every descendant bearer keeps the recipient grant; JWT expiry alone is
  # never the revocation boundary for shared-instance access.
  browser_access.require_live(db, BrowserLineage.from_claims(payload), owner.id)
  connect_agent = payload.get(connect_outbound.AGENT_CLAIM)
  if connect_agent is not None:
    if not connect_outbound.agent_access_active(connect_agent):
      raise HTTPException(status_code=401, detail="Connect agent access ended.")
  agent_chat = payload.get("agent_chat")
  agent_run = payload.get("agent_run")
  if agent_run is not None:
    if not isinstance(agent_chat, str) or not isinstance(agent_run, str):
      raise HTTPException(status_code=401, detail="Invalid agent token.")
    live_run = db.query(models.ChatRun.id).filter(
      models.ChatRun.id == agent_run,
      models.ChatRun.chat_id == agent_chat,
      models.ChatRun.status == "running",
    ).first()
    if live_run is None:
      raise HTTPException(status_code=401, detail="Agent run is no longer active.")
  if payload.get(PROJECT_CLAIM) is not None:
    _require_project_grant(payload, db)
  return owner, payload


def _require_project_grant(payload: dict, db: Session) -> None:
  """A confined project room's key works only while the project's access is
  still its grant: a project that became private, or whose access changed,
  ends it from the next request (project_agent_access)."""
  from app import project_agent_access
  key = AgentKey.from_claims(payload)
  project = db.get(models.Project, key.project) if key is not None else None
  if (
    project is None
    or project.deleted_at is not None
    or not key.matches(project_agent_access.role_for(db, project))
  ):
    raise HTTPException(status_code=401, detail="This project's agent access has changed.")


def resolve_owner_only(token: str, db: Session) -> models.Owner:
  """Resolves an owner from a raw token string, rejecting app scope.

  The owner-only counterpart to `_resolve_owner`, exposed for the two
  routes that take the token on a `?token=` query param instead of the
  Authorization header (img/iframe fetches can't set headers):
  uploads.serve_upload and media.serve_chat_media. They used to
  hand-roll decode + scope-reject + lookup, which silently skipped the
  revocation check — routing them through here keeps "sign out
  everywhere" effective on those surfaces too. `get_current_owner` is
  the same logic wired to the OAuth2 header dependency.
  """
  owner, payload = _resolve_owner(token, db)
  if payload.get("scope") is not None:
    raise HTTPException(
      status_code=403,
      detail="Only an owner token can access this endpoint.",
    )
  return owner


def resolve_media_or_header_owner(
  token: str, db: Session, *, chat_id: str, from_query: bool,
) -> models.Owner:
  """Resolves an owner for media-serving routes.

  The serve routes (uploads and chat media) accept the token from two
  sources: the Authorization header (Bearer) OR a `?token=` query param.
  The security fix is the asymmetry:

  - Header tokens may be any valid owner token (full scope, no chat_id check).
  - Query-param tokens MUST be media-scoped (`scope == "media"`) for the
    exact chat_id. An owner JWT in `?token=` is explicitly rejected — that's
    the point of this hardening.

  This prevents the 30-day owner JWT from leaking into server access logs,
  browser history, and Referer headers. A media token is 15 minutes, scoped
  to one chat, and only appears in URLs for that chat's own resources.

  Genuine unscoped owner tokens remain broad when carried in the header,
  except for a project member's own chat, which they never reach. Media
  and embedded-media tokens are accepted from either transport only for their
  exact ``media_chat``. Every other scoped principal is rejected centrally.
  """
  owner, payload = _resolve_owner(token, db)
  scope = payload.get("scope")
  if scope != "chat_embed_media" and db.get(models.ProjectGuestChat, chat_id) is not None:
    # A project member's own chat (``project_guest_chats``): its files are
    # reached only through that member's embedded session; to the owner, as
    # in ``resource_access.get_active_chat_or_404``, the chat is not there.
    raise HTTPException(status_code=404, detail="Chat not found.")
  if scope is None:
    if from_query:
      raise HTTPException(
        status_code=403,
        detail=(
          "Owner JWTs must not be passed as query parameters. "
          "Use a media token (POST /api/chats/{id}/media-token)."
        ),
      )
    return owner
  if scope not in {"media", "chat_embed_media"}:
    raise HTTPException(status_code=403, detail="Token scope is not valid for media.")
  if payload.get("media_chat") != chat_id:
    raise HTTPException(
      status_code=403,
      detail="Media token is not valid for this chat.",
    )
  if scope == "chat_embed_media":
    session_id = payload.get("embed_session")
    now = now_naive_utc()
    grant = db.query(models.ChatEmbedGrant).filter(
      models.ChatEmbedGrant.session_id == session_id,
    ).first() if isinstance(session_id, str) else None
    if (
      grant is None
      or not _embedder_claims_match(payload, grant)
      or grant.revoked_at is not None
      or grant.session_expires_at is None
      or grant.session_expires_at <= now
      or grant.chat_id != chat_id
      or grant.owner_epoch != owner.token_epoch
      or not chat_embed_embedder_live(db, grant)
      or not chat_embed_grant_is_latest_consumed(db, grant)
    ):
      raise HTTPException(
        status_code=401,
        detail="Embedded-chat media session is no longer valid.",
      )
  return owner


def media_token_guest(token: str, db: Session) -> str | None:
  """The shared chat's guest a media token was issued to (their member id),
  or None. For a token ``resolve_media_or_header_owner`` already accepted."""
  _, payload = _resolve_owner(token, db)
  if payload.get("scope") != "chat_embed_media":
    return None
  return db.query(models.ChatEmbedGrant.chat_share_member_id).filter(
    models.ChatEmbedGrant.session_id == payload.get("embed_session"),
  ).scalar()


def get_current_owner(
  token: str = Depends(_oauth2),
  db: Session = Depends(get_db),
) -> models.Owner:
  """Resolves the authenticated owner from the request JWT token.

  Rejects app-scoped tokens — use get_current_owner_or_app for
  routes that should be accessible to mini-apps.
  """
  return resolve_owner_only(token, db)


def resolve_project_principal(token: str, db: Session) -> ProjectPrincipal:
  """Resolve owner authority or one exact live Project membership."""
  owner, payload = _resolve_owner(token, db)
  scope = payload.get("scope")
  if scope is None:
    return ProjectPrincipal(
      owner=owner, role="owner", display_name=owner.username,
    )
  if scope != "project_collaborator":
    raise HTTPException(403, "Token scope is not valid for Projects.")
  member_id = payload.get("project_member")
  project_id = payload.get("project_id")
  member_epoch = payload.get("member_epoch")
  if (
    not isinstance(member_id, str)
    or not isinstance(project_id, str)
    or type(member_epoch) is not int
  ):
    raise HTTPException(401, "Invalid project session.")
  member = db.query(models.ProjectMember).filter(
    models.ProjectMember.id == member_id,
    models.ProjectMember.project_id == project_id,
    models.ProjectMember.revoked_at.is_(None),
  ).first()
  if member is None or member.token_epoch != member_epoch:
    raise HTTPException(401, "Project access has been revoked.")
  return ProjectPrincipal(
    owner=owner,
    role=str(member.role),
    project_id=str(member.project_id),
    member_id=str(member.id),
    display_name=str(member.display_name),
  )


def get_project_principal(
  token: str = Depends(_oauth2),
  db: Session = Depends(get_db),
) -> ProjectPrincipal:
  return resolve_project_principal(token, db)


def resolve_shared_app_principal(token: str, db: Session) -> SharedAppPrincipal:
  """Resolve owner authority or one exact live shared-app membership."""
  owner, payload = _resolve_owner(token, db)
  scope = payload.get("scope")
  if scope is None:
    return SharedAppPrincipal(owner=owner, role="owner", display_name=owner.username,
                              browser=BrowserLineage.from_claims(payload),
                              delegation_id=payload.get("delegation_id"))
  if scope != "shared_app_collaborator":
    raise HTTPException(403, "Token scope is not valid for shared apps.")
  member_id = payload.get("shared_app_member")
  instance_id = payload.get("shared_app_instance")
  member_epoch = payload.get("member_epoch")
  if not isinstance(member_id, str) or not isinstance(instance_id, str) or type(member_epoch) is not int:
    raise HTTPException(401, "Invalid shared app session.")
  member = db.query(models.SharedAppMember).filter(
    models.SharedAppMember.id == member_id,
    models.SharedAppMember.instance_id == instance_id,
    models.SharedAppMember.revoked_at.is_(None),
  ).first()
  if member is None or member.token_epoch != member_epoch:
    raise HTTPException(401, "Shared app access has been revoked.")
  return SharedAppPrincipal(
    owner=owner, role=str(member.role), instance_id=str(member.instance_id),
    member_id=str(member.id), display_name=str(member.display_name),
  )


def get_shared_app_principal(
  token: str = Depends(_oauth2), db: Session = Depends(get_db),
) -> SharedAppPrincipal:
  return resolve_shared_app_principal(token, db)


def get_agent_principal(
  token: str = Depends(_oauth2),
  db: Session = Depends(get_db),
) -> Principal:
  """Resolve an ordinary owner-scoped token bound to one chat agent run.

  Login and service tokens intentionally fail here: possession of broad owner
  authority is not the same as being the agent process for the chat whose
  owner explicitly shared a live browser surface.  The ordinary agent token
  keeps ``scope`` unset so existing owner APIs remain compatible; this extra
  claim is consumed only by capability routes that need the distinction.
  """
  owner, payload = _resolve_owner(token, db)
  chat_id = payload.get("agent_chat")
  if payload.get("scope") is not None or not isinstance(chat_id, str) or not chat_id:
    raise HTTPException(
      status_code=403,
      detail="This endpoint requires a chat-bound agent token.",
    )
  return Principal(
    owner=owner,
    app_id=None,
    scope="owner",
    chat_id=chat_id,
    run_id=payload.get("agent_run"),
    browser=BrowserLineage.from_claims(payload),
  )


def authorize_current_owner_detached(
  token: str = Depends(_oauth2),
) -> str:
  """Authenticate an unscoped owner token without retaining a DB session.

  Long-lived owner-only streams use the returned username to bind their
  transient in-memory resource while releasing the pooled connection before
  response iteration begins.
  """
  db = SessionLocal()
  try:
    owner = resolve_owner_only(token, db)
    return owner.username
  finally:
    db.close()


def _enforce_app_scope(payload: dict, db: Session) -> models.App | None:
  """Validates an app-scoped token's app identity; returns its app row.

  Returns the live app row an app-scoped token was checked against, or None
  for an owner token. Raises 401 when the token is app-scoped but:
    - it carries no integer app_id (malformed — it would otherwise read
      as an owner caller downstream), or
    - the app no longer exists (uninstalled: the token must stop working
      at once so it can't keep touching the orphan storage tree), or
    - the token's stamped `app_nonce` is missing or no longer matches the
      row's `token_nonce` (the app was deleted and its integer id reused by
      a DIFFERENT app — the replacement has a fresh nonce, so the old
      token can't authenticate against it).

  Centralized here so EVERY app-accepting dependency (numeric per-app
  routes via get_principal AND shared/other routes via
  resolve_owner_or_app) enforces it identically — there is no
  app-token path that skips the check (Codex review #1, #2).
  """
  if payload.get("scope") != "app":
    return None
  app_id = payload.get("app_id")
  if not isinstance(app_id, int):
    raise HTTPException(status_code=401, detail="Malformed app token.")
  # A tombstoned (soft-deleted) app has no live authority: its token must stop
  # working immediately, the same as a hard-deleted one did, so it can't write
  # storage during the recovery window. Revive (reinstall/recover) issues fresh
  # tokens. See feature 110.
  app = (
    db.query(models.App)
    .filter(models.App.id == app_id, models.App.deleted_at.is_(None))
    .first()
  )
  if not app:
    raise HTTPException(status_code=401, detail="App no longer exists.")
  stamped = payload.get("app_nonce")
  if not isinstance(stamped, str) or stamped != app.token_nonce:
    raise HTTPException(status_code=401, detail="App token no longer valid.")
  if not app_consent.session_valid(app, payload.get("consent")):
    raise HTTPException(status_code=401, detail="App has not been approved.")
  key = AgentKey.from_claims(payload)
  if key is not None and not key.matches(confined_role_for_chat(
    app, db.get(models.Chat, key.chat) if key.chat else None,
  )):
    # A narrower role (or none) applies from the next request of a run that
    # started under a wider one, not from its next run.
    raise HTTPException(status_code=401, detail="This app's agent access has changed.")
  return app


def _enforce_chat_embed_scope(
  payload: dict,
  db: Session,
  request_instance_id: str | None,
) -> dict | None:
  """Validate a dedicated embedded-chat session against live server state.

  Browser origins, frame/window identity and correlation ids are not consumed
  here as authorization. Authority is the signed ``chat_embed`` token plus the
  database-backed session row; the instance header is an additional binding
  carried by the authorized client, not a substitute for either.
  """
  if payload.get("scope") != "chat_embed":
    return None
  app_id = payload.get("app_id")
  app_nonce = payload.get("app_nonce")
  chat_id = payload.get("chat_id")
  instance_id = payload.get("embed_instance")
  session_id = payload.get("embed_session")
  role = payload.get("embed_role")
  operations = payload.get("embed_ops")
  if (
    not isinstance(chat_id, str)
    or not isinstance(instance_id, str)
    or not isinstance(session_id, str)
    or not isinstance(role, str)
    or not isinstance(operations, list)
    or not all(isinstance(op, str) for op in operations)
  ):
    raise HTTPException(status_code=401, detail="Malformed chat embed token.")
  if request_instance_id != instance_id:
    raise HTTPException(status_code=401, detail="Chat embed instance mismatch.")

  grant = db.query(models.ChatEmbedGrant).filter(
    models.ChatEmbedGrant.session_id == session_id,
  ).first()
  now = now_naive_utc()
  if (
    grant is None
    or not _embedder_claims_match(payload, grant)
    or grant.revoked_at is not None
    or grant.consumed_at is None
    or grant.session_expires_at is None
    or grant.session_expires_at <= now
    or grant.chat_id != chat_id
    or grant.instance_id != instance_id
    or grant.role != role
    or grant.owner_epoch != payload.get("epoch")
    or frozenset(grant.operations_json or []) != frozenset(operations)
    or grant.delegation_id != payload.get("delegation_id")
    or grant.delegation_chat != payload.get("delegation_chat")
    or grant.via_agent_chat != payload.get("via_agent_chat")
    or not chat_embed_grant_is_latest_consumed(db, grant)
  ):
    raise HTTPException(status_code=401, detail="Chat embed session is invalid.")
  if (
    grant.project_member_id is None and grant.chat_share_member_id is None
    and not chat_embed_owner_reader(grant)
  ):
    app = db.query(models.App).filter(
      models.App.id == app_id, models.App.deleted_at.is_(None),
    ).first()
    if (
      app is None or app.token_nonce != app_nonce
      # Like an app token, the session holds only under the acceptance it was
      # opened with: a dormant app or a later acceptance ends it.
      or not app_consent.session_valid(app, grant.consent_id)
    ):
      raise HTTPException(status_code=401, detail="Chat embed session is invalid.")
  if not chat_embed_embedder_live(db, grant):
    raise HTTPException(status_code=403, detail="Chat embed no longer owns this chat.")
  return {
    "app_id": app_id,
    "app_nonce": app_nonce,
    "chat_id": chat_id,
    "instance_id": instance_id,
    "session_id": session_id,
    "role": role,
    "reader": (
      f"member:{grant.project_member_id}" if grant.project_member_id is not None
      else "owner" if chat_embed_owner_reader(grant) else None
    ),
    "operations": frozenset(operations),
    "delegation_id": grant.delegation_id,
    "delegation_chat": grant.delegation_chat,
    "via_agent_chat": grant.via_agent_chat,
    "chat_guest": grant.chat_share_member_id,
  }


def resolve_owner_or_app(token: str, db: Session) -> models.Owner:
  """Resolves an owner (from a full OR app-scoped token string).

  The owner-or-app counterpart to `resolve_owner_only`, exposed for the
  module route in routes/app_runtime.py, which takes the token on a `?token=`
  query param (iframe `import()` can't set headers) and deliberately
  accepts any valid token. Going through here applies the same
  revocation check the header dependencies use, so a signed-out token
  can't still pull module source, plus the app-scope validation so a
  deleted/reused-id app token can't read shared storage either.
  """
  owner, payload = _resolve_owner(token, db)
  if payload.get("scope") not in (None, "app"):
    raise HTTPException(status_code=403, detail="Token scope is not valid here.")
  _enforce_app_scope(payload, db)
  return owner


def resolve_public_app_token(
  token: str,
  db: Session,
  *,
  expected_app_id: int | None = None,
) -> PublicAppAccess:
  """Resolve a low-privilege public token against current app state."""
  payload = auth.decode_access_token(token)
  if not payload or payload.get("scope") != "public_app":
    raise HTTPException(status_code=401, detail="Valid public app token required.")
  app_id = payload.get("app_id")
  nonce = payload.get("publication_nonce")
  if (
    not isinstance(app_id, int)
    or not isinstance(nonce, str)
    or (expected_app_id is not None and app_id != expected_app_id)
  ):
    raise HTTPException(status_code=401, detail="Malformed public app token.")
  app = (
    db.query(models.App)
    .filter(models.App.id == app_id, models.App.deleted_at.is_(None))
    .first()
  )
  if (
    app is None
    or not app.public_bundle_path
    or not app.public_token_nonce
    or nonce != app.public_token_nonce
  ):
    raise HTTPException(status_code=401, detail="Public app session is no longer valid.")
  return PublicAppAccess(app=app)


def authorize_app_module_token(
  token: str,
  db: Session,
) -> None:
  """Authorize owner/app module reads; public snapshots use their own route."""
  resolve_owner_or_app(token, db)


def get_current_owner_or_app(
  token: str = Depends(_oauth2),
  db: Session = Depends(get_db),
) -> models.Owner:
  """Resolves the authenticated owner from either a full or app-scoped JWT.

  App-scoped tokens carry scope='app' and app_id claims but still
  resolve to the Owner record — they just have restricted route access
  enforced at the router level.

  When you need the token's `app_id` claim (e.g. for cross-app
  scoping), use `get_principal` instead — it returns a Principal with
  both the owner and the app_id.
  """
  return resolve_owner_or_app(token, db)


def authorize_current_owner_or_app_detached(
  token: str = Depends(_oauth2),
) -> None:
  """Authenticates owner/app tokens without holding a DB session afterward.

  Use this on long-running routes that only need an auth gate. The ordinary
  yield-based DB dependency closes after the response, so a slow external fetch
  can keep a pooled DB connection checked out for the whole network wait.
  """
  db = SessionLocal()
  try:
    resolve_owner_or_app(token, db)
  finally:
    db.close()


def authorize_current_owner_detached(
  token: str = Depends(_oauth2),
) -> str:
  """Authenticate an owner token without retaining a DB session.

  Long-lived owner-only streams use the returned username to bind their
  transient in-memory resource while releasing the pooled connection before
  response iteration begins.
  """
  db = SessionLocal()
  try:
    owner = resolve_owner_only(token, db)
    return owner.username
  finally:
    db.close()


def get_principal(
  token: str = Depends(_oauth2),
  db: Session = Depends(get_db),
) -> Principal:
  """Resolve only the generic owner/app principal.

  Embedded-chat sessions are deliberately fail-closed here. Only the narrowly
  enumerated ChatView routes use ``get_chat_view_principal`` below; this keeps a
  valid exact-chat bearer from accidentally inheriting storage, app-management,
  GitHub, notification, logging, or future app-token powers.
  """
  return _generic_principal(*_resolve_owner(token, db), db)


def _generic_principal(owner: models.Owner, payload: dict, db: Session) -> Principal:
  if payload.get("scope") not in (None, "app"):
    raise HTTPException(status_code=403, detail="Token scope is not valid here.")
  # A partial signed lineage cannot be forwarded without either a mint-time
  # error or dropping the caller's restrictions. Refuse it at resolution.
  if (payload.get("delegation_id") is None) != (payload.get("delegation_chat") is None):
    raise HTTPException(status_code=401, detail="Incomplete delegation lineage.")
  app = _enforce_app_scope(payload, db)
  app_id = app.id if app is not None else None
  return Principal(
    owner=owner,
    app_id=app_id,
    app_instance_id=payload.get("app_nonce") if app_id is not None else None,
    app_install_id=app.install_id if app is not None else None,
    app_consent=payload.get("consent") if app_id is not None else None,
    scope="app" if app_id is not None else "owner",
    # App tokens retain the initiating helper's restrictions, never its agent
    # identity. Consumers of chat_id/run_id must not mistake an app for it.
    chat_id=(payload.get("agent_chat") or payload.get("delegation_chat")) if app_id is None else None,
    run_id=payload.get("agent_run") if app_id is None else None,
    delegation_id=payload.get("delegation_id"),
    delegation_chat=payload.get("delegation_chat"),
    via_agent_chat=payload.get("via_agent_chat") if app_id is not None else None,
    browser=BrowserLineage.from_claims(payload),
    app_is_service=app_id is not None and payload.get("service") is True,
    # An app's room key, or a project's (an owner bearer naming its project).
    app_agent=(
      AgentKey.from_claims(payload)
      if app_id is not None or payload.get(PROJECT_CLAIM) is not None else None
    ),
  )


def get_principal_or_public_service(
  token: str = Depends(_oauth2),
  db: Session = Depends(get_db),
) -> Principal:
  """``get_principal``, also admitting an app service's public invocation.

  A service answering an anonymous visitor holds a token of its own scope
  (auth.PUBLIC_SERVICE_SCOPE) that every other resolver refuses, so it can
  never start or drive the owner's chats and agents, read secrets, or act on
  the owner's accounts. Only the few routes a public service is reviewed to
  use (reading the owner's public identity and app list, notifying the owner)
  resolve through here, where it is an ordinary app caller.
  """
  owner, payload = _resolve_owner(token, db)
  if payload.get("scope") != auth.PUBLIC_SERVICE_SCOPE:
    return _generic_principal(owner, payload, db)
  principal = _generic_principal(owner, {**payload, "scope": "app"}, db)
  return replace(principal, app_is_public_service=principal.app_id is not None)


def require_nondelegated_owner_control(principal: Principal) -> None:
  """Keep delegated execution bearers out of owner-confirmed controls."""
  if principal.delegation_id is not None:
    raise HTTPException(
      status_code=403,
      detail="Delegated agents cannot perform owner-confirmed controls.",
    )


def require_nondelegated_owner_or_app_control(
  principal: Principal = Depends(get_principal),
) -> None:
  """Admit owner/top-level-agent and scoped-app actors.

  Never a child agent, and never a shared-browser guest or work it started:
  installation controls stay with the installation owner.
  """
  require_installation_owner_control(principal)


def _owner_principal_or_403(principal: Principal) -> models.Owner:
  """Preserve the existing owner-only scope check for narrower controls."""
  if principal.scope != "owner" or principal.app_id is not None:
    raise HTTPException(
      status_code=403,
      detail="Only an owner token can access this endpoint.",
    )
  return principal.owner


def get_owner_principal(principal: Principal = Depends(get_principal)) -> Principal:
  """``get_current_owner``'s caller, for owner-only routes that also need its
  lineage."""
  _owner_principal_or_403(principal)
  return principal


def get_current_owner_for_lifecycle_control(
  principal: Principal = Depends(get_principal),
) -> models.Owner:
  """Resolve a plain owner or top-level agent for lifecycle controls."""
  owner = _owner_principal_or_403(principal)
  require_installation_owner_control(principal)
  return owner


def acts_for_guest(principal: Principal) -> bool:
  """Whether this bearer acts for a shared-browser guest: the guest's own
  session, or an app, service, agent or helper working for one."""
  return principal.browser is not None


def is_installation_owner_control(principal: Principal) -> bool:
  """Whether this bearer may use installation-owner controls: the owner or the
  owner's own top-level agent, never a delegated helper or a shared-browser
  guest (or work one started). The non-raising form of
  ``require_installation_owner_control``, for reads that stay private by
  returning nothing rather than refusing."""
  return principal.delegation_id is None and not acts_for_guest(principal)


def refuse_app_agent(principal: Principal, action: str) -> None:
  """A confined app agent's key reaches only the routes its declared tools open
  (agent_roles.AgentKeyScope). A route that hands out keys or secrets refuses
  it itself too, so a looser allow-list can never open it by accident."""
  if principal.app_agent is not None:
    raise HTTPException(status_code=403, detail=f"An app's agent cannot {action}.")


def require_installation_owner_control(principal: Principal) -> None:
  """Shared collaborators may use the workspace, not mint installation authority."""
  if is_installation_owner_control(principal):
    return
  # A delegated helper and a shared-browser guest are refused separately so each
  # learns which boundary it hit.
  require_nondelegated_owner_control(principal)
  raise HTTPException(403, "Only the installation owner can manage this access.")


def require_owner_or_full_access_control(
  principal: Principal = Depends(get_principal),
) -> None:
  """``require_installation_owner_control``, or a shared-browser guest (or
  their top-level work) whose grant has Full access, read on every request.

  The only gate Full access lifts, on routes a test pins (see the Full
  access rule in ARCHITECTURE.md). No route on it may mint or use a
  credential, spend or choose the owner's credit or provider, make the
  owner's own decision, manage sharing, forge the owner's records, or start
  work under the owner's lineage that would outlive the grant. A delegated
  helper's bearer never passes it."""
  if principal.delegation_id is None and principal.browser is not None:
    with SessionLocal() as db:
      if browser_access.has_full_access(db, principal.browser, principal.owner.id):
        return
  require_installation_owner_control(principal)


def get_current_owner_for_full_access_control(
  principal: Principal = Depends(get_principal),
) -> models.Owner:
  """``get_current_owner_for_lifecycle_control`` behind
  ``require_owner_or_full_access_control``."""
  owner = _owner_principal_or_403(principal)
  require_owner_or_full_access_control(principal)
  return owner


def get_owner_or_delegated_owner_for_app_token(
  principal: Principal = Depends(get_principal),
) -> Principal:
  """Resolve a top-level OR delegated owner bearer for app-frame token minting.

  Minting a mini-app frame token is NOT an owner-confirmed lifecycle control:
  the returned token is strictly NARROWER than the owner bearer the caller
  already presents (scoped to one app), and a delegated helper can already read
  that app's frame/module/storage with its owner-scoped bearer. So a delegated
  child is admitted here — unlike ``get_current_owner_for_lifecycle_control`` —
  but the caller MUST forward ``principal.delegation_id``/``principal.delegation_chat``
  into ``auth.create_app_token`` so the down-scoped token stays a delegated
  bearer. Without that lineage a child could launder its inherited access into a
  CLEAN app credential and bypass the delegation boundary that
  ``require_nondelegated_owner_or_app_control`` enforces at secrets/connectors
  (see routes/auth.py module docstring). App-scoped and embed bearers are still
  refused here: only an owner (delegated or not) may mint.
  """
  if principal.scope != "owner" or principal.app_id is not None:
    raise HTTPException(
      status_code=403,
      detail="Only an owner token can mint an app token.",
    )
  return principal


def is_owner_input_principal(principal: Principal) -> bool:
  """Whether this principal represents direct human/browser owner input."""
  if principal.chat_guest is not None:
    # A shared chat's guest answers questions as any reader may, but never
    # settles what only the owner settles (approvals, restarts, secrets).
    return False
  if principal.scope == "chat_embed":
    # An embed opened from a helper's or agent's app token keeps that lineage.
    return principal.delegation_id is None and principal.via_agent_chat is None
  return not (
    principal.scope != "owner"
    or principal.app_id is not None
    or principal.chat_id is not None
    or principal.run_id is not None
    or principal.delegation_id is not None
  )


def is_owner_typed_principal(principal: Principal) -> bool:
  """Whether a message this principal sends is the owner typing in their own session.

  Narrower than ``is_owner_input_principal``: an embedded chat session and a
  shared-browser guest are excluded too, so only the owner's own signed-in
  shell qualifies. The chat writer stamps such messages
  (``owner_typed_messages``); a guarded action may cite one as the owner's
  approval.
  """
  return (principal.scope == "owner" and is_owner_input_principal(principal)
          and not acts_for_guest(principal))


def require_owner_input_principal(principal: Principal) -> None:
  """Admit human owner input, including an exact server-verified chat embed."""
  if is_owner_input_principal(principal):
    return
  raise HTTPException(
    status_code=403,
    detail="Agent tokens cannot supply owner input.",
  )


def get_current_owner_for_owner_input(
  principal: Principal = Depends(get_principal),
) -> models.Owner:
  """Resolve the human/browser owner for answers and secret-value supply."""
  owner = _owner_principal_or_403(principal)
  require_owner_input_principal(principal)
  return owner


def authorize_current_owner_input_detached(
  token: str = Depends(_oauth2),
) -> str:
  """Authenticate human browser input without retaining a DB session."""
  db = SessionLocal()
  try:
    principal = get_principal(token, db)
    owner = _owner_principal_or_403(principal)
    require_owner_input_principal(principal)
    return owner.username
  finally:
    db.close()


def get_agent_run_principal(
  token: str = Depends(_oauth2),
  db: Session = Depends(get_db),
) -> Principal:
  """Resolve the bearer minted for one exact physical agent run.

  A confined app agent's key is one too, bound to its app's own chat. The key
  allow-list (agent_roles.AgentKeyScope) decides which of these run-bound
  routes it reaches: the ones its app's declared tools name.
  """
  principal = get_principal(token, db)
  agent = principal.app_agent
  if agent is not None and agent.chat and agent.run:
    return replace(principal, chat_id=agent.chat, run_id=agent.run)
  if (
    principal.scope != "owner"
    or principal.app_id is not None
    or not isinstance(principal.chat_id, str)
    or not isinstance(principal.run_id, str)
  ):
    raise HTTPException(
      status_code=403,
      detail="This operation requires the current agent run.",
    )
  return principal


def get_delegation_principal(
  token: str = Depends(_oauth2),
  db: Session = Depends(get_db),
) -> Principal:
  """Resolve owner/app plus the route-confined delegated-child bearer.

  An app carrying a helper's lineage is restricted by it, not authorized to
  observe or drive that helper's children. Refuse it across this route family.
  """
  owner, payload = _resolve_owner(token, db)
  if payload.get("scope") == "delegation":
    delegation_id = payload.get("delegation_id")
    chat_id = payload.get("delegation_chat")
    app_id = payload.get("app_id")
    row = db.query(models.Delegation).filter(
      models.Delegation.id == delegation_id,
      models.Delegation.child_chat_id == chat_id,
      models.Delegation.app_id == app_id,
    ).first()
    if row is None:
      raise HTTPException(status_code=403, detail="Delegation token is stale.")
    return Principal(
      owner=owner, app_id=int(app_id) if app_id is not None else None, scope="delegation",
      chat_id=str(chat_id), delegation_id=str(delegation_id),
      browser=BrowserLineage.from_claims(payload),
    )
  principal = _generic_principal(owner, payload, db)
  if principal.scope == "app" and principal.delegation_id is not None:
    raise HTTPException(
      status_code=403,
      detail="Delegated app tokens cannot act as helper agents.",
    )
  agent = principal.app_agent
  if agent is not None and agent.chat and agent.run:
    # A confined app agent steers only its own chat's helpers.
    return replace(principal, chat_id=agent.chat, run_id=agent.run)
  return principal


def _chat_view_principal(
  token: str = Depends(_oauth2),
  db: Session = Depends(get_db),
  embed_instance_id: str | None = Header(
    default=None, alias="X-Mobius-Embed-Instance",
  ),
) -> Principal:
  """Resolve owner/app or a server-verified exact-chat embed principal.

  Private: routes use ``get_chat_view_principal`` (no shared chat's guest)
  or ``get_chat_view_principal_with_guests``. Every call site must
  additionally invoke ``require_chat_embed_operation`` with the operation
  implemented by that endpoint; exact-chat ownership alone is never enough.
  """
  owner, payload = _resolve_owner(token, db)
  embed = _enforce_chat_embed_scope(payload, db, embed_instance_id)
  if embed is None:
    return _generic_principal(owner, payload, db)
  return Principal(
    owner=owner,
    app_id=embed["app_id"],
    app_instance_id=embed["app_nonce"],
    scope="chat_embed",
    chat_id=embed["chat_id"],
    embed_instance_id=embed["instance_id"],
    embed_session_id=embed["session_id"],
    embed_role=embed["role"],
    embed_reader=embed["reader"],
    operations=embed["operations"],
    delegation_id=embed["delegation_id"],
    delegation_chat=embed["delegation_chat"],
    via_agent_chat=embed["via_agent_chat"],
    browser=BrowserLineage.from_claims(payload),
    chat_guest=embed["chat_guest"],
  )


GUEST_REFUSED = "Only the chat's owner can do this."


def get_chat_view_principal(principal: Principal = Depends(_chat_view_principal)) -> Principal:
  """Owner/app or an exact-chat embed principal, never a shared chat's guest.

  A guest (``Principal.chat_guest``) is refused here, during dependency
  resolution, so a route is closed to guests unless it declares
  ``get_chat_view_principal_with_guests`` (or the owner-or-embed variant)
  where it declares its dependency. The routes that do are listed by
  ``guest_routes``, which a test holds to the expected table
  (``test_shared_chat_guest_allow_list``).
  """
  if principal.chat_guest:
    raise HTTPException(status_code=403, detail=GUEST_REFUSED)
  return principal


def admits_chat_guests() -> None:
  """Marks a route a shared chat's guest may reach. The guest-admitting
  dependencies depend on it, and a route reached by a media token alone
  declares it in ``dependencies=``; ``guest_routes`` and the relay read it."""


def get_chat_view_principal_with_guests(
  principal: Principal = Depends(_chat_view_principal),
  _guests: None = Depends(admits_chat_guests),
) -> Principal:
  """``get_chat_view_principal`` that also admits a shared chat's guest."""
  return principal


def _no_app_token(principal: Principal) -> Principal:
  if principal.scope == "app":
    raise HTTPException(status_code=403, detail="App token is not valid here.")
  return principal


def get_owner_chat_embed_or_guest_principal(
  principal: Principal = Depends(get_chat_view_principal_with_guests),
) -> Principal:
  """``get_owner_or_chat_embed_principal`` that also admits a shared chat's guest."""
  return _no_app_token(principal)


def guest_routes(app) -> set[tuple[str, str]]:
  """``(method, path)`` of every route a shared chat's guest may reach: the
  ones whose dependencies include ``admits_chat_guests``. The one list."""
  def marked(dependant) -> bool:
    return any(dep.call is admits_chat_guests or marked(dep) for dep in dependant.dependencies)

  return {
    (method, path)
    for path, route in api_routes(app) if marked(route.dependant)
    for method in route.methods
  }


def api_routes(app) -> list[tuple[str, object]]:
  """``(full path, APIRoute)`` for every API route of ``app``, through
  included routers."""
  from fastapi import routing

  found = []
  for route in app.routes:
    if isinstance(route, routing.APIRoute):
      found.append((route.path, route))
    elif hasattr(route, "effective_route_contexts"):
      for ctx in route.effective_route_contexts():
        if isinstance(ctx.original_route, routing.APIRoute):
          found.append((ctx.path, ctx.original_route))
  return found


def get_owner_or_chat_embed_principal(
  principal: Principal = Depends(get_chat_view_principal),
) -> Principal:
  """Preserve an owner-only route while admitting its exact embed principal.

  Historically owner-only ChatView endpoints must continue rejecting generic
  app tokens during dependency resolution (before path/body validation). The
  dedicated chat-embed principal is the sole scoped exception.
  """
  return _no_app_token(principal)


def require_chat_embed_operation(principal: Principal, operation: str) -> None:
  """Require one operation only when the caller is a chat-embed session.
  (Whether a shared chat's guest may reach the route at all is decided by
  its dependency: ``get_chat_view_principal`` refuses them.)"""
  if principal.scope == "chat_embed" and operation not in principal.operations:
    raise HTTPException(
      status_code=403,
      detail=f"Chat embed operation not allowed: {operation}.",
    )


def is_chat_guest(principal: Principal | None) -> bool:
  """A shared chat's invited person: a person, never the owner or owner input."""
  return bool(principal is not None and principal.chat_guest)


def chat_embed_session_is_active(session_id: str | None) -> bool:
  """Detached liveness check for long-lived embedded SSE responses."""
  if not session_id:
    return False
  db = SessionLocal()
  try:
    grant = db.query(models.ChatEmbedGrant).filter(
      models.ChatEmbedGrant.session_id == session_id,
    ).first()
    owner = db.query(models.Owner).first()
    return bool(
      grant is not None
      and grant.revoked_at is None
      and grant.consumed_at is not None
      and grant.session_expires_at is not None
      and grant.session_expires_at > now_naive_utc()
      and chat_embed_embedder_live(db, grant)
      and owner is not None
      and owner.token_epoch == grant.owner_epoch
      and chat_embed_grant_is_latest_consumed(db, grant)
    )
  finally:
    db.close()


def _embedded_chat_lifecycle(principal: Principal) -> bool:
  """Whether an embedded chat session may use a chat lifecycle control: only
  with ``chat:lifecycle``, which only a project member who pays for their own
  chat holds (``routes/chat_embed.OWN_SUBSCRIPTION_OPERATIONS``). False for
  any other caller, who passes the owner's own gate instead."""
  if principal.scope != "chat_embed":
    return False
  require_chat_embed_operation(principal, "chat:lifecycle")
  return True


def get_chat_lifecycle_principal(
  principal: Principal = Depends(get_chat_view_principal),
) -> Principal:
  """``get_current_owner_for_lifecycle_control`` for condensing a chat or
  switching its provider, also admitting that chat's own embedded session when
  it holds ``chat:lifecycle``. The route binds the session to its one chat
  (``resource_access.get_active_chat_for_principal``)."""
  if not _embedded_chat_lifecycle(principal):
    get_current_owner_for_lifecycle_control(principal)
  return principal


def get_chat_lifecycle_observer(
  principal: Principal = Depends(get_chat_view_principal),
) -> Principal:
  """``get_current_owner_for_full_access_control`` for reading or pausing a
  chat's condensing, also admitting the session ``get_chat_lifecycle_principal``
  admits."""
  if not _embedded_chat_lifecycle(principal):
    get_current_owner_for_full_access_control(principal)
  return principal


def get_owner_app_or_chat_embed_for_models(
  principal: Principal = Depends(get_chat_view_principal),
) -> models.Owner:
  """Read-only model/provider registry dependency for owner/app/embed actors."""
  require_chat_embed_operation(principal, "models:read")
  return principal.owner


# Ordered tiers for permission keys whose values form a ladder. Each
# request asks for a minimum level; the app passes iff its granted
# level is at or above it. `chat_log_access` is the first such ladder
# routed through require_app_permission; `cross_app_access` /
# `share_with_apps` keep their own bespoke min(A,B) check in
# routes/storage.py (two-sided, not a single-principal gate) and are
# deliberately NOT folded in here.
_PERMISSION_LADDERS: dict[str, dict[str, int]] = {
  "chat_log_access": {
    "none": 0,
    "summary": 1,
    "summary_with_deleted": 2,
  },
}


def require_app_permission(
  principal: Principal,
  key: str,
  level: str,
  db: Session,
) -> None:
  """Asserts the caller may use capability `key` at `level`, else 403.

  Owner tokens always pass — the permission map governs APPS, not the
  owner. For an app token, the granted level is read from the App row
  at request time (`getattr(app, key)`), so flipping the column revokes
  access on the very next call without rotating the 8h app JWT. This is
  the common gate for ladder-style app permissions
  (none/summary/summary_with_deleted);
  the boolean grants below (manage_apps, github_access) use their own
  small owner-or-app gates instead.

  App frames receive only app-scoped JWTs and run in opaque-origin sandboxes.
  This live-row gate is therefore an enforceable authorization boundary, while
  also making the owner's consent visible and immediately revocable.

  Raises:
    HTTPException: 403 if the app's granted level is below `level`, or
      if `app_id` no longer resolves to a live App row.
    KeyError: if `key`/`level` aren't a known ladder — a programming
      error at the call site, surfaced loudly rather than silently
      passing.
  """
  if principal.app_id is None:
    return  # owner token — the map governs apps, not the owner
  ladder = _PERMISSION_LADDERS[key]
  need = ladder[level]
  app = db.query(models.App).filter(models.App.id == principal.app_id).first()
  if app is None:
    raise HTTPException(status_code=401, detail="App not found.")
  granted = ladder.get((getattr(app, key, None) or "none").lower(), 0)
  if granted < need:
    raise HTTPException(
      status_code=403,
      detail=(
        f"This app's {key} is '{getattr(app, key, 'none')}' — "
        f"'{level}' is required for this request."
      ),
    )


def get_owner_or_app_with_manage_apps(
  principal: Principal = Depends(get_principal),
  db: Session = Depends(get_db),
) -> models.Owner:
  """Owner JWT, OR an app-scoped JWT whose App row has manage_apps=true.

  The App Store mini-app is the canonical caller — it ships
  `permissions.manage_apps: true` in its manifest so it can drive
  installs (POST /api/apps/install) and uninstalls (DELETE
  /api/apps/{id}) on the owner's behalf without holding the owner
  JWT directly. Any other app declaring the same permission inherits
  the same trust.

  Permission is gated by the App row, not the manifest the JWT was
  issued for — so revoking manage_apps (PATCH /api/apps/{id}) cuts
  off install access on the next request without rotating the JWT.
  """
  if principal.app_id is None:
    return principal.owner
  app = db.query(models.App).filter(models.App.id == principal.app_id).first()
  if not app:
    raise HTTPException(status_code=401, detail="App not found.")
  if bool(app.manage_apps):
    return principal.owner
  raise HTTPException(
    status_code=403,
    detail=(
      "This app needs permissions.manage_apps=true in its manifest "
      "to install or uninstall apps on your behalf."
    ),
  )


def install_reads_signed_in(
  principal: Principal = Depends(get_principal),
  db: Session = Depends(get_db),
) -> bool:
  """Whether this caller's app previews and installs read GitHub as the owner.

  Signing in lets a manifest, its files and its clone come from a private
  repository the owner can read, such as an app shared with them. Only the
  owner, or an app that also holds the GitHub data grant (``github_access``,
  as the Store does), may read those; ``manage_apps`` alone reads anonymously,
  so the owner's private repositories answer it exactly as missing ones do.
  Run after the route's own authorization dependency.
  """
  if principal.app_id is None:
    return True
  app = db.query(models.App).filter(models.App.id == principal.app_id).first()
  return bool(app is not None and app.github_access)


def update_reads_signed_in(
  app_id: int,
  principal: Principal = Depends(get_principal),
  db: Session = Depends(get_db),
) -> bool:
  """Whether an update check or preview of app ``app_id`` reads GitHub as the owner.

  The same boundary as ``install_reads_signed_in``, plus an app reading its
  own source: the owner, the app itself, or an app with ``github_access``
  fetch signed in. An app holding only ``manage_apps`` fetches another app's
  update anonymously, so commits in a private source the owner has not
  installed stay out of its reach.
  """
  if principal.app_id is None or principal.app_id == app_id:
    return True
  return install_reads_signed_in(principal, db)


def get_owner_or_app_with_manage_skills(
  principal: Principal = Depends(get_principal),
  db: Session = Depends(get_db),
) -> models.Owner:
  """Owner JWT, OR an app-scoped JWT whose App row has manage_skills=true.

  The Skills mini-app is the canonical caller — it ships
  `permissions.manage_skills: true` so its own UI can install a skill from an
  online source (POST /api/skills/install) and uninstall an installed one
  (DELETE /api/skills/{name}) on the owner's behalf without holding the owner
  JWT directly. Any other app declaring the same permission inherits the trust.

  Permission is gated by the live App row, not the manifest the JWT was issued
  for — so revoking manage_skills (PATCH /api/apps/{id}) cuts off install
  access on the next request without rotating the JWT. A boolean gate like
  manage_apps, not a ladder.
  """
  if principal.app_id is None:
    return principal.owner
  app = db.query(models.App).filter(models.App.id == principal.app_id).first()
  if not app:
    raise HTTPException(status_code=401, detail="App not found.")
  if bool(app.manage_skills):
    return principal.owner
  raise HTTPException(
    status_code=403,
    detail=(
      "This app needs permissions.manage_skills=true in its manifest "
      "to install or uninstall skills on your behalf."
    ),
  )


def get_owner_or_app_with_github_access(
  principal: Principal = Depends(get_principal),
  db: Session = Depends(get_db),
) -> models.Owner:
  """Owner JWT, OR an app-scoped JWT whose App row has github_access=true.

  This is the GitHub data grant: the GET-only REST proxy, mutation-rejecting
  GraphQL proxy, sanitized local source status, project-bound bounded source
  previews, and Contribute's narrow reviewed submit endpoints. Credential
  management is a separate github_connect grant.
  Neither capability can exfiltrate the stored token (INV1).

  Permission is read from the App row at request time (not baked into
  the JWT), so once the column is cleared access stops on the next
  request. Today the only thing that clears it is a reinstall from a
  manifest that no longer declares the grant — AppUpdate has no
  github_access field, so a plain PATCH can't toggle it.
  """
  owner = principal.owner
  if principal.app_id is None:
    # Every route behind this capability may proceed to GitHub network I/O.
    # Authorization is complete, so do not pin its pooled connection for the
    # upstream request's lifetime. Routes that also depend on this same Session
    # can reuse it normally; SQLAlchemy checks out a fresh connection on their
    # next query.
    db.close()
    return owner
  app = db.query(models.App).filter(models.App.id == principal.app_id).first()
  if not app:
    raise HTTPException(status_code=401, detail="App not found.")
  if bool(app.github_access):
    db.close()
    return owner
  raise HTTPException(
    status_code=403,
    detail=(
      "This app needs permissions.github_access=true in its manifest "
      "to read GitHub data or submit reviewed contributions on your behalf."
    ),
  )


def get_owner_or_app_with_connections_manage(
  principal: Principal = Depends(get_principal),
  db: Session = Depends(get_db),
) -> models.Owner:
  """Owner JWT, OR an app-scoped JWT whose App row has connections_manage=true.

  The connection-registry grant: list/add/re-check/toggle/remove on
  /api/connectors. Stored keys and broker capabilities never cross that
  surface (responses omit them; the broker keeps its own loopback gate), so
  the grant manages rows without ever holding what they protect. Like
  github_access, permission is read from the App row at request time, so a
  reinstall from a manifest without the grant revokes it on the next request.
  """
  owner = principal.owner
  if principal.app_id is None:
    return owner
  app = db.query(models.App).filter(models.App.id == principal.app_id).first()
  if not app:
    raise HTTPException(status_code=401, detail="App not found.")
  if bool(app.connections_manage):
    return owner
  raise HTTPException(
    status_code=403,
    detail=(
      "This app needs permissions.connections_manage=true in its manifest "
      "to manage MCP connections on your behalf."
    ),
  )


def get_owner_or_app_with_connect_manage(
  principal: Principal = Depends(get_principal),
  db: Session = Depends(get_db),
) -> models.Owner:
  """Owner JWT, or an app token granted external-machine management."""
  owner = principal.owner
  if principal.app_id is None:
    return owner
  app = db.query(models.App).filter(models.App.id == principal.app_id).first()
  if not app:
    raise HTTPException(status_code=401, detail="App not found.")
  if bool(app.connect_manage):
    return owner
  raise HTTPException(
    status_code=403,
    detail=(
      "This app needs permissions.connect_manage=true in its manifest "
      "to manage paired machines on your behalf."
    ),
  )


def get_connect_manager_before_a_wait(
  owner: models.Owner = Depends(get_owner_or_app_with_connect_manage),
  db: Session = Depends(get_db),
) -> models.Owner:
  """The same check, for a route that then waits on another machine, for up to
  a command's whole run, and holds no database connection meanwhile. ``owner``
  leaves the session, so such a route must not use it there."""
  db.close()
  return owner


def require_account_owner(principal: Principal = Depends(get_principal)) -> None:
  """The owner's own accounts (the Möbius account's profile, sign-in email,
  deployments and credit; the GitHub connection; their public Store
  identity) are theirs alone, like their own device: the API never serves
  them to a shared-browser guest or work it started, whatever workspace
  access the guest holds."""
  if acts_for_guest(principal):
    raise HTTPException(403, "Only the installation owner can use this account.")


def require_account_owner_control(principal: Principal = Depends(get_principal)) -> None:
  """``require_account_owner`` for changes, which a delegated helper may not
  make either. Deliberately independent of how much workspace access a guest
  holds, unlike ``require_installation_owner_control``.

  Linking the owner's Möbius account, and writes to GitHub or the Community
  Store under the owner's identity, require this: Contribute's PR sends,
  updates, assignments, merges and replies, project pushes, and Store
  publishing, reviews and install receipts. A guest's apps may read GitHub
  through the owner's connection but never act on it as the owner."""
  require_nondelegated_owner_control(principal)
  require_account_owner(principal)


def get_owner_or_app_with_identity_manage(
  principal: Principal = Depends(get_principal),
  db: Session = Depends(get_db),
) -> models.Owner:
  require_account_owner(principal)
  return _identity_manager(principal, db)


def get_identity_reader(
  principal: Principal = Depends(get_principal_or_public_service),
  db: Session = Depends(get_db),
) -> models.Owner:
  """``get_owner_or_app_with_identity_manage`` for reads a public service makes."""
  require_account_owner(principal)
  return _identity_manager(principal, db)


def get_handle_directory_reader(
  principal: Principal = Depends(get_principal_or_public_service),
  db: Session = Depends(get_db),
) -> models.Owner:
  """``get_identity_reader`` for the public handle directory. It resolves
  other accounts' handles rather than reading this owner's account, so the
  apps a guest uses may look collaborators up too."""
  return _identity_manager(principal, db)


def _identity_manager(principal: Principal, db: Session) -> models.Owner:
  """Owner JWT, or an app with the reviewed identity-management grant.

  This grant lives in the accepted capability contract rather than a second
  model column: identity is a package-owned system integration, and every
  install/update already replaces that contract atomically. Omission on a
  later app version therefore revokes access on the next request.
  """
  owner = principal.owner
  if principal.app_id is None:
    return owner
  app = db.query(models.App).filter(models.App.id == principal.app_id).first()
  if not app:
    raise HTTPException(status_code=401, detail="App not found.")
  contract = app.capability_contract if isinstance(app.capability_contract, dict) else {}
  data = contract.get("data") if isinstance(contract.get("data"), dict) else {}
  if data.get("identity_manage") is True:
    return owner
  raise HTTPException(
    status_code=403,
    detail=(
      "This app needs permissions.identity_manage=true in its manifest "
      "to read or update your Möbius identity."
    ),
  )


def get_owner_or_app_with_railway_manage(
  principal: Principal = Depends(get_principal),
  db: Session = Depends(get_db),
) -> models.Owner:
  """Owner JWT, or an app with reviewed Railway deployment authority."""
  require_account_owner(principal)
  owner = principal.owner
  if principal.app_id is None:
    return owner
  app = db.query(models.App).filter(models.App.id == principal.app_id).first()
  if not app:
    raise HTTPException(status_code=401, detail="App not found.")
  contract = app.capability_contract if isinstance(app.capability_contract, dict) else {}
  data = contract.get("data") if isinstance(contract.get("data"), dict) else {}
  if data.get("railway_manage") is True:
    return owner
  raise HTTPException(
    status_code=403,
    detail=(
      "This app needs permissions.railway_manage=true in its manifest "
      "to manage Railway deployments on your behalf."
    ),
  )


def get_owner_or_app_with_channels_manage(
  principal: Principal = Depends(get_principal),
  db: Session = Depends(get_db),
) -> models.Owner:
  """The owner or their top-level agent, or an app holding ``channels_manage``.

  Outside channels receive owner notifications and speak for the owner in
  other places, so, like a push subscription, a delegated helper or a
  shared-browser guest may not manage or post to one. The grant lives in the
  accepted capability contract (see ``_identity_manager``): omission on a later
  app version revokes it on the next request. A helper can mint an app
  credential that keeps its delegation, so both branches check lineage first.
  """
  require_installation_owner_control(principal)
  if principal.app_id is None:
    return _owner_principal_or_403(principal)
  app = db.query(models.App).filter(models.App.id == principal.app_id).first()
  if not app:
    raise HTTPException(status_code=401, detail="App not found.")
  contract = app.capability_contract if isinstance(app.capability_contract, dict) else {}
  data = contract.get("data") if isinstance(contract.get("data"), dict) else {}
  if data.get("channels_manage") is True:
    return principal.owner
  raise HTTPException(
    status_code=403,
    detail=(
      "This app needs permissions.channels_manage=true in its manifest "
      "to manage or post to your outside channels."
    ),
  )


def get_owner_or_app_with_store_review(
  principal: Principal = Depends(get_principal),
  db: Session = Depends(get_db),
) -> models.Owner:
  """The owner or their top-level agent, or an app holding ``store_review``.

  Its own permission, so the app that reviews for the Store does not also get
  to install and remove apps. mobius.you still answers only the one Möbius
  named as the Store's reviewer.
  """
  require_account_owner_control(principal)
  if principal.app_id is None:
    return principal.owner
  app = db.query(models.App).filter(models.App.id == principal.app_id).first()
  if not app:
    raise HTTPException(status_code=401, detail="App not found.")
  contract = app.capability_contract if isinstance(app.capability_contract, dict) else {}
  data = contract.get("data") if isinstance(contract.get("data"), dict) else {}
  if data.get("store_review") is True:
    return principal.owner
  raise HTTPException(
    status_code=403,
    detail=(
      "This app needs permissions.store_review=true in its manifest "
      "to review apps for the App Store."
    ),
  )


LOCATION_OWNER_ONLY = "Location history belongs to the installation owner."


def _require_location_owner(principal: Principal) -> None:
  """The owner's phone trail is theirs alone, like their own device: never a
  shared-browser guest or an app, service, agent or helper working for one,
  whatever workspace access the guest holds."""
  if acts_for_guest(principal):
    raise HTTPException(403, LOCATION_OWNER_ONLY)


def get_location_owner(principal: Principal = Depends(get_principal)) -> models.Owner:
  """``get_current_owner`` for the location writes the owner's phone makes:
  an owner bearer (or the owner's own agent), never an app or a guest."""
  owner = _owner_principal_or_403(principal)
  _require_location_owner(principal)
  return owner


def get_owner_or_app_with_location_history_read(
  principal: Principal = Depends(get_principal),
  db: Session = Depends(get_db),
) -> models.Owner:
  """Owner JWT, or an app with the reviewed location-history grant.

  Like ``identity_manage``, the grant lives in the accepted capability
  contract, so an app version that stops declaring it loses access on the
  next request. A guest, or an app working for one, is refused first: the
  grant lets the owner's apps read the owner's trail, not a guest's.
  """
  _require_location_owner(principal)
  owner = principal.owner
  if principal.app_id is None:
    return owner
  app = db.query(models.App).filter(models.App.id == principal.app_id).first()
  if not app:
    raise HTTPException(status_code=401, detail="App not found.")
  contract = app.capability_contract if isinstance(app.capability_contract, dict) else {}
  data = contract.get("data") if isinstance(contract.get("data"), dict) else {}
  if data.get("location_history_read") is True:
    return owner
  raise HTTPException(
    status_code=403,
    detail=(
      "This app needs permissions.location_history_read=true in its manifest "
      "to read your location history."
    ),
  )


def get_credits_reader(
  principal: Principal = Depends(get_principal),
  db: Session = Depends(get_db),
) -> models.Owner:
  """Who may see the owner's credits: the balance, earnings and history.

  The owner, or an app holding the reviewed ``credits_manage`` grant; never a
  shared-browser guest or work a guest started, since these are the
  installation owner's private finances. Every credits route that reads the
  owner's account uses this or ``get_credits_controller``, so the grant and the
  guest refusal cannot be applied one without the other.
  """
  if principal.browser is not None:
    raise HTTPException(403, "Only the installation owner can see their credits.")
  return _require_credits_manage(principal, db)


def get_credits_controller(
  principal: Principal = Depends(get_principal),
  db: Session = Depends(get_db),
) -> models.Owner:
  """Who may move the owner's credits: pair, buy, fund, publish, withdraw.

  The human owner or an app with the accepted Store grant. An agent's owner
  bearer is not consent, nor is an app bearer that the agent minted from it.
  """
  require_installation_owner_control(principal)
  if principal.app_id is None:
    require_owner_input_principal(principal)
  elif principal.via_agent_chat is not None:
    raise HTTPException(403, "An agent cannot manage your credits through an app token.")
  return _require_credits_manage(principal, db)


def _require_credits_manage(principal: Principal, db: Session) -> models.Owner:
  """The owner, or a Store app's accepted ``credits_manage`` contract.

  The owner's credits are money at the paired credits service. That is its own
  critical grant, never implied by ``identity_manage``, whose consent covers
  only the sign-in link. Like that grant it lives in the accepted capability
  contract, so an app version that stops declaring it loses access on the next
  request.
  """
  if principal.app_id is None:
    return principal.owner
  app = db.query(models.App).filter(models.App.id == principal.app_id).first()
  if not app:
    raise HTTPException(status_code=401, detail="App not found.")
  _require_credits_app_consent(app)
  if _contract_data(app).get("credits_manage") is True:
    return principal.owner
  raise HTTPException(
    status_code=403,
    detail=(
      "This app needs permissions.credits_manage=true in its manifest "
      "to see or manage your credits."
    ),
  )


def _contract_data(app: models.App) -> dict:
  contract = app.capability_contract if isinstance(app.capability_contract, dict) else {}
  data = contract.get("data")
  return data if isinstance(data, dict) else {}


def app_manages_credits(app: models.App) -> bool:
  """Whether the app holds an accepted ``credits_manage`` grant, so a charge
  answer may still reveal the owner's balance to it. Only a Store app's
  accepted first-open consent grants it; a local app that merely declares it
  is a spend-only payer."""
  return (_contract_data(app).get("credits_manage") is True
          and app_consent.gated(app) and app_consent.status(app) == "accepted")


def _require_credits_app_consent(app: models.App) -> None:
  """Local manifests never self-grant access to the owner's credits.

  Use the same Store/consent boundary as first-open approval, not package
  identity: local apply can copy these permissions into a contract without
  ever showing the owner a consent card. So ``credits_manage`` is Store-only:
  a local app never gets it, whatever its manifest declares.
  """
  if not app_consent.gated(app) or app_consent.status(app) != "accepted":
    raise HTTPException(
      status_code=403,
      detail="App credits permissions need an installed Store app with accepted consent.",
    )


def spend_credits_targets(app: models.App) -> list[str]:
  """The ``"<seller>/<app>"`` entries the owner allowed this app to pay for."""
  targets = _contract_data(app).get("spend_credits")
  return [t for t in targets if isinstance(t, str)] if isinstance(targets, list) else []


def spend_credits_allows(app: models.App, seller: str, priced_app: str) -> bool:
  """Whether the owner allowed this app to pay ``seller``'s ``priced_app``.

  ``"*/<app>"`` allows every creator of that app name, as a marketplace needs.
  ``*`` is that wildcard only in the grant: no creator is literally named
  ``*``, so a charge naming that seller is never allowed.
  """
  if seller == "*":
    return False
  targets = spend_credits_targets(app)
  return f"{seller}/{priced_app}" in targets or f"*/{priced_app}" in targets


def stable_creator_can_be_paid(app: models.App, creator: str, priced_app: str) -> bool:
  """Whether the owner allowed this app to pay a durable ``seller:`` creator.

  The creator id names one account at one credits service, so a rename never
  changes who the grant pays. ``"*/<app>"`` covers it as it covers a handle.
  """
  if app_consent.dormant(app):
    return False
  targets = spend_credits_targets(app)
  return f"{creator}/{priced_app}" in targets or f"*/{priced_app}" in targets


def get_credits_spender(
  principal: Principal = Depends(get_principal),
  db: Session = Depends(get_db),
) -> models.App:
  """The paying app: its own service, with a reviewed ``spend_credits`` grant.

  A charge spends the owner's money, so only the app's reviewed backend may
  make one: never its browser frame, which untrusted page content can drive,
  and never a public invocation (``get_principal`` refuses that scope), whose
  caller is a visitor. A service a shared-browser guest or delegated helper
  invoked is refused too: neither may spend the installation owner's credits.
  The route then refuses a seller the grant does not name, and holds every
  charge for the owner's Pay.
  """
  require_nondelegated_owner_control(principal)
  if principal.app_id is None or not principal.app_is_service:
    raise HTTPException(
      status_code=403,
      detail="Only an app's own service can spend credits for the owner.",
    )
  if principal.browser is not None:
    raise HTTPException(
      status_code=403,
      detail="Only the installation owner's own use of an app can spend their credits.",
    )
  app = db.query(models.App).filter(models.App.id == principal.app_id).first()
  if not app:
    raise HTTPException(status_code=401, detail="App not found.")
  # A Store app's first-open consent covers its spending. A local app needs
  # no standing grant just to spend: every charge waits for the owner's Pay
  # (credits_confirmations). It never manages credits, even if it asks to.
  if app_consent.gated(app):
    _require_credits_app_consent(app)
  if not spend_credits_targets(app):
    raise HTTPException(
      status_code=403,
      detail=(
        "This app needs permissions.spend_credits in its manifest, listing the "
        "\"<seller>/<app>\" it pays for, to spend credits."
      ),
    )
  return app


def credits_charge_apps(app: models.App) -> list[str]:
  """The owner's priced apps whose charges this app may check."""
  apps = _contract_data(app).get("check_credits_charges")
  return [a for a in apps if isinstance(a, str)] if isinstance(apps, list) else []


def get_credits_receipt_reader(
  principal: Principal = Depends(get_principal_or_public_service),
  db: Session = Depends(get_db),
) -> models.App:
  """An app service that checks sales of the apps its ``check_credits_charges``
  grant names, on either lane.

  Checking a charge moves no money, and the caller that most needs it is the
  public lane: a marketplace answering a visitor who says they paid. So,
  unlike ``get_credits_spender``, a service a delegated helper or a
  shared-browser guest invoked may check one too. The browser frame stays
  excluded, as for every credits action. A Store app's token resolves only
  under its accepted consent (``app_consent.session_valid``), so the owner has
  seen this grant's row. A local app's manifest is the owner's own, and the
  read is limited to payments made to this owner for the apps it names
  (``credits_client.own_sale_receipt``), so it may check one without managing
  credits.
  """
  if principal.app_id is None or not (
    principal.app_is_service or principal.app_is_public_service
  ):
    raise HTTPException(
      status_code=403,
      detail="Only an app's own service can check a credits charge.",
    )
  app = db.query(models.App).filter(models.App.id == principal.app_id).first()
  if not app:
    raise HTTPException(status_code=401, detail="App not found.")
  if not credits_charge_apps(app):
    raise HTTPException(
      status_code=403,
      detail=(
        "This app needs permissions.check_credits_charges in its manifest, "
        "listing the priced apps whose charges it checks."
      ),
    )
  return app


def get_credits_price_reader(
  principal: Principal = Depends(get_principal),
  db: Session = Depends(get_db),
) -> models.Owner | models.App:
  """Owner JWT, or a consented Store app's credits-management/spending grant.

  A paying app reads the seller's published price to show the owner before it
  charges. Prices are public at the credits service, so reading one grants no
  spending or account authority and needs no credits-management grant. A
  local app therefore reads them unasked; each charge waits for the owner's Pay.
  """
  owner = principal.owner
  if principal.app_id is None:
    return owner
  app = db.query(models.App).filter(models.App.id == principal.app_id).first()
  if not app:
    raise HTTPException(status_code=401, detail="App not found.")
  if app_consent.gated(app):
    _require_credits_app_consent(app)
  if app_manages_credits(app) or spend_credits_targets(app):
    return app
  raise HTTPException(
    status_code=403,
    detail="This app needs permissions.spend_credits in its manifest to read credit prices.",
  )


def get_owner_or_app_with_github_connect(
  principal: Principal = Depends(get_principal),
  db: Session = Depends(get_db),
) -> models.Owner:
  """Owner JWT, or an app token with live GitHub credential authority.

  The connection is the owner's credential: neither a delegated helper nor a
  shared-browser guest, or work it started, may read or change it."""
  require_account_owner_control(principal)
  owner = principal.owner
  if principal.app_id is None:
    db.close()
    return owner
  app = db.query(models.App).filter(models.App.id == principal.app_id).first()
  if not app:
    raise HTTPException(status_code=401, detail="App not found.")
  if bool(app.github_connect):
    db.close()
    return owner
  raise HTTPException(
    status_code=403,
    detail=(
      "This app needs permissions.github_connect=true in its manifest "
      "to manage the GitHub connection on your behalf."
    ),
  )


def get_owner_or_app_with_filesystem_access(
  principal: Principal = Depends(get_principal),
  db: Session = Depends(get_db),
) -> models.Owner:
  """Owner JWT, or an app token with live filesystem_access authority.

  The grant is deliberately narrow in identity but broad in filesystem scope:
  /api/fs still enforces its root, secret deny-list, symlink containment, and
  size limits. Reading the live App row makes reinstall/revocation effective on
  the next request without waiting for the eight-hour app token to expire.
  """
  if principal.app_id is None:
    return principal.owner
  app = db.query(models.App).filter(models.App.id == principal.app_id).first()
  if not app:
    raise HTTPException(status_code=401, detail="App not found.")
  if bool(app.filesystem_access):
    return principal.owner
  raise HTTPException(
    status_code=403,
    detail=(
      "This app needs permissions.filesystem_access=true in its manifest "
      "to use the owner filesystem."
    ),
  )


def revocable_browser_stream(iterator, principal: Principal):
  """End an open guest stream once its grant, session or owner sign-in ends.

  Liveness is rechecked off the event loop and only when access may have
  changed (``access_signal``), so streamed events cost no queries and an idle
  stream still closes promptly on revocation or logout.
  """
  if not acts_for_guest(principal):
    return iterator
  # Read plain values now, while the request's ORM session is still open.
  return _until_browser_revoked(
    iterator, principal.browser, principal.owner.id, principal.owner.token_epoch,
  )


def _browser_stream_active(lineage: BrowserLineage, owner_id: int, owner_epoch: int) -> bool:
  with SessionLocal() as db:
    owner = db.get(models.Owner, owner_id)
    return (owner is not None and owner.token_epoch == owner_epoch
            and browser_access.is_live(db, lineage, owner_id))


async def _until_browser_revoked(iterator, lineage: BrowserLineage, owner_id: int, owner_epoch: int):
  # The request authorized this stream before the revision could be read,
  # so check once up front (checked=None) and then only on change.
  chunks = access_signal.until_revoked(
    iterator, lambda: _browser_stream_active(lineage, owner_id, owner_epoch),
    checked=None, recheck_seconds=access_signal.OUT_OF_PROCESS_RECHECK_SECONDS,
  )
  try:
    async for chunk in chunks:
      yield chunk
  except access_signal.AccessRevoked:
    return
  finally:
    await chunks.aclose()
