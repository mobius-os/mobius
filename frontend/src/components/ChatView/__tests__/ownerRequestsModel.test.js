import assert from 'node:assert/strict'
import { test } from 'node:test'
import {
  answerAttachments, answerItems, asideReply, initialOwnerRequestsLocal, ownerRequestsReducer as reduce, ownerRequestsView as view,
  isRestartPress, restartPressOutcome, answeredBlockView, recordedSettlementIds, recordedSettlements,
  rescuedDrafts, pickOrReply, replySetAside, takesFiles,
  approvalChecklist, approvalHistory, approvingOption, canTick, checklistNote, linkedPrompt, heldPresses, withPressesInRecords, savedAnswerRecords, unlistedAnswerRecords, retriedCid,
  ownerBlockInUse, workedEntryIds, joinsTurnBefore,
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

test('someone else’s question waits: nothing of it is counted, sent or lost', () => {
  const forAlice = { ...regions, for: { role: 'guest', handle: '@alice' } }
  const local = run([{ type: 'type', request: tone, text: 'Casual' }, { type: 'pick', request: regions, optionId: '0' }])
  const seen = viewer => view([tone, forAlice], local, undefined, viewer)
  const owner = seen({ role: 'owner' })
  assert.deepEqual(owner.entries.map(entry => entry.state), ['drafted', 'waiting'])
  assert.equal(owner.entries[1].answer, null)
  assert.deepEqual([owner.submit.count, owner.submit.total, owner.submit.label], [1, 1, 'Submit'])
  // The person it is for sees their own draft of it.
  assert.deepEqual(seen({ role: 'guest', handle: '@Alice' }).entries.map(entry => entry.state), ['drafted', 'drafted'])
  assert.equal(view([forAlice], initialOwnerRequestsLocal()).submit.visible, false, 'nothing to submit, no Submit')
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

test('submit and accept: sending in place, then gone from the block at once, its record standing for it', () => {
  let local = run([{ type: 'type', request: tone, text: 'Casual' }])
  local = reduce(local, submitting(all, local))
  assert.equal(stateOf(all, local, tone.id), 'sending')
  assert.equal(view(all, local).submit.label, 'Submitting…')
  assert.equal(entryOf(all, local, tone.id).index, 0, 'it keeps its place while in flight')
  // The chat draws its record from the press, by the Submit's cid.
  const rest = all.filter(request => request !== tone)
  for (const requests of [all, rest]) {
    assert.equal(view(requests, local, new Set([local.cid])).entries.find(entry => entry.id === tone.id), undefined, 'never drawn beside its record')
  }
  local = reduce(local, { type: 'submit_ok' })
  assert.equal(stateOf(rest, local, tone.id), undefined)
  assert.equal(local.drafts[tone.id], undefined, 'its draft is done with')
  assert.deepEqual(local.held, {}, 'nothing of it is held for a turn')
})

test('an answer accepted while the list still lists it is not held either', () => {
  let local = run([{ type: 'type', request: tone, text: 'Casual' }])
  local = reduce(reduce(local, submitting(all, local)), { type: 'submit_ok' })
  assert.equal(stateOf([tone], local, tone.id), 'offered', 'only a later list can say it is still open')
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

test('a requested restart or entered secret leaves the block once an answer record shows it, and only then', () => {
  const pressed = run([
    { type: 'press', entry: { id: restart.id, request: restart, index: 0 } }, { type: 'press_ok', id: restart.id },
  ])
  const shown = (local, recorded) => view([], local, new Set(recorded)).entries.find(entry => entry.id === restart.id)?.state
  // A record of other answers says nothing about the press.
  assert.equal(shown(pressed, []), 'restart_requested')
  assert.equal(shown(pressed, [tone.id]), 'restart_requested')
  // Shown in a record (requested or restarted), it is drawn there, not here,
  // in the same render the record is: never twice, never a frame apart.
  assert.equal(shown(pressed, [restart.id]), undefined)
  // A press still on its way stays: nothing records it yet.
  const pressing = run([{ type: 'press', entry: { id: restart.id, request: restart, index: 0 } }])
  assert.equal(shown(pressing, [restart.id]), 'restart_pressing')
  const entered = run([{ type: 'secret_done', entry: { id: secret.id, request: secret, index: 0 }, status: 'filled' }])
  assert.equal(view([], entered).entries[0]?.state, 'secret_done')
  assert.equal(view([], entered, new Set([secret.id])).entries.length, 0)
})

test('a record shows a pressed restart answered, as it stands, and names it among recorded settlements', () => {
  const asked = { id: restart.id, kind: 'restart', prompt: restart.prompt, options: [] }
  const record = {
    hidden: true, cid: 'answer-1',
    owner_answers: [
      { key: 'tone', kind: 'question', text: 'Casual', asked: { id: tone.id, kind: 'question', prompt: tone.prompt, options: [] } },
      { key: 'restart', kind: 'restart', prompt: restart.prompt, restart: 'activated', asked },
    ],
  }
  const { entries } = answeredBlockView(record.owner_answers)
  const shown = entries.find(entry => entry.id === restart.id)
  assert.equal(shown.restartStatus, 'activated')
  assert.deepEqual(shown.answer.selected, ['restart'], 'Restart now is the pick')
  const settled = { hidden: true, owner_answers: [{ key: 'mail', kind: 'secret', text: 'filled', asked: { id: secret.id, kind: 'secret', prompt: 'Mail key' } }] }
  assert.deepEqual(recordedSettlementIds([record, settled, { hidden: true, owner_answers: [record.owner_answers[0]] }, { role: 'user' }]),
    [restart.id, secret.id, tone.id].sort())
  // A press the record has not reported yet settles nothing.
  assert.deepEqual(recordedSettlementIds([{ hidden: true, owner_answers: [{ ...record.owner_answers[1], restart: undefined }] }]), [])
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

test('a lost submission is held back from rescue only while its outcome is unknown', () => {
  let local = run([{ type: 'type', request: tone, text: 'Casual' }])
  local = reduce(local, submitting(all, local))
  const unknown = reduce(local, { type: 'submit_refused', code: 'failed' })
  assert.deepEqual(rescuedDrafts([tone.id], unknown.drafts, []).ids, [], 'unknown: most likely landed, not rescued unchanged')
  const edited = reduce(unknown, { type: 'type', request: tone, text: 'Formal' })
  assert.deepEqual(rescuedDrafts([tone.id], edited.drafts, []).ids, [tone.id], 'edited after: a new answer, rescued')
  const notSaved = reduce(local, { type: 'submit_refused', code: 'failed', notRecorded: true })
  assert.deepEqual(rescuedDrafts([tone.id], notSaved.drafts, []).ids, [tone.id], 'read as not saved: a closed request\'s draft is rescued as any')
  assert.equal(notSaved.cid, 'cid-1', 'a retry is still the same answers')
  assert.equal(notSaved.drafts[tone.id].text, 'Casual')
})

test('a submitted answer saved before its response is never rescued by a panel mounted again', () => {
  // The chat opened again (or its copy in the other workspace world mounted)
  // while the answer was on its way: the new panel starts from the saved
  // drafts alone, with no record of the send, and the request has closed
  // because it was answered.
  let local = run([{ type: 'type', request: tone, text: 'Formal' }])
  local = reduce(local, submitting(all, local))
  const remounted = initialOwnerRequestsLocal(JSON.parse(JSON.stringify(local.drafts)))
  assert.deepEqual(rescuedDrafts([tone.id], remounted.drafts, []), { ids: [], text: '', files: [], waiting: [] })
  // Typing it again in that panel is a new answer, rescued if it then closes.
  const retyped = reduce(remounted, { type: 'type', request: tone, text: 'Still missing' })
  assert.equal(rescuedDrafts([tone.id], retyped.drafts, []).text, 'Still missing')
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

test('after a pressed Restart now alone, Submit stays in place, as Submitted', () => {
  const local = run([{ type: 'press', entry: { id: restart.id, request: restart, index: 0 } }, { type: 'press_ok', id: restart.id }])
  assert.deepEqual(view([], local).submit, { visible: true, ready: false, count: 0, total: 0, label: 'Submitted' })
  let answered = run([{ type: 'type', request: tone, text: 'a' }])
  answered = reduce(reduce(answered, submitting([tone], answered)), { type: 'submit_ok' })
  assert.equal(view([], answered).submit.visible, false, 'accepted answers leave no foot: their record has its own')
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

test('with no record drawn for it, an answer on its way stays drawn in its place, whatever the list says', () => {
  let local = run([{ type: 'type', request: tone, text: 'Casual' }])
  local = reduce(local, submitting(all, local))
  const rest = all.filter(request => request !== tone)
  // The server publishes the new list before the answer's response.
  assert.equal(stateOf(rest, local, tone.id), 'sending')
  assert.equal(view(rest, local).entries[0].id, tone.id, 'in its place')
  assert.equal(stateOf(rest, reduce(local, { type: 'submit_ok' }), tone.id), undefined)
})

// The answers' commit publishes before its 202, so a read can bring their
// record while the response is still on its way: the record then stands for
// the answer, never the answer and its record together.
test('an answer on its way is drawn by its record alone once a read brings it before the response', () => {
  let local = run([{ type: 'type', request: tone, text: 'Casual' }])
  local = reduce(local, submitting(all, local))
  const record = { hidden: true, cid: local.cid, owner_answers: [{ key: 'tone', kind: 'question', text: 'Casual',
    asked: { id: tone.id, kind: 'question', prompt: tone.prompt, options: [] } }] }
  const recorded = new Set(recordedSettlements([record]))
  const rest = all.filter(request => request !== tone)
  assert.equal(view(rest, local, recorded).entries.find(entry => entry.id === tone.id), undefined)
  assert.equal(view(all, local, recorded).entries.find(entry => entry.id === tone.id), undefined,
    'nor again as open, on a list that has not caught up with the record')
})

// A reply typed to an approval leaves it open, and its record names the same
// request. The approval sent later is still on its way until its own record.
test('a record of an earlier reply never stands for the answer on its way, nor closes the request', () => {
  const answered = (cid, more) => ({ role: 'user', hidden: true, kind: 'continuation', cid,
    owner_answers: [{ key: 'publish', kind: 'approval', asked: { id: publish.id, kind: 'approval', prompt: publish.prompt }, ...more }] })
  const earlier = answered('replied-1', { text: 'Who gets the email?', left_open: true })
  let local = run([{ type: 'pick', request: publish, optionId: '0' }])
  local = reduce(local, submitting([publish], local))
  const state = (requests, records) => view(requests, local, new Set(recordedSettlements(records))).entries[0]?.state
  assert.equal(state([publish], [earlier]), 'sending')
  assert.equal(state([], [earlier]), 'sending', 'also once the newer list closed it')
  assert.equal(state([], [earlier, answered(local.cid, { selected: ['Publish'] })]), undefined, 'its own record takes its place')
  assert.deepEqual(recordedSettlementIds([earlier]), [])
})

// The approvals checklist: a tick is the approving option, and only that.
const approval = (id, labels = ['Approve this exact action', 'Not now'], more = {}) => ({
  id, key: id, kind: 'approval', revision: 1, prompt: `Merge acme/notes#${id}`,
  options: labels.map((label, index) => ({ id: String(index), label })), ...more,
})
const [one, two, three] = ['1', '2', '3'].map(id => approval(id))
const tick = (requests, on = true) => ({ type: 'tick', requests, on })

test('a restart asked first stays last and is never part of Approve all', () => {
  const requests = [restart, one, tone, two, secret]
  const initial = view(requests, initialOwnerRequestsLocal())
  assert.deepEqual(initial.entries.map(entry => entry.id), ['1', '2', tone.id, secret.id, restart.id])
  assert.equal(requests[0], restart, 'the server list is not reordered')
  const local = run([tick(approvalChecklist(initial.entries).map(entry => entry.request))])
  const sent = submitting(requests, local)
  assert.deepEqual(answerItems(sent.entries).map(item => item.request_id), ['1', '2'])
  assert.equal(view(requests, local).submit.label, 'Approve all 2')
  assert.equal(view([restart, one, two], local).submit.label, 'Approve all 2')
  const pressing = reduce(local, { type: 'press', entry: initial.entries.at(-1) })
  assert.equal(view([one, tone, two, secret, regions], pressing).entries.at(-1).id, restart.id)
  const secondOnly = run([tick([two])])
  const sending = reduce(secondOnly, submitting(requests, secondOnly))
  assert.deepEqual(view([restart], sending).entries.map(entry => entry.id), ['2', restart.id])
})

test('a tick means the option beside "Not now", wherever it stands, and nothing when that is unclear', () => {
  assert.equal(approvingOption(one).id, '0')
  assert.equal(approvingOption(approval('r', ['Not now (keep it open)', 'Merge it'])).id, '1')
  for (const unclear of [['Merge', 'Squash', 'Not now'], ['Publish', 'Later'], ['Not now', 'Not now, ask me Friday'], []]) {
    assert.equal(approvingOption(approval('r', unclear)), null, unclear.join(' / '))
  }
  assert.equal(approvingOption({ ...one, kind: 'question' }), null, 'a question is never ticked as an approval')
})

test('approvals stand together where the first was asked; one alone is an ordinary entry', () => {
  const unclear = approval('u', ['Merge', 'Squash', 'Not now'])
  const { entries } = view([tone, one, regions, two, unclear, three], initialOwnerRequestsLocal())
  assert.deepEqual(entries.map(entry => entry.id), [tone.id, '1', '2', '3', regions.id, 'u'])
  assert.deepEqual(entries.map(entry => entry.index), [0, 1, 2, 3, 4, 5])
  assert.deepEqual(approvalChecklist(entries).map(entry => entry.id), ['1', '2', '3'])
  assert.deepEqual(approvalChecklist(view([tone, one], initialOwnerRequestsLocal()).entries), [])
})

test('an approval asked beside another stays a checklist row once it is alone, answered or open', () => {
  const answer = (given, left = []) => ({ role: 'user', hidden: true, owner_answers: given.map(asked => ({ kind: asked.kind, asked })), owner_unanswered: left })
  const history = approvalHistory([
    answer([one], [one]), answer([one], [tone, two]), answer([regions], [three]), { role: 'user', content: 'Hi' }, answer([two]),
  ])
  assert.deepEqual(history.listed, ['1', '2'])
  assert.deepEqual([...history.byRecord], [[1, '1'], [4, '2']], 'an earlier reply to the same request keeps its full height')
  const alone = view([tone, two], initialOwnerRequestsLocal()).entries
  assert.deepEqual(approvalChecklist(alone, ['1', '2']).map(entry => entry.id), ['2'])
  assert.deepEqual(approvalChecklist(alone, ['1']), [], 'never beside another: an ordinary entry')
})

test('ticking some sends only those approvals, each as its own answer at the revision shown', () => {
  const requests = [one, two, three]
  const local = run([tick([one, three])])
  const shown = view(requests, local)
  assert.equal(shown.submit.label, 'Approve 2 of 3')
  assert.deepEqual(answerItems(shown.entries.filter(entry => entry.state === 'drafted')), [
    { request_id: '1', revision: 1, selected: ['0'] }, { request_id: '3', revision: 1, selected: ['0'] }])
  assert.equal(view(requests, run([tick(requests)])).submit.label, 'Approve all 3')
  assert.equal(view(requests, run([tick([one]), tick([one], false)])).submit.ready, false, 'unticking takes it back')
})

test('the button says Approve only when approvals are all it sends', () => {
  const requests = [one, two, three]
  const declined = run([tick([one]), { type: 'pick', request: two, optionId: '1' }])
  assert.equal(view(requests, declined).submit.label, 'Submit 2 of 3 answers')
  const answered = run([tick([one]), { type: 'type', request: tone, text: 'Casual' }])
  assert.equal(view([tone, ...requests], answered).submit.label, 'Submit 2 of 4 answers')
})

test('Select all leaves a decline or a reply alone, and an old tick never covers a reworded approval', () => {
  const local = run([{ type: 'pick', request: one, optionId: '1' }, { type: 'type', request: two, text: 'Why now?' }, tick([three])])
  const entries = view([one, two, { ...three, revision: 2 }], local).entries
  assert.deepEqual(entries.map(canTick), [false, false, false])
  assert.deepEqual(entries.map(checklistNote), ['Not now', 'Replied', 'Updated'])
  assert.deepEqual(entries.filter(entry => entry.state === 'drafted').map(entry => entry.id), ['1', '2'], 'the reworded one is not sent')
  const reordered = { ...one, revision: 2, options: [{ id: '0', label: 'Not now' }, { id: '1', label: 'Merge it' }] }
  assert.equal(canTick(view([reordered, two], local).entries[0]), false, 'a decline of the older wording never turns into a yes')
  assert.equal(canTick(view([one, two], run([])).entries[0]), true)
})

test('an edit mode request is settled by Turn on or Not now alone: a pick sets a typed reply aside, and it takes no files', () => {
  const editMode = {
    id: 'r-edit', key: 'edit-mode', kind: 'edit_mode', revision: 1, prompt: 'Let the agent change Möbius itself?',
    context: 'Needed to: fix the sidebar', options: [{ id: '0', label: 'Turn on' }, { id: '1', label: 'Not now' }],
  }
  assert.equal(pickOrReply(editMode), true)
  assert.equal(takesFiles(editMode), false)
  assert.equal(replySetAside(editMode, { selected: ['0'], text: 'Why?' }), true)
  const local = run([{ type: 'pick', request: editMode, optionId: '0' }])
  assert.deepEqual(answerItems(view([editMode], local).entries), [{ request_id: 'r-edit', revision: 1, selected: ['0'] }])
})

test('a pull request the prompt names is linked in it, and every other link is left to list', () => {
  const pull = (repo, number) => ({ label: `${repo}#${number}`, url: `https://github.com/${repo}/pull/${number}` })
  const doc = { label: 'The plan', url: 'https://example.com/plan' }
  assert.deepEqual(linkedPrompt({ prompt: 'Squash and merge acme/notes.app#12', links: [pull('acme/notes.app', 12), doc] }),
    { prompt: 'Squash and merge [acme/notes.app#12](https://github.com/acme/notes.app/pull/12)', links: [doc] })
  assert.deepEqual(linkedPrompt({ prompt: 'Close acme/notes#123?', links: [pull('acme/notes', 12)] }).links, [pull('acme/notes', 12)], 'never part of a longer number')
  assert.deepEqual(linkedPrompt({ prompt: 'Merge Acme/Notes#1 and acme/notes#2', links: [pull('acme/notes', 1), pull('acme/notes', 2)] }).links, [])
  // A label never decides where a title leads: only the address does.
  const posing = { label: 'acme/notes#12', url: 'https://example.com/acme/notes/pull/12' }
  assert.deepEqual(linkedPrompt({ prompt: 'Merge acme/notes#12', links: [posing] }), { prompt: 'Merge acme/notes#12', links: [posing] })
  const code = { prompt: 'Run `gh pr merge acme/notes#12`?', links: [pull('acme/notes', 12)] }
  assert.deepEqual(linkedPrompt(code), code)
  assert.deepEqual(linkedPrompt({}), { prompt: '', links: [] })
})

// One Submit with an answer and Restart now is two requests, but one act: the
// restart is drawn as pressed from the Submit on, and goes back with it.
test('Restart now picked beside an answer reads as pressed from the Submit, and a refused Submit offers both again', () => {
  const drafted = run([
    { type: 'type', request: tone, text: 'Casual' }, { type: 'pick', request: restart, optionId: 'restart' },
  ])
  const sent = reduce(drafted, submitting(all, drafted))
  assert.equal(stateOf(all, sent, tone.id), 'sending')
  assert.equal(stateOf(all, sent, restart.id), 'restart_pressing')
  const refused = reduce(sent, { type: 'submit_refused', code: 'failed' })
  assert.equal(stateOf(all, refused, tone.id), 'drafted')
  assert.equal(stateOf(all, refused, restart.id), 'drafted', 'the pick is kept, not sent')
  // Accepted, the press's own request follows; it still names its Submit.
  const accepted = reduce(sent, { type: 'submit_ok' })
  const pressing = reduce(accepted, { type: 'press', entry: entryOf(all, drafted, restart.id) })
  assert.deepEqual(heldPresses(pressing.held), [{ id: restart.id, cid: 'cid-1', status: 'restart_pressing' }])
})

test('the record of the answers a press went out with shows it, before the server does', () => {
  const asked = { id: restart.id, kind: 'restart', prompt: restart.prompt, options: [] }
  const other = { id: publish.id, kind: 'approval', prompt: publish.prompt, options: [] }
  const record = { role: 'user', hidden: true, cid: 'cid-1', owner_answers: [{ kind: 'question' }], owner_unanswered: [other, asked] }
  const press = { id: restart.id, cid: 'cid-1', status: 'restart_pressing' }
  const [shown] = withPressesInRecords([record], [press])
  assert.deepEqual(shown.owner_unanswered, [other])
  assert.deepEqual([shown.owner_answers[1].restart, shown.owner_answers[1].asked.id], ['restart_pressing', restart.id])
  // The server's own projection, and records of other Submits, are left alone.
  const served = { ...record, owner_unanswered: [other], owner_answers: [...record.owner_answers, { kind: 'restart', restart: 'activated', asked }] }
  const earlier = { ...record, cid: 'cid-0' }
  const messages = [earlier, served]
  assert.equal(withPressesInRecords(messages, [press]), messages)
  // Something written between the two gave the press its own record: drawn there only.
  const own = { role: 'user', hidden: true, cid: `restart-press:${restart.id}`, owner_answers: [{ kind: 'restart', restart: 'restart_requested', asked }] }
  assert.deepEqual(withPressesInRecords([record, own], [press]), [record, own])
  // A press made alone is drawn by its own record as saved.
  const alone = [own]
  assert.equal(withPressesInRecords(alone, [{ id: restart.id, status: 'restart_requested' }]), alone)
})

test('a saved answer record is held until a newer whole read has neither its queue row nor its saved one', () => {
  const row = { role: 'user', hidden: true, cid: 'answer-1', ts: 5, owner_block_run_id: 'run-a', owner_answers: [{ kind: 'approval', asked: { id: 'r1' } }] }
  const typed = { role: 'user', cid: 'typed-1', ts: 6, content: 'And the summary?' }
  const none = new Map()
  const waiting = savedAnswerRecords(none, { pending_messages: [row, typed] })
  assert.deepEqual([...waiting.keys()], ['answer-1'], 'only answers, never a queued message')
  // A read of the queue alone cannot tell started from gone.
  assert.equal(savedAnswerRecords(waiting, { pending_messages: [] }), waiting)
  assert.equal(savedAnswerRecords(waiting, { requests: [] }), waiting, 'a value with no rows says nothing')
  const started = savedAnswerRecords(waiting, { pending_messages: [], messages: [{ ...row }] })
  assert.deepEqual([...waiting.values()], [row])
  assert.deepEqual([...started.values()], [{ ...row, opened: true }], 'saved: kept against an older read, and its turn started')
  assert.equal(savedAnswerRecords(started, { pending_messages: [row] }), started, 'which no other value takes back')
  assert.equal(savedAnswerRecords(waiting, { pending_messages: [], messages: [typed] }).size, 0, 'gone from both')
  assert.equal(savedAnswerRecords(none, { pending_messages: [], messages: [row] }), none, 'the transcript owns its own records')
})

test('a saved answer record is drawn once, after the last row, and never in a window of older history', () => {
  const row = { role: 'user', hidden: true, cid: 'answer-1', ts: 5, owner_answers: [{ kind: 'approval', asked: { id: 'r1' } }] }
  const saved = new Map([['answer-1', row]])
  const messages = [{ role: 'assistant', id: 'run-a' }, { role: 'assistant', id: 'run-b' }]
  assert.deepEqual(unlistedAnswerRecords(messages, saved), { opening: [], waiting: [row] })
  assert.deepEqual(unlistedAnswerRecords([...messages, { ...row }], saved), { opening: [], waiting: [] }, 'never twice')
  assert.deepEqual(unlistedAnswerRecords(messages, saved, null, { hasUnloadedNewer: true }), { opening: [], waiting: [] })
  // One whose own turn started stands above what that turn writes, even while
  // a read from before it was saved lacks its row.
  const opened = { ...row, opened: true }
  assert.deepEqual(unlistedAnswerRecords(messages, new Map([['answer-1', opened]])), { opening: [opened], waiting: [] })
  // The Submit on its way joins them until the saved one takes over.
  const sending = { row: { ...row, sending: true }, opens: true }
  assert.deepEqual(unlistedAnswerRecords(messages, new Map(), sending).opening.map(item => item.cid), ['answer-1'])
  assert.deepEqual(unlistedAnswerRecords(messages, new Map(), { ...sending, opens: false }).waiting.map(item => item.cid), ['answer-1'])
  assert.deepEqual(unlistedAnswerRecords(messages, saved, sending), { opening: [], waiting: [row] })
})

// While a turn runs the open requests step aside, unless the owner is in the
// middle of answering one (ownerBlockInUse).
const file = { id: 'f1', name: 'notes.txt', group: tone.id, status: 'uploading' }
for (const [what, expected, requests, local, worked] of [
  ['nothing touched', false, all, run([])],
  ['typed text', true, all, run([{ type: 'type', request: tone, text: 'Casual' }])],
  ['a pick', true, all, run([{ type: 'pick', request: publish, optionId: '0' }])],
  ['a pick undone', false, all, run([{ type: 'pick', request: publish, optionId: '0' }, { type: 'pick', request: publish, optionId: '0' }])],
  ['a file still uploading', true, all, run([{ type: 'files', files: [file] }])],
  ['focus in one, nothing entered', true, all, run([]), [secret.id]],
  ['an untouched secure input', false, [secret], run([])],
  ['a draft of a request no longer open', false, [publish], run([{ type: 'type', request: tone, text: 'Casual' }])],
  ['a draft for an older wording', true, [{ ...tone, revision: 2 }], run([{ type: 'type', request: tone, text: 'Casual' }])],
  ['a draft in a block set aside', false, [{ ...tone, muted: true }], run([{ type: 'type', request: tone, text: 'Casual' }])],
  ['focus in a block set aside', true, [{ ...tone, muted: true }], run([]), [tone.id]],
]) {
  test(`the owner is ${expected ? '' : 'not '}answering with ${what}`, () => {
    assert.equal(ownerBlockInUse(requests, local, worked), expected)
  })
}

test('an answer on its way is no longer being answered; another one begun beside it is', () => {
  const drafted = run([{ type: 'type', request: tone, text: 'Casual' }])
  const sent = reduce(drafted, submitting(all, drafted))
  assert.equal(ownerBlockInUse(all, sent), false)
  assert.equal(ownerBlockInUse(all, sent, [tone.id]), false, 'nor by focus left on it')
  assert.equal(ownerBlockInUse(all, reduce(sent, { type: 'type', request: regions, text: 'EU first' })), true)
})

test('the entries the owner is in: focus, or text only a field on the page holds', () => {
  const focused = {}
  const entry = (requestId, { holds = null, values = [] } = {}) => ({
    dataset: { requestId }, contains: node => node === holds, querySelectorAll: () => values.map(value => ({ value })) })
  const row = { querySelectorAll: () => [entry('a'), entry('b', { holds: focused }), entry('c', { values: ['', 'secret'] }), entry('d', { values: [''] })] }
  assert.deepEqual(workedEntryIds(row, focused), ['b', 'c'])
  assert.deepEqual(workedEntryIds(null), [])
})

test('only an answer saved before a message on its way is drawn above it', () => {
  const outcome = { cid: 'answers-1', ts: 10 }
  assert.equal(joinsTurnBefore(outcome, { ts: 20 }, true), true)
  assert.equal(joinsTurnBefore(outcome, { ts: 5 }, true), false, 'the message was first')
  assert.equal(joinsTurnBefore(outcome, { ts: 5 }, false), true, 'a slow clock on this device moves nothing')
  assert.equal(joinsTurnBefore(outcome, null, true), false)
})

// A PR set names the pull requests left ticked, outside the ordinary checklist.
const pullSet = {
  id: 'r-set', key: 'pull-set-x', kind: 'approval', revision: 1, prompt: 'Get these pull requests merged?',
  context: 'Untick any you want to leave out.\nThis allows the agent to: ask for reviews; push reviewed fixes; merge each one once its review and checks pass.\nEnds when all are merged or closed, or after 7 days.',
  options: [{ id: '0', label: 'Approve these pull requests' }, { id: '1', label: 'Not now' }],
  pull_set: { rows: [
    { id: 'p1', title: 'Fix the widget', repo: 'acme/widgets', number: 17, changes: { files: 3, added: 20, removed: 4 } },
    { id: 'p2', title: 'Speed up search', repo: 'acme/widgets', number: 18, changes: { files: 1, added: 2, removed: 0 } },
  ] },
}

test('a set card stays out of the approvals checklist and by default out of Submit', () => {
  const shown = view([pullSet, publish, { ...publish, id: 'r-other' }], initialOwnerRequestsLocal())
  assert.deepEqual(approvalChecklist(shown.entries).map(entry => entry.id), ['r-publish', 'r-other'])
  assert.equal(shown.submit.total, 2)
  const alone = view([pullSet], initialOwnerRequestsLocal())
  assert.equal(alone.submit.visible, false, 'its own buttons answer it')
})

test('only an explicitly included set joins ordinary approvals, never a restart by default', () => {
  const requests = [restart, one, two, pullSet]
  const scope = { type: 'rows', request: pullSet, rows: ['p2'] }
  const ordinary = run([tick([one, two]), scope])
  assert.deepEqual(view(requests, ordinary).drafted.map(entry => entry.id), ['1', '2'])
  const included = reduce(ordinary, { ...scope, include: true })
  const shown = view(requests, included)
  assert.equal(shown.submit.label, 'Approve 2 actions + 1 set')
  assert.deepEqual(answerItems(shown.drafted).at(-1), { request_id: 'r-set', revision: 1, selected: ['0'], rows: ['p2'] })
  assert.equal(view([pullSet, restart], included).submit.ready, false, 'a set alone has its own button')
  assert.equal(view([one, { ...pullSet, revision: 2 }], included).submit.count, 1, 'a revised set needs a fresh choice')
  const cleared = run([{ ...scope, include: true, rows: [] }, scope], included)
  assert.equal(view(requests, cleared).submit.count, 2, 'ticking again after clearing is not consent')
})

test('a set card keeps its ticks as its draft and its Approve sends exactly them', () => {
  const local = run([{ type: 'rows', request: pullSet, rows: ['p2'] }])
  const entry = entryOf([pullSet], local, pullSet.id)
  assert.deepEqual(entry.answer.rows, ['p2'])
  assert.deepEqual(answerItems([{ ...entry, answer: { selected: ['0'], rows: ['p2'] } }]),
    [{ request_id: 'r-set', revision: 1, selected: ['0'], rows: ['p2'] }])
  assert.deepEqual(answerItems([{ ...entry, answer: { selected: ['1'] } }]), [{ request_id: 'r-set', revision: 1, selected: ['1'] }])
  // Rows never ride along with an ordinary approval's answer.
  assert.deepEqual(answerItems([{ id: publish.id, request: publish, answer: { selected: ['0'], rows: ['p1'] } }]),
    [{ request_id: 'r-publish', revision: 1, selected: ['0'] }])
})

test('after a lost response, another answer to a set card is a new submission', () => {
  const entry = entryOf([pullSet], initialOwnerRequestsLocal(), pullSet.id)
  const approve = { ...entry, answer: { selected: ['0'], rows: ['p1', 'p2'] } }
  let local = reduce(initialOwnerRequestsLocal(), { type: 'submit', cid: 'cid-1', entries: [approve] })
  local = reduce(local, { type: 'submit_refused', code: 'failed' })
  assert.equal(retriedCid(local, [approve]), 'cid-1', 'the same answer again is a retry')
  assert.equal(retriedCid(local, [{ ...entry, answer: { selected: ['1'] } }]), null, 'Not now is not the Approve it follows')
  assert.equal(retriedCid(local, [{ ...entry, answer: { selected: ['0'], rows: ['p1'] } }]), null)
})

test('a set card is being answered only once a row is unticked, never by its boxes alone', () => {
  assert.equal(ownerBlockInUse([pullSet], run([])), false)
  assert.equal(ownerBlockInUse([pullSet], run([{ type: 'rows', request: pullSet, rows: ['p2'] }])), true)
  assert.equal(ownerBlockInUse([pullSet], run([{ type: 'rows', request: pullSet, rows: ['p1', 'p2'] }])), false, 'ticked again')
})

test('a set card\'s record keeps its rows and the ones ticked', () => {
  const { entries } = answeredBlockView([{ key: 'pull-set-x', kind: 'approval', prompt: pullSet.prompt, selected: ['Approve these pull requests'],
    chosen: ['0'], rows: ['p1'], set_card: 'r-set', asked: { id: 'r-set', kind: 'approval', prompt: pullSet.prompt, context: pullSet.context,
      options: pullSet.options, pull_set: pullSet.pull_set } }])
  assert.deepEqual(entries[0].request.pull_set, pullSet.pull_set)
  assert.deepEqual(entries[0].answer.rows, ['p1'])
})

test('the set card says what each row is and what Approve approves', async () => {
  const { approveLabel, endedNote, pullSetCopy, tickedRows } = await import('../PullSetCard.jsx')
  assert.equal(approveLabel(3), 'Approve 3 pull requests')
  assert.equal(approveLabel(1), 'Approve 1 pull request')
  assert.equal(approveLabel(0), 'Pick at least one')
  // Stopped, it says which of its pull requests can still merge.
  const queued = { ended: 'stopped', rows: pullSet.pull_set.rows.map(row => ({ ...row, ticked: true, state: 'queued' })) }
  assert.match(endedNote(queued, false), /#17 and #18 were already in the merge queue and can still merge\.$/)
  queued.rows[1].ticked = false
  assert.match(endedNote(queued, true), / acme\/widgets#17 was already in the merge queue and can still merge\.$/)
  queued.rows[0].state = 'merged'
  assert.doesNotMatch(endedNote(queued, false), /queue/)
  assert.deepEqual(pullSetCopy(pullSet).allows, ['ask for reviews', 'push reviewed fixes', 'merge each one once its review and checks pass'])
  assert.deepEqual(tickedRows({ request: pullSet, answer: null }), ['p1', 'p2'])
  assert.deepEqual(tickedRows({ request: pullSet, answer: { rows: [] } }), [])
})
