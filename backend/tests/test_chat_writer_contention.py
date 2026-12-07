"""Contention + real-DB dispatch tests for the chat-writer actor (C1).

These drive the actor's command dispatch against a REAL `SessionLocal`
(the test DB wired by conftest), proving the dispatch logic in isolation
while the actor is still DORMANT on the production path — no route,
runner, or sink routes through it yet. The unit-level mechanics (FIFO,
coalescing, fencing, failure propagation) live in `test_chat_writer.py`
against a DB-free recording stub; this module instead asserts that the
real JSON-blob read-modify-writes the actor will own at C2 are correct
and serialize without lost updates.

Latches are deterministic (`threading.Event` + the actor's
`pause_for_test`/`resume_for_test`/`_on_snapshot_ready_for_test` hooks) —
no sleeps. The concurrency cases (`test_concurrent_*`) are run repeatedly
in CI via the `-k` selector; locally `pytest ... --count` style reruns
are done by hand (see the milestone report).
"""

import threading
from concurrent.futures import Future

import pytest

from app import models, schemas, transcript_rows
from app.chat_writer import (
  _PersistFailed,
  _stamp_provider_batch,
  apply_answers_to_last_question,
  AnswerQuestion,
  AppendPending,
  AppendSteeredUserMessage,
  BackfillAssistantIdentity,
  Barrier,
  CancelPending,
  ChatWriterActor,
  HoldPending,
  ReleaseHeld,
  create_chat,
  FinishRun,
  Finalize,
  PersistError,
  PersistSessionId,
  PersistTranscript,
  PromotePending,
  PromotePendingBlocked,
  QuestionCommit,
  RecoverWedgedRun,
  ReplaceTranscript,
  StartTurn,
  StartTurnBlockedByPendingQuestion,
  UpdatePending,
)
from app.database import SessionLocal


# -- fixtures + helpers ---------------------------------------------------
def _seed_chat(
  chat_id="c1",
  messages=None,
  pending=None,
  session_id="sess-1",
  pending_question_id=None,
  active_assistant_message_id=None,
  title="Test chat",
  title_locked=False,
  provider="claude",
):
  """Insert a Chat row and return its id, committed via a throwaway session."""
  db = SessionLocal()
  try:
    chat = create_chat(
      id=chat_id,
      title=title,
      title_locked=title_locked,
      messages=messages if messages is not None else [],
      pending_messages=pending if pending is not None else [],
      session_id=session_id,
      provider=provider,
      pending_question_id=pending_question_id,
      active_assistant_message_id=active_assistant_message_id,
    )
    db.add(chat)
    db.commit()
  finally:
    db.close()
  return chat_id


def _seed_app(app_id=42):
  db = SessionLocal()
  try:
    app = models.App(
      slug="test-chat-writer-contention-70",
      source_dir="/tmp/mobius-tests/test-chat-writer-contention-70",
      id=app_id,
      name=f"App {app_id}",
      description="",
      jsx_source="export default function App() { return null }",
      compiled_path="",
    )
    db.add(app)
    db.commit()
  finally:
    db.close()
  return app_id


def _load_chat(chat_id="c1"):
  """Read a fresh copy of the Chat row through a separate session.

  The actor owns its own session; assertions read through a distinct one
  to prove the commit is visible cross-session (the lost-update guarantee
  is meaningless if read through the actor's own identity map).
  """
  db = SessionLocal()
  try:
    chat = db.query(models.Chat).filter(models.Chat.id == chat_id).first()
    if chat is None:
      return None
    from app.run_state import running_run
    run = running_run(db, chat_id)
    # Detach plain copies so the caller can inspect after the session closes.
    return {
      "messages": transcript_rows.read_all(db, chat),
      "live_assistant": chat.live_assistant,
      "pending_messages": list(chat.pending_messages or []),
      "pending_question_id": chat.pending_question_id,
      "active_assistant_message_id": chat.active_assistant_message_id,
      "session_id": chat.session_id,
      "provider": chat.provider,
      "title": chat.title,
      "title_locked": chat.title_locked,
      "running_status": run.status if run is not None else None,
      "running_started_at": run.started_at if run is not None else None,
    }
  finally:
    db.close()


def _load_run(run_token):
  db = SessionLocal()
  try:
    run = db.query(models.ChatRun).filter(models.ChatRun.id == run_token).first()
    if run is None:
      return None
    return {
      "id": run.id,
      "chat_id": run.chat_id,
      "status": run.status,
      "initiated_by_app_id": run.initiated_by_app_id,
    }
  finally:
    db.close()


def _assistant_msg(blocks, content="", message_id=None):
  """Build an assistant-message snapshot the persist helpers accept."""
  message = {"role": "assistant", "content": content, "blocks": list(blocks)}
  if message_id is not None:
    message["id"] = message_id
  return message


def _question_msg(question_id, content="", message_id=None):
  """An assistant message carrying a single AskUserQuestion block."""
  return _assistant_msg(
    [
      {
        "type": "question",
        "question_id": question_id,
        "questions": [{"id": question_id, "question": "Which color?"}],
      }
    ],
    content=content,
    message_id=message_id,
  )


@pytest.fixture
def actor():
  """A started actor backed by the real test SessionLocal.

  Stopped (drained + joined) on teardown so no writer thread leaks into
  the next test.
  """
  a = ChatWriterActor(session_factory=SessionLocal)
  a.start()
  try:
    yield a
  finally:
    a.stop(timeout=5)


def _await(fut, timeout=5):
  return fut.result(timeout=timeout)


# -- 1. snapshot-then-answer survives -------------------------------------
def test_snapshot_then_answer_survives(actor):
  """An AnswerQuestion after a transcript snapshot keeps both the streamed
  blocks AND the answer — the lost-update race Option C exists to close."""
  _seed_chat(messages=[{"role": "user", "content": "hi", "ts": 1}])
  # Stream the question card as a coalescible snapshot.
  _await(
    actor.submit(
      PersistTranscript(
        chat_id="c1", run_token="rt1", snapshot=_question_msg("q1")
      )
    )
  )
  # Drain the coalesced write before answering.
  _await(actor.submit(Barrier()))
  # Answer it (fences any pending snapshot, then merges + commits).
  _await(
    actor.submit(
      AnswerQuestion(
        chat_id="c1",
        run_token="rt1",
        question_id="q1",
        answers={"q1": "Red"},
      )
    )
  )
  chat = _load_chat()
  # Coalescible streaming state remains in the bounded live slot; the answer
  # mutates that same durable snapshot without forcing a full-history rewrite.
  last = chat["live_assistant"]
  assert last["role"] == "assistant"
  block = last["blocks"][0]
  assert block["question_id"] == "q1"
  assert block["answers"] == {"q1": "Red"}


# -- 2. question commits before ack ---------------------------------------
def test_question_commit_commits_before_ack(actor):
  """QuestionCommit's ack resolves only after the block is durably persisted
  — so a runner that broadcasts the card on ack never shows an unpersisted
  question."""
  _seed_chat(messages=[{"role": "user", "content": "hi", "ts": 1}])
  fut = actor.submit(
    QuestionCommit(
      chat_id="c1",
      run_token="rt1",
      snapshot=_question_msg("q1", message_id="assistant-question"),
    )
  )
  assert _await(fut) is True
  # The ack has resolved; the row MUST already carry the question block.
  chat = _load_chat()
  assert chat["messages"][-1]["blocks"][0]["question_id"] == "q1"
  assert chat["pending_question_id"] == "q1"
  assert chat["active_assistant_message_id"] == "assistant-question"


def test_legacy_parked_question_identity_is_repaired_by_writer(actor):
  """Upgrade repair mutates the transcript only through a domain command."""
  _seed_chat(
    messages=[
      {"role": "user", "content": "pick", "ts": 1},
      _question_msg("q-legacy"),
    ],
    pending_question_id="q-legacy",
  )

  assert _await(actor.submit(
    BackfillAssistantIdentity(chat_id="c1"),
  )) == 1
  chat = _load_chat()
  assert chat["messages"][-1]["id"] == "assistant-question-q-legacy"
  assert (
    chat["active_assistant_message_id"]
    == "assistant-question-q-legacy"
  )

  # The startup task may run again after an interrupted boot; the exact same
  # row and scalar remain untouched.
  assert _await(actor.submit(
    BackfillAssistantIdentity(chat_id="c1"),
  )) == 0
  assert _load_chat() == chat


# -- 3. question not broadcast on QuestionCommit fail ----------------------
def test_question_commit_failure_raises_so_card_is_not_broadcast():
  """A QuestionCommit whose write does not land must RAISE its ack, so the
  caller declines to broadcast the card (no save-before-broadcast violation,
  no direct-write fallback)."""
  # No assistant message to update -> update_last_assistant_message returns
  # True (no-op) when there are no messages, so to force a *failure* we make
  # the commit drop. A session whose commit always raises OperationalError is
  # swallowed by _commit_or_rollback (returns False), which QuestionCommit
  # turns into a raised ack.
  from sqlalchemy.exc import OperationalError

  class _DropCommitSession:
    """Real-ish session: query returns a chat with an assistant message, but
    commit always drops (OperationalError), so the persist helper returns
    False."""

    def __init__(self):
      self._db = SessionLocal()

    def expire_all(self):
      self._db.expire_all()

    @property
    def info(self):
      return self._db.info

    def get_bind(self, *a, **k):
      return self._db.get_bind(*a, **k)

    def connection(self, *a, **k):
      return self._db.connection(*a, **k)

    def execute(self, *a, **k):
      return self._db.execute(*a, **k)
    def query(self, *a, **k):
      return self._db.query(*a, **k)
    def get(self, *a, **k):
      return self._db.get(*a, **k)
    def add(self, *a, **k):
      return self._db.add(*a, **k)
    def flush(self, *a, **k):
      return self._db.flush(*a, **k)

    def commit(self):
      raise OperationalError("stmt", {}, Exception("database is locked"))

    def rollback(self):
      self._db.rollback()

    def close(self):
      self._db.close()

  _seed_chat(
    messages=[
      {"role": "user", "content": "hi", "ts": 1},
      _assistant_msg([{"type": "text", "content": "thinking"}]),
    ]
  )
  a = ChatWriterActor(session_factory=_DropCommitSession)
  a.start()
  try:
    fut = a.submit(
      QuestionCommit(
        chat_id="c1", run_token="rt1", snapshot=_question_msg("q1")
      )
    )
    with pytest.raises(Exception):
      _await(fut)
  finally:
    a.stop(timeout=5)
  # The card and marker share one transaction, so the dropped commit exposed
  # neither half to a fresh session.
  assert _load_chat()["pending_question_id"] is None


# -- 4. Finalize ack only after commit ------------------------------------
def test_finalize_ack_only_after_commit(actor):
  """Finalize resolves True only once the terminal message is persisted; the
  row reflects it the instant the ack lands."""
  _seed_chat(
    messages=[
      {"role": "user", "content": "hi", "ts": 1},
      _assistant_msg([{"type": "text", "content": "partial"}]),
    ],
    pending_question_id="q-open",
  )
  fut = actor.submit(
    Finalize(
      chat_id="c1",
      run_token="rt1",
      snapshot=_assistant_msg(
        [
          {"type": "text", "content": "done"},
          {"type": "tool", "status": "running", "name": "x"},
        ]
      ),
    )
  )
  assert _await(fut) is True
  chat = _load_chat()
  blocks = chat["messages"][-1]["blocks"]
  # finalize_blocks force-completed the running tool block.
  tool = next(b for b in blocks if b.get("type") == "tool")
  assert tool["status"] != "running"
  assert chat["pending_question_id"] is None


@pytest.mark.parametrize("command", ["finalize", "question"])
@pytest.mark.parametrize("provider", ["claude", "codex", "mobius"])
@pytest.mark.converted_chats  # A converted chat's row-path statements.
def test_hot_terminal_write_updates_only_owned_message(actor, command, provider):
  """A long chat's terminal boundary must not decode or rewrite its prefix."""
  from sqlalchemy import event
  from app.database import engine

  prefix = [
    {"role": "user", "content": f"older-{i}", "cid": f"cid-{i}", "ts": i + 1}
    for i in range(200)
  ]
  _seed_chat(provider=provider, messages=[*prefix, {
    "role": "assistant", "id": "owned-run", "ts": 500,
    "blocks": [{"type": "text", "content": "partial"}],
  }])
  statements, mirrors = [], []

  def record(_conn, _cursor, statement, _parameters, _context, _many):
    if "chat_messages" in statement.lower():
      statements.append(statement.lower())
    if statement.lower().lstrip().startswith("update chats set messages"):
      mirrors.append(statement)

  event.listen(engine, "before_cursor_execute", record)
  try:
    if command == "question":
      queued = QuestionCommit(
        chat_id="c1", run_token="owned-run", snapshot={
          "role": "assistant", "id": "owned-run", "blocks": [
            {"type": "question", "question_id": "q-hot", "questions": []},
          ],
        },
      )
    else:
      queued = Finalize(
        chat_id="c1", run_token="owned-run", snapshot={
          "role": "assistant", "id": "owned-run", "blocks": [
            {"type": "text", "content": "done"},
          ],
        },
      )
    assert _await(actor.submit(queued)) is True
  finally:
    event.remove(engine, "before_cursor_execute", record)

  writes = [sql for sql in statements if sql.lstrip().startswith(
    ("update", "insert", "delete"))]
  # One owned row, plus release 1's single legacy-mirror update for the chat
  # (transcript_rows joins the stored body text in position order and never
  # decodes it).
  assert [sql.split()[1] for sql in writes] == ["chat_messages"], statements
  assert len(mirrors) == 1, mirrors
  mirror_read = "select body from chat_messages where chat_id = ? order by seq"
  assert all("message_key" in sql or "seq =" in sql or "ts" in sql or "max(" in sql
             or sql.strip() == mirror_read
             for sql in statements if sql.lstrip().startswith("select")), statements
  assert len(_load_chat()["messages"]) == 201


@pytest.mark.converted_chats  # A converted chat's row-path statements.
def test_question_answer_streams_from_the_tail_and_updates_one_row():
  from sqlalchemy import event
  from app.database import engine

  _seed_chat(messages=[
    *({"role": "user", "content": f"old-{i}", "ts": i + 1}
      for i in range(200)),
    {"role": "assistant", "id": "owner", "ts": 500, "blocks": [
      {"type": "question", "question_id": "last-q", "questions": []},
    ]},
  ])
  statements = []

  def record(_conn, _cursor, statement, _parameters, _context, _many):
    if "chat_messages" in statement.lower():
      statements.append(statement.lower())

  db = SessionLocal()
  event.listen(engine, "before_cursor_execute", record)
  try:
    chat = db.get(models.Chat, "c1")
    assert apply_answers_to_last_question(chat, {"answer": "yes"}, "last-q")
    db.commit()
  finally:
    event.remove(engine, "before_cursor_execute", record)
    db.close()

  body_pages = [sql for sql in statements if sql.lstrip().startswith("select")
                and "chat_messages.body" in sql]
  writes = [sql for sql in statements if sql.lstrip().startswith("update chat_messages")]
  # One reverse stream that stops at the card, and one exact-row read.
  assert len(body_pages) == 2, statements
  assert sum("order by chat_messages.seq desc" in sql for sql in body_pages) == 1
  assert sum("seq =" in sql for sql in body_pages) == 1
  assert len(writes) == 1, statements
  assert _load_chat()["messages"][-1]["blocks"][0]["answers"] == {"answer": "yes"}


# -- BLOCKING 2: must-persist commands fail (not falsely ack) on a no-op ---
# update_last_assistant_message returns True (lenient) when the chat row is
# absent OR has no messages — the streaming-path early return. For the
# MUST-PERSIST commands that means the ack would fire success while NOTHING
# was persisted (silent loss; for QuestionCommit the card would broadcast
# despite no durable write). These assert the dispatch RAISES on a no-op.
def test_question_commit_missing_chat_raises(actor):
  """QuestionCommit against a chat row that does not exist must RAISE, not
  falsely ack success — otherwise the runner broadcasts a card whose
  question_id was never persisted."""
  # No _seed_chat: the row is absent.
  fut = actor.submit(
    QuestionCommit(
      chat_id="ghost", run_token="rt1", snapshot=_question_msg("q1")
    )
  )
  with pytest.raises(_PersistFailed, match=r"^QuestionCommit did not persist \(noop\)$"):
    _await(fut)
  assert fut.done() and not fut.cancelled()
  assert _await(actor.submit(Barrier())) is None


def test_question_commit_empty_transcript_raises(actor):
  """QuestionCommit against a chat with no messages must RAISE: there is no
  assistant message to write the question into, so the question card has no
  durable home. The lenient streaming early-return would falsely ack True."""
  _seed_chat(messages=[])
  fut = actor.submit(
    QuestionCommit(chat_id="c1", run_token="rt1", snapshot=_question_msg("q1"))
  )
  with pytest.raises(_PersistFailed, match=r"^QuestionCommit did not persist \(noop\)$"):
    _await(fut)
  assert fut.done() and not fut.cancelled()
  assert _await(actor.submit(Barrier())) is None


def test_finalize_missing_chat_raises(actor):
  """Finalize against a missing chat row must RAISE so the caller doesn't
  promote the queue / schedule a continuation on a write that never landed."""
  fut = actor.submit(
    Finalize(
      chat_id="ghost",
      run_token="rt1",
      snapshot=_assistant_msg([{"type": "text", "content": "done"}]),
    )
  )
  with pytest.raises(_PersistFailed, match=r"^Finalize did not persist \(noop\)$"):
    _await(fut)
  assert fut.done() and not fut.cancelled()
  assert _await(actor.submit(Barrier())) is None


def test_finalize_empty_transcript_on_existing_chat_is_benign(actor):
  """Finalize against an EXISTING chat whose transcript is empty (a concurrent
  ReplaceTranscript wiped it mid-turn) is BENIGN: there is nothing to finalize
  onto, but the chat still exists, so this is a no-op rather than a persistence
  failure. The ack resolves (NOOP promoted to APPLIED) instead of raising a
  spurious "could not be saved". A finalize against a MISSING/soft-deleted chat
  still raises — covered in test_terminal_completion."""
  _seed_chat(messages=[])
  fut = actor.submit(
    Finalize(
      chat_id="c1",
      run_token="rt1",
      snapshot=_assistant_msg([{"type": "text", "content": "done"}]),
    )
  )
  _await(fut)  # must not raise
  assert _load_chat()["messages"] == [], "a benign NOOP writes nothing"


def test_question_commit_happy_path_acks_and_persists(actor):
  """The happy path is unchanged: an assistant message to write into ->
  QuestionCommit acks True and the block is durably persisted."""
  _seed_chat(
    messages=[
      {"role": "user", "content": "hi", "ts": 1},
      _assistant_msg([{"type": "text", "content": "thinking"}]),
    ]
  )
  fut = actor.submit(
    QuestionCommit(chat_id="c1", run_token="rt1", snapshot=_question_msg("q1"))
  )
  assert _await(fut) is True
  chat = _load_chat()
  assert chat["messages"][-1]["blocks"][0]["question_id"] == "q1"


# -- 5. ReplaceTranscript serializes with snapshots -----------------------
def test_replace_transcript_serializes_with_snapshots(actor):
  """A ReplaceTranscript and a PersistTranscript for the same chat run in FIFO
  order on the single actor thread — the later command's state is what
  persists, never a half-merge."""
  _seed_chat(messages=[{"role": "user", "content": "hi", "ts": 1}])
  actor.pause_for_test()
  # Snapshot first, then a full replace — both queued while paused.
  actor.submit(
    PersistTranscript(
      chat_id="c1",
      run_token="rt1",
      snapshot=_assistant_msg([{"type": "text", "content": "stream"}]),
    )
  )
  replaced = [
    {"role": "user", "content": "hi", "ts": 1},
    _assistant_msg([{"type": "text", "content": "replaced"}]),
  ]
  fut = actor.submit(
    ReplaceTranscript(chat_id="c1", run_token="rt1", messages=replaced)
  )
  actor.resume_for_test()
  assert _await(fut) is True
  _await(actor.submit(Barrier()))
  chat = _load_chat()
  # The replace ran AFTER the snapshot (FIFO), so the replaced transcript wins.
  assert chat["messages"][-1]["blocks"][0]["content"] == "replaced"


# -- FIX 4: ReplaceTranscript broad-fences snapshots under ANY run_token --
def test_replace_transcript_broad_fences_other_token_snapshot(actor):
  """ReplaceTranscript replaces the WHOLE transcript, so ANY in-flight
  snapshot for the chat — under ANY run_token — must be fenced or it could
  overwrite the replacement. The exact-key fence only reaches the replace's
  own (chat_id, run_token); a snapshot under a DIFFERENT token would survive
  and clobber. Assert the broad-by-chat fence catches the other-token
  snapshot: its ack resolves None and the replacement wins."""
  _seed_chat(messages=[{"role": "user", "content": "hi", "ts": 1}])
  actor.pause_for_test()
  # A snapshot under the streaming token 'rt-stream'.
  stale = actor.submit(
    PersistTranscript(
      chat_id="c1",
      run_token="rt-stream",
      snapshot=_assistant_msg([{"type": "text", "content": "stream-stale"}]),
    )
  )
  replaced = [
    {"role": "user", "content": "hi", "ts": 1},
    _assistant_msg([{"type": "text", "content": "replaced"}]),
  ]
  # A ReplaceTranscript under a DIFFERENT token ('rt-edit').
  fut = actor.submit(
    ReplaceTranscript(chat_id="c1", run_token="rt-edit", messages=replaced)
  )
  actor.resume_for_test()
  assert _await(fut) is True
  # The other-token snapshot was broad-fenced on the replace's submit.
  assert _await(stale) is None
  _await(actor.submit(Barrier()))
  chat = _load_chat()
  assert chat["messages"][-1]["blocks"][0]["content"] == "replaced"


def test_replace_transcript_rebuilds_question_and_owner_as_one_state(actor):
  """A full transcript replacement cannot leave either derived scalar stale."""
  _seed_chat(
    messages=[{"role": "user", "content": "old", "ts": 1}],
    pending_question_id="old-question",
    active_assistant_message_id="assistant-old",
  )
  replacement = [
    {"role": "user", "content": "new", "ts": 2},
    {
      "id": "assistant-current",
      "role": "assistant",
      "ts": 3,
      "blocks": [{
        "type": "question",
        "question_id": "current-question",
        "questions": [{"id": "pick", "question": "Choose?"}],
      }],
    },
  ]

  assert _await(actor.submit(ReplaceTranscript(
    chat_id="c1", messages=replacement,
  ))) is True
  chat = _load_chat()
  assert chat["pending_question_id"] == "current-question"
  assert chat["active_assistant_message_id"] == "assistant-current"

  assert _await(actor.submit(ReplaceTranscript(
    chat_id="c1", messages=[{"role": "user", "content": "settled", "ts": 4}],
  ))) is True
  chat = _load_chat()
  assert chat["pending_question_id"] is None
  assert chat["active_assistant_message_id"] is None


# -- 6. concurrent append/cancel/promote preserve order -------------------
def test_concurrent_append_cancel_promote_preserve_order(actor):
  """Concurrent AppendPending / CancelPending / PromotePending never lose a
  queue entry — the single actor thread serializes every RMW on
  pending_messages, the race the asyncio queue lock guards today."""
  _seed_chat(messages=[{"role": "user", "content": "hi", "ts": 1}])
  # Append several queued messages concurrently.
  futs = []
  for i in range(6):
    futs.append(
      actor.submit(
        AppendPending(
          chat_id="c1",
          run_token="rt1",
          user_msg={"role": "user", "content": f"m{i}", "ts": 1000 + i,
                    "cid": f"c-m{i}"},
        )
      )
    )
  results = [_await(f) for f in futs]
  stored_ts = [r["stored"]["ts"] for r in results]
  # Every append got a unique ts (the actor bumps colliders).
  assert len(set(stored_ts)) == len(stored_ts)
  chat = _load_chat()
  assert len(chat["pending_messages"]) == 6
  # Cancel one and promote the queued follow-ups concurrently — neither loses
  # the cancellation nor a queued send.
  cancel_ts = stored_ts[3]
  cf = actor.submit(
    CancelPending(chat_id="c1", run_token="rt1", cid=results[3]["stored"]["cid"])
  )
  pf = actor.submit(PromotePending(chat_id="c1", run_token="rt1"))
  _await(cf)
  promoted = _await(pf)
  assert promoted["promoted"] is not None
  chat = _load_chat()
  remaining_ts = [m["ts"] for m in chat["pending_messages"]]
  assert cancel_ts not in remaining_ts
  assert chat["pending_messages"] == []
  assert "m0" in promoted["promoted"]["content"]
  assert "m3" not in promoted["promoted"]["content"]


def test_update_pending_preserves_non_text_fields(actor):
  """UpdatePending replaces only the matched row's text; identity, ordering,
  and attachments on it and its neighbours are untouched."""
  _seed_chat(pending=[
    {
      "role": "user", "content": "before", "ts": 10, "cid": "c-edit",
      "position": 1, "attachments": [{"name": "notes.txt"}],
    },
    {"role": "user", "content": "next", "ts": 20, "cid": "c-next"},
  ])
  result = _await(actor.submit(UpdatePending(
    chat_id="c1", run_token="", cid="c-edit", content="after", owner_input=True,
  )))
  assert result["updated"] is True
  # The owner's edit is fresh owner input; everything else stays as it was.
  assert result["pending"][0].pop("_owner_input_at")
  assert result["pending"] == [
    {
      "role": "user", "content": "after", "ts": 10, "cid": "c-edit",
      "position": 1, "attachments": [{"name": "notes.txt"}],
    },
    {"role": "user", "content": "next", "ts": 20, "cid": "c-next"},
  ]


def test_update_pending_missing_cid_is_a_noop(actor):
  """Editing a cid no longer queued reports updated:False and rewrites nothing
  (the promote/cancel race the UI reconciles instead of assuming success)."""
  _seed_chat(pending=[
    {"role": "user", "content": "keep", "ts": 10, "cid": "c-keep"},
  ])
  result = _await(actor.submit(UpdatePending(
    chat_id="c1", run_token="", cid="c-gone", content="late",
  )))
  assert result["updated"] is False
  assert result["pending"] == [
    {"role": "user", "content": "keep", "ts": 10, "cid": "c-keep"},
  ]


def test_update_pending_same_text_reports_present_without_change(actor):
  """Editing a queued row to its current text still reports it present
  (updated:True) and returns the row byte-for-byte unchanged, so an idempotent
  retry is a no-op rather than a phantom 'gone'."""
  seeded = {
    "role": "user", "content": "same", "ts": 10, "cid": "c-same", "position": 1,
  }
  _seed_chat(pending=[dict(seeded)])
  result = _await(actor.submit(UpdatePending(
    chat_id="c1", run_token="", cid="c-same", content="same",
  )))
  assert result["updated"] is True
  assert result["pending"] == [seeded]


# -- cid identity: dedup + idempotency ------------------------------------
def test_append_pending_duplicate_cid_is_idempotent(actor):
  """A retried queue POST carries the SAME cid; the writer returns the
  existing row and appends no twin (cid is untrusted, never a duplicate)."""
  _seed_chat(messages=[{"role": "user", "content": "hi", "ts": 1}])
  first = _await(actor.submit(
    AppendPending(
      chat_id="c1", run_token="",
      user_msg={"role": "user", "content": "queued", "ts": 10, "cid": "c-dup"},
    )
  ))
  second = _await(actor.submit(
    AppendPending(
      chat_id="c1", run_token="",
      user_msg={"role": "user", "content": "queued", "ts": 99, "cid": "c-dup"},
    )
  ))
  # The second append is a no-op that returns the already-stored row.
  assert first["stored"]["cid"] == "c-dup"
  assert second["stored"]["ts"] == first["stored"]["ts"]
  chat = _load_chat()
  assert [m["cid"] for m in chat["pending_messages"]] == ["c-dup"]


def test_writer_stamps_missing_cid_before_pending_persistence(actor):
  """The actor is the invariant boundary for non-HTTP producers too."""
  _seed_chat(messages=[{"role": "user", "content": "hi", "ts": 1}])
  result = _await(actor.submit(
    AppendPending(
      chat_id="c1", run_token="",
      user_msg={"role": "user", "content": "queued", "ts": 10},
    )
  ))
  cid = result["stored"]["cid"]
  assert cid.startswith("server-")
  assert _load_chat()["pending_messages"][0]["cid"] == cid


def test_steered_dedup_by_cid_drops_redelivery_keeps_distinct(actor):
  """AppendSteeredUserMessage dedups by cid: a re-delivered row (same cid)
  is dropped, while two genuinely distinct sends with IDENTICAL text (distinct
  cids) both persist — the case the old (ts,content) key could false-merge."""
  _seed_chat(messages=[{"role": "user", "content": "Q1", "ts": 1}])
  # Two distinct sends, identical text, distinct cids — both must land.
  res = _await(actor.submit(
    AppendSteeredUserMessage(
      chat_id="c1", run_token="",
      user_msgs=[
        {"role": "user", "content": "same text", "ts": 10, "cid": "c-a"},
        {"role": "user", "content": "same text", "ts": 11, "cid": "c-b"},
      ],
    )
  ))
  assert [m["cid"] for m in res["stored_messages"]] == ["c-a", "c-b"]
  assert [m["provider_batch"] for m in res["stored_messages"]] == [
    {"id": "c-a", "index": 0, "count": 2},
    {"id": "c-a", "index": 1, "count": 2},
  ]
  # A re-delivery of c-a (same cid) is dropped — no durable twin.
  res2 = _await(actor.submit(
    AppendSteeredUserMessage(
      chat_id="c1", run_token="",
      user_msgs=[
        {"role": "user", "content": "same text", "ts": 12, "cid": "c-a"},
      ],
    )
  ))
  assert res2["stored_messages"] == []
  chat = _load_chat()
  user_cids = [m.get("cid") for m in chat["messages"] if m["role"] == "user"]
  # The seeded Q1 row (no cid) plus the two distinct steered rows — the
  # re-delivery of c-a produced no third row.
  assert user_cids == [None, "c-a", "c-b"]


def _pending_revision(chat_id="c1"):
  db = SessionLocal()
  try:
    return db.get(models.Chat, chat_id).pending_revision
  finally:
    db.close()


def test_every_queue_mutation_advances_the_revision_it_reports(actor):
  """Each committed queue change advances `pending_revision` by exactly one in
  the same commit, and a command that reports a queue reports that revision.
  A command that changes nothing leaves it alone."""
  _seed_chat(messages=[{"role": "user", "content": "hi", "ts": 1}])
  assert _pending_revision() == 0

  for index, cid in enumerate(("c-a", "c-b", "c-c", "c-d")):
    _await(actor.submit(AppendPending(
      chat_id="c1", run_token="",
      user_msg={"role": "user", "content": cid, "ts": 10 + index, "cid": cid},
      owner_input=True,
    )))
  assert _pending_revision() == 4

  edited = _await(actor.submit(UpdatePending(
    chat_id="c1", run_token="", cid="c-a", content="edited", owner_input=True,
  )))
  assert edited["pending_revision"] == _pending_revision() == 5
  same = _await(actor.submit(UpdatePending(
    chat_id="c1", run_token="", cid="c-a", content="edited", owner_input=True,
  )))
  assert same["pending_revision"] == _pending_revision() == 5

  cancelled = _await(actor.submit(CancelPending(chat_id="c1", run_token="", cid="c-b")))
  assert cancelled["pending_revision"] == _pending_revision() == 6
  missing = _await(actor.submit(CancelPending(chat_id="c1", run_token="", cid="c-b")))
  assert missing["pending_revision"] == _pending_revision() == 6

  steered = _await(actor.submit(AppendSteeredUserMessage(
    chat_id="c1", run_token="",
    user_msgs=[{"role": "user", "content": "c-c", "ts": 12, "cid": "c-c"}],
    consume_pending_cids=["c-c"],
  )))
  assert steered["pending_revision"] == _pending_revision() == 7
  assert [row["cid"] for row in steered["pending"]] == ["c-a", "c-d"]

  assert _await(actor.submit(HoldPending(chat_id="c1", run_token=""))) == {"held": 2}
  assert _pending_revision() == 8
  assert _await(actor.submit(HoldPending(chat_id="c1", run_token=""))) == {"held": 2}
  assert _pending_revision() == 8
  assert _await(actor.submit(ReleaseHeld(chat_id="c1", run_token=""))) == {"released": 2}
  assert _pending_revision() == 9

  promoted = _await(actor.submit(PromotePending(chat_id="c1", run_token="rt1")))
  assert promoted["promoted"]["_consumed_cids"] == ["c-a", "c-d"]
  assert promoted["promoted"]["_pending_revision"] == _pending_revision() == 10
  assert _load_chat()["pending_messages"] == []


# -- 7. StartTurn atomic --------------------------------------------------
def test_start_turn_is_atomic(actor):
  """StartTurn appends the user message, sets the title + provider on the
  first message, and marks the run — one commit, all-or-nothing."""
  _seed_chat(messages=[], session_id="sess-x")
  fut = actor.submit(
    StartTurn(
      chat_id="c1",
      run_token="rt1",
      user_msg={"role": "user", "content": "build me a todo app", "ts": 5},
      title_source="build me a todo app",
      default_provider="codex",
    )
  )
  result = _await(fut)
  assert result["session_id"] == "sess-x"
  assert result["provider"] == "codex"
  # History entries are schemas.ChatMessage, exactly as the production
  # initial-send path builds them — run_chat consumes `.content`, so a raw
  # dict (no `.content` attribute) would break attribute access.
  assert isinstance(result["history"][-1], schemas.ChatMessage)
  assert result["history"][-1].content == "build me a todo app"
  chat = _load_chat()
  assert chat["messages"][-1]["content"] == "build me a todo app"
  assert chat["messages"][-1]["cid"].startswith("server-")
  assert chat["title"] == "build me a todo app"
  assert chat["provider"] == "codex"
  assert chat["running_status"] == "running"
  assert chat["running_started_at"] is not None
  assert chat["active_assistant_message_id"] == "rt1"


def test_start_turn_keeps_a_useful_first_message_title_preview(actor):
  """The drawer fallback keeps 80 characters while the agent name is pending."""
  first_message = (
    "Explain how the chat drawer derives a temporary title from the opening "
    "message before a summary is available"
  )
  _seed_chat(messages=[])

  _await(actor.submit(
    StartTurn(
      chat_id="c1",
      run_token="rt-title-preview",
      user_msg={"role": "user", "content": first_message, "ts": 5},
      title_source=first_message,
    )
  ))

  assert _load_chat()["title"] == first_message[:80]


def test_start_turn_strips_goal_control_syntax_from_title_preview(actor):
  """A long-running Goal gets a useful drawer name before its first summary."""
  objective = (
    "Review every finished local change and prepare the safe contribution "
    "without losing any owner work"
  )
  _seed_chat(messages=[])

  _await(actor.submit(
    StartTurn(
      chat_id="c1",
      run_token="rt-goal-title-preview",
      user_msg={"role": "user", "content": f"/goal {objective}", "ts": 5},
      title_source=f"/goal {objective}",
    )
  ))

  assert _load_chat()["title"] == objective[:80]


def test_start_turn_preserves_an_owner_title_before_the_first_message(actor):
  _seed_chat(messages=[], title="My chosen title", title_locked=True)

  _await(actor.submit(StartTurn(
    chat_id="c1",
    run_token="rt-owner-title",
    user_msg={"role": "user", "content": "First message", "ts": 5},
    title_source="First message",
  )))

  chat = _load_chat()
  assert chat["title"] == "My chosen title"
  assert chat["title_locked"] is True


def test_start_turn_retry_after_completion_is_idempotent(actor):
  """A lost response retried after the run settled must not wake the agent."""
  original = {
    "role": "user", "content": "build it", "ts": 5, "cid": "cid-stable",
  }
  _seed_chat(
    messages=[original],
    session_id="sess-x",
    pending_question_id="later-question",
  )

  result = _await(actor.submit(
    StartTurn(
      chat_id="c1",
      run_token="retry-run",
      user_msg={
        "role": "user", "content": "build it", "ts": 99,
        "cid": "cid-stable",
      },
      title_source="build it",
      default_provider="codex",
    )
  ))

  assert result["duplicate"] is True
  assert result["duplicate_location"] == "transcript"
  assert result["message"] == original
  chat = _load_chat()
  assert chat["messages"] == [original]
  assert chat["pending_question_id"] == "later-question"
  assert chat["running_status"] is None
  assert chat["running_started_at"] is None
  assert _load_run("retry-run") is None


def test_start_turn_retry_of_a_queued_cid_reports_the_queue_revision(actor):
  """A lost reply retried as StartTurn while its row is still queued is
  acknowledged at the revision of the queue that holds it."""
  _seed_chat(messages=[{"role": "user", "content": "hi", "ts": 1}])
  _await(actor.submit(AppendPending(
    chat_id="c1", run_token="",
    user_msg={"role": "user", "content": "queued", "ts": 10, "cid": "c-queued"},
  )))
  result = _await(actor.submit(StartTurn(
    chat_id="c1", run_token="retry-run",
    user_msg={"role": "user", "content": "queued", "ts": 99, "cid": "c-queued"},
    title_source="queued", default_provider="codex",
  )))
  assert result["duplicate"] is True
  assert result["duplicate_location"] == "pending"
  assert result["pending_revision"] == _pending_revision() == 1
  assert _load_run("retry-run") is None


def test_start_turn_does_not_bypass_pending_owner_question(actor):
  question = _question_msg("owner-decision", content="Choose a direction.")
  _seed_chat(
    messages=[question],
    pending_question_id="owner-decision",
  )

  result = _await(actor.submit(StartTurn(
    chat_id="c1",
    run_token="blocked-run",
    user_msg={"role": "user", "content": "Continue automatically", "ts": 5},
    title_source="Continue automatically",
    default_provider="codex",
  )))

  assert result == StartTurnBlockedByPendingQuestion("owner-decision")
  chat = _load_chat()
  assert chat["messages"] == [question]
  assert chat["pending_question_id"] == "owner-decision"
  assert chat["live_assistant"] is None
  assert chat["running_status"] is None
  assert _load_run("blocked-run") is None


def test_promote_pending_does_not_bypass_pending_owner_question(actor):
  question = _question_msg("owner-decision", content="Choose a direction.")
  queued = [{
    "role": "user",
    "content": "<wait_result>checks completed</wait_result>",
    "hidden": True,
    "ts": 5,
    "cid": "wait-result",
  }]
  _seed_chat(
    messages=[question],
    pending=queued,
    pending_question_id="owner-decision",
  )

  result = _await(actor.submit(PromotePending(
    chat_id="c1",
    run_token="blocked-promotion",
  )))

  assert result == PromotePendingBlocked("question", question_id="owner-decision")
  chat = _load_chat()
  assert chat["messages"] == [question]
  assert chat["pending_messages"] == queued
  assert chat["pending_question_id"] == "owner-decision"
  assert chat["live_assistant"] is None
  assert chat["running_status"] is None
  assert _load_run("blocked-promotion") is None


def test_answering_owner_question_releases_pending_promotion(actor):
  """The owner barrier is monotonic but not sticky after a saved answer."""
  question = _question_msg("owner-decision", content="Choose a direction.")
  queued = [{
    "role": "user",
    "content": "<wait_result>checks completed</wait_result>",
    "hidden": True,
    "ts": 5,
    "cid": "wait-result",
  }]
  _seed_chat(
    messages=[question],
    pending=queued,
    pending_question_id="owner-decision",
    active_assistant_message_id="assistant-owner-decision",
  )

  assert _await(actor.submit(AnswerQuestion(
    chat_id="c1",
    run_token="",
    question_id="owner-decision",
    answers={"Choose a direction.": "Continue"},
  ))) is True
  answered = _load_chat()
  assert answered["pending_question_id"] is None
  assert (
    answered["active_assistant_message_id"]
    == "assistant-owner-decision"
  )
  promoted = _await(actor.submit(PromotePending(
    chat_id="c1",
    run_token="released-promotion",
  )))

  assert promoted["promoted"]["cid"] == "wait-result"
  chat = _load_chat()
  assert chat["messages"][0]["blocks"][0]["answers"] == {
    "Choose a direction.": "Continue",
  }
  assert chat["pending_question_id"] is None
  assert chat["pending_messages"] == []
  assert chat["running_status"] == "running"
  assert chat["active_assistant_message_id"] == "released-promotion"
  assert _load_run("released-promotion")["status"] == "running"


def test_persist_session_id_updates_chat_without_touching_transcript(actor):
  """Provider session ids are persisted before terminal turn completion."""
  _seed_chat(
    messages=[{"role": "user", "content": "hi", "ts": 1}],
    session_id=None,
  )
  result = _await(actor.submit(
    PersistSessionId(chat_id="c1", session_id="thread-early")
  ))
  assert result is True
  chat = _load_chat()
  assert chat["session_id"] == "thread-early"
  assert chat["messages"] == [{"role": "user", "content": "hi", "ts": 1}]
  assert chat["running_status"] is None


# -- 8. PromotePending collapses queued follow-ups ------------------------
def test_promote_pending_collapses_all_followups(actor):
  """PromotePending stores queued follow-ups as separate transcript rows;
  promoted.content stays the combined provider-facing continuation."""
  _seed_chat(
    messages=[{"role": "user", "content": "hi", "ts": 1}],
    pending=[
      {"role": "user", "content": "first", "ts": 10},
      {"role": "user", "content": "second", "ts": 11},
    ],
  )
  result = _await(actor.submit(PromotePending(chat_id="c1", run_token="rt1")))
  assert result["promoted"]["content"] == "first\nsecond"
  assert result["promoted"]["ts"] == 10
  chat = _load_chat()
  assert [m["content"] for m in chat["messages"][-2:]] == ["first", "second"]
  first_batch, second_batch = [
    m["provider_batch"] for m in chat["messages"][-2:]
  ]
  assert first_batch == {
    "id": chat["messages"][-2]["cid"], "index": 0, "count": 2,
  }
  assert second_batch == {
    "id": first_batch["id"], "index": 1, "count": 2,
  }
  assert chat["pending_messages"] == []
  assert chat["running_status"] == "running"
  assert chat["active_assistant_message_id"] == "rt1"


def test_promote_pending_names_a_new_chat_recovered_from_the_queue(actor):
  """A first send queued across restart keeps StartTurn's naming contract."""
  _seed_chat(
    messages=[],
    pending=[{
      "role": "user",
      "content": "Fix steering after restart",
      "ts": 10,
      "cid": "queued-first",
    }],
    title="New chat",
  )

  _await(actor.submit(PromotePending(chat_id="c1", run_token="rt1")))

  chat = _load_chat()
  assert chat["title"] == "Fix steering after restart"
  assert chat["messages"][0]["cid"] == "queued-first"


def test_promote_pending_preserves_an_owner_title_on_a_new_chat(actor):
  _seed_chat(
    messages=[],
    pending=[{
      "role": "user",
      "content": "First message",
      "ts": 10,
      "cid": "queued-first",
    }],
    title="My chosen title",
    title_locked=True,
  )

  _await(actor.submit(PromotePending(chat_id="c1", run_token="rt1")))

  chat = _load_chat()
  assert chat["title"] == "My chosen title"
  assert chat["title_locked"] is True


def test_promote_pending_stops_collapse_at_hidden_boundary(actor):
  """Visible and hidden queued prompts must not be folded together."""
  _seed_chat(
    messages=[{"role": "user", "content": "hi", "ts": 1}],
    pending=[
      {"role": "user", "content": "visible", "ts": 10, "cid": "legacy-10"},
      {"role": "user", "content": "secret reminder", "ts": 11, "hidden": True,
       "cid": "legacy-11"},
      {"role": "user", "content": "next visible", "ts": 12, "cid": "legacy-12"},
    ],
  )

  result = _await(actor.submit(PromotePending(chat_id="c1", run_token="rt1")))

  assert result["promoted"]["content"] == "visible"
  assert result["promoted"]["_consumed_cids"] == ["legacy-10"]
  assert "hidden" not in result["promoted"]
  chat = _load_chat()
  assert chat["messages"][-1]["content"] == "visible"
  assert [m["content"] for m in chat["pending_messages"]] == [
    "secret reminder",
    "next visible",
  ]

  result = _await(actor.submit(PromotePending(chat_id="c1", run_token="rt2")))

  assert result["promoted"]["content"] == "secret reminder"
  assert result["promoted"]["hidden"] is True
  assert result["promoted"]["_consumed_cids"] == ["legacy-11"]
  chat = _load_chat()
  assert chat["messages"][-1]["content"] == "secret reminder"
  assert chat["messages"][-1]["hidden"] is True
  assert [m["content"] for m in chat["pending_messages"]] == ["next visible"]


def test_promote_pending_hidden_head_does_not_hide_visible_followup(actor):
  """A hidden head promotes alone so the visible follow-up stays visible."""
  _seed_chat(
    messages=[{"role": "user", "content": "hi", "ts": 1}],
    pending=[
      {"role": "user", "content": "secret reminder", "ts": 10, "hidden": True,
       "cid": "legacy-10"},
      {"role": "user", "content": "visible", "ts": 11, "cid": "legacy-11"},
    ],
  )

  result = _await(actor.submit(PromotePending(chat_id="c1", run_token="rt1")))

  assert result["promoted"]["content"] == "secret reminder"
  assert result["promoted"]["hidden"] is True
  assert result["promoted"]["_consumed_cids"] == ["legacy-10"]
  chat = _load_chat()
  assert chat["messages"][-1]["hidden"] is True
  assert chat["pending_messages"] == [
    {"role": "user", "content": "visible", "ts": 11, "cid": "legacy-11"},
  ]


def test_promote_pending_uses_first_queued_actor_for_run_attribution(actor):
  """Collapsed queued turns inherit the first queued message's actor.

  An owner follow-up in an app-owned chat carries no app id; an app follow-up
  carries its app id.  The metadata is consumed into ChatRun and must not leak
  into the promoted transcript message.
  """
  app_id = _seed_app()
  _seed_chat(
    messages=[{"role": "user", "content": "hi", "ts": 1}],
    pending=[
      {
        "role": "user",
        "content": "from app",
        "ts": 10,
        "cid": "legacy-10",
        "_initiated_by_app_id": app_id,
      },
      {
        "role": "user",
        "content": "also queued",
        "ts": 11,
        "cid": "legacy-11",
        "_owner_authored": True,
      },
    ],
  )
  result = _await(actor.submit(PromotePending(chat_id="c1", run_token="rt1")))
  assert result["promoted"]["content"] == "from app\nalso queued"
  assert result["promoted"]["_consumed_cids"] == ["legacy-10", "legacy-11"]
  assert "_initiated_by_app_id" not in result["promoted"]
  assert "_owner_authored" not in result["promoted"]
  chat = _load_chat()
  assert "_initiated_by_app_id" not in chat["messages"][-1]
  assert "_owner_authored" not in chat["messages"][-1]
  assert "_consumed_cids" not in chat["messages"][-1]
  run = _load_run("rt1")
  assert run["initiated_by_app_id"] == app_id


def test_promote_pending_empty_queue_is_noop(actor):
  """Promoting an empty queue returns promoted=None and leaves the row."""
  _seed_chat(messages=[{"role": "user", "content": "hi", "ts": 1}], pending=[])
  result = _await(actor.submit(PromotePending(chat_id="c1", run_token="rt1")))
  assert result["promoted"] is None
  chat = _load_chat()
  assert chat["messages"] == [{"role": "user", "content": "hi", "ts": 1}]


# -- BLOCKING 1: history entries are schemas.ChatMessage ------------------
def test_promote_pending_history_entries_are_chat_messages(actor):
  """PromotePending's returned history is built from schemas.ChatMessage,
  exactly like chat_queue.promote_pending_messages_locked. run_chat consumes
  `messages[-1].content` (attribute access); a raw dict has no `.content`
  attribute, so the history MUST carry ChatMessage objects."""
  _seed_chat(
    messages=[{"role": "user", "content": "hi", "ts": 1}],
    pending=[{"role": "user", "content": "next turn", "ts": 10}],
  )
  result = _await(actor.submit(PromotePending(chat_id="c1", run_token="rt1")))
  assert result["promoted"]["content"] == "next turn"
  history = result["history"]
  assert history, "promoted turn must carry a non-empty history"
  assert all(isinstance(m, schemas.ChatMessage) for m in history)
  # The promoted message is the last history entry the runner sends.
  assert history[-1].role == "user"
  assert history[-1].content == "next turn"


def test_promote_pending_malformed_entry_raises_and_leaves_queue_intact(actor):
  """A transcript entry whose `content` is not a string must NOT silently
  consume the pending turn. Built as schemas.ChatMessage it raises
  ValidationError inside `_promote_pending`, which now RAISES `_PersistFailed`
  (it formerly returned promoted=None) so the turn-end drain maps it to
  FAILED_LEAVE_MARKER — the run marker is LEFT set and the queue stays intact
  for reconciliation / next-POST self-heal. Returning promoted=None was
  indistinguishable from an EMPTY queue, so drain_and_release cleared the
  marker + forgot the chat while the malformed message remained (claiming
  EMPTY_TERMINAL_CLEARED while work remained). The marker-left half is proven
  end-to-end in test_terminal_completion.py
  ::test_malformed_pending_head_leaves_marker_then_reconcile_repairs.

  The CORE invariant this test has always protected is UNCHANGED: the pending
  message is never consumed by a malformed promote.
  """
  from app.chat_writer import _PersistFailed

  # `content` is a dict, not a string: a real dict (so `.get` works) but
  # ChatMessage(content={...}) raises ValidationError. The defensive
  # `or ""` does NOT coerce it because the dict is truthy.
  _seed_chat(
    messages=[{"role": "user", "content": {"nested": "not a string"}, "ts": 1}],
    pending=[{"role": "user", "content": "should survive", "ts": 10}],
  )
  with pytest.raises(_PersistFailed):
    _await(actor.submit(PromotePending(chat_id="c1", run_token="rt1")))
  # The malformed head was NOT consumed: the queue is intact for retry.
  chat = _load_chat()
  assert [m.get("content") for m in chat["pending_messages"]] == [
    "should survive"
  ]


def test_start_turn_history_entries_are_chat_messages(actor):
  """StartTurn's returned history is schemas.ChatMessage objects, so the
  runner's `messages[-1].content` works on the initial send too."""
  _seed_chat(messages=[{"role": "user", "content": "earlier", "ts": 1}])
  result = _await(
    actor.submit(
      StartTurn(
        chat_id="c1",
        run_token="rt1",
        user_msg={"role": "user", "content": "new send", "ts": 2},
        title_source="new send",
      )
    )
  )
  history = result["history"]
  assert all(isinstance(m, schemas.ChatMessage) for m in history)
  assert history[0].content == "earlier"
  assert history[-1].content == "new send"


# -- 9. DB-error session-recreate -----------------------------------------
def test_db_error_recreates_session_and_keeps_serving():
  """A non-transient SQLAlchemyError that poisons the session (NOT a transient
  OperationalError, which the persist helpers swallow as a dropped write)
  fails that ack, recreates the session, and the actor keeps serving."""
  from sqlalchemy.exc import InvalidRequestError

  class _FlakySession:
    """One real session that raises a session-poisoning SQLAlchemyError on the
    first commit, then delegates to a fresh real session on recreate."""

    instances = []

    def __init__(self):
      self._db = SessionLocal()
      self._fail_next_commit = len(_FlakySession.instances) == 0
      _FlakySession.instances.append(self)

    def expire_all(self):
      self._db.expire_all()

    @property
    def info(self):
      return self._db.info

    def get_bind(self, *a, **k):
      return self._db.get_bind(*a, **k)

    def connection(self, *a, **k):
      return self._db.connection(*a, **k)

    def execute(self, *a, **k):
      return self._db.execute(*a, **k)
    def query(self, *a, **k):
      return self._db.query(*a, **k)
    def get(self, *a, **k):
      return self._db.get(*a, **k)
    def add(self, *a, **k):
      return self._db.add(*a, **k)
    def flush(self, *a, **k):
      return self._db.flush(*a, **k)

    def commit(self):
      if self._fail_next_commit:
        self._fail_next_commit = False
        raise InvalidRequestError("session is in a broken state")
      self._db.commit()

    def rollback(self):
      self._db.rollback()

    def close(self):
      self._db.close()

  _FlakySession.instances = []
  _seed_chat(messages=[{"role": "user", "content": "hi", "ts": 1}], pending=[])
  a = ChatWriterActor(session_factory=_FlakySession)
  a.start()
  try:
    # First command's commit raises SQLAlchemyError -> ack fails, recreate.
    bad = a.submit(
      AppendPending(
        chat_id="c1",
        run_token="rt1",
        user_msg={"role": "user", "content": "boom", "ts": 100},
      )
    )
    with pytest.raises(Exception):
      _await(bad)
    # The actor recreated its session; the next command commits cleanly.
    good = a.submit(
      AppendPending(
        chat_id="c1",
        run_token="rt1",
        user_msg={"role": "user", "content": "ok", "ts": 101},
      )
    )
    res = _await(good)
    assert res["stored"]["content"] == "ok"
    assert len(_FlakySession.instances) == 2  # recreated exactly once
  finally:
    a.stop(timeout=5)


# -- 10. fatal fails callers ----------------------------------------------
def test_fatal_actor_fails_callers():
  """When session recreation itself fails, the actor goes fatal and every
  outstanding + future ack raises (never hangs)."""
  from sqlalchemy.exc import InvalidRequestError

  class _SessionThenBoom:
    """First construction yields a session whose commit raises a session-
    poisoning SQLAlchemyError; the recreate construction raises, taking the
    actor fatal."""

    calls = 0

    def __init__(self):
      _SessionThenBoom.calls += 1
      if _SessionThenBoom.calls >= 2:
        raise RuntimeError("cannot reopen session")
      self._db = SessionLocal()

    def expire_all(self):
      self._db.expire_all()

    @property
    def info(self):
      return self._db.info

    def get_bind(self, *a, **k):
      return self._db.get_bind(*a, **k)

    def connection(self, *a, **k):
      return self._db.connection(*a, **k)

    def execute(self, *a, **k):
      return self._db.execute(*a, **k)
    def query(self, *a, **k):
      return self._db.query(*a, **k)
    def get(self, *a, **k):
      return self._db.get(*a, **k)
    def add(self, *a, **k):
      return self._db.add(*a, **k)
    def flush(self, *a, **k):
      return self._db.flush(*a, **k)

    def commit(self):
      raise InvalidRequestError("session is in a broken state")

    def rollback(self):
      self._db.rollback()

    def close(self):
      self._db.close()

  _SessionThenBoom.calls = 0
  _seed_chat(messages=[{"role": "user", "content": "hi", "ts": 1}], pending=[])
  a = ChatWriterActor(session_factory=_SessionThenBoom)
  a.start()
  try:
    bad = a.submit(
      AppendPending(
        chat_id="c1",
        run_token="rt1",
        user_msg={"role": "user", "content": "x", "ts": 1},
      )
    )
    with pytest.raises(Exception):
      _await(bad)
    # The actor is fatal now: any later submit fails fast.
    after = a.submit(Barrier())
    with pytest.raises(RuntimeError):
      _await(after)
  finally:
    a.stop(timeout=5)


# -- 11. legacy answer broad-fence ----------------------------------------
def test_legacy_answer_without_question_id_broad_fences_other_tokens(actor):
  """A legacy /question-answers AnswerQuestion has NO live run_token, so the
  exact-key fence cannot reach a snapshot pending under the streaming token.
  The tokenless answer must broad-fence by chat_id — invalidating EVERY
  pending snapshot for the chat across all run_tokens — or a stale snapshot
  under the streaming token clobbers the answer after it commits.

  Distinct keys are the point: the snapshot is under the streaming token
  'rt-stream'; the legacy answer carries no token. The exact-key fence would
  miss 'rt-stream'; the broad fence catches it."""
  _seed_chat(messages=[{"role": "user", "content": "hi", "ts": 1}])
  # Persist a question card under the streaming token.
  _await(
    actor.submit(
      QuestionCommit(
        chat_id="c1",
        run_token="rt-stream",
        snapshot=_assistant_msg(
          [{
            "type": "question",
            "question_id": "q-legacy-answer",
            "questions": [{"question": "Color?"}],
          }]
        ),
      )
    )
  )
  # Queue a stale snapshot under the STREAMING token (a different key from the
  # tokenless answer), then submit the legacy answer with no run_token.
  actor.pause_for_test()
  stale = actor.submit(
    PersistTranscript(
      chat_id="c1",
      run_token="rt-stream",
      snapshot=_assistant_msg(
        # No answers — this is the snapshot that would WIPE the answer.
        [{"type": "question", "questions": [{"question": "Color?"}]}]
      ),
    )
  )
  fut = actor.submit(
    AnswerQuestion(
      chat_id="c1", run_token="", question_id=None, answers={"a": "Blue"}
    )
  )
  actor.resume_for_test()
  assert _await(fut) is True
  # The stale snapshot under rt-stream was broad-fenced on the answer's
  # submit: its ack resolves to None (accepted, then dropped), it never
  # commits.
  assert _await(stale) is None
  _await(actor.submit(Barrier()))
  chat = _load_chat()
  block = chat["messages"][-1]["blocks"][0]
  # The answer survived: the fenced stale snapshot did not wipe it.
  assert block["answers"] == {"a": "Blue"}


def test_answer_question_no_block_raises(actor):
  """AnswerQuestion against a transcript with no question block raises (so the
  route returns 503 and keeps the pending question for retry)."""
  _seed_chat(
    messages=[
      {"role": "user", "content": "hi", "ts": 1},
      _assistant_msg([{"type": "text", "content": "no question here"}]),
    ]
  )
  fut = actor.submit(
    AnswerQuestion(
      chat_id="c1", run_token="rt1", question_id="missing", answers={"a": "b"}
    )
  )
  with pytest.raises(_PersistFailed, match="^AnswerQuestion: no matching question block$"):
    _await(fut)
  assert fut.done() and not fut.cancelled()
  assert _await(actor.submit(Barrier())) is None


def test_competing_exact_card_answers_cannot_overwrite_winner(actor):
  """Agent route checks may race, so the serialized writer owns settlement."""
  from app.questions import AnswerConflict

  _seed_chat(
    messages=[_question_msg("q-race")],
    pending_question_id="q-race",
  )
  actor.pause_for_test()
  first = actor.submit(AnswerQuestion(
    chat_id="c1",
    question_id="q-race",
    answers={"q-race": "Red"},
    legacy_save_only=True,
    require_exact_card=True,
  ))
  retry = actor.submit(AnswerQuestion(
    chat_id="c1",
    question_id="q-race",
    answers={"q-race": "Red"},
    legacy_save_only=True,
    require_exact_card=True,
  ))
  changed = actor.submit(AnswerQuestion(
    chat_id="c1",
    question_id="q-race",
    answers={"q-race": "Blue"},
    legacy_save_only=True,
    require_exact_card=True,
  ))
  actor.resume_for_test()

  assert _await(first) is True
  assert _await(retry) is True
  with pytest.raises(AnswerConflict):
    _await(changed)
  assert _load_chat()["messages"][-1]["blocks"][0]["answers"] == {
    "q-race": "Red",
  }


def test_recovered_answer_retires_old_assistant_before_continuation(actor):
  question = _question_msg(
    "q-recovered", message_id="assistant-before-recovery",
  )
  _seed_chat(
    messages=[{"role": "user", "content": "go", "ts": 1}, question],
    pending_question_id="q-recovered",
    active_assistant_message_id="assistant-before-recovery",
  )

  result = _await(actor.submit(AppendPending(
    chat_id="c1",
    user_msg={"role": "user", "content": "answer", "hidden": True, "ts": 3},
    answers={"q-recovered": "Blue"},
    question_id="q-recovered",
    front=True,
    require_answer_match=True,
  )))

  chat = _load_chat()
  assert result["stored"]["content"] == "answer"
  assert chat["messages"][-1]["blocks"][0]["answers"] == {
    "q-recovered": "Blue",
  }
  assert chat["pending_question_id"] is None
  assert chat["active_assistant_message_id"] is None
  assert chat["pending_messages"][0]["content"] == "answer"


# -- 12. stop-races-answer never resolves a cancelled future --------------
def test_stop_races_answer_never_resolves_cancelled_future(actor):
  """If the caller's ack future is cancelled before the answer commits (the
  Stop-races-answer window), the actor must not crash on the dead future and
  must still leave the DB consistent — the caller, seeing a cancelled future,
  declines to resolve the PendingQuestion."""
  _seed_chat(messages=[{"role": "user", "content": "hi", "ts": 1}])
  _await(
    actor.submit(
      QuestionCommit(
        chat_id="c1", run_token="rt1", snapshot=_question_msg("q1")
      )
    )
  )
  # Pause, submit the answer, cancel its ack before the consumer resolves it.
  actor.pause_for_test()
  ack = Future()
  cmd = AnswerQuestion(
    ack=ack,
    chat_id="c1",
    run_token="rt1",
    question_id="q1",
    answers={"q1": "Green"},
  )
  actor.submit(cmd)
  assert ack.cancel()  # caller (Stop) abandons the wait
  actor.resume_for_test()
  # The actor survives the cancelled ack (a no-op set), keeps serving.
  _await(actor.submit(Barrier()))
  # The answer still committed (the DB write is independent of the dead ack).
  chat = _load_chat()
  assert chat["messages"][-1]["blocks"][0]["answers"] == {"q1": "Green"}


# -- 13. session_id direct update survives a later transcript commit -------
def test_session_id_direct_update_survives_later_transcript_commit(actor):
  """session_id is an ALLOWED direct writer (it dirties only that column).
  The actor's expire_all before each command re-reads the row, so a later
  transcript commit through the actor does NOT clobber the directly-written
  session_id."""
  _seed_chat(messages=[{"role": "user", "content": "hi", "ts": 1}], session_id="old")
  # Simulate the loop-side direct session_id write (commits on its own session).
  side = SessionLocal()
  try:
    chat = side.query(models.Chat).filter(models.Chat.id == "c1").first()
    chat.session_id = "fresh-session"
    side.commit()
  finally:
    side.close()
  # Now the actor commits a transcript snapshot for the same chat.
  _await(
    actor.submit(
      Finalize(
        chat_id="c1",
        run_token="rt1",
        snapshot=_assistant_msg([{"type": "text", "content": "answer"}]),
      )
    )
  )
  chat = _load_chat()
  # The directly-written session_id is intact (expire_all re-read it).
  assert chat["session_id"] == "fresh-session"
  assert chat["messages"][-1]["blocks"][0]["content"] == "answer"


# -- 14. reconciliation works pre-startup ---------------------------------
def test_reconciliation_works_independent_of_actor():
  """reconcile_interrupted_chats runs BEFORE the actor exists (recovery must
  work when persistence is degraded). It must not need the writer and must
  resolve a stranded 'running' chat directly."""
  from datetime import UTC, datetime

  from app.chat import reconcile_interrupted_chats

  # A chat stranded mid-turn with a partial assistant block.
  db = SessionLocal()
  try:
    chat = create_chat(
      id="stranded",
      title="t",
      messages=[
        {"role": "user", "content": "go", "ts": 1},
        _assistant_msg(
          [{"type": "tool", "status": "running", "name": "x"}]
        ),
      ],
      pending_messages=[{"role": "user", "content": "queued", "ts": 2}],
    )
    db.add(chat)
    db.flush()
    db.add(models.ChatRun(
      id="rt-stranded",
      chat_id="stranded",
      status="running",
      provider="claude",
      started_at=datetime.now(UTC),
    ))
    db.commit()
    reconciled = reconcile_interrupted_chats(db)
  finally:
    db.close()
  assert "stranded" in reconciled
  chat = _load_chat("stranded")
  assert chat["running_status"] is None
  # The queue is PRESERVED across the restart (bug #2): clearing the marker
  # leaves the markerless-queue state that self-heals on the next send.
  assert [m["content"] for m in chat["pending_messages"]] == ["queued"]
  # The running tool block was force-completed and an error note appended.
  blocks = chat["messages"][-1]["blocks"]
  assert any(b.get("type") == "error" for b in blocks)
  assert all(
    b.get("status") != "running" for b in blocks if b.get("type") == "tool"
  )


# -- TEST-GAP cleanup: real-dispatch coverage -----------------------------
# These commands were imported but never actually dispatched against the real
# DB; assert each mutates the row (or no-ops correctly) as the production
# helper it replicates would.
OWNER = {"_owner_input_at": "2020-01-01T10:00:00+00:00"}


def test_hold_pending_keeps_owner_rows_and_drops_app_and_guest_rows(actor):
  """HoldPending (Stop / terminal-setup-error) deletes no owner text: each
  owner-typed row stays, held for the owner's next send. A row an app or a
  browser guest queued goes with the Stop, as that app or guest expects."""
  _seed_chat(
    messages=[{"role": "user", "content": "hi", "ts": 1}],
    pending=[
      {"role": "user", "content": "q1", "ts": 10, "cid": "c-q1", **OWNER},
      {"role": "user", "content": "app job", "ts": 11, "cid": "c-app",
       "_initiated_by_app_id": 7},
      {"role": "user", "content": "guest", "ts": 12, "cid": "c-guest",
       "_browser_grant_id": "grant-1", **OWNER},
      {"role": "user", "content": "q2", "ts": 13, "cid": "c-q2", **OWNER},
    ],
  )
  result = _await(actor.submit(HoldPending(chat_id="c1", run_token="rt1")))
  assert result == {"held": 2}
  chat = _load_chat()
  assert [(m["cid"], m["content"], m.get("held")) for m in chat["pending_messages"]] == [
    ("c-q1", "q1", True), ("c-q2", "q2", True),
  ]


def test_hold_pending_keeps_a_legacy_owner_row_without_an_input_stamp(actor):
  """Rows queued before owner input was stamped are the owner's: nothing
  positively marks them as another sender's, so Stop keeps them."""
  _seed_chat(
    messages=[{"role": "user", "content": "hi", "ts": 1}],
    pending=[{"role": "user", "content": "older owner row", "ts": 10, "cid": "legacy"}],
  )
  assert _await(actor.submit(HoldPending(chat_id="c1", run_token="rt1"))) == {"held": 1}
  assert [(m["cid"], m.get("held")) for m in _load_chat()["pending_messages"]] == [("legacy", True)]


def test_hold_pending_empty_queue_is_noop(actor):
  _seed_chat(messages=[{"role": "user", "content": "hi", "ts": 1}], pending=[])
  assert _await(actor.submit(HoldPending(chat_id="c1", run_token="rt1"))) == {"held": 0}
  assert _load_chat()["pending_messages"] == []


def test_finish_run_closes_durable_run_and_retires_assistant_owner(actor):
  from datetime import UTC, datetime

  cid = _seed_chat(
    messages=[{"role": "user", "content": "hi", "ts": 1}],
    active_assistant_message_id="rt1",
  )
  # Seed the run via a throwaway session.
  db = SessionLocal()
  try:
    db.add(models.ChatRun(
      id="rt1",
      chat_id=cid,
      status="running",
      provider="claude",
      started_at=datetime.now(UTC),
    ))
    db.commit()
  finally:
    db.close()
  result = _await(actor.submit(FinishRun(chat_id="c1", run_token="rt1")))
  assert result is None
  chat = _load_chat()
  assert chat["running_status"] is None
  assert chat["running_started_at"] is None
  assert chat["active_assistant_message_id"] is None


def test_interrupted_finish_preserves_parked_question_owner(actor):
  from datetime import UTC, datetime

  question = _question_msg(
    "owner-decision", message_id="assistant-owner-decision",
  )
  cid = _seed_chat(
    messages=[question],
    pending_question_id="owner-decision",
    active_assistant_message_id="assistant-owner-decision",
  )
  db = SessionLocal()
  try:
    db.add(models.ChatRun(
      id="rt-question",
      chat_id=cid,
      status="running",
      provider="claude",
      started_at=datetime.now(UTC),
    ))
    db.commit()
  finally:
    db.close()

  _await(actor.submit(FinishRun(
    chat_id=cid,
    run_token="rt-question",
    terminal_status="interrupted",
  )))

  chat = _load_chat(cid)
  assert chat["running_status"] is None
  assert chat["pending_question_id"] == "owner-decision"
  assert chat["active_assistant_message_id"] == "assistant-owner-decision"


def test_stale_finish_run_cannot_clear_successor_question(actor):
  """A delayed terminal command from run A cannot erase run B's marker."""
  _seed_chat(messages=[])
  _await(actor.submit(StartTurn(
    chat_id="c1",
    run_token="old-run",
    user_msg={"role": "user", "content": "old", "ts": 1, "cid": "old"},
    title_source="old",
  )))
  _await(actor.submit(StartTurn(
    chat_id="c1",
    run_token="new-run",
    user_msg={"role": "user", "content": "new", "ts": 2, "cid": "new"},
    title_source="new",
  )))
  _await(actor.submit(QuestionCommit(
    chat_id="c1",
    run_token="new-run",
    snapshot=_question_msg("new-question", message_id="new-run"),
  )))

  _await(actor.submit(FinishRun(
    chat_id="c1", run_token="old-run", terminal_status="completed",
  )))

  chat = _load_chat()
  assert chat["pending_question_id"] == "new-question"
  assert chat["active_assistant_message_id"] == "new-run"
  assert chat["running_status"] == "running"
  assert _load_run("old-run")["status"] == "interrupted"
  assert _load_run("new-run")["status"] == "running"

  _await(actor.submit(FinishRun(
    chat_id="c1", run_token="new-run", terminal_status="completed",
  )))
  chat = _load_chat()
  assert chat["pending_question_id"] is None
  assert chat["active_assistant_message_id"] is None


@pytest.mark.parametrize("terminal_status", ["interrupted", "failed"])
def test_stale_wedged_recovery_cannot_clobber_new_run(actor, terminal_status):
  """A delayed recovery for run A must not alter run B's marker or history."""
  _seed_chat(messages=[])
  _await(actor.submit(StartTurn(
    chat_id="c1",
    run_token="old-run",
    user_msg={"role": "user", "content": "old", "ts": 1, "cid": "old"},
    title_source="old",
  )))
  _await(actor.submit(StartTurn(
    chat_id="c1",
    run_token="new-run",
    user_msg={"role": "user", "content": "new", "ts": 2, "cid": "new"},
    title_source="new",
  )))

  result = _await(actor.submit(RecoverWedgedRun(
    chat_id="c1",
    run_token="old-run",
    terminal_status=terminal_status,
    interruption_block={
      "type": "error", "message": "old recovery", "resumable": True,
    },
  )))

  assert result is False
  chat = _load_chat()
  assert chat["running_status"] == "running"
  assert chat["active_assistant_message_id"] == "new-run"
  assert [message["content"] for message in chat["messages"]] == ["old", "new"]
  # StartTurn already retired the predecessor; a late recovery cannot rewrite it.
  assert _load_run("old-run")["status"] == "interrupted"
  assert _load_run("new-run")["status"] == "running"


def test_failed_wedged_recovery_commits_resumable_error_with_failed_run(actor):
  """Setup failure closes the child as failed with its Resume error atomically."""
  _seed_chat(messages=[], pending=[{"role": "user", "content": "later", "ts": 10}])
  _await(actor.submit(StartTurn(
    chat_id="c1", run_token="setup-run",
    user_msg={"role": "user", "content": "start", "ts": 1, "cid": "start"},
    title_source="start",
  )))
  assert _await(actor.submit(RecoverWedgedRun(
    chat_id="c1", run_token="setup-run", terminal_status="failed",
    interruption_block={
      "type": "error", "message": "Setup failed.", "resumable": True,
    },
  ))) is True

  chat = _load_chat()
  assert _load_run("setup-run")["status"] == "failed"
  assert chat["running_status"] is None
  assert chat["pending_messages"] == [{"role": "user", "content": "later", "ts": 10}]
  assert chat["messages"][-1]["blocks"][-1] == {
    "type": "error", "message": "Setup failed.", "resumable": True,
  }


def test_failed_wedged_recovery_rejects_invalid_error_without_closing_run(actor):
  _seed_chat(messages=[])
  _await(actor.submit(StartTurn(
    chat_id="c1", run_token="setup-run",
    user_msg={"role": "user", "content": "start", "ts": 1, "cid": "start"},
    title_source="start",
  )))
  with pytest.raises(Exception, match="requires an error block"):
    _await(actor.submit(RecoverWedgedRun(
      chat_id="c1", run_token="setup-run", terminal_status="failed",
      interruption_block={"type": "text", "content": "not an error"},
    )))
  assert _load_run("setup-run")["status"] == "running"
  assert len(_load_chat()["messages"]) == 1


def test_append_pending_bumps_colliding_ts(actor):
  """Two messages submitted with the SAME ts must not collide: AppendPending
  bumps the second so it is strictly greater (unique React keys client-side
  + unambiguous DELETE-by-ts). The actor serializes the RMW, so the bump is
  deterministic even under concurrency."""
  _seed_chat(messages=[{"role": "user", "content": "hi", "ts": 1}])
  first = _await(
    actor.submit(
      AppendPending(
        chat_id="c1",
        run_token="rt1",
        user_msg={"role": "user", "content": "a", "ts": 500},
      )
    )
  )
  second = _await(
    actor.submit(
      AppendPending(
        chat_id="c1",
        run_token="rt1",
        user_msg={"role": "user", "content": "b", "ts": 500},
      )
    )
  )
  assert first["stored"]["ts"] == 500
  # The colliding ts was bumped strictly above the existing max.
  assert second["stored"]["ts"] > first["stored"]["ts"]
  chat = _load_chat()
  ts_values = [m["ts"] for m in chat["pending_messages"]]
  assert len(set(ts_values)) == len(ts_values)  # all unique


def test_persist_error_writes_error_snapshot_to_row(actor):
  """PersistError commits the error-state snapshot as the chat's last
  assistant message — a real DB mutation, fire-and-forget (acks without
  raising)."""
  _seed_chat(
    messages=[
      {"role": "user", "content": "hi", "ts": 1},
      _assistant_msg([{"type": "text", "content": "partial"}]),
    ]
  )
  fut = actor.submit(
    PersistError(
      chat_id="c1",
      run_token="rt1",
      snapshot=_assistant_msg(
        [
          {"type": "text", "content": "partial"},
          {"type": "error", "content": "provider error"},
        ]
      ),
    )
  )
  assert _await(fut) is True
  chat = _load_chat()
  blocks = chat["live_assistant"]["blocks"]
  assert any(
    b.get("type") == "error" and b.get("content") == "provider error"
    for b in blocks
  )


# -- HoldPending leaves machine-owned hidden carriers as they were -------
def test_hold_pending_leaves_hidden_carriers_unheld_and_drops_helper_results(actor):
  """A hidden carrier (e.g. a wait result parked behind an open question card)
  keeps its own delivery semantics and is never turned into held owner text;
  a queued helper result goes with Stop as before."""
  _seed_chat(
    pending=[
      {"role": "user", "content": "owner typed this", "ts": 1, "cid": "owner-1", **OWNER},
      {
        "role": "user", "content": "<wait_result>...</wait_result>",
        "ts": 2, "cid": "wait-result-abc", "hidden": True,
        "kind": "wait_result",
      },
      {
        "role": "user", "content": "<helper result>", "ts": 3,
        "cid": "delegation-result-1", "hidden": True, "kind": "delegation_result",
      },
    ],
  )
  result = _await(actor.submit(HoldPending(chat_id="c1", run_token="")))
  assert result == {"held": 1}
  remaining = _load_chat()["pending_messages"]
  assert [(m["cid"], m.get("held")) for m in remaining] == [
    ("owner-1", True), ("wait-result-abc", None),
  ]


def test_promote_pending_skips_held_rows_until_the_owner_releases_them(actor):
  """No automatic promotion (turn-end drain, idle sweep, machine wake) starts
  rows a Stop held; the queue stays exactly as it was."""
  _seed_chat(
    messages=[{"role": "user", "content": "hi", "ts": 1}],
    pending=[
      {"role": "user", "content": "first", "ts": 10, "cid": "a", "held": True, **OWNER},
      {"role": "user", "content": "second", "ts": 11, "cid": "b", "held": True, **OWNER},
    ],
  )
  result = _await(actor.submit(PromotePending(chat_id="c1", run_token="rt1")))
  assert result["promoted"] is None
  chat = _load_chat()
  assert [m["cid"] for m in chat["pending_messages"]] == ["a", "b"]
  assert [m["content"] for m in chat["messages"]] == ["hi"]


def test_releasing_a_held_queue_starts_it_as_one_combined_turn(actor):
  """The owner's empty send: released, the held rows become the same combined
  turn the queue would normally drain into, as owner input of that moment."""
  _seed_chat(
    messages=[{"role": "user", "content": "hi", "ts": 1}],
    pending=[
      {"role": "user", "content": "first", "ts": 10, "cid": "a", "held": True, **OWNER},
      {"role": "user", "content": "second", "ts": 11, "cid": "b", "held": True, **OWNER},
    ],
  )
  result = _await(actor.submit(PromotePending(chat_id="c1", run_token="rt1", owner_send=True)))
  assert result["promoted"]["content"] == "first\nsecond"
  assert result["promoted"]["_consumed_cids"] == ["a", "b"]
  chat = _load_chat()
  assert chat["pending_messages"] == []
  assert [m["content"] for m in chat["messages"][-2:]] == ["first", "second"]
  assert not any("held" in m for m in chat["messages"])


def test_an_owner_message_runs_before_the_held_queue_which_follows_it(actor):
  """Whether the chat was idle or a later turn was running, the owner's next
  message runs alone; starting it releases the held rows in the same commit,
  so the following drain runs them without merging them into it."""
  _seed_chat(
    messages=[{"role": "user", "content": "hi", "ts": 1}],
    pending=[
      {"role": "user", "content": "first", "ts": 10, "cid": "a", "held": True, **OWNER},
      {"role": "user", "content": "second", "ts": 11, "cid": "b", "held": True, **OWNER},
      {"role": "user", "content": "new", "ts": 12, "cid": "n", **OWNER},
    ],
  )
  result = _await(actor.submit(PromotePending(chat_id="c1", run_token="rt1")))
  assert result["promoted"]["content"] == "new"
  chat = _load_chat()
  assert [(m["cid"], m.get("held")) for m in chat["pending_messages"]] == [
    ("a", None), ("b", None),
  ]
  drained = _await(actor.submit(PromotePending(chat_id="c1", run_token="rt2")))
  assert drained["promoted"]["content"] == "first\nsecond"
  messages = _load_chat()["messages"]
  assert [m["content"] for m in messages if m.get("role") == "user"][-3:] == [
    "new", "first", "second",
  ]
  timestamps = [m["ts"] for m in messages]
  assert timestamps == sorted(timestamps), "released rows display after the new message"


def test_a_machine_turn_leaves_the_held_queue_held(actor):
  """A Wait or helper result that runs after Stop is not the owner's send."""
  _seed_chat(
    messages=[{"role": "user", "content": "hi", "ts": 1}],
    pending=[
      {"role": "user", "content": "first", "ts": 10, "cid": "a", "held": True, **OWNER},
      {"role": "user", "content": "<wait_result>", "ts": 11, "cid": "w",
       "hidden": True, "kind": "peer_message"},
    ],
  )
  result = _await(actor.submit(PromotePending(chat_id="c1", run_token="rt1")))
  assert result["promoted"]["_consumed_cids"] == ["w"]
  assert [(m["cid"], m.get("held")) for m in _load_chat()["pending_messages"]] == [("a", True)]


def test_a_released_queue_keeps_its_order_behind_a_queued_machine_row(actor):
  """Released rows are ordinary queue rows again: a hidden machine row queued
  ahead of them runs first, and the owner's rows follow as their own turn."""
  _seed_chat(
    messages=[{"role": "user", "content": "hi", "ts": 1}],
    pending=[
      {"role": "user", "content": "<wake>", "ts": 9, "cid": "w",
       "hidden": True, "kind": "peer_message"},
      {"role": "user", "content": "first", "ts": 10, "cid": "a", "held": True, **OWNER},
      {"role": "user", "content": "second", "ts": 11, "cid": "b", "held": True, **OWNER},
    ],
  )
  _await(actor.submit(ReleaseHeld(chat_id="c1")))
  first = _await(actor.submit(PromotePending(chat_id="c1", run_token="rt1")))
  assert first["promoted"]["_consumed_cids"] == ["w"]
  second = _await(actor.submit(PromotePending(chat_id="c1", run_token="rt2")))
  assert second["promoted"]["content"] == "first\nsecond"


def test_only_the_owners_own_rows_count_as_owner_typed():
  from app.continuations import is_owner_typed
  assert is_owner_typed({"role": "user", "content": "legacy owner row"}) is True
  assert is_owner_typed({"role": "user", "content": "x", "_initiated_by_app_id": 3}) is False
  assert is_owner_typed({"role": "user", "content": "x", "hidden": True}) is False
  assert is_owner_typed({
    "role": "user", "content": "answer", "kind": "continuation",
    "continuation_reason": "helper_answer", "cid": "helper-answer:q1",
  }) is False


def test_a_guest_message_does_not_release_the_owners_held_rows():
  from app.continuations import is_owner_typed
  guest = {"role": "user", "content": "guest", "_browser_grant_id": "grant", **OWNER}
  assert is_owner_typed(guest) is False
  assert is_owner_typed({**guest, "_browser_grant_id": None}) is True


def test_a_steered_held_row_reaches_the_transcript_without_its_hold(actor):
  from app.chat_writer import _pending_messages_for_transcript
  [stored] = _pending_messages_for_transcript(
    [{"role": "user", "content": "first", "ts": 10, "cid": "a", "held": True, **OWNER}], [],
  )
  assert "held" not in stored


def test_a_refused_empty_send_leaves_the_queue_held(actor):
  """The release commits with the turn it starts: a question that opened in
  the meantime refuses the promotion and the rows stay exactly as they were."""
  _seed_chat(
    messages=[{"role": "user", "content": "hi", "ts": 1}],
    pending=[{"role": "user", "content": "first", "ts": 10, "cid": "a", "held": True, **OWNER}],
  )
  from app.models import Chat
  from app.database import SessionLocal
  with SessionLocal() as db:
    db.get(Chat, "c1").pending_question_id = "q-raced"
    db.commit()
  result = _await(actor.submit(PromotePending(chat_id="c1", run_token="rt1", owner_send=True)))
  assert isinstance(result, PromotePendingBlocked)
  assert [(m["cid"], m.get("held")) for m in _load_chat()["pending_messages"]] == [("a", True)]


def test_release_held_rejoins_the_ordinary_queue(actor):
  _seed_chat(
    messages=[{"role": "user", "content": "hi", "ts": 1}],
    pending=[{"role": "user", "content": "first", "ts": 10, "cid": "a", "held": True, **OWNER}],
  )
  assert _await(actor.submit(ReleaseHeld(chat_id="c1"))) == {"released": 1}
  assert [(m["cid"], m.get("held")) for m in _load_chat()["pending_messages"]] == [("a", None)]


def test_provider_batch_marks_only_visible_owner_rows():
  rows = [
    {"role": "user", "cid": "cont", "kind": "continuation", "content": "continue"},
    {"role": "user", "cid": "a", "content": "first"},
    {"role": "user", "cid": "h", "hidden": True, "content": "internal"},
    {"role": "user", "cid": "b", "content": "second", "provider_batch": {"id": "stale"}},
  ]
  _stamp_provider_batch(rows)
  assert [row.get("provider_batch") for row in rows] == [
    None,
    {"id": "a", "index": 0, "count": 2},
    None,
    {"id": "a", "index": 1, "count": 2},
  ]
  single = [{"role": "user", "cid": "x", "provider_batch": {"id": "stale"}}]
  _stamp_provider_batch(single)
  assert "provider_batch" not in single[0]


def test_wedged_recovery_writes_only_the_recovery_row_without_reading_history(actor):
  """Recovery changes at most the live overlay and the recovery row; it must
  never decode or rewrite the settled history (the old PersistError path did)."""
  from sqlalchemy import event
  from app.database import engine

  _seed_chat(messages=[{"role": "user", "content": "x" * 5000, "ts": i} for i in range(50)])
  _await(actor.submit(StartTurn(
    chat_id="c1", run_token="run-a",
    user_msg={"role": "user", "content": "go", "ts": 100, "cid": "go"},
    title_source="go",
  )))
  statements = []

  def record(_conn, _cursor, statement, _parameters, _context, _many):
    if "chat_messages" in statement.lower():
      statements.append(statement.lower())

  event.listen(engine, "before_cursor_execute", record)
  try:
    assert _await(actor.submit(RecoverWedgedRun(
      chat_id="c1", run_token="run-a",
      interruption_block={"type": "error", "message": "interrupted", "resumable": True},
    ))) is True
  finally:
    event.remove(engine, "before_cursor_execute", record)
  whole_history_reads = [
    sql for sql in statements if sql.lstrip().startswith("select")
    and "chat_messages.body" in sql and "seq =" not in sql and "seq in" not in sql
    and "seq <" not in sql
  ]
  assert whole_history_reads == [], statements
  row_writes = [sql for sql in statements if sql.lstrip().startswith(
    ("insert into chat_messages", "update chat_messages", "delete from chat_messages"))]
  assert len(row_writes) == 1, statements
  messages = _load_chat()["messages"]
  assert len(messages) == 52
  assert messages[-1]["blocks"][-1]["message"] == "interrupted"


def test_a_visible_row_neither_owner_app_nor_guest_queued_is_marked_as_an_agents(actor):
  from app.chat_writer import AppendPending
  _seed_chat(messages=[{"role": "user", "content": "hi", "ts": 1}], pending=[])
  _await(actor.submit(AppendPending(chat_id="c1", user_msg={"role": "user", "content": "x", "cid": "ag"})))
  _await(actor.submit(AppendPending(chat_id="c1", owner_input=True,
    user_msg={"role": "user", "content": "y", "cid": "own"})))
  rows = {row["cid"]: row for row in _load_chat()["pending_messages"]}
  assert rows["ag"].get("_agent_input") is True and "_owner_input_at" not in rows["ag"]
  assert "_agent_input" not in rows["own"] and rows["own"]["_owner_input_at"]


def test_a_row_without_owner_proof_never_releases_held_rows(actor):
  """A legacy unstamped row is kept by Stop but proves no owner send now."""
  _seed_chat(
    messages=[{"role": "user", "content": "hi", "ts": 1}],
    pending=[
      {"role": "user", "content": "first", "ts": 10, "cid": "a", "held": True, **OWNER},
      {"role": "user", "content": "legacy", "ts": 11, "cid": "old"},
    ],
  )
  result = _await(actor.submit(PromotePending(chat_id="c1", run_token="rt1")))
  assert result["promoted"]["_consumed_cids"] == ["old"]
  assert [(m["cid"], m.get("held")) for m in _load_chat()["pending_messages"]] == [("a", True)]
