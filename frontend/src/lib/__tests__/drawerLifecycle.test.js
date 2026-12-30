import { test } from 'node:test'
import assert from 'node:assert/strict'

import {
  DISMISS_POINTER_HOLD_MAX_MS,
  DRAWER_CLOSE_WATCHDOG_BUFFER_MS,
  drawerCloseWatchdogMs,
  drawerWidthFromPointerDelta,
  isGeneratedTouchClick,
  isHorizontalDrawerSwipe,
  suspendDrawerComposer,
  restoreDrawerFocus,
  shouldRestoreDrawerFocus,
  shouldSuppressDrawerSwipeClick,
  shouldAutoRevealActiveChat,
  clearDrawerGestureStyles,
  drawerOpenBlockedByDrag,
  settleDrawerSwipe,
  watchDismissPointerEnd,
} from '../drawerLifecycle.js'

test('drawer close restores only while the drawer still owns focus', () => {
  const inside = { id: 'inside' }
  const outside = { id: 'outside' }
  const body = { id: 'body' }
  const drawer = { contains: element => element === inside }

  assert.equal(shouldRestoreDrawerFocus({ drawer, activeElement: inside, body }), true)
  assert.equal(shouldRestoreDrawerFocus({ drawer, activeElement: body, body }), true)
  assert.equal(shouldRestoreDrawerFocus({ drawer, activeElement: null, body }), true)
  assert.equal(shouldRestoreDrawerFocus({ drawer, activeElement: outside, body }), false)
})

function focusTarget() {
  const calls = []
  return { calls, focus: options => calls.push(options) }
}

test('drawer close returns focus without scrolling the chat back to it', () => {
  // A tapped transcript control keeps focus while the reader scrolls away;
  // a scrolling focus() on close would jump the chat back to that control.
  const inside = { id: 'inside' }
  const target = focusTarget()
  const drawer = { contains: element => element === inside }

  assert.equal(restoreDrawerFocus({ target, drawer, activeElement: inside, body: {} }), true)
  assert.deepEqual(target.calls, [{ preventScroll: true }])
})

test('drawer close leaves focus with a destination that already took it', () => {
  const composer = { id: 'composer' }
  const target = focusTarget()
  const drawer = { contains: () => false }

  assert.equal(restoreDrawerFocus({ target, drawer, activeElement: composer, body: {} }), false)
  assert.deepEqual(target.calls, [])
})

test('drawer close tolerates a missing or non-focusable previous target', () => {
  const body = { id: 'body' }
  const drawer = { contains: () => false }

  assert.equal(restoreDrawerFocus({ target: null, drawer, activeElement: body, body }), false)
  assert.equal(restoreDrawerFocus({ target: { id: 'detached' }, drawer, activeElement: body, body }), false)
})

test('only the persistent sidebar follows active chat selections', () => {
  const activeChat = {
    open: true,
    persistent: true,
    activeView: 'chat',
    activeChatId: 'chat-42',
  }

  assert.equal(shouldAutoRevealActiveChat(activeChat), true)
  assert.equal(shouldAutoRevealActiveChat({ ...activeChat, activeView: 'remote-chat', activeChatId: 'received:1' }), true)
  assert.equal(shouldAutoRevealActiveChat({ ...activeChat, persistent: false }), false,
    'opening a modal drawer must preserve its manual scroll position')
  assert.equal(shouldAutoRevealActiveChat({ ...activeChat, open: false }), false)
  assert.equal(shouldAutoRevealActiveChat({ ...activeChat, activeView: 'canvas' }), false)
  assert.equal(shouldAutoRevealActiveChat({ ...activeChat, activeChatId: null }), false)
})

test('the drawer open path stands down only while a drag is live', () => {
  // A live drag blocks the open (a left-edge tab drag must split, not open the
  // drawer); every non-live state — including an unset/absent ref — allows it.
  assert.equal(drawerOpenBlockedByDrag(true), true)
  assert.equal(drawerOpenBlockedByDrag(false), false)
  assert.equal(drawerOpenBlockedByDrag(undefined), false)
  assert.equal(drawerOpenBlockedByDrag(null), false)
})

test('closed drawer cleanup removes an interrupted swipe transform', () => {
  const removed = []
  const element = {
    classList: { remove: (...names) => removed.push(...names) },
    style: { transform: 'translateX(-25px)' },
  }

  clearDrawerGestureStyles(element)

  assert.deepEqual(removed, ['drawer--dragging'])
  assert.equal(element.style.transform, '')
})

test('drawer cleanup is safe before the panel ref mounts', () => {
  assert.doesNotThrow(() => clearDrawerGestureStyles(null))
})

test('a swipe-close during a pending traversal leaves drawer state and panel consistent', () => {
  // The owner (useNavigation.closeDrawer) answers false while its previous
  // history traversal is still pending, so `open` stays true. The panel must
  // then rest where an open drawer rests — never parked off-screen under a
  // scrim that still guards it (the reported "stuck until I open and close").
  const owner = { traversalPending: true, open: true }
  owner.closeDrawer = () => {
    if (owner.traversalPending) return false
    owner.open = false
    return true
  }
  const dragged = () => ({
    classList: { remove: () => {} },
    style: { transform: 'translateX(-200px)' },
  })

  const refused = dragged()
  settleDrawerSwipe(refused, { closeAccepted: owner.closeDrawer() })
  assert.equal(owner.open, true)
  assert.equal(refused.style.transform, '', 'refused close snaps back like a cancel')

  owner.traversalPending = false
  const accepted = dragged()
  settleDrawerSwipe(accepted, { closeAccepted: owner.closeDrawer() })
  assert.equal(owner.open, false)
  assert.equal(accepted.style.transform, 'translateX(-100%)',
    'an accepted close parks the panel at the closed target it will read next render')

  // No owner at all (mode transition, `onClose` undefined) can never accept.
  const orphaned = dragged()
  settleDrawerSwipe(orphaned, { closeAccepted: undefined })
  assert.equal(orphaned.style.transform, '')
  assert.doesNotThrow(() => settleDrawerSwipe(null, { closeAccepted: true }))
})

test('close watchdog follows the computed transform transition', () => {
  assert.equal(drawerCloseWatchdogMs({
    transitionProperty: 'transform',
    transitionDuration: '100ms',
    transitionDelay: '0s',
  }), 100 + DRAWER_CLOSE_WATCHDOG_BUFFER_MS)

  assert.equal(drawerCloseWatchdogMs({
    transitionProperty: 'opacity, transform',
    transitionDuration: '50ms, 0.25s',
    transitionDelay: '0s, 20ms',
  }), 270 + DRAWER_CLOSE_WATCHDOG_BUFFER_MS)

  assert.equal(drawerCloseWatchdogMs({
    transitionProperty: 'transform',
    transitionDuration: '100ms, 5s',
    transitionDelay: '0s',
  }), 100 + DRAWER_CLOSE_WATCHDOG_BUFFER_MS)
})

test('close watchdog releases immediately when transform motion is disabled', () => {
  assert.equal(drawerCloseWatchdogMs({
    transitionProperty: 'transform',
    transitionDuration: '0s',
    transitionDelay: '0s',
  }), 0)
  // Chromium's reduced-motion rule computes as `none` plus a nominal 1ms
  // duration. The absent property wins: there is no transform transition to
  // wait for.
  assert.equal(drawerCloseWatchdogMs({
    transitionProperty: 'none',
    transitionDuration: '0.001s',
    transitionDelay: '0s',
  }), 0)
  assert.equal(drawerCloseWatchdogMs({
    transitionProperty: 'opacity',
    transitionDuration: '500ms',
    transitionDelay: '0s',
  }), 0)
})

test('drawer resize follows pointer delta from either panel edge', () => {
  assert.equal(drawerWidthFromPointerDelta({
    startWidth: 320,
    delta: 48,
  }), 368)
  assert.equal(drawerWidthFromPointerDelta({
    startWidth: 320,
    delta: -48,
    edgeDirection: -1,
  }), 368)
})

test('drawer swipe classification rejects vertical and ambiguous movement', () => {
  assert.equal(isHorizontalDrawerSwipe(-25, 4), true)
  assert.equal(isHorizontalDrawerSwipe(-15, -120), false)
  assert.equal(isHorizontalDrawerSwipe(-8, 0), false)
})

test('cancelled drawer gestures never own a future click', () => {
  assert.equal(shouldSuppressDrawerSwipeClick({
    sawHorizontalMove: true,
    cancelled: true,
    dx: -30,
    dy: 0,
  }), false)
})

test('diagonal noise does not turn a completed vertical scroll into a swipe', () => {
  assert.equal(shouldSuppressDrawerSwipeClick({
    sawHorizontalMove: true,
    dx: -15,
    dy: -130,
  }), false)
})

test('only a normally completed horizontal swipe owns its generated click', () => {
  assert.equal(shouldSuppressDrawerSwipeClick({
    sawHorizontalMove: true,
    dx: -30,
    dy: 2,
  }), true)
  assert.equal(shouldSuppressDrawerSwipeClick({
    sawHorizontalMove: false,
    dx: -30,
    dy: 2,
  }), false)
})

test('the click guard fails open for keyboard and assistive activation', () => {
  assert.equal(isGeneratedTouchClick({ detail: 0 }), false)
  assert.equal(isGeneratedTouchClick({
    detail: 1,
    sourceCapabilities: { firesTouchEvents: false },
  }), false)
  assert.equal(isGeneratedTouchClick({
    detail: 0,
    sourceCapabilities: { firesTouchEvents: true },
  }), true)
  assert.equal(isGeneratedTouchClick({ detail: 1 }), true)
})

// Minimal DOM listener registry. Pointer ends are read in the capture phase so
// a descendant's stopPropagation cannot hide them; `capture` selects the phase.
function listenerTarget() {
  const listeners = new Map()
  const key = (type, options) => `${type}:${options === true || options?.capture === true}`
  return {
    addEventListener(type, listener, options) { listeners.set(key(type, options), listener) },
    removeEventListener(type, listener, options) {
      if (listeners.get(key(type, options)) === listener) listeners.delete(key(type, options))
    },
    fire(type, event = {}, capture = false) { listeners.get(key(type, capture))?.(event) },
  }
}

function watchDismissPointer(pointerId = 7) {
  const win = listenerTarget()
  const doc = listenerTarget()
  let releases = 0
  const cleanup = watchDismissPointerEnd(pointerId, () => { releases += 1 }, { win, doc })
  const pointer = (type, id) => win.fire(type, { pointerId: id }, true)
  return { win, doc, pointer, cleanup, releases: () => releases }
}

for (const terminal of ['pointerup', 'pointercancel']) {
  test(`the dismiss hold ends only on its own pointer's ${terminal}`, (t) => {
    t.mock.timers.enable({ apis: ['setTimeout'] })
    const hold = watchDismissPointer(7)
    hold.pointer('pointermove', 7)
    hold.pointer(terminal, 8)
    assert.equal(hold.releases(), 0, 'another finger lifting must not release the scrim')
    hold.pointer(terminal, 7)
    assert.equal(hold.releases(), 1)
    hold.cleanup()
  })
}

test('the dismiss hold ends when the page loses focus or visibility', (t) => {
  t.mock.timers.enable({ apis: ['setTimeout'] })
  const blurred = watchDismissPointer()
  blurred.win.fire('blur')
  assert.equal(blurred.releases(), 1)
  blurred.cleanup()

  const hidden = watchDismissPointer()
  hidden.doc.fire('visibilitychange')
  assert.equal(hidden.releases(), 1)
  hidden.cleanup()
})

test('a lost pointer end releases the dismiss hold after the max hold', (t) => {
  t.mock.timers.enable({ apis: ['setTimeout'] })
  const hold = watchDismissPointer()
  t.mock.timers.tick(DISMISS_POINTER_HOLD_MAX_MS - 1)
  assert.equal(hold.releases(), 0)
  t.mock.timers.tick(1)
  assert.equal(hold.releases(), 1)
  hold.cleanup()
})

test('dismiss hold cleanup removes every release path', (t) => {
  t.mock.timers.enable({ apis: ['setTimeout'] })
  const hold = watchDismissPointer(7)
  hold.cleanup()
  hold.pointer('pointerup', 7)
  hold.pointer('pointercancel', 7)
  hold.win.fire('blur')
  hold.doc.fire('visibilitychange')
  t.mock.timers.tick(DISMISS_POINTER_HOLD_MAX_MS)
  assert.equal(hold.releases(), 0)
})

test('opening the drawer suspends an active touch composer without changing its draft', () => {
  let blurred = 0
  const composer = {
    value: 'unfinished message',
    matches: selector => selector === '.chat__editor-content',
    closest: () => ({ getAttribute: () => 'chat-42' }),
    blur: () => { blurred += 1 },
  }
  assert.equal(suspendDrawerComposer({ activeElement: composer, touchPrimary: true }), 'chat-42')
  assert.equal(blurred, 1)
  assert.equal(composer.value, 'unfinished message')
  composer.value = ''
  assert.equal(suspendDrawerComposer({ activeElement: composer, touchPrimary: true }), 'chat-42')
  assert.equal(blurred, 2, 'an empty focused composer still has a keyboard to restore')
  assert.equal(suspendDrawerComposer({ activeElement: composer, touchPrimary: false }), null)
  assert.equal(blurred, 2, 'desktop focus remains owned by the drawer accessibility path')
  assert.equal(suspendDrawerComposer({ touchPrimary: true }), null)
  assert.equal(suspendDrawerComposer({ activeElement: { matches: () => false }, touchPrimary: true }), null)
})

test('a rapid drawer reopen suspends the in-flight composer handoff', () => {
  let blurred = 0
  const lease = { blur: () => { blurred += 1 } }
  assert.equal(suspendDrawerComposer({
    activeElement: lease, touchPrimary: true, leaseElement: lease, leaseChatId: 'next-chat',
  }), 'next-chat')
  assert.equal(blurred, 1)
  assert.equal(suspendDrawerComposer({
    activeElement: lease, touchPrimary: true, leaseElement: lease, leaseChatId: null,
  }), null)
})
