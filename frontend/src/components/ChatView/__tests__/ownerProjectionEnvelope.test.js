import { test } from 'node:test'
import assert from 'node:assert/strict'
import { acceptedOwnerEnvelope, ownerEnvelope, chooseOwnerEnvelope, retainNewerOwnerEnvelope } from '../../../lib/ownerProjectionEnvelope.js'
import { chatDetailCacheValue } from '../../../lib/chatDetailCache.js'

test('stale detail can refresh metadata but never regress owner block on remount', () => {
  const fresh = chatDetailCacheValue({ messages: [], offset: 0, total: 0,
    owner_requests: [{ id: 'new', prompt: 'Shown' }], pending_question_id: null,
    owner_block_run_id: 'rt-new', owner_requests_version: 9 })
  const stale = chatDetailCacheValue({ messages: [], offset: 0, total: 0, running: false,
    owner_requests: [{ id: 'old', prompt: 'Old' }], pending_question_id: 'card',
    owner_block_run_id: 'rt-old', owner_requests_version: 3 })
  const remount = retainNewerOwnerEnvelope(fresh, stale)
  assert.equal(remount.running, false)
  assert.deepEqual(remount.owner_requests, fresh.owner_requests)
  assert.equal(remount.owner_block_run_id, 'rt-new')
  assert.equal(remount.owner_requests_hidden, false)
  assert.equal(remount.owner_requests_version, 9)
  assert.equal(remount.pending_question_id, null)
})

test('detached return to latest retains a newer version and rejects equal conflict', () => {
  const current = { owner_requests: [{ id: 'r' }], owner_requests_hidden: false,
    owner_block_run_id: 'rt-ask', owner_requests_version: 7 }
  const fetched = { owner_requests: [{ id: 'stale' }], owner_requests_hidden: true,
    owner_block_run_id: 'rt-stale', owner_requests_version: 6, messages: [{ id: 'latest' }] }
  const returned = retainNewerOwnerEnvelope(current, fetched)
  assert.deepEqual(returned.messages, fetched.messages)
  assert.equal(returned.owner_block_run_id, 'rt-ask')
  const original = ownerEnvelope(current)
  assert.equal(chooseOwnerEnvelope(original, ownerEnvelope({ ...fetched,
    owner_requests_version: 7 })), original, 'equal version with different content cannot replace it')
})

// A view trusts the versioned envelope: an accepted one that lacks a request
// closes it (its typed text moves to the message box at once), so an older
// envelope arriving after a newer one must never be applied.
test('an older envelope after a newer one is refused; a newer one or a replay is applied', () => {
  const v2 = ownerEnvelope({ owner_requests: [{ id: 'tone' }], owner_requests_version: 2, owner_block_run_id: 'rt' })
  const v3 = ownerEnvelope({ owner_requests: [], owner_requests_version: 3, owner_block_run_id: 'rt' })
  assert.equal(acceptedOwnerEnvelope(null, v2), v2)
  assert.equal(acceptedOwnerEnvelope(v2, v3), v3)
  assert.equal(acceptedOwnerEnvelope(v3, v2), null, 'a late older list cannot reopen or close anything')
  assert.equal(acceptedOwnerEnvelope(v3, { ...v3 }).version, 3, 'a replay of the same data is applied')
  assert.equal(acceptedOwnerEnvelope(v3, { ...v3, requests: [{ id: 'other' }] }), null, 'equal version, different data')
  assert.equal(acceptedOwnerEnvelope(v3, null), null)
})
