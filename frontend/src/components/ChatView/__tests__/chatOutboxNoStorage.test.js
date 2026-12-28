// A page that can open neither Web Locks nor IndexedDB (an embedded chat's
// sandboxed frame, such as a shared chat's guest) never kept a local copy of
// a message, so editing or cancelling a queued one goes to the server instead
// of waiting forever for a delivery this page cannot confirm.
// Its own file: the outbox store is opened once per process.
import { test } from 'node:test'
import assert from 'node:assert/strict'

delete globalThis.indexedDB
Object.defineProperty(globalThis, 'navigator', { configurable: true, value: {} })

const { cancelLocalIntent, editLocalIntent, retireIntent } = await import('../chatOutbox.js')

test('without any local store a queued edit or cancel is the server’s', async () => {
  const owner = { chatId: 'shared', principalKey: 'guest-session' }
  assert.deepEqual(await editLocalIntent('q', { ...owner, content: 'fixed' }), { status: 'not_local' })
  assert.deepEqual(await cancelLocalIntent('q', owner), { status: 'not_local' })
  // Nothing local can replay it, so the cancellation may go on to the server.
  assert.equal(await retireIntent('q', { chatId: 'shared', outcome: 'cancelled' }), true)
})

test('only a page that may never store a copy counts as having none', async () => {
  const owner = { chatId: 'shared', principalKey: 'guest-session' }
  const failing = name => { globalThis.indexedDB = { open() { throw new DOMException('no', name) } } }
  failing('SecurityError')
  assert.deepEqual(await cancelLocalIntent('q', owner), { status: 'not_local' })
  // A store that fails for a moment may hold a copy that is sent later.
  failing('UnknownError')
  assert.equal((await cancelLocalIntent('q', owner)).status, 'uncertain')
  delete globalThis.indexedDB
})
