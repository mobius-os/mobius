/* Owner actions on Settings › Devices and Shared Möbius, run by key
   (`verb:id`, or a form's own name): one key cannot run twice at once, and a
   failure keeps the server's reason or, when there is none (a lost
   connection, a 5xx), the caller's fallback. Failures stay apart by key, so
   each shows in the row it is about, where the owner just tapped, until the
   next action on that row. A page whose rows can go while an answer is in doubt
   passes `gone` (key => whether that key's row left its list): it shows such a
   failure itself, until the next action of any kind. `run` resolves to whether
   the action succeeded. */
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

const targetOf = key => key.slice(key.indexOf(':') + 1)

const nothingGone = () => false

export default function useKeyedActions({ onStart, gone = nothingGone } = {}) {
  const [pending, setPending] = useState([])
  const [failures, setFailures] = useState({})
  const running = useRef(new Set())
  const started = useRef(onStart)
  started.current = onStart
  const rowGone = useRef(gone)
  rowGone.current = gone

  const run = useCallback(async (key, task, fallback) => {
    if (running.current.has(key)) return false
    running.current.add(key)
    started.current?.(key)
    setPending([...running.current])
    const left = rowGone.current
    setFailures(current => Object.fromEntries(Object.entries(current)
      .filter(([failed]) => targetOf(failed) !== targetOf(key) && !left(failed))))
    try {
      await task()
      return true
    } catch (cause) {
      setFailures(current => ({ ...current, [key]: failureMessage(cause, fallback) }))
      return false
    } finally {
      running.current.delete(key)
      setPending([...running.current])
    }
  }, [])

  /** What went wrong with the first of `keys` that failed, or null. */
  const failureOf = (...keys) => failures[keys.find(key => failures[key])] || null
  /** The failure of one of `verbs` whose row is gone, or null. */
  const failureWithoutRow = (...verbs) => failureOf(...Object.keys(failures)
    .filter(key => verbs.some(verb => key.startsWith(`${verb}:`)) && gone(key)))
  return { pending, run, failureOf, failureWithoutRow }
}
