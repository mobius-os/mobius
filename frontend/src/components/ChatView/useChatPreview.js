/* Read the contiguous, index-addressed message window an integrated chat
   preview shows. The chat detail cursor is an absolute message index, so
   older reads stay pinned as the tail grows. */
import { useCallback, useEffect, useRef, useState } from 'react'
import { apiFetch } from '../../api/client.js'
import { isTerminalHelperStatus } from './workingHelper.js'

const HEAD_LIMIT = 20
const PAGE_LIMIT = 100
const ACTIVE_REFRESH_MS = 3000
const IDLE_REFRESH_MS = 15000

async function readWindow(chatId, limit, before, signal) {
  const cursor = before == null ? '' : `&before=${before}`
  const response = await apiFetch(`/chats/${encodeURIComponent(chatId)}?limit=${limit}&compact=1${cursor}`, { signal })
  if (!response.ok) throw Object.assign(new Error('Could not load this conversation.'), { status: response.status })
  return response.json()
}

// The next refresh, in ms, after reading `detail`; null once a helper chat has
// settled. A settled helper wakes the reader again through `wake`.
export function previewRefreshDelay(detail) {
  if (detail?.running) return ACTIVE_REFRESH_MS
  return isTerminalHelperStatus(detail?.helper_status) ? null : IDLE_REFRESH_MS
}

const sameMessage = (a, b) => a === b || JSON.stringify(a) === JSON.stringify(b)

export function mergePreviewWindow(current, page, { head = false } = {}) {
  if (!current || (head && page.total < current.total)) {
    return { detail: page, start: page.offset, messages: page.messages || [], total: page.total }
  }
  const start = Math.min(current.start, page.offset)
  const end = Math.max(current.start + current.messages.length, page.offset + (page.messages || []).length)
  const messages = Array(end - start)
  current.messages.forEach((message, index) => { messages[current.start + index - start] = message })
  // Keep a message's object while it is unchanged, so the transcript renders
  // again only what changed.
  for (const [index, message] of (page.messages || []).entries()) {
    const prior = messages[page.offset + index - start]
    messages[page.offset + index - start] = prior && sameMessage(prior, message) ? prior : message
  }
  if (messages.includes(undefined)) throw new Error('Preview window has a gap.')
  return { detail: head ? page : current.detail, start, messages, total: head ? page.total : current.total }
}

// Finish the bridge before publishing a new head: a busy helper may append
// more than HEAD_LIMIT messages between refreshes. Never drop the old tail.
export async function readPreviewHead(chatId, current, signal, read = readWindow) {
  const head = await read(chatId, HEAD_LIMIT, null, signal)
  if (!current || head.total < current.total) return mergePreviewWindow(null, head, { head: true })
  const pages = [head]
  let before = head.offset
  while (before > current.total) {
    const page = await read(chatId, PAGE_LIMIT, before, signal)
    if (page.offset >= before || !(page.messages || []).length) throw new Error('Could not bridge preview history.')
    pages.push(page)
    before = page.offset
  }
  let next = current
  for (const page of pages.reverse()) next = mergePreviewWindow(next, page, { head: page === head })
  return next
}

/* A change of `wake` refreshes at once, which also restarts reading a settled
   helper that has resumed. */
export function useChatPreview(chatId, { read = readWindow, wake = null } = {}) {
  const [snapshot, setSnapshot] = useState(null)
  const [error, setError] = useState(null)
  // The chat is gone (404): final, nothing more to read.
  const [unavailable, setUnavailable] = useState(false)
  const [fetchingEarlier, setFetchingEarlier] = useState(false)
  const [earlierFailed, setEarlierFailed] = useState(false)
  const [retry, setRetry] = useState(0)
  const snapshotRef = useRef(null)
  const earlierControllerRef = useRef(null)
  const commit = useCallback(next => {
    snapshotRef.current = next
    setSnapshot(next)
  }, [])

  useEffect(() => () => earlierControllerRef.current?.abort(), [])

  useEffect(() => {
    if (unavailable) return undefined
    let closed = false
    let timer
    const controller = new AbortController()
    const refresh = async () => {
      let next
      try {
        next = await readPreviewHead(chatId, snapshotRef.current, controller.signal, read)
        if (closed) return
        // An older page may have arrived during this read. Merge the indexed
        // windows rather than replacing the user's loaded history.
        const latest = snapshotRef.current
        if (latest && next.total < latest.total) {
          // A page read from the old transcript must not repopulate a reset window.
          const earlier = earlierControllerRef.current
          earlierControllerRef.current = null
          earlier?.abort()
          setFetchingEarlier(false)
        }
        if (latest && next.total >= latest.total && next.start > latest.start) {
          const older = { offset: latest.start, messages: latest.messages.slice(0, next.start - latest.start) }
          next = mergePreviewWindow(next, older)
        }
        commit(next)
        setError(null)
      } catch (cause) {
        if (closed || cause.name === 'AbortError') return
        if (cause.status === 404) {
          setUnavailable(true)
          return
        }
        // A failed refresh keeps what is on screen and tries again later.
        setError(cause)
      }
      if (closed) return
      const delay = previewRefreshDelay((next || snapshotRef.current)?.detail)
      if (delay != null) timer = setTimeout(refresh, delay)
    }
    refresh()
    return () => {
      closed = true
      clearTimeout(timer)
      controller.abort()
    }
  }, [chatId, retry, commit, read, wake, unavailable])

  const fetchNextPage = useCallback(async () => {
    if (earlierControllerRef.current || !snapshotRef.current?.start) return
    const controller = new AbortController()
    earlierControllerRef.current = controller
    setFetchingEarlier(true)
    setEarlierFailed(false)
    try {
      const page = await read(chatId, PAGE_LIMIT, snapshotRef.current.start, controller.signal)
      if (!controller.signal.aborted && earlierControllerRef.current === controller) {
        commit(mergePreviewWindow(snapshotRef.current, page))
      }
    } catch {
      // The loaded window stays as it is, and the reader may try again.
      if (!controller.signal.aborted && earlierControllerRef.current === controller) setEarlierFailed(true)
    } finally {
      if (earlierControllerRef.current === controller) {
        earlierControllerRef.current = null
        if (!controller.signal.aborted) setFetchingEarlier(false)
      }
    }
  }, [chatId, commit, read])

  return {
    data: snapshot,
    isPending: !snapshot && !error && !unavailable,
    // Only a conversation that never loaded shows the failure.
    isError: !snapshot && !!error && !unavailable,
    isUnavailable: unavailable,
    hasNextPage: !!snapshot?.start,
    isFetchingNextPage: fetchingEarlier,
    isEarlierError: earlierFailed,
    fetchNextPage,
    refetch: () => {
      earlierControllerRef.current?.abort()
      setFetchingEarlier(false)
      setRetry(value => value + 1)
    },
  }
}
