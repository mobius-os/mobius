/* What is using RAM, by chat, with a two-tap Stop for each chat.

   Shown on the memory Waiting card, where the owner meets the problem, so
   they can free memory without help. Stop ends that chat's current turn and
   its leftover processes; the chat and its transcript stay. */
import { useCallback, useEffect, useRef, useState } from 'react'
import { api } from '../../api/client.js'
import useTwoTapConfirm from './hooks/useTwoTapConfirm.js'
import './MemoryConsumers.css'

const REFRESH_MS = 10_000
const GB = 1024 ** 3
const MB = 1024 ** 2

export function memorySizeLabel(bytes) {
  const value = Number(bytes) || 0
  if (value >= GB) return `${(value / GB).toFixed(1)} GB`
  return `${Math.max(1, Math.round(value / MB))} MB`
}

// "Test run in “Fixing PR descriptions”": what the work is, then whose.
export function consumerLine(row) {
  const what = row.top?.label || 'Work'
  const where = row.title ? `“${row.title}”` : 'a chat that is no longer listed'
  return `${what} in ${where}${row.is_helper ? ' (helper)' : ''}`
}

function StopButton({ chatId, title, onStop }) {
  const [state, setState] = useState('idle')
  const stop = async () => {
    setState('stopping')
    try {
      await onStop(chatId)
      setState('idle')
    } catch {
      setState('failed')
    }
  }
  const stopping = state === 'stopping'
  const { armed, tap, onFocus, onBlur } = useTwoTapConfirm(stop, { resetKey: chatId, disabled: stopping })
  const label = stopping ? 'Stopping…' : armed ? 'Tap to confirm' : 'Stop'
  return (
    <span className="memory-consumers__action">
      <button
        type="button"
        className={`memory-consumers__stop${armed ? ' memory-consumers__stop--armed' : ''}`}
        data-armed={armed || undefined}
        disabled={stopping}
        aria-busy={stopping || undefined}
        aria-label={armed ? `Confirm stopping ${title}` : `Stop ${title}`}
        onKeyDown={e => { if (e.repeat && e.key === 'Enter') e.preventDefault() }}
        onClick={tap}
        onFocus={onFocus}
        onBlur={onBlur}
      >
        {label}
      </button>
      <span className="chat__sr-only" role="status" aria-live="polite">
        {armed ? 'Press again to stop this chat.' : state === 'failed' ? 'Could not stop it. Try again.' : ''}
      </span>
      {state === 'failed' && <span className="memory-consumers__error" aria-hidden="true">Could not stop</span>}
    </span>
  )
}

/** The rows alone, for a report already in hand. */
export function MemoryConsumerList({ report, limit = 3, onStop }) {
  const chats = (report?.chats || []).slice(0, limit)
  if (!chats.length) return null
  return (
    <div className="memory-consumers__body">
      <ul className="memory-consumers__list">
        {chats.map(row => {
          const line = consumerLine(row)
          return (
            <li className="memory-consumers__row" key={row.chat_id}>
              <span className="memory-consumers__text">
                <span className="memory-consumers__what">{line}</span>
                <span className="memory-consumers__size"> · {memorySizeLabel(row.bytes)}</span>
              </span>
              {row.stoppable && onStop && <StopButton chatId={row.chat_id} title={line} onStop={onStop} />}
            </li>
          )
        })}
      </ul>
    </div>
  )
}

/** Polls the owner's memory report while mounted and the page is visible. */
export function useMemoryConsumers({ active = true } = {}) {
  const [report, setReport] = useState(null)
  const [failed, setFailed] = useState(false)
  const refreshRef = useRef(() => {})
  useEffect(() => {
    if (!active) return undefined
    let cancelled = false
    let timer = null
    const refresh = async () => {
      clearTimeout(timer)
      if (typeof document !== 'undefined' && document.visibilityState === 'hidden') return
      try {
        const body = await api.memory.consumers()
        if (!cancelled) { setReport(body); setFailed(false) }
      } catch {
        if (!cancelled) setFailed(true)
      } finally {
        if (!cancelled) timer = setTimeout(refresh, REFRESH_MS)
      }
    }
    refreshRef.current = refresh
    const onVisible = () => { if (document.visibilityState === 'visible') void refresh() }
    void refresh()
    document.addEventListener('visibilitychange', onVisible)
    return () => {
      cancelled = true
      clearTimeout(timer)
      refreshRef.current = () => {}
      document.removeEventListener('visibilitychange', onVisible)
    }
  }, [active])
  const stop = useCallback(async (chatId) => {
    await api.memory.stop(chatId)
    await refreshRef.current()
  }, [])
  return { report, failed, stop }
}

export default function MemoryConsumers({ limit = 3, active = true }) {
  const { report, failed, stop } = useMemoryConsumers({ active })
  return (
    <div className="memory-consumers" aria-busy={(!report && !failed) || undefined}>
      {report && <MemoryConsumerList report={report} limit={limit} onStop={stop} />}
    </div>
  )
}
