/* Drive the Settings repair preview in its own pane, without a real update. */
import test, { after, afterEach } from 'node:test'
import assert from 'node:assert/strict'
import { act, createElement as h } from 'react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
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
const { default: usePlatformUpdates } = await vite.ssrLoadModule('/src/components/SettingsView/usePlatformUpdates.js')
const { platformStatusQueries } = await vite.ssrLoadModule('/src/hooks/queries.js')
const originalFetch = globalThis.fetch
afterEach(() => {
  unmountAll()
  globalThis.fetch = originalFetch
})
after(() => vite.close())

function fixture(width) {
  const opened = []
  const hostRef = { current: null }
  const update = {
    platform: { state: 'conflict', conflict_chat_id: 'repair-1' },
    phase: 'idle', resolve: async () => 'repair-1',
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

const reply = (body, status = 200) => ({ ok: status < 400, status, json: async () => body })
function controllerFixture(initialPlatform) {
  let platform = initialPlatform
  let holdStatus
  const calls = []
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  globalThis.fetch = async (target, options) => {
    const path = String(target).split('/api').at(-1)
    calls.push(path)
    if (path === '/platform/status') {
      if (holdStatus) {
        const held = holdStatus
        holdStatus = null
        return held
      }
      return reply(platform)
    }
    if (path === '/platform/conflict-resolver-chat') {
      const request = JSON.parse(options.body)
      assert.equal(request.agent?.model, 'example-model')
      platform = { ...platform, conflict_chat_id: 'repair-1' }
      return reply({ chat_id: 'repair-1' })
    }
    if (path === '/platform/check') return reply({ state: 'up_to_date' })
    if (path === '/platform/apply') return reply({ detail: 'Example apply error' }, 409)
    if (path === '/platform/update-progress') return reply({})
    if (path === '/admin/rebuild') return reply({ state: 'idle' })
    if (path === '/version') return reply({})
    if (path.startsWith('/chats/repair-1?')) {
      return reply({ title: 'Update repair', messages: [], offset: 0, total: 0 })
    }
    throw new Error(`Unexpected fixture request: ${path}`)
  }
  const hostRef = { current: null }
  let update
  function Controller() {
    update = usePlatformUpdates({ active: true, chooseAgent: async () => ({ model: 'example-model' }) })
    return h(PlatformUpdatesView, { update, previewHostRef: hostRef, onOpenChat() {} })
  }
  const view = mount(h(QueryClientProvider, { client },
    h('div', { ref: node => { if (node) node.clientWidth = 1400; hostRef.current = node } },
      h('div', { className: 'settings' }, h(Controller)))))
  return { view, client, update: () => update, calls,
    setPlatform: value => { platform = value },
    holdStatus: () => {
      let release
      holdStatus = new Promise(resolve => { release = resolve })
      return body => release(reply(body))
    },
    button: label => view.container.querySelectorAll('button').find(node => node.textContent === label) }
}

test('a newly created repair stays followed after its preview closes', async () => {
  const { view, button, calls, setPlatform } = controllerFixture({ state: 'conflict' })
  await act(async () => {})
  click(button('Finish update'))
  await find(view, 'Update repair')
  assert.equal(calls.filter(path => path === '/platform/conflict-resolver-chat').length, 1)
  assert.ok(button('Finish in chat'))
  click(view.container.querySelector('[aria-label="Close conversation preview"]'))
  await act(async () => {})
  const count = calls.filter(path => path === '/platform/status').length
  await act(async () => { notifyChatRun('another-chat') })
  assert.equal(calls.filter(path => path === '/platform/status').length, count)
  setPlatform({ state: 'up_to_date' })
  await act(async () => { notifyChatRun('repair-1'); notifyChatRunsReopened() })
  assert.equal(calls.filter(path => path === '/platform/status').length, count + 2)
  assert.equal(view.container.querySelector('[role="dialog"]'), null)
  assert.ok(button('Check for updates'), 'the completed repair replaces the conflict action')
})

test('an older repair-event status read cannot overwrite Check or its cached result', async () => {
  const { update, holdStatus, client } = controllerFixture({ state: 'conflict', conflict_chat_id: 'repair-1' })
  await act(async () => { update().followRepairChat('repair-1', 'resolver') })
  const release = holdStatus()
  await act(async () => { notifyChatRun('repair-1') })
  await act(async () => { await update().check() })
  assert.equal(update().platform.state, 'up_to_date')
  await act(async () => { release({ state: 'conflict', conflict_chat_id: 'repair-1' }) })
  assert.equal(update().platform.state, 'up_to_date')
  assert.equal(client.getQueryData(platformStatusQueries.current.key).state, 'up_to_date')
})

test('opening and closing an agent repair keeps an error-only blocker and its chat reachable', async () => {
  const { view, update, button, calls } = controllerFixture({ state: 'ready' })
  await act(async () => { await update().execute({ plan_id: 'example' }, 'apply') })
  assert.ok(button('Ask Möbius'))
  await act(async () => { update().followRepairChat('repair-1', 'agent') })
  click(button('Open chat'))
  await find(view, 'Update repair')
  click(view.container.querySelector('[aria-label="Close conversation preview"]'))
  assert.equal(update().error, 'Example apply error')
  assert.ok(button('Open chat'))
  assert.ok(!calls.includes('/platform/conflict-resolver-chat'), 'reopening does not start a new repair')
  await act(async () => { await update().check() })
  assert.equal(update().error, '')
  assert.ok(button('Check for updates'), 'a fresh successful check retires the error-only affordance')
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
