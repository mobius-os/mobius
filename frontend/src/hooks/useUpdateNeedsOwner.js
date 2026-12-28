import { isSharedBrowserAuth } from '../api/client.js'
import { platformAutoUpdateQueries } from './queries.js'

const RECHECK_WHILE_LIT_MS = 60_000

/** Poll only while the dot is lit; an unlit dot waits for a nudge. */
export const recheckInterval = view => (view?.needs_owner ? RECHECK_WHILE_LIT_MS : false)

/**
 * Whether the last automatic update left the owner a step to take (Review
 * update, Finish update, a restart, help). The server decides that; the
 * shell only marks its Settings controls. Settings shares the same cached read.
 *
 * The server's change event nudges this read (see the shell's event handler),
 * and a stream reconnect or a returning tab re-checks. It also polls, only
 * while the dot is lit, in case a change event was dropped.
 */
export default function useUpdateNeedsOwner() {
  const query = platformAutoUpdateQueries.current.useQuery({
    enabled: !isSharedBrowserAuth(),
    refetchOnWindowFocus: true,
    refetchInterval: current => recheckInterval(current.state.data),
  })
  return Boolean(query.data?.needs_owner)
}
