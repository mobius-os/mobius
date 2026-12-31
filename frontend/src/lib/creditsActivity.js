/** Paged history for one pairing, refreshed after the wallet settles. */
import { apiFetch, jsonOrThrow } from '../api/client.js'

// The most the service sends at once: each model call is an entry of its own,
// shown as one line a day, so a short page could hold a single line.
const PAGE = 200
export const ACTIVITY_KEY = 'credits-activity'

async function readPage({ pageParam, signal, queryKey: [, pairing] }) {
  const before = pageParam ? `&before=${encodeURIComponent(pageParam)}` : ''
  return jsonOrThrow(await apiFetch(`/identity/credits/transactions?limit=${PAGE}&pairing=${encodeURIComponent(pairing)}${before}`, { signal }))
}

export function activityHistory(pairing) {
  return {
    queryKey: [ACTIVITY_KEY, pairing],
    queryFn: readPage,
    initialPageParam: null,
    getNextPageParam: last => last?.next_cursor || undefined,
    // useWallet refreshes after the focus read has reconciled payouts.
    refetchOnWindowFocus: false,
    staleTime: 0,
    gcTime: 0,
  }
}

// A queued scroll or retry must not replace a newer first-page read.
export function loadOlderActivity(fetchNextPage) {
  return fetchNextPage({ cancelRefetch: false })
}

/** Read the history again from its newest page, dropping the older pages scrolled in. */
export async function restartHistory(client, pairing) {
  const { queryKey } = activityHistory(pairing)
  if (!client.getQueryState(queryKey)) return
  // A first page already in flight can predate reconciliation. Refetching
  // alone would join that request when the cache is still empty.
  const filters = { queryKey, exact: true, type: 'active' }
  await client.cancelQueries(filters)
  client.setQueryData(queryKey, data => data && {
    pages: data.pages.slice(0, 1),
    pageParams: data.pageParams.slice(0, 1),
  })
  return client.refetchQueries(filters)
}
