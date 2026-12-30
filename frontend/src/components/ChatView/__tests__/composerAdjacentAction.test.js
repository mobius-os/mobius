import test from 'node:test'
import assert from 'node:assert/strict'
import { composerAdjacentActionProps } from '../composerAdjacentAction.js'
import { softKeyboardShowing } from '../../../lib/softKeyboard.js'

// A phone whose message box has focus, with its keyboard up or put away.
function phone(t, { keyboard }) {
  const previous = globalThis.window
  const composer = {
    tagName: 'DIV',
    isContentEditable: true,
    blur() { document.activeElement = null },
  }
  const document = { activeElement: composer }
  globalThis.window = { innerWidth: 412, innerHeight: 860, document }
  softKeyboardShowing()
  if (keyboard) globalThis.window.innerHeight = 520
  t.after(() => { globalThis.window = previous })
  return { typing: () => document.activeElement === composer }
}

function event(pointerType) {
  let prevented = false
  return {
    pointerType,
    preventDefault() { prevented = true },
    get defaultPrevented() { return prevented },
  }
}

test('touch activation keeps an open keyboard and does not wait for click', t => {
  const { typing } = phone(t, { keyboard: true })
  let activations = 0
  const props = composerAdjacentActionProps(
    () => { activations++ },
    { activateOnTouchEnd: true },
  )
  const pointerDown = event('touch')
  const touchEnd = event('touch')

  props.onPointerDown(pointerDown)
  assert.equal(pointerDown.defaultPrevented, true)
  assert.equal(activations, 0, 'touch begins without activating the action')

  props.onTouchEnd(touchEnd)
  assert.equal(touchEnd.defaultPrevented, true,
    'touchend suppresses the delayed synthetic click')
  assert.equal(activations, 1, 'touchend activates at the stable target position')
  assert.equal(typing(), true, 'the owner can go on typing')
})

test('touch activation does not reopen a keyboard the owner put away', t => {
  const { typing } = phone(t, { keyboard: false })
  let activations = 0
  const props = composerAdjacentActionProps(
    () => { activations++ },
    { activateOnTouchEnd: true },
  )
  const pointerDown = event('touch')

  props.onPointerDown(pointerDown)
  assert.equal(pointerDown.defaultPrevented, false)
  props.onTouchEnd(event('touch'))
  assert.equal(activations, 1)
  assert.equal(typing(), false,
    'Android reopens the keyboard for a field that keeps focus')
})

test('stable controls keep an open keyboard but wait for their native click', t => {
  phone(t, { keyboard: true })
  let activations = 0
  const props = composerAdjacentActionProps(() => { activations++ })
  const pointerDown = event('touch')

  props.onPointerDown(pointerDown)
  assert.equal(pointerDown.defaultPrevented, true)
  assert.equal(props.onTouchEnd, undefined,
    'stable controls do not manufacture a second touch activation path')
  assert.equal(activations, 0)

  props.onClick()
  assert.equal(activations, 1)
})

test('mouse and keyboard retain the native click path', () => {
  let activations = 0
  const props = composerAdjacentActionProps(() => { activations++ })
  const pointerDown = event('mouse')

  props.onPointerDown(pointerDown)
  assert.equal(pointerDown.defaultPrevented, false,
    'mouse pointerdown keeps native button focus behavior')
  assert.equal(activations, 0)

  props.onClick()
  assert.equal(activations, 1,
    'native click remains the activation path for mouse and keyboard')
})
