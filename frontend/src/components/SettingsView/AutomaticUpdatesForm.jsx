/** The choices inside the Automatic updates row: when to run. What happens on overlap, restart and container is fixed and only stated. */
import { Switch } from '@openai/apps-sdk-ui/components/Switch'
import { ordinal } from '../../lib/dateTimeFormat.js'
import { DAY_NAMES, deviceTimeZone } from '../../lib/platformAutoUpdate.js'

// Fixed for every automatic update, so it is stated rather than chosen.
const HANDLING = 'An agent fixes overlaps, restarts when no chat is working, container updates run too.'
const FREQUENCIES = [['daily', 'Daily'], ['weekly', 'Weekly'], ['monthly', 'Monthly']]
// One small control for the one-of-three frequency choice.
function Segmented({ label, name, value, options, onChange }) {
  return (
    <div className="auto-update__segments" role="radiogroup" aria-label={label}>
      {options.map(([option, text]) => (
        <label key={option}>
          <input type="radio" name={name} value={option} checked={value === option} onChange={() => onChange(option)} />
          {text}
        </label>
      ))}
    </div>
  )
}

function Days({ schedule, save }) {
  function toggle(day, on) {
    const days = on ? [...schedule.weekdays, day] : schedule.weekdays.filter(each => each !== day)
    if (days.length) save({ weekdays: [...new Set(days)].sort() })
  }
  return (
    <div className="auto-update__days" role="group" aria-label="On these days">
      {DAY_NAMES.map((name, day) => (
        <label key={name} title={name}>
          <input type="checkbox" aria-label={name} checked={schedule.weekdays.includes(day)} onChange={event => toggle(day, event.target.checked)} />
          {name.slice(0, 2)}
        </label>
      ))}
    </div>
  )
}

// How often spans the panel.
function Frequency({ schedule, save }) {
  return (
    <div className="auto-update__field">
      <span className="settings-field__label">How often</span>
      <Segmented label="How often" name="auto-update-frequency" value={schedule.frequency} options={FREQUENCIES}
        onChange={frequency => save({ frequency })} />
    </div>
  )
}

// One centred line reads as a sentence: "Every day at 03:00", "On Mo Tu … Su at 03:00", "1st of each month at 03:00".
// Every frequency is this one line, so switching never resizes the panel.
function When({ schedule, save }) {
  const word = text => <span className="auto-update__word">{text}</span>
  const day = (
    <select className="settings-input auto-update__day" aria-label="Day of the month" value={schedule.day_of_month}
      onChange={event => save({ day_of_month: Number(event.target.value) })}>
      {Array.from({ length: 31 }, (_, index) => <option key={index + 1} value={index + 1}>{ordinal(index + 1)}</option>)}
    </select>
  )
  const lead = {
    daily: word('Every day at'),
    weekly: <>{word('On')}<Days schedule={schedule} save={save} />{word('at')}</>,
    monthly: <>{day}{word('of each month at')}</>,
  }[schedule.frequency]
  return (
    <div className="auto-update__when">
      {lead}
      <input type="time" className="settings-input auto-update__time" aria-label="Time" value={schedule.time}
        onChange={event => event.target.value && save({ time: event.target.value })} />
      <small>{deviceTimeZone()}</small>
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
        <p className="auto-update__hint">{HANDLING}</p>
      </fieldset>
    </div>
  )
}
