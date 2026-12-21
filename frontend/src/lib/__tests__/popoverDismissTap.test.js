import assert from 'node:assert/strict'
import test from 'node:test'
import { guardDismissTap } from '../popoverDismissTap.js'

// A window stand-in: the guard listens on the window in the capture phase,
// so dispatching there is the first thing every press and click meets.
function setup() {
  const view = new EventTarget()
  const inside = { closest: () => null }
  const outside = { closest: () => null }
  const panel = { contains: target => target === inside }
  const invoker = { closest: () => ({ popoverTargetElement: panel }) }
  const otherInvoker = { closest: () => ({ popoverTargetElement: {} }) }
  return { view, panel, inside, outside, invoker, otherInvoker }
}

function dispatch(view, type, fields = {}) {
  const event = new Event(type, { cancelable: true })
  for (const [name, value] of Object.entries(fields)) Object.defineProperty(event, name, { value })
  view.dispatchEvent(event)
  return event
}

// A mouse's main button or a finger: the primary pointer, button 0.
const press = (view, target, fields = {}) => dispatch(view, 'pointerdown',
  { target, isPrimary: true, button: 0, pointerId: 1, ...fields })
// A pointer's click counts its presses in `detail`; a keyboard activation's
// click (Enter, Space) has detail 0 and no pointer.
const click = (view, fields = {}) => dispatch(view, 'click', { detail: 1, pointerId: 1, ...fields })
const keyClick = view => {
  dispatch(view, 'keydown')
  return click(view, { detail: 0, pointerId: -1 })
}

test('a tap outside the open panel only closes it, never presses what is underneath', () => {
  const { view, panel, outside } = setup()
  guardDismissTap(panel, view)
  press(view, outside)
  assert.equal(click(view).defaultPrevented, true)
})

test('another panel\'s button behind the sheet is not opened by the closing tap', () => {
  const { view, panel, otherInvoker } = setup()
  guardDismissTap(panel, view)
  press(view, otherInvoker)
  assert.equal(click(view).defaultPrevented, true)
})

test('only the one closing tap is held back; the next tap works', () => {
  const { view, panel, outside } = setup()
  const stop = guardDismissTap(panel, view)
  press(view, outside)
  click(view)
  stop()
  press(view, outside)
  assert.equal(click(view).defaultPrevented, false)
})

test('taps inside the panel and on its own toggle button work normally', () => {
  const { view, panel, inside, invoker } = setup()
  guardDismissTap(panel, view)
  press(view, inside)
  assert.equal(click(view).defaultPrevented, false)
  press(view, invoker)
  assert.equal(click(view).defaultPrevented, false)
})

test('a press that turns into a scroll leaves no held-back tap behind', () => {
  const { view, panel, outside } = setup()
  const stop = guardDismissTap(panel, view)
  press(view, outside)
  dispatch(view, 'pointercancel')
  stop()
  assert.equal(click(view).defaultPrevented, false)
})

test('after a middle-click outside, Escape, then Space on the opener opens it on the first press', () => {
  // The reported sequence: the middle button closes the panel but ends in
  // auxclick, never click, so nothing may stay armed for the keyboard.
  const { view, panel, outside } = setup()
  const stop = guardDismissTap(panel, view)
  press(view, outside, { button: 1 })
  dispatch(view, 'auxclick', { button: 1 })
  dispatch(view, 'keydown') // Escape
  stop() // the panel closed
  assert.equal(keyClick(view).defaultPrevented, false)
})

test('a closing press whose click never comes cannot catch a later keyboard or pointer click', () => {
  for (const ending of ['auxclick', 'keydown']) {
    const { view, panel, outside } = setup()
    const stop = guardDismissTap(panel, view)
    press(view, outside)
    dispatch(view, ending)
    stop()
    assert.equal(click(view).defaultPrevented, false, ending)
  }
})

test('a keyboard activation is never swallowed, even right after a closing press', () => {
  const { view, panel, outside } = setup()
  guardDismissTap(panel, view)
  press(view, outside)
  assert.equal(click(view, { detail: 0, pointerId: -1 }).defaultPrevented, false)
  // That click also ended the closing gesture's chance to be swallowed.
  assert.equal(click(view).defaultPrevented, false)
})

test('a second finger or another pointer\'s click is not the closing tap', () => {
  const { view, panel, outside } = setup()
  guardDismissTap(panel, view)
  press(view, outside, { isPrimary: false, pointerId: 2 })
  assert.equal(click(view, { pointerId: 2 }).defaultPrevented, false)
  press(view, outside, { pointerId: 3 })
  assert.equal(click(view, { pointerId: 4 }).defaultPrevented, false)
})
