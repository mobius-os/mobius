/**
 * The one owner of the shell's bounded chat list.
 *
 * The `['chats']` query holds a flat array of drawer rows: whatever pages,
 * always-shown chats and individually read rows the shell has loaded. Every
 * row patch and guard elsewhere edits that array as before. This module owns
 * how it grows and refreshes:
 *
 * - the query's read (`fetchChatList`) is the first Recents page plus every
 *   always-shown chat, and the first Archived page once Archived was opened.
 *   Focus and reconnect revalidation therefore never re-read older pages;
 * - `loadMoreChatList` appends the next page of one segment as the owner
 *   scrolls, with its position kept in the unpersisted paging query;
 * - `fillAbsentChatRows` reads by id a chat some surface shows (an open tab,
 *   a recent search destination) that no loaded page carries.
 *
 * The reads and their merge rules live in lib/chatListPages.js, loaded with
 * the first list read rather than with the shell: the persisted rows paint
 * without them, and the shell's first download has a budget. Only the hooks
 * and the read bookkeeping a row refresh consults synchronously stay here.
 *
 * Every list read is numbered as it starts and records which row ids it
 * covered when it lands, so a scoped row refresh can yield only for rows a
 * newer list read actually answered (chatRowRefresh.js).
 */
import { useEffect } from 'react'
import { useQuery, useQueryClient } from '@tanstack/react-query'

// Forward to one lib/chatListPages.js export, loading it on first use.
const fromPages = name => async (...args) => (
  await import('../lib/chatListPages.js')
)[name](...args)

export const chatListKey = ['chats']
// Its own root: ['chats'] is persisted and invalidated by prefix, while a
// cursor is only meaningful beside the rows this session actually loaded.
export const chatListPagingKey = ['chat-list-paging']

/** Written by lib/chatListPages.js as each list read starts and lands. */
export const listReads = { started: 0, inFlight: 0, coveredBy: new Map() }

/** The list-read facts `createChatRowRefresh` takes, under its names. */
export const chatListReads = {
  listReadMark: () => listReads.started,
  listReadInFlight: () => listReads.inFlight > 0,
  /** Whether a list read that started after `mark` landed with this row. */
  listReadCoveredSince: mark => id => (listReads.coveredBy.get(String(id)) ?? 0) > mark,
}

/**
 * The list query's read: refresh the newest rows and every always-shown chat
 * without touching older loaded pages. `client` is the QueryClient whose
 * cached rows the answer merges into (a query function receives it).
 */
export const fetchChatList = fromPages('readFirstPages')

/**
 * Append the next page of `segment` ('recents' or 'archived'). The first
 * Archived page loads here when Archived is first shown; Recents page one
 * always comes from the list query's own read.
 */
export const loadMoreChatList = fromPages('readNextPage')

/**
 * Add the rows of chats a surface shows that no loaded page carries. It only
 * adds absent rows, never replaces one, so it cannot reorder with a list read;
 * an id the server does not list stays absent (absence is not deletion
 * evidence: the workspace probes /chats/{id} for that).
 */
export const fillAbsentChatRows = fromPages('fillAbsentRows')

/**
 * Keep these chats' rows in the list while a surface shows them. `refs` is an
 * iterable of chat ids or `{ kind, id }` refs (tabs, search destinations), of
 * which only chats count. `rows` is the loaded list: each change re-checks,
 * and only absent ids are read.
 */
export function useChatRowsPresent(refs, rows) {
  const client = useQueryClient()
  useEffect(() => {
    void fillAbsentChatRows(client, refs)
  }, [client, refs, rows])
}

/**
 * Each segment's `{ depth, next, exhausted, loading, error }`, written by
 * lib/chatListPages.js; undefined until the first list read lands.
 */
export function useChatListPaging() {
  return useQuery({ queryKey: chatListPagingKey, enabled: false, gcTime: Infinity }).data
}

/**
 * What the drawer's list says about one chat that its own detail does not:
 * `{ shared, title }`, or null when no loaded page carries it (or for no
 * chat). Reads the cached list only; re-renders only when these change.
 */
export function useChatListRowFacts(chatId) {
  return useQuery({
    queryKey: chatListKey,
    enabled: false,
    select: rows => {
      const row = chatId == null ? null : (rows || []).find(each => String(each?.id) === String(chatId))
      return row ? { shared: !!row.shared, title: row.title || '' } : null
    },
  }).data ?? null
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
