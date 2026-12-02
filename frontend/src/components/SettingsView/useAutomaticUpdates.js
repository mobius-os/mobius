/** Reads the cached automatic update schedule and saves changes; the newest save always wins. */
import { useCallback, useRef, useState } from 'react'
import { useQueryClient } from '@tanstack/react-query'
import { api } from '../../api/client.js'
import { platformAutoUpdateQueries } from '../../hooks/queries.js'
import { deviceTimeZone } from '../../lib/platformAutoUpdate.js'

async function readBody(response) {
  const body = await response.json().catch(() => null)
  if (response.ok) return body
  const detail = body?.detail
  throw new Error(detail?.message || (typeof detail === 'string' && detail)
    || 'Möbius could not save this choice. Try again.')
}

export default function useAutomaticUpdates({ active }) {
  const queryClient = useQueryClient()
  const query = platformAutoUpdateQueries.current.useQuery({ enabled: active })
  const view = query.data || null
  const [error, setError] = useState('')
  const [savedAt, setSavedAt] = useState(0)
  const latest = useRef(0)
  const key = platformAutoUpdateQueries.current.key

  // Each change saves at once. A slower earlier reply must not undo a later
  // choice, so only the newest request may replace the shown schedule.
  const save = useCallback(async patch => {
    const current = queryClient.getQueryData(key)
    if (!current) return
    const schedule = { ...current.schedule, ...patch, timezone: deviceTimeZone() }
    const request = latest.current + 1
    latest.current = request
    queryClient.setQueryData(key, { ...current, schedule })
    try {
      const body = await readBody(await api.platform.saveAutoUpdate(schedule))
      if (request !== latest.current) return
      queryClient.setQueryData(key, body)
      setError('')
      setSavedAt(Date.now())
    } catch (cause) {
      if (request !== latest.current) return
      setError(cause.message)
      queryClient.invalidateQueries({ queryKey: key })
    }
  }, [queryClient, key])

  const loadError = !view && query.isError ? 'Could not load the schedule. Open Settings again to retry.' : ''
  return { view, error: error || loadError, savedAt, save }
}
