/* Exact-chat activity shares one read-only timeline and never resumes agent work. */
import { useEffect, useLayoutEffect, useMemo, useRef } from 'react'
import { useInfiniteQuery } from '@tanstack/react-query'
import { api, jsonOrThrow } from '../../api/client.js'
import { projectChatActivity } from './chatActivity.js'
import {
  CHAT_ACTIVITY_STALE_TIME,
  chatActivityQueryKey,
  retryChatActivity,
} from './chatActivityQueries.js'
import { activityEventsFromPages, peerTime, keepUnchangedTimeline } from './peerTimeline.js'
import { combineRecoveryHistory } from './chatRuntimeState.js'

export function usePeerTimeline(chatId, messages, enabled, activeTools, liveReplyId) {
  // Only a sent message's receipt in the live reply can claim a note. The live
  // reply changes with every written word; its receipts almost never do, and
  // the projection below reads the whole loaded window.
  const receiptsRef = useRef([])
  const receipts = (activeTools || []).filter(item => item.peer_message?.status === 'sent')
  if (receipts.length !== receiptsRef.current.length
      || receipts.some((item, index) => item !== receiptsRef.current[index])) receiptsRef.current = receipts
  const activeReceipts = receiptsRef.current
  const query = useInfiniteQuery({
    queryKey: chatActivityQueryKey(chatId),
    initialPageParam: null,
    queryFn: async ({ pageParam, signal }) => jsonOrThrow(await api.chats.activity(chatId, { before: pageParam, signal }), 'Chat activity failed:'),
    getNextPageParam: page => page.next_before || undefined,
    enabled, staleTime: CHAT_ACTIVITY_STALE_TIME, retry: retryChatActivity,
  })
  const pages = query.data?.pages
  const events = useMemo(() => activityEventsFromPages(pages), [pages])
  const oldestLoaded = events.length ? Math.min(...events.map(event => peerTime(event.created_at))) : Infinity
  const windowStart = messages[0]?.ts ?? Infinity
  const { hasNextPage, isFetching, isError, fetchNextPage } = query
  useEffect(() => {
    // Include ties at the window boundary: a page may split one timestamp.
    if (enabled && hasNextPage && !isFetching && !isError && oldestLoaded >= windowStart) void fetchNextPage()
  }, [enabled, hasNextPage, isFetching, isError, oldestLoaded, windowStart, fetchNextPage])
  const committedRef = useRef(null)
  const timeline = useMemo(
    () => {
      const recovery = combineRecoveryHistory(
        { ...projectChatActivity(messages, events, chatId, activeReceipts, liveReplyId), messages },
      )
      return keepUnchangedTimeline(committedRef.current, {
        ...recovery,
        // Source identity for the scroll handover; streaming projection alone
        // must not schedule pre-paint geometry reads on every token.
        activityEvents: events,
      })
    },
    [messages, events, chatId, activeReceipts, liveReplyId],
  )
  useLayoutEffect(() => { committedRef.current = timeline }, [timeline])
  return timeline
}
