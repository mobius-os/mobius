/* Where the block of open requests sits in the conversation, and what an
 * answer leaves where it was asked (ownerRequests.js). */
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { test } from 'node:test'
import {
  answeredBlockView, heldAnswerCids, initialOwnerRequestsLocal, isAnswerRecord, ownerBlockPlace,
  ownerRequestsReducer, rescuedDrafts, withLingering, withOwnerBlock, withRecordsInPlace,
} from '../ownerRequests.js'

const matches = (msg, i, key) => msg.id === key || msg.cid === key
const rootOf = msg => (msg.role === 'assistant' ? msg.id.replace(/:assistant:\d+$/, '') : null)
const isTurnStart = msg => msg.role === 'user'
const reply = id => ({ id, role: 'assistant' })
const owner = id => ({ id, role: 'user' })
const record = id => ({ id, role: 'user', hidden: true, kind: 'continuation', owner_answers: [{ key: 'tone' }] })
const place = (messages, more) => ownerBlockPlace({ messages, matches, rootOf, isTurnStart, rest: undefined, turnStarting: false, engaged: false, ...more })

test('at rest the block is the end of the conversation', () => {
  assert.deepEqual(place([owner('u1'), reply('a1')]), { moves: true, after: null })
  assert.deepEqual(place([owner('u1'), reply('a1')], { rest: 'u1' }), { moves: true, after: null })
})

test('while a turn writes, the block stays where the conversation ended and the turn is below it', () => {
  // The owner wrote again: their message and the reply come after the block.
  const typed = [owner('u1'), reply('a1'), owner('u2'), reply('a2-live')]
  assert.deepEqual(place(typed, { rest: 'a1', turnStarting: true }), { moves: false, after: 1 })
  // An answer started the turn: the block follows the answer's record, so a
  // record another tab shows sits above the block, as answered there.
  const answered = [owner('u1'), reply('a1'), record('ans-1'), reply('a2-live')]
  assert.deepEqual(place(answered, { rest: 'a1', turnStarting: true }), { moves: false, after: 2 })
  // An empty conversation at rest: before every row.
  assert.deepEqual(place([owner('u1')], { rest: null, turnStarting: true }), { moves: false, after: -1 })
  // A rest row no longer loaded: the end.
  assert.deepEqual(place(typed, { rest: 'gone', turnStarting: true }), { moves: false, after: null })
})

test('the running run places the block, however its turn started and wherever it was opened', () => {
  // A queued message started the next turn right after another: the block
  // follows the turn that last offered it, not the remembered idle row.
  const backToBack = [owner('u1'), reply('r1:assistant:1'), owner('u2'), reply('r2:assistant:1')]
  assert.deepEqual(place(backToBack, { rest: 'u1', turnStarting: true, runningRoot: 'r2' }), { moves: false, after: 1 })
  // A steer inside the running turn does not pull the block into it.
  const steered = [owner('u1'), reply('a1'), owner('u2'), reply('r2:assistant:1'), owner('steer'), reply('r2:assistant:2')]
  assert.deepEqual(place(steered, { turnStarting: true, runningRoot: 'r2' }), { moves: false, after: 1 })
  // An answer started it: after that answer's record.
  const answered = [owner('u1'), reply('a1'), record('ans-1'), reply('r2:assistant:1')]
  assert.deepEqual(place(answered, { turnStarting: true, runningRoot: 'r2' }), { moves: false, after: 2 })
  // A row matched by another identity it carries (an optimistic cid).
  assert.deepEqual(place([owner('u1'), { id: 'db-7', cid: 'c-7', role: 'assistant' }, owner('u2')], { rest: 'c-7', turnStarting: true }), { moves: false, after: 1 })
})

test('an answer sent while a run wrote below the block keeps its record where the block was', () => {
  const messages = [owner('u1'), reply('a1'), owner('u2'), reply('r2:assistant:1'), { ...record('ans'), answered_during_run: 'r2' }, reply('r3:assistant:1')]
  const rows = messages.map(msg => [msg.id])
  assert.deepEqual(withRecordsInPlace(messages, rows, rootOf).flat(), ['u1', 'a1', 'ans', 'u2', 'r2:assistant:1', 'r3:assistant:1'])
  // Older records, and those sent at rest, stay where they are.
  const plain = [owner('u1'), reply('a1'), record('ans'), reply('r2:assistant:1')]
  assert.equal(withRecordsInPlace(plain, plain.map(msg => [msg.id]), rootOf).flat().join(), 'u1,a1,ans,r2:assistant:1')
})

test('a chat opened mid-turn puts the block before the message that started the turn', () => {
  const typed = [owner('u1'), reply('a1'), owner('u2'), reply('a2-live')]
  assert.deepEqual(place(typed, { turnStarting: true }), { moves: false, after: 1 })
  const answered = [owner('u1'), reply('a1'), { ...record('ans-1'), role: 'user' }, reply('a2-live')]
  assert.deepEqual(place(answered, { turnStarting: true, isTurnStart: msg => msg.role === 'user' }), { moves: false, after: 2 })
})

test('when the turn ends the block moves to the new end, but never while the owner is in it', () => {
  const ended = [owner('u1'), reply('a1'), owner('u2'), reply('a2')]
  assert.deepEqual(place(ended, { rest: 'a1', turnStarting: false, engaged: true }), { moves: false, after: 1 })
  assert.deepEqual(place(ended, { rest: 'a1', turnStarting: false, engaged: false }), { moves: true, after: null })
})

test('the block is placed into the rows as one keyed item', () => {
  const rows = [['p0', 'r0'], [], ['p2', 'r2']]
  assert.deepEqual(withOwnerBlock(rows, 0, 'B'), ['p0', 'r0', 'B', 'p2', 'r2'])
  assert.deepEqual(withOwnerBlock(rows, -1, 'B'), ['B', 'p0', 'r0', 'p2', 'r2'])
  assert.deepEqual(withOwnerBlock(rows, null, 'B'), ['p0', 'r0', 'p2', 'r2'], 'the caller adds it at the end')
  const source = readFileSync(new URL('../ChatView.jsx', import.meta.url), 'utf8')
  assert.match(source, /\.\.\.withOwnerBlock\(withTraces\(withRecordsInPlace\(displayedMessages, displayedMessages\.map\([\s\S]*?\}\), assistantReplyRoot\), ownerTraceRows\), ownerBlockAfter, ownerBlock\),/)
  assert.doesNotMatch(source, /\[peerRows[,\]]/, 'peer rows join the keyed list, so a moving block remounts nothing after it')
  assert.match(source, /ownerBlockAfter == null && ownerAsideTrace,\n\s*ownerBlockAfter == null && ownerBlock,\n\s*\]\}\n\s*<\/ul>/, 'at rest it is the last item of the same list')
  assert.doesNotMatch(source, /OwnerAnswersItem|You answered/)
})

test('an answer record is a hidden continuation with answers', () => {
  assert.equal(isAnswerRecord(record('x')), true)
  assert.equal(isAnswerRecord({ hidden: true, owner_answers: [] }), false)
  assert.equal(isAnswerRecord({ hidden: false, owner_answers: [{}] }), false)
})

test('a record shows the answered entries in the block shape, and folds the rest', () => {
  const asked = { id: 'r-regions', kind: 'question', prompt: 'Which regions?', multiple: true,
    options: [{ id: '0', label: 'EU' }, { id: '1', label: 'US', description: 'All states' }] }
  const view = answeredBlockView([
    { key: 'regions', kind: 'question', prompt: 'Which regions?', selected: ['US'], chosen: ['1'], text: 'and APAC', asked },
    { key: 'tone', kind: 'question', prompt: 'How formal?', text: 'Plain', files: ['brief.pdf'],
      asked: { id: 'r-tone', kind: 'question', prompt: 'How formal?', options: [] } },
  ], [
    { id: 'r-publish', kind: 'approval', prompt: 'Publish?', options: [{ id: '0', label: 'Publish' }] },
    { id: 'r-title', kind: 'question', prompt: 'Title?', options: [] },
  ], [{ name: 'brief.pdf', request_id: 'r-tone' }, { name: 'other.pdf' }])
  assert.deepEqual(view.entries.map(entry => [entry.id, entry.state, entry.answer, entry.files.map(file => file.name)]), [
    ['r-regions', 'sent', { selected: ['1'], text: 'and APAC' }, []],
    ['r-tone', 'sent', { selected: [], text: 'Plain' }, ['brief.pdf']],
  ])
  assert.deepEqual(view.entries[0].request, { id: 'r-regions', kind: 'question', prompt: 'Which regions?', multiple: true,
    options: [{ id: '0', label: 'EU' }, { id: '1', label: 'US', description: 'All states' }] })
  assert.deepEqual(view.unanswered.map(item => item.prompt), ['Publish?', 'Title?'])
  assert.equal(view.byParticipant, false)
})

test('a record saved before answers kept their request shows its picks as chosen options', () => {
  const view = answeredBlockView([
    { key: 'regions', kind: 'question', prompt: 'Which regions?', selected: ['EU', 'US'], text: 'and APAC', by: 'participant' },
    { key: 'mail', kind: 'secret', prompt: 'Mail key', text: 'Connected.' },
  ])
  assert.deepEqual(view.entries[0].request.options, [{ id: '0', label: 'EU' }, { id: '1', label: 'US' }])
  assert.deepEqual(view.entries[0].answer, { selected: ['0', '1'], text: 'and APAC' })
  assert.equal(view.entries[1].request.kind, 'secret')
  assert.deepEqual(view.unanswered, [])
  assert.equal(view.byParticipant, true)
  // Malformed saved data shows what it can rather than failing the chat.
  assert.deepEqual(answeredBlockView([null, 'x', { prompt: 'Q?', asked: { options: 'bad' } }]).entries.map(e => e.request.prompt), ['Q?'])
})

test('a submission shown as sent in place is reported by its cid until its turn ends', () => {
  const request = { id: 'r-tone', kind: 'question', revision: 1, prompt: 'How formal?', options: [] }
  let local = initialOwnerRequestsLocal()
  local = ownerRequestsReducer(local, { type: 'type', request, text: 'Casual' })
  local = ownerRequestsReducer(local, { type: 'submit', cid: 'cid-1',
    entries: [{ id: 'r-tone', index: 0, request, answer: local.drafts['r-tone'], files: [] }] })
  assert.deepEqual(heldAnswerCids(local), ['cid-1'])
  local = ownerRequestsReducer(local, { type: 'submit_ok' })
  local = ownerRequestsReducer(local, { type: 'turn', active: true })
  assert.deepEqual(heldAnswerCids(local), ['cid-1'])
  local = ownerRequestsReducer(local, { type: 'turn', active: false })
  assert.deepEqual(heldAnswerCids(local), [], 'its record takes over where it was asked')
})

test('only what was typed or attached is rescued, oldest entry first', () => {
  const drafts = { a: { text: '  first  ' }, b: { selected: ['0'], text: '' }, c: { text: 'third' } }
  const files = [{ name: 'x.pdf', group: 'b', status: 'done' }, { name: 'y.pdf', group: 'b', status: 'uploading' }, { name: 'z.pdf', group: 'q', status: 'done' }]
  const rescue = rescuedDrafts(['a', 'b', 'c', 'd'], drafts, files)
  assert.deepEqual(rescue.ids, ['a', 'b', 'c'])
  assert.equal(rescue.text, 'first\n\nthird')
  assert.deepEqual(rescue.files.map(file => file.name), ['x.pdf'])
  assert.deepEqual(rescue.waiting.map(file => file.name), ['y.pdf'], 'an upload on its way is moved when it lands')
  assert.deepEqual(rescuedDrafts(['b'], { b: { selected: ['0'] } }, []).ids, [])
})

test('a request whose closing is being confirmed stays shown at its place', () => {
  const a = { id: 'a' }; const b = { id: 'b' }; const c = { id: 'c' }
  assert.deepEqual(withLingering([a, c], new Map([['b', { request: b, index: 1 }]])).map(r => r.id), ['a', 'b', 'c'])
  assert.deepEqual(withLingering([a, b], new Map([['b', { request: b, index: 1 }]])).map(r => r.id), ['a', 'b'])
})

test('a lost response marks its answers unsent while their drafts are unchanged', () => {
  const request = { id: 'r-tone', kind: 'question', revision: 1, prompt: 'How formal?', options: [] }
  let local = ownerRequestsReducer(initialOwnerRequestsLocal(), { type: 'type', request, text: 'Casual' })
  const draft = local.drafts['r-tone']
  local = ownerRequestsReducer(local, { type: 'submit', cid: 'c', entries: [{ id: 'r-tone', index: 0, request, answer: draft, files: [] }] })
  local = ownerRequestsReducer(local, { type: 'submit_refused', code: 'failed' })
  assert.equal(local.unsent['r-tone'], draft)
  local = ownerRequestsReducer(local, { type: 'submit', cid: 'c', entries: [] })
  local = ownerRequestsReducer(local, { type: 'submit_refused', code: 'request_changed' })
  assert.deepEqual(local.unsent, {})
})
