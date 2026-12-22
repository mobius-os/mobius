/**
 * The sidebar's Settings dot follows the server's `needs_owner`. Its read is
 * nudged by the server's change event, so it polls only while the dot is lit: that
 * is what lets the dot go out after the owner finishes the update elsewhere.
 */
import test from 'node:test'
import assert from 'node:assert/strict'
import { recheckInterval } from '../../hooks/useUpdateNeedsOwner.js'

test('the read polls once a minute only while the dot is lit', () => {
  assert.equal(recheckInterval({ needs_owner: true }), 60_000)
  assert.equal(recheckInterval({ needs_owner: false }), false)
  assert.equal(recheckInterval(undefined), false)
})
