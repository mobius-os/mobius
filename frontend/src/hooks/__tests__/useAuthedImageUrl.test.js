/* A cached avatar shows on the first render of a Settings visit, also after a reload, with no new download. */
import assert from 'node:assert/strict'
import { beforeEach, test } from 'node:test'
import { setTimeout as tick } from 'node:timers/promises'
import { QueryClient } from '@tanstack/react-query'
import { renderHook } from '../../components/ChatView/hooks/__tests__/react-hook-shim.mjs'
import { setShimQueryClient } from '../../lib/__tests__/react-query-shim.mjs'
import { forgetAuthedImage } from '../../lib/authedImages.js'
import useAuthedImageUrl from '../useAuthedImageUrl.js'

let queryClient
beforeEach(() => {
  queryClient = new QueryClient()
  setShimQueryClient(queryClient)
})

async function settle(view) {
  for (let i = 0; i < 50 && view.result.current.status === 'loading'; i += 1) {
    await tick(5)
    view.rerender()
  }
}

function serveImages(t, { ok = true, type = 'image/png' } = {}) {
  const requests = []
  t.mock.method(globalThis, 'fetch', async (url) => {
    requests.push(String(url))
    return new Response(ok ? new Blob(['png'], { type }) : 'missing', { status: ok ? 200 : 404 })
  })
  return requests
}

test('a revisit reuses the image and its URL without downloading it again', async t => {
  const requests = serveImages(t)
  const first = renderHook(() => useAuthedImageUrl('/test/avatar', 'octocat'))
  assert.equal(first.result.current.status, 'loading')
  assert.equal(first.result.current.url, null)
  await settle(first)
  assert.equal(first.result.current.status, 'ready')
  const url = first.result.current.url
  assert.match(url, /^blob:/)
  first.unmount()

  const second = renderHook(() => useAuthedImageUrl('/test/avatar', 'octocat'))
  t.after(() => second.unmount())
  assert.equal(second.result.current.status, 'ready')
  assert.equal(second.result.current.url, url)
  assert.equal(requests.length, 1)
})

test('a missing image settles to none so the caller shows its own artwork', async t => {
  serveImages(t, { ok: false })
  const view = renderHook(() => useAuthedImageUrl('/test/missing', 'nobody'))
  t.after(() => view.unmount())
  await settle(view)
  assert.deepEqual(view.result.current, { url: null, status: 'none' })
})

test('a failed read shows the caller artwork now and retries on the next visit', async t => {
  let online = false
  const requests = []
  t.mock.method(globalThis, 'fetch', async (url) => {
    requests.push(String(url))
    if (!online) throw new TypeError('network down')
    return new Response(new Blob(['png'], { type: 'image/png' }), { status: 200 })
  })
  const first = renderHook(() => useAuthedImageUrl('/test/flaky', 'octocat'))
  await settle(first)
  assert.deepEqual(first.result.current, { url: null, status: 'none' })
  first.unmount()
  const failedReads = requests.length

  online = true
  const second = renderHook(() => useAuthedImageUrl('/test/flaky', 'octocat'))
  t.after(() => second.unmount())
  second.rerender()
  await settle(second)
  assert.equal(second.result.current.status, 'ready')
  assert.ok(requests.length > failedReads)
})

test('a server error is not remembered as "no image": the next visit reads again', async t => {
  let status = 502
  const requests = []
  t.mock.method(globalThis, 'fetch', async (url) => {
    requests.push(String(url))
    return status === 200
      ? new Response(new Blob(['png'], { type: 'image/png' }), { status })
      : new Response('upstream unavailable', { status })
  })
  const first = renderHook(() => useAuthedImageUrl('/test/upstream', 'octocat'))
  await settle(first)
  assert.deepEqual(first.result.current, { url: null, status: 'none' })
  first.unmount()

  status = 200
  const second = renderHook(() => useAuthedImageUrl('/test/upstream', 'octocat'))
  t.after(() => second.unmount())
  second.rerender()
  await settle(second)
  assert.equal(second.result.current.status, 'ready')
  assert.equal(requests.length, 2)
})

test('no account means no request and no placeholder wait', t => {
  const requests = serveImages(t)
  const view = renderHook(() => useAuthedImageUrl('/test/avatar', ''))
  t.after(() => view.unmount())
  assert.deepEqual(view.result.current, { url: null, status: 'none' })
  assert.equal(requests.length, 0)
})

test('a changed photo is read again where it is shown, past the browser cache', async t => {
  const reads = []
  t.mock.method(globalThis, 'fetch', async (url, init = {}) => {
    reads.push(init.cache)
    return new Response(new Blob([`png${reads.length}`], { type: 'image/png' }), { status: 200 })
  })
  const view = renderHook(() => useAuthedImageUrl('/test/changed', 'https://account.example/avatar'))
  t.after(() => view.unmount())
  await settle(view)
  const before = view.result.current.url
  assert.ok(before)

  forgetAuthedImage(queryClient, '/test/changed') // e.g. a new upload kept the same address
  view.rerender()
  await settle(view)
  assert.equal(view.result.current.status, 'ready')
  assert.notEqual(view.result.current.url, before)
  assert.deepEqual(reads, ['no-cache', 'no-cache'])
})

test('after an account switch the shared address is read again, never from the browser cache', async t => {
  const reads = []
  t.mock.method(globalThis, 'fetch', async (url, init = {}) => {
    reads.push(init.cache)
    // A browser answers from its own copy unless told to ask the server.
    const bytes = reads.length > 1 && init.cache === 'no-cache' ? 'second account' : 'first account'
    return new Response(new Blob([bytes], { type: 'image/png' }), { status: 200 })
  })
  const view = renderHook(({ key }) => useAuthedImageUrl('/test/shared', key), { key: 'first' })
  t.after(() => view.unmount())
  await settle(view)
  view.rerender({ key: 'second' })
  await settle(view)
  const saved = queryClient.getQueryData(['authed-image', '/test/shared', 'second'])
  assert.equal(new TextDecoder().decode(saved.bytes), 'second account')
})

test('a photo restored from disk shows on the first render, before any read', t => {
  const requests = serveImages(t)
  const saved = { type: 'image/png', bytes: new TextEncoder().encode('png').buffer }
  queryClient.setQueryData(['authed-image', '/test/saved', 'octocat'], saved)
  const view = renderHook(() => useAuthedImageUrl('/test/saved', 'octocat'))
  t.after(() => view.unmount())
  assert.equal(view.result.current.status, 'ready')
  assert.match(view.result.current.url, /^blob:/)
  assert.equal(requests.length, 0)
})

const LONG_AGO = Date.now() - 24 * 60 * 60_000

test('an old saved photo stays up while it is checked, and an unchanged one keeps its URL', async t => {
  const requests = serveImages(t)
  const saved = { type: 'image/png', bytes: new TextEncoder().encode('png').buffer }
  queryClient.setQueryData(['authed-image', '/test/old', 'octocat'], saved, { updatedAt: LONG_AGO })
  const view = renderHook(() => useAuthedImageUrl('/test/old', 'octocat'))
  t.after(() => view.unmount())
  const { url, status } = view.result.current
  assert.equal(status, 'ready')
  for (let i = 0; i < 50 && queryClient.isFetching(); i += 1) await tick(5)
  view.rerender()
  assert.equal(requests.length, 1)
  assert.deepEqual(view.result.current, { url, status: 'ready' })
})

test('a saved photo survives a check that fails', async t => {
  serveImages(t, { ok: false })
  const saved = { type: 'image/png', bytes: new TextEncoder().encode('png').buffer }
  queryClient.setQueryData(['authed-image', '/test/offline', 'octocat'], saved, { updatedAt: LONG_AGO })
  const view = renderHook(() => useAuthedImageUrl('/test/offline', 'octocat'))
  t.after(() => view.unmount())
  for (let i = 0; i < 50 && queryClient.isFetching(); i += 1) await tick(5)
  view.rerender()
  assert.equal(view.result.current.status, 'ready')
})
