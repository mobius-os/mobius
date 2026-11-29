/* Read the contiguous, index-addressed message window an integrated chat
   preview shows. The chat detail cursor is an absolute message index, so
   older reads stay pinned as the tail grows. */
import { useCallback, useEffect, useRef, useState } from 'react'
import { apiFetch } from '../../api/client.js'
import { subscribeChatRun } from '../../lib/chatRunEvents.js'

const HEAD_LIMIT = 20
const PAGE_LIMIT = 100
const RUNNING_REFRESH_MS = 3000

async function readWindow(chatId, limit, before, signal) {
  const cursor = before == null ? '' : `&before=${before}`
  const response = await apiFetch(`/chats/${encodeURIComponent(chatId)}?limit=${limit}&compact=1${cursor}`, { signal })
  if (!response.ok) throw Object.assign(new Error('Could not load this conversation.'), { status: response.status })
  return response.json()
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

// The newest page, then older pages back to `current`'s tail: a busy helper
// may append more than HEAD_LIMIT messages between refreshes. A shorter
// conversation needs no bridge, since its window starts over.
export async function readPreviewHead(chatId, current, signal) {
  const head = await readWindow(chatId, HEAD_LIMIT, null, signal)
  const pages = [head]
  if (!current || head.total < current.total) return pages
  let before = head.offset
  while (before > current.total) {
    const page = await readWindow(chatId, PAGE_LIMIT, before, signal)
    if (page.offset >= before || !(page.messages || []).length) throw new Error('Could not bridge preview history.')
    pages.push(page)
    before = page.offset
  }
  return pages
}

// Fold a head read into the window shown now, oldest page first, so the old
// tail is never dropped and an older page loaded meanwhile is kept.
export const foldPreviewHead = (current, pages) => pages.reduceRight(
  (window, page) => mergePreviewWindow(window, page, { head: page === pages[0] }), current)

/* The tail refreshes while the chat runs. A run starting or finishing, or the
   system stream reopening, refreshes it at once, so a helper that resumes is
   followed again with no row having to report it. */
export function useChatPreview(chatId) {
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
    // A run event during a read reads again after it: that read may predate it.
    let reading = false
    let again = false
    const controller = new AbortController()
    const refresh = async () => {
      clearTimeout(timer)
      if (reading) { again = true; return }
      reading = true
      try {
        const pages = await readPreviewHead(chatId, snapshotRef.current, controller.signal)
        if (closed) return
        const latest = snapshotRef.current
        if (latest && pages[0].total < latest.total) {
          // A page read from the old transcript must not repopulate a reset window.
          const earlier = earlierControllerRef.current
          earlierControllerRef.current = null
          earlier?.abort()
          setFetchingEarlier(false)
        }
        commit(foldPreviewHead(latest, pages))
        setError(null)
      } catch (cause) {
        if (closed || cause.name === 'AbortError') return
        if (cause.status === 404) {
          setUnavailable(true)
          return
        }
        // A failed refresh keeps what is on screen; the next one tries again.
        setError(cause)
      } finally {
        reading = false
      }
      if (closed) return
      if (again) {
        again = false
        refresh()
      } else if (snapshotRef.current?.detail?.running) timer = setTimeout(refresh, RUNNING_REFRESH_MS)
    }
    refresh()
    const unsubscribe = subscribeChatRun(chatId, refresh)
    return () => {
      closed = true
      unsubscribe()
      clearTimeout(timer)
      controller.abort()
    }
  }, [chatId, retry, commit, unavailable])

  const fetchNextPage = useCallback(async () => {
    if (earlierControllerRef.current || !snapshotRef.current?.start) return
    const controller = new AbortController()
    earlierControllerRef.current = controller
    setFetchingEarlier(true)
    setEarlierFailed(false)
    try {
      const page = await readWindow(chatId, PAGE_LIMIT, snapshotRef.current.start, controller.signal)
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
  }, [chatId, commit])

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
