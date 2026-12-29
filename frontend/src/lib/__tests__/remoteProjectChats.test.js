import test from 'node:test'
import assert from 'node:assert/strict'

import { apiFetch, apiUrl, setRemoteChatApiRoot } from '../../api/client.js'
import { buildMediaUrl } from '../../api/mediaToken.js'

// One document, one root: these run in order in their own process.

test('a document sends its API calls to its own Möbius by default', () => {
  assert.equal(apiUrl('/api/chats/c1/stream'), '/api/chats/c1/stream')
  assert.equal(apiUrl('/api'), '/api')
  assert.throws(() => apiUrl('/shell/embed/chat'))
  assert.throws(() => apiUrl('/apiary'))
})

test('only a remote chat root from this Möbius is accepted', () => {
  for (const root of [
    '/api/chats',
    '/api/remote-project-chats/invite-1',
    '/api/remote-project-chats/invite-1/key/extra',
    'https://elsewhere.example/api/remote-project-chats/invite-1/key',
    '//elsewhere.example/api/remote-project-chats/invite-1/key',
    '/api/remote-project-chats/invite-1/key?x=1',
    '/api/chat-invites/invite-1',
    '/api/chat-invites/invite-1/key/extra',
    '/api/chat-shares/chat-1/key',
    null,
  ]) {
    assert.throws(() => setRemoteChatApiRoot(root), String(root))
  }
  assert.equal(apiUrl('/api/chats/c1'), '/api/chats/c1')
})

test('a remote chat sends every call, stream and media link through its root', async (t) => {
  const originalFetch = globalThis.fetch
  const seen = []
  t.after(() => { globalThis.fetch = originalFetch })
  globalThis.fetch = async (url) => {
    seen.push(String(url))
    return new Response(JSON.stringify({ token: 'media-1' }), { status: 200, headers: { 'content-type': 'application/json' } })
  }
  setRemoteChatApiRoot('/api/remote-project-chats/invite-1/1999999999.sig')
  const root = '/api/remote-project-chats/invite-1/1999999999.sig'
  assert.equal(apiUrl('/api/chats/c1/stream'), `${root}/chats/c1/stream`)
  assert.equal(apiUrl('/api/app-chat-embeds/session'), `${root}/app-chat-embeds/session`)

  await apiFetch('/chats/c1')
  assert.equal(seen.at(-1), `${root}/chats/c1`)

  const media = await buildMediaUrl('/api/chats/c1/uploads/a.png', 'c1')
  assert.equal(seen.at(-1), `${root}/chats/c1/media-token`)
  assert.equal(media, `${root}/chats/c1/uploads/a.png?token=media-1`)
})

test('a chat someone shared sends its calls through this Möbius the same way', () => {
  const root = '/api/chat-invites/invite-2/1999999999.sig'
  setRemoteChatApiRoot(root)
  assert.equal(apiUrl('/api/app-chat-embeds/session'), `${root}/app-chat-embeds/session`)
  assert.equal(apiUrl('/api/chats/c2/messages'), `${root}/chats/c2/messages`)
})
