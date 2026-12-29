import test from 'node:test'
import assert from 'node:assert/strict'
import { getEventListeners } from 'node:events'
import { followAborts } from '../followAborts.js'

test('either signal ends the followed one, with its reason', () => {
  for (const which of [0, 1]) {
    const callers = [new AbortController(), new AbortController()]
    const { controller } = followAborts(callers.map(caller => caller.signal))
    assert.equal(controller.signal.aborted, false)
    callers[which].abort('stop')
    assert.equal(controller.signal.reason, 'stop')
  }
})

test('a signal that has already aborted counts, and a missing one is skipped', () => {
  assert.equal(followAborts([undefined, AbortSignal.abort('gone')]).controller.signal.reason, 'gone')
  assert.equal(followAborts([undefined]).controller.signal.aborted, false)
})

test('release leaves no listener behind and stops following', () => {
  const caller = new AbortController()
  const { controller, release } = followAborts([caller.signal])
  assert.equal(getEventListeners(caller.signal, 'abort').length, 1)
  release()
  assert.equal(getEventListeners(caller.signal, 'abort').length, 0)
  caller.abort()
  assert.equal(controller.signal.aborted, false)
})
