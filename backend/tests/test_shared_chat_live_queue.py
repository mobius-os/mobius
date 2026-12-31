"""A shared chat's queue is announced to every open view.

Without it, someone else's waiting message, or an edit
or removal of one, reached the other people's screens only on reload. Each
committed queue change in a chat shared with people now publishes
``chat_wait_changed`` (source ``queue``) on the system broadcast; every view
of the chat (the owner's shell, a guest's embedded chat, relayed or direct)
re-reads the runtime and merges the queue. A chat nobody else is in stays
quiet: its one person's view already shows its own writes.
"""
from __future__ import annotations

import uuid

from app import chat_authors, models
from app.broadcast import get_system_broadcast
from app.chat_writer import AppendPending, CancelPending, get_writer
from tests.test_shared_chat_guests import _directory, guest  # noqa: F401


def _queue_events(events) -> list[str]:
  seen = []
  while not events.empty():
    event = events.get_nowait()
    if event.get("type") == "chat_wait_changed" and event.get("source") == "queue":
      assert event["chat_id"] == event["chatId"]
      seen.append(event["chatId"])
  return seen


def _append(chat_id, author=None) -> str:
  cid = str(uuid.uuid4())
  get_writer().submit(AppendPending(
    chat_id=chat_id, run_token="", author=author, owner_input=author is None,
    user_msg={"role": "user", "content": "while it runs", "ts": 1, "cid": cid},
  )).result(timeout=5)
  return cid


def test_every_queue_change_in_a_shared_chat_is_announced(chat, db, guest):
  member = db.get(models.ChatShareMember, guest["member"])
  alice = chat_authors.author("guest", member.handle, member.id)
  events = get_system_broadcast().subscribe()
  try:
    guest_cid = _append(chat.id, alice)
    _append(chat.id)  # the owner's own queued row reaches the guests too
    assert _queue_events(events) == [chat.id, chat.id]
    get_writer().submit(CancelPending(chat_id=chat.id, cid=guest_cid, author=alice)).result(timeout=5)
    assert _queue_events(events) == [chat.id]
  finally:
    get_system_broadcast().unsubscribe(events)


def test_a_chat_nobody_else_is_in_announces_nothing(chat):
  events = get_system_broadcast().subscribe()
  try:
    _append(chat.id)
    assert _queue_events(events) == []
  finally:
    get_system_broadcast().unsubscribe(events)
