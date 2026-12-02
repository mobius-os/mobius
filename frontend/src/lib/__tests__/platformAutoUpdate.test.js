import assert from 'node:assert/strict'
import test from 'node:test'
import { lastRunSummary, moreSummary, quietestHour, runTimeLabel, scheduleRule } from '../platformAutoUpdate.js'

const weekly = { enabled: true, frequency: 'weekly', weekdays: [6], day_of_month: 1, time: '03:00', timezone: 'Europe/Berlin' }

test('schedule rule reads as one plain sentence', () => {
  assert.equal(scheduleRule(weekly), 'Every Sunday at 03:00')
  assert.equal(scheduleRule({ ...weekly, weekdays: [0, 2, 6] }), 'Every Monday, Wednesday and Sunday at 03:00')
  assert.equal(scheduleRule({ ...weekly, frequency: 'daily' }), 'Every day at 03:00')
  assert.equal(scheduleRule({ ...weekly, frequency: 'monthly', day_of_month: 15 }), 'On the 15th of each month at 03:00')
  assert.equal(scheduleRule({ ...weekly, enabled: false }), 'Off. Möbius updates only when you press Update.')
})

test('run times show in the schedule time zone, not the viewer clock', () => {
  assert.equal(runTimeLabel('2026-12-06T02:00:00+00:00', 'Europe/Berlin'), 'Sun 6 Dec at 03:00')
  assert.equal(runTimeLabel('2026-12-06T02:00:00+00:00', 'UTC'), 'Sun 6 Dec at 02:00')
  assert.equal(runTimeLabel(null, 'UTC'), '')
})

test('last run shows the server wording with a tone for its dot', () => {
  const view = { schedule: weekly, last_run: { at: '2026-12-06T02:12:00+00:00', outcome: 'updated', tone: 'ok', text: 'Updated. Your local changes are kept.' } }
  assert.deepEqual(lastRunSummary(view), { tone: 'ok', when: 'Sun 6 Dec at 03:12', text: 'Updated. Your local changes are kept.' })
  assert.equal(lastRunSummary({ schedule: weekly }), null)
})

test('a waiting step is shown instead of the previous run', () => {
  const view = { schedule: weekly, last_run: { at: '2026-11-29T02:00:00+00:00', outcome: 'no_update', text: 'No update was available.' },
    pending: { stage: 'restart', since: '2026-12-06T02:05:00+00:00', text: 'Ready. Restarts when no chat is working.' } }
  assert.equal(lastRunSummary(view).text, 'Ready. Restarts when no chat is working.')
})

test('closed More settings sums up the three choices in one sentence', () => {
  assert.equal(moreSummary({ on_conflict: 'agent', restart: 'when_idle', container: 'ask' }),
    'An agent fixes overlaps, restarts when no chat is working, container updates wait for you.')
  assert.equal(moreSummary({ on_conflict: 'stop', restart: 'at_time', container: 'automatic' }),
    'Overlaps stop the update, restarts at the set time, container updates run too.')
})

test('quietest hour is the middle of the longest quiet stretch, across midnight', () => {
  const activity = [2, 0, 0, 0, 0, 0, 1, 0, 10, 20, 30, 25, 22, 28, 24, 20, 18, 15, 3, 2, 6, 6, 8, 4]
  assert.equal(quietestHour(activity), 3)
  const lateNight = Array(24).fill(5)
  for (const hour of [22, 23, 0, 1]) lateNight[hour] = 0
  assert.equal(quietestHour(lateNight), 0)
  assert.equal(quietestHour(null), 3)
})
