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

// The pushed projection names no card: it only says that one hides the requests.
const pushed = (cached, version, hidden) => retainNewerOwnerEnvelope(cached, { ...cached,
  owner_requests: [], owner_requests_hidden: hidden, owner_requests_version: version })
const read = (version, id) => ({ owner_requests: [], owner_requests_hidden: !!id,
  owner_requests_version: version, pending_question_id: id })

test('an open question\'s id comes with the read at the version that announced it', () => {
  const announced = pushed(read(1, null), 2, true)
  assert.equal(announced.pending_question_id, null)
  const known = retainNewerOwnerEnvelope(announced, read(2, 'card'))
  assert.equal(known.pending_question_id, 'card')
  assert.equal(retainNewerOwnerEnvelope(known, read(1, null)).pending_question_id, 'card', 'an older read does not take it away')
})

test('a projection that hides nothing has no open question', () => {
  const answered = pushed(read(2, 'card'), 3, false)
  assert.equal(answered.pending_question_id, null)
  assert.equal(retainNewerOwnerEnvelope(answered, read(2, 'card')).pending_question_id, null, 'an older read does not bring it back')
})
