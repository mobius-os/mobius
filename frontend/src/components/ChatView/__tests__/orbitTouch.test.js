/* The orbit surface must preserve scroll and keep tilt distinct from pinch. */

import test from 'node:test'
import assert from 'node:assert/strict'
import { bindOrbitTouch } from '../markdown/orbitTouch.js'

function gestures() {
  const surface = new EventTarget()
  const changes = []
  const unbind = bindOrbitTouch(surface, delta => changes.push(delta))
  const send = (type, ...points) => {
    const event = new Event(type, { cancelable: true })
    event.targetTouches = points.map(([clientX, clientY]) => ({ clientX, clientY }))
    surface.dispatchEvent(event)
    return event.defaultPrevented
  }
  return { changes, send, unbind }
}

test('one finger can scroll before and after a two-finger tilt', () => {
  const { changes, send } = gestures()
  assert.equal(send('touchstart', [0, 0]), false)
  assert.equal(send('touchmove', [0, 20]), false)
  assert.equal(send('touchstart', [0, 20], [30, 20]), true)
  assert.equal(send('touchmove', [0, 40], [30, 40]), true)
  assert.equal(changes.length, 1)
  // Fingers moving down raise the camera, so the scene follows the swipe.
  assert.ok(Math.abs(changes[0].pitch - .18) < 1e-10)
  assert.equal(changes[0].zoom, 1)
  send('touchend', [0, 40])
  assert.equal(send('touchmove', [0, 60]), false)
})

test('pinching away from the midpoint zooms without pitching', () => {
  const { changes, send, unbind } = gestures()
  send('touchstart', [20, 10], [20, 30])
  send('touchmove', [20, 5], [20, 35])
  assert.deepEqual(changes, [{ pitch: 0, zoom: 1.5 }])
  unbind()
  assert.equal(send('touchmove', [20, 0], [20, 40]), false)
})
