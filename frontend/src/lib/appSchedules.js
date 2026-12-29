// Plain words for the recurring jobs installed apps declare (GET /api/apps/schedules).

const DAYS = ['Sunday', 'Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday', 'Saturday']

function clockTime(minute, hour) {
  if (!/^\d+$/.test(minute) || !/^\d+$/.test(hour) || Number(minute) > 59 || Number(hour) > 23) return null
  return `${hour.padStart(2, '0')}:${minute.padStart(2, '0')}`
}

// The step of a `*` or `*/N` field, only when its runs are evenly spaced. Cron
// restarts a step at the top of its field (`0 */5 * * *` runs at 20:00, then
// 00:00), so only steps that divide the field's period are uniform.
function uniformStep(field, period) {
  if (field === '*') return 1
  const step = Number(/^\*\/(\d+)$/.exec(field)?.[1] || 0)
  return step > 0 && step < period && period % step === 0 ? step : null
}

/** `{ text, wallClock }` for a five-field cron line; unusual shapes stay raw.
 *  `wallClock` marks a time of day, which only means something with a zone. */
export function describeCron(expression) {
  const raw = String(expression || '').trim()
  const [minute, hour, day, month, weekday, ...extra] = raw.split(/\s+/)
  if (weekday === undefined || extra.length || day !== '*' || month !== '*') {
    return { text: `Custom: ${raw}`, wallClock: true }
  }
  const everyMinutes = uniformStep(minute, 60)
  if (hour === '*' && weekday === '*' && everyMinutes) {
    return { text: everyMinutes === 1 ? 'Every minute' : `Every ${everyMinutes} minutes`, wallClock: false }
  }
  const everyHours = uniformStep(hour, 24)
  if (weekday === '*' && everyHours && /^\d+$/.test(minute) && Number(minute) < 60) {
    return { text: everyHours === 1 ? 'Every hour' : `Every ${everyHours} hours`, wallClock: false }
  }
  const time = clockTime(minute, hour)
  if (time && weekday === '*') return { text: `Daily at ${time}`, wallClock: true }
  if (time && /^[0-7]$/.test(weekday)) {
    return { text: `${DAYS[Number(weekday) % 7]}s at ${time}`, wallClock: true }
  }
  return { text: `Custom: ${raw}`, wallClock: true }
}

/** When one app's job runs. A schedule with its own zone is served as an
 *  every-minute check; its real cadence is `zone_cron` in `timezone`. */
export function scheduleLine(schedule, ownerZone) {
  const zoned = Boolean(schedule.zone_cron && schedule.timezone)
  const { text, wallClock } = describeCron(zoned ? schedule.zone_cron : schedule.cron)
  const zone = zoned ? schedule.timezone : schedule.server_timezone
  return wallClock && zone && zone !== ownerZone ? `${text} (${zone.replaceAll('_', ' ')})` : text
}
