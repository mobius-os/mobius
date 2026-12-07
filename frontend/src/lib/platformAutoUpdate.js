/** Plain-words labels for the automatic update row in Settings › Updates. */
import { ordinal } from './dateTimeFormat.js'

export const DAY_NAMES = ['Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday', 'Saturday', 'Sunday']

function joinNames(names) {
  if (names.length < 2) return names.join('')
  return `${names.slice(0, -1).join(', ')} and ${names.at(-1)}`
}

/** "Every Sunday at 03:00", "Every day at 03:00", "On the 1st of each month at 03:00". */
export function scheduleRule(schedule) {
  if (!schedule?.enabled) return 'Off. Möbius updates only when you press Update.'
  const at = `at ${schedule.time}`
  if (schedule.frequency === 'daily' || schedule.weekdays?.length === 7) return `Every day ${at}`
  if (schedule.frequency === 'monthly') return `On the ${ordinal(schedule.day_of_month)} of each month ${at}`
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

/** The "Last run" line: a tone for its dot and one sentence. The server words
    every outcome once, for this line and for its notification. */
export function lastRunSummary(view) {
  const step = view?.pending || view?.last_run
  if (!step) return null
  return { tone: step.tone || '', when: runTimeLabel(step.since || step.at, view.schedule?.timezone), text: step.text || '' }
}

/** One sentence for the closed More settings: what happens on overlap, restart and container. */
export function moreSummary(schedule) {
  return [
    schedule.on_conflict === 'agent' ? 'An agent fixes overlaps' : 'Overlaps stop the update',
    schedule.restart === 'when_idle' ? 'restarts when no chat is working' : 'restarts at the set time',
    schedule.container === 'ask' ? 'container updates wait for you' : 'container updates run too',
  ].join(', ') + '.'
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
