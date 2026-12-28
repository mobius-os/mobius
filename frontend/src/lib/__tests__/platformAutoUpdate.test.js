import assert from 'node:assert/strict'
import test from 'node:test'
import { lastRunSummary, runDateLabel, runOutcomeBrief, runTimeLabel, scheduleBrief, scheduleRule } from '../platformAutoUpdate.js'

const weekly = { enabled: true, frequency: 'weekly', weekday: 6, day_of_month: 1, time: '03:00', timezone: 'Europe/Berlin' }

test('schedule rule reads as one plain sentence', () => {
  assert.equal(scheduleRule(weekly), 'Every Sunday at 03:00')
  assert.equal(scheduleRule({ ...weekly, weekday: 2 }), 'Every Wednesday at 03:00')
  assert.equal(scheduleRule({ ...weekly, frequency: 'daily' }), 'Every day at 03:00')
  assert.equal(scheduleRule({ ...weekly, frequency: 'monthly', day_of_month: 15 }), 'On the 15th of each month at 03:00')
  assert.equal(scheduleRule({ ...weekly, enabled: false }), 'Off')
})

test('a schedule row states the rule in fewer words', () => {
  assert.equal(scheduleBrief(weekly), 'Sundays at 03:00')
  assert.equal(scheduleBrief({ ...weekly, frequency: 'daily' }), 'Daily at 03:00')
  assert.equal(scheduleBrief({ ...weekly, frequency: 'monthly', day_of_month: 15 }), 'Monthly on the 15th at 03:00')
  assert.equal(scheduleBrief({ ...weekly, enabled: false }), 'Off')
})

test('run times show in the schedule time zone, not the viewer clock', () => {
  assert.equal(runTimeLabel('2026-12-06T02:00:00+00:00', 'Europe/Berlin'), '6 Dec at 03:00')
  assert.equal(runTimeLabel('2026-12-06T02:00:00+00:00', 'UTC'), '6 Dec at 02:00')
  assert.equal(runTimeLabel(null, 'UTC'), '')
  assert.equal(runDateLabel('2026-12-05T23:30:00+00:00', 'Europe/Berlin'), '6 Dec')
})

test('last run shows the server wording with a tone for its dot', () => {
  const view = { schedule: weekly, last_run: { at: '2026-12-06T02:12:00+00:00', outcome: 'updated', tone: 'ok', text: 'Updated. Your local changes are kept.' } }
  assert.deepEqual(lastRunSummary(view), { tone: 'ok', when: '6 Dec at 03:12', text: 'Updated. Your local changes are kept.' })
  assert.equal(lastRunSummary({ schedule: weekly }), null)
})

test('a waiting step is shown instead of the previous run', () => {
  const view = { schedule: weekly, last_run: { at: '2026-11-29T02:00:00+00:00', outcome: 'no_update', text: 'No update was available.' },
    pending: { stage: 'restart', since: '2026-12-06T02:05:00+00:00', text: 'Ready. Restarts when no chat is working.' } }
  assert.equal(lastRunSummary(view).text, 'Ready. Restarts when no chat is working.')
})

test('failed runs read as a red dot, and the sentence shortens for one row', () => {
  const run = outcome => ({ schedule: weekly, last_run: { at: '2026-12-06T02:12:00+00:00', outcome, tone: 'warn', text: 'x' } })
  assert.equal(lastRunSummary(run('failed')).tone, 'bad')
  assert.equal(lastRunSummary(run('checks_failed')).tone, 'bad')
  assert.equal(lastRunSummary(run('needs_help')).tone, 'warn')
  assert.equal(runOutcomeBrief('Failed. Nothing changed.'), 'failed, nothing changed')
  assert.equal(runOutcomeBrief(''), '')
})
