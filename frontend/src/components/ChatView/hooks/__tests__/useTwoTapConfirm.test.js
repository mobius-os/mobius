/**
 * The shared two-tap confirm behind every × that ends something in the foot
 * (Goal Clear, Stop waiting): one tap arms, a second tap inside the window
 * acts, and an armed control left alone returns to rest.
 */
import { mock, test } from 'node:test'
import assert from 'node:assert/strict'
import { renderHook } from './react-hook-shim.mjs'
import useTwoTapConfirm, { TWO_TAP_WINDOW_MS } from '../useTwoTapConfirm.js'

function withClock(run) {
  mock.timers.enable({ apis: ['setTimeout'] })
  try { return run() } finally { mock.timers.reset() }
}

test('a single tap only arms; the second tap inside the window acts once', () => {
  withClock(() => {
    let acted = 0
    const { result } = renderHook(() => useTwoTapConfirm(() => { acted += 1 }))
    assert.equal(result.current.armed, false)
    result.current.tap()
    assert.equal(result.current.armed, true)
    assert.equal(acted, 0)
    mock.timers.tick(TWO_TAP_WINDOW_MS - 1)
    result.current.tap()
    assert.equal(acted, 1)
    assert.equal(result.current.armed, false, 'acting disarms, so a third tap only arms again')
  })
})

test('an armed control left alone reverts after the window, and the next tap only arms', () => {
  withClock(() => {
    let acted = 0
    const { result } = renderHook(() => useTwoTapConfirm(() => { acted += 1 }))
    result.current.tap()
    mock.timers.tick(TWO_TAP_WINDOW_MS)
    assert.equal(result.current.armed, false)
    result.current.tap()
    assert.equal(acted, 0)
    assert.equal(result.current.armed, true)
  })
})

test('a new target disarms the control, so an arming never carries to another Goal or wait', () => {
  withClock(() => {
    let acted = 0
    const { result, rerender } = renderHook(key => useTwoTapConfirm(() => { acted += 1 }, { resetKey: key }), 'goal-a')
    result.current.tap()
    rerender('goal-b')
    assert.equal(result.current.armed, false)
    result.current.tap()
    assert.equal(acted, 0)
  })
})

test('the window is about three seconds', () => {
  assert.equal(TWO_TAP_WINDOW_MS, 3000)
})
