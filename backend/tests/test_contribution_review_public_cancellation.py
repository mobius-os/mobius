"""A cancelled public review caller keeps its exact receipt and never frees an uncertain one."""
import asyncio
import threading
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest
from app import contribution_review_public_actions as actions
from app import contribution_review_public as public

MARKER = '<!-- mobius-review:marker -->'
HELD = {'posting', 'posted', 'unknown'}  # arm_public_review refuses another post for these


@asynccontextmanager
async def unlocked(*_args):
  yield


def harness(monkeypatch, *, preflight, post, armed=True):
  """A run whose effect writes land in memory, and the cancelled post_public_review task."""
  row = SimpleNamespace(id='run', github_actor_id='42', outcomes_json={'item': {}})
  calls = SimpleNamespace(arms=0, preflights=0)
  def arm(*_):
    calls.arms += 1
    if armed:
      row.outcomes_json['item']['public_review'] = {'state': 'posting', 'marker': MARKER}
  def save(_db, _row, key, build):
    value = build(row.outcomes_json[key])
    if value is not None:
      row.outcomes_json[key] = value
  async def counted_preflight(*_):
    calls.preflights += 1
    return await preflight(calls.preflights)
  monkeypatch.setattr(actions, '_github_connection_transaction', unlocked)
  monkeypatch.setattr(actions.chat_queue, 'get_transition_lock', lambda *_: unlocked())
  monkeypatch.setattr(actions.reviews, 'read', lambda *_: {'id': 42})
  monkeypatch.setattr(actions.reviews, 'save_effect_outcome', save)
  monkeypatch.setattr(actions, '_public_target_refusal', counted_preflight)
  monkeypatch.setattr(actions, 'arm_public_review', arm)
  monkeypatch.setattr(actions.public, 'evidence', lambda _: {})
  monkeypatch.setattr(actions.public, 'review_comment_body', lambda *_, **__: 'body')
  monkeypatch.setattr(actions.public, 'post_review', post)
  monkeypatch.setattr(actions.uuid, 'uuid4', lambda: SimpleNamespace(hex='marker'))
  task = asyncio.create_task(actions.post_public_review(
    None, row, 'item', {}, {}, None, None, gh=None, authorize=lambda: None))
  return row, calls, task


def receipt(row):
  return row.outcomes_json['item'].get('public_review')


async def never_returns(_n):
  await asyncio.Event().wait()


async def clear(_n):
  return None


def refuse_post(*_):
  pytest.fail('a public review was dispatched')


async def cancel_during_post(monkeypatch, outcome):
  """Cancel while the only public write is in flight, then let it end with ``outcome``."""
  loop = asyncio.get_running_loop()
  entered, release, posts = asyncio.Event(), threading.Event(), []
  def post(*_):
    posts.append(1)
    loop.call_soon_threadsafe(entered.set)
    assert release.wait(5)
    if isinstance(outcome, BaseException):
      raise outcome
    return outcome
  row, _calls, task = harness(monkeypatch, preflight=clear, post=post)
  await entered.wait()
  task.cancel('owner stopped')
  await asyncio.sleep(0.01)
  assert not task.done(), 'the caller unwound while its public write was still running'
  release.set()
  with pytest.raises(asyncio.CancelledError):
    await task
  assert posts == [1]
  return row


@pytest.mark.asyncio
@pytest.mark.parametrize('result, expected, remote_id', [
  (public.DispatchResult.confirmed({'id': 123}), 'posted', 123),
  (public.DispatchResult.not_dispatched('refused'), 'not_dispatched', None),
  (public.DispatchResult.unknown('uncertain'), 'unknown', None),
])
async def test_cancelled_during_post_keeps_the_exact_result(monkeypatch, result, expected, remote_id):
  saved = receipt(await cancel_during_post(monkeypatch, result))
  assert saved['state'] == expected and saved['marker'] == MARKER
  assert saved.get('id') == remote_id
  # Only a certified refusal frees the head for another post; uncertainty stays held.
  assert (saved['state'] in HELD) == (expected != 'not_dispatched')


@pytest.mark.asyncio
async def test_cancelled_post_that_crashed_stays_held(monkeypatch):
  # No answer from the post itself: cancellation alone must not release it.
  saved = receipt(await cancel_during_post(monkeypatch, RuntimeError('transport bug')))
  assert saved == {'state': 'posting', 'marker': MARKER}


@pytest.mark.asyncio
async def test_cancelled_before_reservation_reserves_and_posts_nothing(monkeypatch):
  row, calls, task = harness(monkeypatch, preflight=never_returns, post=refuse_post)
  while not calls.preflights:
    await asyncio.sleep(0)
  task.cancel()
  with pytest.raises(asyncio.CancelledError):
    await task
  assert calls.arms == 0 and receipt(row) is None


@pytest.mark.asyncio
async def test_cancelled_recheck_after_reservation_settles_as_never_sent(monkeypatch):
  async def preflight(n):
    return await never_returns(n) if n == 2 else None
  row, calls, task = harness(monkeypatch, preflight=preflight, post=refuse_post)
  while calls.preflights < 2:
    await asyncio.sleep(0)
  task.cancel()
  with pytest.raises(asyncio.CancelledError):
    await task
  assert calls.arms == 1
  assert receipt(row) == {'state': 'not_dispatched', 'marker': MARKER,
                          'summary': 'The request ended before anything was posted.'}


@pytest.mark.asyncio
async def test_failed_settlement_keeps_the_reservation_and_the_cancellation(monkeypatch):
  async def preflight(n):
    return await never_returns(n) if n == 2 else None
  row, calls, task = harness(monkeypatch, preflight=preflight, post=refuse_post)
  def broken_save(*_):
    raise RuntimeError('database unavailable')
  monkeypatch.setattr(actions.reviews, 'save_effect_outcome', broken_save)
  while calls.preflights < 2:
    await asyncio.sleep(0)
  task.cancel('owner stopped')
  with pytest.raises(asyncio.CancelledError, match='owner stopped'):
    await task
  assert receipt(row) == {'state': 'posting', 'marker': MARKER}


@pytest.mark.parametrize('saved', [
  {'state': 'posting', 'marker': 'another-attempt'},
  {'state': 'unknown', 'marker': 'another-attempt'},
  {'state': 'posted', 'marker': MARKER, 'id': 7},
  {'state': 'not_dispatched', 'marker': MARKER},
])
def test_late_result_cannot_replace_another_or_settled_receipt(monkeypatch, saved):
  row = SimpleNamespace(outcomes_json={'item': {'state': 'needs_you', 'public_review': saved}})
  def save(_db, _row, key, build):
    value = build(row.outcomes_json[key])
    if value is not None:
      row.outcomes_json[key] = value
  monkeypatch.setattr(actions.reviews, 'save_effect_outcome', save)
  actions._persist_public_result(None, row, 'item', MARKER, public.DispatchResult.confirmed({'id': 123}))
  assert row.outcomes_json['item'] == {'state': 'needs_you', 'public_review': saved}


def test_late_answer_replaces_an_observers_unconfirmed_summary(monkeypatch):
  saved = {'state': 'unknown', 'marker': MARKER,
           'summary': 'The exact public review is not confirmed; no write was repeated.'}
  row = SimpleNamespace(outcomes_json={'item': {'state': 'needs_you', 'public_review': saved}})
  def save(_db, _row, key, build):
    value = build(row.outcomes_json[key])
    if value is not None:
      row.outcomes_json[key] = value
  monkeypatch.setattr(actions.reviews, 'save_effect_outcome', save)
  actions._persist_public_result(None, row, 'item', MARKER, public.DispatchResult.confirmed({'id': 123}))
  assert row.outcomes_json['item']['public_review'] == {'marker': MARKER, 'state': 'posted', 'id': 123}
