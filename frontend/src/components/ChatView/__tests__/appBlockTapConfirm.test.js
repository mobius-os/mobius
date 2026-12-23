import assert from 'node:assert/strict'
import { test } from 'node:test'
import { createElement } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'

import { SessionControls } from '../markdown/PassiveAppBlock.jsx'
import { sessionSnapshot, sessionState } from '../markdown/appBlockSession.js'

// `tap-confirm-v1`: a confirming action that says `direct: true` is one button under its own label.
const keys = new Set(['send:a'])
const list = [{ title: 'Exact', facts: [{ label: 'Project', value: 'o/r' }] }]
const parse = action => sessionState({ type: 'moebius:app-block-state', sessionId: 's', actions: [{ key: 'send:a', label: 'Send 2', ...action }] }, 's', keys).actions[0]
const controls = (state, confirmArmed = true, locked = false) => renderToStaticMarkup(createElement(SessionControls,
  { target: { label: 'Send', intent: 'send:a' }, state, locked, confirmArmed, onEvent() {} }))

test('direct is kept only on a confirming action', () => {
  assert.equal(parse({ confirming: true, confirmation: list, direct: true }).direct, true)
  assert.equal(parse({ direct: true }).direct, false, 'a plain tap is never a confirmation')
  assert.equal(parse({ confirming: true, confirmation: list, direct: 'yes' }).direct, false)
  assert.equal(parse({ confirming: true, confirmation: list, direct: true, hidden: true }).direct, false, 'a hidden control confirms nothing')
})

test('a direct confirmation is one button under the action label, with no Not now, armed like Confirm', () => {
  const state = parse({ confirming: true, confirmation: list, direct: true })
  const armed = controls(state)
  assert.match(armed, /<button type="button" class="md-app-block__action">Send 2<\/button>/)
  assert.doesNotMatch(armed, /Not now|>Confirm</)
  const waiting = controls(state, false)
  assert.match(waiting, /class="md-app-block__action" disabled="" aria-describedby="[^"]+">Send 2<\/button>/)
  assert.match(waiting, /Send 2 turns on once the first and last rows above have been on screen\./)
  assert.match(controls(parse({ confirming: true, confirmation: null, direct: true })), /disabled=""/, 'no complete list, no send')
})

test('its list is the block\'s rows, exactly as an open confirmation', () => {
  const block = { app: 'example', title: 'Saved', items: [{ title: 'Saved row', intent: 'open:a', facts: [] }], action: { intent: 'send:a', label: 'Send' }, facts: [] }
  const state = sessionState({ type: 'moebius:app-block-state', sessionId: 's',
    actions: [{ key: 'send:a', label: 'Send', confirming: true, confirmation: list, direct: true }] }, 's', keys)
  const snapshot = sessionSnapshot(block, state)
  assert.equal(snapshot.confirmation, true)
  assert.deepEqual(snapshot.items.map(item => item.title), ['Exact'])
})
