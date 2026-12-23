import test from 'node:test'
import assert from 'node:assert/strict'

import { api } from '../../api/client.js'

// Restart now claims the reply the block is pinned at, as answers do, and
// only while it is pinned: unpinned, the server's block site decides.
test('Restart now sends the pinned site only when the block is pinned', async (t) => {
  const originalFetch = globalThis.fetch
  t.after(() => { globalThis.fetch = originalFetch })
  const sent = []
  globalThis.fetch = async (url, options) => {
    sent.push({ url: String(url), body: JSON.parse(options.body) })
    return new Response(JSON.stringify({ status: 'restart_requested' }), {
      status: 202, headers: { 'Content-Type': 'application/json' },
    })
  }

  await api.chats.ownerRestart('chat-1', 'req-1', 3, { answerSiteRunId: 'run-pinned' })
  await api.chats.ownerRestart('chat-1', 'req-1', 3, { answerSiteRunId: undefined })
  await api.chats.ownerRestart('chat-1', 'req-1', 3)

  assert.match(sent[0].url, /\/chats\/chat-1\/input-requests\/req-1\/restart$/)
  assert.deepEqual(sent.map(item => item.body), [
    { revision: 3, answer_site_run_id: 'run-pinned' },
    { revision: 3 },
    { revision: 3 },
  ])
})
