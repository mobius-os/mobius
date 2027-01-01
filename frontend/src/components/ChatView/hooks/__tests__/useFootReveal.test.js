/**
 * The pinned foot rows follow the reader's scroll direction like a mobile
 * browser's toolbar: scrolling up sinks them by the pixels moved, scrolling
 * down raises them by the same, at the bottom they are always shown, only the
 * reader's own scrolling moves them, and they never move the transcript.
 */
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { renderHook } from './react-hook-shim.mjs'
import useFootReveal, {
  FOOT_REVEAL_SHOWN,
  READER_SCROLL_WINDOW_MS,
  activatesOnSpace,
  editsText,
  footRevealFraction,
  footRevealStep,
  layerTravel,
  readerScrollMotion,
} from '../useFootReveal.js'

const H = 142
// A reader in the history of a 5000px transcript in an 800px view.
const at = (scrollTop, extra = {}) => ({
  scrollTop, scrollHeight: 5000, clientHeight: 800, height: H, mode: 'ANCHOR_AT', readerScrolled: true, ...extra,
})
const run = (frames, start = FOOT_REVEAL_SHOWN) => frames.reduce(footRevealStep, start)
const BOTTOM = 4200

test('scrolling up sinks the rows by the pixels moved, clamped at their height', () => {
  const base = run([at(BOTTOM, { mode: 'FOLLOW_BOTTOM' })])
  assert.equal(base.offset, 0)
  assert.equal(run([at(BOTTOM - 30)], base).offset, 30)
  assert.equal(run([at(BOTTOM - 30), at(BOTTOM - 80)], base).offset, 80)
  assert.equal(run([at(BOTTOM - 200)], base).offset, H, 'gone at H, never beyond')
  assert.equal(footRevealFraction(run([at(BOTTOM - 71)], base)), 0.5)
})

test('scrolling down from anywhere in the history raises them progressively', () => {
  const hidden = run([at(3000), at(2000)])
  assert.equal(hidden.offset, H)
  const down30 = run([at(2030)], hidden)
  assert.equal(down30.offset, H - 30)
  const down80 = run([at(2080)], hidden)
  assert.equal(down80.offset, H - 80)
  assert.equal(run([at(2500)], hidden).offset, 0, 'fully back, never below 0')
  // Direction changes mid-way are followed exactly.
  assert.equal(run([at(2080), at(2040)], hidden).offset, H - 40)
})

test('at the physical bottom the rows are always fully shown', () => {
  const hidden = run([at(3000), at(2000)])
  // Even a programmatic arrival (scroll to bottom) shows them.
  assert.equal(run([at(BOTTOM, { readerScrolled: false })], hidden).offset, 0)
  assert.equal(run([at(BOTTOM - 1.5, { readerScrolled: false })], hidden).offset, 0, 'sub-pixel rest is the bottom')
  // Overscroll past the end too.
  assert.equal(run([at(BOTTOM + 40)], hidden).offset, 0)
})

test('programmatic scroll jumps do not count as the reader scrolling', () => {
  const half = run([at(3000), at(2930)])
  assert.equal(half.offset, 70)
  // An anchor repair, a restore or a follow write moves scrollTop with no reader input.
  assert.equal(run([at(1000, { readerScrolled: false })], half).offset, 70)
  assert.equal(run([at(3900, { readerScrolled: false })], half).offset, 70)
  // ...and the next reader frame measures from where the jump left the view.
  assert.equal(run([at(3900, { readerScrolled: false }), at(3890)], half).offset, 80)
})

test('a page prepended above a scrolling reader is not read as a jump back down', () => {
  // The reader scrolls up 20px while 3000px of older history lands above and
  // the controller compensates scrollTop by the same 3000px.
  const prev = run([at(800), at(700)])
  assert.equal(prev.offset, 100)
  const next = footRevealStep(prev, at(700 + 3000 - 20, { scrollHeight: 8000 }))
  assert.equal(next.offset, 120)
  // A reply growing below a scrolling reader does not inflate the motion either.
  assert.equal(readerScrollMotion({ scrollTop: 700, scrollHeight: 5000 }, { scrollTop: 680, scrollHeight: 5300 }), -20)
})

test('entering the live end shows them; following keeps them as they are', () => {
  const hidden = run([at(3000), at(2000)])
  // A send pins the new message, the jump to latest re-engages follow.
  assert.equal(run([at(2000, { mode: 'PIN_USER_MSG', readerScrolled: false })], hidden).offset, 0)
  assert.equal(run([at(3500, { mode: 'FOLLOW_BOTTOM', readerScrolled: false })], hidden).offset, 0)
  // A streamed reply runs ahead of the follow by up to ~150px: no movement.
  const following = run([at(BOTTOM, { mode: 'FOLLOW_BOTTOM' })])
  const lag = run([at(BOTTOM - 150, { mode: 'FOLLOW_BOTTOM', readerScrolled: false, scrollHeight: 5000 })], following)
  assert.equal(lag.offset, 0)
  // The reader's own scroll up during a follow (mode still FOLLOW_BOTTOM until
  // the gesture settles) hides them, and the settle to ANCHOR_AT keeps that.
  const up = run([at(BOTTOM - 90, { mode: 'FOLLOW_BOTTOM' })], following)
  assert.equal(up.offset, 90)
  assert.equal(run([at(BOTTOM - 90, { mode: 'ANCHOR_AT', readerScrolled: false })], up).offset, 90)
})

test('a change in the rows height keeps how hidden they are', () => {
  const half = run([at(3000), at(2929)])
  assert.equal(footRevealFraction(half), 0.5)
  const grown = footRevealStep(half, at(2929, { height: 2 * H, readerScrolled: false }))
  assert.equal(footRevealFraction(grown), 0.5)
  assert.equal(footRevealStep(half, at(2929, { height: 0 })).offset, 0, 'no rows, nothing to hide')
})

test('what a row opens keeps a partly sunk row where it was tapped', () => {
  // A Goal row 10px sunk opens details 330px tall. Keeping the share, as for a
  // row that came, sank the row and its details out of sight as they opened.
  const sunk = run([at(3000), at(2990)])
  assert.equal(sunk.offset, 10)
  const still = extra => at(2990, { readerScrolled: false, ...extra })
  const open = footRevealStep(sunk, still({ height: H + 330, opened: true }))
  assert.equal(open.offset, 10, 'the row did not move as it opened')
  const taller = footRevealStep(open, still({ height: H + 350, opened: true }))
  assert.equal(taller.offset, 10, 'nor as its details changed')
  assert.equal(footRevealStep(taller, still({ opened: false })).offset, 10, 'nor as it closed')
  // Scrolled out of sight with it open, the rows stay out of sight as it closes.
  const gone = run([at(2000, { height: H + 330, opened: true })], open)
  assert.equal(footRevealFraction(gone), 1)
  assert.equal(footRevealFraction(footRevealStep(gone, at(2000, { readerScrolled: false }))), 1)
  // A fraction of a pixel in a height between never makes them count as partly sunk.
  const uneven = footRevealStep(run([at(3000), at(2000)]), at(2000, { height: 100.5, readerScrolled: false }))
  assert.equal(footRevealFraction(footRevealStep(uneven, at(2000, { height: 400.5, opened: true, readerScrolled: false }))), 1)
  const partly = run([at(2990 - H - 40, { height: H + 330, opened: true })], open)
  assert.equal(footRevealFraction(footRevealStep(partly, at(2990 - H - 40, { readerScrolled: false }))), 1)
})

test('reduced motion snaps hidden or shown by direction, with no slide', () => {
  const rm = extra => at(extra.scrollTop, { reducedMotion: true, ...extra })
  const up = run([rm({ scrollTop: 3000 }), rm({ scrollTop: 2995 })])
  assert.equal(up.offset, H)
  assert.equal(run([rm({ scrollTop: 2996 })], up).offset, 0)
  assert.equal(run([rm({ scrollTop: 2995, readerScrolled: false })], up).offset, H)
})

function fakeEl() {
  const attrs = new Map()
  const vars = new Map()
  return {
    inert: false,
    offsetHeight: 136,
    offsetTop: 0,
    style: { setProperty: (name, value) => vars.set(name, value) },
    setAttribute: (name, value) => attrs.set(name, value),
    removeAttribute: name => attrs.delete(name),
    v: name => vars.get(name),
    hidden: () => attrs.has('data-hidden'),
  }
}

function fakeScroller({ scrollTop }) {
  const listeners = new Map()
  return {
    scrollHeight: 5000, clientHeight: 800, children: [], dataset: { scrollMode: 'FOLLOW_BOTTOM' },
    addEventListener: (type, fn) => listeners.set(type, fn),
    removeEventListener: type => listeners.delete(type),
    listening: () => listeners.size > 0,
    emit: (type, event = {}) => listeners.get(type)?.(event),
    // Reading position is all the hook may do: any write would throw.
    get scrollTop() { return scrollTop },
    set scrollTop(_) { throw new Error('the foot must never move the transcript') },
    scrollTo() { throw new Error('the foot must never move the transcript') },
    scrollBy() { throw new Error('the foot must never move the transcript') },
    move(top) { scrollTop = top; listeners.get('scroll')?.() },
  }
}

function withWindow(run) {
  const saved = { window: globalThis.window, now: performance.now }
  const frames = []
  const windowListeners = new Map()
  let clock = 1000
  performance.now = () => clock
  globalThis.window = {
    requestAnimationFrame: fn => frames.push(fn),
    cancelAnimationFrame: () => {},
    matchMedia: () => ({ matches: false, addEventListener() {}, removeEventListener() {} }),
    getComputedStyle: () => ({ marginBottom: '6px' }),
    addEventListener: (type, fn) => windowListeners.set(type, fn),
    removeEventListener: type => windowListeners.delete(type),
  }
  try {
    return run({
      flush: () => { for (const fn of frames.splice(0)) fn() },
      advance: ms => { clock += ms },
      windowListening: () => windowListeners.size > 0,
    })
  } finally {
    globalThis.window = saved.window
    performance.now = saved.now
  }
}

test('the hook moves the rows per frame from reader scrolls only, and restores them on teardown', () => {
  withWindow(({ flush, advance, windowListening }) => {
    const foot = fakeEl()
    const layer = fakeEl() // 136px + 6px gap = 142px of travel
    const scroller = fakeScroller({ scrollTop: BOTTOM })
    const { unmount } = renderHook(() => useFootReveal({ current: scroller }, { current: foot }, { current: layer }, true))
    assert.equal(foot.v('--foot-hide'), '0px')

    scroller.emit('wheel')
    scroller.move(BOTTOM - 30)
    assert.equal(foot.v('--foot-hide'), '0px', 'nothing changes before the next frame')
    flush()
    assert.equal(foot.v('--foot-hide'), '30px')
    assert.equal(layer.inert, false)

    advance(100) // momentum: later scroll events keep the gesture open
    scroller.move(BOTTOM - 80)
    flush()
    assert.equal(foot.v('--foot-hide'), '80px')
    assert.equal(foot.v('--foot-hide-fraction'), '0.563')
    assert.equal(layer.inert, false, 'half-sunk rows still take taps on what shows')

    advance(100)
    scroller.move(BOTTOM - 110)
    flush()
    assert.equal(foot.v('--foot-hide-fraction'), '0.775')
    assert.equal(layer.inert, false, 'nor do 32px of them, about a whole row, go dead')

    scroller.move(BOTTOM - 132)
    flush()
    assert.equal(foot.v('--foot-hide'), '132px')
    assert.equal(layer.inert, true, 'a sliver takes no taps')
    assert.equal(layer.hidden(), true)

    // Past the quiet edge a scroll is programmatic and moves nothing.
    advance(READER_SCROLL_WINDOW_MS + 1)
    scroller.move(1200)
    flush()
    assert.equal(foot.v('--foot-hide'), '132px')

    // A finger on the glass makes it the reader's again; down raises them.
    scroller.emit('touchstart', { type: 'touchstart', touches: [{}] })
    scroller.emit('touchmove', { type: 'touchmove', touches: [{}] })
    advance(5000)
    scroller.move(1230)
    flush()
    assert.equal(foot.v('--foot-hide'), '102px')
    assert.equal(layer.inert, false)
    scroller.emit('touchend', { type: 'touchend', touches: [] })

    // The controller re-engaging follow (the jump to latest) shows them.
    advance(5000)
    scroller.dataset.scrollMode = 'ANCHOR_AT'
    scroller.move(1100)
    flush()
    scroller.dataset.scrollMode = 'FOLLOW_BOTTOM'
    scroller.move(1100)
    flush()
    assert.equal(foot.v('--foot-hide'), '0px')

    unmount()
    assert.equal(scroller.listening(), false)
    assert.equal(windowListening(), false)
    assert.equal(foot.v('--foot-hide'), '0px', 'a torn-down hook never leaves rows hidden')
    assert.equal(layer.inert, false)
  })
})

test('a composer line keeps hidden rows hidden in the layout that grew it', () => {
  // ResizeObserver reports the grown composer after layout and before paint.
  // Waiting for the next frame painted the new line's worth of hidden rows
  // above the view bottom: the Goal row peeked on every line the owner typed.
  withWindow(({ flush }) => {
    const savedObserver = globalThis.ResizeObserver
    const observers = []
    globalThis.ResizeObserver = class {
      constructor(callback) { observers.push(callback) }
      observe() {}
      disconnect() {}
    }
    try {
      const foot = fakeEl()
      const layer = fakeEl()
      const scroller = fakeScroller({ scrollTop: BOTTOM })
      renderHook(() => useFootReveal({ current: scroller }, { current: foot }, { current: layer }, true))
      scroller.emit('wheel')
      scroller.move(BOTTOM - 400)
      flush()
      assert.equal(foot.v('--foot-hide-fraction'), '1', 'the reader sank the rows')

      foot.offsetHeight += 24 // a new composer line; the rows' rest rises with it
      for (const callback of observers) callback([])
      assert.equal(foot.v('--foot-hide'), '160px', 'they travel the extra line before paint')
      assert.equal(foot.v('--foot-hide-fraction'), '1')
      flush()
      assert.equal(foot.v('--foot-hide'), '160px')
    } finally {
      globalThis.ResizeObserver = savedObserver
    }
  })
})

test('whatever opens in the foot, sunk rows stay put, and covered rows never take focus', () => {
  withWindow(({ flush }) => {
    const savedObserver = globalThis.ResizeObserver
    const observers = []
    globalThis.ResizeObserver = class {
      constructor(callback) { observers.push(callback) }
      observe() {}
      disconnect() {}
    }
    // Rows of 142px (gap included) above a 164px composer. Each step scrolls up by a number of pixels, opens a row's
    // details (330px, in the rows) or opens a queued message (240px, below them). Returns where the rows end up.
    const after = (...steps) => {
      observers.length = 0
      const foot = fakeEl()
      const layer = fakeEl()
      foot.offsetHeight = 300
      let opened = false
      foot.querySelector = () => (opened ? {} : null)
      let top = BOTTOM - 100
      const scroller = fakeScroller({ scrollTop: top })
      renderHook(() => useFootReveal({ current: scroller }, { current: foot }, { current: layer }, true))
      flush()
      for (const step of steps) {
        if (typeof step === 'number') {
          scroller.emit('wheel')
          scroller.move(top -= step)
        } else {
          opened = true
          foot.offsetHeight += step === 'details' ? 330 : 240
          if (step === 'details') layer.offsetHeight += 330
          for (const callback of observers) callback([])
        }
        flush()
      }
      return [foot.v('--foot-hide'), layer.inert ? 'inert' : 'usable']
    }
    try {
      assert.deepEqual(after(10, 'details'), ['10px', 'usable'], 'the tapped row stays where it was')
      assert.deepEqual(after(20, 'queued'), ['20px', 'usable'], 'a queued message does not push the rows behind it')
      assert.deepEqual(after(135, 'queued'), ['135px', 'inert'], 'covered rows stay out of focus')
      assert.deepEqual(after('details', 465, 'queued'), ['465px', 'inert'], 'covered rows with their details open too')
      // 52px of the 472px still show: a small share of a tall stack, and more than a row.
      assert.deepEqual(after('details', 420), ['420px', 'usable'], 'a row in view takes taps, however tall what is below it')
      assert.deepEqual(after('details', 420, 'queued'), ['420px', 'usable'], 'with a queued message open too')
    } finally {
      globalThis.ResizeObserver = savedObserver
    }
  })
})

test('opening a command group by tap, click or Enter never moves hidden rows', () => {
  // The tapped header is held still by a scroll repair right after the tap.
  // Counting a tap as scrolling read that repair as the reader's own motion:
  // the hidden rows (the Goal, helpers, waits) rose or sank whenever a group
  // was opened or closed.
  withWindow(({ flush, advance }) => {
    const foot = fakeEl()
    const layer = fakeEl()
    const scroller = fakeScroller({ scrollTop: BOTTOM })
    const header = {}
    renderHook(() => useFootReveal({ current: scroller }, { current: foot }, { current: layer }, true))
    scroller.emit('wheel')
    scroller.move(BOTTOM - 600)
    flush()
    assert.equal(foot.v('--foot-hide'), '142px')
    advance(READER_SCROLL_WINDOW_MS + 1)

    scroller.emit('touchstart', { type: 'touchstart', touches: [{}] })
    scroller.emit('touchend', { type: 'touchend', touches: [] })
    scroller.move(BOTTOM - 400)
    flush()
    assert.equal(foot.v('--foot-hide'), '142px', 'a tap is not scrolling')

    scroller.emit('pointerdown', { pointerType: 'mouse', target: header })
    scroller.move(BOTTOM - 300)
    flush()
    assert.equal(foot.v('--foot-hide'), '142px', 'a click on content is not scrolling')

    scroller.emit('keydown', { key: 'Enter', target: header })
    scroller.move(BOTTOM - 250)
    flush()
    assert.equal(foot.v('--foot-hide'), '142px', 'activating a control is not scrolling')

    // A real drag still counts, through its momentum after the lift.
    scroller.emit('touchstart', { type: 'touchstart', touches: [{}] })
    scroller.emit('touchmove', { type: 'touchmove', touches: [{}] })
    scroller.emit('touchend', { type: 'touchend', touches: [] })
    advance(100)
    scroller.move(BOTTOM - 200)
    flush()
    assert.equal(foot.v('--foot-hide'), '92px')

    // So do the scroll keys and a drag on the scrollbar itself.
    advance(READER_SCROLL_WINDOW_MS + 1)
    scroller.emit('keydown', { key: 'PageDown', target: header })
    scroller.move(BOTTOM - 150)
    flush()
    assert.equal(foot.v('--foot-hide'), '42px')
  })
})

test('a disclosure tap cancels a recent scroll window without cancelling a later drag', () => {
  withWindow(({ flush, advance }) => {
    const foot = fakeEl()
    const layer = fakeEl()
    const scroller = fakeScroller({ scrollTop: BOTTOM })
    renderHook(() => useFootReveal({ current: scroller }, { current: foot }, { current: layer }, true))

    scroller.emit('wheel')
    scroller.move(BOTTOM - 100)
    flush()
    assert.equal(foot.v('--foot-hide'), '100px')

    // The correction lands within the old wheel window, not after its expiry.
    advance(100)
    scroller.emit('touchstart', { type: 'touchstart', touches: [{}] })
    scroller.move(BOTTOM - 80)
    flush()
    assert.equal(foot.v('--foot-hide'), '100px', 'stationary contact is not a drag')
    scroller.emit('touchend', { type: 'touchend', touches: [] })
    scroller.move(BOTTOM - 60)
    flush()
    assert.equal(foot.v('--foot-hide'), '100px', 'tap correction is not wheel momentum')

    // A real drag still opens a fresh window and keeps momentum after lift.
    scroller.emit('touchstart', { type: 'touchstart', touches: [{}] })
    scroller.emit('touchmove', { type: 'touchmove', touches: [{}] })
    scroller.move(BOTTOM - 80)
    flush()
    assert.equal(foot.v('--foot-hide'), '120px')
    scroller.emit('touchend', { type: 'touchend', touches: [] })
    advance(100)
    scroller.move(BOTTOM - 100)
    flush()
    assert.equal(foot.v('--foot-hide'), '140px', 'drag momentum still counts')
  })
})

test('a disclosure click or Enter cancels a recent scroll window', () => {
  for (const activate of ['click', 'Enter']) {
    withWindow(({ flush, advance }) => {
      const foot = fakeEl()
      const layer = fakeEl()
      const scroller = fakeScroller({ scrollTop: BOTTOM })
      const header = {}
      renderHook(() => useFootReveal({ current: scroller }, { current: foot }, { current: layer }, true))
      scroller.emit('wheel')
      scroller.move(BOTTOM - 100)
      flush()
      advance(100)
      if (activate === 'click') scroller.emit('pointerdown', { pointerType: 'mouse', target: header })
      else scroller.emit('keydown', { key: 'Enter', target: header })
      scroller.move(BOTTOM - 60)
      flush()
      assert.equal(foot.v('--foot-hide'), '100px', `${activate} correction is not reader movement`)
    })
  }
})

test('an assistive click with no pointerdown or keydown cancels a recent scroll window', () => {
  // A screen reader activates a command-group disclosure by dispatching a
  // click with no pointer or key event first; that synthetic click carries
  // detail 0. A real click cancels the window on pointerdown and keyboard
  // activation on keydown, so this is the only path those two miss. Counting
  // the activation's position repair as the reader's own motion moved the
  // hidden rows (the Goal rail, helpers, waits) whenever a group was opened.
  withWindow(({ flush, advance }) => {
    const foot = fakeEl()
    const layer = fakeEl()
    const scroller = fakeScroller({ scrollTop: BOTTOM })
    const header = {}
    renderHook(() => useFootReveal({ current: scroller }, { current: foot }, { current: layer }, true))
    scroller.emit('wheel')
    scroller.move(BOTTOM - 100)
    flush()
    assert.equal(foot.v('--foot-hide'), '100px')

    // The correction lands within the old wheel window, not after its expiry.
    advance(100)
    scroller.emit('click', { detail: 0, target: header })
    scroller.move(BOTTOM - 60)
    flush()
    assert.equal(foot.v('--foot-hide'), '100px', 'assistive activation is not reader movement')
  })
})

test('a pointer click and a detail-0 click on the scroller do not kill genuine scrolling', () => {
  withWindow(({ flush, advance }) => {
    const foot = fakeEl()
    const layer = fakeEl()
    const scroller = fakeScroller({ scrollTop: BOTTOM })
    const header = {}
    renderHook(() => useFootReveal({ current: scroller }, { current: foot }, { current: layer }, true))

    // A pointer-driven click (detail > 0) is handled on its pointerdown; the
    // click itself must not close a live wheel window, so momentum keeps
    // counting. (A real click's pointerdown closes it separately.)
    scroller.emit('wheel')
    scroller.move(BOTTOM - 40)
    flush()
    advance(100)
    scroller.emit('click', { detail: 1, target: header })
    scroller.move(BOTTOM - 70)
    flush()
    assert.equal(foot.v('--foot-hide'), '70px', 'a pointer click leaves live wheel momentum counting')

    // A detail-0 click whose target is the scroller itself is not a control
    // activation and must not close the window either.
    advance(100)
    scroller.emit('click', { detail: 0, target: scroller })
    scroller.move(BOTTOM - 100)
    flush()
    assert.equal(foot.v('--foot-hide'), '100px', 'a detail-0 click on the scroller is not an activation')
  })
})

test('Space activation and editing are classified by the focused element', () => {
  // Space fires a click on these, so the browser does not scroll.
  assert.equal(activatesOnSpace({ tagName: 'button' }), true)
  assert.equal(activatesOnSpace({ tagName: 'SUMMARY' }), true)
  assert.equal(activatesOnSpace({ tagName: 'INPUT', type: 'checkbox' }), true)
  assert.equal(activatesOnSpace({ tagName: 'DIV', getAttribute: () => 'button' }), true)
  assert.equal(activatesOnSpace({ tagName: 'DIV', role: 'switch' }), true)
  // A link is not activated by Space: the browser scrolls past it.
  assert.equal(activatesOnSpace({ tagName: 'A', href: '#' }), false)
  assert.equal(activatesOnSpace({ tagName: 'DIV' }), false)
  assert.equal(activatesOnSpace({ tagName: 'INPUT', type: 'text' }), false)

  // A key in these edits text: neither scrolling nor control activation.
  assert.equal(editsText({ tagName: 'TEXTAREA' }), true)
  assert.equal(editsText({ tagName: 'INPUT' }), true, 'a type-less input defaults to text')
  assert.equal(editsText({ tagName: 'INPUT', type: 'search' }), true)
  assert.equal(editsText({ isContentEditable: true }), true)
  assert.equal(editsText({ tagName: 'INPUT', type: 'checkbox' }), false)
  assert.equal(editsText({ tagName: 'INPUT', type: 'file' }), false)
  assert.equal(editsText({ tagName: 'A', href: '#' }), false)
  assert.equal(editsText({ tagName: 'BUTTON' }), false)
})

test('Space scrolls on a link but activates on a button, while editing moves nothing on its own', () => {
  const link = { tagName: 'A', href: '#' }
  const button = { tagName: 'BUTTON' }
  const field = { tagName: 'TEXTAREA' }

  // Chromium scrolls the reader on Shift+Space (and plain Space) with a link
  // focused: the gesture window opens, so the rows follow the scroll.
  for (const shiftKey of [true, false]) {
    withWindow(({ flush }) => {
      const foot = fakeEl()
      const layer = fakeEl()
      const scroller = fakeScroller({ scrollTop: BOTTOM })
      renderHook(() => useFootReveal({ current: scroller }, { current: foot }, { current: layer }, true))
      scroller.emit('keydown', { key: ' ', shiftKey, target: link })
      scroller.move(BOTTOM - 40)
      flush()
      assert.equal(foot.v('--foot-hide'), '40px', 'Space on a focused link is native scrolling')
    })
  }

  // Space on a focused button activates it (opening a command group): not
  // scrolling, and it closes a recent gesture window so the position repair
  // that keeps the header still never moves the rows.
  withWindow(({ flush, advance }) => {
    const foot = fakeEl()
    const layer = fakeEl()
    const scroller = fakeScroller({ scrollTop: BOTTOM })
    renderHook(() => useFootReveal({ current: scroller }, { current: foot }, { current: layer }, true))
    scroller.emit('wheel')
    scroller.move(BOTTOM - 100)
    flush()
    assert.equal(foot.v('--foot-hide'), '100px')
    advance(100)
    scroller.emit('keydown', { key: ' ', target: button })
    scroller.move(BOTTOM - 60)
    flush()
    assert.equal(foot.v('--foot-hide'), '100px', 'Space activation is not reader movement')
  })

  // A space typed into a field edits: it neither opens a window nor cancels
  // one, so wheel momentum already in flight still counts.
  withWindow(({ flush }) => {
    const foot = fakeEl()
    const layer = fakeEl()
    const scroller = fakeScroller({ scrollTop: BOTTOM })
    renderHook(() => useFootReveal({ current: scroller }, { current: foot }, { current: layer }, true))
    scroller.emit('wheel')
    scroller.move(BOTTOM - 100)
    flush()
    scroller.emit('keydown', { key: ' ', target: field })
    scroller.move(BOTTOM - 130)
    flush()
    assert.equal(foot.v('--foot-hide'), '130px', 'typing leaves the live gesture window as it is')
  })
})

test('navigation keys in a focused field move the caret, not the reader scroll', () => {
  // In a QuestionCard textarea (or any field/contenteditable) ArrowUp moves
  // the caret and never scrolls the transcript; the same holds for ArrowDown,
  // Home/End and Page. Counting such a key as reader scrolling opened a
  // gesture window, so a position repair right after it moved the hidden rows
  // (the Goal rail, helpers, waits). The editor owns the key first.
  const field = { tagName: 'TEXTAREA' }
  const editable = { isContentEditable: true }
  for (const target of [field, editable]) {
    for (const key of ['ArrowUp', 'ArrowDown', 'Home', 'End', 'PageUp', 'PageDown']) {
      withWindow(({ flush, advance }) => {
        const foot = fakeEl()
        const layer = fakeEl()
        const scroller = fakeScroller({ scrollTop: BOTTOM })
        renderHook(() => useFootReveal({ current: scroller }, { current: foot }, { current: layer }, true))
        scroller.emit('wheel')
        scroller.move(BOTTOM - 100)
        flush()
        assert.equal(foot.v('--foot-hide'), '100px')
        // The wheel window has lapsed: only a fresh reader gesture could move
        // the rows, and a caret key is not one.
        advance(READER_SCROLL_WINDOW_MS + 1)
        scroller.emit('keydown', { key, target })
        scroller.move(BOTTOM - 60)
        flush()
        assert.equal(foot.v('--foot-hide'), '100px', `${key} in a field is caret motion, not scrolling`)
      })
    }
  }

  // A caret key neither opens a window nor cancels one, so wheel momentum
  // already in flight still counts (unlike a control activation, which cancels
  // it). It leaves any gesture window exactly as it is.
  withWindow(({ flush, advance }) => {
    const foot = fakeEl()
    const layer = fakeEl()
    const scroller = fakeScroller({ scrollTop: BOTTOM })
    renderHook(() => useFootReveal({ current: scroller }, { current: foot }, { current: layer }, true))
    scroller.emit('wheel')
    scroller.move(BOTTOM - 100)
    flush()
    advance(100)
    scroller.emit('keydown', { key: 'ArrowUp', target: field })
    scroller.move(BOTTOM - 130)
    flush()
    assert.equal(foot.v('--foot-hide'), '130px', 'a caret key leaves the live gesture window as it is')
  })

  // Outside an editor a navigation key still scrolls the transcript: on a
  // focused link (or any element that does not consume it) ArrowUp is native
  // reader scrolling and the rows follow it.
  withWindow(({ flush }) => {
    const foot = fakeEl()
    const layer = fakeEl()
    const scroller = fakeScroller({ scrollTop: BOTTOM })
    renderHook(() => useFootReveal({ current: scroller }, { current: foot }, { current: layer }, true))
    scroller.emit('keydown', { key: 'ArrowUp', target: { tagName: 'A', href: '#' } })
    scroller.move(BOTTOM - 40)
    flush()
    assert.equal(foot.v('--foot-hide'), '40px', 'a navigation key on a focused link is native scrolling')
  })
})

test('with no transcript the rows show and nothing listens', () => {
  withWindow(() => {
    const foot = fakeEl()
    const layer = fakeEl()
    layer.inert = true
    const scroller = fakeScroller({ scrollTop: 0 })
    renderHook(() => useFootReveal({ current: scroller }, { current: foot }, { current: layer }, false))
    assert.equal(foot.v('--foot-hide'), '0px')
    assert.equal(layer.inert, false)
    assert.equal(scroller.listening(), false)
  })
})


test('rows travel behind a growing composer to the viewport edge; floating controls stop sooner', () => {
  withWindow(() => {
    const layer = fakeEl()
    const foot = fakeEl()
    layer.offsetHeight = 34
    layer.offsetTop = 8
    foot.offsetHeight = 102
    assert.equal(layerTravel(layer, foot), 94)
    assert.equal(foot.v('--foot-rows-travel'), '40px')
    foot.offsetHeight = 174
    assert.equal(layerTravel(layer, foot), 166, 'multiline input extends the path without moving input')
    window.getComputedStyle = () => ({ marginBottom: '6px', bottom: '24px' })
    assert.equal(layerTravel(layer, foot), 190, 'safe-area gap is part of the exit path')
    layer.offsetHeight = 0
    assert.equal(layerTravel(layer, foot), 0)
  })
})
