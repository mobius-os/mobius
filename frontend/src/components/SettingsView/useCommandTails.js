/* The last lines of each running command's output, followed while Settings ›
   Devices is open, showing and its list is current. A hidden browser tab or a
   stale list pauses the reads but keeps each read position, so nothing is
   read or appended twice; a finished command's lines are dropped. */
import { useEffect, useRef, useState } from 'react'
import { apiFetch } from '../../api/client.js'
import { appendTail, outputPath } from '../../lib/devices.js'

export const TAIL_POLL_MS = 1500

const visible = () => typeof document === 'undefined' || document.visibilityState !== 'hidden'

export default function useCommandTails(hosts, { follow }) {
  const [tails, setTails] = useState({})
  const cursors = useRef({})
  const running = hosts.flatMap(host => (host.active_commands || []).map(command => ({ host, command })))
  // Exactly which commands are live; the effect restarts only when it changes.
  const runningKey = running.map(({ host, command }) => `${host.id}/${command.id}`).join(',')
  const latest = useRef(running)
  latest.current = running

  useEffect(() => {
    const live = new Set(latest.current.map(({ command }) => command.id))
    setTails(current => {
      const kept = Object.fromEntries(Object.entries(current).filter(([id]) => live.has(id)))
      return Object.keys(kept).length === Object.keys(current).length ? current : kept
    })
    for (const id of Object.keys(cursors.current)) if (!live.has(id)) delete cursors.current[id]
    if (!live.size || !follow) return undefined
    let stopped = false
    let inFlight = false
    const readOnce = async () => {
      for (const { host, command } of latest.current) {
        if (stopped) return
        try {
          const response = await apiFetch(outputPath(host, command, cursors.current[command.id] ?? 0))
          if (!response.ok || stopped) continue
          const view = await response.json()
          if (stopped || !Array.isArray(view?.chunks) || !Number.isSafeInteger(view.next)) continue
          cursors.current[command.id] = view.next
          if (view.chunks.length) {
            setTails(current => ({ ...current, [command.id]: appendTail(current[command.id], view.chunks) }))
          }
        } catch {
          // The next read retries; a missing tail never blocks the controls.
        }
      }
    }
    // A slow round finishes before the next starts, or two reads of one
    // cursor would append the same lines twice.
    const poll = async () => {
      if (inFlight || !visible()) return
      inFlight = true
      try { await readOnce() } finally { inFlight = false }
    }
    poll()
    const timer = setInterval(poll, TAIL_POLL_MS)
    const resume = () => { if (visible()) poll() }
    document.addEventListener('visibilitychange', resume)
    return () => {
      stopped = true
      clearInterval(timer)
      document.removeEventListener('visibilitychange', resume)
    }
  }, [runningKey, follow])

  return tails
}
