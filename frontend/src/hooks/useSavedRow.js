/* What a Settings row last said, saved on this device so the row opens with it instead of "Checking…" while its live read runs. */
import { useEffect } from 'react'
import { useQueryClient } from '@tanstack/react-query'

/**
 * `live` is the row's current facts, or null until they are known; returns
 * `live`, else what was last saved for `name`, else null.
 *
 * It is written to disk (queryClient.js), so pass counts and states only,
 * never an email address, a key's name or anything secret, and never a
 * passing failure: a row the next visit opens with must have been true.
 */
export default function useSavedRow(name, live) {
  const queryClient = useQueryClient()
  const facts = live ? JSON.stringify(live) : ''
  useEffect(() => {
    if (!facts || JSON.stringify(queryClient.getQueryData(['settings', 'row', name])) === facts) return
    queryClient.setQueryData(['settings', 'row', name], JSON.parse(facts))
  }, [queryClient, name, facts])
  return live || queryClient.getQueryData(['settings', 'row', name]) || null
}
