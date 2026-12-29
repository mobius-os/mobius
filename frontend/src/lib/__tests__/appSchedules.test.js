import assert from 'node:assert/strict'
import test from 'node:test'
import { describeCron, scheduleLine } from '../appSchedules.js'

const text = expression => describeCron(expression).text

test('common schedules read as plain words', () => {
  assert.equal(text('* * * * *'), 'Every minute')
  assert.equal(text('*/15 * * * *'), 'Every 15 minutes')
  assert.equal(text('5 * * * *'), 'Every hour')
  assert.equal(text('0 */6 * * *'), 'Every 6 hours')
  assert.equal(text('0 9 * * *'), 'Daily at 09:00')
  assert.equal(text('30 18 * * 1'), 'Mondays at 18:30')
  assert.equal(text('0 8 * * 7'), 'Sundays at 08:00')
})

test('an interval is only claimed when its runs stay evenly spaced', () => {
  for (const uneven of ['0 */5 * * *', '*/7 * * * *', '*/45 * * * *', '*/0 * * * *', '0 9 1 * *', '75 9 * * *', '0 25 * * *', '0 9 * * 1-5']) {
    assert.equal(text(uneven), `Custom: ${uneven}`)
  }
})

test('a time of day names its zone only when it is not the owner\'s', () => {
  const daily = { cron: '* * * * *', zone_cron: '30 5 * * *', timezone: 'Europe/London', server_timezone: 'Etc/UTC' }
  assert.equal(scheduleLine(daily, 'Europe/London'), 'Daily at 05:30')
  assert.equal(scheduleLine(daily, 'America/New_York'), 'Daily at 05:30 (Europe/London)')
  assert.equal(scheduleLine({ cron: '0 4 * * *', server_timezone: 'Etc/UTC' }, 'Europe/London'), 'Daily at 04:00 (Etc/UTC)')
  assert.equal(scheduleLine({ cron: '*/5 * * * *', server_timezone: 'Etc/UTC' }, 'Europe/London'), 'Every 5 minutes')
})
