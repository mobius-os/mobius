/* Settings → Scheduled tasks: what installed apps run on their own, and when.
   Read-only; each app owns its own timing. One row here, the list on its page. */
import { Alert } from '@openai/apps-sdk-ui/components/Alert'
import { Clock } from '@openai/apps-sdk-ui/components/Icon'
import { appQueries } from '../../hooks/queries.js'
import { scheduleLine } from '../../lib/appSchedules.js'
import AppIcon from '../AppIcon.jsx'

function summaryOf({ data, isError }) {
  if (data) {
    const paused = data.filter(schedule => schedule.paused).length
    const count = data.length === 1 ? '1 app runs on a schedule' : `${data.length} apps run on a schedule`
    return data.length ? `${count}${paused ? ` · ${paused} paused` : ''}` : 'No app runs on a schedule'
  }
  return isError ? 'Could not check right now' : 'Checking…'
}

export default function ScheduledTasksSummary({ onOpen }) {
  const summary = summaryOf(appQueries.schedules.useQuery())
  return (
    <section className="settings-group" aria-labelledby="settings-scheduled-title">
      <div className="settings-group__head">
        <div className="settings-group__heading">
          <h2 className="settings-group__title" id="settings-scheduled-title">Scheduled tasks</h2>
          <p className="settings-group__desc">What your apps do on their own.</p>
        </div>
      </div>
      <div className="settings-list">
        {/* Opens its own page, so no arrow: arrows in Settings mean "expands here". */}
        <button type="button" className="settings-item" onClick={onOpen} aria-label={`Scheduled tasks: ${summary}`}>
          <span className="settings-item__icon" aria-hidden="true"><Clock width={18} height={18} /></span>
          <span className="settings-item__body">
            <span className="settings-item__title">App schedules</span>
            <span className="settings-item__sub">{summary}</span>
          </span>
        </button>
      </div>
    </section>
  )
}

export function ScheduledTasksPage() {
  const { data, isError, refetch } = appQueries.schedules.useQuery()
  const apps = appQueries.list.useQuery().data || []
  if (!data) {
    return isError
      ? <Alert color="danger" variant="soft" description="Could not load the schedules." actions={<button type="button" className="settings__btn settings__btn--outline settings__btn--sm" onClick={() => refetch()}>Retry</button>} />
      : <div className="settings__notice" role="status">Loading schedules…</div>
  }
  const ownerZone = Intl.DateTimeFormat().resolvedOptions().timeZone
  return (
    <section className="settings-group" aria-label="App schedules">
      {data.length === 0
        ? <p className="settings__subtext">No app runs on a schedule.</p>
        : (
          <ul className="settings-list settings-schedules">
            {data.map(schedule => (
              <li key={schedule.id} className="settings-item settings-item--icon-row">
                <AppIcon className="settings-schedules__icon" item={apps.find(app => app.id === schedule.id) || schedule} label={schedule.name} size={64} />
                <span className="settings-item__body">
                  <span className="settings-item__title">{schedule.name}</span>
                  <span className="settings-item__sub settings-item__sub--wrap">{scheduleLine(schedule, ownerZone)}</span>
                </span>
                {schedule.paused && <span className="settings-badge settings-badge--plain">Paused</span>}
              </li>
            ))}
          </ul>
        )}
      <p className="settings-group__foot">To change when something runs, open that app or ask in a chat.</p>
    </section>
  )
}
