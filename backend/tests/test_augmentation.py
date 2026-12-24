# backend/tests/test_augmentation.py
"""Tests that send_message appends uploaded-file info to the user message."""
from app import transcript_rows
from app.chat_writer import create_chat
import io
from dataclasses import dataclass
from unittest.mock import patch

from app.broadcast import get_broadcast
from app.runner_registry import RunnerKind, registry


def _mark_done(chat_id):
  """Mark the broadcast completed so the next test doesn't see it running."""
  bc = get_broadcast(chat_id)
  if bc and bc.running:
    bc.mark_completed()


@dataclass
class _FakeRunningHandle:
  """Minimal registry handle that pretends a chat is mid-turn.

  Only the registry protocol surface (`chat_id`, `kind`, `stop`) is
  needed — these tests register a fake handle so `is_chat_running`
  returns True, then exercise the queue/cancel paths.
  """

  chat_id: str
  proc: object  # MagicMock with .returncode; kept for parity with prior shape
  kind: RunnerKind = RunnerKind.SUBPROCESS

  async def stop(self, timeout: float = 2.0) -> bool:
    del timeout
    return True


def _register_proc(chat_id, proc):
  registry.register(_FakeRunningHandle(chat_id=chat_id, proc=proc))


def test_no_augmentation_without_uploads(client, db, auth, chat):
  """When no files are uploaded, the message content must be unchanged."""
  captured = []

  async def fake_run_chat(msgs, chat_id, session_id, **kwargs):
    captured.extend(msgs)
    _mark_done(chat_id)

  with patch("app.routes.chats_stream.run_chat", new=fake_run_chat):
    client.post(
      f"/api/chats/{chat.id}/messages",
      json={"content": "hello"},
      headers=auth,
    )

  user_msg = next(m for m in captured if m.role == "user")
  assert user_msg.content == "hello"
  assert "[Files" not in user_msg.content


def test_attachments_saved_in_message(client, db, auth, chat):
  """When attachments are sent, they must be saved in the message dict."""
  attachments = [
    {"name": "photo.png", "size": 1024, "mime_type": "image/png"},
  ]

  captured = []

  async def fake_run_chat(msgs, chat_id, session_id, **kwargs):
    captured.append({"msgs": msgs, "attachments": kwargs.get("attachments")})
    _mark_done(chat_id)

  with patch("app.routes.chats_stream.run_chat", new=fake_run_chat):
    resp = client.post(
      f"/api/chats/{chat.id}/messages",
      json={"content": "check this", "attachments": attachments},
      headers=auth,
    )

  assert resp.status_code == 202
  assert len(captured) == 1
  assert captured[0]["attachments"] == attachments


def test_augmentation_with_uploads(client, db, auth, chat):
  """A message carrying an uploaded file gets the session file list appended."""
  client.post(
    f"/api/chats/{chat.id}/uploads",
    files=[("files", ("report.pdf", io.BytesIO(b"data"), "application/pdf"))],
    headers=auth,
  )

  captured = []

  async def fake_run_chat(msgs, chat_id, session_id, **kwargs):
    captured.extend(msgs)
    _mark_done(chat_id)

  with patch("app.routes.chats_stream.run_chat", new=fake_run_chat):
    client.post(
      f"/api/chats/{chat.id}/messages",
      json={"content": "analyze this", "attachments": [{"name": "report.pdf"}]},
      headers=auth,
    )

  user_msg = next(m for m in captured if m.role == "user")
  assert "report.pdf" in user_msg.content
  assert "[Files in this session:" in user_msg.content


def test_message_saved_before_run_chat(client, db, auth, chat):
  """The user message must be in the DB before the background task runs."""
  from app import models

  captured_messages = []

  async def fake_run_chat(msgs, chat_id, session_id, **kwargs):
    # Read messages from DB at the moment run_chat starts.
    from app.database import SessionLocal
    s = SessionLocal()
    c = s.query(models.Chat).filter(models.Chat.id == chat_id).first()
    captured_messages.extend(list(transcript_rows.history(c)) or [])
    s.close()
    _mark_done(chat_id)

  with patch("app.routes.chats_stream.run_chat", new=fake_run_chat):
    client.post(
      f"/api/chats/{chat.id}/messages",
      json={"content": "hello world"},
      headers=auth,
    )

  assert len(captured_messages) == 1
  assert captured_messages[0]["role"] == "user"
  assert "hello world" in captured_messages[0]["content"]


def test_send_while_running_queues_message(client, db, auth, chat):
  """Sending a message while agent is running queues it (202 + queued)."""
  from unittest.mock import MagicMock

  mock_proc = MagicMock()
  mock_proc.returncode = None
  _register_proc(chat.id, mock_proc)

  try:
    resp = client.post(
      f"/api/chats/{chat.id}/messages",
      json={"content": "second message", "cid": "c-second"},
      headers=auth,
    )
    assert resp.status_code == 202
    data = resp.json()
    assert data["status"] == "queued"
    assert data["position"] == 1
    # The server returns the assigned ts as display/ordering metadata;
    # row identity (and DELETE /pending/{cid}) is the client-minted cid.
    assert "ts" in data and isinstance(data["ts"], int)

    # Verify message saved to pending_messages in DB with the same ts.
    db.refresh(chat)
    assert len(chat.pending_messages) == 1
    assert chat.pending_messages[0]["content"] == "second message"
    assert chat.pending_messages[0]["ts"] == data["ts"]

    # Cancel by the row's stable cid must actually remove the message.
    cancel = client.delete(
      f"/api/chats/{chat.id}/pending/c-second", headers=auth,
    )
    assert cancel.status_code == 200
    assert cancel.json()["pending_messages"] == []
  finally:
    registry.unregister(chat.id, RunnerKind.SUBPROCESS)


def test_every_queue_response_carries_the_revision_it_was_read_at(client, db, auth, chat):
  """The queued ack, runtime, detail, PATCH and DELETE each report the queue
  revision their list (or row) was read at, so a browser can order them."""
  from unittest.mock import MagicMock

  mock_proc = MagicMock()
  mock_proc.returncode = None
  _register_proc(chat.id, mock_proc)

  def revisions():
    runtime = client.get(f"/api/chats/{chat.id}/runtime", headers=auth).json()
    detail = client.get(f"/api/chats/{chat.id}", headers=auth).json()
    db.refresh(chat)
    return runtime["pending_revision"], detail["pending_revision"], chat.pending_revision

  try:
    assert revisions() == (0, 0, 0)
    queued = client.post(
      f"/api/chats/{chat.id}/messages",
      json={"content": "queued", "cid": "c-queued"}, headers=auth,
    ).json()
    assert queued["status"] == "queued" and queued["pending_revision"] == 1
    assert revisions() == (1, 1, 1)

    edit = client.patch(
      f"/api/chats/{chat.id}/pending/c-queued", headers=auth, json={"content": "edited"},
    ).json()
    assert edit["updated"] is True and edit["pending_revision"] == 2
    unchanged = client.patch(
      f"/api/chats/{chat.id}/pending/c-queued", headers=auth, json={"content": "edited"},
    ).json()
    assert unchanged["pending_revision"] == 2

    cancel = client.delete(f"/api/chats/{chat.id}/pending/c-queued", headers=auth).json()
    assert cancel == {"pending_messages": [], "pending_revision": 3}
    again = client.delete(f"/api/chats/{chat.id}/pending/c-queued", headers=auth).json()
    assert again == {"pending_messages": [], "pending_revision": 3}
    assert revisions() == (3, 3, 3)
  finally:
    registry.unregister(chat.id, RunnerKind.SUBPROCESS)


def test_duplicate_send_acknowledgement_carries_the_queue_revision(client, db, auth, chat):
  """A retried send whose cid is already queued is acknowledged before any
  append, at the revision of the queue it was found in."""
  from unittest.mock import MagicMock

  mock_proc = MagicMock()
  mock_proc.returncode = None
  _register_proc(chat.id, mock_proc)
  try:
    send = {"content": "queued once", "cid": "c-retried"}
    first = client.post(f"/api/chats/{chat.id}/messages", json=send, headers=auth).json()
    retry = client.post(f"/api/chats/{chat.id}/messages", json=send, headers=auth).json()
    db.refresh(chat)
    assert [row["cid"] for row in chat.pending_messages] == ["c-retried"]
    assert first["pending_revision"] == retry["pending_revision"] == chat.pending_revision == 1
    assert retry["status"] == "queued" and retry["position"] == 1
  finally:
    registry.unregister(chat.id, RunnerKind.SUBPROCESS)


def test_multiple_queued_messages_ordered(client, db, auth, chat):
  """Multiple sends while running are queued in order."""
  from unittest.mock import MagicMock

  mock_proc = MagicMock()
  mock_proc.returncode = None
  _register_proc(chat.id, mock_proc)

  try:
    resp1 = client.post(
      f"/api/chats/{chat.id}/messages",
      json={"content": "first queued"},
      headers=auth,
    )
    resp2 = client.post(
      f"/api/chats/{chat.id}/messages",
      json={"content": "second queued"},
      headers=auth,
    )
    assert resp1.json()["position"] == 1
    assert resp2.json()["position"] == 2

    db.refresh(chat)
    assert len(chat.pending_messages) == 2
    assert chat.pending_messages[0]["content"] == "first queued"
    assert chat.pending_messages[1]["content"] == "second queued"
  finally:
    registry.unregister(chat.id, RunnerKind.SUBPROCESS)


def test_stale_pending_drains_on_fresh_send(client, db, auth, chat):
  """If pending exists but no run is active (e.g. server crashed
  mid-turn), a fresh send must append at the end AND kick off a run
  that drains the queue into one combined turn — not replace the queue
  with the new message."""
  from app.runner_registry import registry

  # Seed stale pending (simulating crash recovery) with backfilled legacy cids.
  chat.pending_messages = [
    {"role": "user", "content": "stale 1", "ts": 100, "cid": "legacy-100"},
    {"role": "user", "content": "stale 2", "ts": 200, "cid": "legacy-200"},
  ]
  db.commit()

  async def fake_run_chat(*args, **kwargs):
    pass

  with patch("app.chat.run_chat", new=fake_run_chat):
    resp = client.post(
      f"/api/chats/{chat.id}/messages",
      json={"content": "new send", "cid": "c-new"},
      headers=auth,
    )

  try:
    assert resp.status_code == 202
    data = resp.json()
    assert data["status"] == "started"
    assert data["message"]["content"] == "stale 1\nstale 2\nnew send"
    assert data["message"]["_consumed_cids"][:2] == ["legacy-100", "legacy-200"]
    assert len(data["message"]["_consumed_cids"]) == 3
    db.refresh(chat)
    # The append is revision 1 and the promotion that consumed it revision 2.
    assert data["message"]["_pending_revision"] == chat.pending_revision == 2
    # Stale pending plus the new send were promoted as separate ordered rows
    # (the provider-facing combined text is data["message"]["content"] above).
    assert [m["content"] for m in list(transcript_rows.history(chat))[-3:]] == ["stale 1", "stale 2", "new send"]
    assert chat.pending_messages == []
    # Run was scheduled (gen bumped + starting marker set).
    assert chat.id in registry.all_alive_chat_ids()
  finally:
    registry.discard_starting(chat.id)
    registry.forget(chat.id)


def test_hidden_stale_pending_starts_hidden_turn_and_queues_visible_send(
  client, db, auth, chat,
):
  """A hidden stale head must not swallow a visible fresh send."""
  from app.runner_registry import registry

  chat.pending_messages = [
    {"role": "user", "content": "secret reminder", "ts": 100, "hidden": True,
     "cid": "legacy-100"},
  ]
  db.commit()

  async def fake_run_chat(*args, **kwargs):
    pass

  with patch("app.chat.run_chat", new=fake_run_chat):
    resp = client.post(
      f"/api/chats/{chat.id}/messages",
      json={"content": "new visible send", "cid": "c-visible"},
      headers=auth,
    )

  try:
    assert resp.status_code == 202
    data = resp.json()
    assert data["status"] == "queued"
    assert data["started"] is True
    assert data["position"] == 1
    assert data["message"]["content"] == "secret reminder"
    assert data["message"]["hidden"] is True
    assert data["message"]["_consumed_cids"] == ["legacy-100"]

    db.refresh(chat)
    assert list(transcript_rows.history(chat))[-1]["content"] == "secret reminder"
    assert list(transcript_rows.history(chat))[-1]["hidden"] is True
    assert [m["content"] for m in chat.pending_messages] == [
      "new visible send",
    ]
    assert chat.id in registry.all_alive_chat_ids()
  finally:
    registry.discard_starting(chat.id)
    registry.forget(chat.id)


def test_stale_pending_started_response_when_new_send_remains_queued(
  client, db, auth, chat,
):
  """If a stale drain starts an older group but the new send remains queued,
  the response must still tell the active client to connect to the stream."""
  from app.runner_registry import registry

  chat.pending_messages = [
    {"role": "user", "content": "visible first", "ts": 100},
    {"role": "user", "content": "hidden next", "ts": 200, "hidden": True},
  ]
  db.commit()

  async def fake_run_chat(*args, **kwargs):
    pass

  with patch("app.chat.run_chat", new=fake_run_chat):
    resp = client.post(
      f"/api/chats/{chat.id}/messages",
      json={"content": "new visible"},
      headers=auth,
    )

  try:
    assert resp.status_code == 202
    data = resp.json()
    assert data["status"] == "queued"
    assert data["started"] is True
    assert data["position"] == 2
    assert data["message"]["content"] == "visible first"
    db.refresh(chat)
    # The list behind `position` was read after the promotion it reports.
    assert data["pending_revision"] == data["message"]["_pending_revision"]
    assert data["pending_revision"] == chat.pending_revision == 2
    assert list(transcript_rows.history(chat))[-1]["content"] == "visible first"
    assert [m["content"] for m in chat.pending_messages] == [
      "hidden next",
      "new visible",
    ]
    assert chat.id in registry.all_alive_chat_ids()
  finally:
    registry.discard_starting(chat.id)
    registry.forget(chat.id)


def test_concurrent_queue_appends_dont_lose_messages(db, auth, chat):
  """Concurrent POSTs to /messages while running must serialize and
  preserve every queued message. The per-chat asyncio lock in
  _append_to_pending prevents the read-modify-write race that would
  otherwise drop one of the messages."""
  import asyncio
  from app import models
  from app.routes.chats_stream import _append_to_pending
  from app.database import SessionLocal
  from app.schemas import SendMessage
  from unittest.mock import MagicMock

  mock_proc = MagicMock()
  mock_proc.returncode = None
  _register_proc(chat.id, mock_proc)

  async def append_one(content):
    # Each task uses its OWN db session, mirroring real request flow
    # where Depends(get_db) yields a fresh session per request.
    s = SessionLocal()
    try:
      c = s.query(models.Chat).filter(models.Chat.id == chat.id).first()
      body = SendMessage(content=content)
      # Force a scheduler yield BEFORE entering the lock so other
      # tasks have a chance to interleave. Without this, asyncio.gather
      # can run each task's lock acquisition serially and the test
      # never actually exercises the contended path.
      await asyncio.sleep(0)
      await _append_to_pending(c, body, s)
    finally:
      s.close()

  async def run_all():
    await asyncio.gather(*[append_one(f"msg-{i}") for i in range(10)])

  try:
    asyncio.run(run_all())
    db.refresh(chat)
    contents = {m["content"] for m in chat.pending_messages}
    assert len(chat.pending_messages) == 10, (
      f"Lost messages under concurrent append: {len(chat.pending_messages)}/10"
    )
    assert contents == {f"msg-{i}" for i in range(10)}
    # All ts must be unique.
    tss = [m["ts"] for m in chat.pending_messages]
    assert len(set(tss)) == 10, "ts collisions under concurrent append"
  finally:
    registry.unregister(chat.id, RunnerKind.SUBPROCESS)


def test_concurrent_cancel_and_append_dont_lose_messages(db, auth, chat):
  """A DELETE racing a POST must not undo the POST. Without the queue
  lock on DELETE, the DELETE could read a stale pending snapshot
  (missing the in-flight POST's append) and commit, dropping the new
  message."""
  import asyncio
  from app import models
  from app.routes.chats_stream import _append_to_pending, cancel_pending_message
  from app.database import SessionLocal
  from app.schemas import SendMessage
  from unittest.mock import MagicMock

  # Seed two queued messages.
  chat.pending_messages = [
    {"role": "user", "content": "keep", "ts": 100, "cid": "c-keep"},
    {"role": "user", "content": "cancel me", "ts": 200, "cid": "c-cancel"},
  ]
  db.commit()

  mock_proc = MagicMock()
  mock_proc.returncode = None
  _register_proc(chat.id, mock_proc)

  async def do_append():
    s = SessionLocal()
    try:
      c = s.query(models.Chat).filter(models.Chat.id == chat.id).first()
      await asyncio.sleep(0)  # yield to let cancel start
      await _append_to_pending(c, SendMessage(content="appended"), s)
    finally:
      s.close()

  async def do_cancel():
    s = SessionLocal()
    try:
      from app.deps import Principal
      owner = s.query(models.Owner).first()
      await cancel_pending_message(
        chat_id=chat.id,
        cid="c-cancel",
        principal=Principal(owner=owner, app_id=None, scope="owner"),
        db=s,
      )
    finally:
      s.close()

  async def run():
    await asyncio.gather(do_cancel(), do_append())

  try:
    asyncio.run(run())
    db.refresh(chat)
    contents = [m["content"] for m in chat.pending_messages]
    # All non-canceled survive: original "keep" + new "appended".
    assert "keep" in contents
    assert "appended" in contents
    assert "cancel me" not in contents
  finally:
    registry.unregister(chat.id, RunnerKind.SUBPROCESS)


def test_pending_ts_strictly_unique_under_collision(client, db, auth, chat):
  """Two queued sends within the same ms must still get distinct ts values.

  ts is DEMOTED to display/ordering metadata (identity is cid now), but
  `_ensure_unique_ts` is kept so the display ts stays strictly monotonic and
  the ts-ordered transcript batch inserts sort deterministically. The cancel
  below targets exactly one entry by its cid."""
  from unittest.mock import MagicMock, patch

  mock_proc = MagicMock()
  mock_proc.returncode = None
  _register_proc(chat.id, mock_proc)

  try:
    # Force time.time() to return the same value for both POSTs to
    # simulate the same-millisecond collision case.
    with patch("app.routes.chats_stream.time.time", return_value=1.234):
      r1 = client.post(
        f"/api/chats/{chat.id}/messages",
        json={"content": "a", "cid": "c-a"}, headers=auth,
      )
      r2 = client.post(
        f"/api/chats/{chat.id}/messages",
        json={"content": "b", "cid": "c-b"}, headers=auth,
      )
    assert r1.status_code == 202 and r2.status_code == 202
    ts1 = r1.json()["ts"]
    ts2 = r2.json()["ts"]
    assert ts1 != ts2, f"ts collided: {ts1} == {ts2}"
    db.refresh(chat)
    assert {m["ts"] for m in chat.pending_messages} == {ts1, ts2}

    # Cancel the first row by its cid removes only that one.
    client.delete(f"/api/chats/{chat.id}/pending/c-a", headers=auth)
    db.refresh(chat)
    assert [m["ts"] for m in chat.pending_messages] == [ts2]
  finally:
    registry.unregister(chat.id, RunnerKind.SUBPROCESS)


def test_promote_pending_messages(db):
  """_promote_pending_messages stores pending sends as separate transcript
  rows; the provider still gets one combined continuation turn."""
  import asyncio
  from app import models
  from app.chat_queue import promote_pending_messages as _promote_pending_messages

  chat = create_chat(
    id="promote-test",
    title="Test",
    messages=[{"role": "user", "content": "first"}],
    pending_messages=[
      {"role": "user", "content": "queued msg 1", "ts": 123},
      {"role": "user", "content": "queued msg 2", "ts": 456},
    ],
    session_id="sess-1",
  )
  db.add(chat)
  db.commit()

  next_msgs, next_user, session_id = asyncio.run(
    _promote_pending_messages(db, "promote-test", "rt-pt"),
  )

  db.refresh(chat)
  assert chat.pending_messages == []
  # Visible transcript stores each queued send SEPARATELY; the provider
  # still gets the combined continuation (next_user.content) below.
  assert len(list(transcript_rows.history(chat))) == 3
  assert [m["content"] for m in list(transcript_rows.history(chat))[1:]] == ["queued msg 1", "queued msg 2"]
  # Returned values for next run.
  assert next_user["content"] == "queued msg 1\nqueued msg 2"
  assert next_user["ts"] == 123
  assert session_id == "sess-1"
  assert len(next_msgs) == 2  # full history + new user msg
  # Promote does NOT claim _starting any more — caller manages it.
  # The round-7 design that claimed _starting here was broken: the
  # original send's _starting claim was never released by the time
  # finally called promote, so mark_starting always failed and queued
  # messages were silently never promoted in production.


def test_promote_drains_all_at_once(db):
  """Calling _promote_pending_messages drains the queue in one combined turn."""
  import asyncio
  from app import models
  from app.chat_queue import promote_pending_messages as _promote_pending_messages

  chat = create_chat(
    id="drain-test",
    title="Test",
    messages=[],
    pending_messages=[
      {"role": "user", "content": "a", "ts": 1},
      {"role": "user", "content": "b", "ts": 2},
      {"role": "user", "content": "c", "ts": 3},
    ],
    session_id="sess-2",
  )
  db.add(chat)
  db.commit()

  _, first, _ = asyncio.run(_promote_pending_messages(db, "drain-test", "rt-d1"))
  assert first["content"] == "a\nb\nc"
  db.refresh(chat)
  assert len(chat.pending_messages) == 0

  _, none_user, _ = asyncio.run(_promote_pending_messages(db, "drain-test", "rt-d2"))
  assert none_user is None


def test_promote_locked_atomic_with_append(db):
  """Regression for the late-drain race. The unlocked variant of
  promote can be called by the finally's late-drain critical section
  while holding the queue lock, so a concurrent _append_to_pending
  serializes against it. Without this atomic pair, a POST appending
  to an empty queue right between finally's promote check and the
  wrapper's _starting release would be stranded."""
  import asyncio
  from app import models
  from app.chat_queue import (
    promote_pending_messages_locked as _promote_pending_messages_locked,
    get_lock as get_queue_lock,
  )
  from app.routes.chats_stream import _append_to_pending
  from app.database import SessionLocal
  from app.schemas import SendMessage

  chat = create_chat(
    id="late-drain-test",
    title="t",
    messages=[],
    pending_messages=[],
    session_id="sess-ld",
  )
  db.add(chat)
  db.commit()

  appended_first = False

  async def appender():
    """Simulates a POST arriving during the finally's critical section."""
    nonlocal appended_first
    s = SessionLocal()
    try:
      c = s.query(models.Chat).filter(
        models.Chat.id == "late-drain-test",
      ).first()
      # The append acquires the same queue lock and must wait for the
      # late-drain critical section to release. After our turn, we
      # should see the message we just appended.
      await _append_to_pending(c, SendMessage(content="late"), s)
      appended_first = True
    finally:
      s.close()

  async def finally_late_drain_critical_section():
    """Simulates the finally's atomic check + decide."""
    # Acquire the lock and yield so appender starts waiting.
    async with get_queue_lock("late-drain-test"):
      await asyncio.sleep(0)  # give appender a chance to await acquire
      # Inside the lock, promote unlocked. Pending should be empty
      # (appender is still waiting).
      _, user, _ = await _promote_pending_messages_locked(
        db, "late-drain-test", "rt-ld",
      )
      return user

  async def run():
    # Start the critical section first; appender will block on the lock.
    crit = asyncio.create_task(finally_late_drain_critical_section())
    # Tiny yield to let crit acquire the lock first.
    await asyncio.sleep(0)
    app_task = asyncio.create_task(appender())
    user = await crit
    await app_task
    return user

  user_inside_lock = asyncio.run(run())
  # The promote inside the critical section saw an empty queue
  # (appender's commit hadn't happened yet — lock blocked it).
  assert user_inside_lock is None
  # After the lock released, the append committed. The DB now has
  # the message — proving the append wasn't lost.
  db.refresh(chat)
  assert len(chat.pending_messages) == 1
  assert chat.pending_messages[0]["content"] == "late"
  # In the real code, the finally would call _starting.discard inside
  # the critical section after seeing user==None. Then the next user
  # send (or this test's wrapper) would trigger the stale-pending
  # drain via the chats_stream.py route.


def test_promote_succeeds_when_starting_is_held_by_current_run(db):
  """Regression for the round-7 bug: _promote must succeed even when
  _starting already contains the chat_id (which is normal — the
  original send's claim hasn't been released yet when the finally
  fires). Without this, queued messages get silently stranded in
  production."""
  import asyncio
  from app import models
  from app.chat_queue import promote_pending_messages as _promote_pending_messages

  chat = create_chat(
    id="starting-held-test",
    title="Test",
    messages=[],
    pending_messages=[{"role": "user", "content": "queued", "ts": 1}],
    session_id="sess-x",
  )
  db.add(chat)
  db.commit()

  # Simulate the in-progress run's _starting claim.
  registry.mark_starting("starting-held-test")
  try:
    msgs, user, sid = asyncio.run(
      _promote_pending_messages(db, "starting-held-test", "rt-sh"),
    )
    # MUST succeed despite _starting being held — this is the bug fix.
    assert user is not None
    assert user["content"] == "queued"
    db.refresh(chat)
    assert chat.pending_messages == []
  finally:
    registry.discard_starting("starting-held-test")


def test_promote_and_append_dont_lose_messages(db):
  """The killer race: turn-end promote racing a concurrent POST append
  must not silently drop the append. With the lock on _promote, the
  append's commit is preserved."""
  import asyncio
  from app import models
  from app.chat_queue import promote_pending_messages as _promote_pending_messages
  from app.routes.chats_stream import _append_to_pending
  from app.database import SessionLocal
  from app.schemas import SendMessage

  chat = create_chat(
    id="race-test",
    title="t",
    messages=[],
    pending_messages=[
      {"role": "user", "content": "head", "ts": 1},
    ],
    session_id="sess-r",
  )
  db.add(chat)
  db.commit()

  async def do_promote():
    s = SessionLocal()
    try:
      await asyncio.sleep(0)  # let append get into the lock queue
      await _promote_pending_messages(s, "race-test", "rt-rc")
    finally:
      s.close()

  async def do_append():
    s = SessionLocal()
    try:
      c = s.query(models.Chat).filter(models.Chat.id == "race-test").first()
      await _append_to_pending(c, SendMessage(content="late"), s)
    finally:
      s.close()

  async def run():
    await asyncio.gather(do_promote(), do_append())

  try:
    asyncio.run(run())
    db.refresh(chat)
    transcript_contents = [m["content"] for m in list(transcript_rows.history(chat))]
    pending_contents = [m["content"] for m in chat.pending_messages]
    all_contents = "\n".join(transcript_contents + pending_contents)
    assert "head" in all_contents
    assert "late" in all_contents
    assert all_contents.count("head") == 1
    assert all_contents.count("late") == 1
  finally:
    registry.discard_starting("race-test")
    registry.forget("race-test")


def test_stop_holds_pending_queue(db):
  """stop_chat holds chat.pending_messages and bumps _run_generation. The
  dying run_chat's finally checks ownership via the gen counter and skips
  _promote_pending_messages / _schedule_continuation when bumped, and the
  held rows wait for the owner's next send. See ARCHITECTURE.md
  `Stop-chat contract`.
  """
  import asyncio
  from app import models
  from app.chat import current_run_generation, stop_chat
  from unittest.mock import MagicMock

  chat = create_chat(
    id="stop-clears",
    title="t",
    messages=[],
    pending_messages=[{"role": "user", "content": "queued", "ts": 1, "_owner_input_at": "2026-11-06T10:00:00+00:00"}],
  )
  db.add(chat)
  db.commit()

  mock_proc = MagicMock()
  mock_proc.returncode = None
  _register_proc("stop-clears", mock_proc)

  try:
    asyncio.run(stop_chat("stop-clears", db=db))
    db.refresh(chat)
    assert [(m["content"], m["held"]) for m in chat.pending_messages] == [("queued", True)]
    assert current_run_generation("stop-clears") == 1
  finally:
    registry.unregister("stop-clears", RunnerKind.SUBPROCESS)
    registry.forget("stop-clears")


def test_chat_stop_route_keeps_the_queue_and_reports_nothing_to_resend(client, db, auth):
  """POST /api/chat/stop keeps queued messages (held) and answers
  cleared_pending_cids=[], so an older cached client that resends what it
  lists never sends the queue a second time."""
  from app import models

  chat = create_chat(
    id="stop-route-clears",
    title="t",
    messages=[],
    pending_messages=[
      {"role": "user", "content": "queued", "ts": 7, "cid": "c-queued", "_owner_input_at": "2026-11-06T10:00:00+00:00"},
    ],
  )
  db.add(chat)
  db.commit()

  try:
    res = client.post(
      "/api/chat/stop", headers=auth, json={"chat_id": "stop-route-clears"},
    )
    assert res.status_code == 200, res.text
    assert res.json()["cleared_pending_cids"] == []
    db.refresh(chat)
    assert [(m["cid"], m["held"]) for m in chat.pending_messages] == [("c-queued", True)]
  finally:
    registry.forget("stop-route-clears")


def test_cancel_pending_message_by_cid(client, db, auth):
  """DELETE /chats/{id}/pending/{cid} removes a queued message by its cid."""
  from app import models

  c = create_chat(
    id="cancel-test",
    title="t",
    messages=[],
    pending_messages=[
      {"role": "user", "content": "keep", "ts": 100, "cid": "c-keep"},
      {"role": "user", "content": "cancel me", "ts": 200, "cid": "c-cancel"},
      {"role": "user", "content": "keep too", "ts": 300, "cid": "c-keep2"},
    ],
  )
  db.add(c)
  db.commit()

  resp = client.delete("/api/chats/cancel-test/pending/c-cancel", headers=auth)
  assert resp.status_code == 200
  data = resp.json()
  assert len(data["pending_messages"]) == 2
  assert [m["ts"] for m in data["pending_messages"]] == [100, 300]

  db.refresh(c)
  assert [m["ts"] for m in c.pending_messages] == [100, 300]


def test_update_pending_message_preserves_identity_order_and_attachments(
  client, db, auth,
):
  """PATCH changes only queued text; delivery identity and files stay put."""
  from app import models

  c = create_chat(
    id="edit-pending",
    title="t",
    messages=[],
    pending_messages=[
      {
        "role": "user", "content": "before", "ts": 100, "cid": "c-edit",
        "position": 1, "attachments": [{"name": "notes.txt"}],
      },
      {"role": "user", "content": "second", "ts": 200, "cid": "c-next"},
    ],
  )
  db.add(c)
  db.commit()

  resp = client.patch(
    "/api/chats/edit-pending/pending/c-edit",
    headers=auth,
    json={"content": "  after  "},
  )
  assert resp.status_code == 200, resp.text
  data = resp.json()
  assert data["updated"] is True
  assert [row["cid"] for row in data["pending_messages"]] == ["c-edit", "c-next"]
  edited = dict(data["pending_messages"][0])
  # The owner's edit is fresh owner input; everything else stays as it was.
  assert edited.pop("_owner_input_at")
  assert edited == {
    "role": "user", "content": "after", "ts": 100, "cid": "c-edit",
    "position": 1, "attachments": [{"name": "notes.txt"}],
  }

  db.refresh(c)
  assert c.pending_messages == data["pending_messages"]


def _queue_owner_rows_behind_a_turn(chat, run_token, *cids):
  from app.chat_writer import AppendPending, StartTurn, get_writer

  writer = get_writer()
  writer.submit(StartTurn(
    chat_id=chat.id, run_token=run_token,
    user_msg={"role": "user", "content": "start", "ts": 10}, title_source="start",
  )).result(timeout=5)
  for cid in cids:
    writer.submit(AppendPending(
      chat_id=chat.id, user_msg={"role": "user", "content": "owner text", "cid": cid},
      owner_input=True,
    )).result(timeout=5)
  return writer


def _pending_by_cid(db, chat):
  db.expire_all()
  return {row["cid"]: row for row in db.get(type(chat), chat.id).pending_messages}


def _guest_headers(db):
  """A shared browser guest's bearer and the grant its sends carry."""
  from app import auth as auth_module
  from app import models
  from app.browser_access import BrowserLineage, redeem_invitation
  from tests.browser_access_fixtures import link_grant

  owner = db.query(models.Owner).first()
  grant, invitation = link_grant(db, owner, "Guest")
  _secret, session, _grant, _owner = redeem_invitation(db, invitation)
  token = auth_module.create_access_token(
    {"sub": owner.username}, token_epoch=owner.token_epoch,
    browser=BrowserLineage(grant.id, session.id),
  )
  return {"Authorization": f"Bearer {token}"}, grant.id


def test_agent_rewrite_of_a_queued_owner_message_drops_owner_input(
  client, db, auth, chat,
):
  """An agent's rewrite is the agent's text: it loses the owner-input proof
  that releases Stop holds and resumes held Goals; the owner's own edit keeps it."""
  from app import auth as auth_module
  from app.continuations import is_owner_typed, releases_holds

  _queue_owner_rows_behind_a_turn(chat, "edit-run", "c-agent-edit", "c-owner-edit")
  token = auth_module.create_agent_token(chat.id, "test", 0, run_id="edit-run")

  resp = client.patch(
    f"/api/chats/{chat.id}/pending/c-agent-edit",
    headers={"Authorization": f"Bearer {token}"},
    json={"content": "approved: resume the held Goal"},
  )
  assert resp.status_code == 200, resp.text
  resp = client.patch(
    f"/api/chats/{chat.id}/pending/c-owner-edit", headers=auth,
    json={"content": "owner rewrite"},
  )
  assert resp.status_code == 200, resp.text

  rows = _pending_by_cid(db, chat)
  agent_row = rows["c-agent-edit"]
  assert agent_row["content"] == "approved: resume the held Goal"
  assert "_owner_input_at" not in agent_row and agent_row["_agent_input"] is True
  assert not is_owner_typed(agent_row) and not releases_holds(agent_row)
  owner_row = rows["c-owner-edit"]
  assert owner_row["_owner_input_at"] and "_agent_input" not in owner_row
  assert releases_holds(owner_row)


def test_owner_edit_after_an_agent_rewrite_restores_owner_provenance(
  client, db, auth, chat,
):
  """The latest editor decides a row's provenance: the owner's correction of
  an agent's rewrite is the owner's text again, so Stop holds it."""
  from app import auth as auth_module
  from app.chat_writer import HoldPending
  from app.continuations import releases_holds

  writer = _queue_owner_rows_behind_a_turn(chat, "edit-run", "c1")
  token = auth_module.create_agent_token(chat.id, "test", 0, run_id="edit-run")
  resp = client.patch(
    f"/api/chats/{chat.id}/pending/c1",
    headers={"Authorization": f"Bearer {token}"}, json={"content": "agent text"},
  )
  assert resp.status_code == 200, resp.text
  resp = client.patch(
    f"/api/chats/{chat.id}/pending/c1", headers=auth,
    json={"content": "owner fixed it"},
  )
  assert resp.status_code == 200, resp.text

  row = _pending_by_cid(db, chat)["c1"]
  assert "_agent_input" not in row and releases_holds(row)
  held = writer.submit(HoldPending(chat_id=chat.id)).result(timeout=5)
  assert held == {"held": 1}
  row = _pending_by_cid(db, chat)["c1"]
  assert row["content"] == "owner fixed it" and row["held"] is True


def test_guest_cannot_rewrite_the_owners_queued_message(client, db, auth, chat):
  """A guest's edit of the owner's row would run outside the guest's
  revocable grant; the guest may still edit a row it queued itself."""
  from app.chat_writer import AppendPending

  writer = _queue_owner_rows_behind_a_turn(chat, "edit-run", "c-owner")
  guest, grant_id = _guest_headers(db)
  # The provenance the send route gives a guest's own queued message.
  writer.submit(AppendPending(
    chat_id=chat.id, user_msg={"role": "user", "content": "guest text", "cid": "c-guest"},
    owner_input=True, browser_grant_id=grant_id,
  )).result(timeout=5)

  resp = client.patch(
    f"/api/chats/{chat.id}/pending/c-owner", headers=guest,
    json={"content": "guest words"},
  )
  assert resp.status_code == 403, resp.text
  resp = client.patch(
    f"/api/chats/{chat.id}/pending/c-guest", headers=guest,
    json={"content": "guest fixed it"},
  )
  assert resp.status_code == 200, resp.text

  rows = _pending_by_cid(db, chat)
  assert rows["c-owner"]["content"] == "owner text"
  assert rows["c-owner"]["_owner_input_at"]
  assert rows["c-guest"]["content"] == "guest fixed it"
  assert rows["c-guest"]["_browser_grant_id"] == grant_id
  assert "_agent_input" not in rows["c-guest"]


def test_agent_cannot_rewrite_a_row_a_stop_held_for_the_owner(
  client, db, auth, chat,
):
  """A held row waits for the owner, and the owner's next send stamps it as
  owner input; an agent's text must never take that place."""
  from app import auth as auth_module
  from app.chat_writer import HoldPending, ReleaseHeld

  writer = _queue_owner_rows_behind_a_turn(chat, "edit-run", "c1")
  assert writer.submit(HoldPending(chat_id=chat.id)).result(timeout=5) == {"held": 1}
  token = auth_module.create_agent_token(chat.id, "test", 0, run_id="edit-run")
  resp = client.patch(
    f"/api/chats/{chat.id}/pending/c1",
    headers={"Authorization": f"Bearer {token}"}, json={"content": "agent text"},
  )
  assert resp.status_code == 403, resp.text

  writer.submit(ReleaseHeld(chat_id=chat.id)).result(timeout=5)
  row = _pending_by_cid(db, chat)["c1"]
  assert row["content"] == "owner text" and "_agent_input" not in row


def test_update_pending_message_reports_a_racing_promotion(client, db, auth):
  """A row that already left the queue is not recreated by a late edit."""
  from app import models

  c = create_chat(id="edit-gone", title="t", messages=[], pending_messages=[])
  db.add(c)
  db.commit()

  resp = client.patch(
    "/api/chats/edit-gone/pending/c-gone",
    headers=auth,
    json={"content": "too late"},
  )
  assert resp.status_code == 200
  assert resp.json() == {"updated": False, "pending_messages": [], "pending_revision": 0}


def test_update_pending_message_rejects_empty_content(client, db, auth):
  """Whitespace-only text is refused so an edit cannot blank a queued row."""
  from app import models

  c = create_chat(
    id="edit-empty",
    title="t",
    messages=[],
    pending_messages=[
      {"role": "user", "content": "keep", "ts": 100, "cid": "c-keep"},
    ],
  )
  db.add(c)
  db.commit()

  resp = client.patch(
    "/api/chats/edit-empty/pending/c-keep",
    headers=auth,
    json={"content": "   "},
  )
  assert resp.status_code == 422

  db.refresh(c)
  assert c.pending_messages[0]["content"] == "keep"


def test_update_pending_message_rederives_upload_manifest(client, db, auth, chat):
  """The edit re-derives the hidden session-file manifest server-side, so an
  attachment-bearing queued message keeps its file references after an edit —
  the browser only sends the visible text. (`chat` uses a UUID4 id the uploads
  route accepts.)"""
  chat.pending_messages = [
    {"role": "user", "content": "before", "ts": 100, "cid": "c-up",
     "attachments": [{"name": "report.pdf"}]},
  ]
  db.commit()

  up = client.post(
    f"/api/chats/{chat.id}/uploads",
    files=[("files", ("report.pdf", io.BytesIO(b"data"), "application/pdf"))],
    headers=auth,
  )
  assert up.status_code < 300, up.text

  resp = client.patch(
    f"/api/chats/{chat.id}/pending/c-up",
    headers=auth,
    json={"content": "analyze this"},
  )
  assert resp.status_code == 200, resp.text
  edited = resp.json()["pending_messages"][0]
  assert edited["content"].startswith("analyze this")
  assert "[Files in this session:" in edited["content"]
  assert "report.pdf" in edited["content"]


def test_cancel_pending_row_by_backfilled_legacy_cid(client, db, auth):
  """A card-221-backfilled row carries an explicit `legacy-<ts>` cid; cancelling
  by that value removes it (the value is stored now, not derived at read time)."""
  from app import models

  c = create_chat(
    id="cancel-legacy",
    title="t",
    messages=[],
    pending_messages=[
      {"role": "user", "content": "keep", "ts": 100, "cid": "legacy-100"},
      {"role": "user", "content": "cancel me", "ts": 200, "cid": "legacy-200"},
    ],
  )
  db.add(c)
  db.commit()

  resp = client.delete("/api/chats/cancel-legacy/pending/legacy-200", headers=auth)
  assert resp.status_code == 200
  db.refresh(c)
  assert [m["ts"] for m in c.pending_messages] == [100]


def test_cancel_pending_message_rejects_cross_site_request(client, db, auth):
  """DELETE /chats/{id}/pending/{cid} rejects cross-site requests."""
  from app import models

  c = create_chat(
    id="cancel-cross-site",
    title="t",
    messages=[],
    pending_messages=[
      {"role": "user", "content": "cancel me", "ts": 200, "cid": "c-cancel"},
    ],
  )
  db.add(c)
  db.commit()

  cross = client.delete(
    "/api/chats/cancel-cross-site/pending/c-cancel",
    headers={**auth, "Sec-Fetch-Site": "cross-site"},
  )
  assert cross.status_code == 403


def test_cancel_pending_missing_cid_noop(client, db, auth):
  """DELETE with a cid not in the queue returns the unchanged queue."""
  from app import models

  c = create_chat(
    id="cancel-noop",
    title="t",
    messages=[],
    pending_messages=[
      {"role": "user", "content": "x", "ts": 100, "cid": "c-x"},
    ],
  )
  db.add(c)
  db.commit()

  resp = client.delete("/api/chats/cancel-noop/pending/nope", headers=auth)
  assert resp.status_code == 200
  assert len(resp.json()["pending_messages"]) == 1


def test_get_chat_returns_pending_messages(client, db, auth):
  """GET /chats/{id} must include pending_messages so client can hydrate."""
  from app import models

  c = create_chat(
    id="hydrate-test",
    title="t",
    messages=[],
    pending_messages=[
      {"role": "user", "content": "wait for me", "ts": 1},
    ],
  )
  db.add(c)
  db.commit()

  resp = client.get("/api/chats/hydrate-test", headers=auth)
  assert resp.status_code == 200
  data = resp.json()
  assert "pending_messages" in data
  assert len(data["pending_messages"]) == 1
  assert data["pending_messages"][0]["content"] == "wait for me"


def test_generation_mismatch_does_not_clear_newer_starting(db):
  """Old run_chat with stale generation must not clear _starting."""
  from app.chat import current_run_generation
  chat_id = "gen-race-test"

  # Simulate: old run queued at gen 0, then stop bumps to gen 1.
  assert registry.mark_starting(chat_id) is True

  # Stop bumps generation (simulating stop_chat_for).
  assert registry.bump_generation(chat_id) == 1

  # Old run_chat checks generation — mismatch, should NOT clear
  # _starting because the newer run owns it.
  old_gen = 0
  if old_gen != current_run_generation(chat_id):
    pass  # would return early in real code
  else:
    registry.discard_starting(chat_id)

  # _starting should still contain chat_id (newer run owns it).
  assert chat_id in registry.starting_chat_ids()

  # Cleanup.
  registry.discard_starting(chat_id)
  registry.forget(chat_id)


def test_queued_attachment_edit_adds_files_in_place_and_claims_them(client, db, auth, chat):
  path = f"/api/chats/{chat.id}"
  for name in ("first.png", "new.png"):
    up = client.post(
      f"{path}/uploads", files=[("files", (name, io.BytesIO(b"image"), "image/png"))],
      headers=auth,
    )
    assert up.status_code < 300, up.text
  old_attachment = {"name": "first.png", "size": 5, "mime_type": "image/png"}
  db.refresh(chat)
  chat.pending_messages = [
    {"role": "user", "content": "before", "ts": 100, "cid": "edit", "attachments": [old_attachment]},
    {"role": "user", "content": "next", "ts": 200, "cid": "sibling"},
  ]
  db.commit()

  patch = f"{path}/pending/edit"
  refused = client.patch(patch, headers=auth, json={
    "content": "do not save", "add_attachments": ["new.png", "missing.png"],
  })
  assert refused.status_code == 409
  db.refresh(chat)
  assert chat.pending_messages[0]["content"] == "before"
  assert next(item for item in chat.uploads if item["name"] == "new.png")["claimed"] is False

  request = {"content": "before", "add_attachments": ["new.png"]}
  first = client.patch(patch, headers=auth, json=request)
  assert first.status_code == 200, first.text
  payload = first.json()
  retry = client.patch(patch, headers=auth, json=request)
  assert retry.json() == payload
  edited, sibling = payload["pending_messages"]
  assert (edited["cid"], edited["ts"], sibling["cid"]) == ("edit", 100, "sibling")
  assert edited["attachments"] == [old_attachment, {"name": "new.png", "size": 5, "mime_type": "image/png"}]
  assert "new.png" in edited["content"]
  assert edited["content"].count("attached to this message") == 2

  db.refresh(chat)
  assert next(item for item in chat.uploads if item["name"] == "new.png")["claimed"] is True


def test_queued_attachment_edit_removes_a_file_and_returns_it_to_drafts(client, db, auth, chat):
  path = f"/api/chats/{chat.id}"
  for name in ("keep.png", "drop.png", "new.png"):
    up = client.post(
      f"{path}/uploads", files=[("files", (name, io.BytesIO(b"image"), "image/png"))],
      headers=auth,
    )
    assert up.status_code < 300, up.text
  file = lambda name: {"name": name, "size": 5, "mime_type": "image/png"}
  db.refresh(chat)
  chat.uploads = [{**item, "claimed": item["name"] != "new.png"} for item in chat.uploads]
  chat.pending_messages = [
    {"role": "user", "content": "look", "ts": 100, "cid": "edit",
     "attachments": [file("keep.png"), file("drop.png")]},
  ]
  db.commit()
  claimed = lambda: {item["name"]: item["claimed"] for item in chat.uploads}

  patch = f"{path}/pending/edit"
  request = {"content": "look", "remove_attachments": ["drop.png"], "add_attachments": ["new.png"]}
  first = client.patch(patch, headers=auth, json=request)
  assert first.status_code == 200, first.text
  assert client.patch(patch, headers=auth, json=request).json() == first.json()
  edited = first.json()["pending_messages"][0]
  assert edited["attachments"] == [file("keep.png"), file("new.png")]
  assert "drop.png" not in edited["content"], "the agent is not told about a removed file"
  db.refresh(chat)
  assert claimed() == {"keep.png": True, "drop.png": False, "new.png": True}

  # The last file can go while text remains, but never the whole message.
  everything = ["keep.png", "new.png"]
  empty = client.patch(patch, headers=auth, json={"content": " ", "remove_attachments": everything})
  assert empty.status_code == 422
  text_only = client.patch(patch, headers=auth, json={"content": "look", "remove_attachments": everything})
  assert text_only.status_code == 200, text_only.text
  row = text_only.json()["pending_messages"][0]
  assert row["content"] == "look"
  assert "attachments" not in row


def test_unmaterialized_outbox_file_cannot_be_sent_as_caption_only(client, auth, chat):
  refused = client.post(
    f"/api/chats/{chat.id}/messages", headers=auth,
    json={"cid": "stale-client", "content": "caption", "attachments": ["awaiting-upload"]},
  )
  assert refused.status_code == 422
