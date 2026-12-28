/* The server's one owner-block site and its durable answer/closure records. */
import assert from 'node:assert/strict'
import { test } from 'node:test'
import {
  askedItem, initialOwnerRequestsLocal, isAnswerRecord, ownerRequestsView,
  isOwnerPendingMessage, OWNER_BLOCK_GRACE_MS, OWNER_PIN_RELEASED, ownerPinHolds, ownerPinReducer, ownerBlockAside, ownerBlockIdentity, ownerBlockIdentityIndex, ownerBlockPlacement, ownerBlockPresentation, questionTracePlaces,
  ownerRequestsReducer, recordPlaces, replyHostAt,
  rescuedDrafts, withOwnerBlock, withRecordsInPlace,
} from '../ownerRequests.js'

const rootOf = msg => msg.role === 'assistant' ? msg.id?.replace(/:assistant:[1-9]\d*$/, '') : null
const reply = id => ({ id, role: 'assistant' })
const owner = id => ({ id, role: 'user' })
const record = (id, anchor, answered = true) => ({ id, role: 'user', hidden: true,
  kind: 'continuation', owner_block_run_id: anchor,
  owner_answers: answered ? [{ key: id }] : [], owner_unanswered: answered ? [] : [{ id, kind: 'question', prompt: id, options: [] }] })
const place = (messages, siteRunId, extra = {}) => ownerBlockPlacement({ messages, rootOf, siteRunId, ...extra })
// The block live at its place, and stepped aside while a turn runs.
const LIVE = ownerBlockPresentation({})
const ASIDE = ownerBlockPresentation({ aside: true })

// The server's site is the latest finished reply; the client only finds it.
test('after a natural end the block follows the server site, past nothing the client infers', () => {
  const messages = [owner('u-a'), reply('rt-a'), owner('u-b'), reply('rt-b'),
    record('answer-b', 'rt-b'), reply('quiet')]
  assert.equal(place(messages, 'quiet').at, 5)
  assert.equal(place(messages, 'rt-b').at, 3, 'a site the server has not moved stays where it is')
  assert.equal(place(messages, 'missing').at, null, 'a site outside this window is the window end')
  assert.equal(place(messages, null).at, null, 'no finished run yet: the end')
})

test('the site is its reply\'s last loaded segment, even across a visible steer', () => {
  const messages = [owner('ask'), reply('rt-x'), owner('steer'), reply('rt-x:assistant:1')]
  assert.equal(place(messages, 'rt-x').at, 3)
  const answered = [...messages, record('answer', 'rt-x')]
  assert.deepEqual([...recordPlaces(answered, { rootOf })], [[4, 3]], 'record shares the last segment site')
})

test('after a Stop the block follows the stopped reply', () => {
  const messages = [owner('u-a'), reply('rt-a'), owner('u-stop'), reply('rt-stop')]
  assert.equal(place(messages, 'rt-stop').at, 3)
})

test('after a failed start with no reply the block ends the conversation, below the owner\'s message', () => {
  const messages = [owner('u-a'), reply('rt-a'), owner('u-fail')]
  assert.equal(place(messages, 'rt-fail').at, null)
})

test('a parked reply is the site, so the block follows it at the bottom', () => {
  const messages = [owner('u-a'), reply('rt-a'), owner('u-park'), reply('rt-park')]
  assert.equal(place(messages, 'rt-park').at, 3, 'a park moves the server site: its reply never grows')
})

test('only a pinned block claims an answer site; a stale or newer view claims none', () => {
  const messages = [owner('u-a'), reply('rt-a'), owner('u-b'), reply('rt-b')]
  const free = place(messages, 'rt-b')
  assert.deepEqual(free, { at: 3, identity: ownerBlockIdentity(messages, 3, rootOf), claim: null, detached: false })
  // An answer after a newer reply finished is recorded at the server site.
  assert.equal(place(messages, 'rt-a').claim, null)
  const pin = ownerBlockIdentity(messages, 1, rootOf)
  assert.deepEqual(place(messages, 'rt-b', { pin }), { at: 1, identity: pin, claim: 'rt-a', detached: false })
  assert.equal(place(messages, 'rt-b', { hasUnloadedNewer: true }).detached, true)
  assert.equal(place(messages, 'rt-b', { pin, hasUnloadedNewer: true }).detached, false, 'a pin keeps its block drawn')
  assert.deepEqual(place(messages, 'rt-b', { pin: { kind: 'before-first-reply' } }),
    { at: null, identity: { kind: 'before-first-reply' }, claim: null, detached: false })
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

test('an approval given in a message stays just above the reply that used it, never above that message', () => {
  // The server saves the last finished reply as its site: here, one that ended
  // before the owner wrote the message that approves.
  const approval = id => ({ ...record(id, 'rt-earlier'), continuation_reason: 'owner_message_approval' })
  const messages = [owner('ask'), reply('rt-earlier'), owner('go-ahead'), approval('push-1'), reply('rt-work'), approval('push-2')]
  const places = recordPlaces(messages, { rootOf })
  assert.equal(places.size, 0)
  assert.deepEqual(withRecordsInPlace(messages.map(msg => [msg.id]), places).flat(),
    ['ask', 'rt-earlier', 'go-ahead', 'push-1', 'rt-work', 'push-2'])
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

test('a trace uses only safe request labels and options', () => {
  const secret = { id: 'secret', kind: 'secret', prompt: 'ignored', secure_input: { title: 'Mail key', description: 'For mail', fields: [{ value: 'never' }] } }
  assert.deepEqual(askedItem(secret), { id: 'secret', kind: 'secret', prompt: 'Mail key', context: 'For mail', options: [] })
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
  const atOrigin = questionTracePlaces(messages, [question], 1, LIVE, { rootOf, places: new Map() })
  assert.equal(atOrigin.size, 0)
  const atLatest = questionTracePlaces(messages, [question], 3, LIVE, { rootOf, places: new Map() })
  assert.deepEqual([...atLatest].map(([at, items]) => [at, items.map(item => item.prompt)]), [[1, ['Which tone?']]])
  const hidden = questionTracePlaces(messages, [question], 1, ASIDE, { rootOf, places: new Map() })
  assert.equal(hidden.get(1).length, 1, 'running while unpinned leaves one mark')
})

test('a same-origin open request hidden by its own answer turn has its trace from the Submit commit', () => {
  const messages = [owner('u1'), reply('ask')]
  const question = { id: 'tone', kind: 'question', prompt: 'Which tone?', asking_run_id: 'ask' }
  const options = { rootOf, places: new Map() }
  // The accepted Submit starts the turn in the commit that draws its record.
  assert.deepEqual(ASIDE, { aside: true, sentOnly: true, showOpenEntries: false, sending: [] })
  assert.deepEqual([...questionTracePlaces(messages, [question], 1, ASIDE, options)]
    .map(([at, items]) => [at, items.map(item => item.prompt)]), [[1, ['Which tone?']]],
  'no reserved slot: the fold and its trace are one commit')
  assert.equal(questionTracePlaces(messages, [question], 1, ownerBlockPresentation({}), options).size, 0,
    'a live block at its origin needs no trace')
})

test('an accepted answer\'s record at the block replaces its mark; marks elsewhere and the rest stay', () => {
  const here = { id: 'here', kind: 'question', prompt: 'Asked here', asking_run_id: 'later' }
  const there = { id: 'there', kind: 'question', prompt: 'Asked earlier', asking_run_id: 'ask' }
  const open = { id: 'open', kind: 'question', prompt: 'Left open', asking_run_id: 'later' }
  const answer = { ...record('answer', 'later'), owner_answers: [{ asked: here }, { asked: there }], owner_unanswered: [open] }
  const messages = [owner('u1'), reply('ask'), owner('u2'), reply('later'), answer]
  const traces = questionTracePlaces(messages, [open], 3, ASIDE, { rootOf, places: recordPlaces(messages, { rootOf }) })
  assert.deepEqual([...traces].map(([at, items]) => [at, items.map(item => item.id)]).sort(),
    [[1, ['there']], [3, ['open']]], 'the earlier origin keeps its mark; the block\'s own reply traces only what was left open')
})

test('an answer record at the asking reply replaces the mark; one elsewhere preserves it', () => {
  const q = { id: 'q1', kind: 'question', prompt: 'Which tone?', options: [], asking_run_id: 'ask' }
  const answer = { ...record('answer', 'later'), owner_answers: [{ asked: q }], owner_unanswered: [] }
  const messages = [owner('u1'), reply('ask'), owner('u2'), reply('later'), answer]
  assert.equal(questionTracePlaces(messages, [], null, ASIDE, { rootOf, places: new Map([[4, 1]]) }).size, 0)
  const later = questionTracePlaces(messages, [], null, ASIDE, { rootOf, places: new Map([[4, 3]]) })
  assert.equal(later.get(1)[0].prompt, 'Which tone?')
})

test('a saved unanswered-only closure gets the same origin mark after reload', () => {
  const q = { id: 'q1', kind: 'question', prompt: 'Which tone?', options: [], asking_run_id: 'ask' }
  const messages = [owner('u1'), reply('ask'), record('closed', 'ask', false)]
  messages[2].owner_unanswered = [q]
  const traces = questionTracePlaces(messages, [], null, ASIDE, { rootOf, places: recordPlaces(messages, { rootOf }) })
  assert.equal(traces.get(1)[0].prompt, 'Which tone?')
})

test('a later answer at the origin removes an earlier unanswered snapshot in either record order', () => {
  const q = { id: 'q1', kind: 'question', prompt: 'Which tone?', asking_run_id: 'ask' }
  const closed = { ...record('closed', 'ask', false), owner_unanswered: [q] }
  const answered = { ...record('answer', 'ask'), owner_answers: [{ asked: q }] }
  for (const tail of [[closed, answered], [answered, closed]]) {
    const messages = [reply('ask'), ...tail]
    assert.equal(questionTracePlaces(messages, [], null, ASIDE, { rootOf, places: recordPlaces(messages, { rootOf }) }).size, 0)
  }
})

test('a new answer record replaces only its own trace, retaining earlier marks and their slots', () => {
  const older = { id: 'old', kind: 'question', prompt: 'Older?', asking_run_id: 'a' }
  const current = { id: 'new', kind: 'question', prompt: 'Current?', asking_run_id: 'b' }
  const messages = [reply('a'), { ...record('old-record', 'b', false), owner_unanswered: [older] }, reply('b'),
    { ...record('held', 'b'), cid: 'held-cid', owner_answers: [{ asked: current }] }]
  const traces = questionTracePlaces(messages, [], 2, LIVE, { rootOf, places: recordPlaces(messages, { rootOf }) })
  assert.deepEqual([...traces].map(([at, items]) => [at, items.map(item => item.id)]), [[0, ['old']]])
})

test('an answer recorded at B retains that same question’s original mark at A', () => {
  const question = { id: 'tone', kind: 'question', prompt: 'How formal?', asking_run_id: 'a' }
  const before = [reply('a'), reply('b')]
  const prior = questionTracePlaces(before, [question], 1, LIVE, { rootOf, places: new Map() })
  const messages = [...before, { ...record('answer', 'b'), cid: 'answer-tone', owner_answers: [{ asked: question }] }]
  const during = questionTracePlaces(messages, [], 1, ASIDE, {
    rootOf, places: recordPlaces(messages, { rootOf }),
  })
  assert.deepEqual([...during], [...prior])
})

test('a focused reply pin survives history prepend by saved identity, not index', () => {
  const before = [reply('a'), reply('b')]
  const identity = ownerBlockIdentity(before, 1, rootOf)
  assert.equal(ownerBlockIdentityIndex([owner('older'), reply('older-run'), ...before], identity), 3)
  assert.equal(ownerBlockIdentityIndex(before, ownerBlockIdentity([], null, rootOf)), null)
})

// The pin is one machine: released, pinned or grace, with its sources.
test('the pin: engaging pins where the block is drawn, letting go starts grace, and expiry releases', () => {
  const at = { kind: 'reply', id: 'a', runId: 'a' }
  const later = { kind: 'reply', id: 'b', runId: 'b' }
  const ids = ['tone']
  const run = (events, state = OWNER_PIN_RELEASED) => events.reduce(ownerPinReducer, state)
  const pinned = run([{ type: 'engage', source: 'panel', at, ids, now: 0 }])
  assert.deepEqual([pinned.phase, pinned.at, pinned.holds], ['pinned', at, ids])
  assert.equal(ownerPinReducer(pinned, { type: 'engage', source: 'panel', at: later, ids, now: 1 }), pinned, 'a repeat changes nothing')
  // A second source keeps it pinned where it was; only the last let-go starts grace.
  const both = run([{ type: 'engage', source: 'chooser', at: later, ids, now: 1 }], pinned)
  assert.deepEqual([both.phase, both.at], ['pinned', at])
  assert.equal(run([{ type: 'disengage', source: 'panel', now: 2 }], both).phase, 'pinned')
  const grace = run([{ type: 'disengage', source: 'panel', now: 5 }, { type: 'disengage', source: 'chooser', now: 7 }], both)
  assert.deepEqual([grace.phase, grace.at, grace.until], ['grace', at, 7 + OWNER_BLOCK_GRACE_MS],
    'grace runs to a wall-clock deadline counted from the last let-go')
  // Coming back within grace pins it again at the same place.
  const back = run([{ type: 'engage', source: 'panel', at: later, ids, now: 8 }], grace)
  assert.deepEqual([back.phase, back.at, back.until], ['pinned', at, null])
  assert.deepEqual(run([{ type: 'expire' }], grace), { ...OWNER_PIN_RELEASED }, 'the timer at the deadline ends it')
  assert.equal(run([{ type: 'expire' }], back), back, 'expiry only ends a grace')
  assert.equal(run([{ type: 'disengage', source: 'panel', now: 9 }]), OWNER_PIN_RELEASED, 'letting go of nothing is nothing')
})

// Timers may pause while the page is hidden (a tablet asleep): grace is a
// wall-clock deadline that a page shown again checks.
test('the pin: grace ends by its wall-clock deadline, whatever the timers did', () => {
  const at = { kind: 'reply', id: 'a', runId: 'a' }
  const later = { kind: 'reply', id: 'b', runId: 'b' }
  const grace = [{ type: 'engage', source: 'panel', at, ids: ['tone'], now: 0 },
    { type: 'disengage', source: 'panel', now: 1000 }].reduce(ownerPinReducer, OWNER_PIN_RELEASED)
  const deadline = 1000 + OWNER_BLOCK_GRACE_MS
  assert.equal(ownerPinReducer(grace, { type: 'expire', now: deadline - 1 }), grace, 'a page shown before the deadline keeps it')
  assert.equal(ownerPinReducer(grace, { type: 'expire', now: deadline }).phase, 'released')
  // Coming back into the block after the deadline, before any expiry was
  // delivered, pins it afresh where it is drawn now.
  const fresh = ownerPinReducer(grace, { type: 'engage', source: 'panel', at: later, ids: ['tone'], now: deadline + 5 })
  assert.deepEqual([fresh.phase, fresh.at], ['pinned', later])
  // Focus found in the block as the page is shown again while a turn runs
  // continues a grace still running, but starts no pin after the deadline.
  const shown = { type: 'engage', source: 'panel', at: later, ids: ['tone'], quiet: true }
  assert.equal(ownerPinReducer(grace, { ...shown, now: deadline - 1 }).phase, 'pinned')
  assert.deepEqual(ownerPinReducer(grace, { ...shown, now: deadline }), { ...OWNER_PIN_RELEASED })
})

// A Submit whose response a restart lost used to leave the pin in grace at
// the old reply; the requests asked after the restart were drawn there, above
// the resumed turn's replies.
test('the pin holds the requests it was engaged with; once none is live it no longer places the block', () => {
  const messages = [owner('u-a'), reply('rt-a'), owner('u-b'), reply('rt-b')]
  const at = ownerBlockIdentity(messages, 1, rootOf)
  const run = (events, state = OWNER_PIN_RELEASED) => events.reduce(ownerPinReducer, state)
  const grace = run([{ type: 'engage', source: 'panel', at, ids: ['old-1', 'old-2'], now: 0 },
    { type: 'disengage', source: 'panel', now: 10 }])
  assert.equal(ownerPinHolds(grace, ['old-2', 'new-1']), true, 'one held request still open keeps it')
  assert.equal(ownerPinHolds(grace, ['new-1', 'new-2']), false, 'requests asked since are not its')
  assert.equal(ownerPinHolds(grace, []), false)
  assert.equal(ownerPinHolds(OWNER_PIN_RELEASED, ['old-1']), false)
  // The chat places the block by the pin only while it holds.
  const pinAt = live => (ownerPinHolds(grace, live) ? grace.at : null)
  assert.equal(place(messages, 'rt-b', { pin: pinAt(['new-1']) }).at, 3, 'the new requests follow the server site')
  assert.equal(place(messages, 'rt-b', { pin: pinAt(['old-1']) }).at, 1)
  // Coming back into the block now drawn at the site pins it there, afresh.
  const again = run([{ type: 'engage', source: 'panel', at: ownerBlockIdentity(messages, 3, rootOf), ids: ['new-1'], now: 20 }], grace)
  assert.deepEqual([again.phase, again.at.id, again.holds], ['pinned', 'rt-b', ['new-1']])
})

test('the pin: while the owner is in the block it holds what the block draws since; in grace it takes nothing new', () => {
  const at = { kind: 'reply', id: 'a', runId: 'a' }
  const pinned = ownerPinReducer(OWNER_PIN_RELEASED, { type: 'engage', source: 'panel', at, ids: ['tone'], now: 0 })
  const joined = ownerPinReducer(pinned, { type: 'hold', ids: ['tone', 'publish'] })
  assert.deepEqual(joined.holds, ['tone', 'publish'])
  assert.equal(ownerPinReducer(joined, { type: 'hold', ids: ['publish'] }), joined, 'nothing new changes nothing')
  assert.equal(ownerPinHolds(joined, ['publish']), true, 'a joined request keeps the owner\'s place')
  const grace = ownerPinReducer(pinned, { type: 'disengage', source: 'panel', now: 1 })
  assert.equal(ownerPinReducer(grace, { type: 'hold', ids: ['tone', 'publish'] }), grace)
  // A pin that holds nothing live is not revived by what is drawn later.
  assert.equal(ownerPinReducer(pinned, { type: 'hold', ids: ['later'] }), pinned)
})

// A touch that starts on the block and becomes a scroll is no press.
test('the pin: a withdrawn press releases at once, with no grace', () => {
  const at = { kind: 'reply', id: 'a', runId: 'a' }
  const pressed = ownerPinReducer(OWNER_PIN_RELEASED, { type: 'engage', source: 'panel', at, ids: ['tone'], now: 0 })
  assert.deepEqual(ownerPinReducer(pressed, { type: 'disengage', source: 'panel', now: 1, withdraw: true }), { ...OWNER_PIN_RELEASED })
  // The chooser still open keeps it pinned.
  const both = ownerPinReducer(pressed, { type: 'engage', source: 'chooser', at, ids: ['tone'], now: 1 })
  assert.equal(ownerPinReducer(both, { type: 'disengage', source: 'panel', now: 2, withdraw: true }).phase, 'pinned')
})

// A swipe that starts on a block in grace: the touch first pins
// it again, then becomes a scroll. That is no press, so the grace it
// interrupted goes on, to the same deadline; it is not ended early.
test('the pin: a press withdrawn during a grace returns to that grace, to its deadline', () => {
  const at = { kind: 'reply', id: 'old-reply', runId: 'old-reply' }
  const grace = [{ type: 'engage', source: 'panel', at, ids: ['tone'], now: 0 },
    { type: 'disengage', source: 'panel', now: 1000 }].reduce(ownerPinReducer, OWNER_PIN_RELEASED)
  assert.deepEqual([grace.phase, grace.until], ['grace', 31000])
  const pressed = ownerPinReducer(grace, { type: 'engage', source: 'panel', at, ids: ['tone'], now: 5000 })
  assert.equal(pressed.phase, 'pinned')
  const swiped = ownerPinReducer(pressed, { type: 'disengage', source: 'panel', now: 5200, withdraw: true })
  assert.deepEqual([swiped.phase, swiped.at, swiped.until, swiped.holds], ['grace', at, 31000, ['tone']])
  assert.equal(ownerPinHolds(swiped, ['tone']), true, 'the block stays where the owner left it')
  assert.equal(ownerPinReducer(swiped, { type: 'expire', now: 31000 }).phase, 'released', 'until the same deadline')
  // A real press in between and its let-go start a fresh grace instead.
  const let_go = ownerPinReducer(pressed, { type: 'disengage', source: 'panel', now: 6000 })
  assert.deepEqual([let_go.phase, let_go.until], ['grace', 36000])
  const swipedAfter = [{ type: 'engage', source: 'panel', at, ids: ['tone'], now: 7000 },
    { type: 'disengage', source: 'panel', now: 7100, withdraw: true }].reduce(ownerPinReducer, let_go)
  assert.deepEqual([swipedAfter.phase, swipedAfter.until], ['grace', 36000])
})

test('the pin: an accepted Submit releases it at once, and the let-go after it starts no grace', () => {
  const at = { kind: 'reply', id: 'a', runId: 'a' }
  const submitted = [{ type: 'engage', source: 'panel', at, ids: ['tone'], now: 0 }, { type: 'submitted' }].reduce(ownerPinReducer, OWNER_PIN_RELEASED)
  assert.deepEqual(submitted, { ...OWNER_PIN_RELEASED })
  assert.equal(ownerPinReducer(submitted, { type: 'disengage', source: 'panel', now: 1 }), submitted)
  // A chooser still open keeps its source; closing it later starts no grace.
  const chooser = [{ type: 'engage', source: 'chooser', at, ids: ['tone'], now: 0 }, { type: 'submitted' }].reduce(ownerPinReducer, OWNER_PIN_RELEASED)
  assert.equal(chooser.phase, 'released')
  assert.equal(ownerPinReducer(chooser, { type: 'disengage', source: 'chooser', now: 1 }).phase, 'released')
})

test('Submit\'s press: the answers on their way are drawn in the block, the rest fold into their trace at once', () => {
  const messages = [owner('u1'), reply('ask')]
  const sent = { id: 'publish', kind: 'approval', prompt: 'Publish?', asking_run_id: 'ask' }
  const open = { id: 'tone', kind: 'question', prompt: 'Which tone?', asking_run_id: 'ask' }
  const sending = [{ type: 'send', ids: ['publish'] }].reduce(ownerPinReducer, OWNER_PIN_RELEASED)
  const pressed = ownerBlockPresentation({ sending: sending.sending })
  assert.deepEqual([pressed.sentOnly, pressed.showOpenEntries], [true, false])
  const traces = questionTracePlaces(messages, [sent, open], 1, pressed, { rootOf, places: new Map() })
  assert.deepEqual([...traces].map(([at, items]) => [at, items.map(item => item.id)]), [[1, ['tone']]],
    'only the unanswered one is traced; the one being sent is drawn')
  assert.deepEqual(ownerBlockPresentation({ sending: ['publish'], detached: true }).sending, [], 'a detached window draws no block')
  // The response, accepted or not, ends it; a pin release keeps it.
  assert.deepEqual(ownerPinReducer(sending, { type: 'sent' }).sending, [])
  assert.deepEqual(ownerPinReducer(sending, { type: 'submitted' }).sending, ['publish'])
  assert.equal(ownerPinReducer(OWNER_PIN_RELEASED, { type: 'sent' }), OWNER_PIN_RELEASED)
  // From inside an unanswered entry the answers are still on their way
  // (drawn, untraced), but the block does not fold.
  const live = ownerPinReducer(OWNER_PIN_RELEASED, { type: 'send', ids: ['publish'], folds: false })
  const kept = ownerBlockPresentation({ sending: live.sending, folds: live.folds })
  assert.deepEqual([kept.sentOnly, kept.showOpenEntries, kept.sending], [false, true, ['publish']])
})
