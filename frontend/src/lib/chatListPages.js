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
 */

export const CHAT_LIST_NEXT_CURSOR_HEADER = 'X-Chat-List-Next-Cursor'
export const CHAT_LIST_SEGMENTS = Object.freeze(['recents', 'archived'])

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

export const EMPTY_CHAT_LIST_SEGMENT = Object.freeze({
  depth: 0, next: null, exhausted: false, loading: false, error: false,
})
