import { isSharedBrowserAuth } from '../api/client.js'
import { platformAutoUpdateQueries } from './queries.js'

const RECHECK_WHILE_LIT_MS = 60_000

/** Poll only while the dot is lit; an unlit dot waits for a nudge. */
export const recheckInterval = view => (view?.needs_owner ? RECHECK_WHILE_LIT_MS : false)

/**
 * Whether the last automatic update left the owner a step to take (Review
 * update, Finish update, a restart, help). The server decides that; the
 * sidebar only marks its Settings row. Settings shares the same cached read.
 *
 * A run's notification nudges this read (see the shell's event handler), and
 * a returning tab re-checks. It polls only while the dot is lit, so the dot
 * goes out soon after the owner finishes the update somewhere else.
 */
export default function useUpdateNeedsOwner() {
  const query = platformAutoUpdateQueries.current.useQuery({
    enabled: !isSharedBrowserAuth(),
    refetchOnWindowFocus: true,
    refetchInterval: current => recheckInterval(current.state.data),
  })
  return Boolean(query.data?.needs_owner)
}
