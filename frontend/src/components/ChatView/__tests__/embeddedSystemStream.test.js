import { test } from 'node:test'
import assert from 'node:assert/strict'
import { embeddedSystemStreamWanted, runtimeReadMergesQueue } from '../embeddedSystemStream.js'

const quiet = { embedded: true, guestViewer: false, goalWaiting: false, limitParkArmed: false, runActive: false }

test('a shared chat’s guest listens even while the chat is quiet', () => {
  assert.equal(embeddedSystemStreamWanted({ ...quiet, guestViewer: true }), true)
})

test('any other embedded chat listens only while something waits or runs', () => {
  assert.equal(embeddedSystemStreamWanted(quiet), false)
  for (const field of ['goalWaiting', 'limitParkArmed', 'runActive']) {
    assert.equal(embeddedSystemStreamWanted({ ...quiet, [field]: true }), true, field)
  }
})

test('the shell’s own chat view never opens this stream (Shell holds one)', () => {
  assert.equal(embeddedSystemStreamWanted({ ...quiet, embedded: false, guestViewer: true, runActive: true }), false)
})

test('a runtime read merges the queue during a turn only in a shared chat, and never mid-Stop', () => {
  assert.equal(runtimeReadMergesQueue({ localAuthoritative: false, sharedChat: false, stopInFlight: false }), true)
  assert.equal(runtimeReadMergesQueue({ localAuthoritative: true, sharedChat: false, stopInFlight: false }), false)
  assert.equal(runtimeReadMergesQueue({ localAuthoritative: true, sharedChat: true, stopInFlight: false }), true)
  assert.equal(runtimeReadMergesQueue({ localAuthoritative: true, sharedChat: true, stopInFlight: true }), false)
})
