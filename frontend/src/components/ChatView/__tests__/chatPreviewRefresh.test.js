import test, { after, afterEach } from 'node:test'
import assert from 'node:assert/strict'
import { createSsrRenderServer } from '../../../lib/__tests__/ssrRenderServer.mjs'

const API_STUB = '\0chat-preview-refresh-http'
const vite = await createSsrRenderServer({ plugins: [{
  name: 'chat-preview-refresh-http', enforce: 'pre',
  resolveId: (source, importer) => /\/useChatPreview\.js$/.test(importer || '')
    && source.endsWith('/api/client.js') ? API_STUB : null,
  load: id => id === API_STUB ? 'export const apiFetch = (...args) => globalThis.__chatRead(...args)' : null,
}] })
const { foldPreviewHead, mergePreviewWindow, readPreviewHead } = await vite.ssrLoadModule('/src/components/ChatView/useChatPreview.js')
after(() => vite.close())
afterEach(() => { delete globalThis.__chatRead })

const page = (offset, count, total, running = false) => ({
  offset, total, running, messages: Array.from({ length: count }, (_, index) => ({ id: offset + index })),
})
const ids = snapshot => snapshot.messages.map(message => message.id)
// The chat detail endpoint: `respond(limit, before)` returns a page, or null
// for a failed read. Returns the `[limit, before]` of each read.
function serve(respond) {
  const requests = []
  globalThis.__chatRead = async url => {
    const params = new URL(url, 'https://mobius.test').searchParams
    const read = [Number(params.get('limit')), params.has('before') ? Number(params.get('before')) : null]
    requests.push(read)
    const body = respond(...read)
    return body ? { ok: true, status: 200, json: async () => body } : { ok: false, status: 503 }
  }
  return requests
}
const refreshed = async current => foldPreviewHead(current, await readPreviewHead('helper', current))

test('loaded older history remains pinned when an active head advances', async () => {
  const previous = mergePreviewWindow(mergePreviewWindow(null, page(30, 20, 50), { head: true }), page(10, 20, 50))
  const requests = serve(() => page(35, 20, 55, true))
  const next = await refreshed(previous)
  assert.deepEqual(requests, [[20, null]])
  assert.deepEqual(ids(next), Array.from({ length: 45 }, (_, index) => index + 10))
  assert.equal(next.start, 10)
  assert.equal(next.detail.running, true)
})

test('a head refresh bridges more than one head page without gaps', async () => {
  const previous = mergePreviewWindow(null, page(80, 20, 100), { head: true })
  const requests = serve((_limit, before) => before == null ? page(125, 20, 145, true) : page(80, 45, 145, true))
  const next = await refreshed(previous)
  assert.deepEqual(requests, [[20, null], [100, 125]])
  assert.deepEqual(ids(next), Array.from({ length: 65 }, (_, index) => index + 80))
  assert.equal(next.detail.running, true)
})

test('a head read folds into a window that gained an older page while it was read', async () => {
  const old = mergePreviewWindow(null, page(80, 20, 100), { head: true })
  serve(() => page(85, 20, 105, true))
  const pages = await readPreviewHead('helper', old)
  const withEarlier = mergePreviewWindow(old, page(40, 40, 100))
  const next = foldPreviewHead(withEarlier, pages)
  assert.deepEqual(ids(next), Array.from({ length: 65 }, (_, index) => index + 40))
  assert.equal(next.start, 40)
  assert.equal(next.total, 105)
})

test('a failed bridge never publishes a head that would leave a gap', async () => {
  const old = mergePreviewWindow(null, page(0, 20, 20), { head: true })
  serve((_limit, before) => before == null ? page(30, 20, 50) : null)
  await assert.rejects(readPreviewHead('helper', old), /Could not load this conversation/)
  assert.deepEqual(ids(old), Array.from({ length: 20 }, (_, index) => index))
})

test('a refresh keeps the objects of unchanged messages and replaces changed ones', async () => {
  const previous = mergePreviewWindow(null, page(0, 3, 3, true), { head: true })
  serve(() => ({ offset: 0, total: 4, running: true,
    messages: [{ id: 0 }, { id: 1, edited: true }, { id: 2 }, { id: 3 }] }))
  const next = await refreshed(previous)
  assert.equal(next.messages[0], previous.messages[0])
  assert.equal(next.messages[2], previous.messages[2])
  assert.notEqual(next.messages[1], previous.messages[1])
  assert.equal(next.messages[1].edited, true)
  assert.deepEqual(ids(next), [0, 1, 2, 3])
})
