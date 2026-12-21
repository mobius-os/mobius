"""The guest's own Möbius as the model relay for a host's guest-agent runs.

A handle guest's agent runs on the host (``project_guest_chats``), but the
guest's own subscription pays for it. The host's Agent Gateway forwards each
model request here instead of adding the host owner's login; this Möbius
checks a per-run ticket, adds the guest's own login, and calls the provider
(``routes/agent_relay``). The login never leaves this server.

The host proves itself with a relay secret this Möbius generated and gave it
when the guest accepted the invitation (``routes/project_agent_relay``). The
secret only asks for a ticket; the ticket is what a model request presents,
and it is bound to one run, provider and expiry. A grant belongs to the one
accepted invitation whose membership registered it (``invite_id``): both stop
working once the guest removes that invitation here or its access runs out
(``grant_current``), and accepting a newer invitation to the project starts
over (``drop_grant``).

The host runs the agent, so this Möbius cannot see a run start; it sees its
own owner act. A ticket is given only within ``ACTION_WINDOW`` of the owner
acting in one of their chats in that project under the grant's invitation, as
this Möbius passed the action on (``record_owner_action``,
``routes/remote_project_chats``): in the chat the
host names, or in any of them when it names none (a host from before chats
were named). The named chat is only the host's word, so what holds against a
host that lies is the window: the secret alone does not let it spend the
guest's subscription whenever it likes. Each model request is also cut to what
the Agent Gateway lets a confined agent ask (``routes/agent_relay``).
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import secrets
import uuid
from datetime import timedelta

import httpx
from fastapi import HTTPException
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Query, Session

from app import models, project_guest_chats, settled
from app.database import SessionLocal
from app.federation_transport import FederationTransportError, federation_request
from app.timeutil import now_naive_utc

log = logging.getLogger(__name__)

# A ticket lives as long as a run may: long enough for a long agent turn,
# short enough that a leaked one is useless soon.
TICKET_TTL = timedelta(hours=12)
# Model requests one ticket may carry, so a leaked ticket cannot run forever.
TICKET_MAX_REQUESTS = 4000
# Tokens one ticket may use, counted per request as its input (from its size)
# plus the output it may ask for (``agent_relay_limits``): about three times a
# long honest run (400 requests of 150k tokens), so only a host spending the
# guest's login far past any run reaches it.
TICKET_MAX_TOKENS = 60_000_000
# Runs one host may start within ``TICKET_RATE_WINDOW``, so a host that
# misbehaves cannot spend the guest's subscription without bound. Every turn
# and helper run asks for its own ticket, so this limits how fast runs start,
# not how many have run: a finished run stops counting once the window passes.
MAX_NEW_TICKETS = 120
TICKET_RATE_WINDOW = timedelta(hours=1)
# How long after the owner last acted in one of their chats on the host
# (sent, answered, condensed) the host may start runs there: a turn, and the
# follow-on runs it leads to, without the owner's subscription staying open
# to the host for good.
ACTION_WINDOW = timedelta(hours=12)


class TooManyTickets(Exception):
  """The host has started as many runs recently as it may."""


class NotOwnersRun(Exception):
  """The host asked for a run where the owner has not acted lately."""


# The ticket route's ``detail.code`` for ``NotOwnersRun``: unlike a grant that
# is unknown or no longer current, the owner lifts it by sending in the chat,
# so the host says so (``agent_gateway._relay_ticket``).
OWNER_INACTIVE = "owner_inactive"


def _unseal(value: str | None) -> str | None:
  from app.routes.project_handle_invites import _unseal as unseal

  return unseal(value)


def _hash(secret: str) -> str:
  return hashlib.sha256(secret.encode("utf-8")).hexdigest()


def grant_for_secret(db: Session, secret: str) -> models.AgentRelayGrant | None:
  """The grant a presented relay secret names, or None."""
  if not secret:
    return None
  return db.query(models.AgentRelayGrant).filter(
    models.AgentRelayGrant.secret_hash == _hash(secret),
  ).first()


def grant_current(db: Session, grant: models.AgentRelayGrant) -> bool:
  """Whether the guest still has the membership this grant relays for: its
  accepted remote-project invitation, whose access has not run out. Checked
  at every use, so removing the project here or losing its access stops the
  host's runs at once, including those in progress.

  Access with no end is not current: only the host said so. Access kept
  here is clamped to ``MAX_ACCESS`` when it is stored
  (``remote_project_access.access_until``), and access stored before then
  was clamped once on upgrade (``schema_migrations``)."""
  now = now_naive_utc()
  invites = models.ReceivedProjectInvite
  return db.query(invites.id).filter(
    invites.id == grant.invite_id,
    invites.status == "accepted",
    invites.remote_project.is_(True),
    invites.from_host == grant.host,
    invites.remote_project_id == grant.remote_project_id,
    invites.access_token_sealed.isnot(None),
    invites.access_expires_at > now,
  ).first() is not None


def _accepted_newest_first(db: Session) -> Query[models.ReceivedProjectInvite]:
  """Accepted remote-project invitations, the latest accepted first: for a
  project accepted more than once, the first is the current membership."""
  invites = models.ReceivedProjectInvite
  return db.query(invites).filter(
    invites.status == "accepted",
    invites.remote_project.is_(True),
    invites.remote_project_id.isnot(None),
  ).order_by(invites.responded_at.desc(), invites.id.desc())


def _current_invite_id(db: Session, host: str, remote_project_id: str) -> str | None:
  """The invitation whose membership is current for a host's project."""
  invites = models.ReceivedProjectInvite
  row = _accepted_newest_first(db).filter(
    invites.from_host == host, invites.remote_project_id == remote_project_id,
  ).first()
  return row.id if row is not None else None


def _drop(db: Session, grants: Query[models.AgentRelayGrant]) -> None:
  for grant in grants.all():
    for model in (models.AgentRelayTicket, models.AgentRelayChat):
      db.query(model).filter(model.grant_id == grant.id).delete(synchronize_session=False)
    db.delete(grant)
  db.flush()


def forget_grant(db: Session, invite_id: str) -> None:
  """Drop the grant a removed invitation registered, with its tickets and
  the chats the owner acted in, so the secret its host holds stops working."""
  _drop(db, db.query(models.AgentRelayGrant).filter(
    models.AgentRelayGrant.invite_id == invite_id,
  ))


def drop_grant(db: Session, host: str, remote_project_id: str) -> None:
  """Drop a host's grant for one of its projects, with its tickets and the
  chats the owner acted in. Accepting a new invitation to that project does
  this: nothing the host could do under an earlier membership, which may have
  ended without this Möbius seeing it, carries over. The host relays again
  only once registered with a fresh secret, and only after the owner acts
  under the new invitation."""
  _drop(db, db.query(models.AgentRelayGrant).filter(
    models.AgentRelayGrant.host == host,
    models.AgentRelayGrant.remote_project_id == remote_project_id,
  ))


def set_grant_secret(
  db: Session, invite: models.ReceivedProjectInvite, secret: str,
) -> models.AgentRelayGrant:
  """Record the secret a host now holds for the project ``invite`` opened
  (kept only as a digest here), making the grant on first use.

  A new secret under the same invitation replaces the old one on the same
  grant, so the tickets already given for runs in progress stay valid: only
  the old secret stops asking for new ones. A grant another invitation
  registered is dropped first, as on acceptance."""
  host, remote_project_id = invite.from_host, str(invite.remote_project_id)
  row = db.query(models.AgentRelayGrant).filter(
    models.AgentRelayGrant.host == host,
    models.AgentRelayGrant.remote_project_id == remote_project_id,
  ).first()
  if row is not None and row.invite_id != invite.id:
    drop_grant(db, host, remote_project_id)
    row = None
  if row is None:
    row = models.AgentRelayGrant(
      id=str(uuid.uuid4()), host=host, remote_project_id=remote_project_id,
      invite_id=invite.id, secret_hash=_hash(secret),
    )
    db.add(row)
  else:
    row.secret_hash = _hash(secret)
  db.flush()
  return row


def record_owner_action(invite_id: str, chat_id: str) -> None:
  """Note that the owner just acted in one of their chats in the project an
  invitation opened, opening ``ACTION_WINDOW`` for runs there. Only the grant
  that invitation registered notes it: an action under an earlier
  invitation to the same project, still open here, opens nothing for a newer
  membership. Nothing to note before the host has this Möbius's relay: it
  runs none of the owner's turns then."""
  with SessionLocal() as db:
    grant = db.query(models.AgentRelayGrant).filter(
      models.AgentRelayGrant.invite_id == invite_id,
    ).first()
    if grant is None:
      return
    now = now_naive_utc()
    acted = models.AgentRelayChat
    if not db.query(acted).filter(
      acted.grant_id == grant.id, acted.chat_id == chat_id,
    ).update({acted.acted_at: now}, synchronize_session=False):
      db.add(acted(grant_id=grant.id, chat_id=chat_id, acted_at=now))
    # Chats not acted in within the window open nothing: keep the table small.
    db.query(acted).filter(
      acted.grant_id == grant.id, acted.acted_at <= now - ACTION_WINDOW,
    ).delete(synchronize_session=False)
    try:
      db.commit()
    except IntegrityError:
      # Another action in the same chat noted it first, just now.
      db.rollback()


def create_ticket(
  db: Session, grant: models.AgentRelayGrant, *, run: str, provider: str,
  chat: str | None,
) -> models.AgentRelayTicket:
  """One run's ticket, made when the host asks for it. Refused
  (``NotOwnersRun``) unless the owner acted within ``ACTION_WINDOW`` in
  ``chat``, or in any of their chats in the project when ``chat`` is None,
  and (``TooManyTickets``) once the host has been given ``MAX_NEW_TICKETS``
  within ``TICKET_RATE_WINDOW``."""
  now = now_naive_utc()
  acted = db.query(models.AgentRelayChat.chat_id).filter(
    models.AgentRelayChat.grant_id == grant.id,
    models.AgentRelayChat.acted_at > now - ACTION_WINDOW,
  )
  if chat is not None:
    acted = acted.filter(models.AgentRelayChat.chat_id == chat)
  if acted.first() is None:
    raise NotOwnersRun()
  tickets = db.query(models.AgentRelayTicket).filter(
    models.AgentRelayTicket.grant_id == grant.id,
  )
  # Prune this grant's expired tickets so the table stays bounded.
  tickets.filter(
    models.AgentRelayTicket.expires_at <= now,
  ).delete(synchronize_session=False)
  if tickets.filter(
    models.AgentRelayTicket.created_at > now - TICKET_RATE_WINDOW,
  ).count() >= MAX_NEW_TICKETS:
    raise TooManyTickets()
  row = models.AgentRelayTicket(
    id=str(uuid.uuid4()), grant_id=grant.id, run=run, provider=provider,
    requests=0, created_at=now, expires_at=now + TICKET_TTL,
  )
  db.add(row)
  db.flush()
  return row


def ticket(db: Session, ticket_id: str) -> models.AgentRelayTicket | None:
  return db.get(models.AgentRelayTicket, ticket_id)


def ticket_allows(db: Session, row: models.AgentRelayTicket) -> bool:
  """Whether this ticket may carry one more model request, counting it. It
  counts at admission, before the body is read, so a request that is then
  refused still uses one of the ticket's requests. One statement checks and
  counts, so requests in flight at once cannot each pass on the last one."""
  tickets = models.AgentRelayTicket
  counted = db.query(tickets).filter(
    tickets.id == row.id,
    tickets.expires_at > now_naive_utc(),
    tickets.requests < TICKET_MAX_REQUESTS,
    tickets.tokens_used < TICKET_MAX_TOKENS,
  ).update({tickets.requests: tickets.requests + 1}, synchronize_session="fetch")
  db.commit()
  return counted == 1


def ticket_spends(db: Session, row: models.AgentRelayTicket, tokens: int) -> bool:
  """Whether this ticket's token budget covers a request of ``tokens`` about
  to go to the provider, counting them. Separate from the request count, as
  the tokens are known only once the body is read; one statement, for the
  same reason as ``ticket_allows``."""
  tickets = models.AgentRelayTicket
  counted = db.query(tickets).filter(
    tickets.id == row.id,
    tickets.expires_at > now_naive_utc(),
    tickets.tokens_used + tokens <= TICKET_MAX_TOKENS,
  ).update({tickets.tokens_used: tickets.tokens_used + tokens}, synchronize_session="fetch")
  db.commit()
  return counted == 1


def ticket_owes(db: Session, ticket_id: str, tokens: int) -> None:
  """Count ``tokens`` more against a ticket's budget that its provider's reply
  showed a request used beyond what was reserved for it. The request has
  already run, so this does not ask whether the budget covers them: it may end
  above the budget, and the ticket then admits no further request
  (``ticket_allows``). One statement, as concurrent replies settle at once."""
  tickets = models.AgentRelayTicket
  db.query(tickets).filter(tickets.id == ticket_id).update(
    {tickets.tokens_used: tickets.tokens_used + tokens}, synchronize_session=False,
  )
  db.commit()


def public_url() -> str:
  """This Möbius's public base URL, where a host reaches its relay."""
  from app.config import get_settings

  settings = get_settings()
  origin = (settings.frontend_origin or "").rstrip("/")
  if origin.startswith("https://"):
    return origin
  return (settings.api_base_url or "").rstrip("/")


async def register_with_host(invite_id: str, host: str, remote_project_id: str, token: str) -> bool:
  """Tell the host where this Möbius relays, with a fresh secret, under one
  accepted invitation's token. Returns whether the secret is now recorded.

  The secret is recorded here only once the host has accepted it, so a failed
  attempt leaves the secret the host already holds working; and only while
  that invitation is still the current one for the project, so a late answer
  for an earlier membership cannot replace a newer one's grant."""
  secret = secrets.token_urlsafe(32)
  try:
    response = await federation_request(
      "POST", f"https://{host}/api/projects/{remote_project_id}/agent-relay",
      json={"url": public_url(), "secret": secret},
      headers={"Authorization": f"Bearer {token}"}, timeout_seconds=15.0,
    )
  except (FederationTransportError, ValueError, httpx.HTTPError, HTTPException) as exc:
    # The invitation is accepted either way; the host can be told again later.
    log.info("agent relay registration with %s failed: %s", host, type(exc).__name__)
    return False
  if response.status_code != 200:
    return False
  return await settled.run_settled(_record_secret, invite_id, secret)


def _record_secret(invite_id: str, secret: str) -> bool:
  """Keep the secret a host accepted, in a worker thread: a commit on the
  event loop would stall every other request while it waits."""
  with SessionLocal() as db:
    invite = db.get(models.ReceivedProjectInvite, invite_id)
    # An answer for an earlier membership, or one removed since, keeps nothing.
    if invite is None or invite.id != _current_invite_id(db, invite.from_host, str(invite.remote_project_id)):
      return False
    set_grant_secret(db, invite, secret)
    db.commit()
    return True


def _unregistered() -> list[tuple[str, str, str, str]]:
  """Current memberships in remote projects whose host has not confirmed a
  relay under that invitation yet, as (invitation, host, project id, access
  token). A grant an earlier invitation registered does not count."""
  with SessionLocal() as db:
    registered = {grant.invite_id for grant in db.query(models.AgentRelayGrant).all()}
    current: dict[tuple[str, str], models.ReceivedProjectInvite] = {}
    for row in _accepted_newest_first(db).all():
      current.setdefault((row.from_host, str(row.remote_project_id)), row)
    due = []
    for (host, project_id), row in current.items():
      token = _unseal(row.access_token_sealed)
      if row.id not in registered and token:
        due.append((row.id, host, project_id, token))
    return due


async def register_missing() -> None:
  """Register with every host that has not confirmed this Möbius's relay,
  such as one that could not be reached when the invitation was accepted."""
  for invite_id, host, project_id, token in await asyncio.to_thread(_unregistered):
    await register_with_host(invite_id, host, project_id, token)


# --- the host's side: whose subscription carries a guest's run --------------

NOT_CONNECTED = (
  "Your agent in this project runs on your own AI subscription, through your "
  "own Möbius, and your Möbius hasn't connected it to this project yet. It "
  "keeps trying on its own; check that your Möbius is online and up to date."
)


class RelayNotConnected(Exception):
  """A guest who must pay with their own subscription has no relay here."""


def pays_own_way(chat_id: str) -> bool:
  """Whether this chat's runs are carried by its author's own subscription:
  the chat of a guest who joined by @handle. This Möbius's own sign-in then
  plays no part in them; the guest's Möbius checks its own login."""
  with SessionLocal() as db:
    return project_guest_chats.pays_own_way(db, chat_id)


def sign_in_error(provider, data_dir: str, chat_id: str) -> str | None:
  """Why this Möbius cannot run ``provider`` for this chat, or None. A chat
  that pays its own way is never held to this Möbius's sign-in: its author's
  Möbius checks its own login when the run reaches it."""
  if pays_own_way(chat_id):
    return None
  return provider.check_auth(data_dir)


def guest_relay(member: models.ProjectMember) -> tuple[str, str] | None:
  """Where a guest's runs send their model requests: their own Möbius's
  relay address and secret.

  None for a guest who joined by link, whom the host's subscription carries.
  A guest who joined by @handle always pays with their own subscription, so
  without a registered relay their agent does not run (``RelayNotConnected``)
  rather than falling back to the host's."""
  if not member.handle:
    return None
  secret = _unseal(member.relay_secret_sealed) if member.relay_url else None
  if not secret:
    raise RelayNotConnected(NOT_CONNECTED)
  return member.relay_url.rstrip("/"), secret
