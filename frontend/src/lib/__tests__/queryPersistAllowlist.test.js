/**
 * Unit tests for queryClient.js `shouldPersistQueryKey` — the persist
 * allowlist that decides which TanStack Query cache entries are
 * mirrored to IndexedDB.
 *
 *   cd frontend && npm run test:lib
 *
 * The Settings view's offline-first behavior hinges on this: the
 * provider config + CLI versions (['settings']) and the canonical status
 * query must persist so the panel paints from disk on open instead of
 * flashing an empty providers list. The short-lived setup-status query
 * (['auth','setup','status']) must NOT persist — it shares the 'auth'
 * head with the provider-status keys, so the match has to be by full
 * key, not by head segment.
 */
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { dehydrate, QueryClient, QueryObserver } from '@tanstack/react-query'
import { persistQueryClientRestore, persistQueryClientSave } from '@tanstack/react-query-persist-client'
import { indexedDB } from 'fake-indexeddb'
import { del, get } from 'idb-keyval'
import { accountSummary, avatarKey } from '../../hooks/mobiusAccountQueries.js'
import { applyModelPrefsQueryDefaults, modelQueries } from '../../hooks/queries.js'
import {
  awaitCacheFlushBeforeReload,
  compactPersistedChatDetails,
  flushPersistedQueryCache,
  keepNamedImages,
  PERSISTED_CHAT_DETAIL_LIMIT,
  waitForQuietIdle,
  persistOptions,
  restorePersistedClient,
  shouldPersistQueryKey,
} from '../../queryClient.js'

test('last-known shell state remains restorable after a long offline stretch', async () => {
  const source = new QueryClient()
  source.setQueryData(['chats'], [{ id: 'chat-1', title: 'Kept offline' }])
  const persisted = {
    buster: 'v1',
    timestamp: Date.now() - 30 * 24 * 60 * 60 * 1000,
    clientState: dehydrate(source),
  }
  let removed = false
  const restored = new QueryClient()

  await persistQueryClientRestore({
    ...persistOptions,
    queryClient: restored,
    persister: {
      restoreClient: async () => persisted,
      removeClient: async () => { removed = true },
    },
  })

  assert.equal(removed, false)
  assert.deepEqual(
    restored.getQueryData(['chats']),
    [{ id: 'chat-1', title: 'Kept offline' }],
  )
})

test('background persistence bounds inactive chat history to the cold page', () => {
  const messages = Array.from({ length: 30 }, (_, index) => ({ content: `line-${index}` }))
  const persisted = compactPersistedChatDetails({
    clientState: {
      queries: [{
        queryKey: ['chat-messages', 'chat-1'],
        state: { data: { offset: 4, total: 34, restorationWindowComplete: true, messages } },
      }],
    },
  })
  const data = persisted.clientState.queries[0].state.data
  assert.equal(data.offset, 14)
  assert.equal(data.messages.length, 20)
  assert.equal(data.messages[0].content, 'line-10')
  assert.equal(data.restorationWindowComplete, true)
})

test('top-level domains persist by head segment', () => {
  for (const head of ['chats', 'chat-messages', 'theme', 'apps', 'app-consent']) {
    assert.equal(shouldPersistQueryKey([head]), true, `${head} should persist`)
  }
  // The head match ignores trailing segments (e.g. a chat id).
  assert.equal(shouldPersistQueryKey(['chat-messages', 'abc123']), true)
})

test('settings + owner status queries persist by full key', () => {
  assert.equal(shouldPersistQueryKey(['settings']), true)
  assert.equal(
    shouldPersistQueryKey(['auth', 'provider', 'claude-status']),
    false,
  )
  assert.equal(
    shouldPersistQueryKey(['auth', 'providers', 'status']),
    true,
  )
  assert.equal(shouldPersistQueryKey(['platform', 'status']), true)
  assert.equal(shouldPersistQueryKey(['platform', 'auto-update']), true)
  assert.equal(shouldPersistQueryKey(['platform', 'version']), true)
})

test('Settings opens filled: usage, GitHub and the Möbius summary persist', () => {
  for (const provider of ['claude', 'codex', 'mobius', 'app-12']) {
    assert.equal(shouldPersistQueryKey(['settings', 'provider-usage', provider]), true)
  }
  assert.equal(shouldPersistQueryKey(['github', 'status']), true)
  assert.equal(shouldPersistQueryKey(['identity-summary']), true)
})

test('the full Möbius identity, model access and deployments never persist', () => {
  for (const key of [['identity', 'account'], ['identity', 'agent'], ['identity', 'railway'], ['identity']]) {
    assert.equal(shouldPersistQueryKey(key), false, JSON.stringify(key))
  }
})

test('what reaches IndexedDB about the accounts is the summary only: no email, deployments, avatar address or sign-in code', async () => {
  const previousIndexedDb = globalThis.indexedDB
  globalThis.indexedDB = indexedDB
  try {
    const client = new QueryClient()
    const identity = {
      account_mode: 'linked',
      email: 'private@example.test',
      profile: { handle: 'test_handle', avatar_url: 'https://account.example/avatar/1' },
      deployments: [{ id: 'dep-1', name: 'private deployment' }],
    }
    client.setQueryData(['identity', 'account'], identity)
    client.setQueryData(['identity', 'railway'], { instances: [{ id: 'private' }] })
    client.setQueryData(['identity-summary'], accountSummary(identity))
    client.setQueryData(['github', 'status'], { state: 'connected', login: 'octo-test', scopes: ['repo'], signInAvailable: true })
    await flushPersistedQueryCache(client)
    const persisted = await get('mobius-query-cache')
    assert.deepEqual(persisted.clientState.queries.map(q => q.queryKey), [['identity-summary'], ['github', 'status']])
    assert.deepEqual(persisted.clientState.queries[0].state.data, {
      status: 'linked', mode: 'linked', handle: 'test_handle', avatar: avatarKey(identity),
    })
    assert.doesNotMatch(JSON.stringify(persisted), /private|attempt|user_code|account\.example/)
  } finally {
    globalThis.indexedDB = previousIndexedDb
  }
})

const photo = (size = 3) => ({ type: 'image/png', bytes: new Uint8Array(size).fill(7).buffer })

async function savedPhotos(client) {
  await flushPersistedQueryCache(client)
  const persisted = await get('mobius-query-cache')
  return persisted.clientState.queries.filter(q => q.queryKey[0] === 'authed-image')
}

test('the connected accounts\' photos are saved with them, and leave the disk with a disconnect, a sign-out or a new photo', async t => {
  const previousIndexedDb = globalThis.indexedDB
  globalThis.indexedDB = indexedDB
  t.after(() => { globalThis.indexedDB = previousIndexedDb })
  const client = new QueryClient()
  client.setQueryData(['identity-summary'], { status: 'linked', avatar: 'avatar-1' })
  client.setQueryData(['github', 'status'], { state: 'connected', login: 'octo-test' })
  client.setQueryData(['authed-image', '/identity/avatar', 'avatar-1'], photo())
  client.setQueryData(['authed-image', '/github/avatar/octo-test', 'octo-test'], photo())
  const both = await savedPhotos(client)
  assert.deepEqual(both.map(q => q.queryKey[2]), ['avatar-1', 'octo-test'])
  assert.deepEqual([...new Uint8Array(both[0].state.data.bytes)], [7, 7, 7])

  client.setQueryData(['github', 'status'], { state: 'disconnected', login: '' })
  client.setQueryData(['identity-summary'], { status: 'linked', avatar: 'avatar-2' })
  client.setQueryData(['authed-image', '/identity/avatar', 'avatar-2'], photo())
  assert.deepEqual((await savedPhotos(client)).map(q => q.queryKey[2]), ['avatar-2'])

  client.setQueryData(['identity-summary'], { status: 'signed_out', avatar: '' })
  assert.deepEqual(await savedPhotos(client), [])
})

test('the background save applies the same photo rule, and never saves a large image', () => {
  const entry = (key, data) => ({ queryKey: key, state: { data } })
  const save = size => keepNamedImages({ clientState: { queries: [
    entry(['identity-summary'], { avatar: 'avatar-1' }),
    entry(['authed-image', '/identity/avatar', 'avatar-1'], photo(size)),
    entry(['authed-image', '/github/avatar/gone', 'gone'], photo()),
  ] } }).clientState.queries.map(q => q.queryKey.at(-1))
  assert.deepEqual(save(100), ['identity-summary', 'avatar-1'])
  assert.deepEqual(save(1024 * 1024), ['identity-summary'])
})

test('short-lived auth queries do NOT persist despite sharing the head', () => {
  // setup-status shares ['auth', ...] with the persisted provider keys
  // but must not be mirrored — it is gating state, not panel content.
  assert.equal(
    shouldPersistQueryKey(['auth', 'setup', 'status']),
    false,
  )
})

test('the model picker\'s catalogue and the owner\'s model choices persist for offline opens', () => {
  assert.equal(shouldPersistQueryKey(['models', 'registry']), true)
  assert.equal(shouldPersistQueryKey(['owner', 'model-prefs']), true)
})

test('unrelated keys do not persist', () => {
  assert.equal(shouldPersistQueryKey(['models', 'catalog-probe']), false)
  assert.equal(shouldPersistQueryKey(['app-token', 'some-app']), false)
  assert.equal(shouldPersistQueryKey(['owner', 'walkthrough']), false)
})

test('explicit reload handoff preserves the complete loaded chat window', async () => {
  const previousIndexedDb = globalThis.indexedDB
  globalThis.indexedDB = indexedDB
  try {
    const client = new QueryClient()
    client.setQueryData(['chat-messages', 'chat-1'], {
      offset: 4,
      messages: Array.from({ length: 30 }, (_, index) => ({
        role: 'assistant',
        content: `line-${index}`,
      })),
    })
    client.setQueryData(['app-token', 'some-app'], { mustNotPersist: true })

    await flushPersistedQueryCache(client)
    const persisted = await get('mobius-query-cache')
    assert.equal(typeof persisted, 'object',
      'IndexedDB should receive a structured value, not a main-thread JSON string')
    const keys = persisted.clientState.queries.map(q => q.queryKey)
    assert.deepEqual(keys, [['chat-messages', 'chat-1']])
    const data = persisted.clientState.queries[0].state.data
    assert.equal(data.offset, 4)
    assert.equal(data.messages.length, 30)
    assert.equal(data.messages[0].content, 'line-0')
  } finally {
    globalThis.indexedDB = previousIndexedDb
  }
})

test('the explicit reload handoff persists confirmed prefs, never a pending edit', async () => {
  const previousIndexedDb = globalThis.indexedDB
  globalThis.indexedDB = indexedDB
  const originalFetch = globalThis.fetch
  globalThis.fetch = async () => Response.json({ detail: 'restarting' }, { status: 503 })
  try {
    await del('mobius-query-cache')
    // Configured as production does, so the optimistic edit's confirmed base (a
    // non-enumerable field) is not stripped by structural sharing.
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
    applyModelPrefsQueryDefaults(client)
    const confirmed = { hidden_ids: ['kept'], recent_ids: [], selected_agent: null }
    client.setQueryData(modelQueries.prefs.key, confirmed)
    // The owner hides another model, but the save cannot reach the server.
    assert.equal(await modelQueries.prefs.saveChanges(client, { pending: true }), false)

    await flushPersistedQueryCache(client)
    const persisted = await get('mobius-query-cache')
    const entry = persisted.clientState.queries.find(
      q => JSON.stringify(q.queryKey) === JSON.stringify(modelQueries.prefs.key))
    assert.deepEqual(entry.state.data, confirmed,
      'the terminal handoff writes only the confirmed choices, never the unsaved overlay')
  } finally {
    globalThis.fetch = originalFetch
    globalThis.indexedDB = previousIndexedDb
  }
})

// A query on its first fetch carries an in-flight Promise that IndexedDB's
// structured clone rejects; were it written, the whole save would fail.
function pendingQuery(client, queryKey) {
  void client.prefetchQuery({ queryKey, queryFn: () => new Promise(() => {}) })
}

test('the reload handoff saves everything else while an allowlisted query is still on its first fetch', async () => {
  const previousIndexedDb = globalThis.indexedDB
  globalThis.indexedDB = indexedDB
  try {
    await del('mobius-query-cache')
    const client = new QueryClient()
    client.setQueryData(['chats'], [{ id: 'chat-1' }])
    client.setQueryData(['chat-messages', 'chat-1'], { offset: 0, messages: [{ role: 'assistant', content: 'final reply' }] })
    pendingQuery(client, ['settings', 'provider-usage', 'codex'])
    pendingQuery(client, ['chat-messages', 'chat-2'])

    await flushPersistedQueryCache(client)
    const persisted = await get('mobius-query-cache')
    assert.deepEqual(persisted.clientState.queries.map(q => q.queryKey), [['chats'], ['chat-messages', 'chat-1']])
    assert.equal(persisted.clientState.queries[1].state.data.messages[0].content, 'final reply')
  } finally {
    globalThis.indexedDB = previousIndexedDb
  }
})

test('the background save still writes after usage readings are reset while Settings reads them', async t => {
  const previousIndexedDb = globalThis.indexedDB
  globalThis.indexedDB = indexedDB
  t.after(() => { globalThis.indexedDB = previousIndexedDb })
  await del('mobius-query-cache')
  const client = new QueryClient()
  client.setQueryData(['chats'], [{ id: 'chat-1' }])
  client.setQueryData(['settings', 'provider-usage', 'claude'], { state: 'ready', windows: [] })
  // What the shell does on model_providers_changed / provider_usage_changed.
  const reader = new QueryObserver(client, {
    queryKey: ['settings', 'provider-usage', 'claude'],
    queryFn: () => new Promise(() => {}),
    staleTime: Infinity,
  })
  t.after(reader.subscribe(() => {}))
  void client.resetQueries({ queryKey: ['settings', 'provider-usage'] })
  assert.equal(client.getQueryState(['settings', 'provider-usage', 'claude']).status, 'pending')

  await persistQueryClientSave({ queryClient: client, ...persistOptions })
  let persisted
  for (let waited = 0; !persisted && waited < 3000; waited += 50) {
    await new Promise(resolve => setTimeout(resolve, 50))
    persisted = await get('mobius-query-cache')
  }
  assert.deepEqual(persisted?.clientState.queries.map(q => q.queryKey), [['chats']])
})

test('a background save still waiting for quiet never overwrites a reload hand-off flush', async t => {
  const previousIndexedDb = globalThis.indexedDB
  globalThis.indexedDB = indexedDB
  t.after(() => { globalThis.indexedDB = previousIndexedDb })
  // Let an earlier test's throttled save interval lapse, so this save starts at once.
  await new Promise(resolve => setTimeout(resolve, 1_100))
  await del('mobius-query-cache')
  const client = new QueryClient()
  client.setQueryData(['chat-messages', 'chat-1'], { offset: 0, messages: [{ content: 'partial' }] })
  // A streamed frame starts a background save, which waits for the cache to go quiet.
  void persistQueryClientSave({ queryClient: client, ...persistOptions })
  await new Promise(resolve => setTimeout(resolve, 50))
  // The turn finishes and the shell reloads before that save wakes.
  client.setQueryData(['chat-messages', 'chat-1'], { offset: 0, messages: [{ content: 'final reply' }] })
  await flushPersistedQueryCache(client)
  await new Promise(resolve => setTimeout(resolve, 600))
  const persisted = await get('mobius-query-cache')
  assert.equal(persisted.clientState.queries[0].state.data.messages[0].content, 'final reply')
})

test('persisted cache restore accepts both structured and legacy JSON values', () => {
  const persisted = {
    buster: 'v1',
    timestamp: 123,
    clientState: { queries: [] },
  }

  assert.equal(restorePersistedClient(persisted), persisted)
  assert.deepEqual(restorePersistedClient(JSON.stringify(persisted)), persisted)
})

test('reload handoff cannot be stranded by a blocked cache write', async () => {
  let fireDeadline = null
  let clearedTimer = null
  let completed = false
  const blockedWrite = new Promise(() => {})
  const handoff = awaitCacheFlushBeforeReload(blockedWrite, {
    timeoutMs: 25,
    setTimeoutFn: callback => {
      fireDeadline = callback
      return 17
    },
    clearTimeoutFn: timer => { clearedTimer = timer },
  }).then(() => { completed = true })

  await Promise.resolve()
  assert.equal(completed, false)
  assert.equal(typeof fireDeadline, 'function')
  fireDeadline()
  await handoff
  assert.equal(completed, true)
  assert.equal(clearedTimer, 17)
})

test('background persistence keeps history only for the most recently updated chats', () => {
  const chats = Array.from({ length: PERSISTED_CHAT_DETAIL_LIMIT + 6 }, (_, index) => ({
    queryKey: ['chat-messages', `chat-${index}`],
    // Shuffled update times: chat-N was updated at N.
    state: { dataUpdatedAt: (index * 7) % 30, data: { offset: 0, messages: [{ content: 'x' }] } },
  }))
  const persisted = compactPersistedChatDetails({
    clientState: { queries: [{ queryKey: ['chats'], state: { data: [] } }, ...chats] },
  })
  const kept = persisted.clientState.queries
  assert.deepEqual(kept[0].queryKey, ['chats'], 'other domains are untouched')
  const keptChats = kept.slice(1)
  assert.equal(keptChats.length, PERSISTED_CHAT_DETAIL_LIMIT)
  const oldestKept = Math.min(...keptChats.map(query => query.state.dataUpdatedAt))
  const dropped = chats.filter(query => !keptChats.some(kept => kept.queryKey[1] === query.queryKey[1]))
  assert.equal(dropped.length, 6)
  for (const query of dropped) assert.ok(query.state.dataUpdatedAt <= oldestKept)
})

test('a background save waits for the cache to go quiet, but never longer than its bound', async () => {
  let clock = 0
  let lastChange = 0
  const sleep = async ms => { clock += ms; if (clock < 1_000) lastChange = clock }
  // A turn streaming until t=1000: the save waits for 400 ms of quiet after it.
  await waitForQuietIdle({ quietMs: 400, maxDeferMs: 5_000, now: () => clock, lastChangeAt: () => lastChange, sleep, requestIdle: null })
  assert.ok(lastChange >= 600, 'the turn was still changing the cache')
  assert.ok(clock - lastChange >= 400, `saved ${clock - lastChange} ms after the last change`)
  assert.ok(clock < 5_000, 'a turn that ends is saved without waiting for the bound')

  // A cache that never goes quiet is still saved at the bound.
  clock = 0
  const busy = async ms => { clock += ms; lastChange = clock }
  await waitForQuietIdle({ quietMs: 400, maxDeferMs: 5_000, now: () => clock, lastChangeAt: () => lastChange, sleep: busy, requestIdle: null })
  assert.equal(clock, 5_000)
})

test('a background save runs in an idle period when the browser offers one', async () => {
  let idleRequested = null
  const waiting = waitForQuietIdle({
    now: () => 10_000, lastChangeAt: () => 0, requestIdle: (callback, options) => { idleRequested = options; callback() },
  })
  await waiting
  assert.deepEqual(idleRequested, { timeout: 1_000 })
})
