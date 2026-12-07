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
  // Collect rAF callbacks rather than invoking them (the hold tick reschedules
  // itself, so a synchronous stub would recurse). frame() flushes exactly the
  // batch pending at the call, so a test can advance one browser frame — e.g. to
  // let a scheduled suppression expiry run — without driving the perpetual tick.
  const rafCbs = []
  define('requestAnimationFrame', (cb) => { rafCbs.push(cb); return rafCbs.length })
  define('cancelAnimationFrame', (id) => { if (id >= 1 && id <= rafCbs.length) rafCbs[id - 1] = null })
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
  const fireDoc = (type, f) => { for (const cb of (docListeners.get(type) || [])) cb(ev(f)) }
  return {
    g: () => hook.result.current,
    taps, modes, vibrations, elListeners, winListeners, docListeners, captures, releases,
    rerender: (p) => hook.rerender({ ...args, ...p }),
    // Advance one frame: run the callbacks scheduled so far, leaving any they
    // schedule for a later frame() call.
    frame: () => { const batch = rafCbs.splice(0); for (const cb of batch) cb?.() },
    down: (f) => hook.result.current.onPointerDown(ev(f)),
    move: (f) => hook.result.current.onPointerMove(ev(f)),
    up: (f) => hook.result.current.onPointerUp(ev(f)),
    cancel: (f) => hook.result.current.onPointerCancel(ev(f)),
    lost: (f) => hook.result.current.onLostPointerCapture(ev(f)),
    // A real pointer terminal delivered to the DOCUMENT (not the brand button):
    // after a lost capture the up/cancel can land off-brand.
    docUp: (f) => fireDoc('pointerup', f),
    docCancel: (f) => fireDoc('pointercancel', f),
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

test('core #2305: touch-tap click suppression expires with its release turn so a later click-only activation survives', (t) => {
  // The failing field sequence: a touch TAP opens the drawer (its cancelled
  // touchstart means the browser never delivers the guarded compat click), the
  // user swipe-closes the drawer (no brand pointer events), then a later click
  // arrives with NO preceding pointerdown — WebKit's post-swipe "click without
  // pointerdown". The suppression armed by the tap must not still be live, or it
  // swallows that activation and the drawer never reopens.
  const h = harness(t)
  h.down({ timeStamp: 0 }); h.up({ timeStamp: 120 })
  assert.equal(h.taps.length, 1, 'the touch tap activated once')
  // The pointer has released; the expiry frame after its release turn runs with no
  // compat click delivered (Chrome/WebKit cancelled-touchstart tap).
  h.frame()
  assert.equal(h.g().consumeSuppressedClick(1), false,
    'a click in a later turn is NOT swallowed by the stale suppression')
})

test('core #2305: the immediate same-turn compat click is still suppressed (no premature expiry)', (t) => {
  const h = harness(t)
  // Hold completes (mode flip) — a pointer gesture that must eat its trailing click.
  h.down({ timeStamp: 0 }); h.up({ timeStamp: 600 })
  assert.deepEqual(h.modes, ['hold'])
  // The native click lands in the SAME release turn, before the expiry frame runs.
  assert.equal(h.g().consumeSuppressedClick(1), true, 'the hold\'s trailing click is swallowed')
  // And consuming it cancels the pending expiry; a stray later frame is harmless.
  h.frame()
  assert.equal(h.g().consumeSuppressedClick(1), false, 'nothing left to suppress')
})

test('core #2305: a rejected pen drag across MANY frames still owns its trailing click at release', (t) => {
  // The regression the first cut introduced: a 34px vertical pen drag is rejected
  // in onPointerMove (endPress runs while the pointer is STILL DOWN). Expiry must
  // NOT be a frame-count proxy for completion — the pen's compat click only arrives
  // at the eventual lift, which can be many frames later. Click ownership is tied to
  // the real pointer release, so it survives any number of intervening frames.
  const h = harness(t)
  h.down({ pointerType: 'pen', timeStamp: 0 })
  h.move({ pointerType: 'pen', clientY: 44, timeStamp: 40 }) // 34px: rejected, press ended
  h.frame(); h.frame(); h.frame() // slow drag: frames pass while the finger stays down
  assert.equal(h.g().consumeSuppressedClick(1), true,
    'the guard is still live mid-drag — a frame is not the gesture\'s end')
  // Restart the gesture to prove the real release path still arms + settles it.
  h.down({ pointerType: 'pen', timeStamp: 1000 })
  h.move({ pointerType: 'pen', clientY: 44, timeStamp: 1040 })
  h.frame(); h.frame()
  h.up({ pointerType: 'pen', clientY: 44, timeStamp: 1120 })
  assert.equal(h.taps.length, 0, 'the drag is not a tap')
  assert.deepEqual(h.modes, [], 'and not a mode flip')
  assert.equal(h.g().consumeSuppressedClick(1), true,
    'the compat click at lift is swallowed, however many frames the drag spanned')
  // Once that gesture fully settles (release turn passed), a later unrelated
  // click-only navigation is NOT swallowed.
  h.frame()
  assert.equal(h.g().consumeSuppressedClick(1), false,
    'a later click-only activation survives after the drag settles')
})

test('core #2305: a mid-gesture swipe that ends before lift still owns its trailing click across frames', (t) => {
  const h = harness(t)
  h.down({ timeStamp: 0 })
  h.move({ clientX: 60, timeStamp: 40 }) // swipe-right flips the mode, ends the press
  assert.deepEqual(h.modes, ['swipe'])
  h.frame(); h.frame() // the finger stays down after the flip
  assert.equal(h.g().consumeSuppressedClick(1), true,
    'the swipe still owns its trailing click while the finger is down')
  h.up({ clientX: 60, timeStamp: 120 })
  assert.equal(h.taps.length, 0, 'the swipe never also taps')
})

test('core #2305: a lost capture is NOT terminal — the guard survives until the real release on the brand', (t) => {
  // Independent Chromium: a hold with a slight move loses capture with buttons=1
  // ~10 frames BEFORE the real pointerup. Retiring the guard at lost capture expires
  // it early and the eventual native click navigates. The guard must persist through
  // the lost capture and the intervening frames, to the pointer's actual release.
  const h = harness(t)
  h.down({ pointerType: 'pen', timeStamp: 0 })
  h.move({ pointerType: 'pen', clientX: 12, timeStamp: 40 }) // 2px: hold stays live
  h.lost({ pointerType: 'pen', timeStamp: 80 }) // capture revoked, finger still down
  h.frame(); h.frame(); h.frame() // ~frames pass before the real up
  // The real release finally arrives on the brand.
  h.up({ pointerType: 'pen', clientX: 12, timeStamp: 600 })
  assert.equal(h.g().consumeSuppressedClick(1), true,
    'the native click at the real release is still suppressed after a lost capture')
  // And then it expires, so a later unrelated click-only navigation survives.
  h.frame()
  assert.equal(h.g().consumeSuppressedClick(1), false,
    'a later click-only activation survives once the real release settles')
})

test('core #2305: after a lost capture the real release can land OFF the brand and still retire the guard', (t) => {
  // Capture is gone, so the actual up/cancel is delivered to the document, never the
  // button handler. A document-level observer keyed to the pressed pointer catches
  // it. A rejected slow pen drag (x 110 -> 75 -> 72) matches the reported trace.
  const h = harness(t)
  h.down({ pointerType: 'pen', clientX: 110, timeStamp: 0 })
  h.move({ pointerType: 'pen', clientX: 75, timeStamp: 40 }) // 35px: rejected, press ended
  h.move({ pointerType: 'pen', clientX: 72, timeStamp: 60 })
  h.lost({ pointerType: 'pen', timeStamp: 80 }) // capture revoked, finger still down
  h.frame(); h.frame(); h.frame()
  // The real release lands off-brand — only the document observer sees it.
  h.docUp({ pointerType: 'pen', pointerId: 1, timeStamp: 600 })
  assert.equal(h.taps.length, 0, 'the rejected drag never taps')
  assert.equal(h.g().consumeSuppressedClick(1), true,
    'the off-brand native click is still suppressed')
  h.frame()
  assert.equal(h.g().consumeSuppressedClick(1), false,
    'and the guard expires after that real release turn')
})

test('core #2305: an off-brand pointercancel after a lost capture also retires the guard', (t) => {
  const h = harness(t)
  h.down({ pointerType: 'touch', timeStamp: 0 })
  h.move({ pointerType: 'touch', clientX: 60, timeStamp: 40 }) // swipe flips the mode, ends the press
  assert.deepEqual(h.modes, ['swipe'])
  h.lost({ pointerType: 'touch', timeStamp: 70 })
  h.frame(); h.frame()
  h.docCancel({ pointerType: 'touch', pointerId: 1, timeStamp: 500 })
  assert.equal(h.g().consumeSuppressedClick(1), true,
    'the swipe still owns its trailing click through lost capture to the real cancel')
  h.frame()
  assert.equal(h.g().consumeSuppressedClick(1), false, 'then it expires')
})

test('core #2305: an unrelated pointer lifting on the brand does not retire the off-brand owner\'s guard', (t) => {
  // Independent Chromium: while the owner is off-brand after a lost capture, a
  // DIFFERENT pointer releasing on the brand must not tear down the owner's document
  // observer — otherwise the owner's real off-brand release is never seen, the guard
  // never expires, and a later click-only navigation stays swallowed.
  const h = harness(t)
  h.down({ pointerType: 'pen', pointerId: 1, clientX: 110, timeStamp: 0 })
  h.move({ pointerType: 'pen', pointerId: 1, clientX: 75, timeStamp: 40 }) // reject, arm owner 1
  h.lost({ pointerType: 'pen', pointerId: 1, timeStamp: 80 }) // capture lost, owner now off-brand
  // An unrelated finger taps on the brand and lifts while the owner is still out.
  h.up({ pointerType: 'touch', pointerId: 2, timeStamp: 120 })
  // The owner's real release lands off-brand; its observer must still be alive to see it.
  h.docUp({ pointerType: 'pen', pointerId: 1, timeStamp: 600 })
  h.frame() // the owner's release turn has passed
  assert.equal(h.g().consumeSuppressedClick(1), false,
    'the owner guard expired after its real off-brand release, despite the intervening lift')
})

test('core #2305: an unrelated pointer CANCEL on the brand also leaves the off-brand owner\'s observer intact', (t) => {
  const h = harness(t)
  h.down({ pointerType: 'pen', pointerId: 1, clientX: 110, timeStamp: 0 })
  h.move({ pointerType: 'pen', pointerId: 1, clientX: 75, timeStamp: 40 }) // reject, arm owner 1
  h.lost({ pointerType: 'pen', pointerId: 1, timeStamp: 80 })
  h.cancel({ pointerType: 'touch', pointerId: 2, timeStamp: 120 }) // unrelated cancel on brand
  h.docUp({ pointerType: 'pen', pointerId: 1, timeStamp: 600 })
  h.frame()
  assert.equal(h.g().consumeSuppressedClick(1), false,
    'the owner guard still expires on its own real release after an unrelated cancel')
})

test('core #2305: the document observer is removed on unmount', (t) => {
  const h = harness(t)
  h.down({ pointerType: 'pen', timeStamp: 0 })
  assert.equal((h.docListeners.get('pointerup') || new Set()).size, 1, 'an observer is installed while pressed')
  h.unmount()
  assert.equal((h.docListeners.get('pointerup') || new Set()).size, 0, 'and torn down on unmount')
})

test('core #2305: a keyboard click (detail 0) is never suppressed, even right after a touch tap', (t) => {
  const h = harness(t)
  h.down({ timeStamp: 0 }); h.up({ timeStamp: 120 }) // arms the pointer-click guard
  assert.equal(h.g().consumeSuppressedClick(0), false,
    'a keyboard-generated click is never the compat click and always activates')
  // And the pointer guard itself is untouched by that read.
  assert.equal(h.g().consumeSuppressedClick(1), true, 'the pointer compat click is still guarded')
})

test('core #2305: a fresh press immediately drops a prior tap\'s armed suppression and re-arms its own', (t) => {
  const h = harness(t)
  h.down({ timeStamp: 0 }); h.up({ timeStamp: 120 }) // tap arms suppression + schedules its expiry
  // A rapid retap begins before the first expiry frame runs: the new press owns the
  // next click, so the prior suppression (and its pending expiry) is dropped at once.
  h.down({ timeStamp: 140 })
  assert.equal(h.g().consumeSuppressedClick(1), false,
    'the prior tap\'s suppression is cleared the instant a new press starts')
  // The live gesture then arms and suppresses only its OWN trailing compat click.
  h.up({ timeStamp: 220 })
  assert.equal(h.g().consumeSuppressedClick(1), true,
    'the live tap suppresses its own compat click')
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
