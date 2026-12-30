/* An app opened inside a chat follows whether that chat is on screen. A
   stand-in canvas records the visibility it is given. */
import test, { after, afterEach } from 'node:test'
import assert from 'node:assert/strict'
import { act } from 'react'
import { h, mount, unmountAll } from './mountedRender.js'
import { createSsrRenderServer } from '../../../lib/__tests__/ssrRenderServer.mjs'

const vite = await createSsrRenderServer({ plugins: [{
  name: 'app-canvas-stand-in',
  enforce: 'pre',
  resolveId: id => id.endsWith('/AppCanvas.jsx') ? '\0app-canvas-stand-in' : null,
  load: id => id === '\0app-canvas-stand-in'
    ? "import { createElement } from 'react'\nexport default ({ visible }) => createElement('p', null, visible ? 'visible' : 'hidden')"
    : null,
}] })
after(() => vite.close())
afterEach(unmountAll)
const { AppBlockView } = await vite.ssrLoadModule('/src/components/ChatView/markdown/AppBlockParts.jsx')
const { ChatSurfaceHiddenContext } = await vite.ssrLoadModule('/src/components/ChatView/chatSurfaceHiddenContext.js')

test('an app opened in a chat is hidden while that chat is kept off screen', { timeout: 30_000 }, async () => {
  const chat = hidden => h(ChatSurfaceHiddenContext.Provider, { value: hidden },
    h(AppBlockView, { app: { id: 80, slug: 'example', name: 'Example' }, intent: 'open:1', height: 480, onHostRequest() {} }))
  const view = mount(chat(false))
  // The canvas is loaded lazily, at a speed that depends on the machine.
  while (view.container.textContent.startsWith('Opening')) await act(() => new Promise(resolve => setTimeout(resolve, 5)))
  assert.equal(view.container.textContent, 'visible')
  view.rerender(chat(true))
  assert.equal(view.container.textContent, 'hidden')
  view.rerender(chat(false))
  assert.equal(view.container.textContent, 'visible')
})
