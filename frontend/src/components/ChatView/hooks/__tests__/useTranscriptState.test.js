import { test } from 'node:test'
import assert from 'node:assert/strict'
import { renderHook } from './react-hook-shim.mjs'
import useTranscriptState from '../useTranscriptState.js'
import { chatDetailCacheValue, mergeRecentMessagesIntoLoadedWindow } from '../../../../lib/chatDetailCache.js'

function queryClientWith(initial) {
  let value = initial
  let writes = 0
  return {
    get value() { return value },
    get writes() { return writes },
    setQueryData(_key, updater) {
      writes += 1
      value = updater(value)
    },
  }
}

test('consecutive transcript commits compose through the synchronous owner ref', () => {
  const queryClient = queryClientWith({
    messages: [],
    offset: 0,
    updated_at: 'proof',
    restorationWindowComplete: true,
  })
  const { result } = renderHook(useTranscriptState, {
    cacheKey: ['chat-messages', 7],
    cached: queryClient.value,
    queryClient,
  })

  result.current.commitMessages(prev => [...prev, { ts: 1 }])
  result.current.commitMessages(prev => [...prev, { ts: 2 }])

  assert.deepEqual(result.current.messages, [{ ts: 1 }, { ts: 2 }])
  assert.deepEqual(result.current.messagesRef.current, [{ ts: 1 }, { ts: 2 }])
  assert.equal(queryClient.writes, 2)
  assert.equal(queryClient.value.updated_at, null)
  assert.equal(queryClient.value.restorationWindowComplete, true,
    'local and streamed commits preserve canonical first-paint provenance')
})

test('latest-page refresh retires unloaded-newer navigation after replacing a bounded question window', () => {
  const historical = chatDetailCacheValue({
    offset: 9, total: 500,
    messages: [{ id: 'before' }, { id: 'question', blocks: [
      { type: 'question', question_id: 'historical' },
    ] }],
  })
  const queryClient = queryClientWith(historical)
  const { result } = renderHook(useTranscriptState, {
    cacheKey: ['chat-messages', 7], cached: historical, queryClient,
  })
  assert.equal(result.current.hasUnloadedNewer, true)

  const recent = Array.from({ length: 20 }, (_, index) => ({ id: `recent-${index}` }))
  const refreshed = mergeRecentMessagesIntoLoadedWindow({
    loadedMessages: result.current.messagesRef.current,
    loadedOffset: result.current.offsetRef.current,
    recentMessages: recent,
    recentOffset: 480,
  })
  assert.equal(refreshed.verified, false, 'the latest page replaces non-overlapping history')
  result.current.commitMessages(refreshed.messages, refreshed.offset, { total: 500 })

  assert.equal(result.current.offset, 480)
  assert.equal(result.current.messages[0].id, 'recent-0')
  assert.equal(result.current.hasUnloadedNewer, false,
    'Jump to latest must not remain visible after the mounted window reaches the tail')
})

test('an authoritative view activation does not republish the query cache', () => {
  const queryClient = queryClientWith({ messages: [{ ts: 1 }], offset: 0 })
  const { result } = renderHook(useTranscriptState, {
    cacheKey: ['chat-messages', 7],
    cached: queryClient.value,
    queryClient,
  })

  result.current.applyMessagesToView([{ ts: 1 }, { ts: 2 }], 12)

  assert.deepEqual(result.current.messages, [{ ts: 1 }, { ts: 2 }])
  assert.equal(result.current.offset, 12)
  assert.equal(queryClient.writes, 0)
})

test('an empty successful history page advances offset without replacing visible rows', () => {
  const rows = [{ role: 'user', id: 'visible' }]
  const queryClient = queryClientWith({ messages: rows, offset: 20 })
  const { result } = renderHook(useTranscriptState, {
    cacheKey: ['chat-messages', 7], cached: queryClient.value, queryClient,
  })

  result.current.commitMessages(prev => prev, 0)

  assert.equal(result.current.messages, rows)
  assert.equal(result.current.messagesRef.current, rows)
  assert.equal(result.current.offset, 0)
  assert.equal(result.current.offsetRef.current, 0)
  assert.equal(queryClient.value.offset, 0)
})

test('structurally identical commits still publish but avoid replacing view state', () => {
  const first = [{ role: 'user', content: 'same', ts: 1 }]
  const queryClient = queryClientWith({ messages: first, offset: 0 })
  const { result } = renderHook(useTranscriptState, {
    cacheKey: ['chat-messages', 7],
    cached: queryClient.value,
    queryClient,
  })

  result.current.commitMessages([{ ...first[0] }])

  assert.equal(result.current.messages, first)
  assert.equal(queryClient.writes, 1)
  assert.deepEqual(queryClient.value.messages, first)
})

test('an accepted snapshot remains the synchronous owner across rerenders', () => {
  const first = [{ role: 'user', content: 'same', ts: 1 }]
  const queryClient = queryClientWith({ messages: first, offset: 0 })
  const hookArgs = {
    cacheKey: ['chat-messages', 7],
    cached: queryClient.value,
    queryClient,
  }
  const { result, rerender } = renderHook(useTranscriptState, hookArgs)

  result.current.applyMessagesToView([{ ...first[0] }], 0)
  assert.equal(result.current.messages, first, 'an equal snapshot replaces nothing')
  assert.equal(result.current.messagesRef.current, first)

  // Model an unrelated urgent render landing before an interruptible
  // transcript transition. Rendered state is still the old array; the
  // synchronous owner must not be rolled back to it.
  const newer = [...first, { role: 'assistant', content: 'reply', ts: 2 }]
  result.current.messagesRef.current = newer
  rerender(hookArgs)
  assert.equal(result.current.messages, first)
  assert.equal(result.current.messagesRef.current, newer)
})

test('a refresh that finishes one reply keeps the others as the same objects', () => {
  const rows = [
    { id: 'q1', role: 'user', content: 'one' },
    { id: 'a1', role: 'assistant', content: 'done' },
    { id: 'a2', role: 'assistant', content: 'half' },
  ]
  const queryClient = queryClientWith({ messages: rows, offset: 0 })
  const { result } = renderHook(useTranscriptState, {
    cacheKey: ['chat-messages', 7], cached: queryClient.value, queryClient,
  })

  // The first refresh changes nothing; the next one must still compare against
  // the mounted objects, not the first refresh's copies.
  result.current.commitMessages(structuredClone(rows))
  result.current.commitMessages([...structuredClone(rows.slice(0, 2)), { ...rows[2], content: 'whole' }])

  assert.equal(result.current.messages[0], rows[0])
  assert.equal(result.current.messages[1], rows[1])
  assert.equal(result.current.messages[2].content, 'whole')
  assert.equal(queryClient.value.messages, result.current.messages, 'the cache and the view share them')
})

test('a detached window attaches synchronously when a newer page reaches the total', () => {
  const anchored = chatDetailCacheValue({
    offset: 100, total: 130,
    messages: Array.from({ length: 21 }, (_, index) => ({ id: `row-${100 + index}` })),
  })
  const queryClient = queryClientWith(anchored)
  const { result } = renderHook(useTranscriptState, {
    cacheKey: ['chat-messages', 7], cached: anchored, queryClient,
  })
  assert.equal(result.current.hasUnloadedNewer, true)
  assert.equal(result.current.hasUnloadedNewerRef.current, true,
    'callbacks see the detached state before any render')

  const newer = Array.from({ length: 9 }, (_, index) => ({ id: `row-${121 + index}` }))
  result.current.commitMessages(prev => [...prev, ...newer.slice(0, 5)])
  assert.equal(result.current.hasUnloadedNewerRef.current, true,
    'an intermediate batch without `total` keeps tail work deferred')
  result.current.commitMessages(prev => [...prev, ...newer.slice(5)], undefined, { total: 130 })

  assert.equal(result.current.hasUnloadedNewerRef.current, false)
  assert.equal(result.current.hasUnloadedNewer, false)
  assert.equal(result.current.offsetRef.current, 100,
    'appending newer rows never moves the window offset')
  assert.equal(result.current.messagesRef.current.at(-1).id, 'row-129')
})
