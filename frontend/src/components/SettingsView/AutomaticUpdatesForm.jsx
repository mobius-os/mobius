/** The choices inside the Automatic updates row: when to run, and what to do on overlap, restart and container. */
import { Switch } from '@openai/apps-sdk-ui/components/Switch'
import { modelQueries } from '../../hooks/queries.js'
import { catalogProviders } from '../../lib/modelCatalog.js'
import { DAY_SHORT, deviceTimeZone, quietestHour } from '../../lib/platformAutoUpdate.js'

const FREQUENCIES = [['daily', 'Daily'], ['weekly', 'Weekly'], ['monthly', 'Monthly']]
const pad = hour => String(hour).padStart(2, '0')

function Choice({ name, value, current, title, sub, onPick }) {
  return (
    <label className="auto-update__choice">
      <input type="radio" name={name} value={value} checked={current === value} onChange={() => onPick(value)} />
      <span><span>{title}</span><small>{sub}</small></span>
    </label>
  )
}

function ChoiceGroup({ id, label, children }) {
  return (
    <div className="auto-update__field">
      <span className="settings-field__label" id={id}>{label}</span>
      <div className="auto-update__choices" role="radiogroup" aria-labelledby={id}>{children}</div>
    </div>
  )
}

function Frequency({ schedule, save }) {
  return (
    <div className="auto-update__field">
      <span className="settings-field__label" id="auto-update-often">How often</span>
      <div className="auto-update__segments" role="radiogroup" aria-labelledby="auto-update-often">
        {FREQUENCIES.map(([value, label]) => (
          <label key={value}>
            <input type="radio" name="auto-update-frequency" value={value}
              checked={schedule.frequency === value} onChange={() => save({ frequency: value })} />
            {label}
          </label>
        ))}
      </div>
    </div>
  )
}

function Days({ schedule, save }) {
  function toggle(day, on) {
    const days = on ? [...schedule.weekdays, day] : schedule.weekdays.filter(each => each !== day)
    if (days.length) save({ weekdays: [...new Set(days)].sort() })
  }
  return (
    <div className="auto-update__field">
      <span className="settings-field__label" id="auto-update-days">On these days</span>
      <div className="auto-update__days" role="group" aria-labelledby="auto-update-days">
        {DAY_SHORT.map((label, day) => (
          <label key={label}>
            <input type="checkbox" checked={schedule.weekdays.includes(day)} onChange={event => toggle(day, event.target.checked)} />
            {label}
          </label>
        ))}
      </div>
    </div>
  )
}

function DayOfMonth({ schedule, save }) {
  return (
    <div className="auto-update__field">
      <label className="settings-field__label" htmlFor="auto-update-dom">Day of the month</label>
      <select id="auto-update-dom" className="settings-input auto-update__narrow" value={schedule.day_of_month}
        onChange={event => save({ day_of_month: Number(event.target.value) })}>
        {Array.from({ length: 28 }, (_, index) => <option key={index + 1}>{index + 1}</option>)}
      </select>
    </div>
  )
}

// The bars are a pointer shortcut; the time field stays the keyboard and
// screen-reader control, so the bars are hidden from assistive technology.
function HourBars({ activity, hour, onPick }) {
  const max = Math.max(1, ...activity)
  const quiet = Math.min(...activity)
  return (
    <div className="auto-update__bars" aria-hidden="true">
      {activity.map((count, each) => (
        <button key={each} type="button" tabIndex={-1} onClick={() => onPick(each)}
          className={each === hour ? 'is-selected' : count === quiet ? 'is-quiet' : ''}>
          <i style={{ height: `${Math.max(6, Math.round(count / max * 100))}%` }} />
        </button>
      ))}
    </div>
  )
}

function Time({ view, save }) {
  const { schedule, activity_by_hour: activity } = view
  const hour = Number(schedule.time.slice(0, 2))
  const pick = each => save({ time: `${pad(each)}:00` })
  return (
    <div className="auto-update__field">
      <label className="settings-field__label" htmlFor="auto-update-time">Time</label>
      <div className="auto-update__time">
        <input id="auto-update-time" type="time" className="settings-input auto-update__narrow" value={schedule.time}
          onChange={event => event.target.value && save({ time: event.target.value })} />
        <small>{deviceTimeZone()}, your time zone</small>
      </div>
      {activity?.length === 24 && <>
        <HourBars activity={activity} hour={hour} onPick={pick} />
        <div className="auto-update__axis" aria-hidden="true"><span>00</span><span>06</span><span>12</span><span>18</span><span>23</span></div>
        <div className="auto-update__bars-caption">
          <span>Your chats by hour. Green is quiet.</span>
          <button type="button" className="settings-link auto-update__link" onClick={() => pick(quietestHour(activity))}>Use my quietest hour</button>
        </div>
      </>}
    </div>
  )
}

function agentLabel(registry, agent) {
  if (!agent) return 'Your background agent'
  const model = catalogProviders(registry)[agent.provider]?.find(entry => entry.id === agent.model)
  return model?.label || agent.model
}

function Agent({ schedule, save, chooseAgent }) {
  const registry = modelQueries.registry.useQuery().data
  async function change() {
    const agent = await chooseAgent()
    if (agent) save({ agent })
  }
  return (
    <p className="auto-update__agent">
      <span>Agent: {agentLabel(registry, schedule.agent)}</span>
      {chooseAgent && <button type="button" className="settings-link auto-update__link" onClick={change}>Change</button>}
    </p>
  )
}

export default function AutomaticUpdatesForm({ view, save, chooseAgent }) {
  const { schedule } = view
  return (
    <div className="auto-update__form">
      <div className="settings-switch-row">
        <label htmlFor="auto-update-on">
          <span className="settings-switch-row__title">Update Möbius automatically</span>
          <span className="settings-switch-row__sub">Your local changes are always kept.</span>
        </label>
        <Switch className="settings-switch" id="auto-update-on" checked={schedule.enabled}
          onCheckedChange={enabled => save({ enabled })} />
      </div>
      <fieldset className="auto-update__fields" disabled={!schedule.enabled}>
        <legend className="auto-update__hidden">Schedule</legend>
        <Frequency schedule={schedule} save={save} />
        {schedule.frequency === 'weekly' && <Days schedule={schedule} save={save} />}
        {schedule.frequency === 'monthly' && <DayOfMonth schedule={schedule} save={save} />}
        <Time view={view} save={save} />
        <ChoiceGroup id="auto-update-overlap" label="If the update overlaps your local changes">
          <Choice name="auto-update-overlap" value="agent" current={schedule.on_conflict} onPick={on_conflict => save({ on_conflict })}
            title="Let an agent fix it" sub="It works on a copy. Nothing changes if it cannot fix it." />
          <Choice name="auto-update-overlap" value="stop" current={schedule.on_conflict} onPick={on_conflict => save({ on_conflict })}
            title="Stop and tell me" sub="The update waits in this card for you." />
        </ChoiceGroup>
        {schedule.on_conflict === 'agent' && <Agent schedule={schedule} save={save} chooseAgent={chooseAgent} />}
        <ChoiceGroup id="auto-update-restart" label="Restart">
          <Choice name="auto-update-restart" value="when_idle" current={schedule.restart} onPick={restart => save({ restart })}
            title="When no chat is working" sub="Waits up to 2 hours. If chats are still busy, it tries at the next run." />
          <Choice name="auto-update-restart" value="at_time" current={schedule.restart} onPick={restart => save({ restart })}
            title="At the set time" sub="Running chats pause for about a minute." />
        </ChoiceGroup>
        <ChoiceGroup id="auto-update-container" label="If the update needs a new container">
          <Choice name="auto-update-container" value="ask" current={schedule.container} onPick={container => save({ container })}
            title="Prepare it, and I press Finish" sub="You get a notification when it is ready." />
          <Choice name="auto-update-container" value="automatic" current={schedule.container} onPick={container => save({ container })}
            title="Finish it automatically" sub="Only if your server allows container replacement." />
        </ChoiceGroup>
      </fieldset>
    </div>
  )
}
