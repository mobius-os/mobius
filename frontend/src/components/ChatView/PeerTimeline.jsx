/* Exact-chat activity shares one read-only timeline and never resumes agent work. */
import { memo, useEffect, useLayoutEffect, useMemo, useRef } from 'react'
import { useInfiniteQuery } from '@tanstack/react-query'
import { api, jsonOrThrow } from '../../api/client.js'
import HelperResultCard, { HelperResultGroupCard } from './HelperResultCard.jsx'
import PeerMessageCard from './PeerMessageCard.jsx'
import ActivityStretch from './ActivityStretch.jsx'
import { projectChatActivity } from './chatActivity.js'
import {
  CHAT_ACTIVITY_STALE_TIME,
  chatActivityQueryKey,
  retryChatActivity,
} from './chatActivityQueries.js'
import { groupTimelineRows } from './timelineRowGrouping.js'
import { activityEventsFromPages, peerRecordTool, peerTime, foldPeerActivity, keepUnchangedTimeline } from './peerTimeline.js'
import { combineRecoveryHistory } from './chatRuntimeState.js'

export function usePeerTimeline(chatId, messages, enabled, activeTools) {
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
        { ...projectChatActivity(messages, events, chatId, activeReceipts), messages },
        projected => foldPeerActivity(projected.messages, projected, chatId),
      )
      return keepUnchangedTimeline(committedRef.current, {
        ...recovery,
        // Source identity for the scroll handover; streaming projection alone
        // must not schedule pre-paint geometry reads on every token.
        activityEvents: events,
      })
    },
    [messages, events, chatId, activeReceipts],
  )
  useLayoutEffect(() => { committedRef.current = timeline }, [timeline])
  return timeline
}

/** `folded` draws them inside a finished reply's block of work, where they are
 *  part of its row rather than rows of the conversation. */
export const PeerTimelineRows = memo(function PeerTimelineRows({ notes, chatId, onInternalNav, folded = false }) {
  return groupTimelineRows(notes).map(group => {
    const groupedHelpers = group.length > 1 && group.every(note => note.type === 'helper_result')
    const groupedPeers = group.length > 1 && group.every(note => note.type === 'peer_message')
    const key = groupedHelpers
      ? `helper-results:${group.map(note => note.activityId || note.id).join(',')}`
      : groupedPeers
      ? `peer-messages:${group.map(note => note.id).join(',')}`
      : group[0].activityId || `peer-${group[0].id}`
    const note = group[0]
    const row = folded ? { className: 'chat__reply-fold-row' } : {
      className: 'chat__msg chat__msg--assistant chat__msg--peer',
      'data-peer-id': note.type === 'peer_message' ? note.id : undefined,
      'data-activity-id': groupedHelpers ? undefined : note.activityId,
      'data-key': key,
      tabIndex: -1,
    }
    return <li key={key} {...row}>
    <div className="chat__tools">
      {groupedHelpers
        ? <HelperResultGroupCard events={group} chatId={chatId} />
        : groupedPeers
        ? <ActivityStretch
            entries={group.map((peer, index) => ({
              idx: `peer-${peer.id || index}`,
              item: {
                ...peerRecordTool(peer, chatId),
                tool_use_id: `peer-${peer.id || index}`,
                peer_records: [peer],
              },
            }))}
            chatId={chatId}
            surfaceKey={key}
            onInternalNav={onInternalNav}
          />
        : note.type === 'helper_result'
        ? <HelperResultCard event={note} chatId={chatId} />
        : <PeerMessageCard onInternalNav={onInternalNav} t={peerRecordTool(note, chatId)} chatId={chatId} disclosureKey={`peer-${note.id}`} records={[note]} />}
    </div>
  </li>
  })
})
