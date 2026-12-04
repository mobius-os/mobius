"""A park the writer commits after its ack timed out wins over the fallback."""
import asyncio
import threading
from datetime import UTC, datetime, timedelta

import pytest

from app import chat as chat_mod, models, schemas, transcript_rows
from app.broadcast import create_broadcast
from app.chat_writer import (
  AppendPending, FinishRun, RecoverWedgedRun, await_ack, get_writer,
)
from app.database import SessionLocal
from tests.test_drain_for_restart import _seed


def _run(token):
  with SessionLocal() as db:
    row = db.get(models.ChatRun, token)
    return (row.status, row.park_reason, row.parked_until)


def _defer_admission(monkeypatch, cid):
  """Defer admission and return the error events the turn broadcasts live."""
  bc = create_broadcast(cid)
  errors = []
  publish = bc.publish

  def record(event):
    if event.get('type') == 'error':
      errors.append(event)
    return publish(event)
  monkeypatch.setattr(bc, 'publish', record)

  async def defer(*_args, **_kwargs):
    raise chat_mod.AgentTurnDeferred(
      'Storage is short. It will continue automatically.', resource='storage',
    )
  monkeypatch.setattr(chat_mod, '_admit_run', defer)
  return errors


def _assert_no_recheck_promised(errors):
  """A pause that did not save must not tell the owner a recheck is due."""
  assert len(errors) == 1
  assert 'pause' not in errors[0] and errors[0].get('resumable') is True
  assert 'continue automatically' not in errors[0]['message']


def _turn(cid):
  return chat_mod.run_chat(
    [schemas.ChatMessage(role='user', content='do work')],
    chat_id=cid, run_token=f'rt-{cid}',
  )


@pytest.mark.asyncio
async def test_park_held_in_writer_beats_timed_out_ack_fallback(monkeypatch):
  """The park is still queued when its ack times out and the fallback is
  submitted behind it; FIFO commits the park first and the fallback yields."""
  cid = 'admission-park-fifo-late-ack'
  token = f'rt-{cid}'
  _seed(cid)
  get_writer().submit(AppendPending(
    chat_id=cid, run_token=token,
    user_msg={'role': 'user', 'content': 'queued follow-up', 'ts': 2,
              'cid': 'queued-follow-up'},
  )).result(timeout=5)
  errors = _defer_admission(monkeypatch, cid)
  writer = get_writer()
  original_dispatch = writer._dispatch
  park_held = threading.Event()
  release_park = threading.Event()
  fallback_submitted = threading.Event()

  def held_dispatch(db, command):
    if isinstance(command, RecoverWedgedRun) and command.run_token == token:
      park_held.set()
      assert release_park.wait(timeout=5), 'test did not release the writer'
    return original_dispatch(db, command)
  monkeypatch.setattr(writer, '_dispatch', held_dispatch)

  class TrackFallback:
    def submit(self, command):
      if isinstance(command, FinishRun) and command.run_token == token:
        fallback_submitted.set()
      return writer.submit(command)
  monkeypatch.setattr(chat_mod, 'get_writer', lambda: TrackFallback())

  acks = 0

  async def park_ack_times_out(ack):
    nonlocal acks
    acks += 1
    if acks == 1:
      # The writer is held on the park, so this ack cannot resolve; the
      # timeout is the deterministic outcome, not a race.
      await asyncio.to_thread(park_held.wait, 5)
      raise asyncio.TimeoutError('ack deadline elapsed')
    return await await_ack(ack)
  monkeypatch.setattr(chat_mod, '_await_ack', park_ack_times_out)

  task = asyncio.create_task(_turn(cid))
  try:
    assert await asyncio.to_thread(fallback_submitted.wait, 5)
  finally:
    release_park.set()
  await task

  assert acks == 2
  status, reason, due = _run(token)
  assert status == 'parked' and reason == 'storage' and due is not None
  # The park was confirmed after all, so the live card promises its recheck.
  assert len(errors) == 1
  assert errors[0]['pause']['kind'] == 'storage'
  assert 'continue automatically' in errors[0]['message']
  assert errors[0]['pause']['check_at'] == due.replace(tzinfo=UTC).isoformat()
  with SessionLocal() as db:
    chat = db.get(models.Chat, cid)
    assert [m['cid'] for m in chat.pending_messages] == ['queued-follow-up']
    assert any(
      m.get('role') == 'assistant'
      and any(b.get('type') == 'error' for b in m.get('blocks', []))
      for m in transcript_rows.history(chat)
    )


def test_park_that_really_failed_still_fails_the_run(monkeypatch):
  cid = 'admission-park-really-failed'
  _seed(cid)
  errors = _defer_admission(monkeypatch, cid)
  writer = get_writer()

  class RefusePark:
    def submit(self, command):
      if isinstance(command, RecoverWedgedRun):
        raise OSError('park did not commit')
      return writer.submit(command)
  monkeypatch.setattr(chat_mod, 'get_writer', lambda: RefusePark())
  asyncio.run(_turn(cid))
  assert _run(f'rt-{cid}') == ('failed', None, None)
  _assert_no_recheck_promised(errors)


def test_park_and_fallback_outcomes_unknown_promise_no_recheck(monkeypatch):
  """Both acks time out: nothing confirms the park, so no recheck is shown."""
  cid = 'admission-park-outcome-unknown'
  _seed(cid)
  errors = _defer_admission(monkeypatch, cid)

  async def ack_times_out(ack):
    raise asyncio.TimeoutError('ack deadline elapsed')
  monkeypatch.setattr(chat_mod, '_await_ack', ack_times_out)
  asyncio.run(_turn(cid))
  _assert_no_recheck_promised(errors)


def _finish(cid, token, status='failed', **kwargs):
  get_writer().submit(FinishRun(
    chat_id=cid, run_token=token, terminal_status=status, **kwargs,
  )).result(timeout=5)


def test_running_only_finish_spares_parked_run_but_stop_still_stops_it():
  cid = 'admission-park-then-stop'
  token = f'rt-{cid}'
  _seed(cid)
  with SessionLocal() as db:
    row = db.get(models.ChatRun, token)
    row.status = 'parked'
    row.park_reason = 'storage'
    row.parked_until = datetime.now(UTC).replace(tzinfo=None) + timedelta(minutes=1)
    db.commit()
  _finish(cid, token, only_if_running=True)
  assert _run(token)[:2] == ('parked', 'storage')
  _finish(cid, token, 'stopped')
  assert _run(token)[0] == 'stopped'


def _add_successor(cid, successor):
  with SessionLocal() as db:
    prior = db.get(models.ChatRun, f'rt-{cid}')
    db.add(models.ChatRun(
      id=successor, chat_id=cid, status='running', provider='claude',
      started_at=prior.started_at + timedelta(seconds=1),
    ))
    db.get(models.Chat, cid).active_assistant_message_id = successor
    db.commit()


def _assert_successor_untouched_then_idle(cid, old, successor, closed='failed'):
  """The predecessor row is closed exactly; the successor keeps the chat,
  and once it finishes nothing is left to keep the chat busy."""
  assert _run(old)[0] == closed
  assert _run(successor)[0] == 'running'
  with SessionLocal() as db:
    assert db.get(models.Chat, cid).active_assistant_message_id == successor
    assert db.get(models.ChatFailureActivity, cid) is None
    assert chat_mod.is_chat_busy(db, db.get(models.Chat, cid))
  _finish(cid, successor, 'completed')
  assert _run(successor)[0] == 'completed'
  with SessionLocal() as db:
    assert not chat_mod.is_chat_busy(db, db.get(models.Chat, cid))


def test_running_only_finish_fails_current_run():
  cid = 'admission-park-current'
  _seed(cid)
  _finish(cid, f'rt-{cid}', only_if_running=True)
  assert _run(f'rt-{cid}')[0] == 'failed'
  with SessionLocal() as db:
    assert db.get(models.ChatFailureActivity, cid).run_id == f'rt-{cid}'


def test_running_only_finish_closes_stale_row_without_touching_successor():
  cid = 'admission-park-successor'
  old, successor = f'rt-{cid}', f'new-{cid}'
  _seed(cid)
  _add_successor(cid, successor)
  _finish(cid, old, only_if_running=True)
  _assert_successor_untouched_then_idle(cid, old, successor)


def test_park_that_really_failed_behind_a_successor_leaves_chat_idle(monkeypatch):
  """Stop handed the chat to a successor while the park was failing; the
  fallback closes only the predecessor row, so the chat is not left busy."""
  cid = 'admission-park-failed-successor'
  old, successor = f'rt-{cid}', f'new-{cid}'
  _seed(cid)
  errors = _defer_admission(monkeypatch, cid)
  writer = get_writer()

  class SuccessorThenRefusePark:
    def submit(self, command):
      if isinstance(command, RecoverWedgedRun):
        _add_successor(cid, successor)
        raise OSError('park did not commit')
      return writer.submit(command)
  monkeypatch.setattr(chat_mod, 'get_writer', lambda: SuccessorThenRefusePark())
  asyncio.run(_turn(cid))
  _assert_successor_untouched_then_idle(cid, old, successor)
  _assert_no_recheck_promised(errors)


def test_park_saved_promises_its_recheck(monkeypatch):
  """The writer acknowledges the park as True: the run is parked and the live
  card promises the recheck it scheduled."""
  cid = 'admission-park-saved'
  _seed(cid)
  errors = _defer_admission(monkeypatch, cid)
  asyncio.run(_turn(cid))
  status, reason, due = _run(f'rt-{cid}')
  assert status == 'parked' and reason == 'storage' and due is not None
  assert len(errors) == 1
  assert errors[0]['pause']['check_at'] == due.replace(tzinfo=UTC).isoformat()
  assert 'continue automatically' in errors[0]['message']


def test_park_refused_without_raising_promises_no_recheck(monkeypatch):
  """A successor took the chat before the park reached the writer. The real
  writer acknowledges RecoverWedgedRun as False without raising: it closes
  only the predecessor row as interrupted and parks nothing, so the turn
  must not promise a recheck and the successor keeps the chat."""
  cid = 'admission-park-refused-false'
  old, successor = f'rt-{cid}', f'new-{cid}'
  _seed(cid)
  errors = _defer_admission(monkeypatch, cid)
  writer = get_writer()
  park_acks = []

  class SuccessorBeforePark:
    def submit(self, command):
      if isinstance(command, RecoverWedgedRun):
        _add_successor(cid, successor)
        ack = writer.submit(command)
        park_acks.append(ack)
        return ack
      return writer.submit(command)
  monkeypatch.setattr(chat_mod, 'get_writer', lambda: SuccessorBeforePark())
  asyncio.run(_turn(cid))
  assert len(park_acks) == 1 and park_acks[0].result(timeout=5) is False
  _assert_successor_untouched_then_idle(cid, old, successor, 'interrupted')
  _assert_no_recheck_promised(errors)


def test_running_only_finish_requires_a_run_token():
  cid = 'admission-park-tokenless'
  _seed(cid)
  with pytest.raises(Exception, match='requires a run token'):
    _finish(cid, '', only_if_running=True)
  assert _run(f'rt-{cid}')[0] == 'running'
