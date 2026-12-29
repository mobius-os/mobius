/* Owner actions on Settings › Devices and Shared Möbius, run by key: one key
   cannot run twice at once, and a failure shows the server's reason or, when
   there is none (a lost connection, a 5xx), the caller's fallback. `run`
   resolves to whether the action succeeded. */
import { useCallback, useRef, useState } from 'react'

/** An answer that came from this Möbius: its words are shown as they are. */
export class ServerRefusal extends Error {}

export function failureMessage(cause, fallback) {
  return (cause instanceof ServerRefusal && cause.message) || fallback
}

/** The server's refusal of `response` as a ServerRefusal; a 5xx has no words of its own. */
export async function serverRefusal(response) {
  const body = await response.json().catch(() => null)
  const detail = body?.detail
  const message = (typeof detail === 'string' && detail) || detail?.message
    || (response.status < 500 ? `Möbius refused this request (HTTP ${response.status}).` : '')
  return Object.assign(new ServerRefusal(message), { status: response.status, code: body?.code || detail?.code || null })
}

export default function useKeyedActions({ onStart } = {}) {
  const [pending, setPending] = useState([])
  const [error, setError] = useState(null)
  const running = useRef(new Set())
  const started = useRef(onStart)
  started.current = onStart

  const run = useCallback(async (key, task, fallback) => {
    if (running.current.has(key)) return false
    running.current.add(key)
    started.current?.(key)
    setPending([...running.current])
    setError(null)
    try {
      await task()
      return true
    } catch (cause) {
      setError(failureMessage(cause, fallback))
      return false
    } finally {
      running.current.delete(key)
      setPending([...running.current])
    }
  }, [])

  const clearError = useCallback(() => setError(null), [])
  return { pending, error, run, clearError, isPending: key => pending.includes(key) }
}
