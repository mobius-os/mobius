/** The automatic update rows in the Updates card: the schedule and the last run, and one Schedule button that opens the choices in a small panel. */
import { useEffect, useId, useRef, useState } from 'react'
import { lastRunSummary, runDateLabel, scheduleRule } from '../../lib/platformAutoUpdate.js'
import { guardDismissTap } from '../../lib/popoverDismissTap.js'
import useAutomaticUpdates from './useAutomaticUpdates.js'
import AutomaticUpdatesForm from './AutomaticUpdatesForm.jsx'
import './AutomaticUpdates.css'

// The next run date is the visible proof of a save: it changes and flashes once.
function Schedule({ view, error, savedAt }) {
  if (!view) return error || 'Checking…'
  const { schedule } = view
  if (!schedule.enabled || !view.next_run) return scheduleRule(schedule)
  return <>
    <span className="auto-update__phrase">{scheduleRule(schedule)},</span>{' '}
    <span className="auto-update__phrase">next <span key={savedAt} className={savedAt ? 'auto-update__saved' : undefined}>
      {runDateLabel(view.next_run, schedule.timezone)}</span></span>
  </>
}

function LastRun({ view }) {
  if (!view) return 'Checking…'
  const last = lastRunSummary(view)
  if (!last) return 'None yet'
  return <span className={last.tone ? `auto-update__last auto-update__last--${last.tone}` : 'auto-update__last'}>{last.when}. {last.text}</span>
}

export default function AutomaticUpdatesRows({ active }) {
  const { view, error, savedAt, save } = useAutomaticUpdates({ active })
  const panelId = useId()
  const [open, setOpen] = useState(false)
  const panelRef = useRef(null)
  useEffect(() => open ? guardDismissTap(panelRef.current) : undefined, [open])
  return <>
    <div className="settings-item platform-updates__row">
      <span className="settings-item__body">
        <span className="settings-item__title">Automatic updates</span>
        <span className="settings-item__sub settings-item__sub--wrap"><Schedule view={view} error={error} savedAt={savedAt} /></span>
      </span>
      <span className="settings-item__trail">
        <button type="button" popoverTarget={panelId} disabled={!view} aria-expanded={open}
          className="settings__btn settings__btn--outline settings__btn--sm auto-update__open">Schedule</button>
      </span>
    </div>
    <div className="settings-item platform-updates__row">
      <span className="settings-item__body">
        <span className="settings-item__title">Last run</span>
        <span className="settings-item__sub settings-item__sub--wrap"><LastRun view={view} /></span>
      </span>
    </div>
    {open && <span className="auto-update__dim" aria-hidden="true" />}
    <div ref={panelRef} id={panelId} popover="auto" className="auto-update__panel" aria-label="Automatic updates"
      onToggle={event => setOpen(event.newState === 'open')}>
      {view && <AutomaticUpdatesForm view={view} save={save} />}
      {view && error && <p className="auto-update__error" role="alert">{error}</p>}
    </div>
  </>
}
