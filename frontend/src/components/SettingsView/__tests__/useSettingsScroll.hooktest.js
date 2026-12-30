// Settings: going back returns to where the page behind was left.
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { renderHook } from '../../ChatView/hooks/__tests__/react-hook-shim.mjs'
import { useSettingsScroll } from '../useSettingsScroll.js'

function settings() {
  const scroller = { scrollTop: 0, scrollTo({ top }) { this.scrollTop = top } }
  const ref = { current: scroller }
  const hook = renderHook(page => useSettingsScroll(ref, page), null)
  return {
    scroller,
    open(page) { hook.result.current(page); hook.rerender(page) },
    back(page) { hook.rerender(page) },
  }
}

test('a page opens at its top, and going back returns the overview to its place', () => {
  const { scroller, open, back } = settings()
  scroller.scrollTop = 640
  open('devices')
  assert.equal(scroller.scrollTop, 0)
  scroller.scrollTop = 90
  back(null)
  assert.equal(scroller.scrollTop, 640)
})

test('a page two steps in returns to its parent, then to the overview', () => {
  const { scroller, open, back } = settings()
  scroller.scrollTop = 640
  open('devices')
  scroller.scrollTop = 220
  open('shared-mobius')
  assert.equal(scroller.scrollTop, 0)
  back('devices')
  assert.equal(scroller.scrollTop, 220)
  back(null)
  assert.equal(scroller.scrollTop, 640)
})

test('opening a page again starts at its top, not where an earlier visit left it', () => {
  const { scroller, open, back } = settings()
  open('keys')
  scroller.scrollTop = 300
  open('key:nasa')
  back(null)
  open('key:nasa')
  back('keys')
  assert.equal(scroller.scrollTop, 0)
})

test('asking for the page already open returns to its top', () => {
  const { scroller, open } = settings()
  open('devices')
  scroller.scrollTop = 300
  open('devices')
  assert.equal(scroller.scrollTop, 0)
})
