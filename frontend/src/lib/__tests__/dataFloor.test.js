import assert from 'node:assert/strict'
import { test } from 'node:test'

import {
  DATA_FLOOR_COPY,
  DATA_FLOOR_REASON,
  readDegradedReason,
  refusesOldData,
} from '../dataFloor.js'

const reply = (status, body) => new Response(
  typeof body === 'string' ? body : JSON.stringify(body),
  { status, headers: { 'content-type': 'application/json' } },
)

test('a refused setup check names the data floor reason', async () => {
  const reason = await readDegradedReason(reply(503, {
    detail: 'This Möbius has data from a version older than its floor.',
    reason: DATA_FLOOR_REASON,
  }))
  assert.equal(reason, DATA_FLOOR_REASON)
  assert.equal(refusesOldData({ setupError: { reason } }), true)
})

test('other failures are not read as old data', async () => {
  assert.equal(await readDegradedReason(reply(503, { reason: 'schema_mismatch' })), 'schema_mismatch')
  assert.equal(await readDegradedReason(reply(503, '<html>Bad gateway</html>')), null)
  assert.equal(await readDegradedReason(reply(500, { reason: DATA_FLOOR_REASON })), null)
  assert.equal(await readDegradedReason(undefined), null)
  assert.equal(refusesOldData({ setupError: { reason: 'schema_mismatch' } }), false)
  assert.equal(refusesOldData({ setupError: { reason: 'database_not_checked' } }), false)
  assert.equal(refusesOldData({ setupError: new Error('setup status fetch failed: 502') }), false)
  assert.equal(refusesOldData(), false)
})

test('a signed-in shell reads the reason from the version route', () => {
  assert.equal(refusesOldData({ version: { degraded_reason: DATA_FLOOR_REASON } }), true)
  assert.equal(refusesOldData({ version: { degraded_reason: null } }), false)
  assert.equal(refusesOldData({ version: { degraded_reason: 'router_import_failure' } }), false)
  assert.equal(refusesOldData({ version: {} }), false)
})

test('the screen says what happened, that nothing changed, and the one way back', () => {
  assert.match(DATA_FLOOR_COPY.message, /older Möbius version/)
  assert.match(DATA_FLOOR_COPY.message, /Nothing was changed\./)
  assert.match(DATA_FLOOR_COPY.message, /go back to the version you used before this update/)
  // The floor's version lives only on the server (backend/app/data_floor.py).
  assert.doesNotMatch(DATA_FLOOR_COPY.message, /v\d+\.\d+\.\d+/)
  assert.doesNotMatch(DATA_FLOOR_COPY.message, /install/i)
})
