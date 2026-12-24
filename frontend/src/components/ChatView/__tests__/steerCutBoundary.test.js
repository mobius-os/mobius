/*
 * Where a steer's CUT is published, and who reconciles the tray.
 *
 * `steered_into_turn` is the client's only "seal the live stream here and
 * re-base it" signal. Publishing it at HTTP arrival while the transcript split
 * waited for the Claude runner's interrupt boundary is what made a live turn
 * paint duplicated output for the rest of the turn: every block streamed in
 * between was folded into the sealed pre-steer message AND left at the head of
 * the client's re-based stream. The cut now comes from the seal itself.
 *
 * The event POSITION and the resulting durable order are proven by execution in
 * backend/tests/test_chats_stream_steer.py (the cut lands after the last
 * pre-steer block and before the first continuation block, on the sink's own
 * broadcast). What these tests pin is the client half of the same contract:
 * ONE steer event, ONE tray reconciler per steer, and an order-independent
 * reconcile on the deferred path. The queue mechanics that make it
 * order-independent are executed against the real hook in
 * hooks/__tests__/usePendingQueue.test.js.
 */

import { readFileSync } from 'node:fs'
import { test } from 'node:test'
import assert from 'node:assert/strict'

const streamSource = readFileSync(
  new URL('../useStreamConnection.js', import.meta.url),
  'utf8',
)
const chatViewSource = readFileSync(
  new URL('../ChatView.jsx', import.meta.url),
  'utf8',
)

function sliceBranch(source, fromNeedle, toNeedle) {
  const from = source.indexOf(fromNeedle)
  assert.ok(from >= 0, `expected to find ${fromNeedle}`)
  const to = source.indexOf(toNeedle, from)
  assert.ok(to > from, `expected to find ${toNeedle} after ${fromNeedle}`)
  return source.slice(from, to)
}

test('a steer has no duplicate accepted event beside its settlement outcomes', () => {
  // The send's own 202 already carries `cut_deferred` + the still-queued row,
  // so a second "accepted" SSE event would be a parallel channel reconciling
  // the same tray from the same pre-cut snapshot — racing the response it
  // duplicates. The steer wire has only terminal settlement outcomes: the
  // committed cut or a delivery failure that leaves the row queued.
  assert.ok(
    !streamSource.includes('steer_accepted'),
    'no second steer event may reconcile the tray beside the 202',
  )
  assert.ok(
    !chatViewSource.includes('onSteerAccepted'),
    'ChatView takes the accepted row from its own response, not a second event',
  )
  const steerEvents = [...streamSource.matchAll(/event\.type === '(steer[^']*)'/g)]
    .map(m => m[1])
  assert.deepEqual(steerEvents, [
    'steered_into_turn',
    'steer_delivery_failed',
  ])
})

test('only the cut re-bases the stream, and a replay refetches instead', () => {
  const cut = sliceBranch(
    streamSource,
    "event.type === 'steered_into_turn'",
    "event.type === 'steer_delivery_failed'",
  )
  assert.match(
    cut, /flushBuffer\(\)/,
    'the buffered pre-steer frame belongs to the sealed segment, not the next',
  )
  const replay = sliceBranch(cut, 'if (isCatchUp) {', '} else {')
  assert.match(
    replay,
    /catchUpItems = Array\.isArray\(event\.items\)[\s\S]*?event\.next_assistant_message_id/,
    'the cut is the boundary a reconnect reconstructs: replace the replayed '
    + 'pre-cut segment with the server-owned continuation and its identity',
  )
  assert.ok(
    !replay.includes('onSteeredIntoTurnRef'),
    'promoting replayed items would duplicate the already-sealed segment',
  )
  assert.match(
    replay, /onNeedsRefreshRef\.current\?\./,
    'dropping the replayed segment is only truthful if the sealed message and '
    + 'the steered row are loaded — a socket that died before the cut arrived '
    + 'live has neither, so the replay asks for the authoritative read',
  )
})

test('model prefs refresh at the durable steer cut, not force-steer HTTP acceptance', () => {
  const cut = sliceBranch(
    streamSource,
    "event.type === 'steered_into_turn'",
    "event.type === 'steer_delivery_failed'",
  )
  assert.match(cut, /onOwnerSendAcceptedRef\.current\?\.\(\)/)
  assert.match(chatViewSource, /onOwnerSendAccepted:[\s\S]*modelQueries\.prefs\.invalidate/)
  const sendAck = sliceBranch(
    streamSource,
    'const data = await res.json()',
    '// Any parsed 2xx response is authoritative acceptance',
  )
  assert.match(sendAck, /data\.status === 'started'/)
  assert.doesNotMatch(sendAck, /data\.status === 'steered'/)
})

test('a failed provider settlement restores the durable queued row', () => {
  const streamHandler = sliceBranch(
    streamSource,
    "event.type === 'steer_delivery_failed'",
    "event.type === 'done'",
  )
  assert.match(streamHandler, /onSteerDeliveryFailedRef\.current\?\./)

  const chatHandler = sliceBranch(
    chatViewSource,
    'onSteerDeliveryFailed: ({',
    '\n    },\n  })',
  )
  assert.match(
    chatHandler,
    /pendingQueue\.releaseSteerReservation\(cids\)/,
    'the still-pending row must become actionable again',
  )
  assert.match(
    chatHandler,
    /fetchMessages\(\{ force: true \}\)/,
    'direct steers have no local tray row, so restore from durable state',
  )
  assert.ok(
    !streamHandler.includes('flushBuffer()'),
    'a failed delivery is not a transcript cut and must not re-base output',
  )
})

test('the cut hands the steered rows off the tray and into the transcript', () => {
  const handler = sliceBranch(
    chatViewSource,
    'onSteeredIntoTurn: ({',
    '\n  })\n',
  )
  assert.match(
    handler,
    /promoteStreamToMessages\(\{[\s\S]*?keepTurnOpen: true,[\s\S]*?items: sealedItems,[\s\S]*?assistantMessageId,[\s\S]*?followingMessages: steeredMessages,[\s\S]*?\}\)/,
    'the cut commits the sealed assistant and steered row in one transcript update',
  )
  assert.doesNotMatch(
    handler,
    /commitMessages\(/,
    'a second transcript commit can briefly paint the steered row before its assistant',
  )
  assert.match(
    handler,
    /pendingQueue\.completeByCid\(steeredMessages\.map\(cidOf\), \{ revision: pendingRevision \}\)/,
    'the cut is when the rows genuinely leave chat.pending_messages',
  )
})

test('an empty pre-steer segment still commits its owner row', () => {
  const promote = sliceBranch(
    chatViewSource,
    'function promoteStreamToMessages({',
    '\n  // Text changes through input',
  )
  assert.match(
    promote,
    /if \(keepTurnOpen && !streamItemsHaveRenderableContent\(items\)\) \{[\s\S]*?commitMessages\(prev => insertMessageBatchByTs\(prev, following\)\)/,
    'a steer before the first assistant token must not make its message disappear',
  )
})

test('a deferred steer resolves only its OWN row, in any order', () => {
  // The 202's `pending_messages` is a snapshot from steer time, so the runner's
  // cut can already have retired the row by the time it resolves. Confirming
  // one cid is a no-op then; reconciling the whole tray against the snapshot
  // would resurrect that row and drop anything queued since (proven on the
  // real hook in usePendingQueue.test.js).
  const steeredBranch = sliceBranch(
    chatViewSource,
    "if (result?.status === 'steered') {",
    "if (result?.status === 'started') {",
  )
  const deferred = sliceBranch(steeredBranch, 'if (result.cut_deferred) {', '} else {')
  assert.match(
    deferred,
    /pendingQueue\.confirmQueued\(queuedMsg\.cid, \{/,
    'the deferred 202 confirms this send\'s row and keeps it in the tray',
  )
  assert.ok(
    !deferred.includes('pendingQueue.hydrate'),
    'a wholesale reconcile against the pre-cut snapshot is what drops a '
    + 'concurrently-queued row and resurrects a retired one',
  )
  assert.ok(
    !deferred.includes('forgetSendIntent'),
    'response and SSE delivery can race, so only the authoritative cut may '
    + 'consume the cid-keyed send intent',
  )
  assert.match(
    steeredBranch,
    /\} else \{[\s\S]*?pendingQueue\.cancelByCid\(queuedMsg\.cid\)/,
    'an older immediate-cut response still drops the tray entry immediately',
  )
})

test('every delayed send intent uses the same cid-keyed ledger', () => {
  assert.match(chatViewSource, /const sendIntentByCidRef = useRef\(new Map\(\)\)/)
  assert.ok(!chatViewSource.includes('steerPinIntentRef'))
  assert.ok(!chatViewSource.includes('inlineSteerPinIntentRef'))
  assert.ok(!chatViewSource.includes('queuedPinIntentByCidRef'))

  const cut = sliceBranch(
    chatViewSource,
    'onSteeredIntoTurn: ({',
    '\n  })\n',
  )
  assert.match(cut, /const pinIntent = takeSendIntent\(pinCid\)/)
  assert.match(cut, /forgetSendIntent\(\{ cidList: steeredMessages\.map\(cidOf\) \}\)/)
})

test('every steered branch resolves the optimistic in-flight mark', () => {
  // `clearInFlight`'s fallthrough deliberately excludes `steered`, so a steered
  // branch that resolves nothing would leak the mark forever and every later
  // hydrate would preserve the row as a permanent ghost chip.
  const steeredBranch = sliceBranch(
    chatViewSource,
    "if (result?.status === 'steered') {",
    "if (result?.status === 'started') {",
  )
  for (const resolver of [
    /pendingQueue\.confirmQueued\(/,
    /pendingQueue\.cancelByCid\(/,
  ]) {
    assert.match(steeredBranch, resolver)
  }
  // Neither resolver may sit behind a shape check on the response body: a
  // stripped/older `pending_messages` must not leave the mark set.
  const deferred = sliceBranch(steeredBranch, 'if (result.cut_deferred) {', '} else {')
  const confirmAt = deferred.indexOf('pendingQueue.confirmQueued(')
  const guardAt = deferred.indexOf('Array.isArray(result.pending_messages)')
  assert.ok(guardAt >= 0 && confirmAt > guardAt)
  assert.ok(
    !/if \(Array\.isArray\(result\.pending_messages\)\) \{[\s\S]*?confirmQueued/
      .test(deferred),
    'the confirm must run for every deferred response shape, not only when the '
    + 'server echoed a usable queue',
  )
})

test('the fast-forward path keeps an accepted deferred row hidden until the cut', () => {
  const ff = sliceBranch(
    chatViewSource,
    'async function steerRowsImpl(steerRowsList, pressIntent = null) {',
    '\n  // STEER (fast-forward): inject the queued messages into the LIVE turn',
  )
  const deferred = sliceBranch(ff, 'if (result.cut_deferred) {', '} else if (')
  assert.match(
    ff,
    /pendingQueue\.reserveForSteer\(consumePendingCids\)/,
    'the accepted rows leave the actionable tray before the request',
  )
  assert.ok(
    !/releaseSteerReservation|pendingQueue\.hydrate|pendingQueue\.cancelByCid/
      .test(deferred),
    'a deferred acknowledgement must not re-show or retire rows before the cut',
  )
  assert.match(
    ff,
    /if \(result\?\.status !== 'steered'\)[\s\S]*?releaseSteerReservation\(consumePendingCids\)/,
    'only a rejected request should return the rows to the actionable tray',
  )
})

// Execute the mounted view's real cut callback with its side effects recorded.
// This covers visibility and reading intent, not just the wire payload shape.
function runSteerCut(messages) {
  const state = { rows: [], pins: [], retired: [], activity: 0, seals: 0 }
  const scope = {
    cidOf: m => m?.cid ?? null,
    takeSendIntent: () => null,
    promoteStreamToMessages: ({ followingMessages }) => {
      state.seals++
      state.rows = followingMessages
    },
    setActiveAssistantMessageId: id => { state.assistantId = id },
    isFirstVisibleUserMessage: () => false,
    landSentMessage: cid => state.pins.push(cid),
    steerKeyboardDismissRequestRef: { current: null },
    chatId: 'test-chat',
    setCommittedSteerKeyboardDismiss: () => assert.fail('no keyboard dismissal requested'),
    commitMessages: update => { state.rows = update(state.rows) },
    insertMessageBatchByTs: (prev, rows) => [...prev, ...rows],
    pendingQueue: {
      completeByCid: cids => state.retired.push(...cids),
    },
    forgetSendIntent: () => {},
    onOwnerActivityRef: { current: () => { state.activity++ } },
  }
  const callback = sliceBranch(
    chatViewSource, 'onSteeredIntoTurn: ({', '\n    onSteerDeliveryFailed:',
  ).replace('onSteeredIntoTurn: ', '').trim().replace(/,$/, '')
  const execute = new Function(...Object.keys(scope), `return (${callback})`)(...Object.values(scope))
  execute({ messages, nextAssistantMessageId: 'a2', sealedItems: [] })
  return state
}

test('a hidden peer cut seals output without showing an owner row or moving the reader', () => {
  const carrier = {
    role: 'user', cid: 'peer-1', ts: 1, content: 'internal coordination',
    hidden: true, kind: 'peer_message', peer_message_through: { id: 'note-1' },
  }
  const result = runSteerCut([carrier])
  assert.deepEqual(result.rows, [{ ...carrier, steered: true }])
  assert.equal(result.rows.filter(m => !m.hidden).length, 0)
  assert.deepEqual(result.pins, [])
  assert.equal(result.activity, 0)
  assert.equal(result.seals, 1)
  assert.equal(result.assistantId, 'a2')
  assert.deepEqual(result.retired, ['peer-1'])
})

test('a mixed steer pins the first visible owner row, never its hidden carrier', () => {
  const carrier = { cid: 'peer-1', ts: 1, hidden: true, content: 'peer data' }
  const owner = { cid: 'owner-1', ts: 2, content: 'keep going', attachments: [{ name: 'image.png' }] }
  const result = runSteerCut([carrier, owner])
  assert.deepEqual(result.pins, ['owner-1'])
  assert.equal(result.activity, 1)
  assert.deepEqual(result.retired, ['peer-1', 'owner-1'])
  assert.deepEqual(result.rows[1].attachments, owner.attachments)
})
