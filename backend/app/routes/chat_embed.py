"""Server-authorized capability exchange for opaque embedded chat frames.

The navigated document is intentionally inert and carries no URL credential.
An app-scoped caller mints a random one-time grant for one app-owned chat and
embed instance; a project member mints one for their own or a shared member
chat (``routes/project_guest_chats``). The nested frame receives that grant only through postMessage,
exchanges it once, and uses the returned short-lived ``chat_embed`` JWT from
memory. Browser frame metadata is never an authorization input.
"""

import hashlib
import secrets
from datetime import timedelta

from fastapi import APIRouter, Depends, Header, HTTPException
from pydantic import BaseModel, Field, field_validator
from sqlalchemy.orm import Session

from app import app_consent, auth, browser_access, models
from app.browser_access import BrowserLineage
from app.config import get_settings
from app.database import get_db
from app.deps import (
  admits_chat_guests,
  Principal, chat_embed_embedder_live, chat_embed_grant_is_latest_consumed, chat_embed_holder_filter,
  get_principal, reject_cross_site,
)
from app.resource_access import require_active_chat_access
from app.timeutil import now_naive_utc
from app.theme import theme_data

router = APIRouter()
app_router = APIRouter(prefix="/api/app-chats", tags=["app-chat-embed"])
session_router = APIRouter(prefix="/api/app-chat-embeds", tags=["app-chat-embed"])

BOOTSTRAP_TTL = timedelta(seconds=60)
SESSION_TTL = timedelta(minutes=15)
PARTICIPANT_OPERATIONS = (
  "chat:read",
  "chat:send",
  "chat:stream",
  "chat:stop",
  "chat:settings",
  "chat:uploads",
  "chat:media",
  "models:read",
)
# Someone else's shared project member chat: read and follow it, no more.
READER_OPERATIONS = ("chat:read", "chat:stream", "chat:media")
# An app's own chat: a participant that may also read the chat's token and
# cost accounting. Project guests and readers never see the owner's spend.
APP_OPERATIONS = (*PARTICIPANT_OPERATIONS, "chat:usage")
# The own chat of a project member who joined by @handle. Their own
# subscription carries it (``agent_relay``), so its usage is their spend, and
# they condense it or move it to another provider as an owner does her chats
# (``chat:lifecycle``, ``deps.get_chat_lifecycle_principal``). Any model call
# that takes goes through their Möbius too. Never an app's or a reader's.
OWN_SUBSCRIPTION_OPERATIONS = (*PARTICIPANT_OPERATIONS, "chat:usage", "chat:lifecycle")
# The own chat of a member invited by link. The owner's subscription carries
# it, and such a member may use any model the owner has: they
# switch its provider and condense it like any chat, but never see its usage,
# which is the owner's spend.
LINK_MEMBER_OPERATIONS = (*PARTICIPANT_OPERATIONS, "chat:lifecycle")
# A shared chat's guest (``chat_shares``): read, follow, write, stop, attach
# and see the chat's media, in that one chat. No settings, model list, usage
# or lifecycle: those are the owner's.
GUEST_OPERATIONS = (
  "chat:read", "chat:stream", "chat:send", "chat:stop", "chat:uploads", "chat:media",
)


class EmbedInstanceBody(BaseModel):
  instance_id: str = Field(min_length=16, max_length=160)

  @field_validator("instance_id")
  @classmethod
  def validate_instance_id(cls, value: str) -> str:
    value = value.strip()
    if not value or any(ord(ch) < 33 or ord(ch) > 126 for ch in value):
      raise ValueError("instance_id must contain visible ASCII characters")
    return value


def _secret_hash(secret: str) -> str:
  return hashlib.sha256(secret.encode("utf-8")).hexdigest()


def _bearer_secret(authorization: str | None) -> str:
  scheme, separator, value = (authorization or "").partition(" ")
  if not separator or scheme.lower() != "bearer" or not value.strip():
    raise HTTPException(status_code=401, detail="Missing embed bootstrap grant.")
  return value.strip()


@app_router.post(
  "/{chat_id}/embed-capability",
  dependencies=[Depends(reject_cross_site)],
)
def mint_embed_capability(
  chat_id: str,
  body: EmbedInstanceBody,
  principal: Principal = Depends(get_principal),
  db: Session = Depends(get_db),
):
  """Mint a one-use bootstrap grant for one app-owned chat and frame."""
  if principal.scope != "app" or principal.app_id is None:
    raise HTTPException(
      status_code=403,
      detail="Only an app token may mint an embedded-chat capability.",
    )
  require_active_chat_access(db, chat_id, principal)
  app = db.query(models.App).filter(
    models.App.id == principal.app_id,
    models.App.deleted_at.is_(None),
  ).first()
  if app is None or not app.token_nonce:
    raise HTTPException(status_code=401, detail="App installation is not valid.")

  return mint_grant(
    db, chat_id=chat_id, instance_id=body.instance_id,
    owner_epoch=principal.owner.token_epoch, role="participant",
    app_id=principal.app_id, app_nonce=app.token_nonce,
    browser_grant_id=principal.browser_grant_id,
    browser_session_id=principal.browser.session_id if principal.browser else None,
    # Keep the minting token's agent lineage (auth.create_app_token): the
    # session must stay that helper's or agent's, never clean owner input.
    delegation_id=principal.delegation_id,
    delegation_chat=principal.delegation_chat,
    via_agent_chat=principal.via_agent_chat,
    # The app token was already matched to this acceptance (_enforce_app_scope).
    consent_id=app_consent.session_id(app),
  )


def mint_grant(
  db: Session, *, chat_id: str, instance_id: str, owner_epoch: int, role: str,
  app_id: int | None = None, app_nonce: str | None = None,
  project_member_id: str | None = None,
  chat_share_member_id: str | None = None,
  browser_grant_id: str | None = None, browser_session_id: str | None = None,
  delegation_id: str | None = None, delegation_chat: str | None = None,
  via_agent_chat: str | None = None, consent_id: str | None = None,
) -> dict:
  """Store one one-use grant for an app's or a project member's embedded
  chat, prune day-old ones, commit, and return what the opener hands the
  frame. A ``participant`` may drive the chat; a ``reader`` only follows it."""
  from app import project_guest_chats
  author = project_guest_chats.member_of(db, chat_id) if project_member_id is not None else None
  operations = (
    GUEST_OPERATIONS if chat_share_member_id is not None
    else APP_OPERATIONS if app_id is not None
    else READER_OPERATIONS if role != "participant"
    else (OWN_SUBSCRIPTION_OPERATIONS if author.handle else LINK_MEMBER_OPERATIONS)
    if author is not None and author.id == project_member_id
    else PARTICIPANT_OPERATIONS
  )
  now = now_naive_utc()
  db.query(models.ChatEmbedGrant).filter(
    models.ChatEmbedGrant.session_expires_at.isnot(None),
    models.ChatEmbedGrant.session_expires_at < now - timedelta(days=1),
  ).delete(synchronize_session=False)
  db.query(models.ChatEmbedGrant).filter(
    models.ChatEmbedGrant.session_id.is_(None),
    models.ChatEmbedGrant.expires_at < now - timedelta(days=1),
  ).delete(synchronize_session=False)
  secret = secrets.token_urlsafe(32)
  expires_at = now + BOOTSTRAP_TTL
  db.add(models.ChatEmbedGrant(
    token_hash=_secret_hash(secret),
    app_id=app_id,
    app_nonce=app_nonce,
    project_member_id=project_member_id,
    chat_share_member_id=chat_share_member_id,
    chat_id=chat_id,
    instance_id=instance_id,
    owner_epoch=owner_epoch,
    browser_grant_id=browser_grant_id,
    browser_session_id=browser_session_id,
    delegation_id=delegation_id,
    delegation_chat=delegation_chat,
    via_agent_chat=via_agent_chat,
    consent_id=consent_id,
    role=role,
    operations_json=list(operations),
    expires_at=expires_at,
  ))
  db.commit()
  return {"capability": secret, "expires_at": expires_at.isoformat() + "Z", "role": role}


# A guest's chat frame exchanges its one-use grant here (by the grant, not a
# session), so this is a guest route too.
@session_router.post(
  "/session", dependencies=[Depends(admits_chat_guests)],
)
def exchange_embed_capability(
  body: EmbedInstanceBody,
  authorization: str | None = Header(default=None),
  db: Session = Depends(get_db),
):
  """Atomically consume a bootstrap grant and return a chat-only session."""
  secret = _bearer_secret(authorization)
  token_hash = _secret_hash(secret)
  now = now_naive_utc()
  grant = db.query(models.ChatEmbedGrant).filter(
    models.ChatEmbedGrant.token_hash == token_hash,
  ).first()
  if (
    grant is None
    or grant.revoked_at is not None
    or grant.consumed_at is not None
    or grant.expires_at <= now
    or grant.instance_id != body.instance_id
  ):
    raise HTTPException(status_code=401, detail="Embed bootstrap grant is invalid.")
  owner = db.query(models.Owner).first()
  if (
    owner is None
    or owner.token_epoch != grant.owner_epoch
    or not chat_embed_embedder_live(db, grant)
  ):
    raise HTTPException(status_code=401, detail="Embed bootstrap grant was revoked.")

  browser = BrowserLineage.of(grant.browser_grant_id, grant.browser_session_id)
  browser_access.require_live(db, browser, owner.id)

  # A lost/slow response can make the parent mint and exchange a replacement
  # while this older request is still in flight. Grant creation order is the
  # handoff order: once a newer grant for the exact frame has been consumed,
  # an older grant may never finish later and revoke/replace it. A merely
  # minted replacement intentionally does not supersede the still-valid session.
  if not chat_embed_grant_is_latest_consumed(db, grant):
    grant.revoked_at = now
    db.commit()
    raise HTTPException(status_code=401, detail="Embed bootstrap grant was superseded.")

  session_id = secrets.token_hex(24)
  session_expires_at = now + SESSION_TTL
  consumed = db.query(models.ChatEmbedGrant).filter(
    models.ChatEmbedGrant.token_hash == token_hash,
    models.ChatEmbedGrant.consumed_at.is_(None),
    models.ChatEmbedGrant.revoked_at.is_(None),
    models.ChatEmbedGrant.expires_at > now,
  ).update({
    models.ChatEmbedGrant.consumed_at: now,
    models.ChatEmbedGrant.session_id: session_id,
    models.ChatEmbedGrant.session_expires_at: session_expires_at,
  }, synchronize_session=False)
  if consumed != 1:
    db.rollback()
    raise HTTPException(status_code=401, detail="Embed bootstrap grant was replayed.")
  # The conditional consume and the eager older-row revoke are separate SQL
  # statements. Re-read after stamping so an older transaction that overlapped
  # a newer successful exchange returns 401 instead of a stale session token.
  db.expire(grant)
  grant = db.query(models.ChatEmbedGrant).filter(
    models.ChatEmbedGrant.token_hash == token_hash,
  ).one()
  if not chat_embed_grant_is_latest_consumed(db, grant):
    grant.revoked_at = now
    db.commit()
    raise HTTPException(status_code=401, detail="Embed bootstrap grant was superseded.")
  # A successful refresh supersedes every older session for this exact embed
  # instance. The old session remains valid until this atomic handoff succeeds,
  # then becomes unusable on its very next server request.
  db.query(models.ChatEmbedGrant).filter(
    chat_embed_holder_filter(grant),
    models.ChatEmbedGrant.chat_id == grant.chat_id,
    models.ChatEmbedGrant.instance_id == grant.instance_id,
    models.ChatEmbedGrant.session_id.isnot(None),
    models.ChatEmbedGrant.id < grant.id,
    models.ChatEmbedGrant.session_id != session_id,
    models.ChatEmbedGrant.revoked_at.is_(None),
  ).update({models.ChatEmbedGrant.revoked_at: now}, synchronize_session=False)
  # This endpoint deliberately does not use the generic Sec-Fetch/Origin
  # guard. The caller is an opaque sandbox (Origin: null), and browser request
  # metadata is not an authorization boundary. The unguessable, one-use
  # server-stored bearer is the authority; CORS still prevents response reads
  # by unrelated web origins.
  claims = {
    "app_id": grant.app_id,
    "app_nonce": grant.app_nonce,
    "chat_id": grant.chat_id,
    "instance_id": grant.instance_id,
    "role": grant.role,
    "operations": list(grant.operations_json or []),
    "delegation_id": grant.delegation_id,
    "delegation_chat": grant.delegation_chat,
    "via_agent_chat": grant.via_agent_chat,
  }
  # A shared chat's guest learns their own @handle, so the frame puts their
  # bubbles on the right. Display only; the session is the authority.
  # They also learn the owner's, so her rows written before sharing (which
  # carry no stamp) are named too.
  guest_handle = owner_handle = None
  if grant.chat_share_member_id is not None:
    member = db.get(models.ChatShareMember, grant.chat_share_member_id)
    guest_handle = member.handle if member is not None else None
    share = db.get(models.ChatShare, grant.chat_id)
    owner_handle = share.owner_handle if share is not None else None
  db.commit()

  token = auth.create_chat_embed_session_token(
    owner_username=owner.username,
    token_epoch=owner.token_epoch,
    app_id=claims["app_id"],
    app_nonce=claims["app_nonce"],
    chat_id=claims["chat_id"],
    instance_id=claims["instance_id"],
    session_id=session_id,
    role=claims["role"],
    operations=claims["operations"],
    expires_delta=SESSION_TTL,
    browser=browser,
    delegation_id=claims["delegation_id"],
    delegation_chat=claims["delegation_chat"],
    via_agent_chat=claims["via_agent_chat"],
  )
  return {
    "token": token,
    "chat_id": claims["chat_id"],
    "app_id": claims["app_id"],
    "instance_id": claims["instance_id"],
    "role": claims["role"],
    "operations": claims["operations"],
    "expires_at": session_expires_at.isoformat() + "Z",
    # Theme data is already visible to the owning app frame. Returning it only
    # after the one-use exchange lets the nested renderer match the shell
    # without granting its narrow session access to the generic theme route.
    "theme": theme_data(get_settings().data_dir),
    **({"handle": guest_handle} if guest_handle else {}),
    **({"owner_handle": owner_handle} if owner_handle else {}),
  }


@app_router.delete(
  "/{chat_id}/embed-sessions/{instance_id}",
  dependencies=[Depends(reject_cross_site)],
)
def revoke_embed_sessions(
  chat_id: str,
  instance_id: str,
  principal: Principal = Depends(get_principal),
  db: Session = Depends(get_db),
):
  """Revoke active/pending sessions for an app-owned frame instance."""
  if principal.scope != "app" or principal.app_id is None:
    raise HTTPException(status_code=403, detail="Only an app token may revoke embeds.")
  require_active_chat_access(db, chat_id, principal)
  now = now_naive_utc()
  count = db.query(models.ChatEmbedGrant).filter(
    models.ChatEmbedGrant.app_id == principal.app_id,
    models.ChatEmbedGrant.chat_id == chat_id,
    models.ChatEmbedGrant.instance_id == instance_id,
    models.ChatEmbedGrant.revoked_at.is_(None),
  ).update({models.ChatEmbedGrant.revoked_at: now}, synchronize_session=False)
  db.commit()
  return {"revoked": count}


router.include_router(app_router)
router.include_router(session_router)
