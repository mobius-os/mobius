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
  resolveId: (source, importer) => /\/(HelperPreview\.jsx|useChatPreview\.js)$/.test(importer || '')
    && source.endsWith('/api/client.js') ? API_STUB : null,
  load: id => id === API_STUB ? 'export const apiFetch = (...args) => globalThis.__previewRead(...args)' : null,
}] })
after(() => vite.close())
const { default: WaitingChip } = await vite.ssrLoadModule('/src/components/ChatView/WaitingChip.jsx')
const { default: HelperPanelHost, loadHelperPreview } = await vite.ssrLoadModule('/src/components/ChatView/HelperPanelHost.jsx')
// As once the chat is idle: a row opens its panel in the tap's own commit.
await loadHelperPreview()
const { notifyChatRun } = await vite.ssrLoadModule('/src/lib/chatRunEvents.js')
// No garbage-collection timers: one made under a test's mocked clock would
// be cleared under the next test's.
const client = new QueryClient({ defaultOptions: { queries: { gcTime: Infinity } } })
client.setQueryData(['models', 'registry'], TEST_MODEL_REGISTRY)
after(() => client.clear())
afterEach(() => { unmountAll(); delete globalThis.__previewRead })

const helper = { delegation_id: 'helper', task_key: 'Review', provider: 'codex', status: 'running' }
const dialog = () => document.body.querySelector('[role="dialog"]')
function openHelper(container) {
  const summary = container.querySelector('.chat__handoff-summary').querySelector('button')
  if (summary.getAttribute('aria-expanded') === 'false') click(summary)
  click(container.querySelectorAll('button').find(node => node.getAttribute('aria-label')?.startsWith('Review:')))
}
const flush = () => act(async () => {})
const closeButton = () => dialog().querySelectorAll('button').find(node => node.getAttribute('aria-label') === 'Close conversation preview')
// The chat view: its preview owner around the foot tray, with reduced motion so
// closing takes effect at once.
window.matchMedia = query => ({ matches: query.includes('reduce') })
const hostRef = { current: null }
const setHost = node => {
  if (node) node.clientWidth = 1200
  hostRef.current = node
}
const chatView = ({ chatId, offScreen, ...tray }) => h(HelperPanelHost, { chatId, hostRef, hidden: offScreen },
  h(WaitingChip, { chatId, ...tray }))
const mountChatView = helpers => mount(chatView({ chatId: 'parent', helpers }), {
  wrap: node => h(QueryClientProvider, { client }, h('div', { className: 'chat', ref: setHost }, node)),
})
// Whatever the preview has scheduled next, run now.
const nextRefresh = async t => {
  await act(async () => t.mock.timers.runAll())
  await flush()
}

for (const [initialStatus, finalStatus] of [['running', 'needs_review'], ['needs_input', 'completed'], ['paused', 'completed']]) {
  test(`a ${initialStatus} recorded preview survives departure, learns resumption and settlement, and releases refresh on close`, async t => {
    t.mock.timers.enable({ apis: ['setTimeout'] })
    let status = initialStatus
    const reads = []
    globalThis.__previewRead = async (url, { signal }) => {
      reads.push({ url, signal })
      return { ok: true, json: async () => ({ status, provider: 'codex', blocks: [], child_chat_id: 'child' }) }
    }
    const view = mountChatView([{ ...helper, status: initialStatus }])
    openHelper(view.container)
    await flush()
    const opened = dialog()
    assert.match(opened.textContent, initialStatus === 'running' ? /Working/ : initialStatus === 'paused' ? /On hold/ : /Waiting for coordinating agent/)
    view.rerender(chatView({ chatId: 'parent', helpers: [], hidden: true }))
    assert.equal(dialog(), opened, 'neither departure nor owner-card hiding remounts the preview')
    status = 'running'
    await nextRefresh(t)
    assert.equal(dialog(), opened)
    assert.match(dialog().textContent, /Working/, 'an unfinished helper is read again')
    status = finalStatus
    await nextRefresh(t)
    assert.match(dialog().textContent, finalStatus === 'completed' ? /Finished/ : /Needs review/)
    const settled = reads.length
    await nextRefresh(t)
    assert.equal(reads.length, settled, 'its own read settles it, with no completed row left')
    assert.ok(reads.every(read => read.url === '/chats/parent/helpers/helper'))
    click(closeButton())
    assert.equal(dialog(), null)
    assert.ok(reads.at(-1).signal.aborted)
    view.rerender(chatView({ chatId: 'parent', helpers: [helper] }))
    assert.equal(dialog(), null, 'returning does not reopen the preview')
    for (const action of ['close', 'switch', 'leave']) {
      status = initialStatus
      openHelper(view.container)
      await flush()
      if (action === 'close') {
        assert.equal(closeButton(), undefined, 'the row itself closes what it raised')
        openHelper(view.container)
      }
      else if (action === 'switch') view.rerender(chatView({ chatId: 'another-parent', helpers: [] }))
      else view.rerender(chatView({ chatId: 'parent', helpers: [helper], offScreen: true }))
      assert.equal(dialog(), null)
      const before = reads.length
      await nextRefresh(t)
      assert.equal(reads.length, before, `${action} releases unfinished helper refresh`)
      assert.ok(reads.at(-1).signal.aborted)
      if (action !== 'close') {
        view.rerender(chatView({ chatId: 'parent', helpers: [helper] }))
        assert.equal(dialog(), null, 'coming back to the chat does not revive its old preview')
      }
    }
  })
}

// A helper with its own chat previews that chat, and the chat's detail carries
// the helper's delegation status: no row has to be left to report it. Its run
// events, not a row, wake a preview that stopped reading.
for (const [initialStatus, finalStatus] of [['running', 'completed'], ['needs_input', 'completed'], ['running', 'failed']]) {
  test(`a ${initialStatus} helper chat preview learns settlement after its row leaves, and its next run wakes it`, async t => {
    t.mock.timers.enable({ apis: ['setTimeout'] })
    const page = (status, running) => ({ offset: 0, total: 1, running, helper_status: status,
      messages: [{ id: 'm1', role: 'user', content: 'Review the change' }] })
    let detail = page(initialStatus, initialStatus === 'running')
    const reads = []
    globalThis.__previewRead = async (url, { signal }) => {
      reads.push({ url, signal })
      return { ok: true, status: 200, json: async () => detail }
    }
    const view = mountChatView([{ ...helper, child_chat_id: 'child', status: initialStatus }])
    openHelper(view.container)
    await flush()
    const opened = dialog()
    assert.equal(reads[0].url, '/chats/child?limit=20&compact=1', 'it reads the helper’s own chat')
    assert.match(opened.textContent, initialStatus === 'running' ? /Working/ : /Waiting for coordinating agent/)
    view.rerender(chatView({ chatId: 'parent', helpers: [], hidden: true }))
    assert.equal(dialog(), opened, 'departure does not remount the preview')

    detail = page(finalStatus, false)
    await act(async () => notifyChatRun('child'))
    assert.equal(dialog(), opened)
    assert.match(dialog().textContent, finalStatus === 'completed' ? /Finished/ : /Failed/,
      'the chat’s own detail reports how the helper ended, with no row left to say so')
    const settled = reads.length
    await nextRefresh(t)
    assert.equal(reads.length, settled, 'nothing reads a chat that is not running')

    detail = page('running', true)
    await act(async () => notifyChatRun('child'))
    assert.match(dialog().textContent, /Working/, 'the helper’s next run wakes the read at once')
    click(closeButton())
    assert.equal(dialog(), null)
    assert.ok(reads.at(-1).signal.aborted)
    const closed = reads.length
    await act(async () => notifyChatRun('child'))
    await nextRefresh(t)
    assert.equal(reads.length, closed, 'a closed preview reads nothing more')
    assert.ok(reads.every(read => read.url === '/chats/child?limit=20&compact=1'))
  })
}
