/* Preserve the boundary between inert terrain data and ordinary Markdown. */

import test from 'node:test'
import assert from 'node:assert/strict'
import { terrainFromToken } from '../markdown/terrainBlock.js'

const block = (text, lang = 'mobius-terrain') => ({ type: 'code', lang, text })

test('only an explicit terrain fence supplies scene data', () => {
  assert.deepEqual(terrainFromToken(block('{"relief":0.95}')), { relief: .95 })
  assert.equal(terrainFromToken(block('{"relief":0.95}', 'json')), null)
  assert.equal(terrainFromToken({ ...block('{"relief":0.95}'), type: 'paragraph' }), null)
})

test('incomplete and unsupported scenes fall back to code', () => {
  for (const value of ['{"relief":', 'null', '{}', '{"relief":"0.95"}', '{"relief":20}', '{"relief":1e999}']) {
    assert.equal(terrainFromToken(block(value)), null)
  }
})
