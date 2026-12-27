/* Helper rows open one integrated preview: docked beside a wide chat, a sheet
   over a narrow one, read-only, open until the reader closes it, with Open chat
   the separate way into the full conversation. Only the HTTP boundary and the
   message renderer are stubbed. */
import test, { after, afterEach } from 'node:test'
import assert from 'node:assert/strict'
import { act } from 'react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { TEST_MODEL_REGISTRY } from './modelRegistryRender.js'
import { click, h, mount, unmountAll } from './mountedRender.js'
import { createSsrRenderServer } from '../../../lib/__tests__/ssrRenderServer.mjs'

const API_STUB = '\0integrated-preview-http'
const vite = await createSsrRenderServer({ plugins: [{
  name: 'integrated-preview-fixture', enforce: 'pre',
  resolveId: (source, importer) => /\/(useChatPreview\.js|HelperPreview\.jsx)$/.test(importer || '')
    && source.endsWith('/api/client.js') ? API_STUB : null,
  load: id => id === API_STUB ? 'export const apiFetch = (...args) => globalThis.__previewRead(...args)' : null,
  transform(_source, id) {
    // Touch as the primary pointer, set per test.
    if (id.endsWith('/lib/pointerPrimary.js')) {
      return 'export const isTouchPrimary = () => !!globalThis.__touchPrimary'
    }
    // Each message renders as its text, so a test reads what the preview shows,
    // and names the chat its tool outputs would be read from.
    if (id.endsWith('/ChatView/MsgContent.jsx')) {
      return "import { createElement } from 'react'\nexport default function Message({ msg, chatId }) { return createElement('p', { 'data-chat': chatId }, msg.content || (msg.blocks || []).map(b => b.content || b.input).join(' ')) }"
    }
  },
}] })
const { integratedChatLayout, DOCK_MIN_HOST_WIDTH } = await vite.ssrLoadModule('/src/components/ChatView/hooks/useIntegratedChatLayout.js')
const { subagentBlocksAsMessages } = await vite.ssrLoadModule('/src/components/ChatView/HelperPreview.jsx')
const { default: HelperPanelHost, loadHelperPreview } = await vite.ssrLoadModule('/src/components/ChatView/HelperPanelHost.jsx')
// As once the chat is idle: a row opens its panel in the tap's own commit.
await loadHelperPreview()
const { default: SubagentChips } = await vite.ssrLoadModule('/src/components/ChatView/SubagentChips.jsx')
const { default: HelperResultCard } = await vite.ssrLoadModule('/src/components/ChatView/HelperResultCard.jsx')
const { default: WaitingChip } = await vite.ssrLoadModule('/src/components/ChatView/WaitingChip.jsx')
const { trayHelpers } = await vite.ssrLoadModule('/src/components/ChatView/goalHelpers.js')
// No garbage-collection timers: one made under a test's mocked clock would
// be cleared under the next test's.
const client = new QueryClient({ defaultOptions: { queries: { gcTime: Infinity } } })
client.setQueryData(['models', 'registry'], TEST_MODEL_REGISTRY)
afterEach(() => { unmountAll(); delete globalThis.__previewRead })
after(() => { client.clear(); return vite.close() })

const flush = () => act(async () => {})
const dialog = view => view.container.querySelector('[role="dialog"]')
const closeButton = view => view.container.querySelector('[aria-label="Close conversation preview"]')

// A chat pane of `width` with its preview owner, as ChatView renders it.
function mountChat(width, rows, props = {}) {
  const hostRef = { current: null }
  const setHost = node => {
    if (node) node.clientWidth = width
    hostRef.current = node
  }
  const chat = next => h(HelperPanelHost, { chatId: 'parent', hostRef, ...props },
    h('div', { className: 'chat', ref: setHost },
      h('div', { className: 'chat__scroll' }, h('p', null, 'parent transcript')),
      h('div', { className: 'chat__foot' }, next, h('textarea', { 'aria-label': 'Message' }))))
  const view = mount(chat(rows), { wrap: node => h(QueryClientProvider, { client }, node) })
  return { ...view, rerender: next => view.rerender(chat(next)) }
}

test('the host width alone picks a side dock or a bottom sheet', () => {
  assert.equal(integratedChatLayout(DOCK_MIN_HOST_WIDTH), 'dock')
  assert.equal(integratedChatLayout(DOCK_MIN_HOST_WIDTH - 1), 'sheet')
  assert.equal(integratedChatLayout(390), 'sheet')
})

test('a subagent transcript reads as ordinary chat turns: its task, then its steps and replies', () => {
  const tool = { type: 'tool', name: 'Read', input: { path: 'a.js' } }
  const messages = subagentBlocksAsMessages([
    { role: 'user', content: 'Audit the login flow' },
    { role: 'assistant', content: 'Reading the code.' },
    tool,
    { role: 'assistant', content: 'Found one issue.' },
    null,
  ])
  assert.deepEqual(messages.map(msg => msg.role), ['user', 'assistant'])
  assert.equal(messages[0].content, 'Audit the login flow')
  assert.deepEqual(messages[1].blocks, [
    { type: 'text', content: 'Reading the code.' }, tool, { type: 'text', content: 'Found one issue.' },
  ])
})

const running = { a1: { description: 'Review the diff', status: 'running', task_type: 'local_agent' } }
// The helper record the endpoint returns; `status` follows the helper.
let subagentStatus = 'running'
let subagentReads = 0
const subagentRead = () => {
  subagentStatus = 'running'
  subagentReads = 0
  globalThis.__previewRead = async () => ({ ok: true, status: 200, json: async () => {
    subagentReads += 1
    return { status: subagentStatus, provider: 'claude', blocks: [{ role: 'user', content: 'Check the diff' }] }
  } })
}

test('a subagent preview outlives its row, and its own read reports how the helper ended', async t => {
  subagentRead()
  t.mock.timers.enable({ apis: ['setTimeout'] })
  const view = mountChat(1200, h(SubagentChips, { subagent: running, chatId: 'parent' }))
  click(view.container.querySelector('.chat__subagent--openable'))
  await flush()
  assert.match(dialog(view).textContent, /Review the diff/)
  assert.match(dialog(view).textContent, /Check the diff/, 'its conversation renders as chat messages')
  assert.match(dialog(view).textContent, /Claude · Working/)

  subagentStatus = 'completed'
  await act(async () => t.mock.timers.runAll())
  assert.match(dialog(view).textContent, /Finished/, 'the next read reports the settled status')
  const reads = subagentReads
  await act(async () => t.mock.timers.runAll())
  assert.equal(subagentReads, reads, 'nothing reads a settled helper again')

  view.rerender(null)
  assert.ok(dialog(view), 'the row leaving the transcript does not close what the reader is inspecting')
  assert.doesNotMatch(dialog(view).textContent, /Open chat/, 'a provider subagent has no chat of its own to open')
  click(closeButton(view))
  assert.equal(dialog(view), null)
})

test('a sheet covers only its chat and a dock leaves the chat usable', async () => {
  for (const [width, layout, inert] of [[700, 'sheet', true], [1400, 'dock', false]]) {
    subagentRead()
    const view = mountChat(width, h(SubagentChips, { subagent: running, chatId: 'parent' }))
    click(view.container.querySelector('.chat__subagent--openable'))
    await flush()
    const layer = view.container.querySelector(`.integrated-chat-layer--${layout}`)
    assert.ok(layer)
    assert.equal(layer.parentNode, view.container.querySelector('.chat'), 'it belongs to its chat pane')
    assert.equal(!!view.container.querySelector('.integrated-chat__scrim'), layout === 'sheet')
    assert.equal(!!view.container.querySelector('.chat__scroll').inert, inert)
    assert.equal(dialog(view).querySelector('textarea'), null, 'the preview never offers a message box')
    view.unmount()
  }
})

test('a sheet slides away before it closes', async t => {
  subagentRead()
  const view = mountChat(700, h(SubagentChips, { subagent: running, chatId: 'parent' }))
  click(view.container.querySelector('.chat__subagent--openable'))
  await flush()
  t.mock.timers.enable({ apis: ['setTimeout'] })
  click(closeButton(view))
  assert.ok(view.container.querySelector('.integrated-chat-layer--leaving'), 'Close starts the exit slide')
  assert.ok(dialog(view))
  act(() => t.mock.timers.tick(200))
  assert.equal(dialog(view), null)
})

function chatReads(pages) {
  const reads = []
  globalThis.__previewRead = async url => {
    reads.push(url)
    const id = decodeURIComponent(url.match(/^\/chats\/([^?/]+)/)[1])
    return { ok: true, status: 200, json: async () => pages[id] }
  }
  return reads
}

test('a helper with its own chat previews that chat, and Open chat navigates to it', async t => {
  window.location = new URL('https://mobius.test/shell')
  t.after(() => { delete window.location })
  const reads = chatReads({ 'child-1': { offset: 0, total: 2, running: true, messages: [
    { id: 'm1', role: 'user', content: 'Audit the login flow' },
    { id: 'm2', role: 'assistant', content: 'Reading the session code.' },
  ] } })
  const nav = []
  const event = { delegation_id: 'd1', child_chat_id: 'child-1', task_key: 'audit-login', title: 'Auditing login',
    provider: 'codex', status: 'running', created_at: 1000 }
  const view = mountChat(1200, h(HelperResultCard, { event, chatId: 'parent' }),
    { onInternalNav: url => nav.push(`${url.pathname}${url.search}`) })
  click(view.container.querySelector('.chat__subagent--openable'))
  await flush()
  assert.deepEqual(reads, ['/chats/child-1?limit=20&compact=1'], 'it reads the helper’s own chat, newest page first')
  assert.match(dialog(view).textContent, /Auditing login/)
  assert.match(dialog(view).textContent, /Working/)
  assert.match(dialog(view).textContent, /Reading the session code\./)
  assert.equal(dialog(view).querySelector('.integrated-chat__earlier'), null, 'the whole chat is loaded')
  click(dialog(view).querySelector('.integrated-chat__open'))
  assert.deepEqual(nav, ['/shell?chat=child-1'])
  assert.equal(dialog(view), null, 'opening the chat closes its preview')
})

test('a background helper row in the foot previews its own chat as well', async () => {
  chatReads({ 'child-2': { offset: 0, total: 0, running: false, messages: [] } })
  const { rows } = trayHelpers({ count: 1, items: [
    { id: 'd2', task_key: 'verify-build', title: 'Checking the build', provider: 'claude', status: 'running', child_chat_id: 'child-2' },
  ] }, null)
  const view = mountChat(1200, h(WaitingChip, { chatId: 'parent', helpers: rows }))
  assert.equal(view.container.querySelector('.chat__subagent--openable'), null)
  click(view.container.querySelector('.chat__handoff-summary').querySelector('button'))
  assert.equal(view.container.querySelector('[role="dialog"]'), null)
  click(view.container.querySelector('.chat__subagent--openable'))
  await flush()
  assert.match(dialog(view).textContent, /Checking the build/)
  assert.match(dialog(view).querySelector('.integrated-chat__open').getAttribute('href'), /chat=child-2/)
})

const chatEvent = { delegation_id: 'd1', child_chat_id: 'child-1', task_key: 'audit-login', title: 'Auditing login',
  provider: 'codex', status: 'running', created_at: 1000 }

test('an embedded chat previews a helper with its own chat through its parent’s record of it', async () => {
  const reads = []
  globalThis.__previewRead = async url => {
    reads.push(url)
    // An embedded session may read only its own chat.
    if (!url.startsWith('/chats/parent/')) return { ok: false, status: 403 }
    return { ok: true, status: 200, json: async () => ({ status: 'running', provider: 'codex', child_chat_id: 'child-1',
      blocks: [{ role: 'user', content: 'Audit the login flow' }] }) }
  }
  const view = mountChat(1200, h(HelperResultCard, { event: chatEvent, chatId: 'parent' }), { embedded: true })
  click(view.container.querySelector('.chat__subagent--openable'))
  await flush()
  assert.deepEqual(reads, ['/chats/parent/helpers/d1'])
  assert.match(dialog(view).textContent, /Audit the login flow/)
  assert.equal(dialog(view).querySelector('[role="alert"]'), null, 'nothing reads as a failure')
  assert.equal(dialog(view).querySelector('[data-chat]').getAttribute('data-chat'), 'parent',
    'an embedded session reads nothing under the helper’s own chat')
})

test('a helper read through its parent renders against its own chat for the owner', async () => {
  globalThis.__previewRead = async () => ({ ok: true, status: 200, json: async () => ({ status: 'completed',
    provider: 'codex', child_chat_id: 'child-1', blocks: [{ role: 'user', content: 'Audit the login flow' }] }) })
  const { child_chat_id: _omitted, ...recorded } = chatEvent
  const view = mountChat(1200, h(HelperResultCard, { event: recorded, chatId: 'parent' }))
  click(view.container.querySelector('.chat__subagent--openable'))
  await flush()
  assert.equal(dialog(view).querySelector('[data-chat]').getAttribute('data-chat'), 'child-1',
    'its tool outputs and thinking are read from the chat that holds them')
})

test('a deleted helper chat reads as unavailable, with nothing to open', async () => {
  globalThis.__previewRead = async () => ({ ok: false, status: 404 })
  const view = mountChat(1200, h(HelperResultCard, { event: chatEvent, chatId: 'parent' }))
  click(view.container.querySelector('.chat__subagent--openable'))
  await flush()
  assert.match(dialog(view).textContent, /isn’t available/)
  assert.equal(dialog(view).querySelector('[role="alert"]'), null)
  assert.equal(dialog(view).querySelector('.integrated-chat__open'), null)
})

// A pane whose foot row opens the preview, then leaves.
function mountWithComposer(width) {
  const hostRef = { current: null }
  const composerRef = { current: null }
  const event = { ...chatEvent }
  const chat = rows => h(HelperPanelHost, { chatId: 'parent', hostRef, composerRef },
    h('div', { className: 'chat', ref: node => {
      if (node) node.clientWidth = width
      hostRef.current = node
    } }, rows, h('textarea', { 'aria-label': 'Message', ref: composerRef })))
  const view = mount(chat(h(HelperResultCard, { event, chatId: 'parent' })),
    { wrap: node => h(QueryClientProvider, { client }, node) })
  return { view, composer: composerRef.current, leave: () => view.rerender(chat(null)) }
}

for (const [layout, width, touch, composerFocused] of [
  ['a docked preview with a mouse', 1200, false, true],
  ['a docked preview on a touch device', 1200, true, false],
  ['a sheet', 700, false, false],
]) {
  test(`closing ${layout} whose row has left ${composerFocused ? 'focuses' : 'leaves alone'} the composer`, async t => {
    chatReads({ 'child-1': { offset: 0, total: 0, running: false, messages: [] } })
    globalThis.__touchPrimary = touch
    window.matchMedia = query => ({ matches: query.includes('reduce') })
    t.after(() => { delete globalThis.__touchPrimary; delete window.matchMedia })
    const { view, composer, leave } = mountWithComposer(width)
    click(view.container.querySelector('.chat__subagent--openable'))
    await flush()
    leave()
    assert.ok(dialog(view), 'the preview outlives its row')
    click(closeButton(view))
    assert.equal(dialog(view), null)
    assert.equal(document.activeElement === composer, composerFocused,
      composerFocused ? 'the reader can type again' : 'the keyboard is not raised for a composer nobody tapped')
  })
}

test('a failed older page keeps the transcript and offers to try again', async () => {
  let failEarlier = true
  globalThis.__previewRead = async url => {
    if (url.includes('before=')) {
      if (failEarlier) return { ok: false, status: 503 }
      return { ok: true, status: 200, json: async () => ({ offset: 0, total: 3, running: false,
        messages: [{ id: 'm0', role: 'user', content: 'Audit the login flow' }] }) }
    }
    return { ok: true, status: 200, json: async () => ({ offset: 1, total: 3, running: false, helper_status: 'completed',
      messages: [{ id: 'm1', role: 'assistant', content: 'Reading.' }, { id: 'm2', role: 'assistant', content: 'Done.' }] }) }
  }
  const view = mountChat(1200, h(HelperResultCard, { event: chatEvent, chatId: 'parent' }))
  click(view.container.querySelector('.chat__subagent--openable'))
  await flush()
  const earlierButton = () => dialog(view).querySelector('.integrated-chat__earlier').querySelector('button')
  assert.equal(earlierButton().textContent, 'Load earlier messages')
  await act(async () => { await click(earlierButton()) })
  await flush()
  assert.match(dialog(view).textContent, /Couldn’t load earlier messages\./)
  assert.equal(earlierButton().textContent, 'Try again')
  assert.equal(dialog(view).querySelector('[role="alert"]'), null, 'nothing reads as a failed conversation')
  assert.match(dialog(view).textContent, /Reading\./, 'the loaded messages stay')
  failEarlier = false
  await act(async () => { await click(earlierButton()) })
  await flush()
  assert.match(dialog(view).textContent, /Audit the login flow/)
  assert.doesNotMatch(dialog(view).textContent, /Couldn’t load/)
  assert.equal(dialog(view).querySelector('.integrated-chat__earlier'), null, 'the whole chat is loaded')
})
