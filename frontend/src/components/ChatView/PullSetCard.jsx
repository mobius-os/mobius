// The set card: one approval for several of the owner's own pull requests
// (backend pull_set_approval). Open, each pull request is a real checkbox the
// owner can untick; Approve sends the ticked ones. Answered, its record shows
// each pull request's state, read once when it is drawn and after Stop, and a
// Stop button while the approval still stands.
import { useEffect, useState } from 'react'
import { ArrowUpRight } from '@openai/apps-sdk-ui/components/Icon'
import { api, jsonOrThrow } from '../../api/client.js'
import { APPROVAL_LABEL } from './optionRow.jsx'
import { approvingOption, isApproved, isEditable, isSetCard } from './ownerRequests.js'
import './PullSetCard.css'

export const PULL_STATES = { open: 'Open', queued: 'In merge queue', merged: 'Merged', closed: 'Closed', not_open: 'Not open yet' }
export const NOT_OPEN_YET = 'Prepared here, not open yet'
export const LEFT_OUT = 'Left out'
// Why an approved card ended, in the owner's words (the server's `ended`).
export const ENDED_NOTES = {
  stopped: 'Stopped. The agent can do nothing more under this approval.',
  expired: 'Ended: 7 days passed since you approved it.',
  done: 'Ended: every pull request you ticked is merged or closed.',
}
const pullName = (row, manyRepos) => (manyRepos ? `${row.repo}#${row.number}` : `#${row.number}`)
/** Why the card ended, and which of its pull requests can still merge: those
 * GitHub's merge queue had already taken. */
export function endedNote(view, manyRepos) {
  const queued = view.rows.filter(row => row.ticked && row.state === 'queued').map(row => pullName(row, manyRepos))
  const names = queued.length > 1 ? `${queued.slice(0, -1).join(', ')} and ${queued.at(-1)}` : queued[0]
  const still = names && `${names} ${queued.length > 1 ? 'were' : 'was'} already in the merge queue and can still merge.`
  return [ENDED_NOTES[view.ended] || view.ended_text, still].filter(Boolean).join(' ')
}
export const STOP_FAILED = 'Could not stop it. Check your connection and try again.'

export { isSetCard }
const rowsOf = request => (Array.isArray(request?.pull_set?.rows) ? request.pull_set.rows : [])

/** The card's own words as the server wrote them: the untick note, what it
 * allows (a heading and its items) and when it ends. */
export function pullSetCopy(request) {
  const [untick = '', allows = '', ends = ''] = String(request?.context || '').split('\n')
  const at = allows.indexOf(': ')
  const items = at < 0 ? [] : allows.slice(at + 2).replace(/\.$/, '').split('; ').filter(Boolean)
  return { untick, allowsHead: at < 0 ? allows : allows.slice(0, at + 1), allows: items, ends }
}

/** The Approve button's label: how many it approves, or why it cannot. */
export const approveLabel = count => (count > 0
  ? `Approve ${count} pull request${count === 1 ? '' : 's'}` : 'Pick at least one')

/** The row's second line: `#12 · 3 files · +20 −4`, the number opening the
 * pull request on GitHub, the repository in it only when the card spans several. */
function RowMeta({ id, row, many }) {
  const { number, repo, changes } = row
  const parts = number
    ? [
        <a key="link" className="pull-set__link" href={`https://github.com/${repo}/pull/${number}`} target="_blank" rel="noopener noreferrer">
          {pullName(row, many)}<ArrowUpRight width={12} height={12} aria-hidden="true" />
        </a>,
        changes && `${changes.files.toLocaleString()} ${changes.files === 1 ? 'file' : 'files'}`,
        changes && `+${changes.added.toLocaleString()} −${changes.removed.toLocaleString()}`,
      ]
    : [many && repo, NOT_OPEN_YET]
  return (
    <span className="pull-set__meta" id={id}>
      {parts.filter(Boolean).flatMap((part, index) => (index ? [' · ', part] : [part]))}
    </span>
  )
}

const manyRepos = rows => new Set(rows.map(row => String(row.repo || '').toLowerCase())).size > 1

/** The rows still ticked: the owner's draft, or every row before any untick. */
export function tickedRows(entry) {
  const ids = rowsOf(entry.request).map(row => row.id)
  const drafted = entry.answer?.rows
  return Array.isArray(drafted) ? ids.filter(id => drafted.includes(id)) : ids
}

/** The prompt and, once above the rows, the repository they all are in. */
function CardHead({ request, textId, answered = false }) {
  const copy = pullSetCopy(request)
  const rows = rowsOf(request)
  return (
    <>
      <div className="qcard__header">{APPROVAL_LABEL}</div>
      <div className="qcard__text" id={textId}>{request.prompt}</div>
      {!answered && copy.untick && <div className="owner-requests__context">{copy.untick}</div>}
      {!manyRepos(rows) && rows[0]?.repo && <div className="owner-requests__context pull-set__repo">{rows[0].repo}</div>}
    </>
  )
}

function CardTerms({ request }) {
  const copy = pullSetCopy(request)
  return (
    <div className="owner-requests__context pull-set__terms">
      {copy.allowsHead && <p>{copy.allowsHead}</p>}
      {copy.allows.length > 0 && <ul>{copy.allows.map(item => <li key={item}>{item}</li>)}</ul>}
      {copy.ends && <p>{copy.ends}</p>}
    </div>
  )
}

/**
 * Beside ordinary approvals, Include opts the checked rows into Submit.
 * Alone, Approve sends them directly. Not now always declines only this set.
 */
export function PullSetEntry({ entry, textId, locked, error, onTick, onAnswer }) {
  const { request, state } = entry
  const rows = rowsOf(request)
  const ticked = tickedRows(entry)
  const editable = isEditable(state) && !locked
  const approve = approvingOption(request)
  const decline = (request.options || []).find(option => option.id !== approve?.id)
  const many = manyRepos(rows)
  const included = entry.sharedSet && isApproved(entry)
  const toggle = id => onTick(rows.map(row => row.id).filter(rowId => (rowId === id) !== ticked.includes(rowId)), included)
  return (
    <div className="pull-set" aria-busy={!isEditable(state) || undefined}>
      <CardHead request={request} textId={textId} />
      <ul className="pull-set__rows" aria-labelledby={textId}>
        {rows.map(row => {
          const id = `${textId}-${row.id}`
          return (
            <li key={row.id} className="pull-set__row">
              <input type="checkbox" id={id} className="pull-set__tick" checked={ticked.includes(row.id)}
                disabled={!editable} aria-describedby={`${id}-meta`} onChange={() => toggle(row.id)} />
              <label htmlFor={id} className="pull-set__label">
                <span className="pull-set__title">{row.title}</span>
                <RowMeta id={`${id}-meta`} row={row} many={many} />
              </label>
            </li>
          )
        })}
      </ul>
      <CardTerms request={request} />
      <div className="owner-requests__foot">
        <button type="button" className="owner-requests__mute" disabled={!editable || !decline}
          onClick={() => onAnswer({ selected: [decline.id] })}>
          {decline?.label || 'Not now'}
        </button>
        {entry.sharedSet ? (
          <label className="pull-set__include">
            <input type="checkbox" className="pull-set__tick" checked={included}
              disabled={!editable || !approve || !ticked.length} onChange={() => onTick(ticked, !included)} />
            {ticked.length ? `Include ${ticked.length} PR${ticked.length === 1 ? '' : 's'}` : 'Pick at least one'}
          </label>
        ) : (
          <button type="button" className="qcard__submit" disabled={!editable || !approve || ticked.length === 0}
            onClick={() => onAnswer({ selected: [approve.id], rows: ticked })}>
            {isEditable(state) ? approveLabel(ticked.length) : 'Sending…'}
          </button>
        )}
      </div>
      {error && <div className="qcard__submit-error owner-requests__error" role="status">{error}</div>}
    </div>
  )
}

/**
 * The answered card in the transcript. Approved, it reads the card's state
 * once when drawn and saved, never while its answer is on its way (the server reads GitHub at most once a minute) and again
 * only through Stop's own answer.
 */
export function PullSetRecord({ entry, textId, sending = false }) {
  const { request } = entry
  const approved = (entry.answer?.selected || []).includes(approvingOption(request)?.id)
  const [view, setView] = useState(null)
  const [unread, setUnread] = useState(false)
  const [stopping, setStopping] = useState(false)
  const [stopError, setStopError] = useState('')
  useEffect(() => {
    if (!approved || sending) return undefined
    let live = true
    api.github.pullSet(request.id)
      .then(response => jsonOrThrow(response, 'Could not read the set card'))
      .then(result => { if (live) setView(result) })
      .catch(error => { if (live) setUnread(!(error?.status < 500)) })
    return () => { live = false }
  }, [approved, sending, request.id])
  const stop = async () => {
    setStopping(true)
    setStopError('')
    try {
      setView(await jsonOrThrow(await api.github.stopPullSet(request.id), 'Could not stop the set card'))
    } catch {
      setStopError(STOP_FAILED)
    } finally {
      setStopping(false)
    }
  }
  const sent = Array.isArray(entry.answer?.rows) ? entry.answer.rows : []
  const rows = view?.rows || rowsOf(request).map(row => ({ ...row, ticked: approved && sent.includes(row.id) }))
  const many = manyRepos(rows)
  // Its state unread, the approval may still stand: Stop stays offered,
  // except to someone the server says may not read it.
  const mayBeLive = view ? view.live : unread
  return (
    <div className="pull-set pull-set--record">
      <CardHead request={request} textId={textId} answered />
      <ul className="pull-set__rows" aria-labelledby={textId}>
        {rows.map(row => (
          <li key={row.id} className={`pull-set__row${row.ticked ? '' : ' pull-set__row--out'}`}>
            <span className="pull-set__label">
              <span className="pull-set__title">{row.title}</span>
              <RowMeta row={row} many={many} />
            </span>
            <span className={`pull-set__state pull-set__state--${row.ticked ? row.state || 'open' : 'out'}`}>
              {row.ticked ? (view ? PULL_STATES[row.state] || PULL_STATES.open : '') : LEFT_OUT}
            </span>
          </li>
        ))}
      </ul>
      {!approved && <div className="owner-requests__context">You chose Not now.</div>}
      {approved && view?.live !== false && <CardTerms request={request} />}
      {view && !view.live && endedNote(view, many) && (
        <div className="owner-requests__context pull-set__ended" role="status">{endedNote(view, many)}</div>
      )}
      {mayBeLive && (
        <div className="owner-requests__foot">
          <span className="owner-requests__context pull-set__live">Approved.</span>
          <button type="button" className="qcard__submit pull-set__stop" disabled={stopping} onClick={stop}>
            {stopping ? 'Stopping…' : 'Stop'}
          </button>
        </div>
      )}
      {stopError && <div className="qcard__submit-error owner-requests__error" role="status">{stopError}</div>}
    </div>
  )
}
