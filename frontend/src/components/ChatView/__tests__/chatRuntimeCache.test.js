import { test } from 'node:test'
import assert from 'node:assert/strict'

import {
  normalizeBackgroundHelpers,
  updateChatRuntimeCache,
} from '../chatRuntimeCache.js'

function cacheHarness(initial) {
  let value = initial
  let updates = 0
  return {
    queryClient: {
      getQueryData() {
        return value
      },
      setQueryData(_key, updater) {
        updates += 1
        value = updater(value)
      },
    },
    value: () => value,
    updates: () => updates,
  }
}

test('unchanged runtime polls do not publish a persisted-cache update', () => {
  const transcript = [{ role: 'assistant', content: 'large durable history' }]
  const cache = cacheHarness({
    messages: transcript,
    running: true,
    activeGoalObjective: 'Fix first-scroll jitter',
    goal: {
      id: 'goal-1', objective: 'Fix first-scroll jitter', status: 'active',
    },
    pending_messages: [{ id: 'queued-1', content: 'next' }],
    pending_question_id: null,
  })

  updateChatRuntimeCache(
    cache.queryClient,
    ['chat-messages', 'chat-1'],
    {
      running: true,
      activeGoalObjective: 'Fix first-scroll jitter',
      goal: {
        id: 'goal-1', objective: 'Fix first-scroll jitter', status: 'active',
      },
      // A network response creates new objects even when their JSON-domain
      // value is unchanged. That must still count as an unchanged poll.
      pending_messages: [{ id: 'queued-1', content: 'next' }],
      pending_question_id: null,
    },
  )

  assert.equal(cache.updates(), 0, 'setQueryData itself must be skipped')
  assert.equal(cache.value().messages, transcript)
})

test('unchanged durable waits do not republish the persisted chat cache', () => {
  const waits = [{ id: 'wait-1', description: 'CI finishes', status: 'armed' }]
  const cache = cacheHarness({ messages: [], waits })

  updateChatRuntimeCache(
    cache.queryClient,
    ['chat-messages', 'chat-1'],
    { waits: [{ id: 'wait-1', description: 'CI finishes', status: 'armed' }] },
  )

  assert.equal(cache.updates(), 0)
  assert.equal(cache.value().waits, waits)
})

test('unchanged background helpers do not republish the persisted chat cache', () => {
  const helpers = {
    count: 1,
    items: [{ id: 'helper-1', task_key: 'audit', status: 'running' }],
  }
  const cache = cacheHarness({ messages: [], background_helpers: helpers })

  updateChatRuntimeCache(
    cache.queryClient,
    ['chat-messages', 'chat-1'],
    { background_helpers: structuredClone(helpers) },
  )

  assert.equal(cache.updates(), 0)
  assert.equal(cache.value().background_helpers, helpers)
})

test('background helper summaries normalize missing and truncated detail', () => {
  assert.deepEqual(normalizeBackgroundHelpers(null), { count: 0, items: [] })
  assert.deepEqual(normalizeBackgroundHelpers({
    count: 1,
    items: [{ id: 'one' }, { id: 'two' }],
  }), {
    count: 2,
    items: [{ id: 'one' }, { id: 'two' }],
  })
})

test('unchanged settled chat metadata does not republish the persisted cache', () => {
  const chatInfo = {
    provider: 'claude',
    session_id: 'claude-session-1',
    effective: { model: 'claude-opus-4-8' },
  }
  const cache = cacheHarness({ messages: [], chatInfo })

  updateChatRuntimeCache(
    cache.queryClient,
    ['chat-messages', 'chat-1'],
    { chatInfo: structuredClone(chatInfo) },
  )

  assert.equal(cache.updates(), 0)
  assert.equal(cache.value().chatInfo, chatInfo)
})

test('a runtime transition patches only runtime fields', () => {
  const transcript = [{ role: 'assistant', content: 'history' }]
  const cache = cacheHarness({
    messages: transcript,
    offset: 12,
    running: true,
    pending_messages: [{ id: 'queued-1' }],
    pending_question_id: null,
  })

  updateChatRuntimeCache(
    cache.queryClient,
    ['chat-messages', 'chat-1'],
    {
      running: false,
      pending_messages: [],
      pending_question_id: 'question-1',
    },
  )

  assert.equal(cache.updates(), 1)
  assert.equal(cache.value().messages, transcript)
  assert.equal(cache.value().offset, 12)
  assert.equal(cache.value().running, false)
  assert.deepEqual(cache.value().pending_messages, [])
  assert.equal(cache.value().pending_question_id, 'question-1')
})

test('a missing chat cache accepts the first runtime snapshot', () => {
  const cache = cacheHarness(undefined)

  updateChatRuntimeCache(
    cache.queryClient,
    ['chat-messages', 'chat-1'],
    { running: true },
  )
  assert.equal(cache.updates(), 1)
  assert.deepEqual(cache.value(), { running: true })
})


test('runtime normalization retains the bounded Goal union even without background wake ownership', () => {
  const value = { count: 0, items: [], with_goal: {
    goal_id: 'goal', count: 1, items: [{ id: 'foreground-helper', status: 'running' }],
  } }
  assert.deepEqual(normalizeBackgroundHelpers(value), value)
})

test('owner projection cache never accepts older or conflicting equal-version envelopes', () => {
  const state = { owner_requests: [{ id: 'new' }], owner_requests_hidden: false,
    owner_block_run_id: 'rt-new', owner_requests_version: 9, running: true }
  const client = { value: state, getQueryData() { return this.value }, setQueryData(_key, update) { this.value = update(this.value) } }
  updateChatRuntimeCache(client, ['chat'], { owner_requests: [{ id: 'old' }], owner_requests_hidden: true,
    owner_block_run_id: 'rt-old', owner_requests_version: 3, running: false })
  assert.deepEqual(client.value.owner_requests, state.owner_requests)
  assert.equal(client.value.owner_block_run_id, 'rt-new')
  assert.equal(client.value.running, false, 'unrelated newer metadata may still update')
  updateChatRuntimeCache(client, ['chat'], { owner_requests: [{ id: 'conflict' }], owner_requests_hidden: true,
    owner_block_run_id: 'rt-conflict', owner_requests_version: 9 })
  assert.deepEqual(client.value.owner_requests, state.owner_requests)
  updateChatRuntimeCache(client, ['chat'], { owner_requests: [{ id: 'newer' }], owner_requests_hidden: false,
    owner_block_run_id: 'rt-later', owner_requests_version: 10 })
  assert.deepEqual(client.value.owner_requests, [{ id: 'newer' }])
})
