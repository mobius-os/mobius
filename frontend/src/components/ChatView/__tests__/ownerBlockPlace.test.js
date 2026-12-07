/* The server's one owner-block anchor and its durable answer/closure records. */
import assert from 'node:assert/strict'
import { test } from 'node:test'
import {
  answeredBlockView, askedItem, assistantReplyPaintsText, heldAnswerCids, initialOwnerRequestsLocal, isAnswerRecord,
  isOwnerPendingMessage, ownerBlockAside, ownerBlockIdentity, ownerBlockIdentityIndex, ownerBlockPlace, questionTracePlaces,
  ownerRequestsReducer, recordPlaces, replyHostAt,
  rescuedDrafts, withOwnerBlock, withRecordsInPlace,
} from '../ownerRequests.js'

const rootOf = msg => msg.role === 'assistant' ? msg.id?.replace(/:assistant:[1-9]\d*$/, '') : null
const reply = id => ({ id, role: 'assistant' })
const owner = id => ({ id, role: 'user' })
const record = (id, anchor, answered = true) => ({ id, role: 'user', hidden: true,
  kind: 'continuation', owner_block_run_id: anchor,
  owner_answers: answered ? [{ key: id }] : [], owner_unanswered: answered ? [] : [{ id, kind: 'question', prompt: id, options: [] }] })
const place = (messages, askingRun, extra = {}) => ownerBlockPlace({ messages, rootOf, askingRun, turnStarting: false, ...extra })

test('reply text reservation follows MsgContent’s rendered prose projection', () => {
  assert.equal(assistantReplyPaintsText({ blocks: [{ type: 'thinking', content: 'Working' }] }), false)
  assert.equal(assistantReplyPaintsText({ blocks: [{ type: 'question', question_id: 'q1',
    message: 'A visible closing explanation.', questions: [{ question: 'Proceed?', options: [] }] }] }), true)
  assert.equal(assistantReplyPaintsText({ content: 'A legacy reply.' }), true)
})

// Settled requests follow the newest reply, regardless of which run asked.
test('one open panel follows the newest finished reply', () => {
  const messages = [owner('u-a'), reply('rt-a'), owner('u-b'), reply('rt-b'),
    record('answer-b', 'rt-b'), reply('quiet')]
  assert.deepEqual(place(messages, 'rt-b'), { after: 5 })
  assert.deepEqual(place(messages, 'rt-b', { engaged: true }), { after: 5 })
  assert.deepEqual(place(messages, 'rt-b', { turnStarting: true, runningRoot: 'quiet' }), { after: 3 })
  assert.deepEqual(place(messages, 'missing'), { after: 5 }, 'an unloaded anchor falls to the window end')
})

test('the asking run anchors at its last loaded segment, even across a visible steer', () => {
  const messages = [owner('ask'), reply('rt-x'), owner('steer'), reply('rt-x:assistant:1')]
  assert.deepEqual(place(messages, 'rt-x'), { after: 3 })
  const answered = [...messages, record('answer', 'rt-x')]
  assert.deepEqual([...recordPlaces(answered, { rootOf })], [[4, 3]], 'record shares the last segment anchor')
})

test('a shown revision changes words and anchor together, independent of any tab snapshot', () => {
  const messages = [owner('u-a'), reply('rt-a'), owner('u-b'), reply('rt-b'), reply('rt-c')]
  assert.deepEqual(place(messages, 'rt-b', { turnStarting: true, runningRoot: 'rt-c' }), { after: 3 })
  assert.deepEqual(place(messages, 'rt-c', { turnStarting: true, runningRoot: 'rt-c' }), { after: 3 })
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

test('any running turn hides an unengaged panel, but focus keeps it live', () => {
  assert.equal(ownerBlockAside({ running: false, engaged: false }), false)
  assert.equal(ownerBlockAside({ running: false, engaged: true }), false)
  assert.equal(ownerBlockAside({ running: true, engaged: false }), true)
  assert.equal(ownerBlockAside({ running: true, engaged: true }), false)
  assert.equal(ownerBlockAside({ ownerQueued: true }), true)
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


test('original asking reply gets one trace as an open question moves, but none beside its live block', () => {
  const messages = [owner('u1'), reply('ask'), owner('u2'), reply('later')]
  const question = { id: 'q1', kind: 'question', prompt: 'Which tone?', options: [], asking_run_id: 'ask' }
  const atOrigin = questionTracePlaces(messages, [question], 1, true, { rootOf, places: new Map() })
  assert.equal(atOrigin.size, 0)
  const atLatest = questionTracePlaces(messages, [question], 3, true, { rootOf, places: new Map() })
  assert.deepEqual([...atLatest].map(([at, items]) => [at, items.map(item => item.prompt)]), [[1, ['Which tone?']]])
  const hidden = questionTracePlaces(messages, [question], 1, false, { rootOf, places: new Map() })
  assert.equal(hidden.get(1).length, 1, 'running while unpinned leaves one mark')
})

test('a same-origin open request hidden by its own answer turn gains a trace when the reserved slot ends', () => {
  const messages = [owner('u1'), reply('ask')]
  const question = { id: 'tone', kind: 'question', prompt: 'Which tone?', asking_run_id: 'ask' }
  const options = { rootOf, places: new Map() }
  const reserved = { sentOnly: true, reserveOpenSlots: true, showOpenEntries: false }
  const afterText = { sentOnly: true, reserveOpenSlots: false, showOpenEntries: false }
  assert.equal(questionTracePlaces(messages, [question], 1, reserved, options).size, 0,
    'the same-origin invisible slot protects geometry before first text')
  assert.deepEqual([...questionTracePlaces(messages, [question], 1, afterText, options)]
    .map(([at, items]) => [at, items.map(item => item.prompt)]), [[1, ['Which tone?']]])
})

test('an answer record at the asking reply replaces the mark; one elsewhere preserves it', () => {
  const q = { id: 'q1', kind: 'question', prompt: 'Which tone?', options: [], asking_run_id: 'ask' }
  const answer = { ...record('answer', 'later'), owner_answers: [{ asked: q }], owner_unanswered: [] }
  const messages = [owner('u1'), reply('ask'), owner('u2'), reply('later'), answer]
  assert.equal(questionTracePlaces(messages, [], null, false, { rootOf, places: new Map([[4, 1]]) }).size, 0)
  const later = questionTracePlaces(messages, [], null, false, { rootOf, places: new Map([[4, 3]]) })
  assert.equal(later.get(1)[0].prompt, 'Which tone?')
})

test('a saved unanswered-only closure gets the same origin mark after reload', () => {
  const q = { id: 'q1', kind: 'question', prompt: 'Which tone?', options: [], asking_run_id: 'ask' }
  const messages = [owner('u1'), reply('ask'), record('closed', 'ask', false)]
  messages[2].owner_unanswered = [q]
  const traces = questionTracePlaces(messages, [], null, false, { rootOf, places: recordPlaces(messages, { rootOf }) })
  assert.equal(traces.get(1)[0].prompt, 'Which tone?')
})

test('a later answer at the origin removes an earlier unanswered snapshot in either record order', () => {
  const q = { id: 'q1', kind: 'question', prompt: 'Which tone?', asking_run_id: 'ask' }
  const closed = { ...record('closed', 'ask', false), owner_unanswered: [q] }
  const answered = { ...record('answer', 'ask'), owner_answers: [{ asked: q }] }
  for (const tail of [[closed, answered], [answered, closed]]) {
    const messages = [reply('ask'), ...tail]
    assert.equal(questionTracePlaces(messages, [], null, false, { rootOf, places: recordPlaces(messages, { rootOf }) }).size, 0)
  }
})

test('held answer suppresses only its new trace, retaining earlier marks and their slots', () => {
  const older = { id: 'old', kind: 'question', prompt: 'Older?', asking_run_id: 'a' }
  const current = { id: 'new', kind: 'question', prompt: 'Current?', asking_run_id: 'b' }
  const messages = [reply('a'), { ...record('old-record', 'b', false), owner_unanswered: [older] }, reply('b'),
    { ...record('held', 'b'), cid: 'held-cid', owner_answers: [{ asked: current }] }]
  const traces = questionTracePlaces(messages, [], 2, true, { rootOf, places: recordPlaces(messages, { rootOf }), heldCids: new Set(['held-cid']) })
  assert.deepEqual([...traces].map(([at, items]) => [at, items.map(item => item.id)]), [[0, ['old']]])
})

test('held answer at B retains that same question’s original mark at A', () => {
  const question = { id: 'tone', kind: 'question', prompt: 'How formal?', asking_run_id: 'a' }
  const before = [reply('a'), reply('b')]
  const prior = questionTracePlaces(before, [question], 1, true, { rootOf, places: new Map() })
  const messages = [...before, { ...record('answer', 'b'), cid: 'held-tone', owner_answers: [{ asked: question }] }]
  const during = questionTracePlaces(messages, [], 1, false, {
    rootOf, places: recordPlaces(messages, { rootOf }), heldCids: new Set(['held-tone']),
  })
  assert.deepEqual([...during], [...prior])
})

test('a focused reply pin survives history prepend by saved identity, not index', () => {
  const before = [reply('a'), reply('b')]
  const identity = ownerBlockIdentity(before, 1, rootOf)
  assert.equal(ownerBlockIdentityIndex([owner('older'), reply('older-run'), ...before], identity), 3)
  assert.equal(ownerBlockIdentityIndex(before, ownerBlockIdentity([], null, rootOf)), null)
})
