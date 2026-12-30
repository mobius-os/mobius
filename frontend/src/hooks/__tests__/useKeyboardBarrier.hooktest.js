import { afterEach, test } from 'node:test'
import assert from 'node:assert/strict'
import { renderHook } from '../../components/ChatView/hooks/__tests__/react-hook-shim.mjs'
import useKeyboardBarrier from '../useKeyboardBarrier.js'

let hook
afterEach(() => {
  hook?.unmount()
  hook = null
  delete globalThis.window
  delete globalThis.document
})

function page() {
  globalThis.window = new EventTarget()
  globalThis.document = new EventTarget()
  const inside = { name: 'composer' }
  const behind = { inert: false, contains: node => node === inside }
  return {
    behind,
    inside,
    press: key => window.dispatchEvent(Object.assign(new Event('keydown'), { key })),
    focus: node => {
      const event = new Event('focusin')
      Object.defineProperty(event, 'target', { value: node })
      window.dispatchEvent(event)
    },
  }
}

test('nothing is made inert until Tab, and then before the browser moves focus', () => {
  const { behind, press } = page()
  const blocked = () => [behind, null]
  hook = renderHook(() => useKeyboardBarrier(blocked, () => {}))
  assert.equal(behind.inert, false, 'covering the page must not restyle it')
  press('a')
  assert.equal(behind.inert, false)
  // keydown runs before the default action that picks the next control.
  press('Tab')
  assert.equal(behind.inert, true)
  press('Tab')
  hook.unmount()
  assert.equal(behind.inert, false, 'a second Tab must not leave a hold behind')
})

test('uncovering the page gives it back to the keyboard', () => {
  const { behind, press } = page()
  const covered = () => [behind]
  const open = () => []
  const takeBack = () => {}
  hook = renderHook(blocked => useKeyboardBarrier(blocked, takeBack), covered)
  press('Tab')
  assert.equal(behind.inert, true)
  hook.rerender(open)
  assert.equal(behind.inert, false)
  press('Tab')
  assert.equal(behind.inert, false)
})

test('a late focus() behind the cover is handed back; focus elsewhere is left alone', () => {
  const { behind, inside, focus } = page()
  const blocked = () => [behind]
  const handedBack = []
  const takeBack = event => handedBack.push(event.target)
  hook = renderHook(() => useKeyboardBarrier(blocked, takeBack))
  focus({ name: 'drawer row' })
  assert.deepEqual(handedBack, [])
  focus(inside)
  assert.deepEqual(handedBack, [inside])
})

test('by default focus goes back to where it was, or nowhere', () => {
  const { behind, inside } = page()
  const blocked = () => [behind]
  hook = renderHook(() => useKeyboardBarrier(blocked))
  const land = relatedTarget => {
    let blurred = false
    inside.blur = () => { blurred = true }
    const event = new Event('focusin')
    Object.defineProperties(event, { target: { value: inside }, relatedTarget: { value: relatedTarget } })
    window.dispatchEvent(event)
    return blurred
  }
  let focused = false
  assert.equal(land({ isConnected: true, focus: () => { focused = true } }), false)
  assert.equal(focused, true)
  assert.equal(land(null), true)
})
