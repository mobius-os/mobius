/* Drive the brand gesture with real pointer sequences: touch taps resolve once, holds and cancellations never tap. */
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { renderHook } from '../../ChatView/hooks/__tests__/react-hook-shim.mjs'
import { useLogoModeGesture } from '../useLogoModeGesture.js'

function harness(t, props = {}) {
  const winListeners = new Map()
  const listen = (map) => ({
    addEventListener(type, cb) { if (!map.has(type)) map.set(type, new Set()); map.get(type).add(cb) },
    removeEventListener(type, cb) { map.get(type)?.delete(cb) },
  })
  const docListeners = new Map()
  const elListeners = new Map()
  const define = (name, value) => {
    const original = Object.getOwnPropertyDescriptor(globalThis, name)
    Object.defineProperty(globalThis, name, { configurable: true, writable: true, value })
    t.after(() => { if (original) Object.defineProperty(globalThis, name, original); else delete globalThis[name] })
  }
  define('window', { ...listen(winListeners), matchMedia: () => ({ matches: false }) })
  define('document', { ...listen(docListeners), visibilityState: 'visible' })
  define('requestAnimationFrame', () => 1)
  define('cancelAnimationFrame', () => {})
  const vibrations = []
  define('navigator', { vibrate: (ms) => { vibrations.push(ms); return true } })
  const captures = []
  const releases = []
  const el = {
    ...listen(elListeners),
    style: { setProperty() {} },
    setPointerCapture(id) { captures.push(id) },
    releasePointerCapture(id) { releases.push(id) },
  }
  const taps = []
  const modes = []
  const args = { drawerOpen: false, ...props }
  const hook = renderHook((p) => useLogoModeGesture({
    brandRef: { current: el },
    onTap: () => taps.push(1),
    onToggleMode: (cause) => { modes.push(cause); return { changed: true, animated: false } },
    ...p,
  }), args)
  const ev = (fields) => ({ button: 0, isPrimary: true, clientX: 10, clientY: 10, pointerType: 'touch', pointerId: 1, timeStamp: 0, preventDefault() {}, ...fields })
  return {
    g: () => hook.result.current,
    taps, modes, vibrations, elListeners, winListeners, captures, releases,
    rerender: (p) => hook.rerender({ ...args, ...p }),
    down: (f) => hook.result.current.onPointerDown(ev(f)),
    move: (f) => hook.result.current.onPointerMove(ev(f)),
    up: (f) => hook.result.current.onPointerUp(ev(f)),
    cancel: (f) => hook.result.current.onPointerCancel(ev(f)),
    lost: (f) => hook.result.current.onLostPointerCapture(ev(f)),
    unmount: hook.unmount,
  }
}

test('the brand cancels a single-finger touchstart so the browser runs no long press', (t) => {
  const h = harness(t)
  const [onTouchStart] = h.elListeners.get('touchstart')
  let prevented = 0
  onTouchStart({ touches: [1], cancelable: true, preventDefault: () => { prevented += 1 } })
  onTouchStart({ touches: [1, 2], cancelable: true, preventDefault: () => { prevented += 1 } })
  assert.equal(prevented, 1, 'only the single-finger touchstart is cancelled')
  h.unmount()
  assert.equal(h.elListeners.get('touchstart').size, 0)
})

test('a touch tap, including a drifting thumb, activates exactly once and guards a stray click', (t) => {
  const h = harness(t)
  h.down({ timeStamp: 0 }); h.up({ timeStamp: 120 })
  assert.equal(h.taps.length, 1)
  assert.equal(h.g().consumeSuppressedClick(1), true, 'a compat click after the tap is swallowed')
  h.down({ timeStamp: 1000 }); h.move({ clientX: 24, timeStamp: 1050 }); h.up({ clientX: 24, timeStamp: 1100 })
  assert.equal(h.taps.length, 2, 'a 14px drift past the hold slop is still a tap')
  h.down({ timeStamp: 2000 }); h.move({ clientY: 50, timeStamp: 2050 }); h.up({ clientY: 50, timeStamp: 2100 })
  assert.equal(h.taps.length, 2, 'a 40px drag is not a tap')
})

test('touch tap disqualification persists when a drag returns to its origin', (t) => {
  const h = harness(t)
  h.down({ timeStamp: 0 })
  h.move({ clientX: 24, timeStamp: 30 }) // 14px: abandon hold, retain tap
  h.move({ clientX: 35, timeStamp: 60 }) // 25px: disqualify tap
  h.move({ clientX: 10, timeStamp: 90 })
  h.up({ clientX: 10, timeStamp: 130 })
  assert.equal(h.taps.length, 0)
  assert.deepEqual(h.modes, [])
  assert.deepEqual(h.vibrations, [])
  h.down({ timeStamp: 1000 }); h.move({ clientX: 34, timeStamp: 1050 }); h.up({ clientX: 10, timeStamp: 1130 })
  assert.equal(h.taps.length, 1, 'a drift at the 24px boundary remains a tap')
})

test('a mouse keeps its native click and a pen barrel button is ignored', (t) => {
  const h = harness(t)
  h.down({ pointerType: 'mouse', timeStamp: 0 }); h.up({ pointerType: 'mouse', timeStamp: 100 })
  assert.equal(h.taps.length, 0)
  h.down({ pointerType: 'pen', button: 2, timeStamp: 200 }); h.up({ pointerType: 'pen', button: 2, timeStamp: 300 })
  assert.equal(h.taps.length, 0)
})

test('a secondary touch, with another finger already down elsewhere, never taps or holds', (t) => {
  const h = harness(t)
  h.down({ pointerId: 7, isPrimary: false, timeStamp: 0 }); h.up({ pointerId: 7, isPrimary: false, timeStamp: 100 })
  h.down({ pointerId: 8, isPrimary: false, timeStamp: 200 }); h.up({ pointerId: 8, isPrimary: false, timeStamp: 900 })
  assert.equal(h.taps.length, 0)
  assert.deepEqual(h.modes, [])
})

test('a second finger can neither steal nor clear the first finger\'s tap', (t) => {
  const h = harness(t)
  h.down({ pointerId: 1, timeStamp: 0 })
  h.up({ pointerId: 2, timeStamp: 40 })
  h.cancel({ pointerId: 2, timeStamp: 50 })
  assert.equal(h.taps.length, 0)
  h.up({ pointerId: 1, timeStamp: 100 })
  assert.equal(h.taps.length, 1)
})

test('a completed hold, a swipe, or an outside cancellation never also taps', (t) => {
  const h = harness(t)
  h.down({ timeStamp: 0 }); h.up({ timeStamp: 600 })
  assert.deepEqual(h.modes, ['hold']); assert.equal(h.taps.length, 0)
  assert.equal(h.vibrations.length, 1, 'a completed hold has one haptic')
  h.down({ timeStamp: 1000 }); h.move({ clientX: 60, timeStamp: 1050 }); h.up({ clientX: 60, timeStamp: 1100 })
  assert.deepEqual(h.modes, ['hold', 'swipe']); assert.equal(h.taps.length, 0)
  // Drawer opened elsewhere mid-press.
  h.down({ timeStamp: 2000 }); h.rerender({ drawerOpen: true }); h.up({ timeStamp: 2100 })
  assert.equal(h.taps.length, 0)
  h.rerender({ drawerOpen: false })
  // Window blur after a drift abandoned the hold but kept the tap candidate.
  h.down({ timeStamp: 3000 }); h.move({ clientX: 24, timeStamp: 3050 })
  for (const cb of h.winListeners.get('blur')) cb()
  h.up({ clientX: 24, timeStamp: 3100 })
  assert.equal(h.taps.length, 0)
})

test('a drift that abandons the hold keeps pointer capture until the gesture resolves', (t) => {
  // Real Chromium stops routing off-brand pointermoves the instant capture drops.
  // A 14px drift abandons the hold but the tap is still eligible (24px slop), so
  // capture MUST be retained — otherwise the subsequent out-and-back excursion is
  // never delivered and a real drag wrongly resolves as a tap.
  const h = harness(t)
  h.down({ pointerId: 1, timeStamp: 0 })
  assert.deepEqual(h.captures, [1], 'the press captures the pointer')
  h.move({ pointerId: 1, clientX: 24, timeStamp: 30 }) // 14px: hold abandoned, tap kept
  assert.deepEqual(h.releases, [], 'capture is retained while the tap can still resolve')
  h.move({ pointerId: 1, clientX: 40, timeStamp: 60 }) // 30px: the excursion capture let us see
  assert.deepEqual(h.releases, [1], 'capture is released once the tap is disqualified')
  h.move({ pointerId: 1, clientX: 10, timeStamp: 90 }) // back at the origin
  h.up({ pointerId: 1, clientX: 10, timeStamp: 130 })
  assert.equal(h.taps.length, 0, 'the out-and-back excursion is observed and is not a tap')
  assert.deepEqual(h.modes, [])
})

test('a pen drag the hook rejects also owns its trailing native click; a mouse keeps its own', (t) => {
  // A 34px pen drag is past the hold slop and the tap slop and is not a swipe, so
  // the hook rejects it. Pen still emits a compat click, so the hook must suppress
  // it or the drawer opens a second time behind the rejected gesture.
  const h = harness(t)
  h.down({ pointerType: 'pen', timeStamp: 0 })
  h.move({ pointerType: 'pen', clientY: 44, timeStamp: 40 }) // 34px straight down
  h.up({ pointerType: 'pen', clientY: 44, timeStamp: 80 })
  assert.equal(h.taps.length, 0, 'the drag is not a tap')
  assert.deepEqual(h.modes, [], 'and not a mode flip')
  assert.equal(h.g().consumeSuppressedClick(1), true, 'the pen compat click is swallowed')
  // A genuine pen tap still activates once, via the hook, with its click suppressed.
  h.down({ pointerType: 'pen', timeStamp: 1000 }); h.up({ pointerType: 'pen', timeStamp: 1080 })
  assert.equal(h.taps.length, 1)
  assert.equal(h.g().consumeSuppressedClick(1), true)
  // A mouse keeps native-click ownership: a mouse drag never suppresses the click.
  h.down({ pointerType: 'mouse', timeStamp: 2000 })
  h.move({ pointerType: 'mouse', clientY: 44, timeStamp: 2040 })
  h.up({ pointerType: 'mouse', clientY: 44, timeStamp: 2080 })
  assert.equal(h.g().consumeSuppressedClick(1), false, 'a mouse keeps its native click')
})

test('a lost capture past an abandoned hold disqualifies the pending tap', (t) => {
  // If the browser revokes the kept-alive capture, off-brand moves stop arriving,
  // so the tap can no longer be disqualified by an excursion — abandon it.
  const h = harness(t)
  h.down({ pointerId: 1, timeStamp: 0 })
  h.move({ pointerId: 1, clientX: 24, timeStamp: 30 }) // 14px: hold abandoned, tap kept
  h.lost({ pointerId: 1, timeStamp: 40 })
  h.up({ pointerId: 1, clientX: 24, timeStamp: 80 })
  assert.equal(h.taps.length, 0)
})
