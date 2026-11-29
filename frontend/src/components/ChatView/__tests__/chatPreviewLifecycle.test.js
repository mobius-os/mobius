import { after, afterEach, test } from 'node:test'
import assert from 'node:assert/strict'
import { act } from 'react'
import { h, mount } from './mountedRender.js'
import { createSsrRenderServer } from '../../../lib/__tests__/ssrRenderServer.mjs'

const API_STUB = '\0chat-preview-http'
const vite = await createSsrRenderServer({ plugins: [{
  name: 'chat-preview-http', enforce: 'pre',
  resolveId: (source, importer) => /\/useChatPreview\.js$/.test(importer || '')
    && source.endsWith('/api/client.js') ? API_STUB : null,
  load: id => id === API_STUB ? 'export const apiFetch = (...args) => globalThis.__chatRead(...args)' : null,
}] })
const { useChatPreview } = await vite.ssrLoadModule('/src/components/ChatView/useChatPreview.js')
const { notifyChatRun, notifyChatRunsReopened } = await vite.ssrLoadModule('/src/lib/chatRunEvents.js')
after(() => vite.close())
afterEach(() => { delete globalThis.__chatRead })

const page = (offset, total, running = false) => ({ offset, total, running,
  messages: Array.from({ length: total - offset }, (_, i) => ({ id: offset + i })) })
const failure = status => Object.assign(new Error('Could not load this conversation.'), { status })
// The chat detail endpoint: `respond(before, signal)` returns a page, a
// promise of one, or a `failure`.
function serve(respond) {
  const reads = []
  globalThis.__chatRead = async (url, { signal }) => {
    const before = new URL(url, 'https://mobius.test').searchParams.get('before')
    reads.push({ before: before == null ? null : Number(before), signal })
    const body = await respond(before == null ? null : Number(before), signal)
    return body instanceof Error ? { ok: false, status: body.status } : { ok: true, status: 200, json: async () => body }
  }
  return reads
}
let state
function Harness() { state = useChatPreview('helper'); return null }
const nextRefresh = t => act(async () => t.mock.timers.runAll())
const run = chatId => act(async () => notifyChatRun(chatId))

test('a running chat refreshes until it settles; then only its run events and a reopened stream read it', async t => {
  t.mock.timers.enable({ apis: ['setTimeout'] })
  let running = true
  const reads = serve(() => page(0, 1, running))
  let view
  try {
    await act(async () => { view = mount(h(Harness)) })
    assert.equal(reads.length, 1)
    await nextRefresh(t)
    assert.equal(reads.length, 2, 'a running chat is followed')
    running = false
    await nextRefresh(t)
    assert.equal(reads.length, 3)
    await nextRefresh(t)
    assert.equal(reads.length, 3, 'nothing reads a chat that stopped running')
    await run('helper')
    assert.equal(reads.length, 4, 'its run event reads at once')
    await run('another-chat')
    assert.equal(reads.length, 4, 'another chat’s run is not its business')
    await act(async () => notifyChatRunsReopened())
    assert.equal(reads.length, 5, 'a reopened stream may have missed an event, so it reads once')
    view.unmount()
    assert.equal(reads.at(-1).signal.aborted, true)
    await run('helper')
    await nextRefresh(t)
    assert.equal(reads.length, 5, 'a closed preview reads nothing more')
  } finally { view?.unmount() }
})

test('a run event during a read reads again once that read lands', async t => {
  t.mock.timers.enable({ apis: ['setTimeout'] })
  let land
  const reads = serve(() => reads.length === 1 ? new Promise(resolve => { land = () => resolve(page(0, 1)) }) : page(0, 2, true))
  let view
  try {
    act(() => { view = mount(h(Harness)) })
    await run('helper')
    assert.equal(reads.length, 1, 'one read at a time')
    await act(async () => land())
    assert.equal(reads.length, 2, 'the earlier read may predate the run, so it reads again')
    assert.equal(state.data.detail.running, true)
  } finally { view?.unmount() }
})

test('a late older-page response cannot discard a newer live head', async t => {
  t.mock.timers.enable({ apis: ['setTimeout'] })
  let settleEarlier
  let calls = 0
  serve(before => {
    if (before === 80) return new Promise(resolve => { settleEarlier = () => resolve(page(60, 80)) })
    return ++calls === 1 ? page(80, 100, true) : page(85, 105, true)
  })
  let view
  try {
    await act(async () => { view = mount(h(Harness)) })
    let earlier
    act(() => { earlier = state.fetchNextPage() })
    await run('helper')
    assert.equal(state.data.total, 105)
    await act(async () => { settleEarlier(); await earlier })
    assert.equal(state.data.start, 60)
    assert.equal(state.data.total, 105)
    assert.deepEqual(state.data.messages.map(m => m.id), Array.from({ length: 45 }, (_, i) => i + 60))
  } finally { view?.unmount() }
})

test('a shortened conversation resets its window without reviving discarded older data', async t => {
  t.mock.timers.enable({ apis: ['setTimeout'] })
  let calls = 0
  serve(before => before === 80
    ? page(0, 80)
    : ++calls === 1 ? page(80, 100, true) : page(60, 80))
  let view
  try {
    await act(async () => { view = mount(h(Harness)) })
    await act(async () => state.fetchNextPage())
    assert.equal(state.data.start, 0)
    await run('helper')
    assert.equal(state.data.start, 60)
    assert.equal(state.data.total, 80)
    assert.deepEqual(state.data.messages.map(m => m.id), Array.from({ length: 20 }, (_, i) => i + 60))
  } finally { view?.unmount() }
})

test('a late page from before transcript shrink cannot restore deleted messages', async t => {
  t.mock.timers.enable({ apis: ['setTimeout'] })
  let calls = 0
  let settleEarlier
  let earlierSignal
  serve((before, signal) => {
    if (before === 80) {
      earlierSignal = signal
      return new Promise(resolve => { settleEarlier = () => resolve({ ...page(40, 80), total: 100 }) })
    }
    return ++calls === 1 ? page(80, 100, true) : page(20, 40)
  })
  let view
  try {
    await act(async () => { view = mount(h(Harness)) })
    let earlier
    act(() => { earlier = state.fetchNextPage() })
    await run('helper')
    assert.equal(state.data.total, 40)
    assert.equal(earlierSignal.aborted, true)
    assert.equal(state.isFetchingNextPage, false)
    await act(async () => { settleEarlier(); await earlier })
    assert.equal(state.data.total, 40)
    assert.deepEqual(state.data.messages.map(m => m.id), Array.from({ length: 20 }, (_, i) => i + 20))
  } finally { view?.unmount() }
})

test('a failed refresh keeps the loaded conversation without reporting an error, and the next one still runs', async t => {
  t.mock.timers.enable({ apis: ['setTimeout'] })
  let calls = 0
  serve(() => ++calls === 2 ? failure(503) : page(0, 2))
  let view
  try {
    await act(async () => { view = mount(h(Harness)) })
    await run('helper')
    assert.equal(calls, 2)
    assert.equal(state.isError, false, 'a loaded conversation shows no failure for a missed refresh')
    assert.deepEqual(state.data.messages.map(m => m.id), [0, 1])
    await run('helper')
    assert.equal(calls, 3, 'the next refresh still runs')
  } finally { view?.unmount() }
})

test('a conversation that never loaded reports the failure', async t => {
  t.mock.timers.enable({ apis: ['setTimeout'] })
  serve(() => failure(500))
  let view
  try {
    await act(async () => { view = mount(h(Harness)) })
    assert.equal(state.isPending, false)
    assert.equal(state.isError, true)
  } finally { view?.unmount() }
})

test('a deleted chat is final: it reads as unavailable and nothing reads it again', async t => {
  t.mock.timers.enable({ apis: ['setTimeout'] })
  let calls = 0
  serve(() => ++calls > 1 ? failure(404) : page(0, 2, true))
  let view
  try {
    await act(async () => { view = mount(h(Harness)) })
    await nextRefresh(t)
    assert.equal(state.isUnavailable, true)
    assert.equal(state.isError, false)
    await run('helper')
    await nextRefresh(t)
    assert.equal(calls, 2, 'nothing reads a deleted chat again')
  } finally { view?.unmount() }
})

test('a failed older page is reported beside the loaded window, and a retry clears it', async t => {
  t.mock.timers.enable({ apis: ['setTimeout'] })
  let failEarlier = true
  serve(before => before == null ? page(80, 100) : failEarlier ? failure(503) : page(60, 80))
  let view
  try {
    await act(async () => { view = mount(h(Harness)) })
    await act(async () => state.fetchNextPage())
    assert.equal(state.isEarlierError, true)
    assert.equal(state.isError, false, 'the loaded conversation shows no failure')
    assert.equal(state.data.start, 80)
    failEarlier = false
    await act(async () => state.fetchNextPage())
    assert.equal(state.isEarlierError, false)
    assert.equal(state.data.start, 60)
  } finally { view?.unmount() }
})
