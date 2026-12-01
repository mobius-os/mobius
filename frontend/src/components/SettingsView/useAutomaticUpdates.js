/** Loads and saves the automatic update schedule; the newest save always wins. */
import { useCallback, useEffect, useRef, useState } from 'react'
import { api } from '../../api/client.js'
import { deviceTimeZone } from '../../lib/platformAutoUpdate.js'

async function readBody(response) {
  const body = await response.json().catch(() => null)
  if (response.ok) return body
  const detail = body?.detail
  throw new Error(detail?.message || (typeof detail === 'string' && detail)
    || 'Möbius could not save this choice. Try again.')
}

export default function useAutomaticUpdates({ active }) {
  const [view, setView] = useState(null)
  const [error, setError] = useState('')
  const [savedAt, setSavedAt] = useState(0)
  const latest = useRef(0)
  const viewRef = useRef(null)
  viewRef.current = view

  const load = useCallback(async () => {
    try {
      setView(await readBody(await api.platform.autoUpdate()))
      setError('')
    } catch (cause) { setError(cause.message) }
  }, [])

  useEffect(() => { if (active) load() }, [active, load])

  // Each change saves at once. A slower earlier reply must not undo a later
  // choice, so only the newest request may replace the shown schedule.
  const save = useCallback(async patch => {
    const current = viewRef.current
    if (!current) return
    const schedule = { ...current.schedule, ...patch, timezone: deviceTimeZone() }
    const request = latest.current + 1
    latest.current = request
    setView({ ...current, schedule })
    try {
      const body = await readBody(await api.platform.saveAutoUpdate(schedule))
      if (request !== latest.current) return
      setView(body)
      setError('')
      setSavedAt(Date.now())
    } catch (cause) {
      if (request !== latest.current) return
      setError(cause.message)
      load()
    }
  }, [load])

  return { view, error, savedAt, save }
}
