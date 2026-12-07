/* Private Pages previews must stay bounded and belong to one owner session. */

import assert from 'node:assert/strict'
import { test } from 'node:test'
import {
  getArtifactPreviewCache, invalidateArtifactPreview, readArtifactPreview,
  rememberArtifactPreview, subscribeToPreviewSession, trackArtifactPreviewRead,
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

test('a later owner cannot read previews or store late results from an earlier session', t => {
  let token = 'session-A'
  stubGlobal(t, 'localStorage', { getItem: () => token })
  const window = new EventTarget()
  stubGlobal(t, 'window', window)
  const original = getArtifactPreviewCache()
  rememberArtifactPreview(original, 'page', sample)
  assert.equal(readArtifactPreview(original, 'page'), sample)

  let notified
  const stop = subscribeToPreviewSession(() => { notified = getArtifactPreviewCache() })
  token = 'session-B'
  window.dispatchEvent(new Event(OWNER_TOKEN_CHANGED_EVENT))
  assert.ok(notified)
  assert.notEqual(notified, original)
  assert.equal(readArtifactPreview(notified, 'page'), undefined)
  rememberArtifactPreview(original, 'page', sample)
  assert.equal(readArtifactPreview(original, 'page'), undefined)

  token = null
  const event = new Event('storage')
  Object.defineProperty(event, 'key', { value: 'token' })
  window.dispatchEvent(event)
  assert.equal(notified, null)
  stop()
})

test('repeat reads keep recent previews and do not retain oversized pages', t => {
  stubGlobal(t, 'localStorage', { getItem: () => 'session-C' })
  const cache = getArtifactPreviewCache()
  for (let i = 0; i < 12; i++) rememberArtifactPreview(cache, String(i), sample)
  assert.equal(readArtifactPreview(cache, '0'), sample)
  rememberArtifactPreview(cache, 'fresh', sample)
  assert.equal(readArtifactPreview(cache, '0'), sample)
  assert.equal(readArtifactPreview(cache, '1'), undefined)
  rememberArtifactPreview(cache, 'fresh', { version: 2, html: 'a'.repeat(256 * 1024 + 1) })
  assert.equal(readArtifactPreview(cache, 'fresh'), undefined)
})

test('a later denial invalidates mounted cards and rejects an older same-key completion', t => {
  stubGlobal(t, 'localStorage', { getItem: () => 'session-ordering' })
  const cache = getArtifactPreviewCache()
  const key = 'page-ordering'
  let olderUnavailable = 0
  let newerUnavailable = 0
  const older = trackArtifactPreviewRead(cache, key, () => { olderUnavailable++ })
  const newer = trackArtifactPreviewRead(cache, key, () => { newerUnavailable++ })
  rememberArtifactPreview(cache, key, sample)
  invalidateArtifactPreview(cache, key)
  assert.equal(olderUnavailable, 1)
  assert.equal(newerUnavailable, 1)
  assert.equal(older.invalidated, true)
  assert.equal(newer.invalidated, true)
  assert.equal(readArtifactPreview(cache, key), undefined)
  rememberArtifactPreview(cache, key, sample, older)
  assert.equal(readArtifactPreview(cache, key), undefined)
  older.finish()
  newer.finish()
  const afterDenial = trackArtifactPreviewRead(cache, key, () => {})
  assert.equal(afterDenial.invalidated, false)
  afterDenial.finish()
})

test('a slower older success cannot replace a newer same-key success', t => {
  stubGlobal(t, 'localStorage', { getItem: () => 'session-success-order' })
  const cache = getArtifactPreviewCache()
  const key = 'duplicate-page'
  const older = trackArtifactPreviewRead(cache, key, () => {})
  const newer = trackArtifactPreviewRead(cache, key, () => {})
  const first = { version: 1, html: '<p>old</p>' }
  const latest = { version: 2, html: '<p>new</p>' }
  assert.equal(rememberArtifactPreview(cache, key, latest, newer), latest)
  newer.finish()
  // A later temporary failure does not invalidate the successful result.
  const failedLater = trackArtifactPreviewRead(cache, key, () => {})
  failedLater.finish()
  assert.equal(rememberArtifactPreview(cache, key, first, older), latest)
  assert.equal(readArtifactPreview(cache, key), latest)
  invalidateArtifactPreview(cache, key)
  assert.equal(older.invalidated, true)
  assert.equal(readArtifactPreview(cache, key), undefined)
  older.finish()
})

test('temporary failures do not supersede an older success, and read ordering cleans up', t => {
  stubGlobal(t, 'localStorage', { getItem: () => 'session-temporary-order' })
  const cache = getArtifactPreviewCache()
  const key = 'duplicate-page'
  const older = trackArtifactPreviewRead(cache, key, () => {})
  const failedNewer = trackArtifactPreviewRead(cache, key, () => {})
  // The newer request failed temporarily, so it never calls remember.
  failedNewer.finish()
  assert.equal(rememberArtifactPreview(cache, key, sample, older), sample)
  older.finish()
  const next = trackArtifactPreviewRead(cache, key, () => {})
  const refreshed = { version: 2, html: '<p>refreshed</p>' }
  assert.equal(rememberArtifactPreview(cache, key, refreshed, next), refreshed)
  assert.equal(readArtifactPreview(cache, key), refreshed)
  next.finish()
})

test('uncached and oversized successes still render, while oversized newer success wins', t => {
  stubGlobal(t, 'localStorage', { getItem: () => 'session-oversized-order' })
  const cache = getArtifactPreviewCache()
  const key = 'oversized-page'
  const older = trackArtifactPreviewRead(cache, key, () => {})
  const newer = trackArtifactPreviewRead(cache, key, () => {})
  const large = { version: 2, html: 'x'.repeat(256 * 1024 + 1) }
  assert.equal(rememberArtifactPreview(cache, key, large, newer), large)
  assert.equal(readArtifactPreview(cache, key), undefined)
  assert.equal(rememberArtifactPreview(cache, key, sample, older), large)
  assert.equal(older.latestPreview(), large)
  newer.finish()
  older.finish()
  assert.equal(rememberArtifactPreview(null, key, sample), sample)
})

test('an embedded chat has no owner preview cache', () => {
  beginEphemeralAuth()
  setEphemeralAuthSession('embed-session', 'embed-instance')
  assert.equal(getArtifactPreviewCache(), null)
})
