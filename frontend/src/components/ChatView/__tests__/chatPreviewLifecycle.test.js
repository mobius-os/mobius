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
  function Harness() { state = useChatPreview('helper', read); return null }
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
  function Harness() { state = useChatPreview('helper', read); return null }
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
  function Harness() { state = useChatPreview('helper', read); return null }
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
  function Harness() { state = useChatPreview('helper', read); return null }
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
