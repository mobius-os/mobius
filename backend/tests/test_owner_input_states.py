"""Table-driven transitions of the standing owner-request projection.

Unreachable cells are deliberately absent: a withdrawn/answered row cannot be
edited by its old key, a sealed receipt cannot exist before a secret is shown,
and an activation wait cannot exist before a restart is shown.  Legacy hidden
cards are made by the released-card fixture, not by a new request.
"""
import json

import pytest

from app import models, owner_input_requests as requests, transcript_rows
from app.broadcast import create_broadcast, remove_broadcast
from app.chat_event_sink import ChatEventSink
from app.database import SessionLocal
from tests import owner_input_fixtures as f
from tests.owner_input_fixtures import (  # noqa: F401
  boot, consumer, isolated_restart_source, no_wake, run_auth,
)


# kind, initial state, event, result (HTTP status or resulting row status).
# The full Cartesian product is not meaningful: a closed row has no owner
# settlement; a secret has no text answer; a question has no sealed endpoint.
CASES = [
  (kind, state, event, expected)
  for kind, cells in {
    'question': [
      ('unshown', 'answer', 409), ('offered', 'answer', 'answered'),
      ('reworded', 'answer_old', 409), ('reworded', 'answer', 'answered'),
      ('hidden', 'answer', 409),
      ('answered', 'answer', 409), ('withdrawn', 'answer', 409),
      ('offered', 'update', 'open'), ('offered', 'blocks', 'open'),
      ('offered', 'withdraw', 'withdrawn'), ('offered', 'resolve', 'answered'),
    ],
    'approval': [
      ('unshown', 'answer', 409), ('offered', 'answer', 'answered'),
      ('offered', 'text', 'open'), ('offered', 'bad_option', 409),
      ('reworded', 'answer_old', 409), ('hidden', 'answer', 409),
      ('answered', 'answer', 409), ('withdrawn', 'answer', 409),
      ('offered', 'withdraw', 'withdrawn'),
    ],
    'restart': [
      ('unshown', 'press', 409), ('offered', 'press', 'answered'),
      ('offered', 'reply', 'answered'),
      ('hidden', 'press', 409), ('answered', 'press', 409),
      ('withdrawn', 'press', 409), ('offered', 'withdraw', 'withdrawn'),
    ],
    'secret': [
      ('unshown', 'submit', 404), ('offered', 'submit', 'answered'),
      ('offered', 'cancel', 'answered'), ('reworded', 'submit_old', 410),
      ('reworded', 'cancel_old', 410), ('hidden', 'submit', 410),
      ('answered', 'submit', 200), ('withdrawn', 'submit', 410),
      ('offered', 'withdraw', 'withdrawn'),
    ],
  }.items() for state, event, expected in cells
]


@pytest.fixture(autouse=True)
def restarts(monkeypatch):
  """Restart now dispatches here, never a real restart of this process."""
  from app import restart_util
  calls = []

  async def restart():
    calls.append(True)

  monkeypatch.setattr(restart_util, 'restart_this_worker', restart)
  return calls


def _show(chat, run):
  sink = ChatEventSink(create_broadcast(chat.id), chat.id, run_token=run)
  try:
    f.publish_now(sink)
  finally:
    remove_broadcast(chat.id)


def _add(client, chat, run_auth, kind, tmp_path, key='target'):
  body = {'question': f.QUESTION}.get(kind) or f.request_body(kind, tmp_path)
  response = f.add(client, chat.id, run_auth, key, **body)
  assert response.status_code == 200, response.text
  return f.request_row(key)


def _cancel(client, auth, chat_id, row, revision):
  return client.post(f'/api/secure-inputs/{chat_id}/{row.id}/cancel',
                     headers=auth, json={'request_revision': revision})


def _status(response):
  return response.json().get('detail', {}).get('code') if isinstance(
    response.json().get('detail'), dict) else response.status_code


@pytest.mark.parametrize('kind,state,event,expected', CASES,
                         ids=[f'{k}-{s}-{e}' for k, s, e, _ in CASES])
def test_state_transition_table(client, auth, chat, db, run_auth, tmp_path,
                                monkeypatch, consumer, boot, no_wake, restarts,
                                kind, state, event, expected):
  # The same real route/turn path constructs every cell; rows are never
  # stamped with test-only state names.
  row = _add(client, chat, run_auth, kind, tmp_path)
  old_revision = row.revision
  if state != 'unshown':
    _show(chat, f.asking_run_id(chat))
  if state == 'reworded':
    update = {'question': {'prompt': 'A revised question?'},
              'approval': {'prompt': 'Publish revised release notes?'},
              'restart': {'reason': 'Restart for the revised build'},
              'secret': {'title': 'A revised connector key'}}[kind]
    response = f.edit(client, chat.id, run_auth, op='update', key='target', **update)
    assert response.status_code == 200, response.text
  elif state == 'hidden':
    with SessionLocal() as s:
      s.get(models.Chat, chat.id).pending_question_id = 'legacy-barring-card'
      s.commit()
  elif state == 'answered':
    if kind == 'secret':
      response = f.submit_secret(client, auth, chat.id, row.id)
      assert f.wait_for_secret(row.id) == 'completed'
    elif kind == 'restart':
      response = f.answer(client, auth, chat.id, f.item('target', text='Not now'))
    else:
      response = f.answer(client, auth, chat.id, f.item(
        'target', selected=['0'] if kind == 'approval' else None,
        text='Owner answer' if kind == 'question' else None))
    assert response.status_code in (200, 202), response.text
  elif state == 'withdrawn':
    response = f.edit(client, chat.id, run_auth, op='withdraw', key='target', reason='No longer needed.')
    assert response.status_code == 200, response.text
  before = f.request_row('target')
  assert before.status == ('answered' if state == 'answered' else
                           'withdrawn' if state == 'withdrawn' else 'open')
  if state == 'unshown':
    assert before.shown_revision is None
  if state == 'reworded':
    assert before.shown_revision == old_revision != before.revision
    # A reword of a shown request is offered at once at its new revision.
    assert f.shown(chat.id)[0]['revision'] == before.revision
  if state == 'hidden':
    assert f.shown(chat.id) == []
  if state in ('answered', 'withdrawn'):
    assert f.shown(chat.id) == []

  if event in ('answer', 'answer_old', 'text', 'bad_option', 'reply'):
    payload = f.item('target', revision=old_revision if event == 'answer_old' else None,
                     selected=['not-an-option'] if event == 'bad_option' else
                              ['0'] if kind == 'approval' and event == 'answer' else None,
                     text='Please explain' if event == 'text' else
                          'Not now' if event == 'reply' else
                          'Owner answer' if kind == 'question' else None)
    response = f.answer(client, auth, chat.id, payload)
  elif event in ('press', 'press_old'):
    response = f.press_restart(client, auth, chat.id, 'target',
                               revision=old_revision if event == 'press_old' else None)
  elif event in ('submit', 'submit_old'):
    response = f.submit_secret(client, auth, chat.id, row.id,
                               revision=old_revision if event == 'submit_old' else None)
  elif event in ('cancel', 'cancel_old'):
    response = _cancel(client, auth, chat.id, row,
                       old_revision if event == 'cancel_old' else f.request_row('target').revision)
  elif event in ('update', 'blocks', 'withdraw', 'resolve'):
    body = {'update': {'prompt': 'A newer wording?'},
            'blocks': {'blocks': {'work': 'Deploy'}},
            'withdraw': {'reason': 'No longer needed.'},
            'resolve': {'answer': 'Owner told us.', 'source': 'owner_message',
                        'reason': 'Already known.'}}[event]
    response = f.edit(client, chat.id, run_auth, op='update' if event == 'blocks' else event,
                      key='target', **body)
  else:
    raise AssertionError(event)
  assert response.status_code == (expected if isinstance(expected, int) else
                                  202 if event in ('answer', 'reply', 'text', 'press') else
                                  200), response.text
  after = f.request_row('target')
  if isinstance(expected, int):
    assert (after.status, after.revision, after.answer_json) == (
      before.status, before.revision, before.answer_json)
  else:
    if kind == 'secret' and event == 'submit':
      assert f.wait_for_secret(row.id) == 'completed'
      after = f.request_row('target')
    assert after.status == expected
    if expected == 'open' and state == 'offered':
      assert f.shown(chat.id)
    if kind == 'restart' and event in ('press', 'reply', 'withdraw'):
      wait = f.restart_wait('target')
      assert wait is not None
      assert (wait.action_approved_at is not None if event == 'press'
              else wait.status == 'cancelled')
      assert restarts == ([True] if event == 'press' else [])
    if kind == 'secret' and event in ('submit', 'cancel'):
      with SessionLocal() as s:
        receipt = s.get(models.SavedSecureInput, row.id)
        assert receipt.status in ('completed', 'cancelled')
        chat_row = s.get(models.Chat, chat.id)
        records = [m for m in [*transcript_rows.history(chat_row),
                               *(chat_row.pending_messages or [])]
                   if m.get('cid') == f'secure-input:{row.id}']
        assert len(records) == 1
        # Recorded at the block site frozen at the claim (no run of this chat
        # had finished then), whatever ends later.
        assert records[0].get('owner_block_run_id') == receipt.settlement_json.get('block_run_id') is None
        assert 'api_key' not in json.dumps(records[0])


def test_stale_batch_refuses_whole_and_still_waits(client, auth, chat, db, run_auth,
                                                    tmp_path, no_wake):
  for key in ('first', 'second'):
    assert f.add(client, chat.id, run_auth, key, prompt=f'{key}?').status_code == 200
  _show(chat, f.asking_run_id(chat))
  before = f.request_row('first')
  assert f.edit(client, chat.id, run_auth, op='update', key='first',
                prompt='First, revised?').status_code == 200
  assert f.shown(chat.id)[0]['revision'] == before.revision + 1
  with SessionLocal() as s:
    assert chat.id in requests.needs_owner_chat_ids(s, [chat.id])
  refused = f.answer(client, auth, chat.id,
                     f.item('second', text='valid'),
                     f.item('first', revision=before.revision, text='stale'))
  assert refused.status_code == 409
  assert refused.json()['detail']['code'] == 'request_changed'
  assert all(f.request_row(key).status == 'open' for key in ('first', 'second'))
  with SessionLocal() as s:
    assert s.get(models.Chat, chat.id).pending_messages == []


def test_partial_answers_leave_secret_and_restart_offered(client, auth, chat, db,
                                                           run_auth, tmp_path, boot,
                                                           no_wake, consumer):
  for key, kind in [('tone', 'question'), ('other', 'question'),
                    ('restart', 'restart'), ('seal', 'secret')]:
    if kind == 'question':
      assert f.add(client, chat.id, run_auth, key, prompt=f'{key}?').status_code == 200
    else:
      _add(client, chat, run_auth, kind, tmp_path, key)
  _show(chat, f.asking_run_id(chat))
  response = f.answer(client, auth, chat.id, f.item('tone', text='Formal'))
  assert response.status_code == 202, response.text
  assert {e['key'] for e in f.shown(chat.id)} == {'other', 'restart', 'seal'}
  second = f.answer(client, auth, chat.id, f.item('other', text='Brief'))
  assert second.status_code == 202, second.text
  assert {e['key'] for e in f.shown(chat.id)} == {'restart', 'seal'}
  seal = f.request_row('seal')
  assert f.submit_secret(client, auth, chat.id, seal.id).status_code == 200
  assert f.wait_for_secret(seal.id) == 'completed'
  assert f.press_restart(client, auth, chat.id).status_code == 202
  assert f.shown(chat.id) == []


def test_duplicate_prompts_from_concurrent_edits_answer_by_id(client, auth, chat, db,
                                                                run_auth, monkeypatch,
                                                                no_wake):
  for key in ('first', 'second'):
    assert f.add(client, chat.id, run_auth, key, prompt=f'{key}?').status_code == 200
  original = requests._require_distinct_prompt
  competing = []

  def race(session, chat_id, spec, *, except_id):
    original(session, chat_id, spec, except_id=except_id)
    if not competing and spec.get('prompt') == 'Same?':
      competing.append(True)
      with SessionLocal() as other:
        requests.revise_request(other, chat_id=chat_id, ref='second',
                                spec={'prompt': 'Same?'})

  monkeypatch.setattr(requests, '_require_distinct_prompt', race)
  response = f.edit(client, chat.id, run_auth, op='update', key='first', prompt='Same?')
  assert response.status_code == 200, response.text
  monkeypatch.setattr(requests, '_require_distinct_prompt', original)
  _show(chat, f.asking_run_id(chat))
  assert [e['prompt'] for e in f.shown(chat.id)] == ['Same?', 'Same?']
  assert f.answer(client, auth, chat.id, f.item('first', text='One')).status_code == 202
  assert [e['key'] for e in f.shown(chat.id)] == ['second']
  assert f.answer(client, auth, chat.id, f.item('second', text='Two')).status_code == 202
  assert [f.request_row(key).answer_json['text'] for key in ('first', 'second')] == ['One', 'Two']


def test_restart_dispatches_once(client, auth, chat, db, run_auth, tmp_path,
                                 monkeypatch, boot, restarts):
  calls = restarts
  _add(client, chat, run_auth, 'restart', tmp_path)
  _show(chat, f.asking_run_id(chat))
  assert f.press_restart(client, auth, chat.id, 'target').status_code == 202
  assert f.press_restart(client, auth, chat.id, 'target').status_code == 202
  assert calls == [True]
  assert f.restart_wait('target').action_approved_at is not None


def test_secret_value_stays_only_in_consumer(client, auth, chat, db, run_auth,
                                             tmp_path, consumer, caplog):
  row = _add(client, chat, run_auth, 'secret', tmp_path)
  _show(chat, f.asking_run_id(chat))
  response = f.submit_secret(client, auth, chat.id, row.id)
  assert response.status_code == 200
  assert f.wait_for_secret(row.id) == 'completed'
  assert consumer['seen'] == [{'api_key': f.SECRET_VALUE}]
  with SessionLocal() as s:
    rows = [s.get(models.OwnerInputRequest, row.id),
            s.get(models.SavedSecureInput, row.id),
            s.get(models.Chat, chat.id)]
    persisted = json.dumps([str(r.__dict__) for r in rows])
    projection = json.dumps(requests.owner_requests(s, rows[-1]))
  assert f.SECRET_VALUE not in persisted + projection + json.dumps(f.transcript(chat.id))
  assert f.SECRET_VALUE not in caplog.text


def test_turn_end_notifies_only_new_revisions(client, chat, db, run_auth):
  assert f.add(client, chat.id, run_auth, 'tone', prompt='Tone?').status_code == 200
  _show(chat, f.asking_run_id(chat))
  with SessionLocal() as s:
    first = s.query(models.Notification).filter_by(source_id=chat.id).count()
  _show(chat, f.asking_run_id(chat))
  with SessionLocal() as s:
    assert s.query(models.Notification).filter_by(source_id=chat.id).count() == first
  assert f.edit(client, chat.id, run_auth, op='update', key='tone',
                prompt='New tone?').status_code == 200
  _show(chat, f.asking_run_id(chat))
  with SessionLocal() as s:
    assert s.query(models.Notification).filter_by(source_id=chat.id).count() == first + 1
    assert f.request_row('tone').shown_revision == 2


def test_settled_report_uses_request_keys(client, auth, chat, db, run_auth, no_wake):
  assert f.add(client, chat.id, run_auth, 'deployment', prompt='Where?').status_code == 200
  _show(chat, f.asking_run_id(chat))
  response = f.answer(client, auth, chat.id, f.item('deployment', text='Staging'))
  assert response.status_code == 202, response.text
  with SessionLocal() as s:
    report = requests.settled_since_last_turn(s, chat.id)
  assert any(entry.get('key') == 'deployment' for entry in report)
  assert all(entry.get('key') != f.request_row('deployment').id for entry in report)


def _upload(client, auth, chat_id, name):
  import io
  response = client.post(f'/api/chats/{chat_id}/uploads', headers=auth,
                         files=[('files', (name, io.BytesIO(b'x'), 'image/png'))])
  assert response.status_code == 200, response.text
  return response.json()[0]['name']


def test_answers_carry_their_own_files_to_the_agent(client, auth, chat, db, run_auth,
                                                    tmp_path, no_wake):
  question = _add(client, chat, run_auth, 'question', tmp_path, key='tone')
  approval = _add(client, chat, run_auth, 'approval', tmp_path, key='publish')
  _show(chat, f.asking_run_id(chat))
  photo, notes = _upload(client, auth, chat.id, 'photo.png'), _upload(client, auth, chat.id, 'notes.png')

  response = f.answer(client, auth, chat.id, f.item('tone'),
                      f.item('publish', text='Check the screenshot first'),
                      attachments=[{'name': photo, 'request_id': question.id},
                                   {'name': notes, 'request_id': approval.id}])

  assert response.status_code == 202, response.text
  # A file answers a question by itself; beside an approval it is a message.
  assert (f.request_row('tone').status, f.request_row('publish').status) == ('answered', 'open')
  with SessionLocal() as s:
    pending = list(s.get(models.Chat, chat.id).pending_messages or [])
    report = requests.settled_since_last_turn(s, chat.id)
  message = next(m for m in [*f.transcript(chat.id)[1], *pending] if m.get('owner_answers'))
  assert [(a['name'], a['request_id']) for a in message['attachments']] == [
    (photo, question.id), (notes, approval.id)]
  assert [item.get('files') for item in message['owner_answers']] == [[photo], [notes]]
  # The agent reads each file under the answer it belongs to.
  tone, publish = message['content'].split('- publish')
  assert f'Attached: {photo}' in tone and f'Attached: {notes}' in publish
  assert 'attached to this message' in message['content']
  assert next(e for e in report if e['key'] == 'tone')['answer'] == {'files': [photo]}


@pytest.mark.parametrize('attachment, code', [
  ({}, 422),  # untagged: it must belong to one answer
  ({'request_id': 'another-request'}, 422),
])
def test_an_answer_file_must_belong_to_an_answer_it_sends(client, auth, chat, db, run_auth,
                                                         tmp_path, no_wake, attachment, code):
  _add(client, chat, run_auth, 'question', tmp_path, key='tone')
  _show(chat, f.asking_run_id(chat))
  photo = _upload(client, auth, chat.id, 'photo.png')

  response = f.answer(client, auth, chat.id, f.item('tone', text='Plain'),
                      attachments=[{'name': photo, **attachment}])

  assert response.status_code == code, response.text
  assert f.request_row('tone').status == 'open'


def test_a_restart_reply_takes_no_files(client, auth, chat, db, run_auth, tmp_path,
                                        boot, no_wake):
  row = _add(client, chat, run_auth, 'restart', tmp_path)
  _show(chat, f.asking_run_id(chat))
  photo = _upload(client, auth, chat.id, 'photo.png')

  response = f.answer(client, auth, chat.id, f.item('target', text='Not now'),
                      attachments=[{'name': photo, 'request_id': row.id}])

  assert _status(response) == 'answer_invalid', response.text
  assert f.request_row('target').status == 'open'


def test_only_the_owner_attaches_files_to_an_answer(client, auth, chat, db, run_auth,
                                                    tmp_path, no_wake):
  row = _add(client, chat, run_auth, 'question', tmp_path, key='tone')
  _show(chat, f.asking_run_id(chat))
  photo = _upload(client, auth, chat.id, 'photo.png')
  agent = f.start_run(db, chat.id, 'agent-turn')

  response = f.answer(client, agent, chat.id, f.item('tone', text='Plain'),
                      attachments=[{'name': photo, 'request_id': row.id}])

  assert _status(response) == 'answer_invalid', response.text
  assert f.request_row('tone').status == 'open'


TIER = {'prompt': 'Which tier?', 'options': [{'label': 'Basic'}, {'label': 'Pro'}]}
REGIONS = {'prompt': 'Which regions?', 'multiple': True,
           'options': [{'label': 'EU'}, {'label': 'US'}]}


@pytest.mark.parametrize('kind, reply', [
  ('approval', 'text'), ('approval', 'file'), ('question', 'text'), ('question', 'file'),
])
def test_a_pick_sent_with_a_reply_is_refused_where_one_excludes_the_other(
    client, auth, chat, db, run_auth, tmp_path, no_wake, kind, reply):
  # On an approval and a one-choice question a picked option is the whole
  # answer: typed text or a file beside it never settles (an approval would
  # be granted by a reply that only asked what it means).
  body = f.APPROVAL if kind == 'approval' else TIER
  response = f.add(client, chat.id, run_auth, 'target', **body)
  assert response.status_code == 200, response.text
  row = f.request_row('target')
  _show(chat, f.asking_run_id(chat))
  extra = {'attachments': [{'name': _upload(client, auth, chat.id, 'notes.png'), 'request_id': row.id}]} \
    if reply == 'file' else {}
  text = 'What does this mean?' if reply == 'text' else None

  response = f.answer(client, auth, chat.id, f.item('target', selected=['0'], text=text), **extra)

  assert _status(response) == 'answer_invalid', response.text
  assert 'whole answer' in response.text
  row = f.request_row('target')
  assert (row.status, row.answer_json) == ('open', None)
  with SessionLocal() as s:
    assert s.get(models.Chat, chat.id).pending_messages in (None, [])


def test_a_restart_reply_never_carries_a_pick(client, auth, chat, db, run_auth, tmp_path,
                                              boot, no_wake):
  _add(client, chat, run_auth, 'restart', tmp_path)
  _show(chat, f.asking_run_id(chat))

  response = f.answer(client, auth, chat.id, f.item('target', selected=['restart'], text='Later'))

  assert _status(response) == 'answer_invalid', response.text
  assert f.request_row('target').status == 'open'


@pytest.mark.parametrize('kind, item, settles, lines', [
  ('approval', {'selected': ['0']}, True, ['  Chose: Publish']),
  ('approval', {'text': 'What does this mean?'}, False,
   ['  Wrote (their own words, not a choice):', '  > What does this mean?',
    "  If these words clearly choose an option, that is the owner's decision, even with a question beside it: settle it with owner_input op resolve, source owner_message, answer that option's "
    "exact label, and act on it. Answer the rest. Never ask for it again. If they set a condition or ask for a "
    "change first, do that before you count it as their choice. If they do not clearly choose, it stays open."]),
  ('question', {'selected': ['1']}, True, ['  Chose: Pro']),
  ('question', {'text': 'Enterprise'}, True,
   ['  Wrote (their own words, not a choice):', '  > Enterprise']),
  ('multiple', {'selected': ['0'], 'text': 'and APAC'}, True,
   ['  Chose: EU', '  Wrote (their own words, not a choice):', '  > and APAC']),
])
def test_each_allowed_answer_shape_reads_apart_to_the_agent(
    client, auth, chat, db, run_auth, tmp_path, no_wake, kind, item, settles, lines):
  body = {'approval': f.APPROVAL, 'question': TIER, 'multiple': REGIONS}[kind]
  assert f.add(client, chat.id, run_auth, 'target', **body).status_code == 200
  _show(chat, f.asking_run_id(chat))

  response = f.answer(client, auth, chat.id, f.item('target', **item))

  assert response.status_code == 202, response.text
  assert f.request_row('target').status == ('answered' if settles else 'open')
  with SessionLocal() as s:
    pending = list(s.get(models.Chat, chat.id).pending_messages or [])
    report = requests.settled_since_last_turn(s, chat.id)
  message = next(m for m in [*f.transcript(chat.id)[1], *pending] if m.get('owner_answers'))
  content = message['content'].splitlines()
  start = next(i for i, line in enumerate(content) if line.startswith('- target'))
  assert content[start + 1:start + 1 + len(lines)] == lines
  if settles:
    answer = next(e for e in report if e['key'] == 'target')['answer']
    assert ('text' in answer) == ('text' in item)
    assert bool(answer.get('selected')) == bool(item.get('selected'))


@pytest.mark.parametrize('typed_by_owner', [True, False])
def test_only_the_owners_own_session_makes_typed_replies_citable(
    client, auth, chat, db, run_auth, no_wake, monkeypatch, typed_by_owner):
  # A guarded GitHub action may cite words typed on a card (owner_typed_messages).
  from app import owner_typed_messages
  from app.routes import chats_stream
  assert f.add(client, chat.id, run_auth, 'target', **f.APPROVAL).status_code == 200
  _show(chat, f.asking_run_id(chat))
  if not typed_by_owner:
    monkeypatch.setattr(chats_stream, 'is_owner_typed_principal', lambda _principal: False)
  assert f.answer(client, auth, chat.id, f.item('target', text='Yes, publish it')).status_code == 202
  [row] = [message for part in f.transcript(chat.id) for message in part if message.get('owner_answers')]
  assert bool(owner_typed_messages.stamped_by(chat.id, row)) is typed_by_owner
  # The agent is told to act on the words only where they can be.
  assert ('clearly choose' in row['content']) is typed_by_owner


def test_words_on_a_guarded_action_repeat_it_only_when_they_approve():
  note = requests._left_open_note({'id': 'r-1', 'typed_words': 'cite'}, typed=True)

  assert 'if they approve, repeat the action with owner_message request_id r-1' in note
  assert 'if they decline, take no action and withdraw this request' in note
