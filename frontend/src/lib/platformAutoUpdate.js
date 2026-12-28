/** Plain-words labels for the automatic update row in Settings › Updates. */
import { ordinal } from './dateTimeFormat.js'

export const DAY_NAMES = ['Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday', 'Saturday', 'Sunday']

/** The server stores only a full HH:mm time, even while updates are off. */
export function isScheduleTime(time) {
  return /^(?:[01]\d|2[0-3]):[0-5]\d$/.test(time || '')
}

/** "Every Sunday at 03:00", "Every day at 03:00", "On the 1st of each month at 03:00"; "Off" while turned off. */
export function scheduleRule(schedule) {
  if (!schedule?.enabled) return 'Off'
  const at = `at ${schedule.time}`
  if (schedule.frequency === 'daily') return `Every day ${at}`
  if (schedule.frequency === 'monthly') return `On the ${ordinal(schedule.day_of_month)} of each month ${at}`
  return `Every ${DAY_NAMES[schedule.weekday]} ${at}`
}

/** The same rule, short enough to share a row's line with the next run. */
export function scheduleBrief(schedule) {
  if (!schedule?.enabled) return 'Off'
  const at = `at ${schedule.time}`
  if (schedule.frequency === 'daily') return `Daily ${at}`
  if (schedule.frequency === 'monthly') return `Monthly on the ${ordinal(schedule.day_of_month)} ${at}`
  return `${DAY_NAMES[schedule.weekday]}s ${at}`
}

function zonedPart(date, timeZone, options) {
  return new Intl.DateTimeFormat('en-GB', { timeZone, ...options }).format(date)
}

/** "6 Dec" in the schedule's own time zone. */
export function runDateLabel(iso, timeZone) {
  const date = iso ? new Date(iso) : null
  if (!date || Number.isNaN(date.getTime())) return ''
  return zonedPart(date, timeZone, { day: 'numeric', month: 'short' })
}

/** "6 Dec at 03:00" in the schedule's own time zone. */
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
  const tone = FAILED_OUTCOMES.has(step.outcome) ? 'bad' : step.tone || ''
  return { tone, when: runTimeLabel(step.since || step.at, view.schedule?.timezone), text: step.text || '' }
}

/** Runs that ended without applying the update: their dot is red, not amber. */
const FAILED_OUTCOMES = new Set(['failed', 'checks_failed'])

/** The server's sentence, shortened for a one-line row:
    "Failed. Nothing changed." -> "failed, nothing changed". */
export function runOutcomeBrief(text) {
  const brief = String(text || '').trim().replace(/\.\s+(\p{Lu})/gu, (_, c) => `, ${c.toLowerCase()}`).replace(/\.$/, '')
  return brief.charAt(0).toLowerCase() + brief.slice(1)
}

/** This device's IANA time zone, saved with the schedule. */
export function deviceTimeZone() {
  try { return Intl.DateTimeFormat().resolvedOptions().timeZone || 'UTC' } catch { return 'UTC' }
}
