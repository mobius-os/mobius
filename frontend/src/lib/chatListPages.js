/**
 * Merge one bounded chat-list answer into the shell's cached drawer rows.
 *
 * `GET /api/chats` answers a page at a time (backend `list_chats`): the first
 * read is the newest Recents page plus every chat the drawer shows wherever it
 * sits (pins, and anything running, waiting on its owner, handing off or
 * failed); `cursor=` continues Recents and `archived=true` pages Archived by
 * archive time. `X-Chat-List-Next-Cursor` names the last row of the page as
 * `<stored sort stamp>|<chat id>` and is absent once nothing follows.
 *
 * The cache stays one flat row array, so every row patch and guard elsewhere
 * keeps working on a partial list. A merge never drops a row it cannot see:
 * a cached row leaves only when the answer covered its position in its own
 * segment and did not return it (deleted, hidden, or moved to the other
 * segment). Older loaded pages stay as they are. A cached row that claims to
 * be always-shown but that a first read omitted is stale in some way only a
 * scoped `ids=` read can settle, so the merge names those rows to verify.
 *
 * The reads that feed those merges live here too, so the shell's first
 * download carries none of it: hooks/chatListQuery.js, which owns the list
 * query, loads this module with the first list read and keeps the paging
 * state and read bookkeeping this module writes.
 */
import { api } from '../api/client.js'
import {
  chatListKey,
  chatListPagingKey,
  listReads,
} from '../hooks/chatListQuery.js'

const CHAT_LIST_NEXT_CURSOR_HEADER = 'X-Chat-List-Next-Cursor'
// How long a failed page load holds the next attempt.
const PAGE_RETRY_MS = 10_000
// The server's `ids=` bound (`_MAX_CHAT_SUMMARY_IDS`).
const MAX_ROW_IDS_PER_READ = 200
// Row refreshes wait for a list read in flight, so one that never settles (a
// request that died while the phone slept) must not hold them forever.
const LIST_READ_TIMEOUT_MS = 30_000

/** A segment's paging before any page of it loaded. */
export const EMPTY_CHAT_LIST_SEGMENT = Object.freeze({
  depth: 0, next: null, exhausted: false, loading: false, error: false,
})
export const EMPTY_CHAT_LIST_PAGING = Object.freeze({
  recents: EMPTY_CHAT_LIST_SEGMENT,
  archived: EMPTY_CHAT_LIST_SEGMENT,
})

// Server stamps are naive UTC; client stamps are ISO with `Z`. Compare both as
// `YYYY-MM-DDTHH:MM:SS.ffffff` so a page boundary matches its rows exactly.
export function canonicalChatStamp(value) {
  if (typeof value !== 'string') return ''
  const match = /^(\d{4}-\d{2}-\d{2})[T ](\d{2}:\d{2}:\d{2})(?:\.(\d{1,6}))?/.exec(value)
  return match ? `${match[1]}T${match[2]}.${(match[3] || '').padEnd(6, '0')}` : ''
}

/** The list position a cursor names, or null when it names none. */
export function chatListCursorPosition(cursor) {
  if (typeof cursor !== 'string') return null
  const at = cursor.indexOf('|')
  const stamp = at > 0 ? canonicalChatStamp(cursor.slice(0, at)) : ''
  return stamp && at < cursor.length - 1 ? { stamp, id: cursor.slice(at + 1) } : null
}

function rowSegment(row) {
  if (row?.archived_at) return 'archived'
  return row?.pinned_at ? 'pinned' : 'recents'
}

function rowPosition(row, segment) {
  return {
    stamp: canonicalChatStamp(
      segment === 'archived' ? row.archived_at : (row.activity_at || row.updated_at),
    ),
    id: String(row.id),
  }
}

// Ascending (stamp, id), the reverse of the drawer order the server pages in.
function comparePositions(a, b) {
  if (a.stamp !== b.stamp) return a.stamp < b.stamp ? -1 : 1
  if (a.id === b.id) return 0
  return a.id < b.id ? -1 : 1
}

// A page covers the positions after its request cursor down to its own last row.
function pageCovers(page, position) {
  if (page.after && comparePositions(position, page.after) >= 0) return false
  return !page.next || comparePositions(position, page.next) >= 0
}

function answerWouldListRow(page, row) {
  const segment = rowSegment(row)
  if (page.segment === 'archived') {
    return segment === 'archived' && pageCovers(page, rowPosition(row, 'archived'))
  }
  if (segment === 'archived') return false
  // Only a first read returns every pin; continuing pages are unpinned rows.
  if (segment === 'pinned' && !page.alwaysShown) return false
  return pageCovers(page, rowPosition(row, 'recents'))
}

/** Whether a row's own state says every first read must return it. */
export function chatRowClaimsAlwaysShown(row) {
  return Boolean(
    (row?.pinned_at && !row.archived_at)
    || row?.running
    || row?.waiting
    || row?.owner_input_kind != null
    || row?.pending_question_id != null
    || (row?.handoff && row.handoff.kind !== 'none')
    || row?.has_unseen_failure,
  )
}

/**
 * Merge one answer. `page` is `{ segment, after, next, rows, alwaysShown }`:
 * `after` and `next` are cursor positions (null at either end of the list) and
 * `alwaysShown` marks a first Recents read.
 *
 * Returns the merged `rows`, the ids the answer `covered` (returned or
 * dropped), and the `unverified` ids a scoped read should settle.
 */
export function mergeChatListPage(cached, page) {
  const fresh = new Map()
  for (const row of Array.isArray(page.rows) ? page.rows : []) {
    if (row?.id != null) fresh.set(String(row.id), row)
  }
  const covered = new Set(fresh.keys())
  const unverified = []
  const rows = []
  for (const row of Array.isArray(cached) ? cached : []) {
    const id = String(row?.id)
    if (fresh.has(id)) {
      rows.push(fresh.get(id))
      fresh.delete(id)
    } else if (answerWouldListRow(page, row)) {
      covered.add(id)
    } else {
      if (page.alwaysShown && chatRowClaimsAlwaysShown(row)) unverified.push(id)
      rows.push(row)
    }
  }
  rows.push(...fresh.values())
  return { rows, covered, unverified }
}

/**
 * A session's first Recents read: keep no Recents row past the page that
 * neither came back nor claims to be always shown. Paging restarts at that
 * page, so older rows a persisted cache carries from an earlier session would
 * otherwise stay unrefreshed until the owner scrolled past them all. Returns
 * the kept rows and the dropped ids.
 */
export function withoutRowsPastFirstPage(rows, page) {
  const kept = []
  const dropped = []
  const returned = new Set((page.rows || []).map(row => String(row?.id)))
  for (const row of rows) {
    const past = page.next && rowSegment(row) === 'recents'
      && comparePositions(rowPosition(row, 'recents'), page.next) < 0
    if (past && !returned.has(String(row?.id)) && !chatRowClaimsAlwaysShown(row)) {
      dropped.push(String(row?.id))
    } else kept.push(row)
  }
  return { rows: kept, dropped }
}

/**
 * Where a segment's paging stands after a read lands. A first read sets the
 * continuation cursor only while it is the deepest page loaded; once the owner
 * has scrolled further, the deeper cursor stays so no page is skipped or read
 * twice. A first read with nothing after it means the whole segment fit. A
 * first read leaves an in-flight page load's flag alone; it does clear a
 * failed load, so the next scroll retries.
 */
export function chatListPagingAfter(state, { first, nextCursor }) {
  const exhausted = !nextCursor
  if (first && state.depth > 1 && !exhausted) return { ...state, error: false }
  return {
    depth: first ? Math.max(state.depth, 1) : state.depth + 1,
    next: nextCursor || null,
    exhausted,
    loading: first ? state.loading : false,
    error: false,
  }
}

function readPaging(client) {
  return client?.getQueryData(chatListPagingKey) || EMPTY_CHAT_LIST_PAGING
}

function writePaging(client, segment, update) {
  client?.setQueryData(chatListPagingKey, current => {
    const paging = current || EMPTY_CHAT_LIST_PAGING
    return { ...paging, [segment]: update(paging[segment]) }
  })
}

// Number a list read as it starts; `landed(ids)` records the rows it answered,
// and `signal` ends it when the caller's does or at the deadline. Not
// AbortSignal.any: iOS has it only from 17.4, and every list read comes here.
async function asListRead(run, callerSignal) {
  const controller = new AbortController()
  const relayCallerAbort = () => controller.abort(callerSignal.reason)
  if (callerSignal?.aborted) relayCallerAbort()
  callerSignal?.addEventListener('abort', relayCallerAbort)
  const deadline = setTimeout(() => {
    controller.abort(new DOMException('Chat list read timed out', 'TimeoutError'))
  }, LIST_READ_TIMEOUT_MS)
  const read = ++listReads.started
  listReads.inFlight += 1
  try {
    return await run(ids => {
      for (const id of ids) {
        if ((listReads.coveredBy.get(id) ?? 0) < read) listReads.coveredBy.set(id, read)
      }
    }, controller.signal)
  } finally {
    listReads.inFlight -= 1
    clearTimeout(deadline)
    callerSignal?.removeEventListener('abort', relayCallerAbort)
  }
}

// `signal` belongs to this read. With `timeoutMs`, apiFetch stops relaying an
// abort once the headers are in, so a body that stalls has to be left here.
async function listRows(res, label, signal) {
  if (!res.ok) throw new Error(`${label} ${res.status}`)
  signal.throwIfAborted()
  const aborted = new Promise((resolve, reject) => {
    signal.addEventListener('abort', () => reject(signal.reason), { once: true })
  })
  const data = await Promise.race([aborted, res.json()])
  return Array.isArray(data) ? data : []
}

async function fetchChatListPage({ cursor = null, archived = false }, options) {
  const query = new URLSearchParams()
  if (cursor) query.set('cursor', cursor)
  if (archived) query.set('archived', 'true')
  const res = await api.chats.list(options, query.toString())
  const rows = await listRows(res, 'chats fetch failed:', options.signal)
  return { rows, nextCursor: res.headers?.get?.(CHAT_LIST_NEXT_CURSOR_HEADER) || null }
}

async function fetchChatRowsById(ids, { signal, timeoutMs }) {
  const rows = []
  for (let at = 0; at < ids.length; at += MAX_ROW_IDS_PER_READ) {
    const res = await api.chats.rows(ids.slice(at, at + MAX_ROW_IDS_PER_READ), {
      signal, timeoutMs, cache: 'no-store',
    })
    rows.push(...await listRows(res, 'chat rows fetch failed:', signal))
  }
  return rows
}

function firstPage(segment, { rows, nextCursor }) {
  return {
    segment,
    after: null,
    next: chatListCursorPosition(nextCursor),
    rows,
    alwaysShown: segment === 'recents',
  }
}

/** `fetchChatList`: the first pages, merged into `client`'s cached rows. */
export function readFirstPages(context) {
  return asListRead(
    (landed, signal) => readFirstPagesOnce({ ...context, signal }, landed), context?.signal,
  )
}

async function readFirstPagesOnce({ client, signal, timeoutMs, cache } = {}, landed) {
  const options = { signal, timeoutMs, cache }
  const [recents, archived] = await Promise.all([
    fetchChatListPage({}, options),
    readPaging(client).archived.depth > 0
      ? fetchChatListPage({ archived: true }, options)
      : null,
  ])
  signal?.throwIfAborted()
  const recentsPage = firstPage('recents', recents)
  const { unverified } = mergeChatListPage(client?.getQueryData(chatListKey), recentsPage)
  const verified = unverified.length
    ? await fetchChatRowsById(unverified, { signal, timeoutMs })
    : []
  // A replaced read may finish decoding after its abort; its rows never
  // reach the cache, so it must not count as landed.
  signal?.throwIfAborted()

  // Merge against the cache as it is now, after the last await.
  const merged = mergeChatListPage(client?.getQueryData(chatListKey), recentsPage)
  const covered = new Set([...merged.covered, ...unverified])
  let rows = merged.rows
  if (archived) {
    const filed = mergeChatListPage(rows, firstPage('archived', archived))
    rows = filed.rows
    for (const id of filed.covered) covered.add(id)
  }
  if (unverified.length) {
    // Each verified row replaces its cached copy; one not returned leaves.
    const fresh = new Map(verified.map(row => [String(row?.id), row]))
    const checked = new Set(unverified)
    rows = rows.flatMap(row => {
      const id = String(row?.id)
      if (!checked.has(id)) return [row]
      return fresh.has(id) ? [fresh.get(id)] : []
    })
  }
  if (readPaging(client).recents.depth === 0) {
    const trimmed = withoutRowsPastFirstPage(rows, recentsPage)
    rows = trimmed.rows
    // A surface still showing a dropped chat may read its row again.
    for (const id of trimmed.dropped) askedAbsentRows.get(client)?.delete(id)
  }
  landed(covered)
  writePaging(client, 'recents', state => chatListPagingAfter(state, {
    first: true, nextCursor: recents.nextCursor,
  }))
  if (archived) {
    writePaging(client, 'archived', state => chatListPagingAfter(state, {
      first: true, nextCursor: archived.nextCursor,
    }))
  }
  return rows
}

/**
 * `loadMoreChatList`: append the page of `segment` after the loaded ones. The
 * check and the loading mark run together, so overlapping calls load once.
 * A failed load marks the segment failed, which holds further loads until a
 * list revalidation or a pause has passed; the drawer then asks again.
 */
export async function readNextPage(client, segment, { reconcile = rows => rows } = {}) {
  const state = readPaging(client)[segment]
  if (!state || state.loading || state.exhausted || state.error) return
  if (!Array.isArray(client.getQueryData(chatListKey))) return
  if (segment === 'recents' && state.depth === 0) return
  writePaging(client, segment, current => ({ ...current, loading: true, error: false }))
  try {
    await asListRead((landed, signal) => (
      readNextPageOnce(client, segment, state, reconcile, landed, signal)
    ))
  } catch {
    writePaging(client, segment, current => ({ ...current, loading: false, error: true }))
    setTimeout(() => writePaging(client, segment, current => (
      current.error ? { ...current, error: false } : current
    )), PAGE_RETRY_MS)
  }
}

async function readNextPageOnce(client, segment, state, reconcile, landed, signal) {
  const cursor = state.depth > 0 ? state.next : null
  const page = await fetchChatListPage({ cursor, archived: segment === 'archived' }, { signal })
  let covered = new Set()
  client.setQueryData(chatListKey, current => {
    const merged = mergeChatListPage(current, {
      segment,
      after: chatListCursorPosition(cursor),
      next: chatListCursorPosition(page.nextCursor),
      rows: page.rows,
      alwaysShown: false,
    })
    covered = merged.covered
    return reconcile(merged.rows)
  })
  landed(covered)
  writePaging(client, segment, current => chatListPagingAfter(current, {
    first: false, nextCursor: page.nextCursor,
  }))
}

// Ids already asked for by fillAbsentRows, per QueryClient. A chat the list
// never carries (a hidden app panel open in a tab) is asked for once.
const askedAbsentRows = new WeakMap()

/** `fillAbsentChatRows`: add absent rows, never replacing one. */
export async function fillAbsentRows(client, refs) {
  const ids = [...(refs || [])]
    .map(ref => (typeof ref === 'object' ? ref?.kind === 'chat' && ref.id : ref))
  const cached = client.getQueryData(chatListKey)
  if (!Array.isArray(cached)) return
  let asked = askedAbsentRows.get(client)
  if (!asked) askedAbsentRows.set(client, asked = new Set())
  const present = new Set(cached.map(row => String(row?.id)))
  const wanted = [...new Set(ids.filter(id => id != null && id !== false).map(String))]
    .filter(id => id && !present.has(id) && !asked.has(id))
    .slice(0, MAX_ROW_IDS_PER_READ)
  if (wanted.length === 0) return
  for (const id of wanted) asked.add(id)
  try {
    // A read that never settles would leave these ids asked for good.
    const fresh = await fetchChatRowsById(wanted, {
      signal: AbortSignal.timeout(LIST_READ_TIMEOUT_MS),
    })
    client.setQueryData(chatListKey, current => {
      if (!Array.isArray(current)) return current
      const have = new Set(current.map(row => String(row?.id)))
      const added = fresh.filter(row => !have.has(String(row?.id)))
      return added.length ? [...current, ...added] : current
    })
  } catch {
    for (const id of wanted) asked.delete(id)
  }
}
