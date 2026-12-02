/** The choices inside the Automatic updates row: when to run, and, behind More settings, what to do on overlap, restart and container. */
import { useState } from 'react'
import { ChevronDown } from '@openai/apps-sdk-ui/components/Icon'
import { Switch } from '@openai/apps-sdk-ui/components/Switch'
import { modelQueries } from '../../hooks/queries.js'
import { catalogProviders } from '../../lib/modelCatalog.js'
import { ordinal } from '../../lib/dateTimeFormat.js'
import { DAY_NAMES, deviceTimeZone, moreSummary, quietestHour } from '../../lib/platformAutoUpdate.js'

const FREQUENCIES = [['daily', 'Daily'], ['weekly', 'Weekly'], ['monthly', 'Monthly']]
// Each choice is a yes/no switch. Its line always says what happens now.
const SWITCHES = [
  { key: 'on_conflict', on: 'agent', off: 'stop', title: 'Let an agent fix overlaps',
    when: { agent: 'It merges your changes into the update on a copy.', stop: 'Off: the update stops and waits for you.' } },
  { key: 'restart', on: 'when_idle', off: 'at_time', title: 'Wait until no chat is working',
    when: { when_idle: 'Restarts when chats are idle, waiting up to 2 hours.', at_time: 'Off: restarts at the set time. Chats pause for about a minute.' } },
  { key: 'container', on: 'automatic', off: 'ask', title: 'Replace the container automatically',
    when: { automatic: 'Used when an update needs a new container. If your server cannot, the update waits for your review.', ask: 'Off: the update waits for your review.' } },
]
const pad = hour => String(hour).padStart(2, '0')
// Choosing here saves the agent for later runs; nothing starts now.
const SET_AGENT = {
  confirmLabel: 'Set update agent',
  notice: 'This agent fixes overlaps during automatic updates.',
}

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

// How often spans the panel; weekly adds its days underneath.
function Frequency({ schedule, save }) {
  return <>
    <div className="auto-update__field">
      <span className="settings-field__label">How often</span>
      <Segmented label="How often" name="auto-update-frequency" value={schedule.frequency} options={FREQUENCIES}
        onChange={frequency => save({ frequency })} />
    </div>
    {schedule.frequency === 'weekly' && <div className="auto-update__field">
      <span className="settings-field__label">On these days</span>
      <Days schedule={schedule} save={save} />
    </div>}
  </>
}

// One centred line reads as a sentence: "Every day at 03:00", "at 03:00", "1st of each month at 03:00".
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
    weekly: word('at'),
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

// The bars are a pointer shortcut; the time field stays the keyboard and
// screen-reader control, so the bars are hidden from assistive technology.
function QuietHours({ view, save }) {
  const { schedule, activity_by_hour: activity } = view
  if (activity?.length !== 24) return null
  const hour = Number(schedule.time.slice(0, 2))
  const pick = each => save({ time: `${pad(each)}:00` })
  const max = Math.max(1, ...activity)
  const quiet = Math.min(...activity)
  return (
    <div className="auto-update__field">
      <button type="button" className="settings-link auto-update__link" onClick={() => pick(quietestHour(activity))}>Use my quietest hour</button>
      <div className="auto-update__bars" aria-hidden="true">
        {activity.map((count, each) => (
          <button key={each} type="button" tabIndex={-1} onClick={() => pick(each)}
            className={each === hour ? 'is-selected' : count === quiet ? 'is-quiet' : ''}>
            <i style={{ height: `${Math.max(6, Math.round(count / max * 100))}%` }} />
          </button>
        ))}
      </div>
    </div>
  )
}

function Agent({ agent, save, chooseAgent }) {
  const registry = modelQueries.registry.useQuery().data
  const model = agent && catalogProviders(registry)[agent.provider]?.find(entry => entry.id === agent.model)
  async function change() {
    const choice = await chooseAgent(SET_AGENT)
    if (choice) save({ agent: choice })
  }
  return (
    <p className="auto-update__hint">
      Agent: {agent ? model?.label || agent.model : 'Your background agent'}
      {chooseAgent && <button type="button" className="settings-link auto-update__link" onClick={change}>Change</button>}
    </p>
  )
}

function MoreSettings({ schedule, save, chooseAgent }) {
  const [open, setOpen] = useState(false)
  return (
    <div className="auto-update__more">
      <button type="button" className="auto-update__more-toggle" aria-expanded={open} aria-controls="auto-update-more" onClick={() => setOpen(value => !value)}>
        <span><span className="settings-field__label">More settings</span><small>{moreSummary(schedule)}</small></span>
        <span className="auto-update__chevron" aria-hidden="true"><ChevronDown className="settings-item__chevron" width={18} height={18} /></span>
      </button>
      {open && <div className="auto-update__switches" id="auto-update-more">
        {SWITCHES.map(({ key, on, off, title, when }) => (
          <div key={key} className="auto-update__switch">
            <div className="settings-switch-row">
              <label htmlFor={`auto-update-${key}`}>
                <span className="settings-switch-row__title">{title}</span>
                <span className="settings-switch-row__sub">{when[schedule[key]]}</span>
              </label>
              <Switch className="settings-switch" id={`auto-update-${key}`} checked={schedule[key] === on}
                onCheckedChange={checked => save({ [key]: checked ? on : off })} />
            </div>
            {key === 'on_conflict' && schedule.on_conflict === 'agent' && <Agent agent={schedule.agent} save={save} chooseAgent={chooseAgent} />}
          </div>
        ))}
      </div>}
    </div>
  )
}

export default function AutomaticUpdatesForm({ view, save, chooseAgent }) {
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
        <QuietHours view={view} save={save} />
        <MoreSettings schedule={schedule} save={save} chooseAgent={chooseAgent} />
      </fieldset>
    </div>
  )
}
