import test from 'node:test'
import assert from 'node:assert/strict'

test('a list read aborted after it decodes does not count as landed', async () => {
  const controller = new AbortController()
  const originalFetch = globalThis.fetch
  globalThis.fetch = async () => ({
    ok: true,
    status: 200,
    headers: new Headers({ 'content-type': 'application/json' }),
    // The replaced reconnect finishes decoding only after its abort.
    json: async () => { controller.abort(); return [{ id: 'a' }] },
    text: async () => { controller.abort(); return '[{"id":"a"}]' },
    clone() { return this },
  })
  try {
    const { chatQueries } = await import('../queries.js')
    const mark = chatQueries.list.reads.listReadMark()
    await assert.rejects(chatQueries.list.fetch({ signal: controller.signal }))
    assert.equal(chatQueries.list.reads.listReadCoveredSince(mark)('a'), false)
    assert.equal(chatQueries.list.reads.listReadInFlight(), false)

    const landedMark = chatQueries.list.reads.listReadMark()
    globalThis.fetch = async () => new Response('[{"id":"a"}]', {
      status: 200, headers: { 'content-type': 'application/json' },
    })
    await chatQueries.list.fetch({ signal: new AbortController().signal })
    assert.equal(chatQueries.list.reads.listReadCoveredSince(landedMark)('a'), true)
  } finally {
    globalThis.fetch = originalFetch
  }
})
