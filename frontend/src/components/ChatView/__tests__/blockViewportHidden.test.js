/* The browser skips a chat that is off screen and reports everything in it as
   out of view. Its blocks must not act on that: one that dropped its frame
   would flicker when the reader returns. */
import { afterEach, test } from 'node:test'
import assert from 'node:assert/strict'
import { act } from 'react'
import { h, mount, unmountAll } from './mountedRender.js'
import { ChatSurfaceHiddenContext } from '../chatSurfaceHiddenContext.js'
import { useNearViewport } from '../markdown/blockViewport.js'

const saved = globalThis.IntersectionObserver
afterEach(() => {
  unmountAll()
  globalThis.IntersectionObserver = saved
})

test('a block keeps its place while its chat is off screen and is measured again on return', () => {
  const live = new Set()
  const scrolls = new Set()
  const { addEventListener, removeEventListener } = window
  window.addEventListener = (type, fn) => { if (type === 'scroll') scrolls.add(fn) }
  window.removeEventListener = (type, fn) => { if (type === 'scroll') scrolls.delete(fn) }
  window.innerHeight = 700
  let top = 0
  globalThis.IntersectionObserver = class {
    constructor(callback) { this.callback = callback }
    observe() { live.add(this) }
    disconnect() { live.delete(this) }
  }
  const report = isIntersecting => act(() => live.forEach(observer => observer.callback([{ isIntersecting }])))
  const seen = []
  let measured
  function Block() {
    const [ref, { near, distance }] = useNearViewport()
    seen.push(near)
    measured = distance
    return h('section', { ref: node => {
      if (node) node.getBoundingClientRect = () => ({ top, bottom: top + 10 })
      ref(node)
    } })
  }
  const block = h(Block)
  const chat = hidden => h(ChatSurfaceHiddenContext.Provider, { value: hidden }, block)
  const view = mount(chat(false))
  report(true)
  assert.equal(seen.at(-1), true)
  const before = measured

  view.rerender(chat(true))
  assert.equal(live.size + scrolls.size, 0, 'nothing listens or measures while the chat is off screen')
  top = 300
  report(false)
  const rendersWhileAway = seen.length
  view.rerender(chat(false))
  assert.deepEqual(seen.slice(rendersWhileAway - 1).filter(near => !near), [], 'back as it was left, from the first frame')
  assert.notEqual(measured, before, 'where it is now, not where it was')
  report(false)
  assert.equal(seen.at(-1), false, 'and what moved meanwhile is found')
  Object.assign(window, { addEventListener, removeEventListener })
})
