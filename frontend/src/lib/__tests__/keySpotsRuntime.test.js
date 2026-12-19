// An app marks where Möbius draws its key request card (runtime/keySpots.js):
// the frame reports only the spot's place, follows it as it moves, takes the
// height the shell tells it, and withdraws the spot when unmarked.
import assert from 'node:assert/strict'
import { afterEach, beforeEach, test } from 'node:test'

import { makeKeys } from '../../runtime/keySpots.js'

let posted
let listeners
let frames
let saved

beforeEach(() => {
  posted = []
  listeners = []
  frames = []
  const parent = { postMessage: message => posted.push(message) }
  saved = {
    window: Object.getOwnPropertyDescriptor(globalThis, 'window'),
    raf: globalThis.requestAnimationFrame,
    caf: globalThis.cancelAnimationFrame,
  }
  Object.defineProperty(globalThis, 'window', {
    configurable: true,
    value: {
      parent,
      addEventListener: (type, listener) => { if (type === 'message') listeners.push(listener) },
      removeEventListener: (type, listener) => { listeners = listeners.filter(value => value !== listener) },
    },
  })
  globalThis.requestAnimationFrame = callback => { frames.push(callback); return frames.length }
  globalThis.cancelAnimationFrame = () => { frames = [] }
})

afterEach(() => {
  if (saved.window) Object.defineProperty(globalThis, 'window', saved.window)
  else delete globalThis.window
  globalThis.requestAnimationFrame = saved.raf
  globalThis.cancelAnimationFrame = saved.caf
})

function element(box) {
  return { isConnected: true, style: { height: '' }, box, getBoundingClientRect() { return this.box } }
}

function nextFrame() {
  const pending = frames
  frames = []
  for (const callback of pending) callback()
}

function fromShell(message) {
  for (const listener of listeners) listener({ source: globalThis.window.parent, data: message })
}

test('a marked spot reports its place, follows it, and is withdrawn when unmarked', () => {
  const keys = makeKeys()
  const spot = element({ top: 120.4, left: 24, width: 520 })
  const unmark = keys.showRequestIn(spot, 'slack-app-token')
  assert.deepEqual(posted, [{
    type: 'moebius:key-spot', id: 'spot-1', key: 'slack-app-token', rect: { top: 120, left: 24, width: 520 },
  }])
  // Nothing asked yet: the spot takes no room.
  assert.equal(spot.style.height, '0px')

  // Unmoved: nothing more is sent. Scrolled: the new place is.
  nextFrame()
  assert.equal(posted.length, 1)
  spot.box = { top: 40, left: 24, width: 520 }
  nextFrame()
  assert.deepEqual(posted.at(-1).rect, { top: 40, left: 24, width: 520 })

  // The shell says how tall its card is; the page makes room for it.
  fromShell({ type: 'moebius:key-spot-size', id: 'spot-1', height: 212.3 })
  assert.equal(spot.style.height, '212px')
  // Another sender is ignored.
  for (const listener of listeners) listener({ source: {}, data: { type: 'moebius:key-spot-size', id: 'spot-1', height: 9 } })
  assert.equal(spot.style.height, '212px')

  // Hidden (display: none) reads as no place, so the shell falls back to its dialog.
  spot.box = { top: 0, left: 0, width: 0 }
  nextFrame()
  assert.equal(posted.at(-1).rect, null)

  unmark()
  assert.deepEqual(posted.at(-1), { type: 'moebius:key-spot', id: 'spot-1', key: 'slack-app-token', rect: null })
  assert.equal(spot.style.height, '')
  // No spot left: the frame stops checking.
  nextFrame()
  assert.equal(frames.length, 0)
})

test('marking needs an element and a key name', () => {
  const keys = makeKeys()
  assert.throws(() => keys.showRequestIn(null, 'k'), TypeError)
  assert.throws(() => keys.showRequestIn(element({ top: 0, left: 0, width: 1 }), '../x'), TypeError)
  assert.equal(posted.length, 0)
})

test('tearing the runtime down withdraws every spot and stops listening', () => {
  const keys = makeKeys()
  keys.showRequestIn(element({ top: 0, left: 0, width: 300 }), 'a-key')
  keys.showRequestIn(element({ top: 50, left: 0, width: 300 }), 'b-key')
  keys._destroy()
  assert.deepEqual(posted.slice(-2).map(message => [message.key, message.rect]), [['a-key', null], ['b-key', null]])
  assert.equal(listeners.length, 0)
})
