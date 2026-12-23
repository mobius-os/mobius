/** Reads the release channel, running version and local changes, and saves a channel choice. */
import { useCallback, useEffect, useRef, useState } from 'react'
import { useQueryClient } from '@tanstack/react-query'
import { api } from '../../api/client.js'
import { platformVersionQueries } from '../../hooks/queries.js'
import { responseError, staleDetailsNote } from '../../lib/platformVersion.js'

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
    if (changed && active) refetch({ cancelRefetch: false })
  }, [active, refreshKey, refetch])

  // Only records the choice: the server refuses it while an update is in
  // progress, and its sentence is shown as the reason. Once the server has
  // recorded it, the choice it confirmed is shown even if the reads that
  // follow fail; those failures are shown apart, with the details marked
  // stale, and never undo the save.
  const choose = useCallback(async channel => {
    setSaving(true)
    setError('')
    let saved
    try {
      const response = await api.platform.chooseChannel(channel)
      if (!response.ok) throw new Error(await responseError(response, 'Möbius could not save this choice. Try again.'))
      saved = (await response.json().catch(() => null))?.channel || channel
    } catch (cause) {
      setError(cause instanceof TypeError ? 'Couldn’t reach Möbius. Try again.' : cause.message)
      setSaving(false)
      return false
    }
    await Promise.allSettled([platformVersionQueries.channelSaved(queryClient, saved), onChosen?.()])
    setSaving(false)
    return true
  }, [queryClient, onChosen])

  // After Return, Restore or Delete: the row and the update status read again.
  const changed = useCallback(
    () => Promise.allSettled([platformVersionQueries.current.read(queryClient), onChosen?.()]),
    [queryClient, onChosen],
  )
  const clearError = useCallback(() => setError(''), [])
  const retryRead = useCallback(() => {
    platformVersionQueries.current.read(queryClient).catch(() => {})
  }, [queryClient])
  const view = query.data || null
  const loadError = !view && query.isError ? 'Could not read the version. Open Settings again to retry.' : ''
  const staleNote = staleDetailsNote(view, query.isError && !query.isFetching)
  return { view, loadError, error, saving, choose, clearError, staleNote, retryRead, changed }
}
