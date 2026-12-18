import { test } from 'node:test'
import assert from 'node:assert/strict'
import {
  apiFetch,
  beginEphemeralAuth,
  clearEphemeralAuthSession,
  getAuthHeaders,
  getToken,
  setEphemeralAuthSession,
} from '../../api/client.js'
import * as setupSession from '../setupSession.js'

test('embedded chat exposes only its memory-only scoped session', () => {
  let storageReads = 0
  globalThis.localStorage = {
    getItem() { storageReads += 1; return 'owner-token-must-stay-hidden' },
  }
  beginEphemeralAuth()
  assert.equal(getToken(), null)
  assert.equal(storageReads, 0)

  setEphemeralAuthSession('chat-embed-session', 'embed-instance')
  assert.equal(getToken(), 'chat-embed-session')
  assert.deepEqual(getAuthHeaders(), {
    Authorization: 'Bearer chat-embed-session',
    'X-Mobius-Embed-Instance': 'embed-instance',
  })
  assert.equal(storageReads, 0)

  clearEphemeralAuthSession()
  assert.equal(getToken(), null)
  assert.equal(storageReads, 0)
})

test('a refusal of a pass this document has since replaced neither ends nor replays the current session', async () => {
  const expired = []
  globalThis.window = { dispatchEvent: event => expired.push(event.type) }
  globalThis.localStorage = { getItem: () => null, setItem() {}, removeItem() {} }
  beginEphemeralAuth()
  setEphemeralAuthSession('pass-1', null)
  const sent = []
  let answer
  globalThis.fetch = (url, options) => {
    sent.push(options.headers.Authorization)
    return new Promise(resolve => { answer = resolve })
  }
  const stale = apiFetch('/projects/p1/files', { method: 'POST', body: '{}' })
  // The page renewed its pass while that request was in flight.
  setEphemeralAuthSession('pass-2', null)
  answer(new Response('', { status: 401 }))
  assert.equal((await stale).status, 401)
  assert.equal(getToken(), 'pass-2')
  assert.deepEqual(expired, [])
  assert.deepEqual(sent, ['Bearer pass-1'])

  // A refusal of the pass in use still ends the session.
  const current = apiFetch('/projects/p1/files')
  answer(new Response('', { status: 401 }))
  await assert.rejects(current, /EMBED_AUTH_EXPIRED/)
  assert.equal(getToken(), null)
  assert.ok(expired.includes('mobius:ephemeral-auth-expired'))
})

test('a refusal of the scoped session in use ends it even in a tab that once ran owner setup', async () => {
  const expired = []
  globalThis.window = { dispatchEvent: event => expired.push(event.type) }
  globalThis.localStorage = { getItem: () => null, setItem() {}, removeItem() {} }
  setupSession.setInProgress(true)
  try {
    beginEphemeralAuth()
    setEphemeralAuthSession('pass-1', null)
    const sent = []
    globalThis.fetch = async (url, options) => {
      sent.push(options.headers.Authorization)
      return new Response('', { status: 401 })
    }
    await assert.rejects(apiFetch('/projects/p1/member-access/leave', { method: 'POST' }), /EMBED_AUTH_EXPIRED/)
    assert.equal(getToken(), null)
    assert.ok(expired.includes('mobius:ephemeral-auth-expired'))
    assert.deepEqual(sent, ['Bearer pass-1'])
  } finally {
    setupSession.setInProgress(false)
  }
})
