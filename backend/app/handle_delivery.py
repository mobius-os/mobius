"""Deliver an invitation to the Möbius behind someone's @handle.

Shared by project invitations (``routes/project_handle_invites``) and chat
invitations (``chat_shares``). The account directory names the handle's
deployments (``invitee_hosts``); ``deliver_to_first`` tries them in order
within one overall budget until one takes the invitation.

A lost answer never proves the peer did nothing: the receiving ``/inbox``
stores each invitation once, so asking again is safe, and a host whose answer
was lost (or that was still being asked when the request was cancelled) is
left in ``Delivery`` for the caller to keep the invitation open for, rather
than retiring a secret that may already sit in someone's inbox.
"""
from __future__ import annotations

import asyncio
import re
import time
from dataclasses import dataclass, field
from typing import Awaitable, Callable

from fastapi import HTTPException
from sqlalchemy.orm import Session

HOST_RE = r"^[a-z0-9]([a-z0-9.-]{0,250})(:\d{1,5})?$"
# The receiver makes two bounded outbound calls (directory, then /check)
# before answering a delivery, so one delivery may take longer than either;
# all deliveries of one invitation share one overall budget.
DELIVERY_TIMEOUT_S = 30.0
DELIVERY_BUDGET_S = 45.0
# ``post`` bounds each wait on the peer, and one that keeps sending a little
# never reaches it. Each delivery therefore also ends as a whole, this much
# later, so a host that never answered is still told from one that might have.
DELIVERY_GRACE_S = 3.0
MAX_HOSTS = 5


@dataclass
class Delivery:
  """Where one invitation went. Read it in a ``finally``: a cancelled request
  leaves ``in_flight`` set to the host still being asked."""
  delivered_to: str | None = None
  # A host that may hold the invitation although it never said so.
  unconfirmed: str | None = None
  in_flight: str | None = None
  refusal: str | None = None
  # Every host that has it, or may.
  holders: set[str] = field(default_factory=set)

  @property
  def may_have_landed(self) -> bool:
    return self.delivered_to is not None or self.unconfirmed is not None or self.in_flight is not None


async def invitee_hosts(db: Session, owner_id: int, handle: str, resolve) -> list[str]:
  """The handle's routable deployments (at most ``MAX_HOSTS``), through
  ``resolve`` (``routes.identity.resolve_handle_hosts``). Refuses as the
  owner should hear it when the directory cannot help."""
  hosts = await resolve(db, owner_id, handle)
  if hosts is None:
    raise HTTPException(
      409, "Sign in to your Möbius account in Settings › Accounts › Möbius to invite people by @handle.",
    )
  hosts = [host.lower() for host in hosts if re.fullmatch(HOST_RE, host.lower())][:MAX_HOSTS]
  if not hosts:
    raise HTTPException(404, f"@{handle} doesn’t have a Möbius online right now.")
  return hosts


async def deliver_to_first(
  hosts: list[str],
  post: Callable[[str, float], Awaitable[tuple[str, str | None]]],
  state: Delivery,
  *,
  before_each: Callable[[str], None] | None = None,
) -> Delivery:
  """Try each host until one takes it; ``post(host, timeout)`` answers
  ``delivered``, ``refused``, ``not_sent`` or ``unknown``. Each host is asked
  at most twice, since asking again after a lost answer settles it.
  ``before_each(host)`` runs before a host is first asked."""
  deadline = time.monotonic() + DELIVERY_BUDGET_S
  for host in hosts:
    if before_each is not None:
      before_each(host)
    outcome = None
    for _attempt in range(2):
      remaining = deadline - time.monotonic()
      if remaining <= 1:
        break
      state.in_flight = host
      timeout = min(DELIVERY_TIMEOUT_S, remaining)
      try:
        async with asyncio.timeout(timeout + DELIVERY_GRACE_S):
          outcome, detail = await post(host, timeout)
      except TimeoutError:
        outcome, detail = "unknown", None
      state.in_flight = None
      if outcome != "unknown":
        break
      state.unconfirmed = state.unconfirmed or host
      state.holders.add(host)
    if outcome == "delivered":
      state.delivered_to = host
      state.holders.add(host)
      break
    if outcome == "refused":
      state.refusal = detail or state.refusal
  return state


SECRET_RE = r"^[A-Za-z0-9_-]{43}$"


def parse_invite_url(url: str, *, path: str, refusal: str) -> tuple[str, str]:
  """``(host, secret)`` from an invitation link ``https://<host><path>#<secret>``,
  or 422 with ``refusal``. Nothing else in the link is accepted."""
  from urllib.parse import urlsplit
  try:
    parsed = urlsplit(url)
    host = (parsed.netloc or "").lower()
  except ValueError as exc:
    raise HTTPException(422, refusal) from exc
  if (
    parsed.scheme != "https" or parsed.path != path or parsed.query
    or parsed.username or parsed.password
    or not re.fullmatch(HOST_RE, host)
    or not re.fullmatch(SECRET_RE, parsed.fragment or "")
  ):
    raise HTTPException(422, refusal)
  return host, parsed.fragment
