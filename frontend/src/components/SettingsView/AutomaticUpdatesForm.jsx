/** Native schedule choices edit a local draft; only the submit button saves. */
import { useId } from 'react'
import { Switch } from '@openai/apps-sdk-ui/components/Switch'
import '../ui/Switch.css'
import { ordinal } from '../../lib/dateTimeFormat.js'
import { DAY_NAMES, isScheduleTime, scheduleRule } from '../../lib/platformAutoUpdate.js'

const FREQUENCIES = [['daily', 'Daily'], ['weekly', 'Weekly'], ['monthly', 'Monthly']]

function Frequency({ schedule, change, name }) {
  return <div className="auto-update__segments">
    {FREQUENCIES.map(([option, text]) => <label key={option}>
      <input type="radio" name={name} value={option} checked={schedule.frequency === option}
        onChange={() => change({ frequency: option })} />
      {text}
    </label>)}
  </div>
}

function Weekday({ schedule, change, name }) {
  return <div className="auto-update__days">
    {DAY_NAMES.map((dayName, day) => <label key={dayName} title={dayName}>
      <input type="radio" name={name} aria-label={dayName} value={day} checked={schedule.weekday === day}
        onChange={() => change({ weekday: day })} />
      <span aria-hidden="true">{dayName.slice(0, 2)}</span>
    </label>)}
  </div>
}

function openPicker(event) {
  try { event.currentTarget.showPicker() } catch { /* typing is the fallback */ }
}

export default function AutomaticUpdatesForm({ schedule, change, save, done, saving, dirty, error }) {
  const id = useId()
  // Turning updates off restores the saved time (useAutomaticUpdates), so a
  // valid time is required either way: the server rejects an empty one.
  const validTime = isScheduleTime(schedule.time)
  const valid = validTime
  return <form className="auto-update__form" aria-busy={saving} onSubmit={event => {
    event.preventDefault()
    if (!saving && dirty && valid) save()
  }}>
    <div className="settings-switch-row auto-update__enable">
      <label htmlFor={`${id}-on`} className="settings-switch-row__title">Enable automatic updates</label>
      <Switch className="settings-switch" id={`${id}-on`} checked={schedule.enabled} disabled={saving}
        onCheckedChange={enabled => change({ enabled })} />
    </div>
    <fieldset className="auto-update__fields" disabled={saving || !schedule.enabled}>
      <legend>Frequency</legend>
      <Frequency schedule={schedule} change={change} name={`${id}-frequency`} />
    </fieldset>
    {schedule.frequency === 'weekly' && <fieldset className="auto-update__fields" disabled={saving || !schedule.enabled}>
      <legend>Day of the week</legend>
      <Weekday schedule={schedule} change={change} name={`${id}-weekday`} />
    </fieldset>}
    {schedule.frequency === 'monthly' && <fieldset className="auto-update__fields" disabled={saving || !schedule.enabled}>
      <legend>Day of the month</legend>
      <select className="auto-update__day" aria-label="Day of the month" value={schedule.day_of_month}
        onChange={event => change({ day_of_month: Number(event.target.value) })}>
        {Array.from({ length: 31 }, (_, index) => <option key={index + 1} value={index + 1}>{ordinal(index + 1)}</option>)}
      </select>
      <p className="auto-update__hint">In shorter months, updates run on the last day.</p>
    </fieldset>}
    <fieldset className="auto-update__fields" disabled={saving || !schedule.enabled}>
      <legend>Time</legend>
      <input type="time" required={schedule.enabled} className="auto-update__time" aria-label="Time" value={schedule.time}
        aria-invalid={schedule.enabled && !validTime} aria-describedby={`${id}-timezone`}
        onClick={openPicker} onChange={event => change({ time: event.target.value })} />
      <p id={`${id}-timezone`} className="auto-update__hint">Time zone: {schedule.timezone}</p>
    </fieldset>
    <p className="auto-update__summary" role="status">{valid ? scheduleRule(schedule) : 'Choose a valid time before saving.'}</p>
    {error && <p className="auto-update__error" role="alert">{error}{dirty ? ' Your changes are kept; try Save schedule again.' : ''}</p>}
    <div className="auto-update__footer">
      {/* A notice with nothing left to save (the schedule elsewhere already has
          these choices) ends with Done, never a Save button that cannot be pressed. */}
      {error && !dirty && !saving && done
        ? <button type="button" className="settings__btn auto-update__save" onClick={done}>Done</button>
        : <button type="submit" className="settings__btn auto-update__save" disabled={saving || !dirty || !valid}>
          {saving ? 'Saving schedule…' : 'Save schedule'}
        </button>}
    </div>
  </form>
}
