import assert from 'node:assert/strict'
import { test } from 'node:test'

import { makeImmersive } from '../../runtime/immersive.js'

function target() {
  const listeners = new Map()
  return {
    style: {
      cursor: 'help',
      touchAction: 'pan-y',
      userSelect: 'text',
      webkitUserSelect: 'text',
      webkitTouchCallout: 'default',
    },
    listeners,
    addEventListener(type, listener) {
      const values = listeners.get(type) || []
      values.push(listener)
      listeners.set(type, values)
    },
    removeEventListener(type, listener) {
      listeners.set(type, (listeners.get(type) || []).filter(value => value !== listener))
    },
  }
}

test('holdToToggle is idempotent and cleanup restores the target', () => {
  const immersive = makeImmersive({ appId: 7 })
  const element = target()
  const before = { ...element.style }

  const cleanup = immersive.holdToToggle(element)
  const repeated = immersive.holdToToggle(element)

  assert.equal(repeated, cleanup)
  assert.equal(element.listeners.get('pointerdown').length, 1)
  assert.deepEqual(element.style, {
    cursor: 'pointer',
    touchAction: 'none',
    userSelect: 'none',
    webkitUserSelect: 'none',
    webkitTouchCallout: 'none',
  })

  cleanup()
  assert.deepEqual(element.style, before)
  for (const listeners of element.listeners.values()) assert.equal(listeners.length, 0)

  const rewired = immersive.holdToToggle(element)
  assert.notEqual(rewired, cleanup)
  assert.equal(element.listeners.get('pointerdown').length, 1)
  rewired()
})

test('compact menu stays opt-in and waits for a verified host echo', (t) => {
  const posted = []
  const parent = { postMessage: (msg, origin) => posted.push([msg, origin]) }
  const win = { ...target(), parent }
  const descriptor = Object.getOwnPropertyDescriptor(globalThis, 'window')
  Object.defineProperty(globalThis, 'window', { configurable: true, value: win })
  t.after(() => {
    if (descriptor) Object.defineProperty(globalThis, 'window', descriptor)
    else delete globalThis.window
  })

  const immersive = makeImmersive({ appId: 7 })
  const updates = []
  immersive.subscribe((...state) => updates.push(state))
  const receive = (source, data) => win.listeners.get('message')[0]({ source, data })

  assert.equal(immersive.set(true, { mode: 'menu' }), false)
  assert.deepEqual(posted.pop(), [{ type: 'moebius:immersive-menu', value: true, appId: 7 }, '*'])
  const accepted = { type: 'moebius:immersive-state', value: true, mode: 'menu' }
  receive({}, accepted)
  assert.deepEqual(updates, [[false, null]])
  receive(parent, accepted)
  assert.deepEqual(updates.at(-1), [true, 'menu'])
  assert.equal(immersive.hidden, true)

  receive(parent, { type: 'moebius:immersive-state', value: false })
  assert.deepEqual(updates.at(-1), [false, null])
  // The older bar API remains optimistic and uses its original wire message.
  assert.equal(immersive.set(true), true)
  assert.deepEqual(posted.pop(), [{ type: 'moebius:immersive', value: true, mode: 'bar', appId: 7 }, '*'])
})
