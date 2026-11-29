import test, { after } from 'node:test'
import assert from 'node:assert/strict'
import { createSsrRenderServer } from '../../../lib/__tests__/ssrRenderServer.mjs'

const vite = await createSsrRenderServer()
const { mergePreviewWindow, readPreviewHead } = await vite.ssrLoadModule('/src/components/ChatView/useChatPreview.js')
after(() => vite.close())

const page = (offset, count, total, running = false) => ({
  offset, total, running, messages: Array.from({ length: count }, (_, index) => ({ id: offset + index })),
})
const ids = snapshot => snapshot.messages.map(message => message.id)

test('loaded older history remains pinned when an active head advances', async () => {
  const previous = mergePreviewWindow(mergePreviewWindow(null, page(30, 20, 50), { head: true }), page(10, 20, 50))
  const requests = []
  const next = await readPreviewHead('helper', previous, undefined, async (_id, limit, before) => {
    requests.push([limit, before])
    return page(35, 20, 55, true)
  })
  assert.deepEqual(requests, [[20, null]])
  assert.deepEqual(ids(next), Array.from({ length: 45 }, (_, index) => index + 10))
  assert.equal(next.start, 10)
  assert.equal(next.detail.running, true)
})

test('idle head refresh detects resumed activity and bridges more than one head page without gaps', async () => {
  const previous = mergePreviewWindow(null, page(80, 20, 100), { head: true })
  const requests = []
  const next = await readPreviewHead('helper', previous, undefined, async (_id, limit, before) => {
    requests.push([limit, before])
    return before == null ? page(125, 20, 145, true) : page(80, 45, 145, true)
  })
  assert.deepEqual(requests, [[20, null], [100, 125]])
  assert.deepEqual(ids(next), Array.from({ length: 65 }, (_, index) => index + 80))
  assert.equal(next.detail.running, true)
})

test('an in-flight older page can be merged after a head refresh without duplicates', () => {
  const old = mergePreviewWindow(null, page(80, 20, 100), { head: true })
  const refreshed = mergePreviewWindow(old, page(85, 20, 105, true), { head: true })
  const withEarlier = mergePreviewWindow(refreshed, page(40, 40, 105))
  assert.deepEqual(ids(withEarlier), Array.from({ length: 65 }, (_, index) => index + 40))
  assert.equal(withEarlier.start, 40)
})

test('a failed bridge never publishes a head that would leave a gap', async () => {
  const old = mergePreviewWindow(null, page(0, 20, 20), { head: true })
  await assert.rejects(readPreviewHead('helper', old, undefined, async (_id, _limit, before) => {
    if (before == null) return page(30, 20, 50)
    throw new Error('network failed')
  }), /network failed/)
  assert.deepEqual(ids(old), Array.from({ length: 20 }, (_, index) => index))
})

test('a refresh keeps the objects of unchanged messages and replaces changed ones', async () => {
  const previous = mergePreviewWindow(null, page(0, 3, 3, true), { head: true })
  const next = await readPreviewHead('helper', previous, undefined, async () => ({
    offset: 0, total: 4, running: true,
    messages: [{ id: 0 }, { id: 1, edited: true }, { id: 2 }, { id: 3 }],
  }))
  assert.equal(next.messages[0], previous.messages[0])
  assert.equal(next.messages[2], previous.messages[2])
  assert.notEqual(next.messages[1], previous.messages[1])
  assert.equal(next.messages[1].edited, true)
  assert.deepEqual(ids(next), [0, 1, 2, 3])
})
