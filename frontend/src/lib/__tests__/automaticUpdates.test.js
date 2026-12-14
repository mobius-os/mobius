import test from 'node:test'
import assert from 'node:assert/strict'
import { registerHooks } from 'node:module'
import { createElement } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'

const schedule = { enabled: true, frequency: 'weekly', weekday: 6, day_of_month: 31, time: '03:00', timezone: 'Pacific/Auckland' }
const controller = {
  view: { schedule, next_run: '2026-12-19T14:00:00Z', last_run: { at: '2026-12-12T14:00:00Z', text: 'No update was available.' } },
  draft: null, dirty: false, saving: false, loading: false, loadError: '', error: '',
}
globalThis.__automaticUpdatesView = controller
globalThis.__automaticUpdatesSwitch = ({ id, checked, disabled }) => createElement('input', { id, type: 'checkbox', role: 'switch', checked, disabled, readOnly: true })
const boundary = registerHooks({ resolve(specifier, context, nextResolve) {
  if (context.parentURL?.endsWith('/SettingsView/AutomaticUpdatesRows.jsx') && specifier === './useAutomaticUpdates.js') return {
    url: 'data:text/javascript,const controller=globalThis.__automaticUpdatesView;export default () => controller', shortCircuit: true,
  }
  if (specifier === '@openai/apps-sdk-ui/components/Switch') return {
    url: 'data:text/javascript,export const Switch=globalThis.__automaticUpdatesSwitch', shortCircuit: true,
  }
  return nextResolve(specifier, context)
} })
const { default: AutomaticUpdatesRows } = await import('../../components/SettingsView/AutomaticUpdatesRows.jsx')
const { default: AutomaticUpdatesForm } = await import('../../components/SettingsView/AutomaticUpdatesForm.jsx')
boundary.deregister()
delete globalThis.__automaticUpdatesView
delete globalThis.__automaticUpdatesSwitch
const form = overrides => renderToStaticMarkup(createElement(AutomaticUpdatesForm, { schedule, dirty: true, ...overrides }))

test('Automatic updates is one coherent subgroup, with separate schedule, next and last metadata', () => {
  const html = renderToStaticMarkup(createElement(AutomaticUpdatesRows, { active: true }))
  assert.match(html, /^<section class="platform-updates__group auto-update__group" aria-label="Automatic updates">/)
  assert.match(html, /<h3[^>]*>Automatic updates<\/h3>/)
  assert.match(html, /<dt>Schedule<\/dt><dd>Every Sunday at 03:00<\/dd>/)
  assert.match(html, /<dt>Next run<\/dt><dd><span>Sun 20 Dec at 03:00<\/span><\/dd>/)
  assert.match(html, /<dt>Last run<\/dt><dd><span[^>]*>Sun 13 Dec at 03:00\. No update was available\.<\/span><\/dd>/)
  assert.match(html, />Edit schedule<\/button>/)
  assert.doesNotMatch(html, /<hr/)
  assert.equal((html.match(/<section/g) || []).length, 1)
})

test('the sheet retains a labelled native auto popover and native close invoker', () => {
  const html = renderToStaticMarkup(createElement(AutomaticUpdatesRows, { active: true }))
  assert.match(html, /popover="auto" role="dialog"[^>]*aria-labelledby="([^"]+)"/)
  const titleId = html.match(/aria-labelledby="([^"]+)"/)[1]
  assert.ok(html.includes(`<h2 id="${titleId}">Update schedule</h2>`))
  // Client React never writes autofocus; opening moves focus to Close instead (browser-tested).
  assert.match(html, /popoverTargetAction="hide">Close<\/button>/)
  assert.match(html, /aria-label="Dismiss update schedule"/)
  assert.doesNotMatch(html, /aria-modal="true"/)
})

test('weekly controls have distinct enable, frequency, weekday and time groups with seven native radios', () => {
  const html = form()
  assert.match(html, />Enable automatic updates<\/label>/)
  assert.match(html, /<legend>Frequency<\/legend>/)
  assert.match(html, /<legend>Day of the week<\/legend>/)
  assert.match(html, /<legend>Time<\/legend>/)
  assert.equal((html.match(/type="radio"/g) || []).length, 10)
  for (const day of ['Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday', 'Saturday', 'Sunday']) assert.ok(html.includes(`aria-label="${day}"`))
  assert.match(html, /type="time" required=""[^>]*aria-label="Time"/)
  assert.match(html, /Time zone: Pacific\/Auckland/)
  assert.match(html, /role="status">Every Sunday at 03:00<\/p>/)
  assert.match(html, /type="submit"[^>]*>Save schedule<\/button>/)
})

test('daily and monthly layouts retain time and supply the correct human-readable summary', () => {
  const daily = form({ schedule: { ...schedule, frequency: 'daily' } })
  assert.doesNotMatch(daily, /<legend>Day of the week|<select/)
  assert.match(daily, />Every day at 03:00<\/p>/)
  const monthly = form({ schedule: { ...schedule, frequency: 'monthly' } })
  assert.match(monthly, /<legend>Day of the month<\/legend>/)
  assert.equal((monthly.match(/<option /g) || []).length, 31)
  assert.match(monthly, /value="31" selected="">31st<\/option>/)
  assert.match(monthly, />On the 31st of each month at 03:00<\/p>/)
  assert.match(monthly, /shorter months, updates run on the last day/)
})

test('saving disables the switch, schedule choices and submit; unchanged drafts cannot submit', () => {
  const html = form({ saving: true })
  assert.match(html, /aria-busy="true"/)
  assert.match(html, /role="switch" disabled=""/)
  assert.equal((html.match(/<fieldset[^>]*disabled=""/g) || []).length, 3)
  assert.match(html, /type="submit"[^>]*disabled="">Saving schedule…<\/button>/)
  assert.match(form({ dirty: false }), /type="submit"[^>]*disabled="">Save schedule<\/button>/)
})

test('disabled schedules can be saved while invalid enabled times explain why Save is unavailable', () => {
  const off = form({ schedule: { ...schedule, enabled: false } })
  assert.equal((off.match(/<fieldset[^>]*disabled=""/g) || []).length, 3)
  assert.match(off, /role="status">Off<\/p>/)
  assert.match(off, /type="submit" class="[^"]+">Save schedule/)
  const invalid = form({ schedule: { ...schedule, time: '' } })
  assert.match(invalid, /aria-invalid="true"/)
  assert.match(invalid, /Choose a valid time before saving/)
  assert.match(invalid, /type="submit"[^>]*disabled=""/)
})

test('save errors are announced beside retained choices and an explicit retry action', () => {
  const html = form({ error: 'Offline', schedule: { ...schedule, time: '05:15' } })
  assert.match(html, /role="alert">Offline Your changes are kept; try Save schedule again/)
  assert.match(html, /value="05:15"/)
  assert.match(html, /type="submit" class="[^"]+">Save schedule/)
})


test('missing schedules disable editing, distinguish loading from failure, and expose an explicit load retry', () => {
  const previous = { ...controller }
  try {
    Object.assign(controller, { view: null, loadError: '', loading: true })
    const loading = renderToStaticMarkup(createElement(AutomaticUpdatesRows, { active: true }))
    assert.match(loading, /<button[^>]*disabled=""[^>]*>Edit schedule<\/button>/)
    assert.equal((loading.match(/Checking…/g) || []).length, 3)
    Object.assign(controller, { loadError: 'Could not refresh the schedule. Try again.', loading: false })
    const failed = renderToStaticMarkup(createElement(AutomaticUpdatesRows, { active: true }))
    assert.equal((failed.match(/Unavailable/g) || []).length, 3)
    assert.match(failed, /role="alert">Could not refresh the schedule/)
    assert.match(failed, />Retry schedule<\/button>/)
  } finally { Object.assign(controller, previous) }
})
