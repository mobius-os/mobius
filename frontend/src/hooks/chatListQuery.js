/**
 * The one owner of the shell's bounded chat list.
 *
 * The `['chats']` query holds a flat array of drawer rows: whatever pages,
 * always-shown chats and individually read rows the shell has loaded. Every
 * row patch and guard elsewhere edits that array as before. This module owns
 * how it grows and refreshes (merge rules: lib/chatListPages.js):
 *
 * - the query's read (`fetchChatList`) is the first Recents page plus every
 *   always-shown chat, and the first Archived page once Archived was opened.
 *   Focus and reconnect revalidation therefore never re-read older pages.
 *   A session's first read drops persisted Recents rows past its page that
 *   need no attention, since paging restarts there;
 * - `loadMoreChatList` appends the next page of one segment as the owner
 *   scrolls, with its position kept in the unpersisted paging query;
 * - `fillAbsentChatRows` reads by id a chat some surface shows (an open tab,
 *   a recent search destination) that no loaded page carries.
 *
 * Every list read is numbered as it starts and records which row ids it
 * covered when it lands, so a scoped row refresh can yield only for rows a
 * newer list read actually answered (chatRowRefresh.js).
 */
import { useEffect, useMemo } from 'react'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import { api } from '../api/client.js'
import { withRefreshedChatRows } from '../components/Shell/chatListProjection.js'
import {
  CHAT_LIST_NEXT_CURSOR_HEADER,
  EMPTY_CHAT_LIST_SEGMENT,
  chatListCursorPosition,
  chatListPagingAfter,
  mergeChatListPage,
  withoutRowsPastFirstPage,
} from '../lib/chatListPages.js'

export const chatListKey = ['chats']
// Its own root: ['chats'] is persisted and invalidated by prefix, while a
// cursor is only meaningful beside the rows this session actually loaded.
const chatListPagingKey = ['chat-list-paging']
const EMPTY_PAGING = Object.freeze({
  recents: EMPTY_CHAT_LIST_SEGMENT,
  archived: EMPTY_CHAT_LIST_SEGMENT,
})
// The server's `ids=` bound (`_MAX_CHAT_SUMMARY_IDS`).
const MAX_ROW_IDS_PER_READ = 200

const listReads = { started: 0, inFlight: 0, coveredBy: new Map() }

function beginListRead() {
  listReads.inFlight += 1
  return ++listReads.started
}

function landListRead(read, ids) {
  for (const id of ids) {
    if ((listReads.coveredBy.get(id) ?? 0) < read) listReads.coveredBy.set(id, read)
  }
}

export const chatListReads = {
  mark: () => listReads.started,
  inFlight: () => listReads.inFlight > 0,
  /** Whether a list read that started after `mark` landed with this row. */
  coveredSince: mark => id => (listReads.coveredBy.get(String(id)) ?? 0) > mark,
}

async function listRows(res, label) {
  if (!res.ok) throw new Error(`${label} ${res.status}`)
  const data = await res.json()
  return Array.isArray(data) ? data : []
}

async function fetchChatListPage({ cursor = null, archived = false } = {}, options = {}) {
  const res = await api.chats.list({ ...options, cursor, archived })
  const rows = await listRows(res, 'chats fetch failed:')
  return { rows, nextCursor: res.headers?.get?.(CHAT_LIST_NEXT_CURSOR_HEADER) || null }
}

async function fetchChatRowsById(ids, { signal, timeoutMs } = {}) {
  const rows = []
  for (let at = 0; at < ids.length; at += MAX_ROW_IDS_PER_READ) {
    const res = await api.chats.rows(ids.slice(at, at + MAX_ROW_IDS_PER_READ), {
      signal, timeoutMs, cache: 'no-store',
    })
    rows.push(...await listRows(res, 'chat rows fetch failed:'))
  }
  return rows
}

function readPaging(client) {
  return client?.getQueryData(chatListPagingKey) || EMPTY_PAGING
}

function writePaging(client, segment, update) {
  client?.setQueryData(chatListPagingKey, current => {
    const paging = current || EMPTY_PAGING
    return { ...paging, [segment]: update(paging[segment]) }
  })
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

/**
 * The list query's read: refresh the newest rows and every always-shown chat
 * without touching older loaded pages. `client` is the QueryClient whose
 * cached rows the answer merges into (a query function receives it).
 */
export async function fetchChatList({ client, signal, timeoutMs, cache } = {}) {
  const read = beginListRead()
  try {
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
    if (unverified.length) rows = withRefreshedChatRows(rows, unverified, verified)
    if (readPaging(client).recents.depth === 0) {
      const trimmed = withoutRowsPastFirstPage(rows, recentsPage)
      rows = trimmed.rows
      // A surface still showing a dropped chat may read its row again.
      for (const id of trimmed.dropped) askedAbsentRows.get(client)?.delete(id)
    }
    landListRead(read, covered)
    writePaging(client, 'recents', state => chatListPagingAfter(state, {
      first: true, nextCursor: recents.nextCursor,
    }))
    if (archived) {
      writePaging(client, 'archived', state => chatListPagingAfter(state, {
        first: true, nextCursor: archived.nextCursor,
      }))
    }
    return rows
  } finally {
    listReads.inFlight -= 1
  }
}

/**
 * Append the next page of `segment` ('recents' or 'archived'). The first
 * Archived page loads here when Archived is first shown; Recents page one
 * always comes from the list query's own read.
 */
export async function loadMoreChatList(client, segment, { reconcile = rows => rows } = {}) {
  const state = readPaging(client)[segment]
  if (!state || state.loading || state.exhausted) return
  if (!Array.isArray(client.getQueryData(chatListKey))) return
  if (segment === 'recents' && state.depth === 0) return
  const cursor = state.depth > 0 ? state.next : null
  writePaging(client, segment, current => ({ ...current, loading: true, error: false }))
  const read = beginListRead()
  try {
    const page = await fetchChatListPage({ cursor, archived: segment === 'archived' })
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
    landListRead(read, covered)
    writePaging(client, segment, current => chatListPagingAfter(current, {
      first: false, nextCursor: page.nextCursor,
    }))
  } catch {
    writePaging(client, segment, current => ({ ...current, loading: false, error: true }))
  } finally {
    listReads.inFlight -= 1
  }
}

// Ids already asked for by fillAbsentChatRows, per QueryClient. A chat the
// list never carries (a hidden app panel open in a tab) is asked for once.
const askedAbsentRows = new WeakMap()

/**
 * Add the rows of chats a surface shows that no loaded page carries. It only
 * adds absent rows, never replaces one, so it cannot reorder with a list read;
 * an id the server does not list stays absent (absence is not deletion
 * evidence: the workspace probes /chats/{id} for that).
 */
export async function fillAbsentChatRows(client, ids) {
  const cached = client.getQueryData(chatListKey)
  if (!Array.isArray(cached)) return
  let asked = askedAbsentRows.get(client)
  if (!asked) askedAbsentRows.set(client, asked = new Set())
  const present = new Set(cached.map(row => String(row?.id)))
  const wanted = [...new Set(ids.map(String))]
    .filter(id => id && !present.has(id) && !asked.has(id))
    .slice(0, MAX_ROW_IDS_PER_READ)
  if (wanted.length === 0) return
  for (const id of wanted) asked.add(id)
  try {
    const fresh = await fetchChatRowsById(wanted)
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

/** Keep these chats' rows in the list while a surface shows them. */
export function useChatRowsPresent(ids, rows) {
  const client = useQueryClient()
  const absent = useMemo(() => {
    const present = new Set((rows || []).map(row => String(row?.id)))
    return [...new Set((ids || []).filter(id => id != null).map(String))]
      .filter(id => !present.has(id))
      .sort()
      .join('\n')
  }, [ids, rows])
  useEffect(() => {
    if (absent) void fillAbsentChatRows(client, absent.split('\n'))
  }, [absent, client])
}

/** Each segment's `{ depth, next, exhausted, loading, error }`. */
export function useChatListPaging() {
  const { data } = useQuery({
    queryKey: chatListPagingKey,
    queryFn: () => EMPTY_PAGING,
    enabled: false,
    staleTime: Infinity,
    gcTime: Infinity,
  })
  return data || EMPTY_PAGING
}

export function useChatListQuery({ reconcile } = {}) {
  return useQuery({
    queryKey: chatListKey,
    queryFn: async (context) => {
      const rows = await fetchChatList(context)
      return reconcile ? reconcile(rows) : rows
    },
    // The system stream accelerates drawer updates, but its process-local
    // events are intentionally not replayed after a restart and browsers may
    // suspend it without a clean disconnect. The list is the durable owner of
    // running and owner-input state, so every real return/reconnect revalidates
    // it even when the persisted query snapshot is still inside staleTime. The
    // read is bounded: the first page and the always-shown chats.
    refetchOnWindowFocus: 'always',
    refetchOnReconnect: 'always',
  })
}
