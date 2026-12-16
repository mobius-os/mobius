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

function press(view, target, type = 'pointerdown') {
  const event = new Event(type, { cancelable: true })
  Object.defineProperty(event, 'target', { value: target })
  view.dispatchEvent(event)
  return event
}

const click = view => press(view, null, 'click')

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
  press(view, null, 'pointercancel')
  stop()
  assert.equal(click(view).defaultPrevented, false)
})
