/** Settings › Customization's "Let the agent change Möbius itself" row: its
 * state line, the confirmation turning it on asks for, and the row itself. */
import { after, test } from 'node:test'
import assert from 'node:assert/strict'
import { createElement } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { createSsrRenderServer } from './ssrRenderServer.mjs'
import { chooseEditMode, EDIT_MODE_CONFIRM, EDIT_MODE_TITLE, editModeLine } from '../agentEditMode.js'

test('the row says whether the agent may change Möbius, and asks first while off', () => {
  assert.equal(editModeLine(true), 'On. The agent may change Möbius’s own code. Changes show in Updates › Version.')
  assert.equal(editModeLine(false), 'Off. The agent asks you first when a task needs it.')
  assert.equal(editModeLine(undefined), 'Checking…')
  assert.equal(editModeLine(undefined, { loadError: true }), 'Unavailable')
})

test('turning it on saves only after the owner confirms what it allows', async () => {
  const saved = []
  const save = async value => { saved.push(value); return { agent_may_change_mobius: value } }
  let asked = 0
  const cancelled = await chooseEditMode(true, { confirm: async () => { asked += 1; return false }, save })
  assert.equal(cancelled, null)
  assert.deepEqual(saved, [])
  const confirmed = await chooseEditMode(true, { confirm: async () => { asked += 1; return true }, save })
  assert.deepEqual(confirmed, { agent_may_change_mobius: true })
  assert.deepEqual(saved, [true])
  assert.equal(asked, 2)
})

test('turning it off needs no confirmation', async () => {
  const saved = []
  const result = await chooseEditMode(false, {
    confirm: async () => assert.fail('turning off never asks'),
    save: async value => { saved.push(value); return { agent_may_change_mobius: value } },
  })
  assert.deepEqual(result, { agent_may_change_mobius: false })
  assert.deepEqual(saved, [false])
})

test('the confirmation lists in plain words what turning it on allows, and how to go back', () => {
  assert.equal(EDIT_MODE_CONFIRM.title, 'Let the agent change Möbius itself?')
  assert.equal(EDIT_MODE_CONFIRM.confirmLabel, 'Turn on')
  assert.equal(EDIT_MODE_CONFIRM.points.length, 4)
  assert.match(EDIT_MODE_CONFIRM.points[0], /Möbius’s own code: the chat screen, the server, and the instructions and skills/)
  assert.match(EDIT_MODE_CONFIRM.points.join(' '), /Updates › Version › View changes/)
  assert.match(EDIT_MODE_CONFIRM.points[3], /apps, files and settings don’t depend on this switch/)
})

// The row's data hook is replaced so the row renders from a fixed state.
const vite = await createSsrRenderServer({
  plugins: [{
    name: 'edit-mode-hook', enforce: 'pre',
    resolveId: (id, importer) => (id === './useAgentEditMode.js' && importer?.endsWith('AgentEditModeRow.jsx') ? '\0edit-mode-hook' : null),
    load: id => (id === '\0edit-mode-hook' ? 'export default () => globalThis.__editModeController' : null),
  }],
})
after(() => vite.close())
const { default: AgentEditModeRow } = await vite.ssrLoadModule('/src/components/SettingsView/AgentEditModeRow.jsx')

function rowWith(controller) {
  globalThis.__editModeController = { allowed: false, loadError: false, saving: false, error: '', change: () => {}, ...controller }
  return renderToStaticMarkup(createElement(AgentEditModeRow, { active: true }))
}

test('the row is the Settings switch pattern: one labelled switch, its title and its state line', () => {
  const off = rowWith({ allowed: false })
  assert.match(off, /<label[^>]*class="settings-item settings-item--icon-row settings-item--toggle"[^>]*for="settings-agent-edit-mode"/)
  assert.match(off, new RegExp(`id="settings-agent-edit-mode-title">${EDIT_MODE_TITLE}<`))
  assert.match(off, /<button[^>]*id="settings-agent-edit-mode"/)
  assert.match(off, /<button[^>]*aria-labelledby="settings-agent-edit-mode-title"/)
  assert.equal((off.match(/role="switch"/g) || []).length, 1)
  assert.match(off, /aria-checked="false"/)
  assert.match(off, />Off\. The agent asks you first when a task needs it\.</)
  const on = rowWith({ allowed: true })
  assert.match(on, /aria-checked="true"/)
  assert.match(on, />On\. The agent may change Möbius’s own code\. Changes show in Updates › Version\.</)
})

test('the switch waits for the saved state and for a save in flight, and a failed save says so', () => {
  assert.match(rowWith({ allowed: undefined }), /<button[^>]*disabled=""[^>]*id="settings-agent-edit-mode"|<button[^>]*id="settings-agent-edit-mode"[^>]*disabled=""/)
  assert.match(rowWith({ allowed: true, saving: true }), /disabled=""/)
  assert.doesNotMatch(rowWith({ allowed: true }), /disabled=""/)
  assert.match(rowWith({ allowed: false, error: 'Could not save this. Try again.' }),
    /role="alert">Could not save this\. Try again\.</)
})

test('the confirmation shows its points as a list under the question, and is described by them', async () => {
  const { default: ConfirmDialog } = await vite.ssrLoadModule('/src/components/ui/ConfirmDialog.jsx')
  const html = renderToStaticMarkup(createElement(ConfirmDialog, { ...EDIT_MODE_CONFIRM, onAnswer: () => {} }))
  assert.match(html, /<h2[^>]*class="confirm-dialog__title">Let the agent change Möbius itself\?<\/h2>/)
  assert.equal((html.match(/<li>/g) || []).length, 4)
  const list = html.match(/<ul id="([^"]+)" class="confirm-dialog__points">/)
  assert.ok(list, 'the points list carries an id')
  assert.match(html, new RegExp(`aria-describedby="${list[1]}"`))
  assert.doesNotMatch(html, /confirm-dialog--details/)
  assert.match(html, />Cancel<.*>Turn on</s)
})
