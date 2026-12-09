import { test } from 'node:test'
import assert from 'node:assert/strict'

import { serveShellNavigation, usableNavigationPreload } from '../swShellNavigation.js'

test('online navigation always returns the current server document', async () => {
  const fresh = { ok: true, generation: 'current' }
  let precacheReads = 0
  const result = await serveShellNavigation({
    request: { url: '/shell/' },
    fetchFresh: async () => fresh,
    matchPrecache: async () => { precacheReads += 1 },
    errorResponse: () => ({ error: true }),
  })
  assert.equal(result, fresh)
  assert.equal(precacheReads, 0)
})

test('offline navigation falls back to the worker-matched shell generation', async () => {
  const cached = { ok: true, generation: 'worker-precache' }
  const keys = []
  const result = await serveShellNavigation({
    request: { url: '/shell/' },
    fetchFresh: async () => { throw new Error('offline') },
    matchPrecache: async key => { keys.push(key); return key === '/index.html' ? cached : null },
    errorResponse: () => ({ error: true }),
  })
  assert.equal(result, cached)
  assert.deepEqual(keys, ['/index.html'])
})

test('a timed-out navigation falls back to the worker-matched shell generation', async () => {
  const cached = { ok: true, generation: 'worker-precache' }
  const result = await serveShellNavigation({
    request: { url: '/shell/' },
    fetchFresh: async () => { throw new DOMException('timed out', 'AbortError') },
    matchPrecache: async key => key === '/index.html' ? cached : null,
    errorResponse: () => ({ error: true }),
  })
  assert.equal(result, cached)
})

test('a failed server response never replaces the coherent offline fallback', async () => {
  const cached = { ok: true, generation: 'worker-precache' }
  const result = await serveShellNavigation({
    request: { url: '/shell/' },
    fetchFresh: async () => ({ ok: false, status: 503 }),
    matchPrecache: async key => key === '/index.html' ? cached : null,
    errorResponse: () => ({ error: true }),
  })
  assert.equal(result, cached)
})

test('a navigation preload serves the launch without a second worker fetch', async () => {
  const preloaded = { ok: true, status: 200, generation: 'current' }
  let fetches = 0
  const result = await serveShellNavigation({
    request: { url: '/shell/' },
    preloadResponse: Promise.resolve(preloaded),
    timeoutMs: 1000,
    fetchFresh: async () => { fetches += 1; return { ok: true, status: 200 } },
    matchPrecache: async () => { throw new Error('online launch must not read the precache') },
    errorResponse: () => ({ error: true }),
  })
  assert.equal(result, preloaded)
  assert.equal(fetches, 0)
})

test('a missing or non-200 navigation preload falls back to the fresh worker fetch', async () => {
  for (const preloadResponse of [undefined, Promise.resolve(undefined), Promise.resolve({ ok: false, status: 304 })]) {
    const fresh = { ok: true, status: 200, generation: 'current' }
    const result = await serveShellNavigation({
      request: { url: '/shell/' },
      preloadResponse,
      timeoutMs: 1000,
      fetchFresh: async () => fresh,
      matchPrecache: async () => null,
      errorResponse: () => ({ error: true }),
    })
    assert.equal(result, fresh)
  }
})

test('an unreachable or hung navigation preload goes straight to the offline shell', async () => {
  const cached = { ok: true, generation: 'worker-precache' }
  for (const preloadResponse of [Promise.reject(new TypeError('offline')), new Promise(() => {})]) {
    let fetches = 0
    const started = Date.now()
    const result = await serveShellNavigation({
      request: { url: '/shell/' },
      preloadResponse,
      timeoutMs: 20,
      fetchFresh: async () => { fetches += 1; return { ok: true } },
      matchPrecache: async key => key === '/index.html' ? cached : null,
      errorResponse: () => ({ error: true }),
    })
    assert.equal(result, cached)
    assert.equal(fetches, 0, 'a failed preload must not add a second network wait')
    assert.ok(Date.now() - started < 1000)
  }
})

test('usableNavigationPreload only accepts a full 200 document', async () => {
  assert.equal(await usableNavigationPreload(undefined, 10), null)
  assert.equal(await usableNavigationPreload(Promise.resolve({ status: 304 }), 10), null)
  const full = { status: 200 }
  assert.equal(await usableNavigationPreload(Promise.resolve(full), 10), full)
})
