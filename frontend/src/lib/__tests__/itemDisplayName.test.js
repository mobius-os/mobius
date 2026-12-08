import assert from 'node:assert/strict'
import { test } from 'node:test'

import { itemDisplayName } from '../itemDisplayName.js'

test('a named chat or app shows its own name unchanged', () => {
  assert.equal(itemDisplayName('chat', 'Trip plan'), 'Trip plan')
  assert.equal(itemDisplayName('app', ' Notes '), ' Notes ')
})

test('a blank chat or app name gets one readable fallback', () => {
  for (const blank of [undefined, null, '', '   ']) {
    assert.equal(itemDisplayName('chat', blank), 'Untitled chat')
    assert.equal(itemDisplayName('app', blank), 'Unnamed app')
  }
})
