/** Reads the release channel, running version and local changes, and saves a channel choice. */
import { useCallback, useEffect, useRef, useState } from 'react'
import { useQueryClient } from '@tanstack/react-query'
import { api } from '../../api/client.js'
import { platformVersionQueries } from '../../hooks/queries.js'
import { responseError } from '../../lib/platformVersion.js'

// `refreshKey` changes when an update check or install changed what the
// instance follows or runs; the rows read again then, not on a timer. Its
// first value (the status arriving) is not a change.
// `onChosen` refreshes the update status, which follows the new channel.
export default function useReleaseVersion({ active, refreshKey, onChosen }) {
  const queryClient = useQueryClient()
  const query = platformVersionQueries.current.useQuery({ enabled: active })
  const [saving, setSaving] = useState(false)
  const [error, setError] = useState('')
  const seenKey = useRef(refreshKey)
  const { refetch } = query

  useEffect(() => {
    if (!refreshKey || seenKey.current === refreshKey) return
    const changed = !!seenKey.current
    seenKey.current = refreshKey
    if (changed && active) refetch()
  }, [active, refreshKey, refetch])

  // Only records the choice: the server refuses it while an update is in
  // progress, and its sentence is shown as the reason.
  const choose = useCallback(async channel => {
    setSaving(true)
    setError('')
    try {
      const response = await api.platform.chooseChannel(channel)
      if (!response.ok) throw new Error(await responseError(response, 'Möbius could not save this choice. Try again.'))
      await Promise.all([
        queryClient.invalidateQueries({ queryKey: platformVersionQueries.current.key }),
        onChosen?.(),
      ])
      return true
    } catch (cause) {
      setError(cause instanceof TypeError ? 'Couldn’t reach Möbius. Try again.' : cause.message)
      return false
    } finally {
      setSaving(false)
    }
  }, [queryClient, onChosen])

  const clearError = useCallback(() => setError(''), [])
  const view = query.data || null
  const loadError = !view && query.isError ? 'Could not read the version. Open Settings again to retry.' : ''
  return { view, loadError, error, saving, choose, clearError }
}
