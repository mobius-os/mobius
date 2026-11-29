import { after, test } from 'node:test'
import assert from 'node:assert/strict'
import { act } from 'react'
import { h, mount } from './mountedRender.js'
import { createSsrRenderServer } from '../../../lib/__tests__/ssrRenderServer.mjs'

const vite = await createSsrRenderServer()
const { useChatPreview } = await vite.ssrLoadModule('/src/components/ChatView/useChatPreview.js')
after(() => vite.close())
const page = (offset, total, running = false) => ({ offset, total, running,
  messages: Array.from({ length: total - offset }, (_, i) => ({ id: offset + i })) })

test('an idle preview notices resume, switches cadence, and stops refreshing when closed', async t => {
  t.mock.timers.enable({ apis: ['setTimeout'] })
  const requests = []
  let state
  const read = async (_chatId, limit, before, signal) => {
    requests.push({ limit, before, signal })
    return page(0, requests.length, requests.length > 1)
  }
  function Harness() { state = useChatPreview('helper', { read }); return null }
  let view
  try {
    await act(async () => { view = mount(h(Harness)) })
    assert.equal(requests.length, 1)
    assert.equal(state.data.detail.running, false)
    await act(async () => t.mock.timers.tick(14999))
    assert.equal(requests.length, 1)
    await act(async () => t.mock.timers.tick(1))
    assert.equal(requests.length, 2)
    assert.equal(state.data.detail.running, true)
    await act(async () => t.mock.timers.tick(3000))
    assert.equal(requests.length, 3)
    view.unmount()
    assert.equal(requests.at(-1).signal.aborted, true)
    await act(async () => t.mock.timers.tick(30000))
    assert.equal(requests.length, 3)
  } finally { view?.unmount() }
})

test('a late older-page response cannot discard a newer live head', async t => {
  t.mock.timers.enable({ apis: ['setTimeout'] })
  let state
  let settleEarlier
  let calls = 0
  const read = async (_chatId, _limit, before) => {
    if (before === 80) return new Promise(resolve => { settleEarlier = () => resolve(page(60, 80)) })
    return ++calls === 1 ? page(80, 100, true) : page(85, 105, true)
  }
  function Harness() { state = useChatPreview('helper', { read }); return null }
  let view
  try {
    await act(async () => { view = mount(h(Harness)) })
    let earlier
    act(() => { earlier = state.fetchNextPage() })
    await act(async () => t.mock.timers.tick(3000))
    assert.equal(state.data.total, 105)
    await act(async () => { settleEarlier(); await earlier })
    assert.equal(state.data.start, 60)
    assert.equal(state.data.total, 105)
    assert.deepEqual(state.data.messages.map(m => m.id), Array.from({ length: 45 }, (_, i) => i + 60))
  } finally { view?.unmount() }
})

test('a shortened conversation resets its window without reviving discarded older data', async t => {
  t.mock.timers.enable({ apis: ['setTimeout'] })
  let state
  let calls = 0
  const read = async (_chatId, _limit, before) => before === 80
    ? page(0, 80)
    : ++calls === 1 ? page(80, 100, true) : page(60, 80)
  function Harness() { state = useChatPreview('helper', { read }); return null }
  let view
  try {
    await act(async () => { view = mount(h(Harness)) })
    await act(async () => state.fetchNextPage())
    assert.equal(state.data.start, 0)
    await act(async () => t.mock.timers.tick(3000))
    assert.equal(state.data.start, 60)
    assert.equal(state.data.total, 80)
    assert.deepEqual(state.data.messages.map(m => m.id), Array.from({ length: 20 }, (_, i) => i + 60))
  } finally { view?.unmount() }
})

test('a late page from before transcript shrink cannot restore deleted messages', async t => {
  t.mock.timers.enable({ apis: ['setTimeout'] })
  let state
  let calls = 0
  let settleEarlier
  let earlierSignal
  const read = async (_chatId, _limit, before, signal) => {
    if (before === 80) {
      earlierSignal = signal
      return new Promise(resolve => { settleEarlier = () => resolve({ ...page(40, 80), total: 100 }) })
    }
    return ++calls === 1 ? page(80, 100, true) : page(20, 40)
  }
  function Harness() { state = useChatPreview('helper', { read }); return null }
  let view
  try {
    await act(async () => { view = mount(h(Harness)) })
    let earlier
    act(() => { earlier = state.fetchNextPage() })
    await act(async () => t.mock.timers.tick(3000))
    assert.equal(state.data.total, 40)
    assert.equal(earlierSignal.aborted, true)
    assert.equal(state.isFetchingNextPage, false)
    await act(async () => { settleEarlier(); await earlier })
    assert.equal(state.data.total, 40)
    assert.deepEqual(state.data.messages.map(m => m.id), Array.from({ length: 20 }, (_, i) => i + 20))
  } finally { view?.unmount() }
})

const failure = status => Object.assign(new Error('Could not load this conversation.'), { status })

test('a failed refresh keeps the loaded conversation without reporting an error, and keeps trying', async t => {
  t.mock.timers.enable({ apis: ['setTimeout'] })
  let calls = 0
  let state
  const read = async () => {
    calls += 1
    if (calls === 2) throw failure(503)
    return page(0, 2)
  }
  function Harness() { state = useChatPreview('helper', { read }); return null }
  let view
  try {
    await act(async () => { view = mount(h(Harness)) })
    await act(async () => t.mock.timers.tick(15000))
    assert.equal(calls, 2)
    assert.equal(state.isError, false, 'a loaded conversation shows no failure for a missed refresh')
    assert.deepEqual(state.data.messages.map(m => m.id), [0, 1])
    await act(async () => t.mock.timers.tick(15000))
    assert.equal(calls, 3, 'the next refresh still runs')
  } finally { view?.unmount() }
})

test('a conversation that never loaded reports the failure', async t => {
  t.mock.timers.enable({ apis: ['setTimeout'] })
  let state
  const read = async () => { throw failure(500) }
  function Harness() { state = useChatPreview('helper', { read }); return null }
  let view
  try {
    await act(async () => { view = mount(h(Harness)) })
    assert.equal(state.isPending, false)
    assert.equal(state.isError, true)
  } finally { view?.unmount() }
})

test('a deleted chat is final: it reads as unavailable and refresh stops', async t => {
  t.mock.timers.enable({ apis: ['setTimeout'] })
  let calls = 0
  let state
  const read = async () => {
    calls += 1
    if (calls > 1) throw failure(404)
    return page(0, 2, true)
  }
  function Harness() { state = useChatPreview('helper', { read }); return null }
  let view
  try {
    await act(async () => { view = mount(h(Harness)) })
    await act(async () => t.mock.timers.tick(3000))
    assert.equal(state.isUnavailable, true)
    assert.equal(state.isError, false)
    await act(async () => t.mock.timers.tick(60000))
    assert.equal(calls, 2, 'nothing reads a deleted chat again')
  } finally { view?.unmount() }
})

test('a settled helper chat stops refreshing until it is woken', async t => {
  t.mock.timers.enable({ apis: ['setTimeout'] })
  let calls = 0
  let state
  let helperStatus = 'completed'
  const read = async () => {
    calls += 1
    return { ...page(0, 1, helperStatus === 'running'), helper_status: helperStatus }
  }
  function Harness({ wake }) { state = useChatPreview('helper', { read, wake }); return null }
  let view
  try {
    await act(async () => { view = mount(h(Harness, { wake: 0 })) })
    await act(async () => t.mock.timers.tick(60000))
    assert.equal(calls, 1, 'a finished helper is not polled')
    helperStatus = 'running'
    await act(async () => view.rerender(h(Harness, { wake: 1 })))
    assert.equal(calls, 2, 'waking reads at once')
    assert.equal(state.data.detail.helper_status, 'running')
    await act(async () => t.mock.timers.tick(3000))
    assert.equal(calls, 3, 'and a resumed helper is followed at the active cadence')
  } finally { view?.unmount() }
})

test('a failed older page is reported beside the loaded window, and a retry clears it', async t => {
  t.mock.timers.enable({ apis: ['setTimeout'] })
  let state
  let failEarlier = true
  const read = async (_chatId, _limit, before) => {
    if (before == null) return page(80, 100)
    if (failEarlier) throw failure(503)
    return page(60, 80)
  }
  function Harness() { state = useChatPreview('helper', { read }); return null }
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
