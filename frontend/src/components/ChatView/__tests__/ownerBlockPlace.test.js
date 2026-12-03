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

test('at rest the block follows the last asking reply regardless of focus or old rest memory', () => {
  const messages = [owner('u1'), asking('a1'), owner('u2'), reply('a2')]
  for (const engaged of [false, true]) for (const rest of [undefined, 'a2'])
    assert.deepEqual(place(messages, { engaged, rest }), { after: 1 })
  assert.deepEqual(place([]), { after: null })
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
  assert.equal(asksOwner(asking('a', 'add', 'created'), new Set(['other'])), false)
  assert.equal(asksOwner(asking('a', 'add', 'created'), new Set(['tone'])), true)
})

test('compact replies keep the block at the server-stamped asking run, not visible tool rows', () => {
  const messages = [owner('u1'), reply('rt-ask'), owner('u2'), reply('rt-quiet')]
  assert.deepEqual(place(messages, { askingRuns: new Set(['rt-ask']) }), { after: 1 })
  assert.deepEqual(place([...messages, reply('rt-new:assistant:1'), reply('rt-new:assistant:2')],
    { askingRuns: new Set(['rt-ask', 'rt-new']) }), { after: 5 })
  assert.deepEqual(place(messages, { askingRuns: new Set() }), { after: 3 },
    'no open stamped request must not revive a stale tool ask')
})

test('an idle answer record returns to its own asking run after quiet turns', () => {
  const messages = [owner('u1'), reply('rt-ask'), owner('u2'), reply('rt-quiet'),
    { ...record('ans'), owner_block_run_id: 'rt-ask' }]
  assert.deepEqual(withRecordsInPlace(messages, messages.map(msg => [msg.id]), { rootOf }).flat(),
    ['u1', 'rt-ask', 'ans', 'u2', 'rt-quiet'])
  assert.equal(recordPlaces([{ ...record('legacy'), owner_block_run_id: 'unloaded' }], { rootOf }).size, 0)
})

test('the open-block cue observes its mounted row and lives in the floating overlay', () => {
  const view = readFileSync(new URL('../ChatView.jsx', import.meta.url), 'utf8')
  const panel = readFileSync(new URL('../OwnerRequestsPanel.jsx', import.meta.url), 'utf8')
  assert.match(view, /ownerRequestOffscreen = useOffscreenNudge\(/)
  assert.match(view, /rowNodeRef=\{ownerRequestRef\}/)
  assert.match(view, /className="chat__floating-actions"[\s\S]*?ownerRequestNudgeShown/)
  assert.match(view, /!turnActive && ownerRequestOffscreen/)
  assert.match(panel, /ref=\{publishRow\}/)
})

test('the last asking reply anchors through quiet and owner turns, until a later reply asks', () => {
  const isOwnerMessage = msg => msg.role === 'user' && !msg.hidden && msg.kind !== 'continuation'
  const asked = [owner('u1'), asking('a1')]
  const later = [...asked, owner('u2'), reply('r2:assistant:1'), helper('h1')]
  assert.equal(ownerBlockHome(later, { rootOf, isOwnerMessage }), 1)
  assert.deepEqual(place(later, { isOwnerMessage }), { after: 1 })
  assert.deepEqual(place([...later, asking('h2')], { isOwnerMessage }), { after: 5 })
  assert.deepEqual(place([...asked, asking('r3:assistant:1'), reply('r3:assistant:2')]), { after: 3 }, 'the block follows the end of the asking reply, not its tool row')
  const secondRequest = [...asked, { ...reply('a2'), blocks: [askTool('add', 'created', 'other')] }]
  assert.deepEqual(place(secondRequest, { asks: msg => asksOwner(msg, new Set(['tone'])) }), { after: 1 }, 'a later withdrawn request cannot move the still-open one')
  assert.deepEqual(place([...asked, owner('u2'), reply('r2:assistant:1')], { turnStarting: true, runningRoot: 'r2', isOwnerMessage }), { after: 1 })
  // Fresh opening before run metadata or a first row is available: the saved ask wins.
  assert.deepEqual(place([...asked, owner('u2'), reply('a2-live')], { turnStarting: true, isOwnerMessage }), { after: 1 })
  assert.equal(ownerBlockHome([helper('h1'), helper('h2')], { rootOf, isOwnerMessage }), 1, 'missing ask retains end fallback')
})

test('an answer sent while a run wrote below the block keeps its record where the block was', () => {
  const messages = [owner('u1'), reply('a1'), owner('u2'), reply('r2:assistant:1'), { ...record('ans'), answered_during_run: 'r2' }, reply('r3:assistant:1')]
  const rows = messages.map(msg => [msg.id])
  assert.deepEqual(withRecordsInPlace(messages, rows, { rootOf, isOwnerMessage }).flat(), ['u1', 'a1', 'ans', 'u2', 'r2:assistant:1', 'r3:assistant:1'])
  // Older records, and those sent at rest, stay where they are.
  const plain = [owner('u1'), reply('a1'), record('ans'), reply('r2:assistant:1')]
  assert.equal(withRecordsInPlace(plain, plain.map(msg => [msg.id]), { rootOf, isOwnerMessage }).flat().join(), 'u1,a1,ans,r2:assistant:1')
})

test('a chat opened fresh mid-turn uses its saved ask, not a preceding owner row', () => {
  const messages = [owner('u1'), asking('a1'), owner('u2'), reply('a2-live')]
  assert.deepEqual(place(messages, { turnStarting: true }), { after: 1 })
  assert.deepEqual(place(messages, { turnStarting: true, engaged: true }), { after: 1 })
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
  assert.match(source, /const ownerBlockAt = ownerBlockAfter == null \? null/)
  assert.doesNotMatch(source, /ownerBlockRestRef|ownerBlockMoves/)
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

// A message the owner wrote instead of answering folds the block during its turn.
const isOwnerMessage = msg => msg.role === 'user' && !msg.hidden && msg.kind !== 'continuation'
const aside = (messages, more = {}) => {
  const placing = { messages, rootOf, isOwnerMessage, turnStarting: true, ...more }
  const natural = ownerBlockPlace(placing)
  const stepped = ownerBlockAside({ messages, after: natural.after, turnStarting: placing.turnStarting,
    ownerQueued: more.ownerQueued, isOwnerMessage, engaged: more.engaged })
  return { stepped, place: natural }
}

test('an owner message folds at the ask; a helper turn does not, and focus never moves the anchor', () => {
  const asked = [owner('u1'), asking('a1')]
  const ownerTurn = [...asked, owner('u2'), reply('r2:assistant:1')]
  assert.deepEqual(aside(ownerTurn, { runningRoot: 'r2' }), { stepped: true, place: { after: 1 } })
  assert.deepEqual(aside(ownerTurn, { runningRoot: 'r2', engaged: true }), { stepped: false, place: { after: 1 } })
  assert.deepEqual(aside([...asked, helper('h1')], { runningRoot: 'h1' }), { stepped: false, place: { after: 1 } })
  assert.deepEqual(aside(ownerTurn, { turnStarting: false }), { stepped: false, place: { after: 1 } })
  assert.deepEqual(aside(asked, { ownerQueued: true }), { stepped: true, place: { after: 1 } })
})

test('queued and steered owner messages fold the block, but answer records and quiet carriers do not', () => {
  const asked = [owner('u1'), asking('a1')]
  const running = [...asked, wait('w'), reply('r2:assistant:1')]
  assert.deepEqual(aside(running, { runningRoot: 'r2', ownerQueued: true }), { stepped: true, place: { after: 1 } })
  assert.deepEqual(aside([...running, owner('steer'), reply('r2:assistant:2')], { runningRoot: 'r2' }), { stepped: true, place: { after: 1 } })
  assert.deepEqual(aside(running, { runningRoot: 'r2' }), { stepped: false, place: { after: 1 } })
  assert.deepEqual(aside([...asked, record('answer'), reply('r2:assistant:1')], { runningRoot: 'r2' }), { stepped: false, place: { after: 2 } })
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
  assert.doesNotMatch(source, /ownerBlockPlace\(\{ \.\.\.ownerBlockPlacing, aside: true \}\)/)
  assert.match(source, /collapsed=\{ownerAside\}/)
  assert.match(source, /trace\.asked\.filter\(request => !liveRequestIds\.has\(String\(request\.id\)\)\)/)
  assert.doesNotMatch(source, /trace\.after !== ownerBlockAt/, 'unrelated history at the same row must survive')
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
  assert.doesNotMatch(source, /ownerBlockRestRef/)
  assert.match(source, /ownerRunKey \? new Map\(ownerRequests\.map\(request => \[String\(request\?\.id\), request\]\)\) : null/)
})

test('answer records keep the order they were given in, whatever is open now', () => {
  // Three asks, each answered in turn: no record leaves the reply that asked it,
  // and a placing that knows only today's open requests cannot reorder them.
  const messages = [owner('u1'), asking('a1'), record('ans1'), asking('a2'), record('ans2'), asking('a3'), record('ans3'), reply('a4')]
  assert.equal(recordPlaces(messages, { rootOf }).size, 0)
  // The compact conversation a view loads omits some replies' tool rows: the
  // records still do not move.
  const compact = messages.map(msg => (msg.id === 'a2' || msg.id === 'a3' ? reply(msg.id) : msg))
  assert.equal(recordPlaces(compact, { rootOf }).size, 0)
  assert.deepEqual(withRecordsInPlace(compact, compact.map(msg => [msg.id]), { rootOf }).flat(),
    ['u1', 'a1', 'ans1', 'a2', 'ans2', 'a3', 'ans3', 'a4'])
})
