import test from 'node:test'
import assert from 'node:assert/strict'
import {
  canonicalChatStamp,
  chatListCursorPosition,
  chatListPagingAfter,
  EMPTY_CHAT_LIST_SEGMENT,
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

test('a list read that never settles ends at its deadline and stops holding row refreshes', async (t) => {
  const { api } = await import('../../api/client.js')
  const { chatListReads } = await import('../../hooks/chatListQuery.js')
  const deadline = new AbortController()
  t.mock.method(AbortSignal, 'timeout', () => deadline.signal)
  t.mock.method(api.chats, 'list', ({ signal }) => new Promise((resolve, reject) => {
    signal.addEventListener('abort', () => reject(signal.reason))
  }))
  const read = readFirstPages({})
  assert.equal(chatListReads.listReadInFlight(), true)
  deadline.abort(new Error('deadline'))
  await assert.rejects(read, /deadline/)
  assert.equal(chatListReads.listReadInFlight(), false)
})
