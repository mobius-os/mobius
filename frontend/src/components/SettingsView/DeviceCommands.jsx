/* What a device is running and what it ran: running commands with their live
   output and Stop, and finished ones whose retained output opens in place one
   page at a time. */
import { useEffect, useState } from 'react'
import { apiFetch } from '../../api/client.js'
import { finishedLine, formatLimit, outputPage, outputPath, relativeAge } from '../../lib/devices.js'
import { failureMessage, serverRefusal } from './useKeyedActions.js'

const BUTTON = 'settings__btn settings__btn--outline settings__btn--sm'

export function RunningCommand({ command, tail, stopping, locked, onStop }) {
  const stoppingNow = command.state === 'canceling' || stopping
  const started = command.started_at ? `Started ${relativeAge(command.started_at)}` : 'Starting on the device'
  const limit = command.timeout ? ` · ${formatLimit(command.timeout)} limit` : ''
  return (
    <div className="devices-block">
      <div className="devices-block__line">
        <div>
          {command.label && <span className="devices-label" title={command.label}>{command.label}</span>}
          <p className="devices-block__text">{stoppingNow ? 'Stopping…' : `${started}${limit}`}</p>
        </div>
        <button type="button" className={BUTTON} onClick={onStop} disabled={locked || stoppingNow}>Stop</button>
      </div>
      {tail && <pre className="devices-output" aria-label="Latest output">{tail}</pre>}
    </div>
  )
}


/** One finished command's retained output, read a page at a time. */
function OutputPager({ host, command }) {
  const [cursor, setCursor] = useState(0)
  const [previous, setPrevious] = useState([])
  const [page, setPage] = useState(null)
  const [state, setState] = useState('loading')
  const [error, setError] = useState('')
  const [retry, setRetry] = useState(0)

  // By path, not by object: each list read brings new host objects.
  const path = outputPath(host, command, cursor)
  useEffect(() => {
    let canceled = false
    setState('loading')
    setError('')
    ;(async () => {
      try {
        const response = await apiFetch(path)
        if (canceled) return
        if (response.status === 404) { setState('unavailable'); return }
        if (!response.ok) throw await serverRefusal(response)
        const loaded = outputPage(await response.json(), cursor)
        if (!canceled) { setPage(loaded); setState('ready') }
      } catch (cause) {
        if (!canceled) { setError(failureMessage(cause, 'Couldn’t load this output page.')); setState('error') }
      }
    })()
    return () => { canceled = true }
  }, [path, cursor, retry])

  const result = command.result || {}
  const preview = page?.preview || [result.stdout, result.stderr].filter(Boolean).join('\n')
  if (state === 'error') {
    return (
      <div className="devices-block" role="alert">
        <p className="devices-block__text devices-block__text--error">{error}</p>
        <button type="button" className={BUTTON} onClick={() => setRetry(value => value + 1)}>Try again</button>
      </div>
    )
  }
  if (state === 'unavailable') {
    return (
      <div className="devices-block">
        <p className="devices-block__text">The full output of this older command isn’t kept.{preview ? ' Below is only its result preview.' : ''}</p>
        {preview && <pre className="devices-output" aria-label="Result preview">{preview}</pre>}
      </div>
    )
  }
  // The page keeps its last text while the next one loads, so nothing jumps.
  const text = page?.text
  return (
    <div className="devices-block" aria-busy={state === 'loading'}>
      {text ? <pre className="devices-output" aria-label="Output">{text}</pre>
        : page && preview && !page.complete && !page.hasMore
          ? <pre className="devices-output" aria-label="Result preview">{preview}</pre>
          : <p className="devices-block__text">{state === 'loading' && !page ? 'Loading output…' : 'No output on this page.'}</p>}
      {page && !page.complete && !page.hasMore && <p className="devices-block__text">The kept output may be incomplete.</p>}
      {(previous.length > 0 || page?.hasMore) && (
        <div className="devices-pager">
          <button type="button" className={BUTTON} disabled={!previous.length || state === 'loading'}
            onClick={() => { setCursor(previous.at(-1)); setPrevious(list => list.slice(0, -1)) }}>Previous</button>
          <button type="button" className={BUTTON} disabled={!page?.hasMore || state === 'loading'}
            onClick={() => { setPrevious(list => [...list.slice(-99), cursor]); setCursor(page.next) }}>Next</button>
        </div>
      )}
    </div>
  )
}

// Enough to see what just happened; the rest is one tap away.
const LATEST = 3

export function FinishedCommands({ host, commands }) {
  const [openId, setOpenId] = useState(null)
  const [all, setAll] = useState(false)
  return (
    <div className="devices-block">
      <p className="devices-block__title">Recent commands</p>
      <ul className="devices-history">
        {(all ? commands : commands.slice(0, LATEST)).map(command => (
          <li key={command.id}>
            <div className="devices-block__line">
              <div>
                {/* Only a command its agent described has a name: its own text is never kept. */}
                {command.label && <span className="devices-label" title={command.label}>{command.label}</span>}
                <p className="devices-block__text">{finishedLine(command)}</p>
              </div>
              <button type="button" className={BUTTON} aria-expanded={openId === command.id}
                aria-label={`${openId === command.id ? 'Hide output' : 'Output'}: ${command.label || finishedLine(command)}`}
                onClick={() => setOpenId(current => current === command.id ? null : command.id)}>
                {openId === command.id ? 'Hide' : 'Output'}
              </button>
            </div>
            {openId === command.id && <OutputPager host={host} command={command} />}
          </li>
        ))}
      </ul>
      {commands.length > LATEST && (
        <button type="button" className="settings-link devices-more" aria-expanded={all} onClick={() => setAll(value => !value)}>
          {all ? 'Show fewer' : `Show all ${commands.length}`}
        </button>
      )}
    </div>
  )
}
