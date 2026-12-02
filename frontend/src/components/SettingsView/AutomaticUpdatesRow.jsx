/** The folded Automatic updates row at the bottom of the Updates card: its rule, next and last run, and the choices. */
import { useState } from 'react'
import { ChevronDown, Clock } from '@openai/apps-sdk-ui/components/Icon'
import { lastRunSummary, runTimeLabel, scheduleRule } from '../../lib/platformAutoUpdate.js'
import useAutomaticUpdates from './useAutomaticUpdates.js'
import AutomaticUpdatesForm from './AutomaticUpdatesForm.jsx'
import './AutomaticUpdatesRow.css'

function Summary({ view, error }) {
  // Drawn before the first answer too, so the card never grows when it arrives.
  if (!view) return <span className="auto-update__summary"><span className="auto-update__key">Schedule</span><span>{error || 'Checking…'}</span></span>
  const { schedule } = view
  const last = lastRunSummary(view)
  return (
    <span className="auto-update__summary">
      <span className="auto-update__key">Schedule</span><span>{scheduleRule(schedule)}</span>
      {schedule.enabled && view.next_run && <>
        <span className="auto-update__key">Next run</span><span>{runTimeLabel(view.next_run, schedule.timezone)}</span>
      </>}
      {last && <>
        <span className="auto-update__key">Last run</span>
        <span className={last.tone ? `auto-update__last auto-update__last--${last.tone}` : 'auto-update__last'}>{last.when}. {last.text}</span>
      </>}
    </span>
  )
}

export default function AutomaticUpdatesRow({ active, chooseAgent }) {
  const [open, setOpen] = useState(false)
  const { view, error, savedAt, save } = useAutomaticUpdates({ active })
  const next = view?.schedule.enabled && view.next_run ? ` Next run: ${runTimeLabel(view.next_run, view.schedule.timezone)}.` : ''
  return (
    <div className="auto-update">
      <button type="button" className="settings-item auto-update__row" aria-expanded={open && !!view}
        aria-controls="auto-update-panel" disabled={!view} onClick={() => setOpen(value => !value)}>
        <span className="settings-item__icon" aria-hidden="true"><Clock width={18} height={18} /></span>
        <span className="settings-item__body">
          <span className="settings-item__title">Automatic updates</span>
          <Summary view={view} error={error} />
        </span>
        <span className="auto-update__chevron" aria-hidden="true"><ChevronDown className="settings-item__chevron" width={18} height={18} /></span>
      </button>
      {open && view && <section className="settings-item-panel auto-update__panel" id="auto-update-panel" aria-label="Automatic updates">
        <AutomaticUpdatesForm view={view} save={save} chooseAgent={chooseAgent} />
        <p className="auto-update__saved" role="status">{error
          || (savedAt ? `Saved.${view.schedule.enabled ? next : ' Automatic updates are off.'}` : '')}</p>
      </section>}
    </div>
  )
}
