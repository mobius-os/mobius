/** The Schedule panel's choices: on or off, how often, and one centred line with the day and time. */
import { Switch } from '@openai/apps-sdk-ui/components/Switch'
import '../ui/Switch.css'
import { ordinal } from '../../lib/dateTimeFormat.js'
import { DAY_NAMES } from '../../lib/platformAutoUpdate.js'

const FREQUENCIES = [['daily', 'Daily'], ['weekly', 'Weekly'], ['monthly', 'Monthly']]

function Frequency({ schedule, save }) {
  return (
    <div className="auto-update__segments" role="radiogroup" aria-label="How often">
      {FREQUENCIES.map(([option, text]) => (
        <label key={option}>
          <input type="radio" name="auto-update-frequency" value={option} checked={schedule.frequency === option}
            onChange={() => save({ frequency: option })} />
          {text}
        </label>
      ))}
    </div>
  )
}

function Weekday({ schedule, save }) {
  return (
    <div className="auto-update__days" role="radiogroup" aria-label="Day of the week">
      {DAY_NAMES.map((name, day) => (
        <label key={name} title={name}>
          <input type="radio" name="auto-update-weekday" aria-label={name} checked={schedule.weekday === day}
            onChange={() => save({ weekday: day })} />
          {name.slice(0, 2)}
        </label>
      ))}
    </div>
  )
}

function DayOfMonth({ schedule, save }) {
  return (
    <select className="auto-update__day" aria-label="Day of the month" value={schedule.day_of_month}
      onChange={event => save({ day_of_month: Number(event.target.value) })}>
      {Array.from({ length: 31 }, (_, index) => <option key={index + 1} value={index + 1}>{ordinal(index + 1)}</option>)}
    </select>
  )
}

// The whole pill opens the system time picker; typing still works where a
// browser has no picker.
function openPicker(event) {
  try { event.currentTarget.showPicker() } catch { /* typing is the fallback */ }
}

// "at 03:00", "Mo … Su at 03:00", "1st of each month at 03:00": one line for each frequency.
function When({ schedule, save }) {
  const word = text => <span className="auto-update__word">{text}</span>
  const lead = {
    daily: null,
    weekly: <Weekday schedule={schedule} save={save} />,
    monthly: <><DayOfMonth schedule={schedule} save={save} />{word('of each month')}</>,
  }[schedule.frequency]
  return (
    <div className="auto-update__when">
      {lead}{word('at')}
      <input type="time" className="auto-update__time" aria-label="Time" value={schedule.time} onClick={openPicker}
        onChange={event => event.target.value && save({ time: event.target.value })} />
    </div>
  )
}

export default function AutomaticUpdatesForm({ view, save }) {
  const { schedule } = view
  return (
    <div className="auto-update__form">
      <div className="settings-switch-row">
        <label htmlFor="auto-update-on" className="settings-switch-row__title">Update Möbius automatically</label>
        <Switch className="settings-switch" id="auto-update-on" checked={schedule.enabled}
          onCheckedChange={enabled => save({ enabled })} />
      </div>
      <fieldset className="auto-update__fields" disabled={!schedule.enabled}>
        <legend className="auto-update__hidden">Schedule</legend>
        <Frequency schedule={schedule} save={save} />
        <When schedule={schedule} save={save} />
      </fieldset>
    </div>
  )
}
