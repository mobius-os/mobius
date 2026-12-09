import assert from 'node:assert/strict'
import { test } from 'node:test'

import { anyConnected, appRules, signInCompleted, toolLabel } from '../googleConnection.js'

const service = (key, connected, signedInAt = null) => ({ key, name: key, connected, detail: '', signedInAt })
const status = (...services) => ({ services })

test('signing in again waits for a fresh grant rather than the one it replaces', () => {
  const before = status(service('gmail', true, '10:00'), service('drive', true, '10:00'))
  assert.equal(signInCompleted(before, before), false)
  const after = status(service('gmail', true, '10:05'), service('drive', true, '10:05'))
  assert.equal(signInCompleted(after, before), true)
})

test('a first sign-in completes even when a service was unticked on Google', () => {
  const before = status(service('gmail', false), service('drive', false))
  const after = status(service('gmail', true, '10:05'), service('drive', false))
  assert.equal(signInCompleted(after, before), true)
  assert.equal(anyConnected(after), true)
  assert.equal(anyConnected(before), false)
})

test('a held tool reads as its action, and an unknown one stays readable', () => {
  assert.equal(toolLabel('send_message'), 'Send email')
  assert.equal(toolLabel('update_event'), 'Change meeting')
  assert.equal(toolLabel('share_file'), 'share file')
})

test("an app's rules span every service it may use", () => {
  const app = { services: [
    { service: 'google/gmail', tools: [{ tool: 'reply', enabled: true }] },
    { service: 'google/calendar', tools: [{ tool: 'delete_event', enabled: false }] },
  ] }
  assert.deepEqual(appRules(app), [
    { service: 'google/gmail', tool: 'reply', enabled: true },
    { service: 'google/calendar', tool: 'delete_event', enabled: false },
  ])
})
