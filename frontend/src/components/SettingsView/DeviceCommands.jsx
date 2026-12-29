/* What a device is running and what it ran: running commands with their live
   output and Stop, and finished ones whose retained output opens in place one
   page at a time. */
import { useEffect, useState } from 'react'
import { apiFetch } from '../../api/client.js'
import { formatLimit, outputPage, outputPath, relativeAge } from '../../lib/devices.js'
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
          {command.label && <code className="devices-label" title={command.label}>{command.label}</code>}
          <p className="devices-block__text">{stoppingNow ? 'Stopping…' : `${started}${limit}`}</p>
        </div>
        <button type="button" className={BUTTON} onClick={onStop} disabled={locked || stoppingNow}>Stop</button>
      </div>
      {tail && <pre className="devices-output" aria-label="Latest output">{tail}</pre>}
    </div>
  )
}

function finishedLine(command) {
  const result = command.result || {}
  const outcome = command.outcome || result.outcome
  const exit = command.exit_code ?? result.exit_code
  return [
    command.finished_at ? `Finished ${relativeAge(command.finished_at)}` : 'Finished',
    outcome && outcome !== 'completed' ? outcome.replace('_', ' ') : null,
    Number.isInteger(exit) ? `exit ${exit}` : null,
  ].filter(Boolean).join(' · ')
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

export function FinishedCommands({ host, commands }) {
  const [openId, setOpenId] = useState(null)
  return (
    <div className="devices-block">
      <p className="devices-block__title">Recent commands</p>
      <ul className="devices-history">
        {commands.map((command, index) => (
          <li key={command.id}>
            <div className="devices-block__line">
              <div>
                <code className="devices-label" title={command.label || undefined}>{command.label || `Command ${index + 1}`}</code>
                <p className="devices-block__text">{finishedLine(command)}</p>
              </div>
              <button type="button" className={BUTTON} aria-expanded={openId === command.id}
                onClick={() => setOpenId(current => current === command.id ? null : command.id)}>
                {openId === command.id ? 'Hide' : 'Output'}
              </button>
            </div>
            {openId === command.id && <OutputPager host={host} command={command} />}
          </li>
        ))}
      </ul>
    </div>
  )
}
