/* Where the block of open requests sits in the conversation, and what an
 * answer leaves where it was asked (ownerRequests.js). */
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { test } from 'node:test'
import {
  answeredBlockView, askedItem, heldAnswerCids, initialOwnerRequestsLocal, isAnswerRecord, isOwnerPendingMessage,
  asksOwner, ownerBlockAside, ownerBlockHome, ownerBlockPlace, ownerRequestsDrawn, ownerRequestsReducer, recordPlaces, replyHostAt, rescuedDrafts, withAsked, withLingering,
  withOwnerBlock, withRecordsInPlace, withTraces,
} from '../ownerRequests.js'

const matches = (msg, i, key) => msg.id === key || msg.cid === key
const rootOf = msg => (msg.role === 'assistant' ? msg.id.replace(/:assistant:\d+$/, '') : null)
const isTurnStart = msg => msg.role === 'user'
const reply = id => ({ id, role: 'assistant' })
const owner = id => ({ id, role: 'user' })
const record = id => ({ id, role: 'user', hidden: true, kind: 'continuation', owner_answers: [{ key: 'tone' }] })
const wait = id => ({ id, role: 'user', kind: 'continuation' })
const place = (messages, more) => ownerBlockPlace({ messages, matches, rootOf, isTurnStart, rest: undefined, turnStarting: false, engaged: false, ...more })
// A reply whose owner_input call asked something (`op`, its saved `result`).
const askTool = (op = 'add', result = 'created', key = 'tone') => ({ type: 'tool', tool: 'mcp__mobius_control__owner_input', tool_use_id: `t-${key}`,
  status: 'done', input: JSON.stringify({ op, key, prompt: 'How formal?' }), output: JSON.stringify({ result, key }) })
const asking = (id, op, result) => ({ id, role: 'assistant', blocks: [{ type: 'text', content: 'One thing is yours.' }, askTool(op, result)] })
// A run nobody typed for: a helper's result, with no row before it.
const helper = id => ({ id, role: 'assistant', blocks: [{ type: 'text', content: 'The helper reported.' }] })

test('at rest the block follows the end of the owner’s last turn', () => {
  assert.deepEqual(place([owner('u1'), reply('a1')]), { moves: true, after: 1 })
  assert.deepEqual(place([owner('u1'), reply('a1')], { rest: 'u1' }), { moves: true, after: 1 })
  assert.deepEqual(place([]), { moves: true, after: null })
})

test('a reply asks when its owner_input call added a request or reworded one', () => {
  assert.equal(asksOwner(asking('a', 'add', 'created')), true)
  assert.equal(asksOwner(asking('a', 'update', 'revised')), true)
  // An add on an open key that changed nothing, a failed call, other ops.
  assert.equal(asksOwner(asking('a', 'update', 'unchanged')), false)
  assert.equal(asksOwner(asking('a', 'withdraw', 'withdrawn')), false)
  assert.equal(asksOwner(asking('a', 'resolve', 'resolved')), false)
  assert.equal(asksOwner({ id: 'a', role: 'assistant', blocks: [{ ...askTool(), output: 'owner_input failed: prompt must be a non-empty string', output_exit_code: 1 }] }), false)
  // Codex keeps the MCP envelope; the live stream keeps the input as an object.
  assert.equal(asksOwner({ id: 'a', role: 'assistant', blocks: [{ type: 'tool', tool: 'mobius_control:owner_input', status: 'done',
    input: { op: 'add', key: 'k' }, output: JSON.stringify({ content: [{ type: 'text', text: JSON.stringify({ result: 'created', key: 'k' }) }] }) }] }), true)
  assert.equal(asksOwner({ id: 'a', role: 'assistant', blocks: [{ type: 'tool', tool: 'Bash', input: 'owner_input add', output: '"result":"created"' }] }), false)
  assert.equal(asksOwner(owner('u1')), false)
})

test('a turn the owner did not start writes below the block and never moves it', () => {
  const isOwnerMessage = msg => msg.role === 'user' && !msg.hidden && msg.kind !== 'continuation'
  const home = messages => ownerBlockHome(messages, { rootOf, isOwnerMessage })
  const asked = [owner('u1'), reply('a1'), owner('u2'), asking('a2')]
  assert.equal(home(asked), 3)
  // Helper results, a wait's continuation, several in a row: still after a2.
  assert.equal(home([...asked, helper('helper-activity-1')]), 3)
  assert.equal(home([...asked, helper('helper-activity-1'), wait('w'), reply('r3:assistant:1'), helper('helper-activity-2')]), 3)
  // A later reply that asks again (another request, or rewording the open
  // one) takes it there; one that withdraws or resolves does not.
  assert.equal(home([...asked, helper('h1'), asking('h2', 'add', 'created')]), 5)
  assert.equal(home([...asked, helper('h1'), asking('h2', 'update', 'revised')]), 5)
  assert.equal(home([...asked, asking('h1', 'withdraw', 'withdrawn')]), 3)
  // The owner carrying the conversation on: the end of their turn.
  assert.equal(home([...asked, helper('h1'), owner('u3'), reply('a3')]), 6)
  assert.equal(home([...asked, helper('h1'), owner('u3'), reply('a3'), helper('h2')]), 6)
  // An answer on the block started a turn: its end.
  assert.equal(home([...asked, helper('h1'), record('ans'), reply('a3')]), 6)
  // A steer of the owner's inside a helper's run makes that run theirs.
  assert.equal(home([...asked, reply('h1:assistant:1'), owner('steer'), reply('h1:assistant:2')]), 6)
  // A hidden carrier inside the run does not.
  assert.equal(home([...asked, reply('h1:assistant:1'), { id: 'carrier', role: 'user', hidden: true, steered: true }, reply('h1:assistant:2')]), 3)
  // Nothing of the owner's or asking loaded (an older page holds it): the end.
  assert.equal(home([helper('h1'), helper('h2')]), 1)
  assert.equal(home([]), -1)
  // Up to a row: the home of the conversation as it was then.
  assert.equal(ownerBlockHome([...asked, helper('h1'), owner('u3')], { upTo: 4, rootOf, isOwnerMessage }), 3)
  // At rest, with the place derived from the rows alone (a reload, another tab).
  assert.deepEqual(place([...asked, helper('helper-activity-1')], { isOwnerMessage }), { moves: true, after: 3 })
  assert.deepEqual(place([...asked, helper('helper-activity-1')], { isOwnerMessage, rest: 'helper-activity-1' }), { moves: true, after: 3 })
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
  assert.deepEqual(withRecordsInPlace(messages, rows, { rootOf, isOwnerMessage }).flat(), ['u1', 'a1', 'ans', 'u2', 'r2:assistant:1', 'r3:assistant:1'])
  // Older records, and those sent at rest, stay where they are.
  const plain = [owner('u1'), reply('a1'), record('ans'), reply('r2:assistant:1')]
  assert.equal(withRecordsInPlace(plain, plain.map(msg => [msg.id]), { rootOf, isOwnerMessage }).flat().join(), 'u1,a1,ans,r2:assistant:1')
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
  assert.deepEqual(place(ended, { rest: 'a1', turnStarting: false, engaged: false }), { moves: true, after: 3 })
})

test('the block is placed into the rows as one keyed item', () => {
  const rows = [['p0', 'r0'], [], ['p2', 'r2']]
  assert.deepEqual(withOwnerBlock(rows, 0, 'B'), ['p0', 'r0', 'B', 'p2', 'r2'])
  assert.deepEqual(withOwnerBlock(rows, -1, 'B'), ['B', 'p0', 'r0', 'p2', 'r2'])
  assert.deepEqual(withOwnerBlock(rows, null, 'B'), ['p0', 'r0', 'p2', 'r2'], 'the caller adds it at the end')
  const source = readFileSync(new URL('../ChatView.jsx', import.meta.url), 'utf8')
  assert.match(source, /\.\.\.withOwnerBlock\(withTraces\(withRecordsInPlace\(displayedMessages, displayedMessages\.map\([\s\S]*?\}\), ownerBlockPlacing\), ownerTraceRows\), ownerBlockAt, ownerBlock, ownerFooterRows\),/)
  assert.doesNotMatch(source, /\[peerRows[,\]]/, 'peer rows join the keyed list, so a moving block remounts nothing after it')
  assert.match(source, /ownerBlockAt == null && ownerAsideTrace,\n\s*ownerBlockAt == null && ownerBlock,\n\s*\]\}\n\s*<\/ul>/, 'with no row to follow it is the last item of the same list')
  // At rest it follows its home row, in the same keyed list, so a press that
  // holds it there (ownerBlockAfter) moves nothing; after a record drawn
  // elsewhere, it follows the record there.
  assert.match(source, /const ownerBlockAt = ownerBlockMoves && hasUnloadedNewer \? null\n\s*: ownerBlockAfter == null \? null : ownerRecordPlaces\.get\(ownerBlockAfter\) \?\? ownerBlockAfter/)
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

// The owner wrote a chat message instead of answering on the block: while the
// turns their messages start run or wait in the queue, the block steps aside.
const isOwnerMessage = msg => msg.role === 'user' && !msg.hidden && msg.kind !== 'continuation'
const aside = (messages, more) => {
  const placing = { messages, matches, rootOf, isTurnStart, isOwnerMessage, rest: undefined, turnStarting: true, engaged: false, ...more }
  const natural = ownerBlockPlace(placing)
  const stepped = ownerBlockAside({
    messages, after: natural.after, turnStarting: placing.turnStarting, ownerQueued: more?.ownerQueued, isOwnerMessage,
    engaged: placing.engaged,
  })
  return { stepped, place: stepped ? ownerBlockPlace({ ...placing, aside: true }) : natural }
}

test('a turn the owner’s message started steps the block aside at its place, at once', () => {
  // Just sent: the message is there, the run has no row yet.
  assert.deepEqual(aside([owner('u1'), reply('a1'), owner('u2')], { rest: 'a1' }), { stepped: true, place: { moves: false, after: 1 } })
  // The reply streams below it.
  assert.deepEqual(aside([owner('u1'), reply('a1'), owner('u2'), reply('r2:assistant:1')], { rest: 'a1', runningRoot: 'r2' }),
    { stepped: true, place: { moves: false, after: 1 } })
})

test('a reload mid-turn steps the block aside the same way', () => {
  // Nothing remembered: the running run's first row places it.
  const messages = [owner('u1'), reply('a1'), owner('u2'), reply('r2:assistant:1')]
  assert.deepEqual(aside(messages, { runningRoot: 'r2' }), { stepped: true, place: { moves: false, after: 1 } })
  // Nor a run row yet: before the owner's message.
  assert.deepEqual(aside([owner('u1'), reply('a1'), owner('u2')]), { stepped: true, place: { moves: false, after: 1 } })
})

test('a turn the owner did not start keeps the block live where it is, during and after it', () => {
  // A wait finishing or a continuation: a hidden row starts it.
  assert.deepEqual(aside([owner('u1'), asking('a1'), wait('w'), reply('r2:assistant:1')], { rest: 'a1', runningRoot: 'r2' }),
    { stepped: false, place: { moves: false, after: 1 } })
  // A helper's result: no row starts it.
  assert.deepEqual(aside([owner('u1'), asking('a1'), helper('helper-activity-1')], { rest: 'a1', runningRoot: 'helper-activity-1' }),
    { stepped: false, place: { moves: false, after: 1 } })
  // At once, before its run has a row; and the same after a reload.
  assert.deepEqual(aside([owner('u1'), asking('a1'), wait('w')], { rest: 'a1' }), { stepped: false, place: { moves: false, after: 1 } })
  assert.deepEqual(aside([owner('u1'), asking('a1'), wait('w'), reply('r2:assistant:1')], { runningRoot: 'r2' }),
    { stepped: false, place: { moves: false, after: 1 } })
  // Several back to back, each after the last: still after the reply that asked.
  const more = [owner('u1'), asking('a1'), helper('h1'), helper('h2'), helper('helper-activity-3')]
  assert.deepEqual(aside(more, { rest: 'a1', runningRoot: 'helper-activity-3' }), { stepped: false, place: { moves: false, after: 1 } })
  assert.deepEqual(aside(more, { runningRoot: 'helper-activity-3' }), { stepped: false, place: { moves: false, after: 1 } })
  // Over: the same place, live; a reload draws it there too.
  assert.deepEqual(aside([owner('u1'), asking('a1'), wait('w'), reply('r2:assistant:1')], { rest: 'a1', turnStarting: false }),
    { stepped: false, place: { moves: true, after: 1 } })
  assert.deepEqual(aside(more, { turnStarting: false }), { stepped: false, place: { moves: true, after: 1 } })
  // Unless that turn asked again: then after its reply.
  assert.deepEqual(aside([...more, asking('h4')], { turnStarting: false }), { stepped: false, place: { moves: true, after: 5 } })
  assert.deepEqual(aside([...more, asking('h4')], { runningRoot: 'h4' }), { stepped: false, place: { moves: false, after: 1 } })
})

test('the owner in the block, or answering on it, keeps it live in place', () => {
  // A press held or focus inside when the agent's turn begins: nothing
  // vanishes under the finger.
  assert.deepEqual(aside([owner('u1'), reply('a1'), wait('w'), reply('r2:assistant:1')], { rest: 'a1', runningRoot: 'r2', engaged: true }),
    { stepped: false, place: { moves: false, after: 1 } })
  // This view's answer is on its way: its record is not here yet.
  assert.deepEqual(aside([owner('u1'), reply('a1')], { rest: 'a1' }), { stepped: false, place: { moves: false, after: 1 } })
  // An answer on the block itself started the turn.
  assert.deepEqual(aside([owner('u1'), reply('a1'), record('ans'), reply('r2:assistant:1')], { rest: 'a1', runningRoot: 'r2' }),
    { stepped: false, place: { moves: false, after: 2 } })
  // A message of the owner's (from another tab) while they are in the block
  // here: it stays live under their finger until they leave it.
  assert.equal(aside([owner('u1'), reply('a1'), owner('u2')], { rest: 'a1', engaged: true }).stepped, false)
  assert.equal(aside([owner('u1'), reply('a1'), owner('u2')], { rest: 'a1', engaged: true, ownerQueued: true }).stepped, false)
  assert.equal(aside([owner('u1'), reply('a1'), owner('u2')], { rest: 'a1', engaged: false }).stepped, true)
  // At rest nothing steps aside, even with the owner's messages below the
  // place an owner still in the block kept.
  assert.deepEqual(aside([owner('u1'), reply('a1'), owner('u2'), reply('a2')], { rest: 'a1', turnStarting: false, engaged: true }),
    { stepped: false, place: { moves: false, after: 1 } })
  assert.equal(ownerBlockAside({ messages: [owner('u1')], after: null, turnStarting: true, isOwnerMessage }), false)
})

test('a queued or steering message of the owner’s steps it aside too, and it keeps its place through the turns they start', () => {
  // Queued behind a wait's turn: the block stays where it was, folded.
  const waiting = [owner('u1'), reply('a1'), wait('w'), reply('r2:assistant:1')]
  assert.deepEqual(aside(waiting, { rest: 'a1', runningRoot: 'r2', ownerQueued: true }), { stepped: true, place: { moves: false, after: 1 } })
  // Steered into it: the owner's row is inside the run.
  const steered = [...waiting, owner('steer'), reply('r2:assistant:2')]
  assert.deepEqual(aside(steered, { rest: 'a1', runningRoot: 'r2' }), { stepped: true, place: { moves: false, after: 1 } })
  // Between two turns, the queue not yet taken: still aside, still there.
  const between = [owner('u1'), reply('a1'), owner('u2'), reply('r2:assistant:1')]
  assert.deepEqual(aside(between, { rest: 'a1', turnStarting: false, ownerQueued: true }), { stepped: true, place: { moves: false, after: 1 } })
  // The queued message's own turn: where the owner first wrote, not before it.
  const next = [...between, owner('u3'), reply('r3:assistant:1')]
  assert.deepEqual(aside(next, { rest: 'a1', runningRoot: 'r3' }), { stepped: true, place: { moves: false, after: 1 } })
  // Over: the block is offered at the new end.
  assert.deepEqual(aside(next, { rest: 'a1', turnStarting: false }), { stepped: false, place: { moves: true, after: 5 } })
})

test('only the owner’s own pending messages count', () => {
  assert.equal(isOwnerPendingMessage({ role: 'user', content: 'hi', cid: 'c1', queued: true }), true)
  for (const row of [
    { role: 'user', hidden: true }, { role: 'user', recoveryAvailable: true }, { role: 'user', held: true },
    { role: 'user', kind: 'continuation' }, { role: 'user', kind: 'side_question' }, { role: 'user', _initiated_by_app_id: 4 },
    null,
  ]) assert.equal(isOwnerPendingMessage(row), false, JSON.stringify(row))
})

test('the folded line lists what was asked there, read-only, and keeps what it listed', () => {
  const publish = { id: 'r-p', kind: 'approval', revision: 1, prompt: 'Publish?', options: [{ id: '0', label: 'Publish (Recommended)', description: 'x' }] }
  const restart = { id: 'r-r', kind: 'restart', revision: 1, prompt: 'Restart now?', options: [] }
  const secret = { id: 'r-s', kind: 'secret', revision: 1, prompt: 'k', secure_input: { title: 'Mail key', description: 'For mail' } }
  const listed = withAsked([], [publish, restart])
  assert.deepEqual(listed, [
    { id: 'r-p', kind: 'approval', prompt: 'Publish?', context: '', options: [{ id: '0', label: 'Publish (Recommended)', description: 'x' }] },
    { id: 'r-r', kind: 'restart', prompt: 'Restart now?', context: '', options: [] },
  ])
  // The agent resolved one from the owner's message; one more was asked.
  assert.deepEqual(withAsked(listed, [secret]).map(item => item.id), ['r-p', 'r-r', 'r-s'])
  assert.equal(askedItem(secret).prompt, 'Mail key')
  // Reworded: the latest wording.
  assert.equal(withAsked(listed, [{ ...publish, prompt: 'Publish now?' }])[0].prompt, 'Publish now?')
})

test('a folded line sits after its row, before the block placed after the same row', () => {
  const rows = [['p0', 'r0'], [], ['p2', 'r2']]
  assert.deepEqual(withOwnerBlock(withTraces(rows, [{ after: 0, node: 'T' }]), 0, 'B'), ['p0', 'r0', 'T', 'B', 'p2', 'r2'])
  assert.deepEqual(withOwnerBlock(withTraces(rows, [{ after: 0, node: 'T' }, { after: 2, node: 'U' }]), null, 'B'), ['p0', 'r0', 'T', 'p2', 'r2', 'U'])
  assert.deepEqual(withTraces(rows, [{ after: -1, node: 'T' }]).flat(), ['T', 'p0', 'r0', 'p2', 'r2'])
  assert.equal(withTraces(rows, []), rows)
})

test('the chat steps the block aside from its transcript and queue, and leaves the line where it was', () => {
  const source = readFileSync(new URL('../ChatView.jsx', import.meta.url), 'utf8')
  assert.match(source, /ownerQueued: !queueHeld && pendingQueue\.pendingMessages\.some\(isOwnerPendingMessage\)/)
  assert.match(source, /isOwnerMessage: isOwnerUserMessage/)
  assert.match(source, /ownerBlockPlace\(\{ \.\.\.ownerBlockPlacing, aside: true \}\)/)
  assert.match(source, /collapsed=\{ownerAside\}/)
})

// The old request card was part of the message that asked: below it, that
// message's footer (time, Copy, Branch, References).
test('what is placed after a reply belongs to it, and its footer goes after the hidden rows that follow it', () => {
  const groups = new Map([[1, { start: 1, end: 1 }], [4, { start: 4, end: 5 }], [5, { start: 4, end: 5 }]])
  const messages = [owner('u1'), reply('a1'), record('ans'), wait('w', true), owner('u2'), reply('a2'), owner('u3')]
  messages[3] = { ...messages[3], hidden: true }
  assert.deepEqual(replyHostAt(messages, 1, groups), { group: groups.get(1), tail: 3 }, 'right after the reply')
  assert.deepEqual(replyHostAt(messages, 2, groups), { group: groups.get(1), tail: 3 }, 'after a hidden record that follows it')
  assert.deepEqual(replyHostAt(messages, 5, groups), { group: groups.get(4), tail: 5 }, 'after a reply of several rows')
  assert.equal(replyHostAt(messages, 4, groups), null, 'inside a reply: not after it')
  assert.equal(replyHostAt(messages, 0, groups), null, 'after the owner’s message')
  assert.equal(replyHostAt(messages, 6, groups), null)
  assert.equal(replyHostAt(messages, null, groups), null)
  assert.equal(replyHostAt(messages, -1, groups), null)
})

test('a reply’s footer apart follows everything placed after its row, the block included', () => {
  const rows = [['u'], ['a1'], ['rec'], ['u2']]
  const footers = new Map([[2, 'F']])
  assert.deepEqual(withOwnerBlock(withTraces(rows, [{ after: 1, node: 'T' }]), 2, 'B', footers), ['u', 'a1', 'T', 'rec', 'B', 'F', 'u2'])
  assert.deepEqual(withOwnerBlock(rows, 1, 'B', footers), ['u', 'a1', 'B', 'rec', 'F', 'u2'])
  assert.deepEqual(withOwnerBlock(rows, null, 'B', footers), ['u', 'a1', 'rec', 'F', 'u2'], 'the caller adds it at the end')
  assert.deepEqual(withOwnerBlock(rows, 1, 'B', new Map()), ['u', 'a1', 'B', 'rec', 'u2'])
  assert.deepEqual(withOwnerBlock(rows, -1, 'B', footers), ['B', 'u', 'a1', 'rec', 'F', 'u2'], 'before every row, footers or not')
})

test('an answer sent while a run wrote is placed before that run’s first row', () => {
  const during = { ...record('late'), answered_during_run: 'r2' }
  const messages = [owner('u1'), reply('a1'), reply('r2:assistant:1'), during]
  assert.deepEqual([...recordPlaces(messages, { rootOf, isOwnerMessage })], [[3, 1]])
  assert.deepEqual(recordPlaces([owner('u1'), reply('a1'), record('ans')], { rootOf, isOwnerMessage }).size, 0)
})

test('an answer on a block that helpers’ results wrote below is drawn where the block was', () => {
  const placing = { rootOf, isOwnerMessage }
  const messages = [owner('u1'), asking('a1'), helper('h1'), helper('h2'), record('ans'), reply('r3:assistant:1')]
  assert.deepEqual([...recordPlaces(messages, placing)], [[4, 1]])
  assert.deepEqual(withRecordsInPlace(messages, messages.map(msg => [msg.id]), placing).flat(), ['u1', 'a1', 'ans', 'h1', 'h2', 'r3:assistant:1'])
  // A second answer sent before the first one's turn wrote anything follows it.
  const twice = [...messages.slice(0, 5), record('ans2'), reply('r3:assistant:1')]
  assert.deepEqual([...recordPlaces(twice, placing)], [[4, 1], [5, 1]])
  // The block of what is left follows the record there while the answer's turn runs.
  assert.deepEqual(place(messages, { isOwnerMessage, turnStarting: true, runningRoot: 'r3' }), { moves: false, after: 4 })
})

test('the chat draws a reply’s footer after what it placed in that reply', () => {
  const source = readFileSync(new URL('../ChatView.jsx', import.meta.url), 'utf8')
  assert.match(source, /const host = replyHostAt\(displayedMessages, at, replyGroups\)\n\s*if \(host && footers\.byGroup\.get\(host\.group\)\?\.state != null\) ownerFooterApart\.set\(host\.group, host\.tail\)/)
  assert.match(source, /\[tail, renderAssistantReply\(group, 'only'\)\]/)
  assert.match(source, /footerPart = ownerFooterApart\.has\(group\) \? 'apart' : 'inside'/)
  // An answer chooser still open (ownerAnswerFiles) keeps the owner in the block.
  assert.match(source, /isOwnerMessage: isOwnerUserMessage,\n\s*engaged: ownerBlockEngaged \|\| ownerAnswerFiles\.picking,/)
  assert.match(source, /attachControl=\{ownerAnswerFiles\.attachControl\}\n\s*attachRef=\{ownerAnswerFiles\.attachRef\}/)
  // A block back live while a turn still runs leaves no line behind.
  assert.match(source, /was\.key !== undefined && !turnStarting\) \{/)
  assert.match(source, /const ownerAsideEnding = !ownerAside && !hasUnloadedNewer && !turnStarting && /)
})

test('while a run is in progress the block draws only the requests open when it began, as they were then', () => {
  const tone = { id: 'r-tone', revision: 1, prompt: 'How formal?' }
  const publish = { id: 'r-publish', revision: 1 }
  const requests = [tone, publish]
  const began = list => new Map(list.map(request => [request.id, request]))
  // No run in progress: everything open is drawn, as it is.
  assert.equal(ownerRequestsDrawn(requests, null), requests)
  // A request the run asks waits for its end.
  assert.deepEqual(ownerRequestsDrawn(requests, began([tone])), [tone])
  assert.deepEqual(ownerRequestsDrawn([publish], began([])), [])
  // One the run rewords is drawn as it was until then, so it changes once,
  // where it belongs; one it closes leaves at once.
  const revised = { id: 'r-tone', revision: 2, prompt: 'How formal, and the announcement?' }
  assert.deepEqual(ownerRequestsDrawn([revised], began([tone, { id: 'r-old', revision: 1 }])), [tone])
  assert.deepEqual(ownerRequestsDrawn([publish], began([tone, publish])), [publish])
  // What changed without a new revision (a secure input's state) is drawn as it is now.
  const saved = { ...publish, state: { status: 'saved' } }
  assert.deepEqual(ownerRequestsDrawn([tone, saved], began(requests)), [tone, saved])
  assert.equal(ownerRequestsDrawn(requests, began(requests)), requests)
})

test('the chat keys the requests a run began with by that run, once its transcript is read', () => {
  const source = readFileSync(new URL('../ChatView.jsx', import.meta.url), 'utf8')
  assert.match(source, /const ownerRunKey = turnStarting && activationSettled \? `\$\{chatId\}\\n\$\{runningRoot \?\? ''\}` : null/)
  assert.match(source, /const ownerRequestsNow = ownerRequestsDrawn\(ownerRequests, ownerRunIds\)/)
  assert.match(source, /requests=\{ownerRequestsNow\}/)
  // No place is remembered from a window this view has not read yet.
  assert.match(source, /if \(hasUnloadedNewer \|\| !activationSettled\) return\n\s*const at = ownerBlockAfter\n/)
  assert.match(source, /ownerRunKey \? new Map\(ownerRequests\.map\(request => \[String\(request\?\.id\), request\]\)\) : null/)
})
