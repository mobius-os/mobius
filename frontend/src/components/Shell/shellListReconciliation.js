// Own cancellable, live-required drawer reads for both chats and installed apps.

// The Shell's system stream reads both drawer lists live after every
// (re)connect, and discards any read begun before its subscription existed,
// because that read can miss the events that follow. A mount-time refetch of a
// persisted list always starts first, so it was always discarded — yet the
// service worker still finished that download, doubling a list that grows with
// every chat. Once the Shell mounts, its stream owns these refreshes. A list
// with no cached data still loads on mount. Defaults match by key prefix, and
// no other query key starts with these list keys.
export function letSystemStreamOwnListRefresh(queryClient, listQueries) {
  for (const queries of listQueries) {
    queryClient.setQueryDefaults(queries.keys.all, { refetchOnMount: false })
  }
}

export async function fetchFreshShellList(queryClient, queries, {
  signal,
  timeoutMs,
  reconcile = rows => rows,
} = {}) {
  signal?.throwIfAborted()
  // Do not join a pre-transition request and let its old snapshot overwrite a
  // committed question answer or run event. Cancellation is part of the read.
  await queryClient.cancelQueries({ queryKey: queries.keys.all })
  signal?.throwIfAborted()
  const data = await queryClient.fetchQuery({
    queryKey: queries.keys.all,
    queryFn: async ({ signal: querySignal }) => {
      const requestSignal = signal ? AbortSignal.any([signal, querySignal]) : querySignal
      const rows = await queries.list.fetch({
        client: queryClient, timeoutMs, signal: requestSignal, cache: 'no-store',
      })
      // A replaced reconnect may finish decoding late. Its result must never
      // enter the shared query cache, even when the transport ignored abort.
      requestSignal.throwIfAborted()
      return reconcile(rows)
    },
    staleTime: 0,
    // The system connection owns recovery/backoff, not an overlapping query retry.
    retry: false,
  })
  return data || []
}

// After the system stream reconnects, the chats whose open views must catch
// up on runs they may have missed: every durably running chat and every chat
// on screen, whether or not it runs now (a run can start and finish while the
// stream is down). A chat whose mounted stream still owns a local start is
// skipped: re-reading it would let a temporarily idle row retire an
// unacknowledged send through a second path.
// The drawer list is loaded a page at a time. A chat open in a tab or on
// screen (a project's front chat included) keeps its row (title, run and
// attention state) even when no loaded page has it, so reconnect catch-up,
// which walks cached rows, still reaches it.
export function chatIdsKeepingRows({ openTabs, activeChatId, visibleChatIds }) {
  const ids = new Set((openTabs || []).filter(tab => tab.kind === 'chat').map(tab => String(tab.id)))
  if (activeChatId != null) ids.add(String(activeChatId))
  for (const id of visibleChatIds || []) ids.add(String(id))
  return [...ids]
}

export function chatIdsToReconcileAfterReconnect(rows, { onScreenChatIds, locallyOwnedChatIds }) {
  return (rows || [])
    .map(chat => ({ chat, chatId: String(chat.id) }))
    .filter(({ chat, chatId }) => !locallyOwnedChatIds.has(chatId)
      && (chat.running || onScreenChatIds.has(chatId)))
    .map(({ chatId }) => chatId)
}
