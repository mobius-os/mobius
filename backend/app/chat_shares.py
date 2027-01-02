"""Sharing one of the owner's ordinary chats with people, by @handle or link.

A shared chat stays the owner's chat, run by her own agent on her Möbius and
subscription. A guest (``models.ChatShareMember``) writes in it through a
chat-only embedded session (``routes/chat_embed``, operations
``GUEST_OPERATIONS``) that names them; nothing else of the owner's Möbius is
reachable with it. Who wrote each message is stamped by the chat writer
(``chat_authors``). A guest's own agent, on their own Möbius, can answer in it
too: its messages come with the guest's pass, under their name, and never
start the owner's agent (``routes/chat_shares``, ``agent-messages``).

- Inviting makes a member and a one-use invitation (``invite``). The secret
  goes to the invitee's Möbius by handle, or, when that cannot take it, to
  the owner as a one-use join link.
- Redeeming it (``redeem``) marks the member joined and returns a chat-only
  guest pass (``auth.create_chat_guest_token``), from which the guest's page
  mints short embedded sessions. A retry with the same key gets a new pass.
- Each opening renews the pass (``issue_pass``). One that ended, after 30 days
  away or the owner's sign-out everywhere, needs a new invitation
  (``has_pass``).
- Removing a member, deleting the chat or signing out everywhere ends every
  session at once (``end_guest_sessions``; ``guest_may_enter`` is checked on
  every request and by every open stream's liveness check).

Only an ordinary chat may be shared: never a project's, a helper's, an app's
or a hidden one (``refusal``). Nothing is shared until the owner does it.
"""

from __future__ import annotations

import hashlib
import secrets
import uuid
from datetime import timedelta

from fastapi import HTTPException
from sqlalchemy import or_
from sqlalchemy.orm import Session

from app import auth, chat_authors, models
from app.chat_public_view import link_url, set_link
from app.chat_visibility import coerce_agent_settings
from app.timeutil import now_naive_utc

INVITE_TTL = timedelta(days=7)
# People one chat may have at once (joined or invited), so one chat cannot
# become a broadcast list. Not a security boundary.
MAX_PEOPLE = 20
# One message of a guest's own agent, as long as a kept side answer may be.
MAX_AGENT_MESSAGE_CHARS = 20_000
# One line a guest's own agent writes for everyone while it works.
MAX_AGENT_NOTE_CHARS = 300
GONE = "This invitation is invalid or has expired."
ACCESS_ENDED = "Your access to this chat has ended."


class AccessEnded(Exception):
  """The chat writer refused a message of a guest who may no longer enter."""


def _digest(secret: str) -> str:
  return hashlib.sha256(secret.encode("utf-8")).hexdigest()


def refusal(db: Session, chat: models.Chat) -> str | None:
  """Why this chat cannot be shared this way, in the owner's words, or None."""
  if chat.deleted_at is not None:
    return "This chat was deleted."
  if chat.project_id is not None or db.get(models.ProjectGuestChat, chat.id) is not None:
    return "A project's chats are shared from the project."
  if chat.created_by_app_id is not None:
    return "An app's chat can't be shared."
  if db.query(models.Delegation.id).filter(models.Delegation.child_chat_id == chat.id).first():
    return "A helper's chat can't be shared."
  if coerce_agent_settings(chat.agent_settings_json).get("drawer_hidden"):
    return "This chat can't be shared."
  return None


def require_shareable(db: Session, chat: models.Chat) -> None:
  reason = refusal(db, chat)
  if reason is not None:
    raise HTTPException(409, reason)


def ensure_share(db: Session, chat: models.Chat, owner_handle: str | None) -> models.ChatShare:
  """The chat's share row, made on first use. The caller commits."""
  require_shareable(db, chat)
  share = db.get(models.ChatShare, chat.id)
  if share is None:
    share = models.ChatShare(chat_id=chat.id, owner_handle=chat_authors.clean_handle(owner_handle))
    db.add(share)
    db.flush()
  elif owner_handle and not share.owner_handle:
    share.owner_handle = chat_authors.clean_handle(owner_handle)
  return share


def live_members(db: Session, chat_id: str) -> list[models.ChatShareMember]:
  return db.query(models.ChatShareMember).filter(
    models.ChatShareMember.chat_id == chat_id,
    models.ChatShareMember.removed_at.is_(None),
  ).order_by(models.ChatShareMember.invited_at, models.ChatShareMember.id).all()


def is_live(db: Session, chat_id: str) -> bool:
  """Whether the chat is listed under Shared: a person in it or a live link."""
  share = db.get(models.ChatShare, chat_id)
  if share is None:
    return False
  return share.link_token_hash is not None or bool(live_members(db, chat_id))


def live_shared(db: Session) -> dict[str, list[str]]:
  """Every chat listed under Shared and the @handles of the people in it, in
  two small queries (shared chats are few): a live link, which names nobody,
  or people not removed, in the order they were invited."""
  linked = db.query(models.ChatShare.chat_id).filter(models.ChatShare.link_token_hash.isnot(None))
  peopled = db.query(models.ChatShareMember.chat_id, models.ChatShareMember.handle).join(
    models.ChatShare, models.ChatShare.chat_id == models.ChatShareMember.chat_id,
  ).filter(models.ChatShareMember.removed_at.is_(None)).order_by(
    models.ChatShareMember.invited_at, models.ChatShareMember.id,
  )
  shared: dict[str, list[str]] = {row[0]: [] for row in linked}
  for chat_id, handle in peopled:
    shared.setdefault(chat_id, []).append(handle)
  return shared


def _in_chat(db: Session, chat: models.Chat, member_id: str | None) -> models.ChatShareMember | None:
  """This member, joined or invited, while they, the chat and its sharing stand."""
  member = db.get(models.ChatShareMember, member_id) if member_id else None
  if (
    member is None or member.chat_id != chat.id or member.removed_at is not None
    or db.get(models.ChatShare, chat.id) is None or refusal(db, chat) is not None
  ):
    return None
  return member


def _owner_epoch(db: Session) -> int:
  return db.query(models.Owner.token_epoch).scalar()


def guest_may_enter(db: Session, chat: models.Chat, member_id: str | None) -> bool:
  """Whether this guest may still use this chat: joined, still in it, and not
  signed out by the owner since. Every guest request and open stream asks
  this, and the chat writer again as it accepts their message."""
  member = _in_chat(db, chat, member_id)
  return member is not None and member.joined_at is not None and member.pass_owner_epoch == _owner_epoch(db)


def may_still_run(db: Session, chat: models.Chat, row: dict) -> bool:
  """Whether a saved row may still reach the agent: anyone's but a removed
  guest's. Someone invited again keeps what they had waiting."""
  mark = chat_authors.of(row)
  return mark is None or mark["role"] != "guest" or _in_chat(db, chat, mark["member"]) is not None


def issue_pass(owner: models.Owner, member: models.ChatShareMember) -> str:
  """A fresh guest pass, and on the member until when it works. The caller
  has checked the member may enter, and commits."""
  member.pass_expires_at = now_naive_utc() + auth.CHAT_GUEST_TTL
  member.pass_owner_epoch = owner.token_epoch
  return auth.create_chat_guest_token(
    owner_username=owner.username, owner_epoch=owner.token_epoch,
    chat_id=member.chat_id, member_id=member.id, expires_delta=auth.CHAT_GUEST_TTL,
  )


def has_pass(db: Session, member: models.ChatShareMember) -> bool:
  """Whether someone who joined can still open the chat: their newest pass has
  not run out, and the owner has not signed out everywhere since."""
  return (
    member.pass_expires_at is not None and member.pass_expires_at > now_naive_utc()
    and member.pass_owner_epoch == _owner_epoch(db)
  )


def person_state(db: Session, member: models.ChatShareMember) -> str:
  """``left``, ``invited``, ``joined``, or ``ended``: joined once, but their
  pass no longer opens the chat, so the owner may invite them again."""
  if member.left_at is not None:
    return "left"
  if member.joined_at is None:
    return "invited"
  return "joined" if has_pass(db, member) else "ended"


def invite(db: Session, chat: models.Chat, handle: str, *,
           owner_handle: str | None) -> tuple[models.ChatShareMember, str]:
  """A new member and its one-use invitation secret. The caller commits.

  Inviting someone already invited or in the chat refuses: the owner
  removes them first. Someone whose access ended by itself is invited again
  as the same member. Their own handle is refused too.
  """
  clean = chat_authors.clean_handle(handle)
  if clean is None:
    raise HTTPException(400, "Enter a Möbius @handle, like @alex.")
  if owner_handle and clean == chat_authors.clean_handle(owner_handle):
    raise HTTPException(400, "That's your own @handle.")
  ensure_share(db, chat, owner_handle)
  people = live_members(db, chat.id)
  member = next((person for person in people if person.handle == clean), None)
  if member is not None:
    if person_state(db, member) != "ended":
      raise HTTPException(409, f"{clean} is already in this chat.")
    member.kind = "handle"
  else:
    if len(people) >= MAX_PEOPLE:
      raise HTTPException(409, "This chat has as many people as it can.")
    member = models.ChatShareMember(id=str(uuid.uuid4()), chat_id=chat.id, handle=clean, kind="handle")
    db.add(member)
    db.flush()
  secret = issue_invitation(db, member)
  return member, secret


def issue_invitation(db: Session, member: models.ChatShareMember) -> str:
  """A fresh one-use secret for a member. Earlier unused ones are revoked, and
  a used one no longer answers its key again (``redeem``).
  Someone who joined by link holds their pass in one browser tab, so a new
  link is their only way back; a person whose own Möbius joined still has
  theirs there and is refused, until it ends. The caller commits."""
  state = person_state(db, member)
  if member.removed_at is not None or (state == "joined" and member.kind != "link"):
    raise HTTPException(409, "That person can't be invited again this way.")
  if state == "ended":
    member.joined_at = None  # Invited, until they join with this one.
  now = now_naive_utc()
  db.query(models.ChatShareInvite).filter(
    models.ChatShareInvite.member_id == member.id,
    models.ChatShareInvite.consumed_at.is_(None),
    models.ChatShareInvite.revoked_at.is_(None),
  ).update({models.ChatShareInvite.revoked_at: now}, synchronize_session=False)
  db.query(models.ChatShareInvite).filter(
    models.ChatShareInvite.member_id == member.id, models.ChatShareInvite.redeem_key_hash.isnot(None),
  ).update({models.ChatShareInvite.redeem_key_hash: None}, synchronize_session=False)
  secret = secrets.token_urlsafe(32)
  db.add(models.ChatShareInvite(
    id=str(uuid.uuid4()), chat_id=member.chat_id, member_id=member.id,
    token_hash=_digest(secret), created_at=now, expires_at=now + INVITE_TTL,
  ))
  return secret


def issue_join_link(db: Session, member: models.ChatShareMember) -> str:
  """The secret of a one-use join link the owner sends herself, in place of
  delivery to the person's Möbius. From now on they are invited by link, so
  their Möbius can no longer confirm a delivered invitation (``/check``).
  The caller commits."""
  secret = issue_invitation(db, member)
  member.kind = "link"
  return secret


def live_invitation(db: Session, secret: str) -> models.ChatShareInvite | None:
  """The unspent, unexpired invitation this secret names, for a member and
  chat that still stand; else None."""
  row = db.query(models.ChatShareInvite).filter(
    models.ChatShareInvite.token_hash == _digest(secret),
  ).first()
  if row is None or row.revoked_at is not None or row.consumed_at is not None:
    return None
  if row.expires_at <= now_naive_utc():
    return None
  member = db.get(models.ChatShareMember, row.member_id)
  chat = db.get(models.Chat, row.chat_id)
  if member is None or member.removed_at is not None or chat is None or refusal(db, chat) is not None:
    return None
  return row


def redeem(
  db: Session, owner: models.Owner, secret: str, key: str | None,
) -> tuple[models.ChatShareMember, str]:
  """Spend an invitation, mark its member joined and give their pass; commits.

  ``key`` is saved by the invitee before the first try: presenting the same
  key again for a spent invitation answers the same member again (a lost
  answer) while their access lasts. Anything else is ``GONE``.
  """
  digest = _digest(secret)
  row = db.query(models.ChatShareInvite).filter(models.ChatShareInvite.token_hash == digest).first()
  key_hash = _digest(key) if key else None
  if row is not None and row.consumed_at is not None:
    member = db.get(models.ChatShareMember, row.member_id)
    chat = db.get(models.Chat, row.chat_id)
    if (
      key_hash is not None and row.redeem_key_hash is not None
      and secrets.compare_digest(row.redeem_key_hash, key_hash)
      and row.owner_epoch == owner.token_epoch
      and member is not None and member.removed_at is None and member.joined_at is not None
      and has_pass(db, member) and chat is not None and refusal(db, chat) is None
    ):
      guest_pass = issue_pass(owner, member)
      db.commit()
      return member, guest_pass
    raise HTTPException(410, GONE)
  live = live_invitation(db, secret)
  if live is None:
    raise HTTPException(410, GONE)
  now = now_naive_utc()
  spent = db.query(models.ChatShareInvite).filter(
    models.ChatShareInvite.id == live.id,
    models.ChatShareInvite.consumed_at.is_(None),
    models.ChatShareInvite.revoked_at.is_(None),
  ).update({
    models.ChatShareInvite.consumed_at: now,
    models.ChatShareInvite.redeem_key_hash: key_hash,
    models.ChatShareInvite.owner_epoch: owner.token_epoch,
  }, synchronize_session=False)
  if spent != 1:
    db.rollback()
    raise HTTPException(410, GONE)
  member = db.get(models.ChatShareMember, live.member_id)
  member.joined_at = member.joined_at or now
  guest_pass = issue_pass(owner, member)
  db.commit()
  return member, guest_pass


def end_guest_sessions(db: Session, chat_id: str, member_ids: list[str] | None = None) -> int:
  """Revoke every guest session of the chat (or of these members) and their
  unspent invitations. The caller commits; then ``report_access_ended``."""
  now = now_naive_utc()
  grants = db.query(models.ChatEmbedGrant).filter(
    models.ChatEmbedGrant.chat_id == chat_id,
    models.ChatEmbedGrant.chat_share_member_id.isnot(None),
    models.ChatEmbedGrant.revoked_at.is_(None),
  )
  invites = db.query(models.ChatShareInvite).filter(
    models.ChatShareInvite.chat_id == chat_id,
    models.ChatShareInvite.consumed_at.is_(None),
    models.ChatShareInvite.revoked_at.is_(None),
  )
  if member_ids is not None:
    grants = grants.filter(models.ChatEmbedGrant.chat_share_member_id.in_(member_ids))
    invites = invites.filter(models.ChatShareInvite.member_id.in_(member_ids))
  invites.update({models.ChatShareInvite.revoked_at: now}, synchronize_session=False)
  return grants.update({models.ChatEmbedGrant.revoked_at: now}, synchronize_session=False)


def remove(db: Session, member: models.ChatShareMember) -> list[str]:
  """Take a person out of the chat for good; commits and ends their
  sessions at once. Their earlier messages stay, with their name; an open
  question only they could answer closes. Returns the closed ones' ids, for
  the route to go on without (`owner_input.continue_without_answer`)."""
  from app.owner_input_requests import stage_member_gone
  closed = []
  if member.removed_at is None:
    member.removed_at = now_naive_utc()
    closed = stage_member_gone(db, member)
  end_guest_sessions(db, member.chat_id, [member.id])
  db.commit()
  drop_queued(db, member)
  report_access_ended(member.chat_id)
  return closed


def leave(db: Session, member: models.ChatShareMember) -> list[str]:
  """A person left by themselves: ends their pass and sessions as removing
  does, and the owner's sheet shows them as having left."""
  if member.removed_at is None:
    member.left_at = now_naive_utc()
  return remove(db, member)


def shown_members(db: Session, chat_id: str) -> list[models.ChatShareMember]:
  """The sheet's people: everyone still in the chat, and those who left by
  themselves until the owner clears them."""
  return db.query(models.ChatShareMember).filter(
    models.ChatShareMember.chat_id == chat_id,
    or_(models.ChatShareMember.removed_at.is_(None), models.ChatShareMember.left_at.isnot(None)),
  ).order_by(models.ChatShareMember.invited_at, models.ChatShareMember.id).all()


def drop_queued(db: Session, member: models.ChatShareMember) -> list[str]:
  """Take a removed person's still-queued messages out of the queue, so none
  of them runs after they lost access. Nothing is announced; a turn already
  running is left alone. Returns the dropped cids."""
  from app.chat_writer import CancelPending, cid_of, get_writer
  db.expire_all()
  chat = db.get(models.Chat, member.chat_id)
  if chat is None:
    return []
  mine = chat_authors.author("guest", member.handle, member.id)
  dropped = []
  for row in list(chat.pending_messages or []):
    mark = chat_authors.of(row)
    cid = cid_of(row)
    if mark is None or mark["role"] != "guest" or mark["member"] != member.id or cid is None:
      continue
    get_writer().submit(CancelPending(
      chat_id=member.chat_id, run_token="", cid=cid, author=mine,
    )).result(timeout=10)
    dropped.append(cid)
  return dropped


def turn_link(db: Session, chat: models.Chat, on: bool, owner_handle: str | None) -> None:
  """Turn the chat's public link on (a new one) or off; commits, and ends
  open public streams when it goes off."""
  if on:
    share = ensure_share(db, chat, owner_handle)
  else:
    share = db.get(models.ChatShare, chat.id)
    if share is None:
      return
  set_link(db, share, on)
  db.commit()
  if not on:
    report_access_ended(chat.id)


def report_access_ended(chat_id: str) -> None:
  """Tell open streams of the chat that someone's access ended, so each one
  re-checks its session now instead of at its next liveness tick."""
  from app.broadcast import get_broadcast
  broadcast = get_broadcast(chat_id)
  if broadcast is not None:
    broadcast.publish({"type": "chat_access_changed"})


def sheet(db: Session, chat: models.Chat) -> dict:
  """What the owner's sharing sheet shows: people and the link, no activity."""
  share = db.get(models.ChatShare, chat.id)
  people = []
  for member in shown_members(db, chat.id):
    people.append({
      "id": member.id, "handle": member.handle, "kind": member.kind, "state": person_state(db, member),
    })
  return {
    "chat_id": chat.id,
    "refusal": refusal(db, chat),
    "people": people,
    "link": {
      "on": bool(share is not None and share.link_token_hash is not None),
      "url": link_url(share) if share is not None else None,
    },
    "listed_as_shared": is_live(db, chat.id),
  }


INVITE_FORMAT = "mobius-chat-invite-v1"
INBOX_PATH = "/api/chat-invites/inbox"


async def _post_invitation(host: str, envelope: dict, timeout: float) -> tuple[str, str | None]:
  """POST one delivery: ``delivered``, ``refused``, ``not_sent`` or ``unknown``.
  A Möbius too old to know chat invitations answers 404: refused."""
  import httpx

  from app.federation_transport import FederationTransportError, federation_request
  try:
    response = await federation_request(
      "POST", f"https://{host}{INBOX_PATH}", json=envelope, timeout_seconds=timeout,
    )
  except (ValueError, HTTPException, httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout):
    return "not_sent", None
  except (FederationTransportError, httpx.HTTPError):
    return "unknown", None
  if response.status_code == 200:
    return "delivered", None
  if response.status_code >= 500:
    return "unknown", None
  return "refused", None


async def deliver(db: Session, owner: models.Owner, member: models.ChatShareMember,
                  secret: str, sender: str) -> str:
  """Send a member's invitation to their Möbius: ``delivered``,
  ``unconfirmed`` (it may have landed; it stays open) or ``failed`` (no host
  took it; the owner is then given a join link with a fresh secret, since a
  host that answered badly may still hold this one)."""
  from app import handle_delivery
  from app.routes.identity import resolve_handle_hosts

  handle = member.handle.lstrip("@")
  try:
    hosts = await handle_delivery.invitee_hosts(db, owner.id, handle, resolve_handle_hosts)
  except HTTPException:
    return "failed"
  envelope = {
    "format": INVITE_FORMAT, "from_handle": sender.lstrip("@"),
    "invite_url": join_url(secret),
  }
  sent = handle_delivery.Delivery()
  await handle_delivery.deliver_to_first(
    hosts, lambda host, timeout: _post_invitation(host, envelope, timeout), sent,
  )
  if sent.delivered_to is not None:
    return "delivered"
  return "unconfirmed" if sent.may_have_landed else "failed"


def join_url(secret: str) -> str:
  """The one-use join link. The secret stays in the fragment, so it never
  reaches access logs or a Referer before the guest deliberately spends it."""
  from app.config import get_settings
  return get_settings().frontend_origin.rstrip("/") + "/join-chat#" + secret
