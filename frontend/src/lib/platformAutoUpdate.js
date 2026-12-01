/** Plain-words labels for the automatic update row in Settings › Updates. */

const DAY_NAMES = ['Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday', 'Saturday', 'Sunday']
export const DAY_SHORT = ['Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun']

function joinNames(names) {
  if (names.length < 2) return names.join('')
  return `${names.slice(0, -1).join(', ')} and ${names.at(-1)}`
}

/** "Every Sunday at 03:00", "Every day at 03:00", "On day 1 of each month at 03:00". */
export function scheduleRule(schedule) {
  if (!schedule?.enabled) return 'Off. Möbius updates only when you press Update.'
  const at = `at ${schedule.time}`
  if (schedule.frequency === 'daily' || schedule.weekdays?.length === 7) return `Every day ${at}`
  if (schedule.frequency === 'monthly') return `On day ${schedule.day_of_month} of each month ${at}`
  return `Every ${joinNames(schedule.weekdays.map(day => DAY_NAMES[day]))} ${at}`
}

/** "Sun 6 Dec at 03:00" in the schedule's own time zone. */
export function runTimeLabel(iso, timeZone) {
  if (!iso) return ''
  const date = new Date(iso)
  if (Number.isNaN(date.getTime())) return ''
  const part = options => new Intl.DateTimeFormat('en-GB', { timeZone, ...options }).format(date)
  return `${part({ weekday: 'short' })} ${part({ day: 'numeric', month: 'short' })} at ${part({ hour: '2-digit', minute: '2-digit', hourCycle: 'h23' })}`
}

const OUTCOMES = {
  no_update: { tone: '', text: 'No update was available.' },
  updated: { tone: 'ok', text: 'Updated. Your local changes are kept.' },
  agent_fixing: { tone: 'warn', text: 'The update overlaps your changes. An agent is merging them.' },
  stopped_overlap: { tone: 'warn', text: 'Stopped: the update overlaps your changes. Nothing changed.' },
  checks_failed: { tone: 'warn', text: 'Stopped: the update did not pass its checks. Nothing changed.' },
  needs_help: { tone: 'warn', text: 'Stopped: the update needs help. Nothing changed.' },
  container_ready: { tone: 'warn', text: 'Ready. It needs a new container: choose Finish update.' },
  container_started: { tone: '', text: 'Replacing the container.' },
  restart_postponed: { tone: 'warn', text: 'Ready. Chats were busy, so the restart waits for the next run.' },
  skipped_unfinished: { tone: 'warn', text: 'Skipped: another update is not finished yet.' },
  failed: { tone: 'warn', text: 'Failed. Nothing changed.' },
}

const PENDING = {
  restart: 'Ready. Restarts when no chat is working.',
  restarting: 'Restarting to finish the update.',
  agent: 'An agent is merging your changes into the update.',
  container: 'Replacing the container.',
}

/** The "Last run" line: a tone for its dot and one sentence. */
export function lastRunSummary(view) {
  const timeZone = view?.schedule?.timezone
  if (view?.pending) {
    return { tone: '', when: runTimeLabel(view.pending.since, timeZone), text: PENDING[view.pending.stage] || '' }
  }
  const run = view?.last_run
  if (!run) return null
  const outcome = OUTCOMES[run.outcome] || OUTCOMES.failed
  return { tone: outcome.tone, when: runTimeLabel(run.at, timeZone), text: outcome.text }
}

/** The hour with the longest run of quiet hours around it, for "Use my quietest hour". */
export function quietestHour(activity) {
  if (!Array.isArray(activity) || activity.length !== 24) return 3
  const floor = Math.min(...activity)
  let best = { start: 0, length: 0 }
  let start = -1
  for (let hour = 0; hour <= 48; hour += 1) {
    const quiet = hour < 48 && activity[hour % 24] === floor
    if (quiet && start < 0) start = hour
    if (!quiet && start >= 0) {
      if (hour - start > best.length) best = { start, length: Math.min(hour - start, 24) }
      start = -1
    }
  }
  return (best.start + Math.floor(best.length / 2)) % 24
}

/** This device's IANA time zone, saved with the schedule. */
export function deviceTimeZone() {
  try { return Intl.DateTimeFormat().resolvedOptions().timeZone || 'UTC' } catch { return 'UTC' }
}
