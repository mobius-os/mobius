/* Drive the Settings repair preview in its own pane, without a real update. */
import test, { after, afterEach } from 'node:test'
import assert from 'node:assert/strict'
import { act, createElement as h } from 'react'
import { click, mount, unmountAll } from '../../components/ChatView/__tests__/mountedRender.js'
import { createSsrRenderServer } from './ssrRenderServer.mjs'

const vite = await createSsrRenderServer({ plugins: [{
  name: 'update-preview-transcript-fixture',
  transform(_source, id) {
    if (id.endsWith('/ChatView/MsgContent.jsx')) return `export default function Message({ msg }) {
      if (msg.id === 'unrenderable') throw new Error('Unrenderable fixture message')
      return null
    }`
    if (id.endsWith('/SettingsView/UpdateReviewModal.jsx')) return 'export default function Review() { return null }'
  },
}] })
const { PlatformUpdatesView } = await vite.ssrLoadModule('/src/components/SettingsView/PlatformUpdates.jsx')
await vite.ssrLoadModule('/src/components/SettingsView/UpdateChatPreview.jsx')
const { notifyChatRun, notifyChatRunsReopened } = await vite.ssrLoadModule('/src/lib/chatRunEvents.js')
const originalFetch = globalThis.fetch
afterEach(() => {
  unmountAll()
  globalThis.fetch = originalFetch
})
after(() => vite.close())

function fixture(width) {
  const opened = []
  let statusRefreshes = 0
  const hostRef = { current: null }
  const update = {
    platform: { state: 'conflict', conflict_chat_id: 'repair-1' },
    phase: 'idle', resolve: async () => 'repair-1',
    refreshUpdateStatus: () => { statusRefreshes++ },
  }
  const settings = (active = true) => h(PlatformUpdatesView, {
    update, active, previewHostRef: hostRef, onOpenChat: id => opened.push(id),
  })
  const wrap = node => h('div', null,
    h('div', { className: 'other-pane' }),
    h('div', { ref: node => { if (node) node.clientWidth = width; hostRef.current = node } },
      h('div', { className: 'settings' }, node)))
  const view = mount(settings(), { wrap })
  return { view, opened, hostRef, settings, refreshes: () => statusRefreshes,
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
    useChatFetch(width === 390 ? { handoff: { kind: 'owner_input' } } : { pending_question_id: 'question' })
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
    assert.equal(view.container.querySelector('.integrated-chat__open').getAttribute('href'),
      '/shell/?chat=repair-1&repair=1')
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

test('opening, repair run events, and closing all refresh update status', async () => {
  useChatFetch({})
  const { view, button, refreshes } = fixture(1400)
  click(button('Finish in chat'))
  await find(view, 'Update repair')
  assert.equal(refreshes(), 1)
  await act(async () => { notifyChatRun('another-chat') })
  assert.equal(refreshes(), 1)
  await act(async () => { notifyChatRun('repair-1'); notifyChatRunsReopened() })
  assert.equal(refreshes(), 3)
  click(view.container.querySelector('[aria-label="Close conversation preview"]'))
  assert.equal(refreshes(), 4)
  await act(async () => { notifyChatRun('repair-1') })
  assert.equal(refreshes(), 4, 'the closed preview unsubscribes')
})

test('an unrenderable preview leaves Settings available with a direct repair link', async () => {
  useChatFetch({ messages: [{ id: 'unrenderable', role: 'assistant' }], total: 1 })
  const { view, button } = fixture(1400)
  click(button('Finish in chat'))
  for (let i = 0; i < 40 && !view.container.querySelector('[role="alert"]'); i += 1) {
    await act(() => new Promise(resolve => setTimeout(resolve, 10)))
  }
  assert.match(view.container.querySelector('[role="alert"]').textContent, /Couldn't open this panel/)
  assert.ok(button('Finish in chat'), 'the failure does not replace Settings')
  assert.equal(view.container.querySelector('.settings__update-chat-fallback').getAttribute('href'),
    '/shell/?chat=repair-1&repair=1')
  click(button('Close'))
  assert.equal(view.container.querySelector('[role="alert"]'), null)
})

test('a removed repair chat is reported without a broken Open chat action', async () => {
  useChatFetch({}, 404)
  const { view, button } = fixture(1400)
  click(button('Finish in chat'))
  await find(view, 'This update chat is no longer available.')
  assert.equal(view.container.querySelector('.integrated-chat__open'), null)
})
