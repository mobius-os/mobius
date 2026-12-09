import assert from 'node:assert/strict'
import test from 'node:test'
import { firstInlinePendingMessage } from '../firstSendProjection.js'

const first = { role: 'user', content: 'hello', cid: 'first', queued: true }

test('the first pending send stays inline through local and server acknowledgement', () => {
  assert.equal(firstInlinePendingMessage([], [first]), first)
  const confirmed = { ...first, serverTs: true, ts: 42 }
  assert.equal(firstInlinePendingMessage([], [confirmed]), confirmed)
  assert.equal(firstInlinePendingMessage([{ ...confirmed, queued: false }], [confirmed]), null)
})

test('a held row or rejected recovery does not move into history', () => {
  assert.equal(firstInlinePendingMessage([], [{ ...first, held: true }]), null)
  assert.equal(firstInlinePendingMessage([], [{ ...first, recoveryAvailable: true }]), null)
  assert.equal(firstInlinePendingMessage([{ role: 'assistant', content: 'hi' }], [first]), null)
})

test('only the head of an empty conversation is projected', () => {
  const second = { ...first, cid: 'second' }
  assert.equal(firstInlinePendingMessage([], [first, second]), first)
  assert.equal(firstInlinePendingMessage([], [first, { ...second, held: true }]), first)
})
