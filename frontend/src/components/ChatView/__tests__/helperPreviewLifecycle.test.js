/* Exercise the real preview's read/refresh lifetime after its tray row leaves.
   The tray opens the chat's one preview (HelperPanelHost), which outlives the
   row. Only its HTTP boundary is stubbed; no live backend or browser is
   involved. */
import { after, afterEach, test } from 'node:test'
import assert from 'node:assert/strict'
import { act } from 'react'
import { click, h, mount, unmountAll } from './mountedRender.js'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { createSsrRenderServer } from '../../../lib/__tests__/ssrRenderServer.mjs'
import { TEST_MODEL_REGISTRY } from './modelRegistryRender.js'

const API_STUB = '\0preview-http'
const vite = await createSsrRenderServer({ plugins: [{
  name: 'preview-http', enforce: 'pre',
  resolveId: (source, importer) => /\/(SubagentChatPreview\.jsx|useChatPreview\.js)$/.test(importer || '')
    && source.endsWith('/api/client.js') ? API_STUB : null,
  load: id => id === API_STUB ? 'export const apiFetch = (...args) => globalThis.__previewRead(...args)' : null,
}] })
after(() => vite.close())
const { default: WaitingChip } = await vite.ssrLoadModule('/src/components/ChatView/WaitingChip.jsx')
const { default: HelperPanelHost } = await vite.ssrLoadModule('/src/components/ChatView/HelperPanelHost.jsx')
const client = new QueryClient()
client.setQueryData(['models', 'registry'], TEST_MODEL_REGISTRY)
after(() => client.clear())
afterEach(() => { unmountAll(); delete globalThis.__previewRead })

const helper = { delegation_id: 'helper', task_key: 'Review', provider: 'codex', status: 'running' }
const dialog = () => document.body.querySelector('[role="dialog"]')
const row = container => container.querySelectorAll('button').find(node => node.getAttribute('aria-label')?.startsWith('Review:'))
const flush = () => act(async () => {})
const closeButton = () => dialog().querySelectorAll('button').find(node => node.getAttribute('aria-label') === 'Close conversation preview')
// The chat view: its preview owner around the foot tray, in a wide chat so
// the preview docks and Close takes effect at once.
const hostRef = { current: null }
const setHost = node => {
  if (node) node.clientWidth = 1200
  hostRef.current = node
}
const chatView = ({ chatId, ...tray }) => h(HelperPanelHost, { chatId, hostRef },
  h(WaitingChip, { chatId, ...tray }))

for (const [initialStatus, finalStatus] of [['running', 'needs_review'], ['needs_input', 'completed'], ['paused', 'completed']]) {
  test(`a ${initialStatus} preview survives departure, learns resumption and settlement, and releases refresh on close`, async t => {
    let status = initialStatus
    const reads = []
    globalThis.__previewRead = async (url, { signal }) => {
      reads.push({ url, signal })
      return { ok: true, json: async () => ({ status, provider: 'codex', blocks: [], child_chat_id: 'child' }) }
    }
    const timers = new Map()
    const originalSet = globalThis.setTimeout
    const originalClear = globalThis.clearTimeout
    t.mock.method(globalThis, 'setTimeout', (callback, delay, ...args) => {
      if (delay !== 3000) return originalSet(callback, delay, ...args)
      const id = Symbol('preview timer')
      timers.set(id, callback)
      return id
    })
    t.mock.method(globalThis, 'clearTimeout', id => {
      if (timers.has(id)) timers.delete(id)
      else if (typeof id !== 'symbol') originalClear(id)
    })
    const view = mount(chatView({ chatId: 'parent', helpers: [{ ...helper, status: initialStatus }] }), {
      wrap: node => h(QueryClientProvider, { client }, h('div', { className: 'chat', ref: setHost }, node)),
    })
    click(row(view.container))
    await flush()
    const opened = dialog()
    assert.match(opened.textContent, initialStatus === 'running' ? /Working/ : initialStatus === 'paused' ? /On hold/ : /Waiting for coordinating agent/)
    assert.equal(timers.size, 1)
    view.rerender(chatView({ chatId: 'parent', helpers: [], hidden: true }))
    assert.equal(dialog(), opened, 'neither departure nor owner-card hiding remounts the preview')
    status = 'running'
    await act(async () => {
      const [id, tick] = timers.entries().next().value
      timers.delete(id)
      await tick()
    })
    assert.equal(dialog(), opened)
    assert.match(dialog().textContent, /Working/)
    assert.equal(timers.size, 1, 'held helpers keep observing after resumption')
    status = finalStatus
    await act(async () => {
      const [id, tick] = timers.entries().next().value
      timers.delete(id)
      await tick()
    })
    assert.equal(dialog(), opened)
    assert.match(dialog().textContent, finalStatus === 'completed' ? /Finished/ : /Needs review/)
    assert.doesNotMatch(dialog().textContent, /Still working/)
    assert.equal(timers.size, 0, 'the endpoint settles polling without an intermediate completed tray row')
    assert.ok(reads.every(read => read.url === '/chats/parent/helpers/helper'))
    click(closeButton())
    assert.equal(dialog(), null)
    assert.ok(reads.at(-1).signal.aborted)
    view.rerender(chatView({ chatId: 'parent', helpers: [helper] }))
    assert.equal(dialog(), null, 'returning does not reopen the preview')
    for (const action of ['close', 'switch']) {
      status = initialStatus
      click(row(view.container))
      await flush()
      assert.equal(timers.size, 1)
      if (action === 'close') click(closeButton())
      else view.rerender(chatView({ chatId: 'another-parent', helpers: [] }))
      assert.equal(dialog(), null)
      assert.equal(timers.size, 0, `${action} releases unfinished helper refresh`)
      assert.ok(reads.at(-1).signal.aborted)
      if (action === 'switch') {
        view.rerender(chatView({ chatId: 'parent', helpers: [helper] }))
        assert.equal(dialog(), null, 'coming back to the chat does not revive its old preview')
        assert.equal(timers.size, 0)
      }
    }
  })

}

// A helper with its own chat previews that chat, and the chat's detail carries
// the helper's delegation status: no row has to be left to report it.
for (const [initialStatus, finalStatus] of [['running', 'completed'], ['needs_input', 'completed'], ['running', 'failed']]) {
  test(`a ${initialStatus} helper chat preview learns settlement after its row leaves, then stops refreshing until a row reports it again`, async t => {
    const page = (status, running) => ({ offset: 0, total: 1, running, helper_status: status,
      messages: [{ id: 'm1', role: 'user', content: 'Review the change' }] })
    let detail = page(initialStatus, initialStatus === 'running')
    const reads = []
    globalThis.__previewRead = async (url, { signal }) => {
      reads.push({ url, signal })
      return { ok: true, status: 200, json: async () => detail }
    }
    const timers = new Map()
    const originalSet = globalThis.setTimeout
    const originalClear = globalThis.clearTimeout
    t.mock.method(globalThis, 'setTimeout', (callback, delay, ...args) => {
      if (delay !== 3000 && delay !== 15000) return originalSet(callback, delay, ...args)
      const id = Symbol('preview timer')
      timers.set(id, callback)
      return id
    })
    t.mock.method(globalThis, 'clearTimeout', id => {
      if (timers.has(id)) timers.delete(id)
      else if (typeof id !== 'symbol') originalClear(id)
    })
    const tick = () => act(async () => {
      const [id, callback] = timers.entries().next().value
      timers.delete(id)
      await callback()
    })
    const chatHelper = { ...helper, child_chat_id: 'child', status: initialStatus }
    const view = mount(chatView({ chatId: 'parent', helpers: [chatHelper] }), {
      wrap: node => h(QueryClientProvider, { client }, h('div', { className: 'chat', ref: setHost }, node)),
    })
    click(row(view.container))
    await flush()
    const opened = dialog()
    assert.equal(reads[0].url, '/chats/child?limit=20&compact=1', 'it reads the helper’s own chat')
    assert.match(opened.textContent, initialStatus === 'running' ? /Working/ : /Waiting for coordinating agent/)
    assert.equal(timers.size, 1)
    view.rerender(chatView({ chatId: 'parent', helpers: [], hidden: true }))
    assert.equal(dialog(), opened, 'departure does not remount the preview')

    detail = page(finalStatus, false)
    await tick()
    assert.equal(dialog(), opened)
    assert.match(dialog().textContent, finalStatus === 'completed' ? /Finished/ : /Failed/,
      'the chat’s own detail reports how the helper ended, with no row left to say so')
    assert.doesNotMatch(dialog().textContent, /Working/)
    assert.equal(timers.size, 0, 'a settled helper chat stops refreshing')

    detail = page('running', true)
    view.rerender(chatView({ chatId: 'parent', helpers: [{ ...chatHelper, status: 'running' }] }))
    await flush()
    assert.match(dialog().textContent, /Working/, 'a row reporting the helper resumed wakes the read at once')
    assert.equal(timers.size, 1)
    click(closeButton())
    assert.equal(dialog(), null)
    assert.equal(timers.size, 0)
    assert.ok(reads.at(-1).signal.aborted)
    assert.ok(reads.every(read => read.url === '/chats/child?limit=20&compact=1'))
  })
}
