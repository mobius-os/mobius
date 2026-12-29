/* What a live block keeps, and forgets, when its chat is hidden and shown again.
   Its frame is played here: the test sends what the frame would tell. */
import test, { after, afterEach } from 'node:test'
import assert from 'node:assert/strict'
import { act } from 'react'
import { h, mount, unmountAll } from './mountedRender.js'
import { createSsrRenderServer } from '../../../lib/__tests__/ssrRenderServer.mjs'

const page = new EventTarget()
let see = null
const widths = new Set()
Object.assign(window, {
  location: { origin: 'http://localhost' }, innerHeight: 800,
  addEventListener: page.addEventListener.bind(page), removeEventListener: page.removeEventListener.bind(page),
})
document.documentElement.dataset = {}
Object.assign(globalThis, {
  getComputedStyle: () => ({ getPropertyValue: () => '' }),
  ResizeObserver: class { constructor(tell) { this.tell = tell } observe(target) { widths.add([this.tell, target]) } disconnect() {} },
  IntersectionObserver: class { constructor(tell) { see = near => act(() => tell([{ isIntersecting: near }])) } observe() {} disconnect() {} },
})

const vite = await createSsrRenderServer()
after(() => vite.close())
afterEach(unmountAll)
const { default: LiveBlock } = await vite.ssrLoadModule('/src/components/ChatView/markdown/LiveBlock.jsx')
const { ChatReaderContext } = await vite.ssrLoadModule('/src/components/ChatView/chatReaderContext.js')
const { ChatSurfaceHiddenContext } = await vite.ssrLoadModule('/src/components/ChatView/chatSurfaceHiddenContext.js')

async function show(html, { near = true, whenYields = run => { run(); return () => {} }, frameInput } = {}) {
  const reader = { whenYields, frameInput }
  const chat = hidden => h(ChatSurfaceHiddenContext.Provider, { value: hidden },
    h(ChatReaderContext.Provider, { value: reader }, h(LiveBlock, { block: { title: 'Chart', html } })))
  const view = mount(chat(false))
  see(near)
  const laidOut = width => { for (const [told, target] of widths) if (view.container.contains(target)) { target.clientWidth = width; act(() => told([{ target }])) } }
  await act(() => vite.ssrLoadModule('/src/components/ChatView/markdown/LiveFrame.jsx'))
  const frame = () => view.container.querySelector('iframe')
  return {
    laidOut,
    drawn: () => frame() !== null,
    height: () => view.container.querySelector('.md-live__view').style.height,
    tell(report, width) {
      const key = /\}\)\("([\d,]+)"\)/.exec(frame().getAttribute('srcDoc'))[1]
      frame().contentWindow ||= {}
      frame().clientWidth = width
      laidOut(width)
      act(() => page.dispatchEvent(Object.assign(new Event('message'), { source: frame().contentWindow, data: { mobiusLive: { ...report, key } } })))
    },
    hide: () => view.rerender(chat(true)),
    unhide: () => view.rerender(chat(false)),
  }
}

test('one the reader used starts over at its opening height when its chat was hidden', async () => {
  const block = await show('<p>used</p>')
  block.tell({ height: 90, opening: true }, 390)
  block.tell({ touched: true }, 390)
  block.tell({ height: 390, opening: false }, 390)
  block.hide()
  assert.equal(block.drawn(), false)
  block.unhide()
  assert.equal(block.height(), '90px')
})

test('one used and scrolled far away stays unloaded when its chat is shown again', async () => {
  const block = await show('<p>far</p>')
  block.tell({ height: 90, opening: true }, 390)
  block.tell({ touched: true }, 390)
  see(false)
  assert.ok(block.drawn(), 'it keeps running while its chat is open')
  block.hide()
  block.unhide()
  assert.equal(block.drawn(), false)
})

test('one whose width changed keeps the height it has, until it is back at the first width', async () => {
  const block = await show('<p>resized</p>')
  block.tell({ height: 180, opening: true }, 800)
  block.tell({ height: 378, opening: false }, 390)
  block.hide()
  block.unhide()
  assert.equal(block.height(), '378px')

  const back = await show('<p>turned back</p>')
  back.tell({ height: 180, opening: true }, 800)
  back.tell({ height: 378, opening: false }, 390)
  back.tell({ height: 200, opening: false }, 800)
  back.hide()
  back.unhide()
  assert.equal(back.height(), '180px')
})

test('one never drawn is measured out of sight before the reader gets there', async t => {
  t.mock.timers.enable({ apis: ['setTimeout'] })
  const block = await show('<p>new</p>', { near: false })
  const measuring = () => document.body.querySelector('.md-live-measure')?.querySelector('iframe') ?? null
  assert.equal(measuring() !== null, false)
  block.laidOut(390)
  await act(async () => {})
  assert.equal(block.drawn(), false)
  const frame = measuring()
  assert.equal(frame !== null, true)
  const key = /\}\)\("([\d,]+)"\)/.exec(frame.getAttribute('srcDoc'))[1]
  Object.assign(frame, { contentWindow: {}, clientWidth: 390 })
  act(() => page.dispatchEvent(Object.assign(new Event('message'), { source: frame.contentWindow, data: { mobiusLive: { height: 431, opening: true, key } } })))
  assert.equal(block.height(), '160px', 'it may still be drawing itself')
  act(() => t.mock.timers.tick(600))
  assert.equal(block.height(), '431px')
  assert.equal(measuring() !== null, false)
})

test('a change of size the reader did not make waits for them; their own does not', async () => {
  const waiting = new Set()
  const block = await show('<p>waits</p>', { whenYields: run => { waiting.add(run); return () => waiting.delete(run) } })
  block.tell({ height: 300, opening: true }, 390)
  assert.equal(block.height(), '160px')
  act(() => { for (const run of waiting) run() })
  assert.equal(block.height(), '300px')
  block.tell({ height: 310, opening: true }, 390)
  block.tell({ touched: true }, 390)
  block.tell({ height: 420, opening: false }, 390)
  assert.equal(block.height(), '420px')
  act(() => { for (const run of waiting) run() })
  assert.equal(block.height(), '420px', 'the one that waited is out of date')
})

test('a change of size that waited while its chat was hidden is out of date', async () => {
  const waiting = new Set()
  const block = await show('<p>waits hidden</p>', { whenYields: run => { waiting.add(run); return () => waiting.delete(run) } })
  block.tell({ height: 300, opening: true }, 390)
  block.tell({ height: 500, opening: false }, 390)
  block.hide()
  block.unhide()
  act(() => { for (const run of waiting) run() })
  assert.equal(block.height(), '300px')
})

test('scrolling over a block is passed on to the chat, and a finger ends with its frame', async () => {
  const heard = []
  const block = await show('<p>scrolled</p>', { frameInput: input => heard.push(input) })
  block.tell({ input: { type: 'wheel', deltaY: -20 } }, 390)
  block.tell({ input: { type: 'touch', touches: 1 } }, 390)
  block.hide()
  assert.deepEqual(heard, [
    { type: 'wheel', deltaY: -20, ctrlKey: false }, { type: 'touch', touches: 1 }, { type: 'touch', touches: 0 },
  ])
})
