/* The memory Waiting card names what uses memory and offers a Stop for each chat. */
import { after, test } from 'node:test'
import assert from 'node:assert/strict'
import { createElement } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { createSsrRenderServer } from '../../../lib/__tests__/ssrRenderServer.mjs'

const vite = await createSsrRenderServer()
const { MemoryConsumerList, consumerLine, memorySizeLabel } = await vite.ssrLoadModule('/src/components/ChatView/MemoryConsumers.jsx')
const { default: MsgContent } = await vite.ssrLoadModule('/src/components/ChatView/MsgContent.jsx')
after(() => vite.close())

const GB = 1024 ** 3
const report = {
  memory: { used_bytes: 9.6 * GB, limit_bytes: 10 * GB, ratio: 0.96, state: 'critical' },
  chats: [
    { chat_id: 'a', title: 'Fixing PR descriptions', is_helper: true, parent_chat_id: 'p', stoppable: true, bytes: 5.2 * GB, process_count: 9, top: { label: 'Test run', bytes: 5 * GB, process_count: 9 } },
    { chat_id: 'b', title: 'Inbox', is_helper: false, parent_chat_id: null, stoppable: true, bytes: 1.1 * GB, process_count: 3, top: { label: 'Browser', bytes: GB, process_count: 3 } },
    { chat_id: 'c', title: 'Notes', is_helper: false, parent_chat_id: null, stoppable: true, bytes: 300 * 1024 ** 2, process_count: 1, top: { label: 'Command', bytes: 300 * 1024 ** 2, process_count: 1 } },
    { chat_id: 'd', title: 'Fourth', is_helper: false, parent_chat_id: null, stoppable: true, bytes: 100 * 1024 ** 2, process_count: 1, top: { label: 'Command', bytes: 1, process_count: 1 } },
  ],
  services: { title: 'Möbius and services', stoppable: false, bytes: 2 * GB, process_count: 12, top: null },
}

test('a consumer reads as plain words with its size', () => {
  assert.equal(consumerLine(report.chats[0]), 'Test run in “Fixing PR descriptions” (helper)')
  assert.equal(consumerLine({ top: { label: 'Build' }, title: null }), 'Build in a chat that is no longer listed')
  assert.equal(memorySizeLabel(5.2 * GB), '5.2 GB')
  assert.equal(memorySizeLabel(300 * 1024 ** 2), '300 MB')
})

test('the card lists the top three chats, each with a Stop, and never Möbius itself', () => {
  const html = renderToStaticMarkup(createElement(MemoryConsumerList, { report, limit: 3, onStop() {} }))
  assert.match(html, /Test run in “Fixing PR descriptions” \(helper\)/)
  assert.match(html, /· 5\.2 GB/)
  assert.match(html, /Inbox/)
  assert.match(html, /Notes/)
  assert.doesNotMatch(html, /Fourth/)
  assert.equal(html.match(/>Stop<\/button>/g)?.length, 3)
  assert.doesNotMatch(html, /Möbius and services/)
})

test('nothing renders on the card when no chat is using memory', () => {
  const html = renderToStaticMarkup(createElement(MemoryConsumerList, {
    report: { ...report, chats: [] }, onStop() {},
  }))
  assert.equal(html, '')
})

const pauseMessage = kind => ({
  role: 'assistant',
  content: '',
  blocks: [{
    type: 'error',
    resumable: true,
    message: 'RAM is 97% full (pauses at 90%), so this message is waiting. It continues by itself when RAM frees up; stop something below to go sooner.',
    pause: { kind, check_at: '2026-11-29T17:00:00+00:00' },
  }],
})

const renderCard = (kind, props = {}) => renderToStaticMarkup(createElement(MsgContent, {
  msg: pauseMessage(kind),
  isLastMsg: true,
  onResume() {},
  canContinueAnyway: true,
  handoff: { kind: 'automatic', reason: kind },
  ...props,
}))

test('the owner sees the consumer list on the memory Waiting card only', () => {
  const memory = renderCard('memory')
  assert.match(memory, />Waiting</)
  assert.match(memory, /class="memory-consumers"/)
  assert.doesNotMatch(renderCard('storage'), /memory-consumers/)
  // An embed or a shared-browser guest has no owner controls.
  assert.doesNotMatch(renderCard('memory', { canContinueAnyway: false }), /memory-consumers/)
  // An older card in the transcript is history, not the live wait.
  assert.doesNotMatch(renderCard('memory', { isLastMsg: false }), /memory-consumers/)
})

test('the memory client hands the component the parsed report, not the raw response', async (t) => {
  const { api } = await import('../../../api/client.js')
  const report = { memory: { used_bytes: 1, limit_bytes: 2 }, chats: [], services: null }
  const originalFetch = globalThis.fetch
  t.after(() => { globalThis.fetch = originalFetch })
  globalThis.fetch = async () => new Response(JSON.stringify(report), {
    status: 200, headers: { 'Content-Type': 'application/json' },
  })
  assert.deepEqual(await api.memory.consumers(), report)
})
