/**
 * Unit tests for usePendingQueue (cid-identity model).
 *
 * Run with:
 *   cd frontend && node --loader=./src/components/ChatView/hooks/__tests__/react-loader.mjs \
 *     --test src/components/ChatView/hooks/__tests__/usePendingQueue.test.js
 *
 * The loader aliases `react` -> react-hook-shim so the hook can be
 * driven from node without a renderer. See react-hook-shim.mjs.
 *
 * Identity is the client-minted `cid`; it never changes across the
 * optimistic→confirm display-ts update. There is no swap, no reissued-ts
 * guard, and no content-identity hydrate heuristic — hydrate/confirm/promote
 * all key on cid.
 */
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { renderHook } from './react-hook-shim.mjs'
import usePendingQueue from '../usePendingQueue.js'
import { canFastForwardQueue } from '../../chatRuntimeState.js'

function fixtureMsg(overrides = {}) {
  return {
    role: 'user',
    content: 'hi',
    ts: 100,
    cid: 'cid-1',
    queued: true,
    ...overrides,
  }
}

test('add appends and the ref updates synchronously', () => {
  const { result } = renderHook(usePendingQueue)
  result.current.add(fixtureMsg())
  assert.equal(result.current.pendingMessagesRef.current.length, 1)
  assert.equal(result.current.pendingMessagesRef.current[0].cid, 'cid-1')
  assert.equal(result.current.pendingMessagesRef.current[0].position, 1)
  result.current.add(fixtureMsg({ cid: 'cid-2', ts: 200 }))
  assert.equal(result.current.pendingMessagesRef.current.length, 2)
  assert.equal(result.current.pendingMessagesRef.current[1].position, 2)
})

test('_fromServerList carries the server row\'s explicit cid', () => {
  // Post-card-221 every server row carries an explicit cid (client-minted, or a
  // backfilled `legacy-<ts>`); _fromServerList carries it through unchanged.
  const { result } = renderHook(usePendingQueue, [
    { role: 'user', content: 'legacy', ts: 42, cid: 'legacy-42' },
  ])
  const list = result.current.pendingMessagesRef.current
  assert.equal(list.length, 1)
  assert.equal(list[0].cid, 'legacy-42')
  assert.equal(list[0].serverTs, true)
})

test('confirmQueued preserves cid while updating ts and position (no remount)', () => {
  const { result } = renderHook(usePendingQueue)
  result.current.add(fixtureMsg({ cid: 'stable-x', ts: 999 }), { inFlight: true })
  result.current.confirmQueued('stable-x', { ts: 12345, position: 3 })
  const list = result.current.pendingMessagesRef.current
  assert.equal(list[0].cid, 'stable-x', 'cid is the stable identity across confirm')
  assert.equal(list[0].ts, 12345, 'ts is display-only and updates in place')
  assert.equal(list[0].position, 3)
  assert.equal(list[0].serverTs, true)
})

test('a steer reservation hides a row without removing its durable queue record', () => {
  const { result } = renderHook(() => usePendingQueue([
    { role: 'user', content: 'first', ts: 1, cid: 'a' },
    { role: 'user', content: 'second', ts: 2, cid: 'b' },
  ]))

  result.current.reserveForSteer(['a'])

  assert.deepEqual(
    result.current.pendingMessagesRef.current.map(m => m.cid),
    ['a', 'b'],
    'Stop/reconnect recovery still sees the complete persisted queue',
  )
  assert.deepEqual(
    result.current.visiblePendingMessages.map(m => m.cid),
    ['b'],
    'the accepted row is no longer presented as an actionable queue item',
  )
  assert.deepEqual(
    result.current.getSteerCandidates().map(m => m.cid),
    ['b'],
    'event handlers read the same synchronous visible queue as render',
  )
  assert.deepEqual(
    result.current.steerReservedMessages.map(m => m.cid),
    ['a'],
    'accepted steering stays visible inline while provider delivery settles',
  )
})

test('a direct steer is created inline without flashing through the queue', () => {
  const { result } = renderHook(usePendingQueue)

  result.current.add(fixtureMsg({ cid: 'direct' }), { inFlight: true })
  result.current.reserveForSteer(['direct'])

  assert.deepEqual(result.current.visiblePendingMessages, [])
  assert.deepEqual(
    result.current.steerReservedMessages.map(m => m.cid),
    ['direct'],
  )
  assert.deepEqual(
    result.current.pendingMessagesRef.current.map(m => m.cid),
    ['direct'],
    'the safety reserve remains available to failure recovery',
  )
})

test('hidden product events remain durable but never enter the owner queue tray', () => {
  const { result } = renderHook(() => usePendingQueue([
    { role: 'user', content: 'owner follow-up', ts: 1, cid: 'owner' },
    {
      role: 'user', content: 'internal child result', ts: 2, cid: 'product',
      hidden: true, kind: 'delegation_result',
    },
  ]))

  assert.deepEqual(
    result.current.pendingMessagesRef.current.map(m => m.cid),
    ['owner', 'product'],
  )
  assert.deepEqual(
    result.current.visiblePendingMessages.map(m => m.cid),
    ['owner'],
  )
  assert.deepEqual(
    result.current.getSteerCandidates().map(m => m.cid),
    ['owner'],
  )
})

test('a deferred-cut hydrate keeps a reserved row hidden until its cut', () => {
  const { result } = renderHook(() => usePendingQueue([
    { role: 'user', content: 'first', ts: 1, cid: 'a' },
  ]))

  result.current.reserveForSteer(['a'])
  result.current.hydrate([
    { role: 'user', content: 'first', ts: 1, cid: 'a' },
  ], { revision: 0 })

  assert.equal(result.current.pendingMessagesRef.current.length, 1)
  assert.deepEqual(result.current.visiblePendingMessages, [])

  result.current.cancelByCid('a')
  assert.deepEqual(result.current.pendingMessagesRef.current, [])
  assert.deepEqual(result.current.visiblePendingMessages, [])
})

test('a rejected steer releases its unchanged row back to the tray', () => {
  const { result } = renderHook(() => usePendingQueue([
    { role: 'user', content: 'first', ts: 1, cid: 'a' },
  ]))

  result.current.reserveForSteer(['a'])
  result.current.releaseSteerReservation(['a'])

  assert.deepEqual(
    result.current.visiblePendingMessages.map(m => m.cid),
    ['a'],
  )
  assert.deepEqual(result.current.steerReservedMessages, [])
})

test('confirmQueued can replace optimistic content with the server canonical row', () => {
  const { result } = renderHook(usePendingQueue)
  result.current.add(fixtureMsg({ cid: 'stable-x', ts: 999, content: 'clean draft' }), { inFlight: true })
  result.current.confirmQueued('stable-x', {
    ts: 12345,
    position: 2,
    serverMsg: {
      role: 'user',
      ts: 12345,
      cid: 'stable-x',
      content: 'clean draft\n\n[Files in this session:\n- Screenshot.png → /x.png\n]',
      attachments: [{ name: 'Screenshot.png' }],
    },
  })
  const list = result.current.pendingMessagesRef.current
  assert.equal(list[0].cid, 'stable-x', 'client cid stays stable for row UI')
  assert.equal(list[0].ts, 12345)
  assert.equal(list[0].content.includes('[Files in this session:'), true,
    'canonical server content is retained for force-steer matching')
  assert.equal(list[0].attachments[0].name, 'Screenshot.png')
  assert.equal(list[0].serverTs, true)
  assert.equal(list[0].position, 2)
})

test('confirming an edit that removed the last file clears the row\'s file list', () => {
  const { result } = renderHook(usePendingQueue)
  result.current.add(fixtureMsg({ cid: 'edited', attachments: [{ name: 'photo.png' }] }))
  result.current.confirmQueued('edited', { ts: 5 })
  assert.equal(result.current.pendingMessagesRef.current[0].attachments.length, 1, 'a bare acknowledgement keeps the files')
  result.current.confirmQueued('edited', { serverMsg: { role: 'user', cid: 'edited', ts: 5, content: 'text only' } })
  const [row] = result.current.pendingMessagesRef.current
  assert.equal(row.attachments, undefined)
  assert.equal(row.content, 'text only')
})

test('promoteByCid returns the matching entry and removes it', () => {
  const { result } = renderHook(usePendingQueue)
  result.current.add(fixtureMsg({ cid: 'a', ts: 1 }))
  result.current.add(fixtureMsg({ cid: 'b', ts: 2 }))
  result.current.add(fixtureMsg({ cid: 'c', ts: 3 }))
  const got = result.current.promoteByCid('b')
  assert.equal(got.cid, 'b')
  assert.equal(result.current.pendingMessagesRef.current.length, 2)
  assert.deepEqual(
    result.current.pendingMessagesRef.current.map(m => m.cid),
    ['a', 'c'],
  )
})

test('promoteByCid returns null when no match', () => {
  const { result } = renderHook(usePendingQueue)
  result.current.add(fixtureMsg({ cid: 'a', ts: 1 }))
  assert.equal(result.current.promoteByCid('nope'), null)
  assert.equal(result.current.pendingMessagesRef.current.length, 1)
})

test('promoteAll collapses the matching cid and everything after it', () => {
  const { result } = renderHook(usePendingQueue)
  result.current.add(fixtureMsg({ cid: 'a', ts: 1, content: 'first' }))
  result.current.add(fixtureMsg({ cid: 'b', ts: 2, content: 'second' }))
  result.current.add(fixtureMsg({ cid: 'c', ts: 3, content: 'third' }))
  const got = result.current.promoteAll('b')
  assert.equal(got.cid, 'b')
  assert.equal(got.ts, 2)
  // Single-newline join matches backend promotion and avoids an extra blank row.
  assert.equal(got.content, 'second\nthird')
  assert.deepEqual(
    result.current.pendingMessagesRef.current.map(m => m.cid),
    ['a'],
  )
})

test('promoteAll() with no arg collapses the whole queue from the head', () => {
  const { result } = renderHook(usePendingQueue)
  result.current.add(fixtureMsg({ cid: 'a', ts: 1, content: 'first' }))
  result.current.add(fixtureMsg({ cid: 'b', ts: 2, content: 'second' }))
  const got = result.current.promoteAll()
  assert.equal(got.content, 'first\nsecond')
  assert.deepEqual(result.current.pendingMessagesRef.current, [])
})

test('promoteManyByCid preserves later entries not consumed by the backend', () => {
  const { result } = renderHook(usePendingQueue)
  result.current.add(fixtureMsg({ cid: 'a', ts: 1, content: 'first' }))
  result.current.add(fixtureMsg({ cid: 'b', ts: 2, content: 'second' }))
  result.current.add(fixtureMsg({ cid: 'c', ts: 3, content: 'third' }))
  const got = result.current.promoteManyByCid(['a', 'b'])
  assert.equal(got.content, 'first\nsecond')
  assert.deepEqual(
    result.current.pendingMessagesRef.current.map(m => m.cid),
    ['c'],
  )
})

test('promoteAll returns null when no matching anchor cid exists', () => {
  const { result } = renderHook(usePendingQueue)
  result.current.add(fixtureMsg({ cid: 'a', ts: 1 }))
  assert.equal(result.current.promoteAll('missing'), null)
  assert.equal(result.current.pendingMessagesRef.current.length, 1)
})

test('cancelByCid removes the matching entry', () => {
  // Used in doSend's error rollback, the "server said started" branch, and the
  // X-in-tray cancel — cid is the one stable handle across every path.
  const { result } = renderHook(usePendingQueue)
  result.current.add(fixtureMsg({ cid: 'x', ts: 99 }))
  result.current.add(fixtureMsg({ cid: 'y', ts: 100 }))
  result.current.cancelByCid('x')
  assert.equal(result.current.pendingMessagesRef.current.length, 1)
  assert.equal(result.current.pendingMessagesRef.current[0].cid, 'y')
})

test('restoreByCid restores only the cancelled row into the current queue', () => {
  const { result } = renderHook(() => usePendingQueue([
    { cid: 'a', content: 'A', ts: 1 },
    { cid: 'b', content: 'B', ts: 2 },
  ]))

  const cancelled = result.current.pendingMessagesRef.current[0]
  result.current.cancelByCid('a')
  result.current.add({ cid: 'c', content: 'C', ts: 3, serverTs: true })
  result.current.cancelByCid('b')
  result.current.restoreByCid(cancelled, 0)

  assert.deepEqual(
    result.current.pendingMessagesRef.current.map(row => row.cid),
    ['a', 'c'],
  )
})

test('cancelByCid removes a row by its explicit (backfilled legacy) cid', () => {
  const { result } = renderHook(usePendingQueue, [
    { role: 'user', content: 'legacy', ts: 55, cid: 'legacy-55' },
  ])
  result.current.cancelByCid('legacy-55')
  assert.deepEqual(result.current.pendingMessagesRef.current, [])
})

test('hydrate replaces a RESOLVED local entry with server state; ref updates synchronously', () => {
  // hydrate is a merge, not a wholesale replace, but it only PRESERVES entries
  // whose POST is still in flight. A resolved local entry (confirmed) the
  // server no longer lists is authoritative server state's to drop.
  const { result } = renderHook(usePendingQueue)
  result.current.add(fixtureMsg({ cid: 'local', ts: 1 }), { inFlight: true })
  result.current.confirmQueued('local', { ts: 1 })
  result.current.hydrate([
    { role: 'user', content: 'srv', ts: 50, cid: 's50' },
    { role: 'user', content: 'srv2', ts: 60, cid: 's60' },
  ], { revision: 0 })
  const list = result.current.pendingMessagesRef.current
  assert.equal(list.length, 2)
  assert.equal(list[0].cid, 's50')
  assert.equal(list[1].cid, 's60')
  assert.equal(list[0].queued, true)
})

test('hydrate reuses the local row identity when the server row shares its cid', () => {
  // The server echoes the same cid the client minted, so hydrate matches by cid
  // and the row keeps its stable identity (QueuedMessages keeps its UI state).
  const { result } = renderHook(usePendingQueue)
  result.current.add(fixtureMsg({ cid: 'stable-x', ts: 999 }), { inFlight: true })
  result.current.confirmQueued('stable-x', { ts: 12345 })
  result.current.hydrate([{ role: 'user', content: 'hi', ts: 12345, cid: 'stable-x' }], { revision: 0 })
  const list = result.current.pendingMessagesRef.current
  assert.equal(list.length, 1)
  assert.equal(list[0].cid, 'stable-x', 'hydrate keeps the shared cid')
  assert.equal(list[0].ts, 12345)
})

test('hydrate([]) PRESERVES an optimistic entry whose POST is still in flight', () => {
  // A reconcile-fetch that lands while an optimistic entry's persistence POST
  // is still in flight must NOT drop it: the server is racing this read.
  const { result } = renderHook(usePendingQueue)
  result.current.add(fixtureMsg({ cid: 'inflight-1', ts: 777, content: 're-queued combined' }), { inFlight: true })
  result.current.hydrate([], { revision: 0 })
  const list = result.current.pendingMessagesRef.current
  assert.equal(list.length, 1, 'the in-flight optimistic entry survives hydrate([])')
  assert.equal(list[0].cid, 'inflight-1')
  assert.equal(list[0].content, 're-queued combined')
})

test('a server-CONFIRMED add({inFlight:false}) is DROPPED by a later hydrate([])', () => {
  // The fresh-send queued path add()s an already-server-confirmed entry with
  // inFlight:false. In-flight protection is optimistic-only, so a later
  // hydrate([]) the authoritative server list omits is free to drop it.
  const { result } = renderHook(usePendingQueue)
  result.current.add(fixtureMsg({ cid: 'confirmed', ts: 123, content: 'server-confirmed', serverTs: true }), { inFlight: false })
  result.current.hydrate([], { revision: 0 })
  assert.deepEqual(result.current.pendingMessagesRef.current, [],
    'a confirmed entry the server omits is dropped by hydrate, not resurrected')
})

test('explicit preserveMissing keeps a missing visible row but downgrades fast-forward confirmation', () => {
  const { result } = renderHook(usePendingQueue)
  result.current.add(fixtureMsg({ cid: 's-123', ts: 123, content: 'do not drop me', serverTs: true }))
  result.current.hydrate([], { revision: 0, preserveMissing: true })
  let list = result.current.pendingMessagesRef.current
  assert.equal(list.length, 1, 'the visible queued row stays visible')
  assert.equal(list[0].content, 'do not drop me')
  assert.equal(list[0].serverTs, false,
    'the row is no longer force-steerable until the server confirms it again')
  assert.equal(list[0].missingFromServer, true)
  result.current.hydrate([{ role: 'user', content: 'do not drop me', ts: 123, cid: 's-123' }], { revision: 0 })
  list = result.current.pendingMessagesRef.current
  assert.equal(list.length, 1)
  assert.equal(list[0].serverTs, true,
    'a later authoritative server row re-confirms fast-forward eligibility')
})

test('an in-flight entry survives hydrate regardless of POST-vs-fetch ordering', () => {
  // Ordering A: fetch (hydrate) wins, THEN the POST confirms.
  const a = renderHook(usePendingQueue)
  a.result.current.add(fixtureMsg({ cid: 'race-a', ts: 500, content: 'combined' }), { inFlight: true })
  a.result.current.hydrate([], { revision: 0 })
  assert.equal(a.result.current.pendingMessagesRef.current.length, 1,
    'entry survives the reconcile that ran before the POST committed')
  a.result.current.confirmQueued('race-a', { ts: 9001 })
  const afterA = a.result.current.pendingMessagesRef.current
  assert.equal(afterA.length, 1)
  assert.equal(afterA[0].cid, 'race-a', 'cid stays stable through the confirm')
  assert.equal(afterA[0].ts, 9001, 'server ts promoted in')

  // Ordering B: the POST confirms FIRST (no longer in-flight), THEN a reconcile
  // carrying that cid arrives.
  const b = renderHook(usePendingQueue)
  b.result.current.add(fixtureMsg({ cid: 'race-b', ts: 600, content: 'combined' }), { inFlight: true })
  b.result.current.confirmQueued('race-b', { ts: 9002 })
  b.result.current.hydrate([{ role: 'user', content: 'combined', ts: 9002, cid: 'race-b' }], { revision: 0 })
  const afterB = b.result.current.pendingMessagesRef.current
  assert.equal(afterB.length, 1, 'no duplicate when the server now lists the entry')
  assert.equal(afterB[0].cid, 'race-b', 'reconcile reuses the shared cid')
})

test('confirmQueued clears in-flight so a later hydrate treats the entry as server state', () => {
  const { result } = renderHook(usePendingQueue)
  result.current.add(fixtureMsg({ cid: 'committed', ts: 700 }), { inFlight: true })
  result.current.confirmQueued('committed', { ts: 8001 })
  result.current.hydrate([], { revision: 0 })
  assert.deepEqual(result.current.pendingMessagesRef.current, [],
    'a committed (not in-flight) entry the server omits is dropped by hydrate')
})

test('a cancelled entry does NOT resurrect on a later hydrate', () => {
  const { result } = renderHook(usePendingQueue)
  result.current.add(fixtureMsg({ cid: 'cancel-cid', ts: 800 }), { inFlight: true })
  result.current.cancelByCid('cancel-cid')
  result.current.hydrate([], { revision: 0 })
  assert.deepEqual(result.current.pendingMessagesRef.current, [],
    'cancelByCid entry stays gone across hydrate')
})

test('serverTs gate: optimistic add starts unconfirmed; confirm/hydrate confirm it', () => {
  // Fast-forward (steer) only converts SERVER-confirmed rows; usePendingQueue
  // stamps serverTs true on exactly the confirmed paths.
  const { result } = renderHook(usePendingQueue)
  result.current.add(fixtureMsg({ cid: 'opt-1', ts: 111 }), { inFlight: true })
  assert.equal(result.current.pendingMessagesRef.current[0].serverTs, false,
    'an optimistic add is not server-confirmed until its POST acks')
  result.current.confirmQueued('opt-1', { ts: 222 })
  assert.equal(result.current.pendingMessagesRef.current[0].serverTs, true,
    'confirmQueued confirms the entry')
  result.current.add(fixtureMsg({ cid: 'srv-add', ts: 333, serverTs: true }), { inFlight: false })
  assert.equal(
    result.current.pendingMessagesRef.current.find(m => m.cid === 'srv-add').serverTs,
    true, 'a server-confirmed add is confirmed by construction')
  result.current.hydrate([{ role: 'user', content: 'srv', ts: 444, cid: 's444' }], { revision: 0 })
  assert.equal(result.current.pendingMessagesRef.current[0].serverTs, true,
    'hydrated entries are server-confirmed')
})

test('a promoted entry does NOT resurrect on a later hydrate', () => {
  const { result } = renderHook(usePendingQueue)
  result.current.add(fixtureMsg({ cid: 'promote-me', ts: 900 }), { inFlight: true })
  result.current.add(fixtureMsg({ cid: 'keep-me', ts: 901 }), { inFlight: true })
  result.current.promoteManyByCid(['promote-me'])
  result.current.hydrate([], { revision: 0 })
  assert.deepEqual(
    result.current.pendingMessagesRef.current.map(m => m.cid),
    ['keep-me'],
    'the promoted entry is not resurrected; the still-in-flight sibling survives',
  )
})

test('hydrate matches a still-in-flight optimistic row by its shared cid (no twin)', () => {
  // The POST ack can race the runtime hydrate: the server row arrives (carrying
  // the same cid) before confirmQueued runs. hydrate reconciles by cid — one
  // row, not a duplicate.
  const { result } = renderHook(usePendingQueue)
  result.current.add({ cid: 'local-1', role: 'user', content: 'hello', ts: 100, queued: true }, { inFlight: true })
  result.current.hydrate([{ role: 'user', content: 'hello', ts: 101, cid: 'local-1' }], { revision: 0 })
  assert.equal(result.current.pendingMessagesRef.current.length, 1)
  assert.equal(result.current.pendingMessagesRef.current[0].cid, 'local-1')
  assert.equal(result.current.pendingMessagesRef.current[0].ts, 101)
  assert.equal(result.current.pendingMessagesRef.current[0].serverTs, true)
})

test('two distinct in-flight rows with identical text stay distinct (cid disambiguates)', () => {
  // No content-identity collapse: two independent sends carry distinct cids and
  // both survive, even with identical text. The server row carries one of the
  // cids and reconciles to exactly that row.
  const { result } = renderHook(usePendingQueue)
  result.current.add({ cid: 'local-1', role: 'user', content: 'same', ts: 100, queued: true }, { inFlight: true })
  result.current.add({ cid: 'local-2', role: 'user', content: 'same', ts: 101, queued: true }, { inFlight: true })
  result.current.hydrate([{ role: 'user', content: 'same', ts: 102, cid: 'local-1' }], { revision: 0 })
  const list = result.current.pendingMessagesRef.current
  assert.equal(list.length, 2, 'the reconciled server row + the still-in-flight sibling')
  assert.ok(list.find(m => m.cid === 'local-1'))
  assert.ok(list.find(m => m.cid === 'local-2'))
})

// ── The deferred steer's 202 must confirm one row, not hydrate the tray ──────
// A Claude steer is accepted at HTTP arrival but its transcript split (and so
// the cut that retires the tray row) happens later, at the runner's interrupt
// boundary. The 202 therefore echoes a queue snapshot taken BEFORE the cut,
// and the two can land in either order. These pin why doSend confirms the one
// cid it owns instead of reconciling the whole tray against that snapshot.

test('confirming the deferred steer row is a no-op once the cut retired it', () => {
  const { result } = renderHook(usePendingQueue)
  result.current.add(fixtureMsg({ cid: 'steered', ts: 500 }), { inFlight: true })
  // The runner's cut lands first: onSteeredIntoTurn renders the row inline and
  // cancels its tray entry.
  result.current.cancelByCid('steered')
  // ...and only then does the steer's own 202 resolve.
  result.current.confirmQueued('steered', { ts: 500 })
  assert.deepEqual(
    result.current.pendingMessagesRef.current, [],
    'the row is already inline in the transcript; confirming must not put a '
    + 'second copy back in the tray',
  )
})

test('a pre-cut queue snapshot cannot resurrect a committed steer or drop later sends', () => {
  const { result } = renderHook(usePendingQueue)
  const steered = fixtureMsg({ cid: 'steered', ts: 500 })
  result.current.add(steered, { inFlight: true })
  result.current.reserveForSteer(['steered'])
  result.current.add(fixtureMsg({ cid: 'later', ts: 600 }), { inFlight: true })
  result.current.confirmQueued('later', { ts: 600 })
  result.current.completeByCid([steered.cid])
  result.current.hydrate([steered], { revision: 0 })
  assert.deepEqual(result.current.visiblePendingMessages.map(m => m.cid), ['later'])
  assert.deepEqual(result.current.steerReservedMessages, [])
  assert.deepEqual(result.current.getSteerCandidates().map(m => m.cid), ['later'])
})

for (const lateAction of ['confirm', 'cancel', 'restore', 'add']) {
  test(`a committed steer stays retired after late ${lateAction} and stale hydration`, () => {
    const { result } = renderHook(usePendingQueue)
    const row = fixtureMsg({ cid: 'steered' })
    result.current.add(row)
    result.current.hydrateFromTranscript([], [row], 0)
    if (lateAction === 'confirm') result.current.confirmQueued(row.cid, { ts: 300 })
    if (lateAction === 'cancel') result.current.cancelByCid(row.cid)
    if (lateAction === 'restore') result.current.restoreByCid(row, 0)
    if (lateAction === 'add') result.current.add(row)
    result.current.hydrate([row], { revision: 0 })
    assert.deepEqual(result.current.pendingMessages, [])
  })
}

test('a genuinely refused steer remains recoverable through queue refresh', () => {
  const { result } = renderHook(usePendingQueue)
  const row = fixtureMsg()
  result.current.add(row)
  result.current.reserveForSteer([row.cid])
  result.current.releaseSteerReservation([row.cid])
  result.current.hydrate([row], { revision: 0 })
  assert.deepEqual(result.current.visiblePendingMessages.map(m => m.cid), [row.cid])
})

test('confirming one cid leaves a concurrently-queued row alone', () => {
  const { result } = renderHook(usePendingQueue)
  result.current.add(fixtureMsg({ cid: 'steered', ts: 500 }), { inFlight: true })
  result.current.add(fixtureMsg({ cid: 'later', ts: 600 }), { inFlight: true })
  result.current.confirmQueued('later', { ts: 600 })
  result.current.confirmQueued('steered', { ts: 500 })
  const list = result.current.pendingMessagesRef.current
  assert.deepEqual(list.map(m => m.cid), ['steered', 'later'])
  assert.ok(
    list.every(m => m.serverTs === true),
    'both rows are server-confirmed, so fast-forward stays available on both',
  )
})

test('confirmedQueue hands over confirmed rows, and never over a newer cached queue', () => {
  const { result } = renderHook(usePendingQueue)
  result.current.hydrate([{ role: 'user', content: 'saved', ts: 42, cid: 'saved' }], { revision: 4 })
  result.current.add(fixtureMsg({ cid: 'unsent', ts: 500 }), { inFlight: true })
  const handed = result.current.confirmedQueue(4)
  assert.deepEqual(handed.pending_messages.map(row => row.cid), ['saved'])
  assert.equal(handed.pending_revision, 4)
  assert.ok(result.current.confirmedQueue(undefined), 'a cache without a queue takes this one')
  assert.equal(result.current.confirmedQueue(5), null)
})

// Exercise the real IndexedDB owner, not a second in-memory approximation of
// the local queue. The render shim only supplies React's hook lifecycle.
import { IDBFactory } from 'fake-indexeddb'
import {
  clearOutboxForTests, enqueueIntent, markIntentLocallyQueued,
  retireIntent, listIntents, claimIntentDispatch, cancelLocalIntent, editLocalIntent,
  drainOutbox, deliverIntent, discardRejectedIntent,
} from '../../chatOutbox.js'

const localScope = { chatId: 'chat-local', principalKey: '["owner",1,"owner","",""]' }
async function localFixture() {
  // These projection cases have no competing tab; outbox tests own contention.
  Object.defineProperty(globalThis, 'navigator', { configurable: true, value: {
    locks: { request: async (_name, options, callback) => (callback || options)({ name: 'mobius-chat-outbox' }) },
  } })
  globalThis.indexedDB = new IDBFactory()
  await clearOutboxForTests()
}
function localIntent(cid = 'local-1', extra = {}) {
  return {
    ...localScope, cid, locallyQueued: true,
    body: { content: `message ${cid}`, cid }, ...extra,
  }
}
async function flushLocalRead() {
  for (let i = 0; i < 6; i += 1) await new Promise(resolve => setImmediate(resolve))
}

test('deferred intent survives finished POST and empty hydrates, including remount', async () => {
  await localFixture()
  await enqueueIntent(localIntent())
  let hook = renderHook(() => usePendingQueue([], localScope))
  await flushLocalRead()
  hook.result.current.clearInFlight('local-1')
  hook.result.current.hydrate([], { revision: 0 })
  assert.deepEqual(hook.result.current.visiblePendingMessages.map(m => m.cid), ['local-1'])
  assert.equal(hook.result.current.visiblePendingMessages[0].localOnly, true)
  hook.unmount()
  hook = renderHook(() => usePendingQueue([], localScope))
  await flushLocalRead()
  assert.deepEqual(hook.result.current.visiblePendingMessages.map(m => m.cid), ['local-1'])
  hook.unmount()
})

test('ordinary in-flight online enqueue does not flash a second queue row', async () => {
  await localFixture()
  const hook = renderHook(() => usePendingQueue([], localScope))
  await flushLocalRead()
  await enqueueIntent(localIntent('online', { locallyQueued: false }))
  assert.deepEqual(hook.result.current.visiblePendingMessages, [])
  await markIntentLocallyQueued('online', localScope)
  assert.deepEqual(hook.result.current.visiblePendingMessages.map(m => m.cid), ['online'])
  hook.unmount()
})

test('local projection and optimistic caller deduplicate by cid, not content', async () => {
  await localFixture()
  const hook = renderHook(() => usePendingQueue([], localScope))
  await flushLocalRead()
  hook.result.current.add(fixtureMsg({ cid: 'local-1' }), { inFlight: true })
  await enqueueIntent(localIntent())
  hook.result.current.add(fixtureMsg({ cid: 'local-1' }))
  assert.equal(hook.result.current.pendingMessages.length, 1)
  hook.result.current.hydrate([{ cid: 'local-1', content: 'canonical', ts: 42 }], { revision: 0 })
  assert.equal(hook.result.current.pendingMessages.length, 1)
  assert.equal(hook.result.current.pendingMessages[0].serverTs, true)
  assert.equal(hook.result.current.pendingMessages[0].localOnly, false)
  hook.result.current.hydrate([], { revision: 0 })
  assert.deepEqual(hook.result.current.pendingMessages, [], 'consumed server row is not resurrected by local persistence')
  hook.unmount()
})

test('delivery retirement survives stale empty runtime until exact transcript proof then stays gone', async () => {
  await localFixture()
  const hook = renderHook(() => usePendingQueue([], localScope))
  await flushLocalRead()
  await enqueueIntent(localIntent())
  await retireIntent('local-1', { chatId: localScope.chatId, outcome: 'delivered' })
  assert.equal((await listIntents(localScope.principalKey)).length, 0)
  assert.deepEqual(hook.result.current.pendingMessages.map(m => m.cid), ['local-1'])
  hook.result.current.hydrate([], { revision: 0 })
  assert.deepEqual(hook.result.current.pendingMessages.map(m => m.cid), ['local-1'])
  hook.result.current.hydrate([], { revision: 0, completedCids: ['local-1'] })
  assert.deepEqual(hook.result.current.pendingMessages, [])
  hook.unmount()
  const remount = renderHook(() => usePendingQueue([], localScope))
  await flushLocalRead()
  assert.deepEqual(remount.result.current.pendingMessages, [])
  remount.unmount()
})

for (const readOrder of ['outbox-first', 'transcript-first']) {
  test(`activation consumes the replayed cid with ${readOrder}, preserving identical independent input`, async () => {
    await localFixture()
    const content = 'review goals behavior'
    await enqueueIntent(localIntent('replayed', { body: { cid: 'replayed', content } }))
    await enqueueIntent(localIntent('next-input', { body: { cid: 'next-input', content } }))
    const hook = renderHook(() => usePendingQueue([], localScope))
    if (readOrder === 'outbox-first') {
      await flushLocalRead()
      // Delivery ends replay, but not presentation until activation observes
      // the canonical transcript. An empty runtime alone must not erase input.
      await retireIntent('replayed', { chatId: localScope.chatId, outcome: 'delivered' })
      hook.result.current.hydrate([], { revision: 0 })
      assert.deepEqual(hook.result.current.pendingMessages.map(m => m.cid).sort(), ['next-input', 'replayed'])
    }
    // This is the version-matched detail (cold entry) or detail-cache window
    // (warm entry) used by activation while its resumed turn is still live.
    hook.result.current.hydrateFromTranscript([], [
      { role: 'user', cid: 'replayed', content, ts: 42 },
      { role: 'assistant', id: 'resumed-run', content: 'I will review it.' },
      { role: 'user', cid: 'next-input', content, optimistic: true },
    ], 0)
    await flushLocalRead()
    assert.deepEqual(hook.result.current.pendingMessages.map(m => m.cid), ['next-input'])
    assert.equal(hook.result.current.pendingMessages[0].content, content)
    assert.equal(hook.result.current.pendingMessages[0].serverTs, false,
      'a mounted optimistic suffix is not acceptance proof')
    hook.result.current.hydrate([], { revision: 0 })
    assert.deepEqual(hook.result.current.pendingMessages.map(m => m.cid), ['next-input'])
    hook.unmount()
  })
}

test('activation consumes grouped transcript identities but leaves provider-unacknowledged steering reserved', async () => {
  await localFixture()
  const hook = renderHook(() => usePendingQueue([], localScope))
  await flushLocalRead()
  for (const cid of ['head', 'consumed', 'steer']) await enqueueIntent(localIntent(cid))
  hook.result.current.reserveForSteer(['steer'])
  hook.result.current.hydrateFromTranscript([
    { role: 'user', cid: 'steer', content: 'message steer', ts: 4 },
  ], [{ role: 'user', cid: 'head', _consumed_cids: ['head', 'consumed'], ts: 2 }], 0)
  assert.deepEqual(hook.result.current.pendingMessages.map(m => m.cid), ['steer'])
  assert.deepEqual(hook.result.current.steerReservedMessages.map(m => m.cid), ['steer'])
  assert.deepEqual(hook.result.current.visiblePendingMessages, [])
  hook.result.current.hydrateFromTranscript([], [{ role: 'user', cid: 'steer', ts: 4 }], 0)
  assert.deepEqual(hook.result.current.pendingMessages, [])
  assert.deepEqual(hook.result.current.steerReservedMessages, [])
  hook.unmount()
})

test('a live-turn refresh retires a steer its transcript committed, leaving other rows queued', () => {
  // A reconnect can replay the steer cut instead of delivering it live; the
  // forced refresh that follows keeps the local turn and skips the queue list.
  // Its transcript alone must end the reservation, or the reserved row and the
  // transcript row both render under the same cid.
  const { result } = renderHook(usePendingQueue, [
    fixtureMsg({ cid: 'steered', ts: 10 }),
    fixtureMsg({ cid: 'later', ts: 20 }),
  ])
  result.current.reserveForSteer(['steered'])
  assert.deepEqual(result.current.steerReservedMessages.map(m => m.cid), ['steered'])

  result.current.completeFromTranscript([
    { role: 'assistant', id: 'run:assistant:1', content: 'before' },
    { role: 'user', cid: 'steered', ts: 10, steered: true },
    { role: 'user', cid: 'local-only', ts: 30, optimistic: true },
  ])

  assert.deepEqual(result.current.steerReservedMessages, [])
  assert.deepEqual(result.current.pendingMessages.map(m => m.cid), ['later'])
  assert.deepEqual(result.current.visiblePendingMessages.map(m => m.cid), ['later'])
  // Completion is terminal: a stale list still naming the row cannot restore it.
  result.current.hydrate([fixtureMsg({ cid: 'steered', ts: 10 })], { revision: 0 })
  assert.deepEqual(result.current.pendingMessages.map(m => m.cid), ['later'])
})

test('cancelled local intent disappears and cannot return on hydrate or remount', async () => {
  await localFixture()
  const hook = renderHook(() => usePendingQueue([], localScope))
  await flushLocalRead()
  await enqueueIntent(localIntent())
  await retireIntent('local-1', { chatId: localScope.chatId, outcome: 'cancelled' })
  assert.deepEqual(hook.result.current.pendingMessages, [])
  hook.result.current.hydrate([], { revision: 0 })
  assert.deepEqual(hook.result.current.pendingMessages, [])
  hook.unmount()
  const remount = renderHook(() => usePendingQueue([], localScope))
  await flushLocalRead()
  assert.deepEqual(remount.result.current.pendingMessages, [])
  remount.unmount()
})

test('chat and principal switches release old local rows and ignore foreign events', async () => {
  await localFixture()
  const hook = renderHook(scope => usePendingQueue([], scope), localScope)
  await flushLocalRead()
  await enqueueIntent(localIntent())
  const second = { ...localScope, chatId: 'other-chat' }
  hook.rerender(second)
  assert.deepEqual(hook.result.current.pendingMessages, [])
  await enqueueIntent(localIntent('still-first'))
  assert.deepEqual(hook.result.current.pendingMessages, [])
  await enqueueIntent(localIntent('other', { chatId: second.chatId }))
  assert.deepEqual(hook.result.current.pendingMessages.map(m => m.cid), ['other'])
  hook.rerender({ ...second, principalKey: '["other-owner",1,"owner","",""]' })
  assert.deepEqual(hook.result.current.pendingMessages, [])
  hook.unmount()
})

test('local answers live on their card, stay disabled through delivery, and acknowledge explicitly', async () => {
  await localFixture()
  const hook = renderHook(() => usePendingQueue([], localScope))
  await flushLocalRead()
  await enqueueIntent(localIntent('answer', {
    type: 'answer', body: { cid: 'answer', question_id: 'q1', answers: { pick: 'No' }, hidden: true },
  }))
  assert.deepEqual(hook.result.current.visiblePendingMessages, [])
  assert.equal(hook.result.current.localAnswerIntents[0].body.question_id, 'q1')
  await retireIntent('answer', { chatId: localScope.chatId, outcome: 'delivered' })
  assert.equal(hook.result.current.localAnswerIntents[0].deliveryOutcome, 'delivered')
  hook.result.current.hydrate([], { revision: 0 })
  assert.equal(hook.result.current.localAnswerIntents.length, 1, 'unrelated queue refresh does not enable a duplicate answer')
  hook.result.current.acknowledgeLocalAnswers(['q1'])
  assert.deepEqual(hook.result.current.localAnswerIntents, [])
  hook.unmount()
})

test('logout clears local queue and answer presentation with the durable owner', async () => {
  await localFixture()
  const hook = renderHook(() => usePendingQueue([], localScope))
  await flushLocalRead()
  await enqueueIntent(localIntent())
  await enqueueIntent(localIntent('answer', { type: 'answer', body: { question_id: 'q1', answers: {} } }))
  await clearOutboxForTests()
  assert.deepEqual(hook.result.current.pendingMessages, [])
  assert.deepEqual(hook.result.current.localAnswerIntents, [])
  hook.unmount()
})

test('late transport failure cannot requeue a cid already confirmed and consumed', async () => {
  await localFixture()
  const hook = renderHook(() => usePendingQueue([], localScope))
  await flushLocalRead()
  await enqueueIntent(localIntent('accepted', { locallyQueued: false }))
  hook.result.current.hydrate([{ cid: 'accepted', content: 'accepted', ts: 2 }], { revision: 0 })
  hook.result.current.hydrate([], { revision: 0 })
  await markIntentLocallyQueued('accepted', localScope)
  assert.deepEqual(hook.result.current.pendingMessages, [])
  hook.unmount()
})

test('exact transcript completion clears both local and optimistic POST preservation', async () => {
  await localFixture()
  const hook = renderHook(() => usePendingQueue([], localScope))
  await flushLocalRead()
  hook.result.current.add(fixtureMsg({ cid: 'local-1' }), { inFlight: true })
  await enqueueIntent(localIntent())
  await retireIntent('local-1', { chatId: localScope.chatId, outcome: 'delivered' })
  assert.equal(hook.result.current.pendingMessages.length, 1)
  hook.result.current.hydrate([], { revision: 0, completedCids: ['local-1'] })
  assert.deepEqual(hook.result.current.pendingMessages, [])
  hook.unmount()
})

test('local edit and cancellation project committed outbox state without server calls or ghost restoration', async () => {
  await localFixture()
  const hook = renderHook(() => usePendingQueue([], localScope))
  await flushLocalRead()
  await enqueueIntent(localIntent())
  assert.equal(hook.result.current.pendingMessages[0].dispatchStarted, false)
  const edited = await editLocalIntent('local-1', { ...localScope, content: 'edited locally' })
  assert.equal(edited.status, 'saved')
  assert.equal(hook.result.current.pendingMessages[0].content, 'edited locally')
  assert.equal((await cancelLocalIntent('local-1', localScope)).status, 'cancelled')
  assert.deepEqual(hook.result.current.pendingMessages, [])
  hook.result.current.hydrate([], { revision: 0 })
  assert.deepEqual(hook.result.current.pendingMessages, [])
  hook.unmount()
})

test('claiming dispatch removes the UI proof of local-only cancellation before transport begins', async () => {
  await localFixture()
  const hook = renderHook(() => usePendingQueue([], localScope))
  await flushLocalRead()
  await enqueueIntent(localIntent())
  assert.equal(hook.result.current.pendingMessages[0].dispatchStarted, false)
  await claimIntentDispatch('local-1', localScope)
  assert.equal(hook.result.current.pendingMessages[0].dispatchStarted, true)
  assert.equal((await cancelLocalIntent('local-1', localScope)).status, 'uncertain')
  assert.equal(hook.result.current.pendingMessages.length, 1)
  hook.unmount()
})


test('rejected offline text survives empty reconciliation and remount until local copy is discarded', async () => {
  await localFixture()
  let hook = renderHook(() => usePendingQueue([], localScope))
  await flushLocalRead()
  const body = { cid: 'local-1', content: 'Long offline draft', attachments: [{ name: 'notes.txt' }] }
  await enqueueIntent(localIntent('local-1', { body }))
  await drainOutbox({ principalKey: localScope.principalKey,
    deliver: record => deliverIntent(record, async () => Response.json({ detail: {
      code: 'model_selection_required', message: 'Choose a model before sending this chat.',
    } }, { status: 409 })),
  })
  hook.result.current.hydrate([], { revision: 0 })
  assert.equal(hook.result.current.visiblePendingMessages[0].recoveryAvailable, true)
  assert.equal(hook.result.current.visiblePendingMessages[0].content, body.content)
  hook.unmount()
  hook = renderHook(() => usePendingQueue([], localScope))
  await flushLocalRead()
  assert.equal(hook.result.current.visiblePendingMessages[0].recoveryAvailable, true)
  assert.deepEqual(hook.result.current.visiblePendingMessages[0].attachments, body.attachments)
  await discardRejectedIntent('local-1', localScope)
  assert.deepEqual(hook.result.current.visiblePendingMessages, [])
  hook.unmount()
})

test('rejected answer releases local card lock without announcing a committed answer', async () => {
  await localFixture()
  const hook = renderHook(() => usePendingQueue([], localScope))
  await flushLocalRead()
  await enqueueIntent(localIntent('answer', {
    type: 'answer', body: { cid: 'answer', hidden: true, question_id: 'q1', answers: { Choice: 'My preserved answer' } },
  }))
  assert.equal(hook.result.current.localAnswerIntents.length, 1)
  await drainOutbox({ principalKey: localScope.principalKey,
    deliver: record => deliverIntent(record, async () => new Response('', { status: 400 })),
  })
  assert.deepEqual(hook.result.current.localAnswerIntents, [], 'QuestionCard may retry its still-unsubmitted per-card draft')
  assert.deepEqual(hook.result.current.visiblePendingMessages, [])
  hook.unmount()
})


for (const evidence of ['queue', 'transcript']) {
  test(`exact ${evidence} acceptance retires a rejected disk copy instead of reviving it on remount`, async () => {
    await localFixture()
    let hook = renderHook(() => usePendingQueue([], localScope))
    await flushLocalRead()
    await enqueueIntent(localIntent())
    await drainOutbox({ principalKey: localScope.principalKey,
      deliver: record => deliverIntent(record, async () => new Response('', { status: 400 })),
    })
    assert.equal(hook.result.current.visiblePendingMessages[0].recoveryAvailable, true)
    hook.result.current.hydrate(evidence === 'queue' ? [{ cid: 'local-1', content: 'accepted', ts: 1 }] : [],
      { revision: 0, ...(evidence === 'transcript' ? { completedCids: ['local-1'] } : {}) })
    await flushLocalRead()
    assert.deepEqual(await listIntents(localScope.principalKey), [])
    hook.unmount()
    hook = renderHook(() => usePendingQueue([], localScope))
    await flushLocalRead()
    assert.deepEqual(hook.result.current.visiblePendingMessages, [])
    hook.unmount()
  })
}

test('acceptance before a late rejection cleans the copy, while local cancellation is not acceptance proof', async () => {
  await localFixture()
  const hook = renderHook(() => usePendingQueue([], localScope))
  await flushLocalRead()
  await enqueueIntent(localIntent('accepted-first'))
  hook.result.current.hydrate([{ cid: 'accepted-first', content: 'accepted', ts: 1 }], { revision: 0 })
  await drainOutbox({ principalKey: localScope.principalKey,
    deliver: record => deliverIntent(record, async () => new Response('', { status: 400 })),
  })
  await flushLocalRead()
  assert.deepEqual(await listIntents(localScope.principalKey), [])
  await enqueueIntent(localIntent('cancelled-locally'))
  hook.result.current.cancelByCid('cancelled-locally')
  await drainOutbox({ principalKey: localScope.principalKey,
    deliver: record => deliverIntent(record, async () => new Response('', { status: 400 })),
  })
  await flushLocalRead()
  assert.equal((await listIntents(localScope.principalKey))[0].recovery, 'rejected', 'UI cancellation must not authorize deleting owner recovery')
  hook.unmount()
})


test('recovery copies stay visible but never block or enter the Steer candidate set', () => {
  const hook = renderHook(usePendingQueue)
  hook.result.current.add(fixtureMsg({ cid: 'rejected', recoveryAvailable: true, serverTs: false }))
  assert.equal(hook.result.current.visiblePendingMessages.length, 1)
  assert.deepEqual(hook.result.current.getSteerCandidates(), [], 'rejected-only tray has no Steer action')
  hook.result.current.add(fixtureMsg({ cid: 'queued', ts: 2, serverTs: true }))
  const candidates = hook.result.current.getSteerCandidates()
  assert.deepEqual(candidates.map(row => row.cid), ['queued'])
  assert.equal(canFastForwardQueue(candidates, true), true, 'real queued sibling remains steerable')
  assert.equal(hook.result.current.visiblePendingMessages.length, 2, 'rejected owner text stays visible')
  hook.result.current.add(fixtureMsg({ cid: 'optimistic', ts: 3, serverTs: false }))
  assert.deepEqual(hook.result.current.getSteerCandidates().map(row => row.cid), ['queued', 'optimistic'])
  assert.equal(canFastForwardQueue(hook.result.current.getSteerCandidates(), true), false,
    'optimistic candidates still need server confirmation before dispatch')
  hook.unmount()
})

test('starting the owner\'s own message releases the held rows locally, as the server does', () => {
  const { result } = renderHook(usePendingQueue)
  result.current.hydrate([
    fixtureMsg({ cid: 'held-a', ts: 1, held: true }),
    fixtureMsg({ cid: 'held-b', ts: 2, held: true }),
  ], { revision: 0 })
  result.current.add(fixtureMsg({ cid: 'typed', ts: 3 }), { inFlight: true })
  result.current.promoteManyByCid(['typed'])
  assert.deepEqual(
    result.current.pendingMessagesRef.current.map(row => [row.cid, row.held]),
    [['held-a', false], ['held-b', false]],
  )
})

test('a machine or app row starting leaves the held rows held', () => {
  const { result } = renderHook(usePendingQueue)
  result.current.hydrate([
    fixtureMsg({ cid: 'wake', ts: 1, hidden: true }),
    fixtureMsg({ cid: 'app', ts: 2, _initiated_by_app_id: 4 }),
    fixtureMsg({ cid: 'held-a', ts: 3, held: true }),
  ], { revision: 0 })
  result.current.promoteManyByCid(['wake'])
  result.current.promoteManyByCid(['app'])
  assert.deepEqual(
    result.current.pendingMessagesRef.current.map(row => [row.cid, row.held]),
    [['held-a', true]],
  )
})

test('an accepted empty Send clears every local hold, also on rows it did not start', () => {
  const { result } = renderHook(usePendingQueue)
  result.current.hydrate([
    fixtureMsg({ cid: 'wake', ts: 1, hidden: true }),
    fixtureMsg({ cid: 'held-a', ts: 2, held: true }),
  ], { revision: 0 })
  result.current.releaseHolds()
  assert.deepEqual(
    result.current.pendingMessagesRef.current.map(row => [row.cid, !!row.held]),
    [['wake', false], ['held-a', false]],
  )
})


test('only a row with owner proof releases the held rows', () => {
  for (const [row, releases] of [
    [fixtureMsg({ cid: 'owner', ts: 3, _owner_input_at: '2026-11-06T10:00:00+00:00' }), true],
    [fixtureMsg({ cid: 'agent', ts: 3, _agent_input: true }), false],
    [fixtureMsg({ cid: 'legacy', ts: 3 }), false],
  ]) {
    const { result } = renderHook(usePendingQueue)
    result.current.hydrate([fixtureMsg({ cid: 'held-a', ts: 1, held: true }), row], { revision: 0 })
    result.current.promoteManyByCid([row.cid])
    assert.equal(result.current.pendingMessagesRef.current[0].held, !releases, row.cid)
  }
})

test('a held row is shown in the tray again even if a Stop ended its steer', () => {
  const { result } = renderHook(usePendingQueue)
  result.current.hydrate([fixtureMsg({ cid: 'steering', ts: 1 })], { revision: 0 })
  result.current.reserveForSteer(['steering'])
  assert.equal(result.current.visiblePendingMessages.length, 0)
  result.current.hydrate([fixtureMsg({ cid: 'steering', ts: 1, held: true })], { revision: 0 })
  assert.deepEqual(result.current.visiblePendingMessages.map(row => row.cid), ['steering'])
})

test('a steer cut does not confirm or discard an in-flight sibling', () => {
  const { result } = renderHook(usePendingQueue)
  result.current.add(fixtureMsg({ cid: 'steered' }))
  result.current.add(fixtureMsg({ cid: 'in-flight' }), { inFlight: true })
  result.current.completeByCid(['steered'])
  assert.equal(result.current.pendingMessages[0].serverTs, false)
  result.current.hydrate([], { revision: 0 })
  assert.deepEqual(result.current.pendingMessages.map(row => row.cid), ['in-flight'])
})

test('a steer cut preserves a sibling recovery copy without changing its flags', () => {
  const { result } = renderHook(usePendingQueue)
  result.current.add(fixtureMsg({ cid: 'steered' }))
  result.current.add(fixtureMsg({ cid: 'recovery', localOnly: true, recoveryAvailable: true }))
  const recovery = result.current.pendingMessages[1]
  result.current.completeByCid(['steered'])
  assert.equal(result.current.pendingMessages[0], recovery)
  assert.deepEqual(result.current.getSteerCandidates(), [])
})

test('a fresh queue snapshot still reconciles after rejecting a pre-cut snapshot', () => {
  const { result } = renderHook(usePendingQueue)
  const row = fixtureMsg({ cid: 'steered' })
  result.current.add(row)
  result.current.add(fixtureMsg({ cid: 'later' }))
  result.current.completeByCid([row.cid])
  result.current.hydrate([row], { revision: 0 })
  assert.deepEqual(result.current.pendingMessages.map(m => m.cid), ['later'])
  result.current.hydrate([fixtureMsg({ cid: 'fresh' })], { revision: 0 })
  assert.deepEqual(result.current.pendingMessages.map(m => m.cid), ['fresh'])
})

test('completed identities do not leak across chat or principal changes', async () => {
  await localFixture()
  const hook = renderHook(scope => usePendingQueue([], scope), localScope)
  await flushLocalRead()
  const row = fixtureMsg({ cid: 'same-id' })
  hook.result.current.completeByCid([row.cid])
  hook.rerender({ ...localScope, chatId: 'another-chat' })
  hook.result.current.hydrate([row], { revision: 0 })
  assert.equal(hook.result.current.pendingMessages.length, 1)
  hook.result.current.completeByCid([row.cid])
  hook.rerender({ ...localScope, chatId: 'another-chat', principalKey: 'another-principal' })
  hook.result.current.hydrate([row], { revision: 0 })
  assert.equal(hook.result.current.pendingMessages.length, 1)
  hook.unmount()
})

for (const priorCut of [false, true]) {
  test(`a stale queue paired with newer transcript preserves siblings (prior cut: ${priorCut})`, () => {
    const { result } = renderHook(usePendingQueue)
    const steered = fixtureMsg({ cid: 'steered' })
    result.current.add(steered)
    if (priorCut) result.current.completeByCid([steered.cid])
    result.current.add(fixtureMsg({ cid: 'later' }))
    result.current.confirmQueued('later', { ts: 600 })
    result.current.hydrateFromTranscript([steered], [steered], 0)
    assert.deepEqual(result.current.pendingMessages.map(row => row.cid), ['later'])
  })
}

const cids = result => result.current.pendingMessages.map(row => row.cid)

test('a queue list read before a confirmed cancel cannot bring the row back', () => {
  const { result } = renderHook(usePendingQueue)
  const before = [fixtureMsg({ cid: 'a', ts: 1 }), fixtureMsg({ cid: 'b', ts: 2 })]
  result.current.hydrate(before, { revision: 1 })
  result.current.cancelByCid('a')
  // A list read before the DELETE committed lands while it is in flight.
  result.current.hydrate(before, { revision: 1 })
  assert.deepEqual(cids(result), ['a', 'b'])
  // The DELETE's acknowledgement retires the row again, at its revision...
  result.current.cancelByCid('a', { revision: 2 })
  assert.deepEqual(cids(result), ['b'])
  // ...so the same pre-cancel list arriving later is ignored whole.
  result.current.hydrate(before, { revision: 1 })
  assert.deepEqual(cids(result), ['b'])
  result.current.hydrate([fixtureMsg({ cid: 'b', ts: 2 })], { revision: 2 })
  assert.deepEqual(cids(result), ['b'])
})

test('a queue list read before a confirmed queue write cannot drop that row', () => {
  const { result } = renderHook(usePendingQueue)
  result.current.hydrate([fixtureMsg({ cid: 'a', ts: 1 })], { revision: 1 })
  result.current.add(fixtureMsg({ cid: 'b', ts: 2 }), { inFlight: true })
  result.current.confirmQueued('b', { ts: 2, revision: 2 })
  result.current.hydrate([fixtureMsg({ cid: 'a', ts: 1 })], { revision: 1 })
  assert.deepEqual(cids(result), ['a', 'b'])
  assert.equal(result.current.pendingMessages[1].serverTs, true)
  // A list at or after that revision is authoritative again.
  result.current.hydrate([fixtureMsg({ cid: 'a', ts: 1 })], { revision: 3 })
  assert.deepEqual(cids(result), ['a'])
})

test('a list read at the newest revision seen still applies', () => {
  const { result } = renderHook(usePendingQueue)
  result.current.confirmQueued('a', { revision: 4 })
  result.current.hydrate([fixtureMsg({ cid: 'a', ts: 1 })], { revision: 4 })
  assert.deepEqual(cids(result), ['a'])
  result.current.hydrate([fixtureMsg({ cid: 'a', ts: 1 }), fixtureMsg({ cid: 'z' })], { revision: 3 })
  assert.deepEqual(cids(result), ['a'])
})

test('a steer cut orders the queue: an older list neither restores the row nor drops later sends', () => {
  const { result } = renderHook(usePendingQueue)
  const steered = fixtureMsg({ cid: 'steered', ts: 1 })
  result.current.hydrate([steered], { revision: 1 })
  result.current.reserveForSteer(['steered'])
  result.current.add(fixtureMsg({ cid: 'later', ts: 2 }), { inFlight: true })
  result.current.confirmQueued('later', { ts: 2, revision: 2 })
  result.current.completeByCid(['steered'], { revision: 3 })
  // Read after the later send but before the cut: older than the cut.
  result.current.hydrate([steered, fixtureMsg({ cid: 'later', ts: 2 })], { revision: 2 })
  assert.deepEqual(result.current.visiblePendingMessages.map(row => row.cid), ['later'])
  assert.deepEqual(result.current.steerReservedMessages, [])
  // Read before the later send: older still.
  result.current.hydrate([], { revision: 1 })
  assert.deepEqual(cids(result), ['later'])
  result.current.hydrate([fixtureMsg({ cid: 'later', ts: 2 })], { revision: 3 })
  assert.deepEqual(cids(result), ['later'])
})

test('a promotion orders the queue: an older list cannot put promoted rows back', () => {
  const { result } = renderHook(usePendingQueue)
  const rows = [fixtureMsg({ cid: 'a', ts: 1 }), fixtureMsg({ cid: 'b', ts: 2 })]
  result.current.hydrate(rows, { revision: 1 })
  result.current.promoteManyByCid(['a'], { revision: 2 })
  result.current.hydrate(rows, { revision: 1 })
  assert.deepEqual(cids(result), ['b'])
  result.current.promoteAll(undefined, { revision: 3 })
  result.current.hydrate(rows.slice(1), { revision: 2 })
  assert.deepEqual(cids(result), [])
})

test('the held revision starts from the cached queue and resets with the chat', async () => {
  await localFixture()
  const hook = renderHook(scope => usePendingQueue([fixtureMsg({ cid: 'cached' })], {
    ...scope, initialRevision: 5,
  }), localScope)
  await flushLocalRead()
  hook.result.current.hydrate([], { revision: 4 })
  assert.deepEqual(cids(hook.result), ['cached'])
  hook.rerender({ ...localScope, chatId: 'another-chat' })
  hook.result.current.hydrate([fixtureMsg({ cid: 'other' })], { revision: 0 })
  assert.deepEqual(cids(hook.result), ['other'])
  hook.unmount()
})

test('a list without a revision is not applied', () => {
  const { result } = renderHook(usePendingQueue)
  result.current.hydrate([fixtureMsg({ cid: 'unordered' })])
  assert.deepEqual(cids(result), [])
})
