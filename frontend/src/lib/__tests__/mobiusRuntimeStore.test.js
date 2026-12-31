/**
 * Deterministic unit tests for the STATEFUL offline core of the mini-app
 * runtime (frontend/public/mobius-runtime.js → makeStorage):
 *
 *   - withPathLock per-path serialization (concurrent writes don't interleave),
 *   - the read-through cache (write/online-read → offline-read serves the mirror,
 *     a tombstone after an offline delete returns null),
 *   - the outbox: FIFO drain order across paths, path-coalescing (LWW), a
 *     transient failure stops-and-preserves order, a 404-DELETE counts as synced,
 *   - subscribe(): fires the initial value then on every set/remove, with the
 *     `delivered` tie-break so a slow initial get() never lands after a newer set,
 *   - drainInner's poison-op dead-letter + cache reconcile (a 4xx write is dropped
 *     AND the subscriber reconciles to the authoritative server value),
 *   - logout: deleting the shared mobius-outbox DB purges the cache mirror too.
 *
 * The PURE read-your-writes overlay (overlayPending) is covered separately in
 * mobiusRuntime.test.js. Everything here drives the real async state machine
 * through fake-indexeddb + a controlled fetch/online flag (mobiusRuntimeHarness),
 * so the paths the card (079) flagged as "e2e-only, flaky" are pinned headless.
 *
 * Run with:
 *   cd frontend && npm test            # part of test:lib (globs src/lib)
 *   cd frontend && node --test src/lib/__tests__/mobiusRuntimeStore.test.js
 */
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { IDBFactory } from 'fake-indexeddb'
import { freshEnv, recordSubscription, tick, waitFor } from './mobiusRuntimeHarness.mjs'

// makeStorage is imported lazily inside each test AFTER freshEnv() installs the
// browser globals it reads at construction time. A top-level import would run
// before the globals exist.
function appToken(appId, nonce = null, rev = '1') {
  const payload = Buffer.from(JSON.stringify({
    scope: 'app', app_id: appId, ...(nonce ? { app_nonce: nonce } : {}), rev,
  })).toString('base64url')
  return `header.${payload}.signature`
}

async function newStorage(appId = '1', { appInstanceId = null, getToken } = {}) {
  const { makeStorage } = await import('../../../public/mobius-runtime.js')
  return makeStorage({
    appId,
    appInstanceId,
    getToken: getToken || (async () => appToken(appId, appInstanceId)),
  })
}

async function runtimeExports() {
  return import('../../../public/mobius-runtime.js')
}

test('runtime publishes additive feature markers for version-skew-safe app fallbacks', async () => {
  const { runtimeFeatures } = await runtimeExports()
  assert.equal(runtimeFeatures.authoritativeVersionedReads, true)
  assert.equal(runtimeFeatures.idleDocument, true)
  assert.equal(runtimeFeatures.frameVisibility, true)
  assert.equal(runtimeFeatures.settingsUpdates, true)
  assert.equal(Object.isFrozen(runtimeFeatures), true)
})

test('an opaque sandbox without IndexedDB still reads and writes online', async () => {
  const { server } = freshEnv()
  globalThis.indexedDB = {
    open() {
      const err = new Error('IndexedDB is denied in an opaque origin')
      err.name = 'SecurityError'
      throw err
    },
  }
  const s = await newStorage()
  server.seed('saved.json', { survives: true })

  assert.deepEqual(await s.get('saved.json'), { survives: true })
  assert.deepEqual((await s.list('')).map((entry) => entry.name), ['saved.json'])
  assert.deepEqual(await s.set('new.json', { writes: true }), { synced: true })
  assert.deepEqual(server.serverValue('new.json'), { writes: true })
  assert.equal(await s.pendingCount(), 0)

  server.setOnline(false)
  assert.equal(await s.get('saved.json'), null)
  await assert.rejects(s.set('offline.json', { no: 'phantom queue' }), /offline saving is unavailable/)
})

test('an opaque frame delegates offline durability and subscriptions to the shell bridge', async () => {
  freshEnv()
  globalThis.indexedDB = {
    open() { throw new DOMException('denied', 'SecurityError') },
  }
  const values = new Map([['cached.txt', 'last-known']])
  const calls = []
  let hostCallback = null
  let detached = 0
  globalThis.window.__mobiusStorageBridgeCall = async (method, args) => {
    calls.push([method, ...args])
    const [path, value] = args
    if (method === 'getText') return values.get(path) ?? null
    if (method === 'durableWrite') {
      values.set(path, value)
      return { durability: 'queued', path, writeId: 'host-write-1' }
    }
    if (method === 'pendingCount') return 1
    if (method === 'list') return [{ name: 'cached.txt', path: 'cached.txt', type: 'file' }]
    if (method === 'listWithStatus') return {
      entries: [{ name: 'cached.txt', path: 'cached.txt', type: 'file' }],
      complete: true,
      source: 'cache',
      updatedAt: 123,
    }
    if (method === 'remove') {
      values.delete(path)
      return { queued: true }
    }
    throw new Error(`unexpected bridge method ${method}`)
  }
  globalThis.window.__mobiusStorageBridgeSubscribe = (kind, path, cb) => {
    assert.equal(kind, 'text')
    assert.equal(path, 'cached.txt')
    hostCallback = cb
    return () => { detached += 1 }
  }
  try {
    const s = await newStorage()
    assert.equal(await s.getText('cached.txt'), 'last-known')
    assert.deepEqual(await s.setText('draft.txt', 'tube edit'), { queued: true })
    assert.equal(values.get('draft.txt'), 'tube edit')
    assert.equal(await s.pendingCount(), 1)
    assert.deepEqual(await s.list(''), [{ name: 'cached.txt', path: 'cached.txt', type: 'file' }])
    assert.deepEqual(await s.listWithStatus(''), {
      entries: [{ name: 'cached.txt', path: 'cached.txt', type: 'file' }],
      complete: true,
      source: 'cache',
      updatedAt: 123,
    })
    assert.deepEqual(await s.remove('draft.txt'), { queued: true })
    assert.equal(values.has('draft.txt'), false)

    const observed = []
    const unsubscribe = s.subscribeText('cached.txt', (value) => observed.push(value))
    hostCallback('from-another-frame')
    assert.deepEqual(observed, ['from-another-frame'])
    unsubscribe()
    assert.equal(detached, 1)
    assert.equal(calls.some(([method]) => method === 'durableWrite'), true)
  } finally {
    delete globalThis.window.__mobiusStorageBridgeCall
    delete globalThis.window.__mobiusStorageBridgeSubscribe
  }
})

test('a delete the server refuses rejects through the shell storage bridge', async () => {
  const { server } = freshEnv()
  const { createAppStorageHost } = await import('../appStorageHost.js')
  const token = appToken('1')
  const host = createAppStorageHost({
    appId: '1',
    getCurrentToken: () => token,
    getToken: async () => token,
    tokenIdentity: () => ({ appId: '1', appInstanceId: null }),
    createStorage: (options) => newStorage(options.appId, options),
    send: () => true,
  })
  server.seed('approval.json', { approved: true })
  server.forceWrite('approval.json', 403)

  await assert.rejects(
    host.handleRpc({}, 'remove', ['approval.json']),
    (err) => err.code === 'dead_letter' && err.status === 403 && err.path === 'approval.json',
  )
  assert.deepEqual(server.serverValue('approval.json'), { approved: true })
  host.destroy()
})

test('a frame write replaced by a newer one on its path reads not yet accepted, neither synced nor refused', async () => {
  freshEnv()
  globalThis.indexedDB = {
    open() { throw new DOMException('denied', 'SecurityError') },
  }
  globalThis.window.__mobiusStorageBridgeCall = async (method, [path]) => {
    assert.equal(method, 'durableWrite')
    throw Object.assign(new Error(`${path} was superseded`), { code: 'superseded' })
  }
  try {
    const s = await newStorage()
    assert.deepEqual(await s.set('note.json', { n: 1 }), { queued: true })
  } finally {
    delete globalThis.window.__mobiusStorageBridgeCall
  }
})

test('a new frame runtime falls back safely when an older shell lacks listWithStatus', async () => {
  freshEnv()
  globalThis.indexedDB = {
    open() { throw new DOMException('denied', 'SecurityError') },
  }
  globalThis.window.__mobiusStorageBridgeCall = async (method) => {
    if (method === 'listWithStatus') {
      const error = new Error('mobius.storage: shell method is not allowed')
      error.code = 'storage_method_denied'
      throw error
    }
    if (method === 'list') return [{ name: 'board.json', path: 'boards/board.json', type: 'file' }]
    throw new Error(`unexpected bridge method ${method}`)
  }
  try {
    const s = await newStorage()
    assert.deepEqual(await s.listWithStatus('boards'), {
      entries: [{ name: 'board.json', path: 'boards/board.json', type: 'file' }],
      complete: false,
      source: 'legacy',
      updatedAt: null,
    })
  } finally {
    delete globalThis.window.__mobiusStorageBridgeCall
  }
})

test('the shell host uses verified reachability instead of stale navigator state', async () => {
  const { server } = freshEnv()
  let online = false
  const { makeStorage } = await runtimeExports()
  const s = makeStorage({
    appId: '7',
    appInstanceId: 'install-one',
    getToken: async () => appToken('7', 'install-one'),
    isOnline: () => online,
  })

  assert.deepEqual(await s.set('queued.json', { safe: true }), { queued: true })
  assert.equal(server.serverHas('queued.json'), false)
  assert.equal(await s.pendingCount(), 1)

  online = true
  await s._drain()
  assert.deepEqual(server.serverValue('queued.json'), { safe: true })
  assert.equal(await s.pendingCount(), 0)
})

test('list can batch JSON content in one bounded server request', async () => {
  const { server } = freshEnv()
  globalThis.indexedDB = {
    open() { throw new DOMException('denied', 'SecurityError') },
  }
  const s = await newStorage()
  server.seed('records/a.json', { id: 'a' })
  server.seed('records/b.json', { id: 'b' })
  server.seed('records/readme.txt', 'hello', 'text', 'text/plain')

  const entries = await s.list('records', { includeContent: true })
  const byName = new Map(entries.map((entry) => [entry.name, entry]))
  assert.deepEqual(byName.get('a.json').content, { id: 'a' })
  assert.deepEqual(byName.get('b.json').content, { id: 'b' })
  assert.equal(Object.hasOwn(byName.get('readme.txt'), 'content'), false)
  assert.equal(
    server.log.filter((request) => request.url.includes('/apps-list/')).length,
    1,
  )
  assert.equal(
    server.log.filter((request) => request.url.includes('/api/storage/apps/')).length,
    0,
  )
})

test('a complete online listing survives reload offline with JSON bodies', async () => {
  const { server } = freshEnv()
  const s = await newStorage()
  server.seed('records/a.json', { id: 'a' })
  server.seed('records/b.json', { id: 'b' })

  const online = await s.listWithStatus('records', { includeContent: true })
  assert.equal(online.complete, true)
  assert.equal(online.source, 'server')
  assert.deepEqual(online.entries.map((entry) => entry.content), [{ id: 'a' }, { id: 'b' }])

  server.setOnline(false)
  const offline = await s.listWithStatus('records', { includeContent: true })
  assert.equal(offline.complete, true)
  assert.equal(offline.source, 'cache')
  assert.deepEqual(offline.entries.map((entry) => entry.content), [{ id: 'a' }, { id: 'b' }])
})

test('a cold per-path cache is useful but explicitly incomplete offline', async () => {
  const { server } = freshEnv()
  const s = await newStorage()
  server.seed('records/a.json', { id: 'a' })
  server.seed('records/b.json', { id: 'b' })
  assert.deepEqual(await s.get('records/a.json'), { id: 'a' })

  server.setOnline(false)
  const status = await s.listWithStatus('records', { includeContent: true })
  assert.equal(status.complete, false)
  assert.equal(status.source, 'derived')
  assert.deepEqual(status.entries.map((entry) => entry.name), ['a.json'])
  assert.deepEqual(status.entries[0].content, { id: 'a' })
  // Compatibility callers still receive the best-known entries array.
  assert.deepEqual((await s.list('records')).map((entry) => entry.name), ['a.json'])
})

test('a confirmed write cannot manufacture a complete directory snapshot', async () => {
  const { server } = freshEnv()
  const s = await newStorage()

  assert.deepEqual(await s.set('records/new.json', { id: 'new' }), { synced: true })
  server.setOnline(false)

  const offline = await s.listWithStatus('records', { includeContent: true })
  assert.equal(offline.complete, false)
  assert.equal(offline.source, 'derived')
  assert.deepEqual(offline.entries.map((entry) => entry.name), ['new.json'])
  assert.deepEqual(offline.entries[0].content, { id: 'new' })
})

test('queued writes and deletes overlay a complete cached directory snapshot', async () => {
  const { server } = freshEnv()
  const s = await newStorage()
  server.seed('records/a.json', { id: 'a' })
  server.seed('records/b.json', { id: 'b' })
  await s.listWithStatus('records', { includeContent: true })

  server.setOnline(false)
  assert.deepEqual(await s.remove('records/a.json'), { queued: true })
  assert.deepEqual(await s.set('records/c.json', { id: 'c' }), { queued: true })
  const offline = await s.listWithStatus('records', { includeContent: true })
  assert.equal(offline.complete, true)
  assert.equal(offline.source, 'cache')
  assert.deepEqual(offline.entries.map((entry) => entry.name), ['b.json', 'c.json'])
  assert.deepEqual(offline.entries.map((entry) => entry.content), [{ id: 'b' }, { id: 'c' }])

  server.setOnline(true)
  await s._drain()
  assert.equal(server.serverHas('records/a.json'), false)
  assert.deepEqual(server.serverValue('records/c.json'), { id: 'c' })
  assert.equal(await s.pendingCount(), 0)
})

test('confirmed creates advance a cached directory snapshot for the next offline reload', async () => {
  const { server } = freshEnv()
  const s = await newStorage()
  server.seed('records/a.json', { id: 'a' })
  await s.listWithStatus('records', { includeContent: true })

  assert.deepEqual(await s.set('records/b.json', { id: 'b' }), { synced: true })
  assert.equal(await s.pendingCount(), 0)
  server.setOnline(false)

  const offline = await s.listWithStatus('records', { includeContent: true })
  assert.equal(offline.complete, true)
  assert.equal(offline.source, 'cache')
  assert.deepEqual(offline.entries.map((entry) => entry.name), ['a.json', 'b.json'])
  assert.deepEqual(offline.entries.map((entry) => entry.content), [{ id: 'a' }, { id: 'b' }])
})

test('confirmed deletes advance a cached directory snapshot for the next offline reload', async () => {
  const { server } = freshEnv()
  const s = await newStorage()
  server.seed('records/a.json', { id: 'a' })
  server.seed('records/b.json', { id: 'b' })
  await s.listWithStatus('records', { includeContent: true })

  assert.deepEqual(await s.remove('records/a.json'), { synced: true })
  assert.equal(await s.pendingCount(), 0)
  server.setOnline(false)

  const offline = await s.listWithStatus('records', { includeContent: true })
  assert.equal(offline.complete, true)
  assert.equal(offline.source, 'cache')
  assert.deepEqual(offline.entries.map((entry) => entry.name), ['b.json'])
  assert.deepEqual(offline.entries[0].content, { id: 'b' })
})

test('an authoritative refresh retires a synced create mutation after a remote delete', async () => {
  const { server } = freshEnv()
  const s = await newStorage()
  await s.listWithStatus('records')
  await s.durableWrite('records/a.json', { id: 'mine' })
  await fetch('/api/storage/apps/1/records/a.json', { method: 'DELETE' })

  const online = await s.listWithStatus('records')
  assert.deepEqual(online.entries, [])
  server.setOnline(false)
  assert.deepEqual((await s.listWithStatus('records')).entries, [])
})

test('an authoritative refresh retires a synced delete mutation after remote recreation', async () => {
  const { server } = freshEnv()
  const s = await newStorage()
  server.seed('records/a.json', { id: 'base' })
  await s.listWithStatus('records')
  await s.remove('records/a.json')
  server.seed('records/a.json', { id: 'remote' })

  const online = await s.listWithStatus('records')
  assert.deepEqual(online.entries.map((entry) => entry.name), ['a.json'])
  server.setOnline(false)
  assert.deepEqual((await s.listWithStatus('records')).entries.map((entry) => entry.name), ['a.json'])
})

test('a nested create updates every previously complete ancestor snapshot', async () => {
  const { server } = freshEnv()
  const s = await newStorage()
  await s.listWithStatus('')
  await s.listWithStatus('new-dir')

  await s.durableWrite('new-dir/child/file.json', { id: 'nested' })
  server.setOnline(false)

  const root = await s.listWithStatus('')
  const parent = await s.listWithStatus('new-dir')
  assert.equal(root.complete, true)
  assert.deepEqual(root.entries.map((entry) => [entry.name, entry.type]), [['new-dir', 'directory']])
  assert.equal(parent.complete, true)
  assert.deepEqual(parent.entries.map((entry) => [entry.name, entry.type]), [['child', 'directory']])
})

// Hold chosen directory-listing responses after the server has produced them,
// so a test controls the order in which overlapping walks reach the cache.
function holdListings(t, held) {
  const original = globalThis.fetch
  const gates = new Map(held.map((index) => [index, {
    captured: Promise.withResolvers(),
    release: Promise.withResolvers(),
    returned: Promise.withResolvers(),
  }]))
  let calls = 0
  globalThis.fetch = async (url, opts) => {
    const result = await original(url, opts)
    if (String(url).includes('/apps-list/')) {
      const gate = gates.get(calls++)
      if (gate) {
        gate.captured.resolve()
        await gate.release.promise
        gate.returned.resolve()
      }
    }
    return result
  }
  t.after(() => {
    globalThis.fetch = original
    for (const gate of gates.values()) gate.release.resolve()
  })
  return gates
}

// Give an unordered walk time to commit, without depending on whether the
// runtime makes it wait for an earlier walk of the same directory.
const settleOrPause = (promise) => Promise.race([promise, tick(50)])

for (const newerFirst of [true, false]) {
  test('overlapping listings keep the newer offline snapshot: newer first = ' + newerFirst, async t => {
    const { server } = freshEnv()
    const s = await newStorage()
    const gates = holdListings(t, [0, 1])

    const list = () => s.listWithStatus('records', { includeContent: true })
    server.seed('records/a.json', { n: 1 })
    const older = list()
    await gates.get(0).captured.promise
    server.seed('records/a.json', { n: 2 })
    server.seed('records/b.json', { n: 3 })
    const newer = list()
    await gates.get(1).captured.promise
    const reads = [older, newer]
    for (const i of newerFirst ? [1, 0] : [0, 1]) {
      gates.get(i).release.resolve()
      await gates.get(i).returned.promise
      await settleOrPause(reads[i])
    }
    const [olderResult, newerResult] = await Promise.all(reads)
    // Each online call still returns the response it requested.
    assert.deepEqual(olderResult.entries.map(e => e.content), [{ n: 1 }])
    assert.deepEqual(newerResult.entries.map(e => e.content), [{ n: 2 }, { n: 3 }])
    server.setOnline(false)
    const offline = await list()
    assert.equal(offline.complete, true)
    assert.deepEqual(offline.entries.map(e => e.content), [{ n: 2 }, { n: 3 }])
  })
}

test('a later metadata listing keeps the bodies of an earlier content listing', async t => {
  const { server } = freshEnv()
  const s = await newStorage()
  const gates = holdListings(t, [0])
  server.seed('records/a.json', { n: 1 })
  const withContent = s.listWithStatus('records', { includeContent: true })
  await gates.get(0).captured.promise
  const metadataOnly = s.listWithStatus('records')
  await settleOrPause(metadataOnly)
  gates.get(0).release.resolve()

  const online = await withContent
  assert.equal(online.complete, true)
  assert.equal(online.source, 'server')
  assert.deepEqual(online.entries.map(e => e.content), [{ n: 1 }])
  assert.deepEqual((await metadataOnly).entries.map(e => e.name), ['a.json'])
  server.setOnline(false)
  assert.deepEqual(await s.get('records/a.json'), { n: 1 })
  const offline = await s.listWithStatus('records', { includeContent: true })
  assert.equal(offline.complete, true)
  assert.deepEqual(offline.entries.map(e => e.content), [{ n: 1 }])
})

for (const overlap of [true, false]) {
  test('a delayed listing cannot replace a newer background read: overlapping walks = ' + overlap, async t => {
    const { server } = freshEnv()
    const s = await newStorage()
    const path = 'records/a.json'
    const gates = holdListings(t, overlap ? [0, 1] : [1])
    const list = () => s.listWithStatus('records', { includeContent: true })
    const reads = () => server.log.filter(r => r.method === 'GET' && r.url.endsWith(path)).length

    server.seed(path, { n: 1 })
    const first = list()
    if (overlap) await gates.get(0).captured.promise
    else await first
    server.seed(path, { n: 2 })
    const delayed = list()
    await gates.get(1).captured.promise
    if (overlap) {
      gates.get(0).release.resolve()
      await first
    }
    // The server returns to the first value under a new version. A cache-first
    // read revalidates it in the background before the delayed walk lands.
    server.seed(path, { n: 1 })
    assert.deepEqual(await s.get(path), { n: 1 })
    await waitFor(() => reads() === 1)
    gates.get(1).release.resolve()
    await delayed

    const current = await server.fetch('/api/storage/apps/1/' + path, {
      headers: { 'X-Mobius-Version': '1' },
    })
    server.setOnline(false)
    const cached = await s.getWithVersion(path)
    assert.deepEqual(cached.value, { n: 1 })
    assert.equal(cached.version, current.headers.get('ETag'))
  })
}

test('a stalled listing blocks neither a retry nor an offline listing', async t => {
  const { server } = freshEnv()
  const s = await newStorage()
  const list = () => s.listWithStatus('records', { includeContent: true })
  const pending = (promise) => Promise.race([promise.then(() => false), tick(500).then(() => true)])
  const gates = holdListings(t, [1])
  server.seed('records/a.json', { n: 1 })
  assert.equal((await list()).complete, true)

  // The second walk's response stalls after the server produced it.
  const stalled = list()
  await gates.get(1).captured.promise
  server.seed('records/b.json', { n: 2 })
  const retry = list()
  assert.equal(await pending(retry), false)
  assert.deepEqual((await retry).entries.map(e => e.content), [{ n: 1 }, { n: 2 }])
  server.setOnline(false)
  const offline = list()
  assert.equal(await pending(offline), false)
  assert.equal((await offline).source, 'cache')
  assert.deepEqual((await offline).entries.map(e => e.content), [{ n: 1 }, { n: 2 }])

  // The stalled walk still returns its own response, but cannot replace the
  // later walk's offline snapshot.
  gates.get(1).release.resolve()
  assert.deepEqual((await stalled).entries.map(e => e.content), [{ n: 1 }])
  const after = await list()
  assert.equal(after.complete, true)
  assert.deepEqual(after.entries.map(e => e.content), [{ n: 1 }, { n: 2 }])
})

test('an older background read does not keep a newer listing body out of the cache', async t => {
  const { server } = freshEnv()
  const s = await newStorage()
  const path = 'records/a.json'
  server.seed(path, { n: 1 })
  assert.deepEqual((await s.getWithVersion(path)).value, { n: 1 })

  // Hold the cache-first read's background GET after the server produced {n:1}.
  const original = globalThis.fetch
  const captured = Promise.withResolvers()
  const release = Promise.withResolvers()
  let held = false
  const listingSeen = Promise.withResolvers()
  globalThis.fetch = async (url, opts) => {
    const result = await original(url, opts)
    if (String(url).includes('/apps-list/')) listingSeen.resolve()
    else if (String(url).endsWith(path) && !held) {
      held = true
      captured.resolve()
      await release.promise
    }
    return result
  }
  t.after(() => { globalThis.fetch = original; release.resolve() })

  assert.deepEqual(await s.get(path), { n: 1 })
  await captured.promise
  server.seed(path, { n: 2 })
  const listing = s.listWithStatus('records', { includeContent: true })
  await listingSeen.promise
  release.resolve()
  assert.deepEqual((await listing).entries.map(e => e.content), [{ n: 2 }])

  server.setOnline(false)
  assert.deepEqual((await s.getWithVersion(path)).value, { n: 2 })
  const offline = await s.listWithStatus('records', { includeContent: true })
  assert.deepEqual(offline.entries.map(e => e.content), [{ n: 2 }])
})

test('a delayed old listing cannot hide a concurrent confirmed create or restore a delete', async () => {
  const { server } = freshEnv()
  const s = await newStorage()
  server.seed('records/delete.json', { id: 'delete' })
  await s.listWithStatus('records')

  const originalFetch = globalThis.fetch
  let capturedResolve
  let releaseResolve
  const captured = new Promise((resolve) => { capturedResolve = resolve })
  const release = new Promise((resolve) => { releaseResolve = resolve })
  globalThis.fetch = async (url, options) => {
    const response = await originalFetch(url, options)
    if (String(url).includes('/apps-list/')) {
      capturedResolve()
      await release
    }
    return response
  }
  try {
    const listing = s.listWithStatus('records')
    await captured
    await s.durableWrite('records/create.json', { id: 'create' })
    await s.remove('records/delete.json')
    releaseResolve()
    await listing
  } finally {
    globalThis.fetch = originalFetch
  }

  server.setOnline(false)
  const offline = await s.listWithStatus('records')
  assert.equal(offline.complete, true)
  assert.deepEqual(offline.entries.map((entry) => entry.name), ['create.json'])
})

for (const [label, invalid] of [
  ['missing entries', { next_cursor: null }],
  ['missing continuation field', { entries: [] }],
  ['invalid continuation', { entries: [], next_cursor: 0 }],
  ['invalid child', { entries: [{}], next_cursor: null }],
  ['cursor cycle', { entries: [], next_cursor: 'first' }],
]) {
  test('an incomplete listing preserves the offline snapshot: ' + label, async t => {
    const { server } = freshEnv()
    const s = await newStorage()
    const list = () => s.listWithStatus('records', { includeContent: true })
    server.seed('records/saved.json', { n: 1 })
    await list()

    const original = globalThis.fetch
    t.after(() => { globalThis.fetch = original })
    const pages = [
      { entries: [{ name: 'new.json', path: 'records/new.json', type: 'file', content: 2 }],
        next_cursor: 'first' },
      { entries: [], next_cursor: 'second' },
      invalid,
    ]
    let calls = 0
    globalThis.fetch = async (url, opts) => String(url).includes('/apps-list/')
      ? Response.json(pages[calls++] || { entries: [], next_cursor: null })
      : original(url, opts)
    const result = await list()
    assert.equal(calls, 3)
    assert.equal(result.source, 'cache')
    assert.deepEqual(result.entries.map(e => e.content), [{ n: 1 }])

    globalThis.fetch = original
    server.setOnline(false)
    assert.deepEqual((await list()).entries.map(e => e.name), ['saved.json'])
    assert.equal(await s.get('records/new.json'), null)
  })
}

test('a valid empty page with a continuation is not the end of the listing', async t => {
  freshEnv()
  const s = await newStorage()
  const original = globalThis.fetch
  t.after(() => { globalThis.fetch = original })
  const item = { name: 'x', path: 'x', type: 'directory' }
  globalThis.fetch = async url => Response.json(String(url).includes('cursor=next')
    ? { entries: [item], next_cursor: null }
    : { entries: [], next_cursor: 'next' })
  const result = await s.listWithStatus('')
  assert.equal(result.source, 'server')
  assert.deepEqual(result.entries, [item])
})

test('content listings page at the server byte-budget boundary', async () => {
  const { server } = freshEnv()
  globalThis.indexedDB = {
    open() { throw new DOMException('denied', 'SecurityError') },
  }
  const s = await newStorage()
  for (let i = 0; i < 33; i++) {
    server.seed(`records/${String(i).padStart(2, '0')}.json`, { id: i })
  }
  // Roughly twelve bodies per page: the server, not a tiny client page size,
  // decides where each content page ends.
  server.setContentPageBytes(JSON.stringify({ id: 10 }).length * 12)

  const entries = await s.list('records', { includeContent: true })
  assert.equal(entries.length, 33)
  assert.equal(entries.every(entry => Object.hasOwn(entry, 'content')), true)
  const listRequests = server.log.filter(
    request => request.url.includes('/apps-list/'),
  )
  assert.equal(listRequests.length, 3)
  assert.equal(listRequests.every(request => request.url.includes('limit=500')), true)
})

test('batched list content keeps a newer queued JSON write visible', async () => {
  const { server } = freshEnv()
  const s = await newStorage()
  server.seed('records/a.json', { value: 'server' })
  server.forceWrite('records/a.json', 503)
  assert.deepEqual(
    await s.set('records/a.json', { value: 'queued' }),
    { queued: true },
  )

  const entries = await s.list('records', { includeContent: true })
  assert.deepEqual(entries[0].content, { value: 'queued' })
  assert.deepEqual(server.serverValue('records/a.json'), { value: 'server' })
})

test('opaque-frame direct storage preserves text, blob, delete, CAS, and subscriptions', async () => {
  const { server } = freshEnv()
  globalThis.indexedDB = { open() { throw new DOMException('denied', 'SecurityError') } }
  const s = await newStorage()

  const observed = recordSubscription((cb) => s.subscribeText('note.txt', cb))
  await s.setText('note.txt', 'hello', { contentType: 'text/markdown' })
  await waitFor(() => observed.values.includes('hello'))
  assert.equal(await s.getText('note.txt'), 'hello')

  const blob = new Blob([new Uint8Array([1, 2, 3])], { type: 'image/png' })
  assert.deepEqual(await s.setBlob('image.bin', blob), { synced: true })
  const loaded = await s.getBlob('image.bin')
  assert.equal(loaded.type, 'image/png')
  assert.deepEqual([...new Uint8Array(await loaded.arrayBuffer())], [1, 2, 3])

  const first = await s.durableWrite('cas.json', { n: 1 }, { ifNoneMatch: true })
  assert.equal(first.durability, 'synced')
  assert.ok(first.version)
  const versioned = await s.getWithVersion('cas.json')
  assert.deepEqual(versioned.value, { n: 1 })
  const second = await s.durableWrite('cas.json', { n: 2 }, { ifMatch: versioned.version })
  assert.equal(second.durability, 'synced')
  assert.ok(second.version)
  await assert.rejects(
    s.durableWrite('cas.json', { n: 3 }, { ifMatch: versioned.version }),
    (error) => error.status === 412,
  )

  assert.deepEqual(await s.remove('note.txt'), { synced: true })
  await waitFor(() => observed.values.at(-1) === null)
  assert.equal(server.serverHas('note.txt'), false)
  observed.unsub()
})

async function renderUseDocument(storage, path, opts) {
  const stateSlots = []
  const refSlots = []
  const memoSlots = []
  const effects = []
  let stateIndex = 0
  let refIndex = 0
  let memoIndex = 0
  const React = {
    useState(init) {
      const i = stateIndex++
      if (!(i in stateSlots)) stateSlots[i] = typeof init === 'function' ? init() : init
      const setState = (next) => {
        stateSlots[i] = typeof next === 'function' ? next(stateSlots[i]) : next
      }
      return [stateSlots[i], setState]
    },
    useRef(init) {
      const i = refIndex++
      if (!(i in refSlots)) refSlots[i] = { current: init }
      return refSlots[i]
    },
    useMemo(factory) {
      const i = memoIndex++
      if (!(i in memoSlots)) memoSlots[i] = factory()
      return memoSlots[i]
    },
    useCallback(fn) { return fn },
    useEffect(fn) { effects.push(fn) },
  }
  const { createUseDocument } = await runtimeExports()
  const useDocument = createUseDocument(storage, React)
  // This is a deterministic hook harness rather than a React component.
  // eslint-disable-next-line react-hooks/rules-of-hooks
  const handle = useDocument(path, opts)
  const cleanups = effects.map((fn) => fn()).filter(Boolean)
  return { handle, state: () => stateSlots[0], cleanup: () => cleanups.forEach((fn) => fn()) }
}

function createRerenderReact() {
  const stateSlots = []
  const refSlots = []
  const callbackSlots = []
  const memoSlots = []
  let stateIndex = 0
  let refIndex = 0
  let callbackIndex = 0
  let memoIndex = 0
  const sameDeps = (a, b) => (
    Array.isArray(a) && Array.isArray(b) &&
    a.length === b.length && a.every((value, index) => Object.is(value, b[index]))
  )
  return {
    beginRender() {
      stateIndex = 0
      refIndex = 0
      callbackIndex = 0
      memoIndex = 0
    },
    useState(init) {
      const i = stateIndex++
      if (!(i in stateSlots)) stateSlots[i] = typeof init === 'function' ? init() : init
      return [stateSlots[i], () => {}]
    },
    useRef(init) {
      const i = refIndex++
      if (!(i in refSlots)) refSlots[i] = { current: init }
      return refSlots[i]
    },
    useCallback(fn, deps) {
      const i = callbackIndex++
      const previous = callbackSlots[i]
      if (previous && sameDeps(previous.deps, deps)) return previous.fn
      callbackSlots[i] = { fn, deps }
      return fn
    },
    useMemo(factory, deps) {
      const i = memoIndex++
      const previous = memoSlots[i]
      if (previous && sameDeps(previous.deps, deps)) return previous.value
      const value = factory()
      memoSlots[i] = { value, deps }
      return value
    },
    useEffect() {},
  }
}

// ── Read-through cache: write/read online, read offline ────────────────────

test('a value written online is readable offline (write-through mirror)', async () => {
  const { server } = freshEnv()
  const s = await newStorage()

  const r = await s.set('note.json', { text: 'hello' })
  assert.deepEqual(r, { synced: true })
  assert.equal(server.serverHas('note.json'), true)

  server.setOnline(false)
  assert.deepEqual(await s.get('note.json'), { text: 'hello' })
})

test('an online get() mirrors the server value so a later offline get() serves it', async () => {
  const { server } = freshEnv()
  const s = await newStorage()
  server.seed('seeded.json', { from: 'server' })

  // First read is online → mirrors into the cache store.
  assert.deepEqual(await s.get('seeded.json'), { from: 'server' })

  server.setOnline(false)
  assert.deepEqual(await s.get('seeded.json'), { from: 'server' })
})

test('a never-fetched path reads null offline (no value claimed it never had)', async () => {
  const { server } = freshEnv()
  const s = await newStorage()
  server.setOnline(false)
  assert.equal(await s.get('unknown.json'), null)
})

test('an offline delete tombstones the mirror so a later offline read returns null', async () => {
  const { server } = freshEnv()
  const s = await newStorage()
  await s.set('gone.json', { v: 1 })       // online write → mirror present

  server.setOnline(false)
  const r = await s.remove('gone.json')
  assert.deepEqual(r, { queued: true })    // delete queued, not yet synced
  // Read-your-writes: the offline read sees the tombstone, not the old value.
  assert.equal(await s.get('gone.json'), null)
})

// ── Outbox: queue while offline, drain on reconnect, in order ──────────────

test('an offline write queues, then drains to the server on reconnect', async () => {
  const { server } = freshEnv()
  const s = await newStorage()
  await s.set('k.json', { v: 'first' })    // online baseline on the server

  server.setOnline(false)
  const r = await s.set('k.json', { v: 'edited offline' })
  assert.deepEqual(r, { queued: true })
  assert.equal(await s.pendingCount(), 1)
  assert.deepEqual(server.serverValue('k.json'), { v: 'first' })  // server untouched

  server.setOnline(true)
  await s._drain()
  assert.equal(await s.pendingCount(), 0)
  assert.deepEqual(server.serverValue('k.json'), { v: 'edited offline' })
})

test('the outbox coalesces to one op per path; the last write wins on drain', async () => {
  const { server } = freshEnv()
  const s = await newStorage()
  server.setOnline(false)

  await s.set('y.json', { n: 'a' })
  await s.set('y.json', { n: 'b' })
  await s.set('y.json', { n: 'c' })
  assert.equal(await s.pendingCount(), 1)   // coalesced, not 3

  server.setOnline(true)
  await s._drain()
  assert.deepEqual(server.serverValue('y.json'), { n: 'c' })  // LWW
})

test('same-path coalescing retains every bounded app conflict intent across reload', async () => {
  const { server } = freshEnv()
  const first = await newStorage('7', { appInstanceId: 'intent-batch' })
  server.seed('shared.json', { remote: [] })
  const baseline = await first.getWithVersion('shared.json')
  server.setOnline(false)

  await first.durableWrite('shared.json', { local: ['a'] }, {
    ifMatch: baseline.version,
    conflictContext: { kind: 'test-intent', value: 'a' },
  })
  await first.durableWrite('shared.json', { local: ['a', 'b'] }, {
    ifMatch: baseline.version,
    conflictContext: { kind: 'test-intent', value: 'b' },
  })
  assert.equal(await first.pendingCount(), 1)
  first._destroy()

  const remounted = await newStorage('7', { appInstanceId: 'intent-batch' })
  const conflicts = []
  remounted.onConflict((conflict) => { conflicts.push(conflict); return false })
  server.seed('shared.json', { remote: ['other-device'] })
  server.setOnline(true)
  await remounted._drain()
  await waitFor(() => conflicts.length === 1)
  assert.deepEqual(conflicts[0].conflictContext, {
    kind: 'mobius-conflict-context-batch',
    version: 1,
    items: [
      { kind: 'test-intent', value: 'a' },
      { kind: 'test-intent', value: 'b' },
    ],
  })
})

test('offline signal batches from separate runtimes do not coalesce', async () => {
  const { server } = freshEnv()
  const first = await newStorage('7')
  const second = await newStorage('7')
  server.setOnline(false)

  await first._queueSignals([{ id: 'first', occurred_at: '2026-07-13T10:00:00Z', name: 'app_ready', payload: {} }])
  await second._queueSignals([{ id: 'second', occurred_at: '2026-07-13T10:00:01Z', name: 'item_created', payload: {} }])
  assert.equal(await first.pendingCount(), 0) // telemetry never changes user-data sync state
  assert.equal(await first._pendingSignalCount(), 2)

  server.setOnline(true)
  await first._drainSignals()
  assert.equal(await first._pendingSignalCount(), 0)
  assert.deepEqual(server.signalEvents.map((event) => event.id), ['first', 'second'])
})

test('signal queues are isolated by immutable app installation identity', async () => {
  const { server } = freshEnv()
  const oldInstall = await newStorage('7', { appInstanceId: 'install-old' })
  const newInstall = await newStorage('7', { appInstanceId: 'install-new' })
  server.setOnline(false)

  await oldInstall._queueSignals([{ id: 'old', occurred_at: '2026-07-13T10:00:00Z', name: 'app_ready', payload: {} }])
  await newInstall._queueSignals([{ id: 'new', occurred_at: '2026-07-13T10:00:01Z', name: 'app_ready', payload: {} }])
  assert.equal(await oldInstall._pendingSignalCount(), 1)
  assert.equal(await newInstall._pendingSignalCount(), 1)

  server.setOnline(true)
  await newInstall._drainSignals()
  assert.deepEqual(server.signalEvents.map((event) => event.id), ['new'])
  assert.equal(await oldInstall._pendingSignalCount(), 1)
})

test('storage queues and caches are isolated by exact installation identity', async () => {
  const { server } = freshEnv()
  const legacy = await newStorage('7')
  const current = await newStorage('7', { appInstanceId: 'install-current' })
  server.setOnline(false)

  await legacy.set('legacy.json', { owner: 'legacy' })
  await current.set('current.json', { owner: 'current' })

  assert.equal(await legacy.pendingCount(), 1)
  assert.equal(await current.pendingCount(), 1)
  assert.equal(await legacy.get('current.json'), null)
  assert.equal(await current.get('legacy.json'), null)
})

test('an old runtime cannot refresh across a rotated storage generation', async () => {
  const { server } = freshEnv()
  let nonce = 'generation-old'
  const storage = await newStorage('7', {
    appInstanceId: 'generation-old',
    getToken: async () => appToken('7', nonce),
  })
  server.setOnline(false)
  await storage.set('wiped.json', { mustNotReturn: true })

  // DELETE /apps/{id}/data rotates the nonce before releasing the server's
  // storage lock. Even if the host can now mint the new token, this old runtime
  // remains bound to its init identity and cannot replay the pre-wipe write.
  nonce = 'generation-new'
  server.setOnline(true)
  await storage._drain()
  assert.equal(server.serverHas('wiped.json'), false)
  assert.equal(await storage.pendingCount(), 1)
})

test('nonce-aware signal runtime ignores ambiguous legacy records after ID reuse', async () => {
  const { server } = freshEnv()
  const legacy = await newStorage('7')
  server.setOnline(false)
  await legacy._queueSignals([{ id: 'legacy', occurred_at: '2026-07-13T10:00:00Z', name: 'app_ready', payload: {} }])

  const replacement = await newStorage('7', { appInstanceId: 'replacement-install' })
  assert.equal(await replacement._pendingSignalCount(), 0)
  server.setOnline(true)
  await replacement._drainSignals()
  assert.deepEqual(server.signalEvents, [])
})

test('a 401 refreshes the app token and retries a storage write once', async () => {
  const { server } = freshEnv()
  const calls = []
  const storage = await newStorage('7', {
    appInstanceId: 'install-one',
    getToken: async (options = {}) => {
      calls.push(options)
      return appToken('7', 'install-one', options.forceRefresh ? 'fresh' : 'stale')
    },
  })
  server.forceWrite('refresh.json', 401)

  assert.deepEqual(await storage.set('refresh.json', { saved: true }), { synced: true })
  assert.ok(calls.some((options) => options.forceRefresh === true))
  assert.deepEqual(server.serverValue('refresh.json'), { saved: true })
})

test('signal rollout 404 is retryable and preserves the durable queue', async () => {
  const { server } = freshEnv()
  const storage = await newStorage('7', { appInstanceId: 'install-one' })
  server.setSignalStatus(404)
  await storage._queueSignals([{ id: 'rollout', occurred_at: '2026-07-13T10:00:00Z', name: 'app_ready', payload: {} }])
  await storage._drainSignals()
  assert.equal(await storage._pendingSignalCount(), 1)
})

test('a forbidden signal batch is poison and does not retry forever', async () => {
  const { server } = freshEnv()
  const storage = await newStorage('7', { appInstanceId: 'install-one' })
  server.setSignalStatus(403)
  await storage._queueSignals([{ id: 'forbidden', occurred_at: '2026-07-13T10:00:00Z', name: 'app_ready', payload: {} }])

  await storage._drainSignals()

  assert.equal(await storage._pendingSignalCount(), 0)
  assert.deepEqual(server.signalEvents, [])
})

test('init reuses one runtime per installation and updates its token broker', async () => {
  const { server } = freshEnv()
  const previousWindow = globalThis.window
  const previousDocument = globalThis.document
  const windowListeners = new Map()
  const documentListeners = new Map()
  const track = (registry, type, cb) => {
    if (!registry.has(type)) registry.set(type, new Set())
    registry.get(type).add(cb)
  }
  const untrack = (registry, type, cb) => registry.get(type)?.delete(cb)
  globalThis.window = {
    location: { origin: 'https://mobius.test' },
    parent: { postMessage() {} },
    addEventListener(type, cb) { track(windowListeners, type, cb) },
    removeEventListener(type, cb) { untrack(windowListeners, type, cb) },
  }
  globalThis.document = {
    visibilityState: 'visible',
    addEventListener(type, cb) { track(documentListeners, type, cb) },
    removeEventListener(type, cb) { untrack(documentListeners, type, cb) },
  }
  try {
    const runtime = await import(`../../../public/mobius-runtime.js?init-once=${Date.now()}`)
    const firstToken = appToken('7', 'install-one', 'first')
    const secondToken = appToken('7', 'install-one', 'second')
    const first = runtime.init({
      appId: '7',
      appInstanceId: 'install-one',
      getToken: async () => firstToken,
    })
    assert.equal(first.runtimeFeatures, runtime.runtimeFeatures)
    assert.equal(first.runtimeFeatures.authoritativeVersionedReads, true)
    assert.equal(first.runtimeFeatures.idleDocument, true)
    assert.equal(Object.isFrozen(first.runtimeFeatures), true)
    const listenerCounts = () => ({
      window: [...windowListeners].map(([type, callbacks]) => [type, callbacks.size]),
      document: [...documentListeners].map(([type, callbacks]) => [type, callbacks.size]),
    })
    const before = listenerCounts()

    const second = runtime.init({
      appId: '7',
      appInstanceId: 'install-one',
      getToken: async () => secondToken,
    })

    assert.equal(second, first)
    assert.deepEqual(listenerCounts(), before)
    await second.storage.set('uses-latest-token.json', { ok: true })
    const write = server.log.find((entry) => entry.method === 'PUT' && entry.url.includes('uses-latest-token.json'))
    assert.equal(write.headers.Authorization, `Bearer ${secondToken}`)
    second.signal._destroy()
    second.storage._destroy()
  } finally {
    globalThis.window = previousWindow
    globalThis.document = previousDocument
  }
})

test('explicit data wipe purges one app runtime state without touching another', async () => {
  const { server } = freshEnv()
  const removed = await newStorage('7', { appInstanceId: 'removed-install' })
  const retained = await newStorage('8', { appInstanceId: 'retained-install' })
  server.seed('records/known.json', { text: 'known' })
  assert.equal((await removed.listWithStatus('records')).complete, true)
  assert.equal((await retained.listWithStatus('records')).complete, true)
  server.setOnline(false)
  await removed.set('note.json', { text: 'remove me' })
  await removed._queueSignals([{ id: 'removed', occurred_at: '2026-07-13T10:00:00Z', name: 'app_ready', payload: {} }])
  await retained.set('note.json', { text: 'keep me' })
  await retained._queueSignals([{ id: 'retained', occurred_at: '2026-07-13T10:00:00Z', name: 'app_ready', payload: {} }])

  const { purgeAppRuntimeData } = await runtimeExports()
  await purgeAppRuntimeData('7')
  assert.equal(await removed.pendingCount(), 0)
  assert.equal(await removed._pendingSignalCount(), 0)
  assert.equal(await retained.pendingCount(), 1)
  assert.equal(await retained._pendingSignalCount(), 1)
  assert.equal((await removed.listWithStatus('records')).complete, false)
  assert.equal((await retained.listWithStatus('records')).complete, true)
})

test('a failing signal endpoint cannot block or dead-letter user storage writes', async () => {
  const { server } = freshEnv()
  const storage = await newStorage('7')
  server.setSignalStatus(503)

  await storage._queueSignals([{ id: 'stuck', occurred_at: '2026-07-13T10:00:00Z', name: 'app_ready', payload: {} }])
  await storage._drainSignals()
  assert.equal(await storage._pendingSignalCount(), 1)

  const result = await storage.set('document.json', { saved: true })
  assert.deepEqual(result, { synced: true })
  assert.deepEqual(server.serverValue('document.json'), { saved: true })
  assert.equal(await storage.pendingCount(), 0)
  assert.equal(await storage._pendingSignalCount(), 1)
})

test('the offline signal queue evicts oldest events at its per-app cap', async () => {
  const { server } = freshEnv()
  const storage = await newStorage('7')
  server.setOnline(false)
  const events = Array.from({ length: 600 }, (_, i) => ({
    id: `signal-${i}`,
    occurred_at: '2026-07-13T10:00:00Z',
    name: 'item_created',
    payload: {},
  }))

  await storage._queueSignals(events)
  assert.equal(await storage._pendingSignalCount(), 500)
})

test('the offline signal queue is bounded by serialized bytes as well as count', async () => {
  const { server } = freshEnv()
  const storage = await newStorage('7')
  server.setOnline(false)
  const events = Array.from({ length: 300 }, (_, i) => ({
    id: `wide-${i}`,
    occurred_at: '2026-07-13T10:00:00Z',
    name: 'error',
    payload: { message: 'x'.repeat(10000) },
  }))

  await storage._queueSignals(events)
  assert.ok(await storage._pendingSignalCount() < 300)
  assert.ok(await storage._pendingSignalCount() > 0)
})

test('the shared signal database has an owner-wide cap across many apps', async () => {
  const { server } = freshEnv()
  server.setOnline(false)
  const storages = await Promise.all(Array.from({ length: 5 }, (_, index) => (
    newStorage(String(index + 1), { appInstanceId: `install-${index + 1}` })
  )))
  for (let appIndex = 0; appIndex < storages.length; appIndex += 1) {
    await storages[appIndex]._queueSignals(Array.from({ length: 500 }, (_, eventIndex) => ({
      id: `${appIndex}-${eventIndex}`,
      occurred_at: '2026-07-13T10:00:00Z',
      name: 'item_created',
      payload: {},
    })))
  }
  const counts = await Promise.all(storages.map((storage) => storage._pendingSignalCount()))
  assert.equal(counts.reduce((sum, count) => sum + count, 0), 2000)
  assert.ok(counts.every((count) => count <= 500))
})

test('a transient failure on the head op stops the drain and preserves order', async () => {
  const { server } = freshEnv()
  const s = await newStorage()
  server.setOnline(false)
  await s.set('a.json', { n: 1 })
  await s.set('b.json', { n: 2 })
  assert.equal(await s.pendingCount(), 2)

  server.setOnline(true)
  server.forceWrite('a.json', 503)          // head op fails transiently
  // _drain() returns its drain promise, so awaiting it fences on the pass
  // FINISHING: drainInner attempts the head op, hits the 503, and breaks
  // (order-preserving). pendingCount stays 2 here, so the drain promise — not a
  // count — is the settle signal.
  await s._drain()
  // Order preserved: b.json must NOT have been sent ahead of the stuck a.json.
  assert.equal(server.log.some((e) => e.method === 'PUT' && e.url.includes('b.json')), false)
  assert.equal(await s.pendingCount(), 2)    // both still queued
  assert.equal(server.serverHas('a.json'), false)
  assert.equal(server.serverHas('b.json'), false)

  // Next drain (no forced failure) flushes both, a before b.
  await s._drain()
  assert.equal(await s.pendingCount(), 0)
  assert.deepEqual(server.serverValue('a.json'), { n: 1 })
  assert.deepEqual(server.serverValue('b.json'), { n: 2 })
})

test('a DELETE that 404s counts as synced (already-absent is the intended end state)', async () => {
  freshEnv()
  const s = await newStorage()
  const r = await s.remove('never-existed.json')
  assert.deepEqual(r, { synced: true })
  assert.equal(await s.pendingCount(), 0)
})

// ── subscribe(): initial value, then on change, with the delivered tie-break ─

test('subscribe() fires the initial value, then again on every set()', async () => {
  const { server } = freshEnv()
  const s = await newStorage()
  server.seed('a.json', { v: 0 })

  const seen = []
  const unsub = s.subscribe('a.json', (v) => seen.push(v))
  await waitFor(() => seen.length >= 1)
  assert.deepEqual(seen, [{ v: 0 }])        // initial

  await s.set('a.json', { v: 1 })
  await waitFor(() => seen.length >= 2)
  assert.deepEqual(seen, [{ v: 0 }, { v: 1 }])

  await s.set('a.json', { v: 2 })
  await waitFor(() => seen.length >= 3)
  assert.deepEqual(seen, [{ v: 0 }, { v: 1 }, { v: 2 }])
  unsub()

  // After unsubscribe, no further fires. notify() runs SYNCHRONOUSLY inside the
  // write (writeLocal notifies before set() resolves), so the awaited set() is
  // itself the fence — a fire to a still-subscribed cb would already have landed
  // by the time it resolves. A buggy unsub that left the cb attached surfaces
  // here with no fixed delay.
  await s.set('a.json', { v: 3 })
  assert.deepEqual(seen, [{ v: 0 }, { v: 1 }, { v: 2 }])
})

test('a save in one open copy of an app reaches the other copies, once', async () => {
  const { server } = freshEnv()
  const [here, there] = [await newStorage(), await newStorage()]
  const seen = []
  const other = []
  const unsub = there.subscribe('a.json', (v) => seen.push(v))
  const stop = (await newStorage('2')).subscribe('a.json', (v) => other.push(v))
  await waitFor(() => seen.length >= 1 && other.length >= 1)
  const reads = () => server.log.filter(entry => entry.method === 'GET').length
  const before = reads()

  await here.set('a.json', { v: 1 })
  await waitFor(() => seen.length >= 2)
  await here.remove('a.json')
  await waitFor(() => seen.length >= 3)
  assert.deepEqual(seen, [null, { v: 1 }, null])
  assert.deepEqual(other, [null], 'another app hears nothing')
  assert.equal(reads(), before, 'the other copies read the shared cache, not the server')
  unsub()
  stop()
  // A copy that closed mid-save must still let its write finish.
  const saving = here.set('b.json', { v: 1 })
  here._destroy()
  await saving
})

test('subscribe() initial fires null on an absent path, then on remove() fires null', async () => {
  freshEnv()
  const s = await newStorage()
  await s.set('r.json', { v: 1 })

  const seen = []
  const unsub = s.subscribe('r.json', (v) => seen.push(v))
  await waitFor(() => seen.length >= 1)
  assert.deepEqual(seen, [{ v: 1 }])

  await s.remove('r.json')
  await waitFor(() => seen.length >= 2)
  assert.deepEqual(seen, [{ v: 1 }, null])  // remove notifies null
  unsub()
})

test('a set() racing a slow initial get() wins the tie-break (notify-last, no stale)', async () => {
  const { server } = freshEnv()
  const s = await newStorage()
  // The server holds an older value the initial get() will (slowly) resolve.
  server.seed('t.json', { stale: true })

  const seen = []
  const unsub = s.subscribe('t.json', (v) => seen.push(v))
  // Fire the set BEFORE awaiting the initial get — it must win.
  await s.set('t.json', { fresh: true })
  // Fence on a path-serialized op, not a fixed delay: get() runs under the same
  // per-path lock as the subscribe's initial get(), so once this resolves that
  // initial get() has fully resolved (delivered or self-suppressed) — exactly
  // the settle the tie-break assertion needs.
  await s.get('t.json')

  // The subscriber must END on the fresh value — the stale initial must never
  // land after the set's notify (the `delivered` flag's whole job).
  assert.deepEqual(seen[seen.length - 1], { fresh: true })
  const staleAfterFresh =
    seen.findIndex((v) => v && v.stale) > seen.findIndex((v) => v && v.fresh) &&
    seen.findIndex((v) => v && v.fresh) !== -1
  assert.equal(staleAfterFresh, false)
  unsub()
})

test('one throwing subscriber does not break delivery to the others', async () => {
  freshEnv()
  const s = await newStorage()
  const good = []
  const unsubBad = s.subscribe('s.json', () => { throw new Error('listener boom') })
  const unsubGood = s.subscribe('s.json', (v) => good.push(v))
  await waitFor(() => good.length >= 1)
  await s.set('s.json', { ok: true })
  await waitFor(() => good.length >= 2)
  // The good subscriber still got both its initial (null) and the set value.
  assert.deepEqual(good, [null, { ok: true }])
  unsubBad()
  unsubGood()
})

// ── drainInner poison-op: dead-letter + reconcile the mirror ───────────────

test('a 4xx-poison write is dropped AND the mirror reconciles to the server value', async () => {
  const { server } = freshEnv()
  const s = await newStorage()
  server.seed('p.json', { server: 'truth' })
  await s.get('p.json')                     // prime the mirror online

  const seen = []
  const unsub = s.subscribe('p.json', (v) => seen.push(v))
  await waitFor(() => seen.length >= 1)
  assert.deepEqual(seen, [{ server: 'truth' }])

  server.forceWrite('p.json', 422)          // the next PUT is poison (fatal 4xx)
  await assert.rejects(s.set('p.json', { client: 'bad' }), { code: 'dead_letter', status: 422 })
  // Wait on the reconcile END-STATE: the dead-letter must drop the pending op
  // AND the subscriber must observe the optimistic value then the reconcile
  // back to the server value (3 notifies total). Polling both conditions is
  // deterministic where a fixed tick(20) raced the scheduled reconcile.
  await waitFor(async () =>
    (await s.pendingCount()) === 0 &&
    seen.length >= 3 &&
    JSON.stringify(seen[seen.length - 1]) === JSON.stringify({ server: 'truth' })
  )

  // The poison op is dropped (not stuck retrying forever).
  assert.equal(await s.pendingCount(), 0)
  // The server NEVER accepted the bad write.
  assert.deepEqual(server.serverValue('p.json'), { server: 'truth' })
  // The optimistic mirror is reconciled back to the authoritative server value,
  // and the subscriber observed the optimistic value then the reconcile.
  assert.deepEqual(seen[0], { server: 'truth' })   // initial
  assert.deepEqual(seen[1], { client: 'bad' })     // optimistic (read-your-writes)
  assert.deepEqual(seen[seen.length - 1], { server: 'truth' })  // reconciled
  unsub()

  // And an offline read now serves the reconciled (server) value, not the
  // refused optimistic one.
  server.setOnline(false)
  assert.deepEqual(await s.get('p.json'), { server: 'truth' })
})

test('a poison write does not head-of-line-block a later good write for another path', async () => {
  const { server } = freshEnv()
  const s = await newStorage()
  server.setOnline(false)
  await s.set('poison.json', { bad: true })
  await s.set('good.json', { ok: true })
  assert.equal(await s.pendingCount(), 2)

  server.setOnline(true)
  server.forceWrite('poison.json', 422)     // first op is poison
  await s._drain()

  // The poison op is dead-lettered; the good op still drains (kept draining
  // past the dropped op rather than wedging the queue).
  assert.equal(await s.pendingCount(), 0)
  assert.equal(server.serverHas('poison.json'), false)
  assert.deepEqual(server.serverValue('good.json'), { ok: true })
})

// ── withPathLock: per-path serialization (no interleave) ───────────────────

test('two concurrent set()s on one path serialize; the mirror ends at the last call', async () => {
  const { server } = freshEnv()
  const s = await newStorage()
  // Fire both WITHOUT awaiting between them — withPathLock must order them.
  const p1 = s.set('x.json', { n: 1 })
  const p2 = s.set('x.json', { n: 2 })
  await Promise.all([p1, p2])
  await waitFor(async () => (await s.pendingCount()) === 0)

  server.setOnline(false)
  assert.deepEqual(await s.get('x.json'), { n: 2 })   // last call wins the mirror
  server.setOnline(true)
  assert.deepEqual(server.serverValue('x.json'), { n: 2 })
})

test('a get() interleaved with two writes never strands the mirror on a mid value', async () => {
  const { server } = freshEnv()
  const s = await newStorage()
  server.seed('m.json', { n: 0 })
  // Issue read-write-read-write all unawaited; the per-path chain orders them so
  // the final mirror is the last write, not a read's late cache-write.
  const ops = [
    s.get('m.json'),
    s.set('m.json', { n: 1 }),
    s.get('m.json'),
    s.set('m.json', { n: 2 }),
  ]
  await Promise.all(ops)
  await waitFor(async () => (await s.pendingCount()) === 0)
  server.setOnline(false)
  assert.deepEqual(await s.get('m.json'), { n: 2 })
})

// ── Typed reads: a wrong-kind read fails loud, not silently corrupt ────────

test('reading a json path with getText() throws a clear typed error', async () => {
  freshEnv()
  const s = await newStorage()
  await s.set('j.json', { a: 1 })
  await assert.rejects(() => s.getText('j.json'), /holds json|read it with get\(\)/)
})

// ── Logout: deleting the shared DB purges the read-through cache mirror ─────

test('deleting the mobius-outbox DB (logout) purges the cache mirror too', async () => {
  const { server } = freshEnv()
  const s = await newStorage()
  await s.set('cached.json', { v: 1 })      // populates BOTH outbox-drained + cache store
  server.setOnline(false)
  assert.deepEqual(await s.get('cached.json'), { v: 1 })  // mirror present
  server.setOnline(true)

  // Mirror client.js delOutboxDb(): deleteDatabase on the shared DB.
  await new Promise((resolve) => {
    const req = indexedDB.deleteDatabase('mobius-outbox')
    req.onsuccess = req.onerror = req.onblocked = () => resolve()
  })

  // A fresh runtime (post-logout) reads offline → the mirror is gone (null),
  // proving the cache store rode the same DB and was purged, not just the outbox.
  const s2 = await newStorage()
  server.setOnline(false)
  assert.equal(await s2.get('cached.json'), null)
})


// Holds the drain on an earlier write so a second set() on note.json replaces
// the first before either is sent; `release(offline)` lets the drain go on.
async function supersededWhileDraining(s, server) {
  let release
  const held = new Promise((resolve) => { release = resolve })
  let gateSent = false
  const serverFetch = globalThis.fetch
  globalThis.fetch = async (url, init) => {
    if (init?.method === 'PUT' && String(url).endsWith('/gate.json')) {
      gateSent = true
      await held
    }
    return serverFetch(url, init)
  }
  const gate = s.set('gate.json', { gate: true }).catch(() => {})
  await waitFor(() => gateSent)
  const first = s.set('note.json', { n: 1 })
  const second = s.set('note.json', { n: 2 })
  await s.get('note.json')            // ordered after both local writes
  return {
    first,
    second,
    async release(offline) {
      if (offline) server.setOnline(false)
      release()
      await gate
    },
  }
}

test('a replaced write that is still queued is not reported as synced', async () => {
  const { server } = freshEnv()
  const s = await newStorage()
  const run = await supersededWhileDraining(s, server)
  await run.release(true)
  assert.deepEqual(await run.first, { queued: true })
  assert.deepEqual(await run.second, { queued: true })
})

test('a replaced write whose replacement is refused is not reported as synced', async () => {
  const { server } = freshEnv()
  const s = await newStorage()
  server.forceWrite('note.json', 403)
  const run = await supersededWhileDraining(s, server)
  await run.release(false)
  assert.deepEqual(await run.first, { queued: true })
  await assert.rejects(run.second, { code: 'dead_letter', status: 403 })
  assert.equal(server.serverHas('note.json'), false)
})

function denyIndexedDb() {
  globalThis.indexedDB = {
    open() { throw new DOMException('denied', 'SecurityError') },
  }
}

test('without IndexedDB or a bridge, a refused write carries the refusal code and status', async () => {
  const { server } = freshEnv()
  denyIndexedDb()
  const s = await newStorage()
  server.seed('kept.json', { kept: true })
  server.forceWrite('kept.json', 403)
  await assert.rejects(s.remove('kept.json'), { code: 'dead_letter', status: 403 })
  server.forceWrite('large.json', 413)
  await assert.rejects(s.set('large.json', { too: 'large' }), { code: 'dead_letter', status: 413 })
  assert.deepEqual(server.serverValue('kept.json'), { kept: true })
})

test('without IndexedDB or a bridge, a network failure is not reported as a refusal', async () => {
  freshEnv()
  denyIndexedDb()
  const s = await newStorage()
  globalThis.fetch = async () => { throw new TypeError('Failed to fetch') }
  await assert.rejects(s.remove('note.json'), (err) => err instanceof TypeError && err.code === undefined)
})

test('set() and remove() reject when the server refuses the write', async () => {
  const { server } = freshEnv()
  const s = await newStorage()
  const { DurableWriteError } = await runtimeExports()
  server.seed('kept.json', { kept: true })

  server.forceWrite('large.json', 413)
  await assert.rejects(s.set('large.json', { too: 'large' }), (err) =>
    err instanceof DurableWriteError && err.code === 'dead_letter' && err.status === 413)
  server.forceWrite('kept.json', 403)
  await assert.rejects(s.remove('kept.json'), (err) =>
    err instanceof DurableWriteError && err.code === 'dead_letter' && err.status === 403)
  assert.equal(await s.pendingCount(), 0)
  assert.deepEqual(server.serverValue('kept.json'), { kept: true })
})

test('a cancelled save waiting behind another edit cannot supersede the queued value', async () => {
  const { server } = freshEnv()
  const s = await newStorage()
  server.setOnline(false)
  const controller = new AbortController()
  const first = s.durableWrite('note.json', { n: 1 })
  const second = s.durableWrite('note.json', { n: 2 }, { signal: controller.signal })
  controller.abort()
  await assert.rejects(second, { name: 'AbortError' })
  assert.equal((await first).durability, 'queued')
  assert.deepEqual(await s.get('note.json'), { n: 1 })
  server.setOnline(true)
  await s._drain()
  assert.deepEqual(server.serverValue('note.json'), { n: 1 })
})

test('a cancelled save does not dispatch after waiting for storage availability', async () => {
  const { server } = freshEnv()
  const controller = new AbortController()
  globalThis.indexedDB = {
    open() {
      controller.abort()
      throw new DOMException('unavailable', 'InvalidStateError')
    },
  }
  const s = await newStorage()
  const write = s.durableWrite('cancelled.json', { n: 1 }, { signal: controller.signal })
  await assert.rejects(write, { name: 'AbortError' })
  assert.equal(server.serverHas('cancelled.json'), false)
})

test('durableWrite resolves synced only after an accepted server write', async () => {
  const { server } = freshEnv()
  const s = await newStorage()

  const r = await s.durableWrite('durable.json', { ok: true })
  assert.equal(r.durability, 'synced')
  assert.equal(r.path, 'durable.json')
  assert.equal(typeof r.writeId, 'string')
  assert.deepEqual(server.serverValue('durable.json'), { ok: true })
})

test('durableWrite resolves queued when the write is durably outboxed offline', async () => {
  const { server } = freshEnv()
  const s = await newStorage()
  server.setOnline(false)

  const r = await s.durableWrite('queued.json', { offline: true })
  assert.equal(r.durability, 'queued')
  assert.equal(await s.pendingCount(), 1)
  assert.equal(server.serverHas('queued.json'), false)
})

test('durableWrite rejects with DurableWriteError on fatal dead-letter status', async () => {
  const { server } = freshEnv()
  const s = await newStorage()
  const { DurableWriteError } = await runtimeExports()

  server.forceWrite('refused.json', 413)
  await assert.rejects(
    () => s.durableWrite('refused.json', { bad: true }),
    (err) => err instanceof DurableWriteError &&
      err.code === 'dead_letter' &&
      err.status === 413 &&
      err.path === 'refused.json' &&
      err.retryable === false,
  )
  assert.equal(await s.pendingCount(), 0)
})

test('412 CAS conflict is retryable and does not emit dead-letter', async () => {
  const { server } = freshEnv()
  const s = await newStorage()
  const { DurableWriteError } = await runtimeExports()
  const deadLetters = []
  const conflicts = []
  const unsub = s.onDeadLetter((dl) => deadLetters.push(dl))
  const unsubConflict = s.onConflict((conflict) => conflicts.push(conflict))

  server.forceWrite('conflict.json', 412)
  await assert.rejects(
    () => s.durableWrite('conflict.json', { stale: true }, { ifMatch: '"old"' }),
    (err) => err instanceof DurableWriteError &&
      err.code === 'conflict' &&
      err.status === 412 &&
      err.retryable === true,
  )
  await waitFor(async () => (await s.pendingCount()) === 0)
  assert.equal(await s.pendingCount(), 0)
  assert.deepEqual(deadLetters, [])
  assert.equal(conflicts.length, 1)
  assert.equal(conflicts[0].path, 'conflict.json')
  assert.deepEqual(conflicts[0].refusedValue, { stale: true })
  unsub()
  unsubConflict()
})

test('an offline CAS conflict is replayed to the app and restores the authoritative mirror', async () => {
  const { server } = freshEnv()
  const s = await newStorage()
  server.seed('shared.json', { remote: 1 })
  const first = await s.getWithVersion('shared.json')

  server.setOnline(false)
  const queued = await s.durableWrite('shared.json', { mine: 1 }, { ifMatch: first.version })
  assert.equal(queued.durability, 'queued')
  server.seed('shared.json', { remote: 2 })

  const conflicts = []
  s.onConflict((conflict) => conflicts.push(conflict))
  server.setOnline(true)
  await s._drain()
  await waitFor(() => conflicts.length === 1)

  assert.deepEqual(conflicts[0].refusedValue, { mine: 1 })
  assert.deepEqual(server.serverValue('shared.json'), { remote: 2 })
  assert.deepEqual(await s.get('shared.json'), { remote: 2 })
  assert.equal(await s.pendingCount(), 0)
})

test('an async conflict listener must finish successfully before the outcome is consumed', async () => {
  const { server } = freshEnv()
  const s = await newStorage()
  server.seed('shared.json', { remote: 1 })
  const first = await s.getWithVersion('shared.json')
  server.setOnline(false)
  await s.durableWrite('shared.json', { mine: 1 }, {
    ifMatch: first.version,
    conflictContext: { kind: 'test-intent', field: 'mine' },
  })
  server.seed('shared.json', { remote: 2 })

  const detach = s.onConflict(async () => false)
  server.setOnline(true)
  await s._drain()
  await new Promise((resolve) => setTimeout(resolve, 20))
  detach()

  const replay = []
  s.onConflict((conflict) => { replay.push(conflict); return false })
  await waitFor(() => replay.length === 1)
  assert.equal(replay[0].path, 'shared.json')
  assert.deepEqual(replay[0].conflictContext, { kind: 'test-intent', field: 'mine' })
})

test('a conflict listener that only observes and returns undefined does not consume the outcome', async () => {
  const { server } = freshEnv()
  const s = await newStorage()
  const observed = []
  const detach = s.onConflict((conflict) => { observed.push(conflict) })
  server.forceWrite('undefined-listener.json', 412)
  await assert.rejects(() => s.durableWrite(
    'undefined-listener.json', { mine: true }, { ifMatch: '"old"' },
  ))
  await waitFor(() => observed.length === 1)
  detach()

  const replayed = []
  s.onConflict((conflict) => { replayed.push(conflict); return false })
  await waitFor(() => replayed.length === 1)
  assert.equal(replayed[0].path, 'undefined-listener.json')
})

test('more than 200 unhandled conflicts remain durable for replay', async () => {
  const { server } = freshEnv()
  const s = await newStorage()
  const detach = s.onConflict(() => false)
  for (let index = 0; index < 205; index += 1) {
    const path = `many-conflicts/${index}.json`
    server.forceWrite(path, 412)
    await assert.rejects(() => s.durableWrite(path, { index }, { ifMatch: '"old"' }))
  }
  detach()

  const replayed = new Set()
  const remounted = await newStorage()
  remounted.onConflict((conflict) => { replayed.add(conflict.path); return false })
  await waitFor(() => replayed.size === 205)
  assert.equal(replayed.has('many-conflicts/0.json'), true)
  assert.equal(replayed.has('many-conflicts/204.json'), true)
})

test('conflict context size counts JSON bytes, including multibyte values', async () => {
  const { server } = freshEnv()
  const s = await newStorage()
  server.setOnline(false)
  const exact = 'é'.repeat(32_767) // two bytes each, plus the JSON quotes
  await s.durableWrite('exact.json', { n: 1 }, { conflictContext: exact })
  await assert.rejects(
    s.durableWrite('over.json', { n: 2 }, { conflictContext: exact + 'a' }),
    /64 KiB/,
  )
  assert.equal(await s.pendingCount(), 1)
  assert.equal(await s.get('over.json'), null)
})

test('coalescing keeps separate writes when only the UTF-8 batch exceeds 64 KiB', async () => {
  const { server } = freshEnv()
  const s = await newStorage()
  server.setOnline(false)
  for (const n of [1, 2]) {
    await s.durableWrite('notes.json', { n }, {
      conflictContext: { n, text: '🌍'.repeat(8_200) },
    })
  }
  assert.equal(await s.pendingCount(), 2)
  assert.deepEqual(await s.get('notes.json'), { n: 2 })
})

test('oversized combined conflict context retains separate writes and the newest refusal', async () => {
  const { server } = freshEnv()
  const s = await newStorage()
  server.seed('overflow.json', { remote: 1 })
  const baseline = await s.getWithVersion('overflow.json')
  server.setOnline(false)
  await s.durableWrite('overflow.json', { offline: 1 }, {
    ifMatch: baseline.version,
    conflictContext: { kind: 'large-intent', order: 1, payload: 'a'.repeat(35_000) },
  })
  await s.durableWrite('overflow.json', { offline: 2 }, {
    ifMatch: baseline.version,
    conflictContext: { kind: 'large-intent', order: 2, payload: 'b'.repeat(35_000) },
  })
  assert.equal(await s.pendingCount(), 2)

  const conflicts = []
  s.onConflict((conflict) => { conflicts.push(conflict); return false })
  server.setOnline(true)
  await s._drain()
  await waitFor(() => conflicts.length === 1)
  assert.deepEqual(server.serverValue('overflow.json'), { offline: 1 })
  assert.deepEqual(conflicts[0].refusedValue, { offline: 2 })
  assert.equal(conflicts[0].conflictContext.order, 2)

  const replayed = []
  const remounted = await newStorage()
  remounted.onConflict((conflict) => { replayed.push(conflict); return false })
  await waitFor(() => replayed.length === 1)
  assert.equal(replayed[0].conflictContext.order, 2)
})

test('an opaque frame pulls unacknowledged host conflicts when its listener remounts', async () => {
  freshEnv()
  globalThis.indexedDB = {
    open() { throw new DOMException('denied', 'SecurityError') },
  }
  const pending = [{
    path: 'shared.json', writeId: 'host-conflict-1', status: 412,
    refusedValue: { mine: true }, conflictContext: { kind: 'test-intent' },
  }]
  const calls = []
  globalThis.window.__mobiusStorageBridgeCall = async (method, args) => {
    calls.push([method, ...args])
    if (method === 'listConflicts') return pending
    if (method === 'ackConflict') return true
    throw new Error(`unexpected bridge method ${method}`)
  }
  try {
    const frame = await newStorage('7')
    const seen = []
    frame.onConflict((conflict) => { seen.push(conflict); return false })
    await waitFor(() => seen.length === 1)
    assert.equal(seen[0].writeId, 'host-conflict-1')
    assert.equal(calls.some(([method]) => method === 'listConflicts'), true)
    assert.equal(calls.some(([method]) => method === 'ackConflict'), false)
  } finally {
    delete globalThis.window.__mobiusStorageBridgeCall
  }
})

// ── Compare-and-swap: getWithVersion + conditional durableWrite ────────────

test('getWithVersion returns the value AND its server version (ETag)', async () => {
  const { server } = freshEnv()
  const s = await newStorage()
  server.seed('index.json', [{ id: 'a' }])

  const { value, version } = await s.getWithVersion('index.json')
  assert.deepEqual(value, [{ id: 'a' }])
  assert.equal(typeof version, 'string')
  assert.ok(version.length > 0)               // the ETag the server handed back

  // The versioned read opted in with X-Mobius-Version:1 (that's what makes the
  // server echo the ETag) — a plain get() must NOT, so it stays a cheap read.
  const vget = server.log.filter((e) => e.method === 'GET' && e.url.includes('index.json')).pop()
  assert.equal(vget.headers['X-Mobius-Version'], '1')
})

test('online getWithVersion pairs the server value with its version, not a queued overlay', async () => {
  const { server } = freshEnv()
  const s = await newStorage()
  server.seed('shared.json', { remote: 1 })

  const baseline = await s.getWithVersion('shared.json')
  server.setOnline(false)
  assert.equal((await s.durableWrite('shared.json', { local: 1 }, {
    ifMatch: baseline.version,
  })).durability, 'queued')

  // Another writer advances the server while this device still has its queued
  // overlay. A versioned online read is a CAS base: its value and ETag must
  // describe the same authoritative server document.
  server.seed('shared.json', { remote: 2 })
  server.setOnline(true)
  const current = await s.getWithVersion('shared.json')

  assert.deepEqual(current.value, { remote: 2 })
  assert.notEqual(current.version, baseline.version)
  assert.equal(await s.pendingCount(), 1)
})

test('a versioned read before drain does not overwrite the queued value or its confirmation', async () => {
  const { server } = freshEnv()
  const s = await newStorage()
  const path = 'draft.json'
  server.seed(path, { n: 1 })
  const before = await s.getWithVersion(path)
  server.setOnline(false)
  const write = await s.durableWrite(path, { n: 2 }, { ifMatch: before.version })
  assert.equal(write.durability, 'queued')

  server.setOnline(true)
  assert.deepEqual((await s.getWithVersion(path)).value, { n: 1 })
  await s._drain()
  assert.equal(await s.pendingCount(), 0)
  assert.deepEqual(server.serverValue(path), { n: 2 })
  server.setOnline(false)
  const local = await s.getWithVersion(path)
  assert.deepEqual(local.value, { n: 2 })
  server.setOnline(true)
  assert.equal(local.version, (await s.getWithVersion(path)).version)
  assert.ok(local.version)
})

test('draining a delete during a versioned read cannot resurrect the old value offline', async t => {
  const { server } = freshEnv()
  const s = await newStorage()
  const path = 'removed.json'
  server.seed(path, { n: 1 })
  await s.getWithVersion(path)
  server.setOnline(false)
  await s.remove(path)
  server.setOnline(true)
  const fetch = globalThis.fetch
  t.after(() => { globalThis.fetch = fetch })
  globalThis.fetch = async (url, opts) => {
    const response = await fetch(url, opts)
    if ((opts?.method || 'GET') === 'GET') await s._drain()
    return response
  }
  assert.deepEqual((await s.getWithVersion(path)).value, { n: 1 })
  assert.equal(await s.pendingCount(), 0)
  server.setOnline(false)
  assert.equal(await s.get(path), null)
})

test('a reconnect blob probe cannot undo a pending deletion after drain', async () => {
  const { server } = freshEnv()
  const s = await newStorage()
  const path = 'attachment.bin'
  await s.setBlob(path, new Blob(['before']))
  server.setOnline(false)
  await s.remove(path)
  server.setOnline(true)
  assert.equal(await s.getBlob(path), null)
  await s._drain()
  assert.equal(await s.pendingCount(), 0)
  server.setOnline(false)
  assert.equal(await s.getBlob(path), null)
})

test('getWithVersion bypasses a plain-read HTTP cache before CAS', async () => {
  const { server } = freshEnv()
  const s = await newStorage()
  server.seed('large-state.json', { pattern: [1, 0, 1] })

  // Beat Machine first performs an ordinary load. For a streamed file,
  // Chromium can cache that response under a transport ETag which the storage
  // route will not accept as an If-Match version. The later versioned read must
  // bypass the HTTP cache and obtain the storage route's CAS token.
  assert.deepEqual(await s.get('large-state.json'), { pattern: [1, 0, 1] })
  const loaded = await s.getWithVersion('large-state.json')
  assert.ok(loaded.version)

  const versionedGet = server.log.filter((request) =>
    request.method === 'GET' &&
    request.url.includes('large-state.json') &&
    request.headers['X-Mobius-Version'] === '1'
  ).at(-1)
  assert.equal(versionedGet.cache, 'no-store')

  const saved = await s.durableWrite(
    'large-state.json',
    { pattern: [1, 1, 1] },
    { ifMatch: loaded.version },
  )
  assert.equal(saved.durability, 'synced')
  assert.deepEqual(server.serverValue('large-state.json'), { pattern: [1, 1, 1] })
})

for (const read of ['versioned read', 'background revalidation']) {
  test(read + ' drops the offline version after a server deletion', async () => {
    const { server } = freshEnv()
    const s = await newStorage()
    const path = 'gone.json'
    server.seed(path, { n: 1 })
    assert.ok((await s.getWithVersion(path)).version)
    await server.fetch('/api/storage/apps/1/' + path, { method: 'DELETE' })
    if (read === 'versioned read') {
      assert.equal((await s.getWithVersion(path)).value, null)
    } else {
      assert.deepEqual(await s.get(path), { n: 1 })
      await waitFor(() => server.log.filter(r => r.method === 'GET' && r.url.endsWith(path)).length === 2)
    }
    server.setOnline(false)
    // The path lock queues this behind any scheduled revalidation.
    const cached = await s.getWithVersion(path)
    assert.equal(cached.value, null)
    assert.equal(cached.version, null)
  })
}

test('background revalidation drops the version of a deleted JSON null', async () => {
  const { server } = freshEnv()
  const s = await newStorage()
  const path = 'empty.json'
  server.seed(path, null)
  const held = await s.getWithVersion(path)
  assert.equal(held.value, null)
  assert.ok(held.version)
  await server.fetch('/api/storage/apps/1/' + path, { method: 'DELETE' })
  // The decoded value is null both before and after the deletion.
  assert.equal(await s.get(path), null)
  await waitFor(() => server.log.filter(r => r.method === 'GET' && r.url.endsWith(path)).length === 2)
  server.setOnline(false)
  const cached = await s.getWithVersion(path)
  assert.equal(cached.value, null)
  assert.equal(cached.version, null)
})

test('a changed listing body cannot inherit the prior offline version', async () => {
  const { server } = freshEnv()
  const s = await newStorage()
  server.seed('docs/a.json', { n: 1 })
  server.seed('docs/b.json', { n: 1 })
  const before = await s.getWithVersion('docs/a.json')
  const same = await s.getWithVersion('docs/b.json')
  assert.ok(before.version && same.version)
  server.seed('docs/a.json', { n: 2 })
  await s.listWithStatus('docs', { includeContent: true })
  server.setOnline(false)
  const updated = await s.getWithVersion('docs/a.json')
  assert.deepEqual(updated.value, { n: 2 })
  assert.equal(updated.version, null)
  assert.equal((await s.getWithVersion('docs/b.json')).version, same.version)
})

test('getWithVersion retains its ETag for an offline CAS write and reconnect drain', async () => {
  const { server } = freshEnv()
  const s = await newStorage()
  server.seed('session.json', { sets: 3 })
  const online = await s.getWithVersion('session.json')
  assert.ok(online.version)

  server.setOnline(false)
  const cached = await s.getWithVersion('session.json')
  assert.deepEqual(cached.value, { sets: 3 })
  assert.equal(cached.version, online.version)
  assert.equal(cached.offline, true)
  const queued = await s.durableWrite('session.json', { sets: 4 }, {
    kind: 'json', ifMatch: cached.version,
  })
  assert.equal(queued.durability, 'queued')

  server.setOnline(true)
  await s._drain()
  assert.deepEqual(server.serverValue('session.json'), { sets: 4 })
  assert.equal(await s.pendingCount(), 0)
})

// An offline edit guarded by getWithVersion() needs the version of the mirrored
// value. Without it the edit goes out as create-only and the server refuses it
// as if someone else had changed the file.
async function editOffline(s, path, value) {
  const { version, offline } = await s.getWithVersion(path)
  assert.equal(offline, true)
  return s.durableWrite(path, value, version ? { ifMatch: version } : { ifNoneMatch: true })
}

test('an offline edit after only a first plain read is accepted on reconnect', async () => {
  for (const [path, seeded, edited, kind, read] of [
    ['note.json', { n: 1 }, { n: 2 }, 'json', 'get'],
    ['note.txt', 'one', 'two', 'text', 'getText'],
    ['note.bin', new Blob(['one']), new Blob(['two']), 'blob', 'getBlob'],
  ]) {
    const { server } = freshEnv()
    const s = await newStorage()
    server.seed(path, seeded, kind)
    const conflicts = []
    s.onConflict((conflict) => { conflicts.push(conflict); return true })
    await s[read](path)

    server.setOnline(false)
    const { version } = await s.getWithVersion(path, kind)
    assert.ok(version)
    await s.durableWrite(path, edited, { ifMatch: version, kind })
    server.setOnline(true)
    await s._drain()
    assert.equal(await s.pendingCount(), 0)
    assert.deepEqual(server.serverValue(path), edited)
    assert.deepEqual(conflicts, [])
  }
})

test('an offline edit after a refused write was repaired is accepted on reconnect', async () => {
  for (const refuse of ['conflict', 'rejected']) {
    const { server } = freshEnv()
    const s = await newStorage()
    server.seed('note.json', { n: 1 })
    const conflicts = []
    s.onConflict((conflict) => { conflicts.push(conflict); return true })
    const { version } = await s.getWithVersion('note.json')
    server.seed('note.json', { n: 'remote' })
    if (refuse === 'rejected') server.forceWrite('note.json', 422)
    await assert.rejects(s.durableWrite('note.json', { n: 2 }, { ifMatch: version }))
    const before = conflicts.length

    server.setOnline(false)
    assert.deepEqual(await s.get('note.json'), { n: 'remote' })
    await editOffline(s, 'note.json', { n: 3 })
    server.setOnline(true)
    await s._drain()
    assert.deepEqual(server.serverValue('note.json'), { n: 3 }, refuse)
    assert.equal(conflicts.length, before, refuse)
  }
})

test('undoing an offline delete restores the file without a conflict', async () => {
  const { server } = freshEnv()
  const s = await newStorage()
  server.seed('note.json', { n: 1 })
  const conflicts = []
  s.onConflict((conflict) => { conflicts.push(conflict); return true })
  await s.getWithVersion('note.json')

  server.setOnline(false)
  await s.remove('note.json')
  assert.equal((await s.getWithVersion('note.json')).value, null)
  await editOffline(s, 'note.json', { n: 1 })
  server.setOnline(true)
  await s._drain()
  assert.deepEqual(server.serverValue('note.json'), { n: 1 })
  assert.deepEqual(conflicts, [])
})

test('an offline undo works whether or not a delete that failed reached the server', async t => {
  for (const reached of [true, false]) {
    const { server } = freshEnv()
    const s = await newStorage()
    server.seed('note.json', { n: 1 })
    const conflicts = []
    s.onConflict((conflict) => { conflicts.push(conflict); return true })
    await s.getWithVersion('note.json')
    const fetch = globalThis.fetch
    t.after(() => { globalThis.fetch = fetch })
    globalThis.fetch = async (url, opts) => {
      if (opts?.method !== 'DELETE') return fetch(url, opts)
      if (reached) await fetch(url, opts)
      throw new TypeError('Failed to fetch')
    }
    assert.deepEqual(await s.remove('note.json'), { queued: true })
    assert.equal(server.serverHas('note.json'), !reached)

    server.setOnline(false)
    await editOffline(s, 'note.json', { n: 1 })
    await editOffline(s, 'note.json', { n: 2 })
    server.setOnline(true)
    await s._drain()
    assert.equal(await s.pendingCount(), 0)
    assert.deepEqual(server.serverValue('note.json'), { n: 2 })
    assert.deepEqual(conflicts, [])
  }
})

test('an offline edit still conflicts when the file was deleted elsewhere meanwhile', async () => {
  const { server } = freshEnv()
  const s = await newStorage()
  server.seed('note.json', { n: 1 })
  const conflicts = []
  s.onConflict((conflict) => { conflicts.push(conflict); return true })
  await s.getWithVersion('note.json')
  server.setOnline(false)
  await editOffline(s, 'note.json', { n: 2 })
  server.setOnline(true)
  await globalThis.fetch('/api/storage/apps/1/note.json', { method: 'DELETE' })
  await s._drain()
  await waitFor(() => conflicts.length === 1)
  assert.equal(server.serverHas('note.json'), false)
})

test('an offline undo still conflicts when the file changed elsewhere meanwhile', async () => {
  const { server } = freshEnv()
  const s = await newStorage()
  server.seed('note.json', { n: 1 })
  const conflicts = []
  s.onConflict((conflict) => { conflicts.push(conflict); return true })
  await s.getWithVersion('note.json')
  server.setOnline(false)
  await s.remove('note.json')
  await editOffline(s, 'note.json', { n: 1 })
  server.seed('note.json', { n: 'remote' })
  server.setOnline(true)
  await s._drain()
  await waitFor(() => conflicts.length === 1)
  assert.deepEqual(server.serverValue('note.json'), { n: 'remote' })
})

test('a file found removed elsewhere can be re-created offline', async () => {
  for (const reread of ['get', 'getWithVersion']) {
    const { server } = freshEnv()
    const s = await newStorage()
    server.seed('note.json', { n: 1 })
    await s.getWithVersion('note.json')
    await globalThis.fetch('/api/storage/apps/1/note.json', { method: 'DELETE' })
    await s[reread]('note.json')
    await waitFor(async () => (await s.get('note.json')) === null)

    server.setOnline(false)
    await editOffline(s, 'note.json', { n: 2 })
    server.setOnline(true)
    await s._drain()
    assert.deepEqual(server.serverValue('note.json'), { n: 2 }, reread)
  }
})

test('a confirmed delete forgets the version, so an offline re-create stays create-only', async () => {
  const { server } = freshEnv()
  const s = await newStorage()
  server.seed('note.json', { n: 1 })
  await s.getWithVersion('note.json')
  await s.remove('note.json')
  assert.equal(server.serverHas('note.json'), false)
  server.setOnline(false)
  const { version } = await s.getWithVersion('note.json')
  assert.equal(version, null)
  await editOffline(s, 'note.json', { n: 2 })
  server.setOnline(true)
  await s._drain()
  assert.deepEqual(server.serverValue('note.json'), { n: 2 })
})

test('durableWrite({ifMatch}) sends If-Match and succeeds when the version matches', async () => {
  const { server } = freshEnv()
  const s = await newStorage()
  server.seed('doc.json', { n: 0 })

  const { version } = await s.getWithVersion('doc.json')
  const r = await s.durableWrite('doc.json', { n: 1 }, { ifMatch: version })

  assert.equal(r.durability, 'synced')
  assert.deepEqual(server.serverValue('doc.json'), { n: 1 })
  // The conditional write carried the held version as an If-Match precondition.
  const put = server.log.filter((e) => e.method === 'PUT' && e.url.includes('doc.json')).pop()
  assert.equal(put.headers['If-Match'], version)
  // ...and the accepted write returns the NEW version for the next CAS round.
  assert.equal(typeof r.version, 'string')
  assert.notEqual(r.version, version)
})

test('CAS canonicalizes a proxy-weakened ETag without weakening stale-write protection', async () => {
  const { server } = freshEnv()
  const s = await newStorage()
  server.seed('proxied.json', { n: 0 })
  server.setWeakResponseEtags()

  const first = await s.getWithVersion('proxied.json')
  assert.equal(first.version, '"1"')

  // An app-supplied weak validator remains weak: only response/cache-derived
  // storage versions are canonicalized, so the server retains strict CAS.
  await assert.rejects(
    () => s.durableWrite('proxied.json', { n: 1 }, { ifMatch: 'W/"1"' }),
    (error) => error.status === 412,
  )
  const rejected = server.log.filter((e) => e.method === 'PUT' && e.url.includes('proxied.json')).pop()
  assert.equal(rejected.headers['If-Match'], 'W/"1"')
  assert.deepEqual(server.serverValue('proxied.json'), { n: 0 })

  const write = await s.durableWrite('proxied.json', { n: 1 }, { ifMatch: first.version })
  assert.equal(write.durability, 'synced')
  assert.equal(write.version, '"2"')
  const put = server.log.filter((e) => e.method === 'PUT' && e.url.includes('proxied.json')).pop()
  assert.equal(put.headers['If-Match'], '"1"')

  // A proxy-weakened ETag returned by a successful write is canonicalized for
  // the next protected save too.
  const next = await s.durableWrite('proxied.json', { n: 2 }, { ifMatch: write.version })
  assert.equal(next.version, '"3"')

  await assert.rejects(
    () => s.durableWrite('proxied.json', { n: 3 }, { ifMatch: '"1"' }),
    (error) => error.status === 412,
  )
  assert.deepEqual(server.serverValue('proxied.json'), { n: 2 })
})

test('a canonical version from a proxy response survives an offline CAS round trip', async () => {
  const { server } = freshEnv()
  const s = await newStorage()
  server.seed('offline-proxied.json', { n: 0 })
  server.setWeakResponseEtags()
  const online = await s.getWithVersion('offline-proxied.json')
  assert.equal(online.version, '"1"')

  server.setOnline(false)
  const cached = await s.getWithVersion('offline-proxied.json')
  assert.equal(cached.version, '"1"')
  assert.equal((await s.durableWrite('offline-proxied.json', { n: 1 }, {
    ifMatch: cached.version,
  })).durability, 'queued')

  server.setOnline(true)
  await s._drain()
  const put = server.log.filter((e) => e.method === 'PUT' && e.url.includes('offline-proxied.json')).pop()
  assert.equal(put.headers['If-Match'], '"1"')
  assert.deepEqual(server.serverValue('offline-proxied.json'), { n: 1 })
})

test('a stale ifMatch surfaces as a retryable conflict; a re-read + retry lands both edits', async () => {
  const { server } = freshEnv()
  const s = await newStorage()
  const { DurableWriteError } = await runtimeExports()
  server.seed('topics.json', [{ t: 'a' }])

  // We read at version V1, then a CONCURRENT writer (cron/agent) moves the ETag.
  const first = await s.getWithVersion('topics.json')
  server.seed('topics.json', [{ t: 'a' }, { t: 'cron' }])   // now at V2 on the server

  // Our conditional write on the stale V1 is rejected as a retryable conflict,
  // NOT silently last-write-wins (which would drop the cron edit).
  await assert.rejects(
    () => s.durableWrite('topics.json', [{ t: 'a' }, { t: 'ui' }], { ifMatch: first.version }),
    (err) => err instanceof DurableWriteError &&
      err.code === 'conflict' &&
      err.status === 412 &&
      err.retryable === true,
  )
  assert.equal(await s.pendingCount(), 0)                    // the conflicted op is not stuck
  // The server still holds the concurrent writer's value — our stale write never landed.
  assert.deepEqual(server.serverValue('topics.json'), [{ t: 'a' }, { t: 'cron' }])

  // The app owns the retry: re-read at the fresh version, merge, write again.
  const second = await s.getWithVersion('topics.json')
  assert.notEqual(second.version, first.version)
  const merged = [...second.value, { t: 'ui' }]
  const r = await s.durableWrite('topics.json', merged, { ifMatch: second.version })

  assert.equal(r.durability, 'synced')
  // Both edits survive — the whole point of CAS over last-write-wins.
  assert.deepEqual(server.serverValue('topics.json'), [{ t: 'a' }, { t: 'cron' }, { t: 'ui' }])
})

test('ifNoneMatch:true is a create-only write that conflicts when the path already exists', async () => {
  const { server } = freshEnv()
  const s = await newStorage()
  const { DurableWriteError } = await runtimeExports()

  const created = await s.durableWrite('new.json', { first: true }, { ifNoneMatch: true })
  assert.equal(created.durability, 'synced')
  assert.deepEqual(server.serverValue('new.json'), { first: true })

  await assert.rejects(
    () => s.durableWrite('new.json', { clobber: true }, { ifNoneMatch: true }),
    (err) => err instanceof DurableWriteError && err.code === 'conflict' && err.status === 412,
  )
  assert.deepEqual(server.serverValue('new.json'), { first: true })   // not clobbered
})

test('plain set()/durableWrite (last-write-wins) send NO If-Match — CAS is opt-in', async () => {
  const { server } = freshEnv()
  const s = await newStorage()

  await s.set('plain.json', { a: 1 })
  await s.durableWrite('plain2.json', { b: 2 })

  assert.deepEqual(server.serverValue('plain.json'), { a: 1 })
  assert.deepEqual(server.serverValue('plain2.json'), { b: 2 })
  for (const name of ['plain.json', 'plain2.json']) {
    const put = server.log.filter((e) => e.method === 'PUT' && e.url.includes(name)).pop()
    assert.equal(put.headers['If-Match'], undefined)
    assert.equal(put.headers['If-None-Match'], undefined)
  }
})

test('onDeadLetter replays an offline-queued write later refused on drain', async () => {
  const { server } = freshEnv()
  const s = await newStorage()
  server.setOnline(false)
  const queued = await s.durableWrite('later-refused.json', { bad: true })
  assert.equal(queued.durability, 'queued')

  server.forceWrite('later-refused.json', 413)
  server.setOnline(true)
  s._drain()
  await waitFor(async () => (await s.pendingCount()) === 0)

  const seen = []
  const unsub = s.onDeadLetter((dl) => seen.push(dl))
  await waitFor(() => seen.length === 1)
  assert.equal(seen[0].path, 'later-refused.json')
  assert.equal(seen[0].status, 413)
  assert.deepEqual(seen[0].refusedValue, { bad: true })
  unsub()
})

test('useDocument factory requires an explicit React (window.mobius.createUseDocument binding) — no window.React fallback', async () => {
  freshEnv()
  const s = await newStorage()
  const { createUseDocument } = await runtimeExports()
  // window.mobius exposes `createUseDocument: (React) => createUseDocument(storage, React)`,
  // so apps bind their OWN imported React. Called without one (and no host sets a
  // window.React global), the returned hook must throw a guiding error rather than
  // silently lean on an absent global — the bug the exposure fix closed.
  const useDocNoReact = createUseDocument(s)
  assert.throws(() => useDocNoReact('x.json', {}), /createUseDocument\(React\)/)
})

test('useDocument resolves a lazy initial value once so rerenders do not restart refresh', async () => {
  freshEnv()
  const { createUseDocument } = await runtimeExports()
  const React = createRerenderReact()
  const storage = {
    getWithVersion: async () => ({ value: null, version: null }),
    subscribe: () => () => {},
  }
  const useDocument = createUseDocument(storage, React)
  let initialCalls = 0
  const opts = {
    initial: () => {
      initialCalls += 1
      return []
    },
  }

  React.beginRender()
  const first = useDocument('entries.json', opts)
  React.beginRender()
  const second = useDocument('entries.json', opts)

  assert.equal(initialCalls, 1)
  assert.equal(second.refresh, first.refresh)
})

test('useDocument is idle and performs no storage work without an enabled path', async () => {
  freshEnv()
  const calls = []
  const storage = {
    async get() { calls.push('get'); return null },
    async getWithVersion() { calls.push('getWithVersion'); return { value: null, version: null } },
    async durableWrite() { calls.push('durableWrite'); return { durability: 'synced' } },
    subscribe() { calls.push('subscribe'); return () => {} },
  }

  for (const [path, opts] of [[null, {}], ['notes/a.json', { enabled: false }]]) {
    const doc = await renderUseDocument(storage, path, { initial: null, ...opts })
    assert.equal(doc.handle.status, 'idle')
    assert.deepEqual(calls, [])
    await assert.rejects(
      doc.handle.update(() => ({ body: 'must not write' })),
      /provide a document path/,
    )
    assert.deepEqual(calls, [])
    doc.cleanup()
  }
})

test('useDocument path changes never seed the new document from the previous path', async () => {
  freshEnv()
  const { createUseDocument } = await runtimeExports()
  const React = createRerenderReact()
  const writes = []
  const storage = {
    async get(path) { return { id: path, body: `server:${path}` } },
    async durableWrite(path, value) {
      writes.push({ path, value })
      return { durability: 'synced', path }
    },
    subscribe: () => () => {},
  }
  const useDocument = createUseDocument(storage, React)

  React.beginRender()
  useDocument('notes/a.json', { initial: { id: 'a', body: 'initial:a' }, mode: 'lww' })
  React.beginRender()
  const noteB = useDocument('notes/b.json', { initial: { id: 'b', body: 'initial:b' }, mode: 'lww' })

  assert.deepEqual(noteB.value, { id: 'b', body: 'initial:b' })
  assert.equal(noteB.status, 'loading')

  let updateInput
  await noteB.update((previous) => {
    updateInput = previous
    return { ...previous, body: 'edited:b' }
  })

  assert.deepEqual(updateInput, { id: 'b', body: 'initial:b' })
  assert.deepEqual(writes, [{
    path: 'notes/b.json',
    value: { id: 'b', body: 'edited:b' },
  }])
})

test('useDocument ignores a superseded refresh on the same path', async t => {
  freshEnv()
  let reads = 0
  let release
  const older = new Promise(resolve => { release = resolve })
  const doc = await renderUseDocument({
    getWithVersion: () => ++reads === 2 ? older : { value: reads, version: String(reads) },
    subscribe: () => () => {},
  }, 'same.json', { initial: 0 })
  t.after(doc.cleanup)
  const pending = doc.handle.refresh()
  assert.equal(await doc.handle.refresh(), 3)
  release({ value: 2, version: '2' })
  await pending
  assert.equal(doc.state().value, 3)
  assert.equal(doc.state().controller.version, '3')
})

test('useDocument keeps a subscription update received while refreshing', async t => {
  freshEnv()
  let notify
  let release
  let reads = 0
  const doc = await renderUseDocument({
    getWithVersion: () => ++reads === 1
      ? { value: 1, version: '1' }
      : new Promise(resolve => { release = resolve }),
    subscribe: (_, fn) => { notify = fn },
  }, 'live.json', { initial: 0 })
  t.after(doc.cleanup)
  const pending = doc.handle.refresh()
  notify(7)
  release({ value: 4, version: '4' })
  await pending
  assert.equal(doc.state().value, 7)
  assert.equal(doc.state().controller.base, 7)
})

// Hold the responses of matching reads. Each held fetch observes the server at
// call time, like a real request already answered and still in transit.
// Each test uses its own path, so a previous test's late work never matches.
// `requested` counts every matching read issued, held or not.
function holdReads(path) {
  const inner = globalThis.fetch
  const held = []
  let holding = false
  let skip = 0
  let requested = 0
  globalThis.fetch = (url, init = {}) => {
    const response = inner(url, init)
    if ((init.method || 'GET') !== 'GET' || !String(url).endsWith(`/${path}`)) return response
    requested += 1
    if (!holding) return response
    if (skip > 0) { skip -= 1; return response }
    holding = false
    return new Promise((resolve) => { held.push(() => resolve(response)) })
  }
  return {
    holdNext(after = 0) { holding = true; skip = after },
    get count() { return held.length },
    get requested() { return requested },
    release() { held.shift()() },
  }
}

test('useDocument keeps a newer refresh over the older subscription snapshot', async t => {
  const { server } = freshEnv()
  server.seed('snapshot.json', { n: 'A' })
  const s = await newStorage()
  const reads = holdReads('snapshot.json')
  reads.holdNext()
  // The mount refresh reads A and is held; the subscription's initial snapshot
  // queues behind it on the path lock.
  const doc = await renderUseDocument(s, 'snapshot.json', { initial: null })
  t.after(doc.cleanup)
  await waitFor(() => reads.count === 1)
  server.seed('snapshot.json', { n: 'B' })
  const explicit = doc.handle.refresh()
  reads.release()
  // The snapshot (cached A) lands while the explicit read of B is pending. It
  // is a read that began earlier, so it must not cancel the newer refresh.
  assert.deepEqual(await explicit, { n: 'B' })
  const latest = await s.getWithVersion('snapshot.json')
  assert.deepEqual(doc.state().value, { n: 'B' })
  assert.deepEqual(doc.state().controller.base, { n: 'B' })
  assert.equal(doc.state().controller.version, latest.version)
})

test('useDocument keeps a newer refresh over the older snapshot without IndexedDB', async t => {
  const { server } = freshEnv()
  globalThis.indexedDB = {
    open() { throw new DOMException('denied', 'SecurityError') },
  }
  server.seed('online.json', { n: 'A' })
  const s = await newStorage()
  const reads = holdReads('online.json')
  // The mount refresh reads A; the snapshot's own read of A is held.
  reads.holdNext(1)
  const doc = await renderUseDocument(s, 'online.json', { initial: null })
  t.after(doc.cleanup)
  await waitFor(() => reads.count === 1)
  server.seed('online.json', { n: 'B' })
  const explicit = doc.handle.refresh()
  reads.release()
  assert.deepEqual(await explicit, { n: 'B' })
  assert.deepEqual(doc.state().value, { n: 'B' })
  assert.equal(doc.state().controller.version, (await s.getWithVersion('online.json')).version)
})

test('useDocument keeps a newer refresh over an older background revalidation', async t => {
  const { server } = freshEnv()
  server.seed('revalidated.json', { n: 'A' })
  const s = await newStorage()
  const reads = holdReads('revalidated.json')
  const doc = await renderUseDocument(s, 'revalidated.json', { initial: null })
  t.after(doc.cleanup)
  await waitFor(() => doc.state().value?.n === 'A')
  // The mount refresh reads A; the subscription's snapshot then serves the
  // cached A and revalidates it in the background, a second read. That
  // revalidation joins the path lock only once the snapshot reaches the cache,
  // which can be after the value above shows A. Wait until it has started, so
  // the read below queues behind it and it has settled before anything is held.
  // Otherwise it is the read held below, and get() waits behind it for good.
  await waitFor(() => reads.requested === 2)
  await s.getWithVersion('revalidated.json')
  server.seed('revalidated.json', { n: 'B' })
  reads.holdNext()
  // Another reader serves cached A and revalidates in the background; that
  // fetch observes B and is held.
  assert.deepEqual(await s.get('revalidated.json'), { n: 'A' })
  await waitFor(() => reads.count === 1)
  server.seed('revalidated.json', { n: 'C' })
  const explicit = doc.handle.refresh()
  reads.release()
  assert.deepEqual(await explicit, { n: 'C' })
  const latest = await s.getWithVersion('revalidated.json')
  assert.deepEqual(doc.state().value, { n: 'C' })
  assert.equal(doc.state().controller.version, latest.version)
})

test('useDocument lets only change deliveries cancel a pending refresh', async t => {
  for (const [origin, expected] of [['read', 3], ['change', 7]]) {
    freshEnv()
    let notify
    let release
    let reads = 0
    const doc = await renderUseDocument({
      getWithVersion: () => ++reads === 1
        ? { value: 1, version: '1' }
        : new Promise(resolve => { release = resolve }),
      subscribe: (_, fn) => { notify = fn },
    }, 'tagged.json', { initial: 0 })
    t.after(doc.cleanup)
    const pending = doc.handle.refresh()
    notify(7, { origin })
    release({ value: 3, version: '3' })
    await pending
    assert.equal(doc.state().value, expected, origin)
    assert.equal(doc.state().controller.base, expected, origin)
  }
})

// Hold the response of the next PUT to `path`. The server applies the write at
// call time; only the acknowledgement waits, like a save still in transit.
function holdNextWrite(path) {
  const inner = globalThis.fetch
  let release = null
  globalThis.fetch = (url, init = {}) => {
    const response = inner(url, init)
    if (release || init.method !== 'PUT' || !String(url).endsWith(`/${path}`)) return response
    return new Promise((resolve) => { release = () => resolve(response) })
  }
  return {
    get held() { return release != null },
    release() { release() },
  }
}

test('useDocument keeps a refresh queued behind its own pending save', async t => {
  const { server } = freshEnv()
  globalThis.indexedDB = {
    open() { throw new DOMException('denied', 'SecurityError') },
  }
  server.seed('acked.json', { n: 'A' })
  const s = await newStorage()
  const doc = await renderUseDocument(s, 'acked.json', { initial: null })
  t.after(doc.cleanup)
  await waitFor(() => doc.state().value?.n === 'A')
  const write = holdNextWrite('acked.json')
  const saving = doc.handle.set({ n: 'B' })
  await waitFor(() => write.held)
  // Another writer stores C after B. The refresh reads behind the save on the
  // path lock, so it observes C and must survive the save's acknowledgement
  // (and the save's own change notification).
  server.seed('acked.json', { n: 'C' })
  const explicit = doc.handle.refresh()
  write.release()
  await saving
  assert.deepEqual(await explicit, { n: 'C' })
  const latest = await s.getWithVersion('acked.json')
  assert.deepEqual(latest.value, { n: 'C' })
  assert.deepEqual(doc.state().value, { n: 'C' })
  assert.deepEqual(doc.state().controller.base, { n: 'C' })
  assert.equal(doc.state().controller.version, latest.version)
  assert.equal(doc.state().status, 'ready')
})

test('useDocument keeps a bridged refresh queued behind a pending save and its echo', async t => {
  freshEnv()
  let notify
  let acknowledge
  const acked = new Promise(resolve => { acknowledge = resolve })
  let reads = 0
  let writing = false
  // Models the frame bridge: the save's change echo arrives just before its
  // acknowledgement, and a read issued after the write runs behind both.
  const doc = await renderUseDocument({
    getWithVersion: async () => {
      reads += 1
      if (reads <= 2) return { value: 1, version: '1' }
      await acked
      return { value: 3, version: '3' }
    },
    subscribe: (_, fn) => { notify = fn; return () => {} },
    durableWrite: async (_, value) => {
      writing = true
      await acked
      notify(value, { origin: 'change' })
      return { durability: 'synced', version: '2' }
    },
  }, 'bridged.json', { initial: 0 })
  t.after(doc.cleanup)
  const saving = doc.handle.set(2)
  await waitFor(() => writing)
  const explicit = doc.handle.refresh()
  acknowledge()
  await saving
  assert.equal(await explicit, 3)
  assert.equal(doc.state().value, 3)
  assert.equal(doc.state().controller.version, '3')
})

test('useDocument still drops a refresh that reads before the save is written', async t => {
  freshEnv()
  let reads = 0
  let releaseCasRead
  let releaseRefresh
  const doc = await renderUseDocument({
    getWithVersion: () => {
      reads += 1
      if (reads === 1) return { value: 1, version: '1' }
      if (reads === 2) return new Promise(resolve => { releaseCasRead = resolve })
      return new Promise(resolve => { releaseRefresh = resolve })
    },
    subscribe: () => () => {},
    durableWrite: async () => ({ durability: 'synced', version: '2' }),
  }, 'before-save.json', { initial: 0 })
  t.after(doc.cleanup)
  // The edit is applied and its version read is pending. A refresh issued now
  // is ordered before the save's write, so it reads the pre-save document.
  const saving = doc.handle.set(2)
  await waitFor(() => reads === 2)
  const explicit = doc.handle.refresh()
  releaseCasRead({ value: 1, version: '1' })
  await saving
  releaseRefresh({ value: 1, version: '1' })
  assert.equal(await explicit, 2)
  assert.equal(doc.state().value, 2)
  assert.equal(doc.state().controller.version, '2')
})

test('useDocument keeps a finished save when an earlier refresh rejects', async t => {
  freshEnv()
  let reads = 0
  let reject
  const errors = []
  const doc = await renderUseDocument({
    getWithVersion: () => ++reads === 2
      ? new Promise((_, fail) => { reject = fail })
      : { value: 1, version: '1' },
    subscribe: () => () => {},
    durableWrite: async () => ({ durability: 'synced', version: '2' }),
  }, 'late.json', { initial: 0, onError: e => errors.push(e) })
  t.after(doc.cleanup)
  const pending = doc.handle.refresh()
  await doc.handle.set(2)
  reject(new Error('old read'))
  await assert.rejects(pending, /old read/)
  assert.equal(doc.state().value, 2)
  assert.equal(doc.state().status, 'ready')
  assert.deepEqual(errors, [])
})

test('useDocument ignores a late refresh from the previous path', async () => {
  freshEnv()
  const { createUseDocument } = await runtimeExports()
  const React = createRerenderReact()
  let resolveA
  const pendingA = new Promise((resolve) => { resolveA = resolve })
  const storage = {
    async getWithVersion(path) {
      if (path === 'notes/a.json') return pendingA
      return { value: { id: 'b', body: 'server:b' }, version: 'b-v1' }
    },
    async durableWrite(path) { return { durability: 'synced', path, version: 'b-v2' } },
    subscribe: () => () => {},
  }
  const useDocument = createUseDocument(storage, React)

  React.beginRender()
  const noteA = useDocument('notes/a.json', { initial: { id: 'a', body: 'initial:a' } })
  const refreshA = noteA.refresh()

  React.beginRender()
  const noteB = useDocument('notes/b.json', { initial: { id: 'b', body: 'initial:b' } })
  await noteB.refresh()
  resolveA({ value: { id: 'a', body: 'late:a' }, version: 'a-v1' })
  await refreshA

  let updateInput
  await noteB.update((previous) => {
    updateInput = previous
    return { ...previous, body: 'edited:b' }
  })
  assert.deepEqual(updateInput, { id: 'b', body: 'server:b' })
})

for (const stage of ['read', 'merge', 'context', 'write']) {
  test('useDocument reports a failed ' + stage + ' once and accepts the next edit', async t => {
    freshEnv()
    const failure = new Error(stage)
    const errors = []
    let fail = false
    const check = phase => { if (fail && stage === phase) throw failure }
    const doc = await renderUseDocument({
      async getWithVersion() {
        check('read')
        return { value: 1, version: 'v1' }
      },
      subscribe: () => () => {},
      async durableWrite() {
        check('write')
        return { durability: 'synced', version: 'v2' }
      },
    }, 'saved.json', {
      initial: 0,
      merge: (_, mine) => { check('merge'); return mine },
      conflictContext: () => { check('context') },
      onError: (error, info) => errors.push({ error, info }),
    })
    t.after(doc.cleanup)
    await waitFor(() => doc.state().status === 'ready')
    fail = true
    await assert.rejects(doc.handle.set(2), failure)
    assert.equal(doc.state().status, 'error')
    assert.equal(doc.state().lastError, failure)
    assert.deepEqual(errors, [{ error: failure, info: { path: 'saved.json', phase: 'update' } }])
    fail = false
    await doc.handle.set(3)
    assert.equal(doc.state().value, 3)
    assert.equal(doc.state().status, 'ready')
    assert.equal(doc.state().lastError, null)
  })
}

for (const stage of ['read', 'merge', 'context', 'write']) {
  for (const observer of ['throws', 'rejects']) {
    test('useDocument rejects a failed ' + stage + ' with its own error when onError ' + observer, async t => {
      freshEnv()
      const failure = new Error(stage)
      const observerFailure = new Error('observer ' + observer)
      const logged = []
      const unhandled = []
      const onUnhandled = reason => unhandled.push(reason)
      const consoleError = console.error
      console.error = (...args) => logged.push(args)
      process.on('unhandledRejection', onUnhandled)
      t.after(() => {
        console.error = consoleError
        process.off('unhandledRejection', onUnhandled)
      })
      let fail = false
      const check = phase => { if (fail && stage === phase) throw failure }
      const doc = await renderUseDocument({
        async getWithVersion() {
          check('read')
          return { value: 1, version: 'v1' }
        },
        subscribe: () => () => {},
        async durableWrite() {
          check('write')
          return { durability: 'synced', version: 'v2' }
        },
      }, 'observed.json', {
        initial: 0,
        merge: (_, mine) => { check('merge'); return mine },
        conflictContext: () => { check('context') },
        onError: observer === 'throws'
          ? () => { throw observerFailure }
          : async () => { throw observerFailure },
      })
      t.after(doc.cleanup)
      await waitFor(() => doc.state().status === 'ready')
      fail = true
      await assert.rejects(doc.handle.set(2), failure)
      assert.equal(doc.state().lastError, failure)
      await new Promise(resolve => setImmediate(resolve))
      assert.deepEqual(unhandled, [])
      assert.deepEqual(logged.map(args => args[1]), [observerFailure])
      fail = false
      await doc.handle.set(3)
      assert.equal(doc.state().status, 'ready')
    })
  }
}

test('useDocument rejects a failed refresh with its own error when onError throws', async t => {
  freshEnv()
  const failure = new Error('refresh')
  const observerFailure = new Error('observer')
  const logged = []
  const consoleError = console.error
  console.error = (...args) => logged.push(args)
  t.after(() => { console.error = consoleError })
  let fail = false
  const doc = await renderUseDocument({
    async getWithVersion() {
      if (fail) throw failure
      return { value: 1, version: 'v1' }
    },
    subscribe: () => () => {},
    durableWrite: async () => ({ durability: 'synced', version: 'v2' }),
  }, 'refresh.json', { initial: 0, onError: () => { throw observerFailure } })
  t.after(doc.cleanup)
  await waitFor(() => doc.state().status === 'ready')
  fail = true
  await assert.rejects(doc.handle.refresh(), failure)
  assert.equal(doc.state().lastError, failure)
  assert.deepEqual(logged.map(args => args[1]), [observerFailure])
})

test('useDocument retries a conflicting write without reporting a terminal error', async t => {
  freshEnv()
  let attempts = 0
  const errors = []
  const doc = await renderUseDocument({
    getWithVersion: async () => ({ value: 1, version: 'v1' }),
    subscribe: () => () => {},
    async durableWrite() {
      if (++attempts === 1) throw Object.assign(new Error('retry'), { code: 'conflict' })
      return { durability: 'synced', version: 'v2' }
    },
  }, 'retry.json', { initial: 0, onError: e => errors.push(e) })
  t.after(doc.cleanup)
  await doc.handle.set(2)
  assert.equal(attempts, 2)
  assert.equal(doc.state().status, 'ready')
  assert.deepEqual(errors, [])
})

test('useDocument serializes updates and reconciles item ids by content identity', async () => {
  const { server } = freshEnv()
  const s = await newStorage()
  server.seed('doc.json', [{ text: 'server' }])

  const doc = await renderUseDocument(s, 'doc.json', {
    initial: [{ id: 'local-stable', text: 'server' }],
    identity: (item) => item.text,
    mode: 'lww',
  })
  await waitFor(() => doc.state().status === 'ready')
  assert.deepEqual(doc.state().value, [{ id: 'local-stable', text: 'server' }])

  const order = []
  const p1 = doc.handle.update((items) => {
    order.push('first')
    return [...items, { id: 'a', text: 'a' }]
  })
  const p2 = doc.handle.update((items) => {
    order.push('second')
    return [...items, { id: 'b', text: 'b' }]
  })
  await Promise.all([p1, p2])

  assert.deepEqual(order, ['first', 'second'])
  assert.deepEqual(server.serverValue('doc.json').map((item) => item.text), ['server', 'a', 'b'])
  assert.equal(server.serverValue('doc.json')[0].id, 'local-stable')
  doc.cleanup()
})

test('storage names keep the server file they name today and refused names fail at the call', async () => {
  const { server } = freshEnv()
  // A browser resolves a root-relative fetch() URL first (`\` becomes `/`, `#`
  // starts a fragment that is never sent, `?` starts the query), then the
  // server decodes the path once and refuses names outside its rule
  // (backend/app/routes/storage.py _SAFE_RE).
  const requested = []
  globalThis.fetch = (url, init) => {
    const parsed = new URL(url, 'https://mobius.test')
    const name = decodeURIComponent(parsed.pathname.replace(/^\/api\/storage\/apps\/[^/]+\//, ''))
    requested.push(name)
    if (parsed.pathname.startsWith('/api/storage/apps/') && !/^[\p{L}\p{N}_.\-/]+$/u.test(name)) {
      return Promise.resolve(new Response(JSON.stringify({ detail: 'Invalid path.' }), { status: 400 }))
    }
    return server.fetch(parsed.pathname + parsed.search, init)
  }
  const s = await newStorage()
  await s.set('langs/C', { name: 'C' })
  // An app that escapes its own names still reaches the decoded file.
  await s.set('notes/Caf%C3%A9.json', { title: 'Café' })
  await s.set('notes/Café-2.json', { title: 'raw' })
  await s.set('a\\b.json', { slash: true })
  assert.deepEqual(server.serverValue('notes/Café.json'), { title: 'Café' })
  assert.deepEqual(server.serverValue('notes/Café-2.json'), { title: 'raw' })
  assert.deepEqual(server.serverValue('a/b.json'), { slash: true })

  for (const name of ['langs/C#.json', 'faq/why?.json', 'stats/50%.json', 'has space.json']) {
    await assert.rejects(s.set(name, { lost: true }), /not a valid storage name/)
    await assert.rejects(s.remove(name), /not a valid storage name/)
  }
  assert.deepEqual(server.serverValue('langs/C'), { name: 'C' })

  // A device without the local mirror reads the same files, and a `#` name
  // never reads another file.
  globalThis.indexedDB = new IDBFactory()
  const other = await newStorage()
  assert.deepEqual(await other.get('notes/Caf%C3%A9.json'), { title: 'Café' })
  requested.length = 0
  await other.get('langs/C#.json').catch(() => null)
  assert.deepEqual(requested, ['langs/C#.json'])
})

function storedOutcomes() {
  return new Promise((resolve, reject) => {
    const open = indexedDB.open('mobius-outbox')
    open.onerror = () => reject(open.error)
    open.onsuccess = () => {
      const all = open.result.transaction('write_outcomes').objectStore('write_outcomes').getAll()
      all.onsuccess = () => { open.result.close(); resolve(all.result) }
    }
  })
}

// Counts the records a walk of `storeName` copies onto the main thread while `run` works.
async function recordsWalked(storeName, run) {
  const real = IDBObjectStore.prototype.openCursor
  let walked = 0
  IDBObjectStore.prototype.openCursor = function openCursor(...args) {
    const request = real.apply(this, args)
    if (this.name === storeName) {
      request.addEventListener('success', () => { if (request.result) walked += 1 })
    }
    return request
  }
  try { await run() } finally { IDBObjectStore.prototype.openCursor = real }
  return walked
}

test('only a refused write keeps its value in its receipt', async () => {
  const { server } = freshEnv()
  const s = await newStorage()
  await s.set('saved.json', { big: true })
  server.forceWrite('refused.json', 422)
  await assert.rejects(s.set('refused.json', { mine: true }), (err) => err.code === 'dead_letter')
  const byPath = Object.fromEntries((await storedOutcomes()).map((rec) => [rec.path, [rec.state, rec.refusedValue]]))
  assert.deepEqual(byPath, { 'saved.json': ['confirmed', null], 'refused.json': ['rejected', { mine: true }] })
})

test('a save reads no receipts until there are too many, then drops the old ones and never an unhandled failure', async () => {
  const { server } = freshEnv()
  const s = await newStorage()
  await (await newStorage('10')).set('other.json', 1)
  server.forceWrite('refused.json', 422)
  await assert.rejects(s.set('refused.json', { mine: true }), (err) => err.code === 'dead_letter')
  const save = async (count) => { for (let n = 0; n < count; n += 1) await s.set('a.json', n) }
  assert.equal(await recordsWalked('write_outcomes', () => save(199)), 0)
  assert.equal(await recordsWalked('write_outcomes', () => save(1)), 201, 'its own receipts, not the other app\'s')
  const kept = await storedOutcomes()
  assert.equal(kept.length, 101)
  assert.ok(kept.some((rec) => rec.path === 'refused.json') && kept.some((rec) => rec.path === 'other.json'))
  assert.equal(await recordsWalked('write_outcomes', () => save(50)), 0)
})

test('a folder listing reads the saved copies of that folder only, and none when it brings no bodies', async () => {
  const { server } = freshEnv()
  const s = await newStorage()
  const other = await newStorage('10')
  for (const path of ['notes/a.json', 'notes/b.json', 'notes-old/c.json', 'big.json']) await s.set(path, { path })
  await other.set('mail/d.json', 1)
  assert.equal(await recordsWalked('cache', () => s.list('notes')), 0)
  assert.equal(await recordsWalked('cache', () => s.list('notes', { includeContent: true })), 2)
  server.setOnline(false)
  const offline = await s.list('notes', { includeContent: true })
  assert.deepEqual(offline.map((entry) => [entry.name, entry.content.path]), [['a.json', 'notes/a.json'], ['b.json', 'notes/b.json']])
  assert.equal(server.serverHas('big.json'), true)
})

// A drain that is held for as long as the caller likes, so writes queue behind it.
function holdRequests() {
  const real = globalThis.fetch
  let release
  let held = 0
  const open = new Promise((resolve) => { release = resolve })
  globalThis.fetch = async (...args) => { held += 1; await open; return real(...args) }
  return { held: () => held, release: () => { globalThis.fetch = real; release() } }
}

function putOutcomes(records) {
  return new Promise((resolve, reject) => {
    const open = indexedDB.open('mobius-outbox')
    open.onerror = () => reject(open.error)
    open.onsuccess = () => {
      const tx = open.result.transaction('write_outcomes', 'readwrite')
      for (const record of records) tx.objectStore('write_outcomes').put(record)
      tx.oncomplete = () => { open.result.close(); resolve() }
    }
  })
}

test('cutting back the receipts keeps the one a write is still waiting for', async () => {
  freshEnv()
  const s = await newStorage()
  await s.set('seed.json', 0)
  const [seed] = await storedOutcomes()
  // Unhandled refusals are never dropped, so the cut reaches the newest disposable receipts.
  await putOutcomes(Array.from({ length: 199 }, (_, n) => ({
    ...seed, key: `${seed.key}-refused-${n}`, writeId: `refused-${n}`, path: `r${n}.json`, state: 'rejected',
  })))
  const requests = holdRequests()
  const draining = s.set('other.json', 1)
  await waitFor(() => requests.held() === 1)
  const first = s.durableWrite('note.json', 'first')
  const refused = assert.rejects(first, (err) => err.code === 'superseded')
  await waitFor(async () => (await s.pendingCount()) === 2)
  const second = s.durableWrite('note.json', 'second')
  await waitFor(async () => (await storedOutcomes()).some((rec) => rec.path === 'note.json'))
  requests.release()
  await refused
  assert.equal((await second).durability, 'synced')
  await draining
})

test('a write whose receipt is gone is reported as unconfirmed, never as synced', async () => {
  freshEnv()
  const s = await newStorage()
  const real = IDBObjectStore.prototype.get
  IDBObjectStore.prototype.get = function get(key) {
    return real.call(this, this.name === 'write_outcomes' ? 'dropped by another tab' : key)
  }
  try {
    await assert.rejects(s.durableWrite('note.json', 'mine'), (err) => err.code === 'unconfirmed' && err.retryable === true)
    assert.deepEqual(await s.set('plain.json', 'mine'), { queued: true })
  } finally { IDBObjectStore.prototype.get = real }
})
