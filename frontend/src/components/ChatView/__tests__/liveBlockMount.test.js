/* What a live block keeps, and forgets, when its chat is hidden and shown again.
   Its frame is played here: the test sends what the frame would tell. */
import test, { after, afterEach } from 'node:test'
import assert from 'node:assert/strict'
import { act } from 'react'
import { h, mount, unmountAll } from './mountedRender.js'
import { createSsrRenderServer } from '../../../lib/__tests__/ssrRenderServer.mjs'

const page = new EventTarget()
let see = null
Object.assign(window, {
  location: { origin: 'http://localhost' }, innerHeight: 800,
  addEventListener: page.addEventListener.bind(page), removeEventListener: page.removeEventListener.bind(page),
})
document.documentElement.dataset = {}
Object.assign(globalThis, {
  getComputedStyle: () => ({ getPropertyValue: () => '' }),
  IntersectionObserver: class { constructor(tell) { see = near => act(() => tell([{ isIntersecting: near }])) } observe() {} disconnect() {} },
})

const vite = await createSsrRenderServer()
after(() => vite.close())
afterEach(unmountAll)
const { default: LiveBlock } = await vite.ssrLoadModule('/src/components/ChatView/markdown/LiveBlock.jsx')
const { ChatSurfaceHiddenContext } = await vite.ssrLoadModule('/src/components/ChatView/chatSurfaceHiddenContext.js')

async function show(html) {
  const chat = hidden => h(ChatSurfaceHiddenContext.Provider, { value: hidden }, h(LiveBlock, { block: { title: 'Chart', html } }))
  const view = mount(chat(false))
  see(true)
  await act(() => vite.ssrLoadModule('/src/components/ChatView/markdown/LiveFrame.jsx'))
  const frame = () => view.container.querySelector('iframe')
  return {
    drawn: () => frame() !== null,
    height: () => view.container.querySelector('.md-live__view').style.height,
    tell(report, width) {
      const key = /\}\)\("([\d,]+)"\)/.exec(frame().getAttribute('srcDoc'))[1]
      frame().contentWindow ||= {}
      frame().clientWidth = width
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
