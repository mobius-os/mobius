/* The server's one owner-block anchor and its durable answer/closure records. */
import assert from 'node:assert/strict'
import { test } from 'node:test'
import {
  answeredBlockView, askedItem, heldAnswerCids, initialOwnerRequestsLocal, isAnswerRecord,
  isOwnerPendingMessage, ownerBlockAside, ownerBlockHome, ownerBlockPlace,
  ownerRequestsReducer, ownerRunStartedByOwner, recordPlaces, replyHostAt,
  rescuedDrafts, withOwnerBlock, withRecordsInPlace,
} from '../ownerRequests.js'

const rootOf = msg => msg.role === 'assistant' ? msg.id?.replace(/:assistant:[1-9]\d*$/, '') : null
const reply = id => ({ id, role: 'assistant' })
const owner = id => ({ id, role: 'user' })
const record = (id, anchor, answered = true) => ({ id, role: 'user', hidden: true,
  kind: 'continuation', owner_block_run_id: anchor,
  owner_answers: answered ? [{ key: id }] : [], owner_unanswered: answered ? [] : [{ id, kind: 'question', prompt: id, options: [] }] })
const place = (messages, askingRun, extra = {}) => ownerBlockPlace({ messages, rootOf, askingRun, turnStarting: false, ...extra })
const isOwnerMessage = msg => msg?.role === 'user' && !msg.hidden && msg.kind !== 'continuation'

// The aggregate's identity is not inferred from which requests remain open.
test('one server anchor survives mixed-run partial answers, focus and quiet turns', () => {
  const messages = [owner('u-a'), reply('rt-a'), owner('u-b'), reply('rt-b'),
    record('answer-b', 'rt-b'), reply('quiet')]
  assert.deepEqual(place(messages, 'rt-b'), { after: 3 })
  assert.deepEqual(place(messages, 'rt-b', { engaged: true }), { after: 3 })
  assert.deepEqual(place(messages, 'rt-b', { turnStarting: true, runningRoot: 'quiet' }), { after: 4 })
  assert.deepEqual(place(messages, 'missing'), { after: 5 }, 'an unloaded anchor falls to the window end')
})

test('the asking run anchors at its last loaded segment, even across a visible steer', () => {
  const messages = [owner('ask'), reply('rt-x'), owner('steer'), reply('rt-x:assistant:1')]
  assert.equal(ownerBlockHome(messages, { rootOf, askingRun: 'rt-x' }), 3)
  assert.deepEqual(place(messages, 'rt-x'), { after: 3 })
  const answered = [...messages, record('answer', 'rt-x')]
  assert.deepEqual([...recordPlaces(answered, { rootOf })], [[4, 3]], 'record shares the last segment anchor')
})

test('a shown revision changes words and anchor together, independent of any tab snapshot', () => {
  const messages = [owner('u-a'), reply('rt-a'), owner('u-b'), reply('rt-b'), reply('rt-c')]
  assert.deepEqual(place(messages, 'rt-b', { turnStarting: true, runningRoot: 'rt-c' }), { after: 3 })
  assert.deepEqual(place(messages, 'rt-c', { turnStarting: true, runningRoot: 'rt-c' }), { after: 4 })
  assert.deepEqual(place(messages, 'rt-c'), { after: 4 })
})

test('mixed-run answers B then A keep their saved order at the same block anchor', () => {
  const messages = [owner('ask-a'), reply('rt-a'), owner('ask-b'), reply('rt-b'),
    record('answer-b', 'rt-b'), record('answer-a', 'rt-b'), reply('rt-next')]
  const places = recordPlaces(messages, { rootOf })
  assert.deepEqual([...places], [[4, 3], [5, 3]])
  const rows = withRecordsInPlace(messages.map(msg => [msg.id]), places)
  assert.deepEqual(withOwnerBlock(rows, 5, 'BLOCK'),
    ['ask-a', 'rt-a', 'ask-b', 'rt-b', 'answer-b', 'answer-a', 'BLOCK', 'rt-next'])
})

test('a closed-unanswered server record uses the same placement and is recognized after reload', () => {
  const messages = [owner('ask'), reply('rt-ask'), reply('quiet'), record('closed', 'rt-ask', false)]
  assert.equal(isAnswerRecord(messages[3]), true)
  assert.deepEqual([...recordPlaces(messages, { rootOf })], [[3, 1]])
  assert.deepEqual(withRecordsInPlace(messages.map(msg => [msg.id]), recordPlaces(messages, { rootOf })).flat(),
    ['ask', 'rt-ask', 'closed', 'quiet'])
  assert.equal(isAnswerRecord({ hidden: true, owner_answers: [], owner_unanswered: [] }), false)
  assert.equal(isAnswerRecord({ hidden: false, owner_answers: [{}] }), false)
})

test('legacy answer-during-run fallback stays before that run, without inventing an anchor', () => {
  const messages = [owner('ask'), reply('rt-ask'), owner('u2'), reply('rt-next'),
    { ...record('answer', null), answered_during_run: 'rt-next' }]
  assert.deepEqual([...recordPlaces(messages, { rootOf })], [[4, 1]])
})

test('only the current owner-started or steered run folds, never a historical owner turn', () => {
  const messages = [owner('ask'), reply('rt-ask'), owner('older'), reply('rt-owner'), reply('rt-helper')]
  assert.equal(ownerRunStartedByOwner(messages, 'rt-owner', rootOf, isOwnerMessage), true)
  assert.equal(ownerRunStartedByOwner(messages, 'rt-helper', rootOf, isOwnerMessage), false)
  assert.equal(ownerBlockAside({ startedByOwner: false, engaged: false }), false)
  assert.equal(ownerBlockAside({ startedByOwner: false, engaged: true }), false, 'blur cannot expose an old-owner fold')
  assert.equal(ownerBlockAside({ startedByOwner: true, engaged: false }), true)
  assert.equal(ownerBlockAside({ startedByOwner: true, engaged: true }), false)
  assert.equal(ownerBlockAside({ ownerQueued: true }), true)
  const steered = [...messages.slice(0, -1), reply('rt-helper:assistant:1'), owner('steer'), reply('rt-helper:assistant:2')]
  assert.equal(ownerRunStartedByOwner(steered, 'rt-helper', rootOf, isOwnerMessage), true)
})

test('the current folded line stays immediately before the live panel, no trace archive', () => {
  const rows = [['u'], ['ask'], ['record'], ['tail']]
  assert.deepEqual(withOwnerBlock(rows, 1, ['LINE', 'BLOCK']),
    ['u', 'ask', 'LINE', 'BLOCK', 'record', 'tail'])
  assert.deepEqual(withOwnerBlock(rows, -1, ['LINE', 'BLOCK']),
    ['LINE', 'BLOCK', 'u', 'ask', 'record', 'tail'])
  assert.deepEqual(withOwnerBlock(rows, null, ['LINE', 'BLOCK']), ['u', 'ask', 'record', 'tail'])
})

test('a reply footer follows the record, folded line and block placed at its tail', () => {
  const rows = [['u'], ['reply'], ['record'], ['tail']]
  const footers = new Map([[2, 'FOOT']])
  assert.deepEqual(withOwnerBlock(rows, 2, ['LINE', 'BLOCK'], footers).flat(),
    ['u', 'reply', 'record', 'LINE', 'BLOCK', 'FOOT', 'tail'])
  const groups = new Map([[1, { start: 1, end: 1 }]])
  const messages = [owner('u'), reply('rt'), record('answer', 'rt'), owner('next')]
  assert.deepEqual(replyHostAt(messages, 2, groups), { group: groups.get(1), tail: 2 })
})

test('the folded line uses only safe request labels and options', () => {
  const secret = { id: 'secret', kind: 'secret', prompt: 'ignored', secure_input: { title: 'Mail key', description: 'For mail', fields: [{ value: 'never' }] } }
  assert.deepEqual(askedItem(secret), { id: 'secret', kind: 'secret', prompt: 'Mail key', context: 'For mail', options: [] })
  const view = answeredBlockView([], [{ id: 'secret', kind: 'secret', prompt: 'Mail key', options: [] }])
  assert.equal(view.unanswered[0].prompt, 'Mail key')
})

test('a sent entry stays held until its turn ends; its record then takes over', () => {
  const request = { id: 'r-tone', kind: 'question', revision: 1, prompt: 'How formal?', options: [] }
  let local = ownerRequestsReducer(initialOwnerRequestsLocal(), { type: 'type', request, text: 'Casual' })
  local = ownerRequestsReducer(local, { type: 'submit', cid: 'cid-1',
    entries: [{ id: 'r-tone', index: 0, request, answer: local.drafts['r-tone'], files: [] }] })
  local = ownerRequestsReducer(local, { type: 'submit_ok' })
  local = ownerRequestsReducer(local, { type: 'turn', active: true })
  assert.deepEqual(heldAnswerCids(local), ['cid-1'])
  local = ownerRequestsReducer(local, { type: 'turn', active: false })
  assert.deepEqual(heldAnswerCids(local), [])
})

test('only typed text and finished files are rescued on authoritative closure', () => {
  const drafts = { a: { text: '  first  ' }, b: { selected: ['0'], text: '' }, c: { text: 'third' } }
  const files = [{ name: 'x.pdf', group: 'b', status: 'done' }, { name: 'y.pdf', group: 'b', status: 'uploading' }]
  const rescue = rescuedDrafts(['a', 'b', 'c'], drafts, files)
  assert.deepEqual(rescue.ids, ['a', 'b', 'c'])
  assert.equal(rescue.text, 'first\n\nthird')
  assert.deepEqual(rescue.files.map(file => file.name), ['x.pdf'])
  assert.deepEqual(rescue.waiting.map(file => file.name), ['y.pdf'])
})

test('only a genuine owner pending message can fold the block', () => {
  assert.equal(isOwnerPendingMessage({ role: 'user', content: 'hi', cid: 'c1', queued: true }), true)
  for (const row of [{ role: 'user', hidden: true }, { role: 'user', held: true },
    { role: 'user', recoveryAvailable: true }, { role: 'user', kind: 'continuation' },
    { role: 'user', _initiated_by_app_id: 4 }, null]) assert.equal(isOwnerPendingMessage(row), false)
})
