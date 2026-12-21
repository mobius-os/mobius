import { useLayoutEffect, useRef } from 'react'

/** Retire either a fetched page or its delayed paint/quiet retry atomically,
 * for history pages in either direction. */
export function cancelOlderPageWork({ pageRef, loadingRef, followupRafRef, retryRef }) {
  const page = pageRef.current
  if (page) {
    page.cancelled = true
    if (page.frame) cancelAnimationFrame(page.frame)
  }
  pageRef.current = null
  if (followupRafRef.current) cancelAnimationFrame(followupRafRef.current)
  followupRafRef.current = 0
  if (retryRef.current.timer) clearTimeout(retryRef.current.timer)
  retryRef.current.timer = 0
  loadingRef.current = false
}

export function olderPageIsCurrent({ page, pageRef, lifecycle, lifecycleRef, chatStale }) {
  return lifecycleRef.current === lifecycle
    && pageRef.current === page
    && !page.cancelled
    && !chatStale
}

/** One history page loads at a time, in either direction. None starts while
 * the latest page replaces a detached window: Jump to latest cancels the
 * pages in flight before it awaits that response, and a page requested in
 * the meantime would land its rows from the abandoned window in the latest
 * one. */
export function historyPageMayStart({ loadingOlder, loadingNewer, loadingLatest }) {
  return !loadingOlder && !loadingNewer && !loadingLatest
}

/** The page to request once a page in the `released` direction lets go of the
 * one-page guard. A reader resting at an edge sends no further scroll events,
 * so a page that edge asked for while the guard was held is due now, whether
 * the released page finished or failed. A finished page continues its own
 * direction first; a failed one leaves its own direction to its quiet retry,
 * which keeps its backoff. `olderDue`/`newerDue` say whether that edge wants a
 * page now. */
export function historyFollowupDirection({ released, failed = false, olderDue, newerDue }) {
  const other = released === 'older' ? 'newer' : 'older'
  const due = { older: !!olderDue, newer: !!newerDue }
  if (!failed && due[released]) return released
  return due[other] ? other : null
}


/**
 * Fence asynchronous history work at the commit boundary that replaces its
 * transcript. Passive activation cleanup is too late: a resolved promise can
 * run after the next chat commits but before React flushes passive effects.
 */
export default function usePaginationLifecycle({
  chatId,
  hidden,
  loadNonce,
  provisionalNewChat,
  searchAnchorKey,
  searchRevealId,
  loadingRef,
  pageRef,
  followupRafRef,
  retryRef,
}) {
  const lifecycleRef = useRef(0)

  useLayoutEffect(() => {
    lifecycleRef.current += 1
    return () => {
      // Layout cleanup runs inside the commit that retires this activation, so
      // an old response cannot enter the new transcript before passive cleanup.
      lifecycleRef.current += 1
      cancelOlderPageWork({ pageRef, loadingRef, followupRafRef, retryRef })
      retryRef.current = { timer: 0, attempts: 0 }
    }
  }, [
    chatId,
    hidden,
    loadNonce,
    provisionalNewChat,
    searchAnchorKey,
    searchRevealId,
    loadingRef,
    pageRef,
    followupRafRef,
    retryRef,
  ])

  return lifecycleRef
}
