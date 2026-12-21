// An app marks where Möbius draws its key request card (runtime/keySpots.js):
// the frame reports only the spot's place and the part of the page it shows
// in, follows them as they move, takes the height the shell tells it, scrolls
// the card's focused control into view when asked, and withdraws the spot
// when unmarked.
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
    document: Object.getOwnPropertyDescriptor(globalThis, 'document'),
    style: globalThis.getComputedStyle,
  }
  // A page 600 by 800: the root and body let overflow show, so the viewport
  // alone clips unless a test nests the spot in a scroll container.
  const root = { clientWidth: 600, clientHeight: 800, style: {} }
  Object.defineProperty(globalThis, 'document', {
    configurable: true, value: { documentElement: root, body: { parentElement: root, style: {} } },
  })
  globalThis.getComputedStyle = node => ({ overflowX: 'visible', overflowY: 'visible', position: 'static', ...node.style })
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
  if (saved.document) Object.defineProperty(globalThis, 'document', saved.document)
  else delete globalThis.document
  globalThis.getComputedStyle = saved.style
})

function element(box, parentElement = globalThis.document.body) {
  return { isConnected: true, style: { height: '' }, box, parentElement, getBoundingClientRect() { return this.box } }
}

const VIEWPORT = { top: 0, left: 0, bottom: 800, right: 600, room: 800 }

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
    type: 'moebius:key-spot', id: 'spot-1', key: 'slack-app-token', rect: { top: 120, left: 24, width: 520 }, clip: VIEWPORT,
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
  assert.deepEqual(posted.at(-1), { type: 'moebius:key-spot', id: 'spot-1', key: 'slack-app-token', rect: null, clip: null })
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

test("a spot in a scroll container reports the part of the page it shows in, as that scrolls", () => {
  // The app's setup region scrolls below its own 56 px header; the spot sits in it.
  const body = globalThis.document.body
  const region = {
    parentElement: body, style: { overflowY: 'auto', overflowX: 'hidden' },
    clientTop: 1, clientLeft: 0, clientWidth: 560, clientHeight: 700,
    getBoundingClientRect: () => ({ top: 55, left: 20, width: 560, height: 702 }),
  }
  const keys = makeKeys()
  const spot = element({ top: 300, left: 40, width: 400 }, region)
  keys.showRequestIn(spot, 'slack-app-token')
  assert.deepEqual(posted.at(-1).clip, { top: 56, left: 20, bottom: 756, right: 580, room: 700 })

  // Scrolled up past the header: the place moves, the clip stays, and the
  // shell cuts the card at the region's top edge instead of over the header.
  spot.box = { top: 20, left: 40, width: 400 }
  nextFrame()
  assert.deepEqual(posted.at(-1).rect, { top: 20, left: 40, width: 400 })
  assert.equal(posted.at(-1).clip.top, 56)

  // The region itself resized: only the clip changed, and that is reported too.
  region.clientHeight = 300
  nextFrame()
  assert.equal(posted.at(-1).clip.bottom, 356)
  assert.equal(posted.at(-1).clip.room, 300)

  // A fixed-position ancestor is out of its own ancestors' overflow.
  const fixed = { parentElement: region, style: { position: 'fixed' }, getBoundingClientRect: () => ({}) }
  keys.showRequestIn(element({ top: 10, left: 0, width: 300 }, fixed), 'other-key')
  nextFrame()
  assert.equal(posted.at(-1).key, 'other-key')
  assert.deepEqual(posted.at(-1).clip, VIEWPORT)
})

test('focus moving into the card scrolls just the focused control into view, at the card\'s new height', () => {
  const keys = makeKeys()
  const spot = element({ top: 900, left: 24, width: 520 })
  const scrolled = []
  spot.style.scrollMarginTop = '4px'
  spot.scrollIntoView = options => scrolled.push({ options, top: spot.style.scrollMarginTop, bottom: spot.style.scrollMarginBottom, height: spot.style.height })
  keys.showRequestIn(spot, 'slack-app-token')
  // After Continue the card grew to 300 px and its paste field, 180 to 230
  // px down it, took focus below the fold.
  fromShell({ type: 'moebius:key-spot-reveal', id: 'spot-1', height: 300, from: 180, to: 230 })
  assert.deepEqual(scrolled, [{ options: { block: 'nearest', inline: 'nearest' }, top: '-180px', bottom: '-70px', height: '300px' }])
  // The page's own scroll margin is back afterwards.
  assert.equal(spot.style.scrollMarginTop, '4px')
  assert.equal(spot.style.scrollMarginBottom, undefined)
  // A band past the card's edges is held inside it; an unknown spot is ignored.
  fromShell({ type: 'moebius:key-spot-reveal', id: 'spot-1', height: 300, from: -40, to: 9000 })
  assert.deepEqual([scrolled[1].top, scrolled[1].bottom], ['0px', '0px'])
  fromShell({ type: 'moebius:key-spot-reveal', id: 'spot-9', height: 300, from: 0, to: 10 })
  assert.equal(scrolled.length, 2)
})

test("a sticky or fixed header the app declares with scroll-padding is kept clear of the card", () => {
  const body = globalThis.document.body
  // A header sticky inside the scroller, declared the standard way.
  const region = {
    parentElement: body, style: { overflowY: 'auto', scrollPaddingTop: '48px', scrollPaddingBottom: '10%' },
    clientTop: 0, clientLeft: 0, clientWidth: 600, clientHeight: 700,
    getBoundingClientRect: () => ({ top: 100, left: 0, width: 600, height: 700 }),
  }
  const keys = makeKeys()
  keys.showRequestIn(element({ top: 300, left: 40, width: 400 }, region), 'a-key')
  assert.deepEqual(posted.at(-1).clip, { top: 148, left: 0, bottom: 730, right: 600, room: 582 })

  // overflow: clip is no scroll container, so its scroll-padding means nothing.
  const clipped = { ...region, style: { overflowY: 'clip', scrollPaddingTop: '48px' } }
  keys.showRequestIn(element({ top: 300, left: 40, width: 400 }, clipped), 'b-key')
  nextFrame()
  assert.deepEqual(posted.find(message => message.key === 'b-key').clip, { top: 100, left: 0, bottom: 800, right: 600, room: 700 })
})

test("a header fixed over a scrolling page, declared on the root, is kept clear too", () => {
  globalThis.document.documentElement.style.scrollPaddingTop = '56px'
  const keys = makeKeys()
  keys.showRequestIn(element({ top: 30, left: 0, width: 300 }), 'a-key')
  assert.deepEqual(posted.at(-1).clip, { top: 56, left: 0, bottom: 800, right: 600, room: 744 })
})

test("a page's own header padding is intersected with a scroller that already starts below it", () => {
  // A 64 px fixed header declared on the root; the setup scroller starts at y 100.
  globalThis.document.documentElement.style.scrollPaddingTop = '64px'
  const body = globalThis.document.body
  const region = {
    parentElement: body, style: { overflowY: 'auto' },
    clientTop: 0, clientLeft: 0, clientWidth: 600, clientHeight: 600,
    getBoundingClientRect: () => ({ top: 100, left: 0, width: 600, height: 600 }),
  }
  const keys = makeKeys()
  keys.showRequestIn(element({ top: 110, left: 0, width: 300 }, region), 'a-key')
  // The scroller's own top, not 164: a control at y 117 stays visible.
  assert.deepEqual(posted.at(-1).clip, { top: 100, left: 0, bottom: 700, right: 600, room: 600 })
})

test('a header padding the browser keeps unresolved (calc, max) is resolved against the scroller, once', () => {
  const root = globalThis.document.documentElement
  const attached = new Set()
  let probes = 0
  // The browser's part: a width set on the probe's inner box resolves against
  // the probe's own width (the scroller's height here).
  const resolve = (value, size) => ({
    'calc(10% + 24px)': size * 0.1 + 24,
    'max(10%, 30px)': Math.max(size * 0.1, 30),
  })[value]
  globalThis.document.createElement = () => {
    const node = {
      style: {}, children: [],
      appendChild(child) { child.parent = node; node.children.push(child) },
      remove() { attached.delete(node) },
      getBoundingClientRect() { return { width: resolve(node.style.width, parseFloat(node.parent.style.cssText.match(/width:([\d.]+)px/)[1])) } },
    }
    Object.defineProperty(node.style, 'cssText', { writable: true, value: '' })
    probes += 1
    return node
  }
  root.appendChild = node => attached.add(node)

  const body = globalThis.document.body
  const region = {
    parentElement: body, style: { overflowY: 'auto', scrollPaddingTop: 'calc(10% + 24px)', scrollPaddingBottom: 'max(10%, 30px)' },
    clientTop: 0, clientLeft: 0, clientWidth: 600, clientHeight: 250,
    getBoundingClientRect: () => ({ top: 200, left: 0, width: 600, height: 250 }),
  }
  const keys = makeKeys()
  keys.showRequestIn(element({ top: 220, left: 0, width: 300 }, region), 'a-key')
  // 10% of 250 + 24 = 49 below the scroller's top, max(25, 30) = 30 above its bottom.
  assert.deepEqual(posted.at(-1).clip, { top: 249, left: 0, bottom: 420, right: 600, room: 171 })
  assert.equal(attached.size, 0)
  const made = probes
  nextFrame()
  assert.equal(probes, made)
})
