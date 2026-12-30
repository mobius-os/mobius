import test from 'node:test'
import assert from 'node:assert/strict'
import { QueryClient } from '@tanstack/react-query'
import { api } from '../../api/client.js'
import { chatListKey, chatListReads } from '../../hooks/chatListQuery.js'
import {
  canonicalChatStamp,
  chatListCursorPosition,
  chatListPagingAfter,
  EMPTY_CHAT_LIST_SEGMENT,
  fillAbsentRows,
  mergeChatListPage,
  readFirstPages,
} from '../chatListPages.js'

const chat = (id, minute, extra = {}) => ({
  id,
  title: id,
  activity_at: `2026-01-01T12:${String(minute).padStart(2, '0')}:00.000001`,
  updated_at: '2026-01-01T00:00:00',
  pinned_at: null,
  archived_at: null,
  running: false,
  waiting: false,
  owner_input_kind: null,
  pending_question_id: null,
  handoff: { kind: 'none', reason: null },
  has_unseen_failure: false,
  ...extra,
})
const cursorAt = row => `${row.activity_at.replace('T', ' ')}|${row.id}`
const ids = rows => rows.map(row => row.id)

test('server cursors and row stamps compare in one canonical form', () => {
  assert.equal(canonicalChatStamp('2026-01-01 12:03:00'), '2026-01-01T12:03:00.000000')
  assert.equal(canonicalChatStamp('2026-01-01T12:03:00.5Z'), '2026-01-01T12:03:00.500000')
  assert.deepEqual(
    chatListCursorPosition('2026-01-01 12:03:00.000001|abc'),
    { stamp: '2026-01-01T12:03:00.000001', id: 'abc' },
  )
  assert.equal(chatListCursorPosition('garbage'), null)
  assert.equal(chatListCursorPosition('2026-01-01 12:03:00|'), null)
})

test('a refreshed first page keeps older loaded pages and re-sorts moved rows by data', () => {
  const older = chat('older', 1)
  const moved = chat('moved', 2)
  const boundary = chat('boundary', 5)
  const top = chat('top', 6)
  const cached = [top, boundary, moved, older]
  const movedNow = { ...moved, activity_at: '2026-01-01T12:59:00.000000' }

  const { rows, unverified } = mergeChatListPage(cached, {
    segment: 'recents',
    after: null,
    next: chatListCursorPosition(cursorAt(boundary)),
    rows: [movedNow, top, boundary],
    alwaysShown: true,
  })

  assert.deepEqual(ids(rows).sort(), ['boundary', 'moved', 'older', 'top'])
  assert.equal(rows.find(row => row.id === 'moved'), movedNow, 'the answer replaces the row')
  assert.equal(rows.find(row => row.id === 'older'), older, 'an unread older page is untouched')
  assert.deepEqual(unverified, [])
})

test('a row the answer covered but omitted leaves; one beyond it stays', () => {
  const deletedElsewhere = chat('gone', 7)
  const kept = chat('kept', 1)
  const boundary = chat('boundary', 5)

  const { rows, covered } = mergeChatListPage([deletedElsewhere, boundary, kept], {
    segment: 'recents',
    after: null,
    next: chatListCursorPosition(cursorAt(boundary)),
    rows: [boundary],
    alwaysShown: true,
  })

  assert.deepEqual(ids(rows), ['boundary', 'kept'])
  assert.ok(covered.has('gone') && covered.has('boundary') && !covered.has('kept'))
})

test('a continuing page prunes only its own range and never pins', () => {
  const pinned = chat('pinned', 3, { pinned_at: '2026-01-01T00:00:00' })
  const aboveRange = chat('above', 9)
  const inRangeGone = chat('gone', 3)
  const after = chat('after', 8)
  const last = chat('last', 2)

  const { rows } = mergeChatListPage([pinned, aboveRange, after, inRangeGone, last], {
    segment: 'recents',
    after: chatListCursorPosition(cursorAt(after)),
    next: chatListCursorPosition(cursorAt(last)),
    rows: [last],
    alwaysShown: false,
  })

  assert.deepEqual(ids(rows), ['pinned', 'above', 'after', 'last'])
})

test('archived and recents answers each leave the other segment alone', () => {
  const filed = chat('filed', 4, { archived_at: '2026-02-01T00:00:00' })
  const recent = chat('recent', 4)

  const recentsRead = mergeChatListPage([filed, recent], {
    segment: 'recents', after: null, next: null, rows: [], alwaysShown: true,
  })
  assert.deepEqual(ids(recentsRead.rows), ['filed'], 'an emptied Recents keeps Archived')

  const archivedRead = mergeChatListPage([filed, recent], {
    segment: 'archived', after: null, next: null, rows: [], alwaysShown: false,
  })
  assert.deepEqual(ids(archivedRead.rows), ['recent'], 'an emptied Archived keeps Recents')
})

test('a first read names stale always-shown rows outside its page for a scoped read', () => {
  const boundary = chat('boundary', 30)
  const finished = chat('finished', 1, { running: true })
  const unpinnedElsewhere = chat('pin', 2, { pinned_at: '2026-01-01T00:00:00' })
  const quiet = chat('quiet', 3)

  const { rows, unverified } = mergeChatListPage([boundary, finished, unpinnedElsewhere, quiet], {
    segment: 'recents',
    after: null,
    next: chatListCursorPosition(cursorAt(boundary)),
    rows: [boundary],
    alwaysShown: true,
  })

  assert.deepEqual(unverified, ['finished', 'pin'])
  assert.deepEqual(ids(rows), ['boundary', 'finished', 'pin', 'quiet'])
})

test('a shared chat claims every first read, so one missing from it is checked', () => {
  const boundary = chat('boundary', 30)
  const sharedElsewhere = chat('shared', 2, { shared: true })
  const archivedShared = chat('archived-shared', 3, { shared: true, archived_at: '2026-01-01T00:00:00' })

  const { unverified } = mergeChatListPage([boundary, sharedElsewhere, archivedShared], {
    segment: 'recents',
    after: null,
    next: chatListCursorPosition(cursorAt(boundary)),
    rows: [boundary],
    alwaysShown: true,
  })

  assert.deepEqual(unverified, ['shared'])
})

test('paging advances from the deepest loaded page, and a first read never rewinds it', () => {
  let recents = chatListPagingAfter(EMPTY_CHAT_LIST_SEGMENT, { first: true, nextCursor: 'c1' })
  assert.deepEqual(recents, { depth: 1, next: 'c1', exhausted: false, loading: false, error: false })
  recents = chatListPagingAfter({ ...recents, loading: true }, { first: false, nextCursor: 'c2' })
  assert.deepEqual(recents, { depth: 2, next: 'c2', exhausted: false, loading: false, error: false })

  const refreshed = chatListPagingAfter({ ...recents, error: true }, { first: true, nextCursor: 'c1b' })
  assert.equal(refreshed.next, 'c2')
  assert.equal(refreshed.error, false, 'a revalidation lets a failed scroll load retry')

  const fit = chatListPagingAfter(recents, { first: true, nextCursor: null })
  assert.equal(fit.exhausted, true)
  const during = chatListPagingAfter({ ...EMPTY_CHAT_LIST_SEGMENT, depth: 1, loading: true }, {
    first: true, nextCursor: 'c1',
  })
  assert.equal(during.loading, true, 'a first read leaves an in-flight page load alone')
})

const PAST_DEADLINE_MS = 30_001
const callerSignal = () => new AbortController().signal
const settled = () => new Promise(resolve => setImmediate(resolve))
const untilAborted = ({ signal }) => new Promise((resolve, reject) => {
  signal?.addEventListener('abort', () => reject(signal.reason))
})

test('a list read that never answers ends at its deadline and stops holding row refreshes', async (t) => {
  t.mock.timers.enable({ apis: ['setTimeout'] })
  t.mock.method(api.chats, 'list', untilAborted)
  // The list query always passes a signal of its own.
  const read = readFirstPages({ signal: callerSignal() })
  assert.equal(chatListReads.listReadInFlight(), true)
  t.mock.timers.tick(PAST_DEADLINE_MS)
  await assert.rejects(read, { name: 'TimeoutError' })
  assert.equal(chatListReads.listReadInFlight(), false)
})

test("a list read stalled in its body still ends at the deadline and on the caller's abort", async (t) => {
  t.mock.timers.enable({ apis: ['setTimeout'] })
  t.mock.method(globalThis, 'fetch', async (url, { signal }) => new Response(new ReadableStream({
    start(body) {
      body.enqueue(new TextEncoder().encode('[{"id":'))
      signal.addEventListener('abort', () => body.error(signal.reason))
    },
  })))
  // `timeoutMs` covers the wait for headers only, and those have arrived.
  const abandoned = readFirstPages({ signal: callerSignal(), timeoutMs: 5_000 })
  await settled()
  t.mock.timers.tick(PAST_DEADLINE_MS)
  await assert.rejects(abandoned, { name: 'TimeoutError' })

  const caller = new AbortController()
  const replaced = readFirstPages({ signal: caller.signal, timeoutMs: 5_000 })
  await settled()
  caller.abort()
  await assert.rejects(replaced, { name: 'AbortError' })
  assert.equal(chatListReads.listReadInFlight(), false)
})

test('list reads work without AbortSignal.any, which iOS has only from 17.4', async (t) => {
  const { any } = AbortSignal
  t.after(() => { AbortSignal.any = any })
  AbortSignal.any = undefined
  t.mock.method(api.chats, 'list', async () => Response.json([chat('a', 1)]))
  const rows = await readFirstPages({ signal: callerSignal() })
  assert.deepEqual(rows.map(row => row.id), ['a'])
})

test('an absent chat whose read never answers can be asked for again', async (t) => {
  const deadlines = []
  t.mock.method(AbortSignal, 'timeout', () => {
    deadlines.push(new AbortController())
    return deadlines.at(-1).signal
  })
  const reads = t.mock.method(api.chats, 'rows', (ids, options) => untilAborted(options))
  const client = new QueryClient()
  t.after(() => client.clear())
  client.setQueryData(chatListKey, [])

  const abandoned = fillAbsentRows(client, ['absent'])
  await fillAbsentRows(client, ['absent'])
  assert.equal(reads.mock.callCount(), 1, 'one read at a time')
  assert.equal(deadlines.length, 1, 'the read has a deadline')
  deadlines[0].abort()
  await abandoned
  reads.mock.mockImplementation(async () => Response.json([chat('absent', 1)]))
  await fillAbsentRows(client, ['absent'])
  assert.deepEqual(client.getQueryData(chatListKey).map(row => row.id), ['absent'])
})
