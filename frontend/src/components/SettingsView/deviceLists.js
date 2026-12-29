/* The lists behind Settings › Devices and Shared Möbius, in the query cache so
   the overview rows and the pages read one copy. Nothing here is persisted to
   disk (queryClient.js keeps ['connect', …] in memory): machine names, handles
   and people stay off the device. A page polls a list only while it is open
   and Settings is showing; react-query skips the interval while the browser
   tab is hidden. */
import { useCallback } from 'react'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import { apiFetch } from '../../api/client.js'
import { serverRefusal } from './useKeyedActions.js'

// A list's read waits on this Möbius (and, for Shared with me, on mobius.you);
// one that never answers must still settle so the next poll can run.
const READ_TIMEOUT_MS = 30_000

/** Said once on a page while any of its lists is kept from an earlier read. */
export const STALE_NOTE = 'Showing the last list that loaded. Changes are paused until it refreshes.'

export const DEVICE_LISTS = {
  hosts: { key: ['connect', 'hosts'], path: '/connect/hosts', fields: ['hosts'], label: 'your computers' },
  outbound: { key: ['connect', 'outbound'], path: '/connect/outbound', fields: ['connections'], label: 'who can control this Möbius' },
  // Two independent lists: a response with only one is not an empty other.
  offers: { key: ['connect', 'offers'], path: '/connect/offers', fields: ['received', 'sent'], label: 'access offers' },
  grants: { key: ['connect', 'browser-access'], path: '/connect/browser-access', fields: ['grants'], label: 'people with access' },
  // Each read goes through to mobius.you, so it is read slowly.
  shared: { key: ['connect', 'browser-access', 'shared'], path: '/connect/browser-access/shared', fields: ['instances'], label: 'Möbius shared with you' },
}

export async function readDeviceList(list, signal) {
  const response = await apiFetch(list.path, { signal, timeoutMs: READ_TIMEOUT_MS })
  if (!response.ok) {
    const cause = await serverRefusal(response)
    if (!cause.message) cause.message = `Couldn’t load ${list.label}. Möbius will try again.`
    throw cause
  }
  const data = await response.json()
  if (!list.fields.every(field => Array.isArray(data?.[field]))) {
    throw new Error(`Möbius returned an incomplete list of ${list.label}.`)
  }
  return data
}

/**
 * One list: `status` is 'loading', 'ready', 'stale' (a later read failed; the
 * last list stays) or 'failed' (nothing loaded). `update(change)` applies a
 * local change to the first field and drops any read already in flight, so an
 * older answer never paints over it. `revision` changes with every read and
 * local change (see useOfferSettling).
 */
export function useDeviceList(name, { poll = false, interval = 5000, enabled = true } = {}) {
  const list = DEVICE_LISTS[name]
  const queryClient = useQueryClient()
  const query = useQuery({
    queryKey: list.key,
    queryFn: ({ signal }) => readDeviceList(list, signal),
    enabled,
    staleTime: poll ? 0 : 30_000,
    // `interval` may be a function of the list, `(data) => ms`.
    refetchInterval: poll && enabled ? (typeof interval === 'function' ? query => interval(query.state.data) : interval) : false,
    retry: 0,
  })
  const { data, error, refetch } = query
  const field = list.fields[0]
  const reload = useCallback(() => refetch({ cancelRefetch: true }), [refetch])
  const update = useCallback(change => {
    queryClient.cancelQueries({ queryKey: list.key, exact: true })
    queryClient.setQueryData(list.key, current => current && { ...current, [field]: change(current[field]) })
  }, [queryClient, list.key, field])
  const status = data ? (error ? 'stale' : 'ready') : error ? 'failed' : 'loading'
  return { status, data, items: data?.[field] || [], error, reload, update, revision: query.dataUpdatedAt }
}
