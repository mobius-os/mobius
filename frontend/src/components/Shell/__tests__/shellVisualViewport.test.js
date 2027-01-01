import test from 'node:test'
import assert from 'node:assert/strict'

import { fitShellToVisualViewport, keepShellInVisualViewport } from '../useShellVisualViewport.js'

function fakeShell(layoutHeight, zoom = 1) {
  const properties = new Map()
  return {
    style: {
      setProperty: (name, value) => properties.set(name, value),
      removeProperty: name => properties.delete(name),
    },
    get clientHeight() {
      const framed = Number.parseFloat(properties.get('height'))
      return Number.isFinite(framed) ? framed : layoutHeight
    },
    offsetWidth: 1000,
    get offsetHeight() { return this.clientHeight },
    currentCSSZoom: zoom,
    getBoundingClientRect() {
      return {
        left: 0,
        top: 0,
        width: 1000 * zoom,
        height: this.clientHeight * zoom,
      }
    },
    property: name => properties.get(name),
  }
}

test('a keyboard overlay fits the shell to the visible viewport', () => {
  const root = fakeShell(860)
  assert.equal(fitShellToVisualViewport(root, {
    height: 492,
    offsetTop: 44,
  }), true)
  assert.equal(root.property('top'), '44px')
  assert.equal(root.property('bottom'), 'auto')
  assert.equal(root.property('height'), '492px')

  assert.equal(root.property('--shell-bottom-inset'), '0px',
    'the keyboard covers the Home indicator, so the composer drops its inset')
})

test('desktop author zoom is not mistaken for a software keyboard', () => {
  const root = fakeShell(1000, 0.9)
  assert.equal(fitShellToVisualViewport(root, {
    height: 900,
    offsetTop: 0,
  }), false)
  assert.equal(root.property('height'), undefined)
})

test('the keyboard threshold remains a painted-pixel policy under author zoom', () => {
  const root = fakeShell(1000, 0.9)
  assert.equal(fitShellToVisualViewport(root, {
    height: 821,
    offsetTop: 0,
  }), false)
  assert.equal(root.property('height'), undefined)
})

test('keyboard viewport dimensions cross into zoomed layout space once', () => {
  const root = fakeShell(1000, 0.9)
  assert.equal(fitShellToVisualViewport(root, {
    height: 540,
    offsetTop: 45,
  }), true)
  assert.equal(root.property('top'), '50px')
  assert.equal(root.property('height'), '600px')
})

test('open, close, and open again always remeasure the unframed shell', () => {
  const root = fakeShell(860)
  const keyboardOpen = { height: 492, offsetTop: 0 }

  assert.equal(fitShellToVisualViewport(root, keyboardOpen), true)
  assert.equal(root.property('height'), '492px')

  assert.equal(fitShellToVisualViewport(root, { height: 860, offsetTop: 0 }), false)
  assert.equal(root.property('height'), undefined)

  assert.equal(fitShellToVisualViewport(root, keyboardOpen), true)
  assert.equal(root.property('height'), '492px')
})

test('ordinary layout resizing and small browser chrome keep the CSS frame', () => {
  const resizedRoot = fakeShell(492)
  assert.equal(fitShellToVisualViewport(resizedRoot, { height: 492 }), false)
  assert.equal(resizedRoot.property('height'), undefined)

  const chromeRoot = fakeShell(860)
  assert.equal(fitShellToVisualViewport(chromeRoot, { height: 781 }), false)
  assert.equal(chromeRoot.property('height'), undefined)
})

test('closing the keyboard or panning above it never leaves a stale composer inset', () => {
  const root = fakeShell(860)
  // iOS can pan the visual viewport by the whole keyboard height.
  fitShellToVisualViewport(root, { height: 492, offsetTop: 368 })
  assert.equal(root.property('--shell-bottom-inset'), '0px')
  assert.equal(fitShellToVisualViewport(root, { height: 860 }), false)
  assert.equal(root.property('--shell-bottom-inset'), undefined,
    'a closed keyboard falls back to the CSS safe-area value')
})

// iOS with the keyboard up: the page is panned until scrollTo returns it.
function pannedPhone({ offsetTop = 301, focusInContent = true, scale = 1, field = {} } = {}) {
  const viewport = Object.assign(new EventTarget(), { height: 511, offsetTop, scale })
  const frames = []
  const win = Object.assign(new EventTarget(), {
    visualViewport: viewport,
    document: { activeElement: field, body: {} },
    getComputedStyle: el => ({ overflowY: el.overflowY || 'visible' }),
    resets: 0,
    requestAnimationFrame: callback => frames.push(callback),
    cancelAnimationFrame: () => { frames.length = 0 },
    scrollTo(_x, y) {
      win.resets += 1
      viewport.offsetTop = y
      viewport.dispatchEvent(new Event('scroll'))
    },
  })
  const root = fakeShell(812)
  const stop = keepShellInVisualViewport({
    root,
    getContent: () => ({ contains: node => focusInContent && node === field }),
    win,
  })
  return {
    root, viewport, win, stop,
    settle() {
      for (let i = 0; frames.length; i += 1) {
        assert.ok(i < 10, 'returning the page must not keep scheduling itself')
        frames.shift()()
      }
    },
    touch(type, count) {
      win.dispatchEvent(Object.assign(new Event(type), { touches: Array(count).fill({}) }))
    },
    // Drags one finger over `target` through each [x, y]; returns which moves
    // were refused.
    drag(target, ...points) {
      const send = (type, touches) => {
        const event = new Event(type, { cancelable: type === 'touchmove' })
        Object.defineProperty(event, 'target', { value: target })
        win.dispatchEvent(Object.assign(event, { touches }))
        return event.defaultPrevented
      }
      send('touchstart', [{ clientX: 0, clientY: 0 }])
      const refused = points.map(([clientX, clientY]) => send('touchmove', [{ clientX, clientY }]))
      send('touchend', [])
      return refused
    },
  }
}

test('typing in refitted content returns the page iOS panned behind the keyboard', () => {
  const phone = pannedPhone()
  phone.settle()
  assert.equal(phone.viewport.offsetTop, 0)
  assert.equal(phone.win.resets, 1)
  assert.equal(phone.root.property('top'), '0px')
  assert.equal(phone.root.property('height'), '511px')
})

test('a field outside the refitted content keeps the pan that reveals it', () => {
  const phone = pannedPhone({ focusInContent: false })
  phone.settle()
  assert.equal(phone.win.resets, 0)
  assert.equal(phone.root.property('top'), '301px', 'the shell still follows the pan')
})

test('a pinch-zoomed page keeps its pan', () => {
  const phone = pannedPhone({ scale: 1.5 })
  phone.settle()
  assert.equal(phone.win.resets, 0)
})

test('a drag is not fought: the page returns once the finger lifts', () => {
  const phone = pannedPhone({ offsetTop: 0 })
  phone.touch('touchstart', 1)
  phone.viewport.offsetTop = 120
  phone.viewport.dispatchEvent(new Event('scroll'))
  phone.settle()
  assert.equal(phone.win.resets, 0)
  assert.equal(phone.root.property('top'), '120px')

  phone.touch('touchend', 0)
  phone.settle()
  assert.equal(phone.viewport.offsetTop, 0)
  assert.equal(phone.root.property('top'), '0px')
})

test('stopping releases the shell frame and every listener', () => {
  const phone = pannedPhone()
  phone.settle()
  phone.stop()
  assert.equal(phone.root.property('height'), undefined)
  phone.viewport.offsetTop = 200
  phone.viewport.dispatchEvent(new Event('scroll'))
  phone.touch('touchend', 0)
  phone.settle()
  assert.equal(phone.root.property('top'), undefined)
  assert.equal(phone.win.resets, 1)
  assert.deepEqual(phone.drag(still, [0, -8]), [false])
})

const still = { scrollTop: 0, scrollHeight: 300, clientHeight: 300 }
const list = scrollTop => ({
  overflowY: 'auto', scrollTop, scrollHeight: 900, clientHeight: 300, parentElement: still,
})

test('with the keyboard up, a drag nothing can scroll does not pan the page', () => {
  const phone = pannedPhone()
  phone.settle()
  assert.deepEqual(phone.drag(still, [0, -8], [0, -90]), [true, true])
  assert.deepEqual(phone.drag(still, [0, 8]), [true])
  const shortTranscript = { overflowY: 'auto', scrollTop: 0, scrollHeight: 301, clientHeight: 300 }
  assert.deepEqual(phone.drag(shortTranscript, [0, -8]), [true])
})

test('messages still scroll with the keyboard up, until they have no travel left', () => {
  const phone = pannedPhone()
  phone.settle()
  const message = scrollTop => ({ ...still, parentElement: list(scrollTop) })
  assert.deepEqual(phone.drag(message(200), [0, -8], [0, 40]), [false, false])
  assert.deepEqual(phone.drag(message(0), [0, -8]), [false])
  assert.deepEqual(phone.drag(message(0), [0, 8]), [true], 'already at the top')
  assert.deepEqual(phone.drag(message(600), [0, -8]), [true], 'already at the end')
  const clipped = { scrollTop: 0, scrollHeight: 900, clientHeight: 300, overflowY: 'hidden' }
  assert.deepEqual(phone.drag(clipped, [0, -8]), [true], 'clipped overflow cannot scroll')
})

test('a wobble before a pull or during a tap does not decide the gesture', () => {
  const phone = pannedPhone()
  phone.settle()
  const newest = { ...still, parentElement: list(600) }
  assert.deepEqual(phone.drag(newest, [0, -1], [0, 40]), [false, false], 'the pull still scrolls back')
  assert.deepEqual(phone.drag(still, [0, -1], [1, -3]), [false, false], 'the tap keeps its click')
  assert.deepEqual(phone.drag(still, [0, -1], [0, -6]), [false, true], 'a real drag is still refused')
})

test('sideways swipes and selection drags are left to their owners', () => {
  const phone = pannedPhone()
  phone.settle()
  assert.deepEqual(phone.drag(still, [20, -5], [60, -8]), [false, false])
  phone.win.getSelection = () => ({ isCollapsed: false })
  assert.deepEqual(phone.drag(still, [0, -8]), [false])

  // A long press selects a word under a finger that is already down.
  const pressed = pannedPhone()
  pressed.settle()
  let selected = false
  pressed.win.getSelection = () => ({ isCollapsed: !selected })
  pressed.win.addEventListener('touchmove', () => { selected = true })
  assert.deepEqual(pressed.drag(still, [0, -1], [0, -20]), [false, false])
})

test('drags are only refused while the keyboard is up over refitted content', () => {
  const outside = pannedPhone({ focusInContent: false })
  outside.settle()
  assert.deepEqual(outside.drag(still, [0, -8]), [false])

  const phone = pannedPhone()
  phone.settle()
  Object.assign(phone.viewport, { height: 812, offsetTop: 0 })
  phone.viewport.dispatchEvent(new Event('resize'))
  phone.settle()
  assert.deepEqual(phone.drag(still, [0, -8]), [false], 'keyboard closed')
})

test('an app frame keeps its pan: its touches never reach the shell', () => {
  const phone = pannedPhone({ field: { tagName: 'IFRAME' } })
  phone.settle()
  assert.equal(phone.win.resets, 0)
  assert.equal(phone.root.property('top'), '301px')
})
