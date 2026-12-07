import { test } from 'node:test'
import assert from 'node:assert/strict'
import { ownerEnvelope, chooseOwnerEnvelope, retainNewerOwnerEnvelope } from '../../../lib/ownerProjectionEnvelope.js'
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
