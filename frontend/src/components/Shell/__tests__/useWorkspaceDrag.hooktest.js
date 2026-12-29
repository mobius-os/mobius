/* Exercise native drawer scroll handoff and the held-pin touch reservation lifecycle. */
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { renderHook } from '../../ChatView/hooks/__tests__/react-hook-shim.mjs'
import useWorkspaceDrag from '../useWorkspaceDrag.js'
import { watchHeldTouchPan } from '../heldTouchPan.js'
import { holdDocument, holdHost } from './holdPulseDom.mjs'

function eventSurface() {
  const listeners = new Map()
  return {
    addEventListener(type, callback) {
      if (!listeners.has(type)) listeners.set(type, new Set())
      listeners.get(type).add(callback)
    },
    removeEventListener(type, callback) { listeners.get(type)?.delete(callback) },
    listenerCount(type) { return listeners.get(type)?.size || 0 },
    fire(type, event) {
      for (const callback of [...(listeners.get(type) || [])]) callback(event)
    },
  }
}

function harness(t, {
  pinned = true,
  acceptReorder = true,
  dragKey = 'chat:pin',
  drawerKey,
  otherGestures = [],
  inSidewaysRow = false,
} = {}) {
  const restorers = []
  const window = eventSurface()
  const document = { ...eventSurface(), body: { style: {} }, getElementById: () => null, ...holdDocument() }
  for (const [name, value] of Object.entries({ window, document, getComputedStyle: () => ({ position: 'static' }) })) {
    const original = Object.getOwnPropertyDescriptor(globalThis, name)
    Object.defineProperty(globalThis, name, { configurable: true, value })
    restorers.push(() => {
      if (original) Object.defineProperty(globalThis, name, original)
      else delete globalThis[name]
    })
  }
  let now = 0
  let id = 0
  const timers = new Map()
  const frames = new Map()
  t.mock.method(performance, 'now', () => now)
  t.mock.method(globalThis, 'setTimeout', (callback, delay) => {
    timers.set(++id, { callback, at: now + delay })
    return id
  })
  t.mock.method(globalThis, 'clearTimeout', id => timers.delete(id))
  for (const [name, value] of Object.entries({
    requestAnimationFrame(callback) { frames.set(++id, callback); return id },
    cancelAnimationFrame(id) { frames.delete(id) },
  })) {
    const original = Object.getOwnPropertyDescriptor(globalThis, name)
    Object.defineProperty(globalThis, name, { configurable: true, value })
    restorers.push(() => {
      if (original) Object.defineProperty(globalThis, name, original)
      else delete globalThis[name]
    })
  }
  const scroller = {
    scrollTop: 200, clientHeight: 700, clientWidth: 340, currentCSSZoom: 1,
    getBoundingClientRect: () => ({ left: 0, top: 0, width: 340, height: 700 }),
  }
  const source = {
    ...eventSurface(),
    dataset: drawerKey ? { dragKey, drawerKey } : { dragKey }, style: {}, blur() {},
    hasAttribute: name => name === 'data-pinned-key' && pinned,
    releasePointerCapture() {},
    ...holdHost(),
    closest(selector) {
      if (selector === '[data-drag-key]') return source
      if (selector === '#navigation-drawer') return {}
      if (selector === '.drawer__scroll') return scroller
      if (selector === '[data-drawer-hscroll]') return inSidewaysRow ? {} : null
      return null
    },
  }
  // As every draggable row does while it is mounted.
  watchHeldTouchPan(source)
  const actions = { reorders: [], menus: [], closes: 0, pulses: 0 }
  const vibrate = Object.getOwnPropertyDescriptor(navigator, 'vibrate')
  Object.defineProperty(navigator, 'vibrate', { configurable: true, value: () => { actions.pulses += 1 } })
  restorers.push(() => {
    if (vibrate) Object.defineProperty(navigator, 'vibrate', vibrate)
    else delete navigator.vibrate
  })
  const hook = renderHook(useWorkspaceDrag, {
    dragActiveRef: { current: false },
    drawerRowGesturesRef: { current: new Map([[drawerKey || dragKey, { current: {
      beginReorder: args => { actions.reorders.push(args); return acceptReorder },
      openMenu: point => actions.menus.push(point),
      closeMenu: () => { actions.closes += 1 },
    } }], ...otherGestures]) },
  })
  t.after(() => {
    hook.unmount()
    actions.reorders.forEach(session => session.releaseHeldTouchPan?.())
    for (const restore of restorers.reverse()) restore()
  })
  function advance(ms) {
    const end = now + ms
    while (true) {
      const next = [...timers].filter(([, timer]) => timer.at <= end)
        .sort((a, b) => a[1].at - b[1].at)[0]
      if (!next) break
      timers.delete(next[0]); now = next[1].at; next[1].callback()
    }
    now = end
  }
  function pointer(type, dx = 0, dy = 0) {
    const event = {
      target: source, pointerId: 1, pointerType: 'touch', isPrimary: true,
      button: 0, clientX: 100 + dx, clientY: 400 + dy,
      preventDefault() {},
    }
    ;(type === 'pointerdown' ? document : window).fire(type, event)
  }
  function longPress(target) {
    let cancelled = false
    window.fire('contextmenu', { target, preventDefault() { cancelled = true }, stopImmediatePropagation() {} })
    return cancelled
  }
  // Whether the browser is kept from scrolling with this finger right now.
  function panBlocked(fingers = 1) {
    let prevented = false
    source.fire('touchmove', { touches: Array(fingers).fill({}), preventDefault() { prevented = true } })
    return prevented
  }
  return { scroller, source, actions, pointer, longPress, advance, frames, hook, panBlocked }
}

test('a moving pinned swipe keeps native ownership and cannot become a hold', t => {
  const h = harness(t)
  h.pointer('pointerdown'); h.advance(20)
  h.pointer('pointermove', 12, -9)
  h.advance(220); h.pointer('pointermove', 12, -30)
  assert.equal(h.scroller.scrollTop, 200, 'the pointer observer never writes a native scroll')
  assert.equal(h.panBlocked(), false)
  assert.equal(h.actions.reorders.length, 0)
  assert.equal(h.actions.menus.length, 0)
  h.pointer('pointercancel')
})

test('a thumb that rolls as it lands still holds a pin, and can move it after a pause', t => {
  const h = harness(t)
  h.pointer('pointerdown')
  h.advance(60); h.pointer('pointermove', 2, 4)
  h.advance(60); h.pointer('pointermove', 3, 7)
  h.advance(80)
  assert.equal(h.actions.menus.length, 1)
  h.advance(900); h.pointer('pointermove', 3, 30)
  assert.equal(h.actions.reorders.length, 1)
})

test('a trembling finger still holds a pin and can then move it', t => {
  const h = harness(t)
  h.pointer('pointerdown')
  for (let i = 1; i <= 30; i++) {
    h.advance(10); h.pointer('pointermove', 3 * Math.sin(i), 3 * Math.cos(i * 1.7))
  }
  assert.equal(h.actions.menus.length, 1)
  assert.equal(h.panBlocked(), true)
  h.pointer('pointermove', 0, 14)
  assert.equal(h.actions.reorders.length, 1)
})

test('a held pin that sets off sideways still reorders', t => {
  for (const [dx, dy] of [[14, -3], [-14, -3]]) {
    const h = harness(t)
    h.pointer('pointerdown'); h.advance(210)
    h.pointer('pointermove', dx, dy)
    assert.equal(h.actions.reorders.length, 1)
    h.actions.reorders[0].releaseHeldTouchPan()
  }
})

test('a pinned quick flick creates neither a JavaScript pan nor a competing glide', t => {
  const h = harness(t)
  h.pointer('pointerdown'); h.advance(20)
  h.pointer('pointermove', 0, -80)
  h.pointer('pointercancel') // Native panning takes over the pointer stream.
  assert.equal(h.scroller.scrollTop, 200)
  assert.equal(h.frames.size, 0)
  assert.equal(h.panBlocked(), false)
})

test('moving on from the open menu closes it and hands a pin to reorder', t => {
  const h = harness(t)
  h.pointer('pointerdown'); h.advance(210)
  h.pointer('pointermove', 0, -20)
  assert.equal(h.actions.menus.length, 1)
  assert.equal(h.actions.closes, 1)
  assert.equal(h.actions.reorders.length, 1)
  assert.equal(h.scroller.scrollTop, 200)
  assert.equal(h.panBlocked(), true, 'reorder inherits the held reservation')
  h.actions.reorders[0].releaseHeldTouchPan()
  assert.equal(h.panBlocked(), false)
})

test('a stationary hold opens actions before release and a settling finger keeps them', t => {
  const h = harness(t)
  h.pointer('pointerdown'); h.advance(210)
  h.pointer('pointermove', 4, 10)
  assert.equal(h.actions.menus.length, 1)
  assert.equal(h.panBlocked(), true)
  h.pointer('pointerup')
  assert.equal(h.actions.closes, 0, 'the release leaves the menu open')
  assert.equal(h.actions.reorders.length, 0)
  assert.equal(h.panBlocked(), false)
  assert.equal(h.frames.size, 0)
})

test('one hold pulses once, as its menu opens, whatever the finger does next', t => {
  const still = harness(t)
  still.pointer('pointerdown'); still.advance(199)
  assert.equal(still.actions.pulses, 0)
  still.advance(1)
  assert.equal(still.actions.menus.length, 1)
  assert.equal(still.actions.pulses, 1)
  still.advance(600); still.pointer('pointerup')
  assert.equal(still.actions.pulses, 1)

  const moved = harness(t)
  moved.pointer('pointerdown'); moved.advance(210); moved.pointer('pointermove', 0, -20)
  assert.equal(moved.actions.reorders.length, 1)
  assert.equal(moved.actions.pulses, 1, 'picking the item up adds none')

  const swiped = harness(t)
  swiped.pointer('pointerdown'); swiped.pointer('pointermove', 0, -80); swiped.advance(600)
  assert.equal(swiped.actions.pulses, 0)
})

// Cancelling the browser's long press is what makes Android vibrate for it.
test('the long press that lands on the held item is left uncancelled; any other is blocked', t => {
  const h = harness(t)
  h.pointer('pointerdown'); h.advance(210)
  assert.equal(h.source.held.length, 1, 'the hold put its target in the item')
  assert.equal(h.longPress(h.source.held[0]), false)
  assert.equal(h.longPress(h.source), true)
  h.pointer('pointerup')
  assert.equal(h.source.held.length, 0, 'the target leaves with the finger')
})

test('an ordinary row that travels vertically gives its menu up to scrolling', t => {
  const moved = harness(t, { pinned: false })
  moved.pointer('pointerdown'); moved.advance(210); moved.pointer('pointermove', 0, -20)
  assert.equal(moved.actions.closes, 1)

  const taken = harness(t, { pinned: false })
  taken.pointer('pointerdown'); taken.advance(210); taken.pointer('pointermove', 0, -10)
  taken.pointer('pointercancel')
  assert.equal(taken.actions.closes, 1, 'the browser scrolled before enough travel was reported')
})

test('a left close-swipe yields without reclaiming subsequent vertical movement', t => {
  const h = harness(t)
  h.pointer('pointerdown'); h.advance(20)
  h.pointer('pointermove', -20, -2)
  h.pointer('pointermove', -20, -60)
  assert.equal(h.scroller.scrollTop, 200)
  assert.equal(h.frames.size, 0)
})

test('ordinary rows leave scrolling to the browser', t => {
  const h = harness(t, { pinned: false })
  h.pointer('pointerdown'); h.advance(20)
  h.pointer('pointermove', 0, -80)
  assert.equal(h.scroller.scrollTop, 200)
  assert.equal(h.frames.size, 0)
})

test('native takeover clears the pinned observer without a competing momentum owner', t => {
  const h = harness(t)
  h.pointer('pointerdown'); h.advance(20)
  h.pointer('pointermove', 0, -80)
  h.pointer('pointercancel')
  assert.equal(h.frames.size, 0)
})

for (const end of ['pointercancel', 'unmount']) {
  test(`a held touch reservation is released on ${end}`, t => {
    const h = harness(t)
    h.pointer('pointerdown'); h.advance(210)
    assert.equal(h.panBlocked(), true)
    if (end === 'unmount') h.hook.unmount()
    else h.pointer(end)
    assert.equal(h.panBlocked(), false)
  })
}

test('a rejected reorder handoff releases the held reservation', t => {
  const h = harness(t, { acceptReorder: false })
  h.pointer('pointerdown'); h.advance(210); h.pointer('pointermove', 0, -20)
  assert.equal(h.actions.reorders.length, 1)
  assert.equal(h.panBlocked(), false)
})

test('the held one-finger reservation does not block a two-finger pinch', t => {
  const h = harness(t)
  h.pointer('pointerdown'); h.advance(210)
  assert.equal(h.panBlocked(2), false)
  h.pointer('pointercancel')
  assert.equal(h.panBlocked(), false)
})

test('a quick pin press stays nonblocking before the shared hold threshold', t => {
  const h = harness(t)
  h.pointer('pointerdown')
  assert.equal(h.panBlocked(), false)
  h.advance(199)
  assert.equal(h.panBlocked(), false)
  h.pointer('pointermove', 0, -9)
  h.advance(100)
  assert.equal(h.panBlocked(), false, 'intentional motion retires the stationary hold')
  assert.equal(h.actions.reorders.length, 0)
  h.pointer('pointercancel')
})

// A pinned app is both a Pinned row and an Apps-row icon under the same drag
// key; each element names its own gesture handler, so a held icon opens the
// icon's menu rather than the row's.
test('a long hold opens the menu of the element pressed, not another with its drag key', t => {
  const rowMenus = []
  const h = harness(t, {
    pinned: false,
    dragKey: 'app:7',
    drawerKey: 'apps-strip:7',
    otherGestures: [['app:7', { current: { openMenu: point => rowMenus.push(point) } }]],
  })
  h.pointer('pointerdown'); h.advance(700)
  assert.equal(h.actions.menus.length, 1, 'the pressed icon opens its menu')
  assert.equal(rowMenus.length, 0, 'the Pinned row with the same app stays closed')
  h.pointer('pointerup')
})

// An Apps-row icon sits in a sideways-panning row. After a stationary hold it
// reserves one-finger movement like a pinned row, so the browser cannot take
// the drag into a pane as a scroll; a quick swipe keeps native panning.
test('an Apps-row icon reserves the finger only after a stationary hold', t => {
  const quick = harness(t, { pinned: false, dragKey: 'app:7', drawerKey: 'apps-strip:7', inSidewaysRow: true })
  quick.pointer('pointerdown'); quick.advance(100)
  assert.equal(quick.panBlocked(), false, 'a quick swipe stays native')
  quick.pointer('pointercancel')
})

test('a held Apps-row icon blocks native panning until the gesture ends', t => {
  const h = harness(t, { pinned: false, dragKey: 'app:7', drawerKey: 'apps-strip:7', inSidewaysRow: true })
  h.pointer('pointerdown'); h.advance(210)
  assert.equal(h.panBlocked(), true, 'the hold reserves one-finger movement')
  h.pointer('pointerup')
  assert.equal(h.panBlocked(), false, 'release hands panning back')
})
