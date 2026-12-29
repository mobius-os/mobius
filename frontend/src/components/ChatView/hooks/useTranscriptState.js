import { useCallback, useRef, useState } from 'react'
import { keepUnchangedMessages } from '../chatMessageList.js'
import { hasUnloadedNewerMessages } from '../../../lib/chatDetailCache.js'

/**
 * Owns the mounted transcript and its query-cache projection.
 *
 * The window is either attached (it reaches the conversation's latest message)
 * or detached (`hasUnloadedNewer`: a bounded reopen at a saved reading spot,
 * with newer rows still on the server). `hasUnloadedNewerRef` is its
 * synchronous mirror for callbacks that must not splice live/tail updates
 * into a detached window; every transition goes through `setHasUnloadedNewer`
 * or a `commitMessages(..., { total })` so the two can never disagree.
 *
 * The ref mirror is advanced synchronously before React state so consecutive
 * mutations in one batch compose against the same authority. Cache publication
 * happens exactly once per mutation and never from inside a React state updater.
 * `applyMessagesToView` deliberately skips publication for an already-published
 * authoritative activation snapshot. A message that did not change keeps its
 * object across every mutation (keepUnchangedMessages), so a refresh redraws
 * only the replies it changed.
 */
export default function useTranscriptState({ cacheKey, cached, queryClient }) {
  const [messages, setMessages] = useState(() => cached?.messages ?? [])
  const [offset, setOffset] = useState(() => cached?.offset ?? 0)
  const [hasUnloadedNewer, setHasUnloadedNewerState] = useState(
    () => hasUnloadedNewerMessages(cached),
  )
  const messagesRef = useRef(messages)
  const offsetRef = useRef(offset)
  const hasUnloadedNewerRef = useRef(hasUnloadedNewer)
  const setHasUnloadedNewer = useCallback((detached) => {
    hasUnloadedNewerRef.current = !!detached
    setHasUnloadedNewerState(!!detached)
  }, [])

  // The mutation methods below advance these owners before scheduling React
  // state. Do not copy rendered state back into them here: an interruptible
  // cold-history render may be preceded by an urgent stream/runtime render of
  // the older UI. That render must not roll the already-accepted transcript
  // snapshot backward while the transition is still pending.

  const applyMessagesToView = useCallback((incoming, nextOffset, force = false) => {
    const prev = messagesRef.current
    const next = keepUnchangedMessages(prev, incoming)
    messagesRef.current = next
    if (nextOffset !== undefined) offsetRef.current = nextOffset
    if (!force && next === prev) {
      if (nextOffset !== undefined) {
        setOffset(current => current === nextOffset ? current : nextOffset)
      }
      return
    }
    setMessages(next)
    if (nextOffset !== undefined) {
      setOffset(current => current === nextOffset ? current : nextOffset)
    }
  }, [])

  const commitMessages = useCallback((updater, nextOffset, opts) => {
    const force = opts?.force === true
    const prev = messagesRef.current
    const next = keepUnchangedMessages(prev, typeof updater === 'function' ? updater(prev) : updater)
    const committedOffset = nextOffset !== undefined ? nextOffset : offsetRef.current
    queryClient.setQueryData(cacheKey, existing => ({
      ...(existing || {}),
      // Local and streamed composites are newer than the last complete detail
      // read, so they cannot retain that response's authoritative version proof.
      updated_at: null,
      messages: next,
      offset: nextOffset !== undefined ? nextOffset : (existing?.offset ?? 0),
    }))
    applyMessagesToView(next, nextOffset, force)
    if (opts && Object.prototype.hasOwnProperty.call(opts, 'total')) {
      setHasUnloadedNewer(hasUnloadedNewerMessages({
        messages: next, offset: committedOffset, total: opts.total,
      }))
    }
  }, [applyMessagesToView, cacheKey, queryClient, setHasUnloadedNewer])

  return {
    messages,
    messagesRef,
    offset,
    offsetRef,
    hasUnloadedNewer,
    hasUnloadedNewerRef,
    setHasUnloadedNewer,
    applyMessagesToView,
    commitMessages,
  }
}
