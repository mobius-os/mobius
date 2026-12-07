import assert from 'node:assert/strict'
import { test } from 'node:test'
import {
  answerAttachments, answerItems, asideReply, initialOwnerRequestsLocal, ownerRequestsReducer as reduce, ownerRequestsView as view,
  isRestartPress, restartPressOutcome, answeredBlockView, recordedRestartIds,
} from '../ownerRequests.js'

// The owner-requests block's pure model: every entry has one named state, and
// every owner action or network outcome is one reducer transition.

const tone = { id: 'r-tone', key: 'tone', kind: 'question', revision: 1, prompt: 'How formal?', options: [] }
const regions = {
  id: 'r-regions', key: 'regions', kind: 'question', revision: 1, prompt: 'Which regions?', multiple: true,
  options: [{ id: '0', label: 'EU' }, { id: '1', label: 'US' }],
}
const publish = {
  id: 'r-publish', key: 'publish', kind: 'approval', revision: 1, prompt: 'Publish the notes?', action_key: 'notes:publish',
  options: [{ id: '0', label: 'Publish' }, { id: '1', label: 'Not now' }],
}
const restart = { id: 'r-restart', key: 'restart', kind: 'restart', revision: 1, prompt: 'Restart Möbius now?', options: [] }
const secret = {
  id: 'r-secret', key: 'mail', kind: 'secret', revision: 1, prompt: 'Mail key', state: { status: 'pending' },
  secure_input: { title: 'Mail key', fields: [{ name: 'api_key', label: 'API key', type: 'password' }] },
}
const all = [tone, regions, publish, restart, secret]

const run = (actions, local = initialOwnerRequestsLocal()) => actions.reduce(reduce, local)
const stateOf = (requests, local, id) => view(requests, local).entries.find(entry => entry.id === id)?.state
const entryOf = (requests, local, id) => view(requests, local).entries.find(entry => entry.id === id)
const submitting = (requests, local) => ({
  type: 'submit', cid: 'cid-1', entries: view(requests, local).entries.filter(entry => entry.state === 'drafted'),
})

// [what happens, requests shown, actions, entry, expected state]
const table = [
  ['a fresh question is offered', all, [], tone.id, 'offered'],
  ['typing drafts it', all, [{ type: 'type', request: tone, text: 'Casual' }], tone.id, 'drafted'],
  ['clearing the text offers it again', all, [{ type: 'type', request: tone, text: 'x' }, { type: 'type', request: tone, text: '  ' }], tone.id, 'offered'],
  ['a pick drafts a multi-select', all, [{ type: 'pick', request: regions, optionId: '0' }], regions.id, 'drafted'],
  ['picking it again leaves it offered', all, [{ type: 'pick', request: regions, optionId: '0' }, { type: 'pick', request: regions, optionId: '0' }], regions.id, 'offered'],
  ['a reword marks an old draft updated', [{ ...tone, revision: 2 }], [{ type: 'type', request: tone, text: 'Casual' }], tone.id, 'updated'],
  ['editing an updated draft drafts it again', [{ ...tone, revision: 2 }], [{ type: 'type', request: tone, text: 'Casual' }, { type: 'type', request: { ...tone, revision: 2 }, text: 'Formal' }], tone.id, 'drafted'],
  ['an approval option drafts it', all, [{ type: 'pick', request: publish, optionId: '0' }], publish.id, 'drafted'],
  ['a restart reply drafts it', all, [{ type: 'type', request: restart, text: 'Not yet' }], restart.id, 'drafted'],
  ['picking Restart now drafts the press', all, [{ type: 'pick', request: restart, optionId: 'restart' }], restart.id, 'drafted'],
  ['a pending secret is open', all, [], secret.id, 'secret_open'],
  ['a consuming secret shows progress', [{ ...secret, state: { status: 'consuming' } }], [], secret.id, 'secret_consuming'],
  ['a secret this tab entered stays as entered', [], [{ type: 'secret_done', entry: { id: secret.id, request: secret, index: 0 }, status: 'filled' }], secret.id, 'secret_done'],
  ['pressing Restart now', all, [{ type: 'press', entry: { id: restart.id, request: restart, index: 3 } }], restart.id, 'restart_pressing'],
  ['a confirmed press', [], [{ type: 'press', entry: { id: restart.id, request: restart, index: 0 } }, { type: 'press_ok', id: restart.id }], restart.id, 'restart_requested'],
  ['a failed press the chat recorded', [], [{ type: 'press', entry: { id: restart.id, request: restart, index: 0 } }, { type: 'press_failed', id: restart.id, outcome: 'recorded' }], restart.id, 'restart_requested'],
  ['a failed press still offered', all, [{ type: 'press', entry: { id: restart.id, request: restart, index: 3 } }, { type: 'press_failed', id: restart.id, outcome: 'offered' }], restart.id, 'offered'],
]

for (const [name, requests, actions, id, expected] of table) {
  test(`state: ${name}`, () => {
    assert.equal(stateOf(requests, run(actions), id), expected)
  })
}

test('submit, accept and the end of the turn it started: sending, sent, then gone', () => {
  let local = run([{ type: 'type', request: tone, text: 'Casual' }])
  local = reduce(local, submitting(all, local))
  assert.equal(stateOf(all, local, tone.id), 'sending')
  assert.equal(view(all, local).submit.label, 'Submitting…')
  // The server's list drops the answered request before the 202 arrives.
  const rest = all.filter(request => request !== tone)
  assert.equal(stateOf(rest, local, tone.id), 'sending', 'it keeps its place while in flight')
  local = reduce(local, { type: 'submit_ok' })
  assert.equal(stateOf(rest, local, tone.id), 'sent')
  assert.equal(entryOf(rest, local, tone.id).index, 0, 'it stays where it was')
  assert.equal(local.drafts[tone.id], undefined, 'its draft is done with')
  local = reduce(local, { type: 'turn', active: true })
  assert.equal(stateOf(rest, local, tone.id), 'sent')
  local = reduce(local, { type: 'turn', active: false })
  assert.equal(stateOf(rest, local, tone.id), undefined, 'once that turn ends only the history row shows it')
})

test('a turn that ends before the answer was seen running does not take the answer away', () => {
  let local = run([{ type: 'type', request: tone, text: 'Casual' }])
  local = reduce(reduce(local, submitting(all, local)), { type: 'submit_ok' })
  local = reduce(local, { type: 'turn', active: false })
  assert.equal(stateOf([], local, tone.id), 'sent')
})

test('an answer sent while a turn already runs leaves when that turn ends', () => {
  let local = run([{ type: 'turn', active: true }, { type: 'type', request: tone, text: 'Casual' }])
  local = reduce(reduce(local, submitting(all, local)), { type: 'submit_ok' })
  assert.equal(stateOf([], local, tone.id), 'sent')
  local = reduce(local, { type: 'turn', active: false })
  assert.equal(stateOf([], local, tone.id), undefined)
})

test('an answer whose turn ended while it was in flight leaves when it is accepted', () => {
  let local = run([{ type: 'turn', active: true }, { type: 'type', request: tone, text: 'Casual' }])
  local = reduce(local, submitting(all, local))
  local = reduce(local, { type: 'turn', active: false })
  assert.equal(stateOf([], local, tone.id), 'sending', 'still in flight')
  local = reduce(local, { type: 'submit_ok' })
  assert.equal(stateOf([], local, tone.id), undefined)
})

test('a file alone answers a question at the wording it was attached to', () => {
  const file = { id: 'f1', name: 'brief.pdf', status: 'done', group: tone.id }
  const local = run([{ type: 'attach', request: tone }, { type: 'files', files: [file] }])
  assert.equal(stateOf(all, local, tone.id), 'drafted')
  const reworded = all.map(request => request === tone ? { ...tone, revision: 2, prompt: 'How formal, given the audience?' } : request)
  assert.equal(stateOf(reworded, local, tone.id), 'updated', 'never sent at the new wording unconfirmed')
  const uploading = run([{ type: 'attach', request: tone }, { type: 'files', files: [{ ...file, status: 'uploading' }] }])
  assert.equal(stateOf(all, uploading, tone.id), 'offered', 'an upload in flight answers nothing yet')
})

test('a restart requested stays after a turn ends', () => {
  const local = run([
    { type: 'press', entry: { id: restart.id, request: restart, index: 0 } }, { type: 'press_ok', id: restart.id },
    { type: 'turn', active: true }, { type: 'turn', active: false },
  ])
  assert.equal(stateOf([], local, restart.id), 'restart_requested')
})

test('a requested restart leaves the block once an answer record shows its press, and only then', () => {
  const pressed = run([
    { type: 'press', entry: { id: restart.id, request: restart, index: 0 } }, { type: 'press_ok', id: restart.id },
  ])
  // A record of other answers says nothing about the press.
  assert.equal(reduce(pressed, { type: 'recorded', ids: [] }), pressed)
  assert.equal(stateOf([], reduce(pressed, { type: 'recorded', ids: [tone.id] }), restart.id), 'restart_requested')
  // Shown in a record (requested or restarted), it is drawn there, not here.
  assert.equal(entryOf([], reduce(pressed, { type: 'recorded', ids: [restart.id] }), restart.id), undefined)
  // A press still on its way stays: nothing records it yet.
  const pressing = run([{ type: 'press', entry: { id: restart.id, request: restart, index: 0 } }])
  assert.equal(stateOf([], reduce(pressing, { type: 'recorded', ids: [restart.id] }), restart.id), 'restart_pressing')
})

test('a record shows a pressed restart answered, as it stands, and names it among recorded presses', () => {
  const asked = { id: restart.id, kind: 'restart', prompt: restart.prompt, options: [] }
  const record = {
    hidden: true, cid: 'answer-1',
    owner_answers: [
      { key: 'tone', kind: 'question', text: 'Casual', asked: { id: tone.id, kind: 'question', prompt: tone.prompt, options: [] } },
      { key: 'restart', kind: 'restart', prompt: restart.prompt, restart: 'activated', asked },
    ],
  }
  const { entries, unanswered } = answeredBlockView(record.owner_answers, [])
  assert.deepEqual(unanswered, [])
  const shown = entries.find(entry => entry.id === restart.id)
  assert.equal(shown.restartStatus, 'activated')
  assert.deepEqual(shown.answer.selected, ['restart'], 'Restart now is the pick')
  assert.deepEqual(recordedRestartIds([record, { hidden: true, owner_answers: [record.owner_answers[0]] }, { role: 'user' }]),
    [restart.id])
})

test('a refusal as changed keeps every draft and marks the named entries', () => {
  let local = run([{ type: 'type', request: tone, text: 'Casual' }, { type: 'pick', request: publish, optionId: '1' }])
  local = reduce(local, submitting(all, local))
  local = reduce(local, { type: 'submit_refused', code: 'request_changed', requestIds: [publish.id] })
  assert.equal(stateOf(all, local, publish.id), 'changed')
  assert.equal(stateOf(all, local, tone.id), 'drafted')
  assert.deepEqual(local.drafts[publish.id].selected, ['1'])
  assert.equal(local.error, 'request_changed')
  assert.equal(local.cid, null, 'changed answers are a new submission')
  // The fresh list rewords it: the kept draft is now for an older revision.
  const reworded = all.map(request => (request === publish ? { ...publish, revision: 2 } : request))
  assert.equal(stateOf(reworded, local, publish.id), 'updated')
})

test('a submission that got no verdict keeps its cid, so a retry is the same answers', () => {
  let local = run([{ type: 'type', request: tone, text: 'Casual' }])
  local = reduce(local, submitting(all, local))
  local = reduce(local, { type: 'submit_refused', code: 'failed' })
  assert.equal(local.cid, 'cid-1')
  assert.equal(stateOf(all, local, tone.id), 'drafted')
  assert.equal(reduce(local, { type: 'type', request: tone, text: 'Formal' }).cid, null, 'edited answers are not')
})

test('Submit counts what it sends against every open answerable entry', () => {
  const cases = [
    [[], 'Submit', false],
    [[{ type: 'type', request: tone, text: 'a' }], 'Submit 1 of 4 answers', true],
    [[{ type: 'type', request: tone, text: 'a' }, { type: 'pick', request: regions, optionId: '1' }], 'Submit 2 of 4 answers', true],
    [[
      { type: 'type', request: tone, text: 'a' }, { type: 'pick', request: regions, optionId: '1' },
      { type: 'pick', request: publish, optionId: '0' }, { type: 'type', request: restart, text: 'later' },
    ], 'Submit', true],
  ]
  for (const [actions, label, ready] of cases) {
    const { submit } = view(all, run(actions))
    assert.deepEqual([submit.label, submit.ready, submit.visible], [label, ready, true])
  }
  const onlySecret = view([secret], initialOwnerRequestsLocal()).submit
  assert.equal(onlySecret.visible, false, 'a secret acts on its own controls')
})

test('after everything was sent Submit stays in place, as Submitted', () => {
  let local = run([{ type: 'type', request: tone, text: 'a' }])
  local = reduce(reduce(local, submitting([tone], local)), { type: 'submit_ok' })
  assert.deepEqual(view([], local).submit, { visible: true, ready: false, count: 0, total: 0, label: 'Submitted' })
})

test('answer items carry option ids and typed text, never labels, and a restart only text', () => {
  const local = run([
    { type: 'pick', request: regions, optionId: '1' }, { type: 'pick', request: regions, optionId: '0' },
    { type: 'type', request: regions, text: 'and APAC' },
    { type: 'type', request: publish, text: 'Publish' },
    { type: 'type', request: restart, text: 'Tonight' },
  ])
  const sent = view(all, local).entries.filter(entry => entry.state === 'drafted')
  assert.deepEqual(answerItems(sent), [
    { request_id: regions.id, revision: 1, selected: ['1', '0'], text: 'and APAC' },
    // Text that reads like an option is still only text: it never approves.
    { request_id: publish.id, revision: 1, text: 'Publish' },
    { request_id: restart.id, revision: 1, text: 'Tonight' },
  ])
})

test('Restart now and a reply instead are alternatives, and only the reply is an answer item', () => {
  const picked = run([{ type: 'type', request: restart, text: 'Tonight' }, { type: 'pick', request: restart, optionId: 'restart' }])
  // The reply is set aside, not destroyed: kept in the draft, never sent.
  assert.deepEqual(picked.drafts[restart.id], { selected: ['restart'], text: 'Tonight', revision: 1 })
  const entry = view(all, picked).entries.find(item => item.id === restart.id)
  assert.equal(isRestartPress(entry), true, 'sent as a press, through its own endpoint')
  assert.equal(entry.replyAside, true)
  assert.deepEqual(asideReply(entry), { text: 'Tonight', files: [] })
  const held = reduce(picked, { type: 'press', entry }).held[restart.id]
  assert.deepEqual(held.answer, { selected: ['restart'], text: '', revision: 1 }, 'shown pressed without the reply')
  const typed = reduce(picked, { type: 'type', request: restart, text: 'Tomorrow' })
  assert.deepEqual(typed.drafts[restart.id].selected, [])
  assert.equal(isRestartPress(view(all, typed).entries.find(item => item.id === restart.id)), false)
  // A confirmed press leaves no draft to press again.
  const pressed = reduce(reduce(picked, { type: 'press', entry }), { type: 'press_ok', id: restart.id })
  assert.equal(pressed.drafts[restart.id], undefined)
})

test('an approval is decided by one option at a time', () => {
  const local = run([{ type: 'pick', request: publish, optionId: '0' }, { type: 'pick', request: publish, optionId: '1' }])
  assert.deepEqual(local.drafts[publish.id].selected, ['1'])
})

test('a reworded request drops the old picks but keeps the typed text', () => {
  const reworded = { ...publish, revision: 2 }
  const local = run([
    { type: 'pick', request: publish, optionId: '0' }, { type: 'type', request: publish, text: 'with the summary' },
    { type: 'type', request: reworded, text: 'with the summary.' },
  ])
  assert.deepEqual(local.drafts[publish.id], { selected: [], text: 'with the summary.', revision: 2 })
})

test('a request asked again after it was sent shows as asked now', () => {
  let local = run([{ type: 'type', request: tone, text: 'a' }])
  local = reduce(reduce(local, submitting([tone], local)), { type: 'submit_ok' })
  assert.equal(stateOf([{ ...tone, revision: 2 }], local, tone.id), 'offered')
})

test('a failed press is judged by the chat read once after it', () => {
  const error = { code: 'restart_unavailable' }
  assert.equal(restartPressOutcome([], restart, {}), 'recorded')
  assert.equal(restartPressOutcome([restart], restart, {}), 'offered')
  assert.equal(restartPressOutcome([restart], restart, error), 'unavailable')
  assert.equal(restartPressOutcome([{ ...restart, revision: 2 }], restart, {}), 'gone')
  assert.equal(restartPressOutcome([restart], restart, { status: 403 }), 'forbidden', 'a refusal by permission is final')
})

// A pick and the owner's reply: on an approval, a restart and a one-choice
// question one of them is the answer; with several choices, both are.
const tier = {
  id: 'r-tier', key: 'tier', kind: 'question', revision: 1, prompt: 'Which tier?',
  options: [{ id: 'a', label: 'Basic' }, { id: 'b', label: 'Pro' }],
}
const both = [tier, regions, publish, restart]
const done = (group, name) => ({ id: `f-${name}`, name, size: 1, mime_type: 'text/plain', status: 'done', group })

for (const request of [publish, tier]) {
  test(`${request.kind === 'approval' ? 'an approval' : 'a one-choice question'}: picking sets the reply aside, typing takes it back`, () => {
    const option = request.options[0].id
    let local = run([{ type: 'type', request, text: 'what does this mean?' }, { type: 'pick', request, optionId: option }])
    local = reduce(local, { type: 'files', files: [done(request.id, 'notes.txt')] })
    let entry = entryOf(both, local, request.id)
    assert.equal(entry.state, 'drafted')
    assert.equal(entry.replyAside, true, 'the pick is the answer')
    assert.deepEqual(local.drafts[request.id].text, 'what does this mean?', 'the typed text is kept')
    assert.deepEqual(answerItems([entry]), [{ request_id: request.id, revision: 1, selected: [option] }], 'only the pick is sent')
    assert.deepEqual(answerAttachments([entry]), [], 'files belong to the reply set aside')
    assert.deepEqual(asideReply(entry), { text: 'what does this mean?', files: [done(request.id, 'notes.txt')] })
    const held = reduce(local, { type: 'submit', cid: 'c', entries: [entry] }).held[request.id]
    assert.equal(held.answer.text, '', 'shown as sent without the reply set aside')
    assert.deepEqual(held.files, [])

    // Typing again makes the reply the answer and clears the pick.
    local = reduce(local, { type: 'type', request, text: 'what does this mean? eli5' })
    entry = entryOf(both, local, request.id)
    assert.deepEqual(local.drafts[request.id].selected, [])
    assert.equal(entry.replyAside, false)
    assert.deepEqual(answerItems([entry]), [{ request_id: request.id, revision: 1, text: 'what does this mean? eli5' }])
    assert.equal(answerAttachments([entry]).length, 1)

    // Picking again sets it aside again; unpicking takes it back.
    local = reduce(local, { type: 'pick', request, optionId: option })
    assert.equal(entryOf(both, local, request.id).replyAside, true)
    local = reduce(local, { type: 'pick', request, optionId: option })
    assert.equal(entryOf(both, local, request.id).replyAside, false)
    assert.equal(local.drafts[request.id].text, 'what does this mean? eli5')

    // Attaching a file is replying: it clears the pick too.
    local = reduce(reduce(local, { type: 'pick', request, optionId: option }), { type: 'attach', request })
    assert.deepEqual(local.drafts[request.id].selected, [])

    // Clearing the text does not take a pick away.
    local = reduce(reduce(local, { type: 'pick', request, optionId: option }), { type: 'type', request, text: '' })
    assert.deepEqual(local.drafts[request.id].selected, [option])
  })
}

test('a restart reply typed after Restart now was picked clears the pick', () => {
  const local = run([{ type: 'pick', request: restart, optionId: 'restart' }, { type: 'type', request: restart, text: 'Tomorrow' }])
  const entry = entryOf(both, local, restart.id)
  assert.equal(isRestartPress(entry), false)
  assert.deepEqual(answerItems([entry]), [{ request_id: restart.id, revision: 1, text: 'Tomorrow' }])
})

test('several choices: picks and a typed reply together are the answer', () => {
  let local = run([{ type: 'pick', request: regions, optionId: '0' }, { type: 'type', request: regions, text: 'and APAC' }])
  local = reduce(local, { type: 'pick', request: regions, optionId: '1' })
  local = reduce(local, { type: 'files', files: [done(regions.id, 'map.png')] })
  const entry = entryOf(both, local, regions.id)
  assert.equal(entry.replyAside, false)
  assert.equal(asideReply(entry), null)
  assert.deepEqual(answerItems([entry]), [{ request_id: regions.id, revision: 1, selected: ['0', '1'], text: 'and APAC' }])
  assert.equal(answerAttachments([entry]).length, 1)
})

test('a reworded one-choice entry drops its pick, so its reply is the answer again', () => {
  const local = run([{ type: 'type', request: publish, text: 'why?' }, { type: 'pick', request: publish, optionId: '0' }])
  const entry = entryOf([{ ...publish, revision: 2 }], local, publish.id)
  assert.equal(entry.state, 'updated')
  assert.equal(entry.replyAside, false)
})
