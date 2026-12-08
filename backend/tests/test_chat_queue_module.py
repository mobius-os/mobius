"""Unit tests for the chat_queue module (ticket 033).

Locks in the lock-storage invariants and the drain_and_release
composite primitive so anything that swaps the body around still has
to satisfy the same contract: lock is per-chat, atomic get-or-create,
no await in the get path, and the drain critical section calls the
injected discard_starting + forget_chat exactly once when (and only
when) the queue is empty.

C2: promote_pending_messages_locked / drain_and_release now route the
JSON-blob RMW through the writer actor's PromotePending command (the
actor is the sole runtime mutator), so they are async and take a
`run_token`. The conftest fresh_db fixture starts the actor per test, so
these drive the real actor against the test DB.
"""
from app import transcript_rows
from app.chat_writer import create_chat

import asyncio

import pytest

from app import chat_queue, models


def _record_clear(sink: list):
  """Build an async `finish_run_strict` stub recording its chat_id.

  drain_and_release awaits this strict clear INSIDE the lock for the
  empty-queue case (clear-before-forget) and never for a promoted
  continuation, so the recorded list pins which disposition fired.
  """
  async def _clear(chat_id, run_token="", terminal_status="completed", end_reason=None):
    sink.append(chat_id)

  return _clear


async def _noop_clear(
  _chat_id, _run_token="", _terminal_status="completed", end_reason=None,
):
  """An async clear stub that records nothing (for paths that don't clear)."""
  return None


def test_get_lock_returns_same_instance_per_chat_id():
  async def go():
    a = chat_queue.get_lock("chat-a")
    a_again = chat_queue.get_lock("chat-a")
    b = chat_queue.get_lock("chat-b")
    assert a is a_again
    assert a is not b

  asyncio.run(go())


def test_get_lock_is_sync_no_await_inside():
  """get_lock MUST be sync — calling it does not need an await.
  This is the atomic get-or-create invariant: an await mid-method
  would let two callers receive two different locks for the same
  chat_id, breaking serialization."""
  assert not asyncio.iscoroutinefunction(chat_queue.get_lock)
  lock = chat_queue.get_lock("inline-chat")
  assert isinstance(lock, asyncio.Lock)


def test_reset_for_tests_drops_lock_identity():
  """After reset_for_tests, the next get_lock returns a fresh lock —
  even for the same chat_id. The old caller holding the original
  lock instance is not affected (lock identity doesn't leak)."""
  async def go():
    first = chat_queue.get_lock("reset-test")
    chat_queue.reset_for_tests()
    second = chat_queue.get_lock("reset-test")
    assert first is not second

  asyncio.run(go())


def test_promote_pending_messages_locked_collapses_queue(db):
  chat = create_chat(
    id="cq-head-test",
    title="t",
    messages=[],
    pending_messages=[
      {"role": "user", "content": "first", "ts": 1},
      {"role": "user", "content": "second", "ts": 2},
    ],
    session_id="sess-cq",
  )
  db.add(chat)
  db.commit()

  async def go():
    return await chat_queue.promote_pending_messages_locked(
      db, "cq-head-test", "rt-cq",
    )

  next_msgs, promoted, sid = asyncio.run(go())

  assert promoted is not None
  assert promoted["content"] == "first\nsecond"
  assert promoted["ts"] == 1
  assert sid == "sess-cq"
  assert [m.content for m in next_msgs] == ["first\nsecond"]
  db.refresh(chat)
  assert chat.pending_messages == []


def _drop_commits(monkeypatch, count):
  """Make the writer's next ``count`` commits roll back as a lock would."""
  from app import chat_writer

  real = chat_writer._commit_or_rollback
  dropped = []

  def flaky(session):
    if len(dropped) < count:
      dropped.append(True)
      session.rollback()
      return False
    return real(session)

  monkeypatch.setattr(chat_writer, "_commit_or_rollback", flaky)
  monkeypatch.setattr(chat_queue, "PROMOTE_RETRY_DELAYS_SECS", (0.01, 0.01))
  return dropped


def _seed_queued(db, chat_id):
  db.add(create_chat(
    id=chat_id, title="t", messages=[],
    pending_messages=[{"role": "user", "content": "queued", "ts": 1}],
    session_id="sess-retry",
  ))
  db.commit()


def test_promotion_survives_a_commit_dropped_behind_another_writers_lock(
  db, monkeypatch,
):
  """A database lock held past the busy timeout rolls the promotion back
  completely; it is resubmitted rather than stranding the turn behind a
  "could not be saved" sweep."""
  _seed_queued(db, "cq-retry")
  dropped = _drop_commits(monkeypatch, 2)

  _msgs, promoted, _sid = asyncio.run(
    chat_queue.promote_pending_messages_locked(db, "cq-retry", "rt-retry"),
  )

  assert len(dropped) == 2
  assert promoted is not None and promoted["content"] == "queued"
  db.expire_all()
  chat = db.get(models.Chat, "cq-retry")
  assert chat.pending_messages == []
  assert chat.active_assistant_message_id == "rt-retry"
  assert db.get(models.ChatRun, "rt-retry").status == "running"


def test_promotion_retries_a_lock_hit_while_inserting_rows(db, monkeypatch):
  """The busy timeout can fire on the promoted rows' INSERT, before commit."""
  import sqlite3

  from sqlalchemy.exc import OperationalError

  from app import transcript_rows as rows

  _seed_queued(db, "cq-retry-insert")
  monkeypatch.setattr(chat_queue, "PROMOTE_RETRY_DELAYS_SECS", (0.01, 0.01))
  real = rows.append_many
  locked = []

  def flaky(*args, **kwargs):
    if not locked:
      locked.append(True)
      lock_error = sqlite3.OperationalError("database is locked")
      lock_error.sqlite_errorcode = sqlite3.SQLITE_BUSY
      raise OperationalError(
        "INSERT", {}, lock_error,
      )
    return real(*args, **kwargs)

  monkeypatch.setattr(rows, "append_many", flaky)

  _msgs, promoted, _sid = asyncio.run(
    chat_queue.promote_pending_messages_locked(
      db, "cq-retry-insert", "rt-retry-insert",
    ),
  )

  assert locked == [True]
  assert promoted is not None and promoted["content"] == "queued"
  db.expire_all()
  assert db.get(models.Chat, "cq-retry-insert").pending_messages == []
  assert db.get(models.ChatRun, "rt-retry-insert").status == "running"


def test_promotion_gives_up_after_bounded_retries(db, monkeypatch):
  from app.chat_writer import CommitDropped

  _seed_queued(db, "cq-retry-exhausted")
  dropped = _drop_commits(monkeypatch, 99)

  with pytest.raises(CommitDropped):
    asyncio.run(chat_queue.promote_pending_messages_locked(
      db, "cq-retry-exhausted", "rt-retry-exhausted",
    ))

  assert len(dropped) == 1 + len(chat_queue.PROMOTE_RETRY_DELAYS_SECS)
  db.expire_all()
  assert db.get(models.Chat, "cq-retry-exhausted").pending_messages != []
  assert db.get(models.ChatRun, "rt-retry-exhausted") is None


def test_is_sqlite_lock_error_classifies_from_the_driver_error():
  """Driver codes, not SQL/parameter text or even driver message strings."""
  import sqlite3

  from sqlalchemy.exc import OperationalError

  from app import chat_writer

  secret = "USER-MESSAGE-TEXT-should-never-reach-a-log"
  lock_error = sqlite3.OperationalError("unrelated driver message")
  lock_error.sqlite_errorcode = sqlite3.SQLITE_LOCKED_SHAREDCACHE
  locked = OperationalError(
    "INSERT INTO messages (body) VALUES (?)", (secret,),
    lock_error,
  )
  assert chat_writer._is_sqlite_lock_error(locked) is True
  assert "sqlite error" in chat_writer._dbapi_error_text(locked)
  assert secret not in chat_writer._dbapi_error_text(locked)

  busy_error = sqlite3.OperationalError("unrelated driver message")
  busy_error.sqlite_errorcode = sqlite3.SQLITE_BUSY
  busy = OperationalError(
    "UPDATE chats SET x = ?", (secret,),
    busy_error,
  )
  assert chat_writer._is_sqlite_lock_error(busy) is True

  # A different code is not reclassified even when its text says "locked".
  disk_error = sqlite3.OperationalError("database is locked")
  disk_error.sqlite_errorcode = sqlite3.SQLITE_IOERR
  disk = OperationalError(
    "SELECT 1", (), disk_error,
  )
  assert chat_writer._is_sqlite_lock_error(disk) is False
  assert "locked" not in chat_writer._dbapi_error_text(disk)


def test_is_sqlite_lock_error_with_real_disposable_contention(tmp_path):
  """Verify the code Python's sqlite driver supplies for an actual writer lock."""
  import sqlite3

  from sqlalchemy.exc import OperationalError
  from app import chat_writer

  path = tmp_path / "busy.db"
  owner = sqlite3.connect(path, timeout=0)
  contender = sqlite3.connect(path, timeout=0)
  try:
    owner.execute("CREATE TABLE probe (value TEXT)")
    owner.commit()
    owner.execute("BEGIN IMMEDIATE")
    with pytest.raises(sqlite3.OperationalError) as caught:
      contender.execute("INSERT INTO probe VALUES (?)", ("private row",))
    assert caught.value.sqlite_errorcode & 0xFF == sqlite3.SQLITE_BUSY
    wrapped = OperationalError("INSERT INTO probe VALUES (?)", ("private row",), caught.value)
    assert chat_writer._is_sqlite_lock_error(wrapped)
  finally:
    owner.rollback()
    contender.rollback()
    owner.close()
    contender.close()


def test_promotion_lock_log_omits_transcript_parameters(monkeypatch, caplog):
  import sqlite3
  from unittest.mock import Mock

  from sqlalchemy.exc import OperationalError
  from app import chat_writer

  secret = "private transcript parameter 3d9e"
  lock_error = sqlite3.OperationalError("database is locked")
  lock_error.sqlite_errorcode = sqlite3.SQLITE_BUSY
  wrapped = OperationalError("INSERT INTO transcript VALUES (?)", (secret,), lock_error)
  writer = chat_writer.get_writer()

  def fail(_db, _cmd):
    raise wrapped

  monkeypatch.setattr(writer, "_promote_pending_once", fail)
  db = Mock()
  with pytest.raises(chat_writer.CommitDropped):
    writer._promote_pending(db, Mock())
  db.rollback.assert_called_once()
  assert secret not in caplog.text


def test_committed_promotion_survives_a_post_commit_notification_lock(
  db, monkeypatch,
):
  """A lock on the post-commit Goal-runtime publish must NOT unwind or
  resubmit a promotion that already committed. Before the fix the outer
  handler mapped that post-commit OperationalError to a CommitDropped and the
  queue re-ran the promotion, overwriting the live run it had handed off."""
  import sqlite3

  from sqlalchemy.exc import OperationalError

  from app import chat_writer

  db.add(create_chat(
    id="cq-postcommit", title="t", messages=[],
    pending_messages=[{"role": "user", "content": "/goal ship it", "ts": 1}],
    session_id="sess-postcommit",
  ))
  db.commit()

  calls = []

  def flaky_publish(_db, chat_id):
    calls.append(chat_id)
    if len(calls) == 1:
      lock_error = sqlite3.OperationalError("database is locked")
      lock_error.sqlite_errorcode = sqlite3.SQLITE_BUSY
      raise OperationalError(
        "UPDATE chats SET goal_runtime = ? WHERE id = ?",
        ("ship it", "cq-postcommit"),
        lock_error,
      )

  monkeypatch.setattr(chat_writer, "_publish_goal_runtime_changed", flaky_publish)

  _msgs, promoted, sid = asyncio.run(
    chat_queue.promote_pending_messages_locked(
      db, "cq-postcommit", "rt-postcommit",
    ),
  )

  # The publish ran once, raised a lock, and was swallowed — not resubmitted.
  assert calls == ["cq-postcommit"]
  assert promoted is not None and promoted["content"] == "/goal ship it"
  assert sid == "sess-postcommit"
  db.expire_all()
  run = db.get(models.ChatRun, "rt-postcommit")
  assert run is not None and run.status == "running"
  assert run.goal_id is not None
  chat = db.get(models.Chat, "cq-postcommit")
  assert chat.active_assistant_message_id == "rt-postcommit"
  assert chat.pending_messages == []


def test_post_commit_publish_propagates_a_non_lock_error(db, monkeypatch):
  """Only a transient lock is swallowed after the commit; a real publish bug
  still surfaces rather than being hidden by the lock-tolerant guard."""
  from app import chat_writer

  writer = chat_writer.get_writer()

  def boom(_db, _chat_id):
    raise RuntimeError("publish is broken")

  monkeypatch.setattr(chat_writer, "_publish_goal_runtime_changed", boom)
  with pytest.raises(RuntimeError, match="publish is broken"):
    writer._publish_goal_runtime_after_commit(db, "any-chat")


def test_non_lock_notification_error_still_schedules_committed_promotion_once(
  db, monkeypatch, caplog,
):
  """The guard still raises directly, but the committed caller schedules.

  A notification failure is reported separately from the durable handoff.
  """
  from app import chat as chat_mod, chat_writer
  from app.broadcast import create_broadcast, remove_broadcast
  from app.chat_event_sink import ChatEventSink

  db.add(create_chat(id="cq-notify-error", title="t", messages=[]))
  db.commit()
  chat_writer.get_writer().submit(chat_writer.StartTurn(
    chat_id="cq-notify-error", run_token="rt-notify-first",
    user_msg={"role": "user", "content": "start", "ts": 1},
    title_source="start", default_provider="codex",
  )).result(timeout=5)
  db.expire_all()
  chat = db.get(models.Chat, "cq-notify-error")
  chat.pending_messages = [{
    "role": "user", "content": "/goal ship it", "ts": 2,
  }]
  db.commit()

  def boom(_db, _chat_id):
    raise RuntimeError("publish is broken")

  monkeypatch.setattr(chat_writer, "_publish_goal_runtime_changed", boom)
  scheduled = []
  monkeypatch.setattr(
    chat_mod, "_schedule_continuation", lambda **kw: scheduled.append(kw),
  )
  monkeypatch.setattr(chat_mod, "_publish_chat_run_finished", lambda *_: None)
  bc = create_broadcast("cq-notify-error")
  published = []
  original_publish = bc.publish
  bc.publish = lambda event: (published.append(event), original_publish(event))[1]
  sink = ChatEventSink(bc, "cq-notify-error", run_token="rt-notify-first")
  sink.publish({"type": "text", "content": "done"})
  try:
    disposition = asyncio.run(chat_mod._complete_turn(
      bc=bc, sink=sink, db=db, chat_id="cq-notify-error", run_gen=None,
      provider_id="codex", cost_usd=0, close_browser=False,
    ))
  finally:
    remove_broadcast("cq-notify-error")

  assert disposition is chat_queue.TerminalDisposition.CONTINUATION_PROMOTED
  assert len(scheduled) == 1
  assert scheduled[0]["next_user"]["content"] == "/goal ship it"
  assert any(event.get("code") == "goal_runtime_notification_failed"
             for event in published)
  assert any("goal-runtime notification failed" in record.message
             for record in caplog.records)
  db.expire_all()
  assert db.get(models.ChatRun, scheduled[0]["run_token"]).status == "running"
  assert db.get(models.Chat, "cq-notify-error").pending_messages == []


def test_promote_pending_messages_locked_returns_none_on_empty_queue(db):
  chat = create_chat(
    id="cq-empty",
    title="t",
    messages=[],
    pending_messages=[],
    session_id="sess-empty",
  )
  db.add(chat)
  db.commit()

  async def go():
    return await chat_queue.promote_pending_messages_locked(
      db, "cq-empty", "rt-cq",
    )

  next_msgs, head, sid = asyncio.run(go())
  assert head is None
  assert next_msgs == []
  assert sid == "sess-empty"


def test_drain_parks_queued_work_behind_owner_question(db):
  """A terminal handoff cannot turn an owner barrier into a continuation."""
  question = {
    "role": "assistant",
    "ts": 2,
    "blocks": [{
      "type": "question",
      "question_id": "owner-decision",
      "questions": [{"id": "choice", "question": "Which direction?"}],
    }],
  }
  queued = [{
    "role": "user",
    "content": "<wait_result>checks completed</wait_result>",
    "hidden": True,
    "ts": 3,
    "cid": "wait-result",
  }]
  chat = create_chat(
    id="cq-question-barrier",
    title="t",
    messages=[question],
    pending_messages=queued,
    pending_question_id="owner-decision",
    session_id="sess-question",
  )
  db.add(chat)
  db.commit()
  discarded = []
  forgotten = []
  finished = []

  async def finish(chat_id, run_token, status, end_reason=None):
    finished.append((chat_id, run_token, status, end_reason))

  async def go():
    return await chat_queue.drain_and_release(
      db,
      chat.id,
      run_gen=7,
      run_token="rt-next",
      ending_run_token="rt-question",
      discard_starting=discarded.append,
      forget_chat=forgotten.append,
      finish_run_strict=finish,
      current_generation=lambda _chat_id: 7,
    )

  head, history, sid, disposition = asyncio.run(go())

  assert head is None
  assert history == []
  assert sid is None
  assert disposition is chat_queue.TerminalDisposition.QUESTION_PARKED
  assert finished == [(
    "cq-question-barrier", "rt-question", "interrupted", "owner_input",
  )]
  assert discarded == ["cq-question-barrier"]
  assert forgotten == ["cq-question-barrier"]
  db.refresh(chat)
  assert list(transcript_rows.history(chat)) == [question]
  assert chat.pending_messages == queued
  assert chat.pending_question_id == "owner-decision"


def test_drain_and_release_promotes_then_holds_starting(db):
  """When the queue has a head, drain_and_release returns it and
  does NOT call discard_starting / forget_chat (the next turn owns
  the starting claim)."""
  chat = create_chat(
    id="cq-drain-with-head",
    title="t",
    messages=[],
    pending_messages=[{"role": "user", "content": "go", "ts": 1}],
    session_id="sess-dwh",
  )
  db.add(chat)
  db.commit()

  discarded: list[str] = []
  forgotten: list[str] = []
  cleared: list[str] = []

  async def go():
    return await chat_queue.drain_and_release(
      db, "cq-drain-with-head", run_gen=7, run_token="rt-cq",
      discard_starting=discarded.append,
      forget_chat=forgotten.append,
      finish_run_strict=_record_clear(cleared),
      current_generation=lambda _cid: 7,  # still ours → owns the turn
    )

  head, next_messages, sid, disposition = asyncio.run(go())
  assert head is not None
  assert head["content"] == "go"
  assert sid == "sess-dwh"
  assert discarded == []
  assert forgotten == []
  # A promoted continuation must NOT clear the marker — it stays set for
  # the next turn.
  assert cleared == []
  assert disposition is chat_queue.TerminalDisposition.CONTINUATION_PROMOTED


def test_drain_and_release_releases_when_queue_empty(db):
  """When the queue is empty, drain_and_release calls discard_starting
  AND forget_chat atomically under the lock."""
  chat = create_chat(
    id="cq-drain-empty",
    title="t",
    messages=[],
    pending_messages=[],
    session_id="sess-de",
  )
  db.add(chat)
  db.commit()

  discarded: list[str] = []
  forgotten: list[str] = []
  cleared: list[str] = []

  async def go():
    return await chat_queue.drain_and_release(
      db, "cq-drain-empty", run_gen=7, run_token="rt-cq",
      discard_starting=discarded.append,
      forget_chat=forgotten.append,
      finish_run_strict=_record_clear(cleared),
      current_generation=lambda _cid: 7,  # still ours → owns the turn
    )

  head, _, _, disposition = asyncio.run(go())
  assert head is None
  # Clear-before-forget ordering: the marker is cleared, THEN _starting is
  # released, THEN the chat is forgotten — all under the one lock.
  assert cleared == ["cq-drain-empty"]
  assert discarded == ["cq-drain-empty"]
  assert forgotten == ["cq-drain-empty"]
  assert disposition is chat_queue.TerminalDisposition.EMPTY_TERMINAL_CLEARED


def test_drain_and_release_no_op_when_not_owning_generation(db):
  """When a Stop has bumped the generation, drain_and_release reads the
  current generation UNDER its lock, finds it no longer matches run_gen,
  and must NOT promote, discard, or forget. The newer owner of the
  generation is responsible for those."""
  chat = create_chat(
    id="cq-not-owner",
    title="t",
    messages=[],
    pending_messages=[{"role": "user", "content": "x", "ts": 1}],
    session_id="sess-no",
  )
  db.add(chat)
  db.commit()

  discarded: list[str] = []
  forgotten: list[str] = []
  cleared: list[str] = []

  async def go():
    return await chat_queue.drain_and_release(
      db, "cq-not-owner", run_gen=7, run_token="rt-cq",
      discard_starting=discarded.append,
      forget_chat=forgotten.append,
      finish_run_strict=_record_clear(cleared),
      current_generation=lambda _cid: 8,  # Stop bumped past run_gen → stale
    )

  head, msgs, sid, disposition = asyncio.run(go())
  assert head is None
  assert msgs == []
  assert sid is None
  assert discarded == []
  assert forgotten == []
  # A newer generation owns the chat — we must not clear its marker.
  assert cleared == []
  assert disposition is chat_queue.TerminalDisposition.STALE_NO_ACTION
  # The pending queue is intact — Stop's cleanup hasn't run, so the
  # message must still be visible to a subsequent claim.
  db.refresh(chat)
  assert len(chat.pending_messages) == 1


def test_drain_serializes_with_concurrent_lock_holder(db):
  """A concurrent holder of the same chat lock blocks drain_and_release
  from reading until release. Locks the per-chat serialization
  invariant — without it, the late-drain critical section would race
  a concurrent POST append."""
  chat = create_chat(
    id="cq-serialize",
    title="t",
    messages=[],
    pending_messages=[],
    session_id="sess-s",
  )
  db.add(chat)
  db.commit()

  observed_order: list[str] = []

  async def slow_holder(release_event: asyncio.Event):
    async with chat_queue.get_lock("cq-serialize"):
      observed_order.append("holder-acquired")
      await release_event.wait()
      observed_order.append("holder-releasing")

  async def drain_run():
    head, _, _, _ = await chat_queue.drain_and_release(
      db, "cq-serialize", run_gen=7, run_token="rt-cq",
      discard_starting=lambda _cid: None,
      forget_chat=lambda _cid: None,
      finish_run_strict=_noop_clear,
      current_generation=lambda _cid: 7,  # still ours → owns the turn
    )
    observed_order.append("drain-finished")
    return head

  async def go():
    release_event = asyncio.Event()
    h_task = asyncio.create_task(slow_holder(release_event))
    # Let the holder acquire first.
    await asyncio.sleep(0)
    d_task = asyncio.create_task(drain_run())
    # Briefly yield so the drain blocks on the lock.
    await asyncio.sleep(0)
    release_event.set()
    return await asyncio.gather(h_task, d_task)

  asyncio.run(go())
  # The drain finished only after the holder released — proving the
  # per-chat lock serializes them.
  assert observed_order == [
    "holder-acquired",
    "holder-releasing",
    "drain-finished",
  ]
