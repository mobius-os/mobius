"""Live rooms: an in-memory relay between one app's frames.

A room is named by its app, its visibility and a free-form name. Nothing is
stored; the hub only holds the members connected right now. It is a relay,
not a referee: apps decide what their messages mean. The WebSocket that
feeds it is ``routes/live_rooms.py``; the browser API is
``frontend/src/runtime/live.js``.

Trust model
-----------
Every member has a role the server asserts from the bearer its socket
presented, never from anything the client says:

- ``owner``: the owner's own frame of this app (an ``app`` token);
- ``guest``: an anonymous visitor on the app's published page (a
  ``public_app`` token for its current publication).

Rooms are private or public, and the two never share a name: ``"sync"`` and
public ``"sync"`` are different rooms. A private room holds owner members
only, so publishing an app never exposes what its frames say to each other.
A public room is hosted by the owner: only an owner member creates it (and
chooses its size), a guest may join only while an owner member is in it,
and when the last owner member leaves every guest is closed with
``CLOSE_NO_HOST``. Guests therefore cannot create, squat or resize rooms,
and a published app that never opens a public room relays nothing for
strangers. Roster entries and messages carry each sender's role.

Admission
---------
Connections are counted instance-wide, for guests instance-wide, per app
and role, and per bearer (see the ``MAX_*`` limits). Guests have their own
budget, so no number of anonymous visitors can take the owner's
connections, and one app's guests cannot take every app's guest budget.
Rooms need no count of their own: each holds at least one owner member.

Delivery
--------
Delivery is lossy and newest-wins. Each member's outbox is bounded in
bytes; when a slow receiver overflows it, the oldest queued frames are
dropped first. Presence is not queued at all: a member is marked as owing
the roster and is sent the current one before its next queued frame, so a
receiver that falls behind still ends with the latest roster. Apps should
send state that a newer message supersedes.
"""

from __future__ import annotations

import asyncio
import json
import secrets
import time
from collections import Counter, deque
from dataclasses import dataclass, field

OWNER = "owner"
GUEST = "guest"

MAX_MEMBERS_DEFAULT = 8
MAX_MEMBERS_CEILING = 16
MAX_CONNECTIONS = 256
# Below MAX_CONNECTIONS, so guests can never take the owner's connections.
MAX_GUEST_CONNECTIONS = 128
# One app's frames (or one app's guests) take at most this share.
MAX_CONNECTIONS_PER_APP_ROLE = 32
# One bearer: one frame's token, or one visitor's page load.
MAX_CONNECTIONS_PER_BEARER = 8
# A client text frame, counted in UTF-8 bytes.
MAX_MESSAGE_BYTES = 16 * 1024
# A relayed frame: the sender's data re-serialized plus the envelope.
MAX_FRAME_BYTES = MAX_MESSAGE_BYTES + 1024
OUTBOX_BYTES = 256 * 1024
# Each member's sending budget, a token bucket in bytes. Every frame costs at
# least MESSAGE_COST_FLOOR, so a flood of tiny frames is bounded too.
RATE_BYTES_PER_SECOND = 64 * 1024
RATE_BURST_BYTES = 256 * 1024
MESSAGE_COST_FLOOR = 512
MAX_NAME_CHARS = 24
MAX_DIRECT_TARGETS = 16

# Close codes, shared with routes/live_rooms.py and runtime/live.js.
CLOSE_BAD_REQUEST = 4400    # protocol violation; final
CLOSE_UNAUTHORIZED = 4401   # bearer refused, expired or revoked
CLOSE_PRIVATE = 4403        # a guest asked for a private room; final
CLOSE_NO_HOST = 4404        # no owner member hosts this public room; retry
CLOSE_FULL = 4409           # the room is at its size; final
CLOSE_TOO_LARGE = 4413      # a frame over the byte limits; final
CLOSE_BUSY = 4429           # an admission limit; retry later


class LiveRefusal(Exception):
  """The hub refuses an action; ``code`` is the socket's close code."""

  def __init__(self, code: int):
    super().__init__(code)
    self.code = code


@dataclass(frozen=True)
class Grant:
  """What one authorized bearer may be here."""

  app_id: int
  role: str
  bearer: str       # a digest of the bearer, for per-bearer admission
  expires_at: float  # epoch seconds


def encode(frame: dict) -> tuple[str, int]:
  """A wire frame and its size in UTF-8 bytes. Raises ``ValueError`` for
  values JSON cannot carry (NaN, infinities)."""
  text = json.dumps(frame, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
  return text, len(text.encode("utf-8"))


class Member:
  def __init__(self, member_id: str, name: str, grant: Grant, room: "Room"):
    self.id = member_id
    self.name = name
    self.grant = grant
    self.room = room
    self.close_code: int | None = None
    self.dropped = 0
    self._frames: deque[tuple[str, int]] = deque()
    self._queued_bytes = 0
    self._roster_due = False
    self._wake = asyncio.Event()
    self._allowance = float(RATE_BURST_BYTES)
    self._stamp = time.monotonic()

  @property
  def role(self) -> str:
    return self.grant.role

  def public(self) -> dict:
    return {"id": self.id, "name": self.name, "role": self.role}

  def offer(self, frame: str, size: int) -> None:
    """Queue a frame, dropping the oldest queued ones when over budget."""
    self._frames.append((frame, size))
    self._queued_bytes += size
    while self._queued_bytes > OUTBOX_BYTES and len(self._frames) > 1:
      _old, old_size = self._frames.popleft()
      self._queued_bytes -= old_size
      self.dropped += 1
    self._wake.set()

  def owe_roster(self) -> None:
    self._roster_due = True
    self._wake.set()

  def evict(self, code: int) -> None:
    self.close_code = code
    self._wake.set()

  async def next_frame(self) -> str | None:
    """The next frame to send, or None once this member must be closed."""
    while True:
      if self.close_code is not None:
        return None
      if self._roster_due:
        self._roster_due = False
        return encode({"t": "presence", "members": self.room.roster()})[0]
      if self._frames:
        frame, size = self._frames.popleft()
        self._queued_bytes -= size
        return frame
      self._wake.clear()
      await self._wake.wait()

  def allow(self, size: int) -> bool:
    """Spend sending budget for one inbound frame of ``size`` bytes."""
    now = time.monotonic()
    self._allowance = min(
      float(RATE_BURST_BYTES),
      self._allowance + (now - self._stamp) * RATE_BYTES_PER_SECOND,
    )
    self._stamp = now
    cost = max(size, MESSAGE_COST_FLOOR)
    if self._allowance < cost:
      return False
    self._allowance -= cost
    return True


@dataclass
class Room:
  app_id: int
  public: bool
  name: str
  max_members: int
  members: dict[str, Member] = field(default_factory=dict)

  @property
  def key(self) -> tuple[int, bool, str]:
    return (self.app_id, self.public, self.name)

  @property
  def hosted(self) -> bool:
    return any(m.role == OWNER for m in self.members.values())

  def roster(self) -> list[dict]:
    return [m.public() for m in self.members.values()]


def _display_name(name: object) -> str:
  text = name if isinstance(name, str) else ""
  clean = "".join(ch for ch in text if ch.isprintable()).strip()
  return clean[:MAX_NAME_CHARS] or "Player"


def _room_size(requested: object) -> int:
  size = requested if type(requested) is int else MAX_MEMBERS_DEFAULT
  return max(2, min(size, MAX_MEMBERS_CEILING))


class Hub:
  def __init__(self) -> None:
    self.rooms: dict[tuple[int, bool, str], Room] = {}
    self.counts: Counter = Counter()

  def _admission_keys(self, grant: Grant) -> list[tuple]:
    keys = [("all",), ("app", grant.app_id, grant.role), ("bearer", grant.bearer)]
    if grant.role == GUEST:
      keys.append(("guests",))
    return keys

  def _admit(self, grant: Grant) -> None:
    limits = {
      "all": MAX_CONNECTIONS,
      "guests": MAX_GUEST_CONNECTIONS,
      "app": MAX_CONNECTIONS_PER_APP_ROLE,
      "bearer": MAX_CONNECTIONS_PER_BEARER,
    }
    keys = self._admission_keys(grant)
    if any(self.counts[key] >= limits[key[0]] for key in keys):
      raise LiveRefusal(CLOSE_BUSY)
    for key in keys:
      self.counts[key] += 1

  def _release(self, grant: Grant) -> None:
    for key in self._admission_keys(grant):
      self.counts[key] -= 1
      if self.counts[key] <= 0:
        del self.counts[key]

  def join(
    self,
    grant: Grant,
    room_name: str,
    *,
    public: bool,
    name: object = "",
    max_members: object = None,
  ) -> Member:
    """Admit one member, or raise ``LiveRefusal`` without changing anything."""
    if grant.role == GUEST and not public:
      raise LiveRefusal(CLOSE_PRIVATE)
    room = self.rooms.get((grant.app_id, public, room_name))
    if grant.role == GUEST and (room is None or not room.hosted):
      raise LiveRefusal(CLOSE_NO_HOST)
    if room is not None and len(room.members) >= room.max_members:
      raise LiveRefusal(CLOSE_FULL)
    self._admit(grant)
    if room is None:
      room = Room(grant.app_id, public, room_name, _room_size(max_members))
      self.rooms[room.key] = room
    member_id = secrets.token_hex(4)
    while member_id in room.members:
      member_id = secrets.token_hex(4)
    member = Member(member_id, _display_name(name), grant, room)
    room.members[member.id] = member
    member.offer(*encode({
      "t": "welcome", "you": member.public(), "members": room.roster(),
      "max": room.max_members, "public": room.public,
    }))
    for other in room.members.values():
      if other is not member:
        other.owe_roster()
    return member

  def leave(self, member: Member) -> None:
    """Remove a member; a public room losing its last owner closes its guests."""
    room = member.room
    if room.members.pop(member.id, None) is None:
      return
    self._release(member.grant)
    if room.public and not room.hosted:
      for guest in list(room.members.values()):
        room.members.pop(guest.id)
        self._release(guest.grant)
        guest.evict(CLOSE_NO_HOST)
    if not room.members:
      self.rooms.pop(room.key, None)
      return
    for other in room.members.values():
      other.owe_roster()

  def relay(self, member: Member, data: object, to: list[str] | None) -> None:
    """Send ``data`` to everyone else in the room, or only to ``to``.

    Raises ``LiveRefusal`` when the relayed frame would exceed
    ``MAX_FRAME_BYTES`` and ``ValueError`` when ``data`` cannot be JSON.
    """
    frame, size = encode({"t": "msg", "from": member.id, "role": member.role, "data": data})
    if size > MAX_FRAME_BYTES:
      raise LiveRefusal(CLOSE_TOO_LARGE)
    room = member.room
    targets = (
      room.members.values() if to is None
      else (room.members[t] for t in dict.fromkeys(to) if t in room.members)
    )
    for target in targets:
      if target is not member:
        target.offer(frame, size)


hub = Hub()
