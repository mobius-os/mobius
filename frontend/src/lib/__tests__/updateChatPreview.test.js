/* Drive the Settings repair preview in its own pane, without a real update. */
import test, { after, afterEach } from 'node:test'
import assert from 'node:assert/strict'
import { act, createElement as h } from 'react'
import { click, mount, unmountAll } from '../../components/ChatView/__tests__/mountedRender.js'
import { createSsrRenderServer } from './ssrRenderServer.mjs'

const vite = await createSsrRenderServer({ plugins: [{
  name: 'update-preview-transcript-fixture',
  transform(_source, id) {
    if (id.endsWith('/ChatView/MsgContent.jsx')) return 'export default function Message() { return null }'
    if (id.endsWith('/SettingsView/UpdateReviewModal.jsx')) return 'export default function Review() { return null }'
  },
}] })
const { PlatformUpdatesView } = await vite.ssrLoadModule('/src/components/SettingsView/PlatformUpdates.jsx')
await vite.ssrLoadModule('/src/components/ChatView/BackgroundChatPreview.jsx')
const originalFetch = globalThis.fetch
afterEach(() => {
  unmountAll()
  globalThis.fetch = originalFetch
})
after(() => vite.close())

function fixture(width, override = {}) {
  const opened = []
  const hostRef = { current: null }
  const update = {
    platform: { state: 'conflict', conflict_chat_id: 'repair-1', ...override },
    phase: 'idle', resolve: async () => 'repair-1', resume: async () => 'repair-2',
  }
  const settings = (active = true) => h(PlatformUpdatesView, {
    update, active, previewHostRef: hostRef, onOpenChat: id => opened.push(id),
  })
  const wrap = node => h('div', null,
    h('div', { className: 'other-pane' }),
    h('div', { ref: node => { if (node) node.clientWidth = width; hostRef.current = node } },
      h('div', { className: 'settings' }, node)))
  const view = mount(settings(), { wrap })
  return { view, opened, hostRef, settings,
    button: label => view.container.querySelectorAll('button').find(node => node.textContent === label) }
}

function useChatFetch(detail, status = 200) {
  globalThis.fetch = async (url, init) => {
    assert.match(String(url), /\/chats\/repair-[12]\?limit=20/)
    assert.ok(!init?.method || init.method === 'GET')
    return {
      ok: status === 200, status,
      json: async () => ({ title: 'Update repair', messages: [], offset: 0, total: 0, ...detail }),
    }
  }
}
async function find(view, text) {
  const panel = () => view.container.querySelector('[role="dialog"]')
  for (let i = 0; i < 40 && !panel()?.textContent.includes(text); i += 1) {
    await act(() => new Promise(resolve => setTimeout(resolve, 10)))
  }
  assert.ok(panel()?.textContent.includes(text), `preview reaches "${text}"`)
  return panel()
}

for (const [width, layout] of [[1400, 'dock'], [390, 'sheet']]) {
  test(`Finish in chat previews without navigating in a ${layout}`, async () => {
    useChatFetch({ pending_question_id: 'question' })
    const { view, opened, hostRef, button } = fixture(width)
    click(button('Finish in chat'))
    const panel = await find(view, 'Waiting for your answer')
    assert.match(panel.textContent, /Open chat to reply/)
    assert.doesNotMatch(panel.textContent, /\bKeep\b/)
    assert.equal(view.container.querySelector('textarea'), null)
    const layer = panel.closest('.integrated-chat-layer')
    assert.ok(layer.className.includes(`integrated-chat-layer--${layout}`))
    assert.equal(layer.parentNode, hostRef.current)
    assert.equal(!!view.container.querySelector('.settings').inert, layout === 'sheet')
    assert.equal(!!view.container.querySelector('.other-pane').inert, false)
    assert.deepEqual(opened, [])
    click(view.container.querySelector('.integrated-chat__open'))
    assert.deepEqual(opened, ['repair-1'])
    assert.equal(view.container.querySelector('[role="dialog"]'), null)
  })
}

test('hiding Settings closes the preview and does not revive it when returning', async () => {
  useChatFetch({})
  const { view, opened, button, settings } = fixture(1400)
  click(button('Finish in chat'))
  await find(view, 'Update repair')
  view.rerender(settings(false))
  assert.equal(view.container.querySelector('[role="dialog"]'), null)
  view.rerender(settings())
  assert.equal(view.container.querySelector('[role="dialog"]'), null)
  assert.deepEqual(opened, [])
})

test('a removed repair chat is reported without a broken Open chat action', async () => {
  useChatFetch({}, 404)
  const { view, button } = fixture(1400)
  click(button('Finish in chat'))
  await find(view, 'This chat is no longer available.')
  assert.equal(view.container.querySelector('.integrated-chat__open'), null)
})

test('an app preview reads its chat inside the app pane and Open chat navigates', async () => {
  const { default: AppChatPreview, showAppChatPreview, closeAppChatPreview, keepVisibleAppChatPreviews } =
    await vite.ssrLoadModule('/src/components/Shell/AppChatPreview.jsx')
  const visible = new Set(['7'])
  let previews = showAppChatPreview({}, 7, 'repair-1', visible)
  assert.equal(showAppChatPreview(previews, '7', 'repair-1', visible), previews)
  assert.deepEqual(keepVisibleAppChatPreviews(previews, new Set(['8'])), {})
  assert.deepEqual(closeAppChatPreview(previews, 7), {})

  useChatFetch({ running: true })
  const opened = []
  const closed = []
  const hostRef = { current: null }
  const view = mount(h(AppChatPreview, {
    appId: 7, chatId: previews['7'], hostRef, onOpenChat: id => opened.push(id), onClose: id => closed.push(id),
  }), { wrap: node => h('div', { ref: el => { if (el) el.clientWidth = 1400; hostRef.current = el } },
    h('div', { className: 'canvas-wrap' }), node) })
  const panel = await find(view, 'Working')
  assert.equal(panel.closest('.integrated-chat-layer').parentNode, hostRef.current)
  assert.equal(view.container.querySelector('textarea'), null)
  click(view.container.querySelector('.integrated-chat__open'))
  assert.deepEqual(opened, ['repair-1'])
  assert.deepEqual(closed, [7])
})

test('an app hidden before its open-existing-chat check settles gets no preview later', async () => {
  const { useAppChatPreviews } = await vite.ssrLoadModule('/src/components/Shell/AppChatPreview.jsx')
  let api = null
  function Harness({ visible }) {
    api = useAppChatPreviews(visible)
    return null
  }
  const view = mount(h(Harness, { visible: new Set(['7']) }))
  view.rerender(h(Harness, { visible: new Set() }))
  // The existence check resolves only after the app left the screen.
  act(() => api.show(7, 'repair-1'))
  assert.deepEqual(api.previews, {})
  view.rerender(h(Harness, { visible: new Set(['7']) }))
  assert.deepEqual(api.previews, {})
  act(() => api.show(7, 'repair-1'))
  assert.deepEqual(api.previews, { 7: 'repair-1' })
})

test('an app preview whose code fails to load shows a notice that closes, inside its pane', async () => {
  const failing = await createSsrRenderServer({ plugins: [{
    name: 'failing-preview-chunk',
    transform(_source, id) {
      if (id.endsWith('/ChatView/BackgroundChatPreview.jsx')) return 'throw new Error("chunk failed")'
    },
  }] })
  const quiet = console.error
  console.error = () => {}
  try {
    const { default: AppChatPreview } = await failing.ssrLoadModule('/src/components/Shell/AppChatPreview.jsx')
    const closed = []
    const view = mount(h('div', { className: 'pane' }, h(AppChatPreview, {
      appId: 7, chatId: 'repair-1', hostRef: { current: null }, onOpenChat: () => {}, onClose: id => closed.push(id),
    })))
    const alert = () => view.container.querySelector('[role="alert"]')
    for (let i = 0; i < 40 && !alert(); i += 1) await act(() => new Promise(resolve => setTimeout(resolve, 10)))
    assert.match(alert()?.textContent || '', /Couldn't open this panel/)
    assert.ok(view.container.querySelector('.pane').contains(alert()))
    click(view.container.querySelectorAll('button').find(node => node.textContent === 'Close'))
    assert.deepEqual(closed, [7])
  } finally {
    console.error = quiet
    await failing.close()
  }
})
