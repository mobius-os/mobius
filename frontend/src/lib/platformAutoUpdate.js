/** Plain-words labels for the automatic update row in Settings › Updates. */
import { ordinal } from './dateTimeFormat.js'

export const DAY_NAMES = ['Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday', 'Saturday', 'Sunday']

/** "Every Sunday at 03:00", "Every day at 03:00", "On the 1st of each month at 03:00"; "Off" while turned off. */
export function scheduleRule(schedule) {
  if (!schedule?.enabled) return 'Off'
  const at = `at ${schedule.time}`
  if (schedule.frequency === 'daily') return `Every day ${at}`
  if (schedule.frequency === 'monthly') return `On the ${ordinal(schedule.day_of_month)} of each month ${at}`
  return `Every ${DAY_NAMES[schedule.weekday]} ${at}`
}

function zonedPart(date, timeZone, options) {
  return new Intl.DateTimeFormat('en-GB', { timeZone, ...options }).format(date)
}

/** "Sun 6 Dec" in the schedule's own time zone. */
export function runDateLabel(iso, timeZone) {
  const date = iso ? new Date(iso) : null
  if (!date || Number.isNaN(date.getTime())) return ''
  return `${zonedPart(date, timeZone, { weekday: 'short' })} ${zonedPart(date, timeZone, { day: 'numeric', month: 'short' })}`
}

/** "Sun 6 Dec at 03:00" in the schedule's own time zone. */
export function runTimeLabel(iso, timeZone) {
  const day = runDateLabel(iso, timeZone)
  if (!day) return ''
  return `${day} at ${zonedPart(new Date(iso), timeZone, { hour: '2-digit', minute: '2-digit', hourCycle: 'h23' })}`
}

/** The "Last run" line: a tone for its dot and one sentence. The server words
    every outcome once, for this line and for its notification. */
export function lastRunSummary(view) {
  const step = view?.pending || view?.last_run
  if (!step) return null
  return { tone: step.tone || '', when: runTimeLabel(step.since || step.at, view.schedule?.timezone), text: step.text || '' }
}

/** This device's IANA time zone, saved with the schedule. */
export function deviceTimeZone() {
  try { return Intl.DateTimeFormat().resolvedOptions().timeZone || 'UTC' } catch { return 'UTC' }
}
