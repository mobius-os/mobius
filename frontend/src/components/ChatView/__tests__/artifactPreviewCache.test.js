/* Private Pages previews must stay bounded and belong to one owner session. */

import assert from 'node:assert/strict'
import { test } from 'node:test'
import {
  getArtifactPreviewCache, openArtifactPreview, subscribeToPreviewSession,
} from '../markdown/artifactPreviewCache.js'
import { OWNER_TOKEN_CHANGED_EVENT, beginEphemeralAuth, setEphemeralAuthSession } from '../../../api/client.js'

const sample = { version: 1, html: '<p>Prepared preview</p>' }

function stubGlobal(t, name, value) {
  const descriptor = Object.getOwnPropertyDescriptor(globalThis, name)
  Object.defineProperty(globalThis, name, { configurable: true, value })
  t.after(() => {
    if (descriptor) Object.defineProperty(globalThis, name, descriptor)
    else delete globalThis[name]
  })
}

// A controllable loader that records every shared read and its cached input.
function makeLoader() {
  const calls = []
  const load = (signal, cached) => new Promise((resolve, reject) => {
    calls.push({ signal, cached, resolve, reject })
  })
  return { load, calls }
}

function subscriber() {
  const states = []
  return { notify: (state) => states.push(state), states, last: () => states.at(-1) }
}

async function flush() {
  for (let i = 0; i < 4; i++) await Promise.resolve()
}

test('a later owner session cannot read previews stored by an earlier one', t => {
  let token = 'session-A'
  stubGlobal(t, 'localStorage', { getItem: () => token })
  const window = new EventTarget()
  stubGlobal(t, 'window', window)
  const earlier = getArtifactPreviewCache()
  earlier.set('page', sample)
  assert.equal(earlier.get('page'), sample)

  let notified
  const stop = subscribeToPreviewSession(() => { notified = getArtifactPreviewCache() })
  token = 'session-B'
  window.dispatchEvent(new Event(OWNER_TOKEN_CHANGED_EVENT))
  assert.ok(notified)
  assert.notEqual(notified, earlier)
  assert.equal(notified.get('page'), undefined)

  token = null
  const event = new Event('storage')
  Object.defineProperty(event, 'key', { value: 'token' })
  window.dispatchEvent(event)
  assert.equal(getArtifactPreviewCache(), null)
  stop()
})

test('concurrent same-key cards share one in-flight read', async t => {
  stubGlobal(t, 'localStorage', { getItem: () => 'session-shared' })
  const store = getArtifactPreviewCache()
  const key = 'shared-page'
  const { load, calls } = makeLoader()
  const a = subscriber()
  const b = subscriber()
  const closeA = openArtifactPreview(store, key, load, a.notify)
  const closeB = openArtifactPreview(store, key, load, b.notify)
  // One shared in-flight read, no duplicate work for concurrent cards.
  assert.equal(calls.length, 1)
  calls[0].resolve(sample)
  await flush()
  assert.deepEqual(a.last(), { preview: sample })
  assert.deepEqual(b.last(), { preview: sample })
  assert.equal(store.get(key), sample)
  closeA()
  closeB()
})

test('a later card after a settled success shows cache and starts one fresh shared read', async t => {
  stubGlobal(t, 'localStorage', { getItem: () => 'session-later-success' })
  const store = getArtifactPreviewCache()
  const key = 'later-page'
  const { load, calls } = makeLoader()
  const a = subscriber()
  const closeA = openArtifactPreview(store, key, load, a.notify)
  calls[0].resolve(sample)
  await flush()
  assert.deepEqual(a.last(), { preview: sample })
  // A card mounting later, while A stays subscribed, must still revalidate.
  const b = subscriber()
  const closeB = openArtifactPreview(store, key, load, b.notify)
  assert.deepEqual(b.last(), { preview: sample }) // usable cache per existing contract
  assert.equal(calls.length, 2) // exactly one new shared read
  assert.equal(calls[1].cached, sample) // version short-circuit available
  // A third card arriving while that read is in flight joins it, no new read.
  const c = subscriber()
  const closeC = openArtifactPreview(store, key, load, c.notify)
  assert.equal(calls.length, 2)
  assert.deepEqual(c.last(), { preview: sample })
  // The fresh read reports an updated version to every mounted card.
  const updated = { version: 2, html: '<p>updated</p>' }
  calls[1].resolve(updated)
  await flush()
  assert.deepEqual(a.last(), { preview: updated })
  assert.deepEqual(b.last(), { preview: updated })
  assert.deepEqual(c.last(), { preview: updated })
  assert.equal(store.get(key), updated)
  closeA()
  closeB()
  closeC()
})

test('a later card re-reads and recovers after an earlier temporary failure', async t => {
  stubGlobal(t, 'localStorage', { getItem: () => 'session-later-temporary' })
  const store = getArtifactPreviewCache()
  const key = 'recovering-page'
  const { load, calls } = makeLoader()
  const a = subscriber()
  openArtifactPreview(store, key, load, a.notify)
  calls[0].resolve({ failure: 'temporary' })
  await flush()
  assert.deepEqual(a.last(), { hidden: true })
  // A later card re-reads the key; the transient trouble has cleared.
  const b = subscriber()
  openArtifactPreview(store, key, load, b.notify)
  assert.deepEqual(b.last(), { hidden: true }) // fallback until the fresh read lands
  assert.equal(calls.length, 2)
  calls[1].resolve(sample)
  await flush()
  assert.deepEqual(a.last(), { preview: sample })
  assert.deepEqual(b.last(), { preview: sample })
  assert.equal(store.get(key), sample)
})

test('a denial contradicting a shown success hides all, then one revalidation restores on fresh success', async t => {
  stubGlobal(t, 'localStorage', { getItem: () => 'session-conflict-restore' })
  const store = getArtifactPreviewCache()
  const key = 'conflict-page'
  store.set(key, sample)
  const { load, calls } = makeLoader()
  const a = subscriber()
  const b = subscriber()
  openArtifactPreview(store, key, load, a.notify)
  openArtifactPreview(store, key, load, b.notify)
  assert.deepEqual(a.last(), { preview: sample })
  assert.deepEqual(b.last(), { preview: sample })
  assert.equal(calls.length, 1)
  assert.equal(calls[0].cached, sample)
  // The shared read denies: every mounted card hides and the cache is dropped.
  calls[0].resolve({ failure: 'unavailable' })
  await flush()
  assert.deepEqual(a.last(), { hidden: true })
  assert.deepEqual(b.last(), { hidden: true })
  assert.equal(store.get(key), undefined)
  // Exactly one fully fresh revalidation read is issued.
  assert.equal(calls.length, 2)
  assert.equal(calls[1].cached, undefined)
  const fresh = { version: 2, html: '<p>fresh</p>' }
  calls[1].resolve(fresh)
  await flush()
  assert.deepEqual(a.last(), { preview: fresh })
  assert.deepEqual(b.last(), { preview: fresh })
  assert.equal(store.get(key), fresh)
})

test('a persistent denial hides after exactly one shared revalidation, and a later card may still recover', async t => {
  stubGlobal(t, 'localStorage', { getItem: () => 'session-conflict-hide' })
  const store = getArtifactPreviewCache()
  const key = 'denied-page'
  store.set(key, sample)
  const { load, calls } = makeLoader()
  const a = subscriber()
  openArtifactPreview(store, key, load, a.notify)
  calls[0].resolve({ failure: 'unavailable' })
  await flush()
  // One shared retry on the conflicting denial.
  assert.equal(calls.length, 2)
  calls[1].resolve({ failure: 'unavailable' })
  await flush()
  assert.deepEqual(a.last(), { hidden: true })
  assert.equal(store.get(key), undefined)
  // No auto-retry loop: the single mount issues no third read on its own.
  assert.equal(calls.length, 2)
  // A later mount re-checks for recovery with one fresh shared read.
  const b = subscriber()
  openArtifactPreview(store, key, load, b.notify)
  assert.deepEqual(b.last(), { hidden: true })
  assert.equal(calls.length, 3)
  assert.equal(calls[2].cached, undefined)
  calls[2].resolve(sample)
  await flush()
  assert.deepEqual(a.last(), { preview: sample })
  assert.deepEqual(b.last(), { preview: sample })
})

test('a revalidation that fails only transiently also stays hidden', async t => {
  stubGlobal(t, 'localStorage', { getItem: () => 'session-conflict-transient' })
  const store = getArtifactPreviewCache()
  const key = 'flaky-page'
  store.set(key, sample)
  const { load, calls } = makeLoader()
  const a = subscriber()
  openArtifactPreview(store, key, load, a.notify)
  calls[0].resolve({ failure: 'unavailable' })
  await flush()
  calls[1].resolve({ failure: 'temporary' })
  await flush()
  assert.deepEqual(a.last(), { hidden: true })
  assert.equal(store.get(key), undefined)
  assert.equal(calls.length, 2)
})

test('a transient failure keeps a shown frame and the mounted card does not retry', async t => {
  stubGlobal(t, 'localStorage', { getItem: () => 'session-transient' })
  const store = getArtifactPreviewCache()
  const key = 'cached-page'
  store.set(key, sample)
  const { load, calls } = makeLoader()
  const a = subscriber()
  openArtifactPreview(store, key, load, a.notify)
  assert.deepEqual(a.last(), { preview: sample })
  calls[0].resolve({ failure: 'temporary' })
  await flush()
  // The good frame stays; a momentary hiccup must not blank it, and the same
  // mount issues no retry of its own.
  assert.deepEqual(a.last(), { preview: sample })
  assert.equal(store.get(key), sample)
  assert.equal(calls.length, 1)
})

test('a first-load failure with nothing shown hides without revalidation', async t => {
  stubGlobal(t, 'localStorage', { getItem: () => 'session-first-fail' })
  const store = getArtifactPreviewCache()
  const key = 'missing-page'
  const { load, calls } = makeLoader()
  const a = subscriber()
  openArtifactPreview(store, key, load, a.notify)
  assert.equal(a.states.length, 0)
  calls[0].resolve({ failure: 'unavailable' })
  await flush()
  assert.deepEqual(a.last(), { hidden: true })
  // Nothing to contradict, so no revalidation is issued.
  assert.equal(calls.length, 1)
})

test('unmounting the last card aborts the shared read and notifies nobody late', async t => {
  stubGlobal(t, 'localStorage', { getItem: () => 'session-unmount' })
  const store = getArtifactPreviewCache()
  const key = 'unmount-page'
  const { load, calls } = makeLoader()
  const a = subscriber()
  const close = openArtifactPreview(store, key, load, a.notify)
  assert.equal(calls[0].signal.aborted, false)
  close()
  assert.equal(calls[0].signal.aborted, true)
  calls[0].resolve(sample)
  await flush()
  assert.equal(a.states.length, 0)
  assert.equal(store.get(key), undefined)
})

test('the cache keeps recent previews, evicts the oldest, and drops oversized pages', async t => {
  stubGlobal(t, 'localStorage', { getItem: () => 'session-bounded' })
  const store = getArtifactPreviewCache()
  for (let i = 0; i < 12; i++) {
    const { load, calls } = makeLoader()
    const close = openArtifactPreview(store, String(i), load, () => {})
    calls[0].resolve({ version: 1, html: `page-${i}` })
    await flush()
    close()
  }
  assert.equal(store.size, 12)
  // Touch '0' so it becomes the most recently used entry, then close at once.
  openArtifactPreview(store, '0', makeLoader().load, () => {})()
  // A thirteenth success evicts the oldest remaining key ('1'), not '0'.
  const thirteenth = makeLoader()
  const close = openArtifactPreview(store, '12', thirteenth.load, () => {})
  thirteenth.calls[0].resolve({ version: 1, html: 'page-12' })
  await flush()
  close()
  assert.equal(store.size, 12)
  assert.ok(store.get('0'))
  assert.equal(store.get('1'), undefined)
  assert.ok(store.get('12'))
  // An oversized page renders but is never retained.
  const big = makeLoader()
  const seen = subscriber()
  const closeBig = openArtifactPreview(store, 'oversized', big.load, seen.notify)
  const large = { version: 1, html: 'x'.repeat(256 * 1024 + 1) }
  big.calls[0].resolve(large)
  await flush()
  assert.deepEqual(seen.last(), { preview: large })
  assert.equal(store.get('oversized'), undefined)
  closeBig()
})

test('an embedded chat renders a preview but never retains or coordinates', async t => {
  stubGlobal(t, 'localStorage', { getItem: () => null })
  const { load, calls } = makeLoader()
  const a = subscriber()
  const close = openArtifactPreview(null, 'embed-page', load, a.notify)
  assert.equal(calls.length, 1)
  calls[0].resolve(sample)
  await flush()
  assert.deepEqual(a.last(), { preview: sample })
  // An embedded denial simply hides, with no shared cache to invalidate.
  const b = subscriber()
  const { load: load2, calls: calls2 } = makeLoader()
  openArtifactPreview(null, 'embed-page', load2, b.notify)
  calls2[0].resolve({ failure: 'unavailable' })
  await flush()
  assert.deepEqual(b.last(), { hidden: true })
  close()
})

test('an embedded chat has no owner preview cache', () => {
  beginEphemeralAuth()
  setEphemeralAuthSession('embed-session', 'embed-instance')
  assert.equal(getArtifactPreviewCache(), null)
})
