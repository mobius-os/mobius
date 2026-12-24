import { test } from 'node:test'
import assert from 'node:assert/strict'

import {
  _resetDisclosureStateForTests,
  disclosureIsOpen,
  persistDisclosureOpen,
} from '../disclosureState.js'
import { stepsLeftOpen } from '../ActivityStretch.jsx'

function memorySessionStorage() {
  const values = new Map()
  return {
    getItem: key => values.get(key) ?? null,
    setItem: (key, value) => values.set(key, String(value)),
  }
}

test('disclosure screen state restores per chat and stable surface key', () => {
  const original = globalThis.sessionStorage
  globalThis.sessionStorage = memorySessionStorage()
  _resetDisclosureStateForTests()
  try {
    persistDisclosureOpen('chat-a', 'message-1:activity:think-1', true)
    assert.equal(disclosureIsOpen('chat-a', 'message-1:activity:think-1'), true)
    assert.equal(disclosureIsOpen('chat-a', 'message-2:activity:think-1'), false)
    assert.equal(disclosureIsOpen('chat-b', 'message-1:activity:think-1'), false)

    // Simulate a ChatView remount by dropping the module's memory cache. The
    // browser-session copy remains the restoration authority.
    _resetDisclosureStateForTests()
    assert.equal(disclosureIsOpen('chat-a', 'message-1:activity:think-1'), true)

    persistDisclosureOpen('chat-a', 'message-1:activity:think-1', false)
    _resetDisclosureStateForTests()
    assert.equal(disclosureIsOpen('chat-a', 'message-1:activity:think-1'), false)
  } finally {
    _resetDisclosureStateForTests()
    globalThis.sessionStorage = original
  }
})

test('disclosure state preserves large power-user working sets', () => {
  const original = globalThis.sessionStorage
  globalThis.sessionStorage = memorySessionStorage()
  _resetDisclosureStateForTests()
  try {
    const disclosureCount = 250
    for (let index = 0; index < disclosureCount; index += 1) {
      persistDisclosureOpen('chat-large', `thought-${index}`, true)
    }

    _resetDisclosureStateForTests()
    for (let index = 0; index < disclosureCount; index += 1) {
      assert.equal(disclosureIsOpen('chat-large', `thought-${index}`), true)
    }
  } finally {
    _resetDisclosureStateForTests()
    globalThis.sessionStorage = original
  }
})

test('a saved run of one step is not a step row the reader left open', () => {
  _resetDisclosureStateForTests()
  try {
    const step = { type: 'tool', tool: 'Bash', tool_use_id: 't1', status: 'done' }
    persistDisclosureOpen('chat-a', 'message-1:step:t1', true)
    const run = { type: 'activity', activity_id: 'saved', entries: [{ item: step, idx: 0 }] }
    assert.equal(stepsLeftOpen([{ item: step, idx: 0 }], 'chat-a', 'message-1').size, 1)
    assert.equal(stepsLeftOpen([{ item: run, idx: 0 }], 'chat-a', 'message-1').size, 0)
  } finally {
    _resetDisclosureStateForTests()
  }
})
