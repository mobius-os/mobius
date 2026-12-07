/* Keep only small prepared previews in the current owner's browser session. */

import { getAuthSessionCacheKey, getToken, OWNER_TOKEN_CHANGED_EVENT } from '../../../api/client.js'

const MAX_PREVIEWS = 12
// Do not retain large, self-contained pages (for example with embedded photos).
const MAX_PREVIEW_CHARS = 256 * 1024
let ownerToken = null
let cache = null
const activeReads = new WeakMap()

export function getArtifactPreviewCache() {
  const token = getAuthSessionCacheKey() === 'owner' ? getToken() : null
  if (ownerToken !== token) {
    cache?.clear()
    ownerToken = token
    cache = token ? new Map() : null
  }
  return cache
}

export function subscribeToPreviewSession(notify) {
  function onStorage(event) {
    if (event.key === 'token' || event.key === null) notify()
  }
  window.addEventListener(OWNER_TOKEN_CHANGED_EVENT, notify)
  window.addEventListener('storage', onStorage)
  return () => {
    window.removeEventListener(OWNER_TOKEN_CHANGED_EVENT, notify)
    window.removeEventListener('storage', onStorage)
  }
}

export function readArtifactPreview(cache, key) {
  const preview = cache?.get(key)
  if (preview) {
    cache.delete(key)
    cache.set(key, preview)
  }
  return preview
}

export function rememberArtifactPreview(cache, key, preview, read) {
  if (!cache || cache !== getArtifactPreviewCache() || read?.invalidated) return
  cache.delete(key)
  if (preview.html.length > MAX_PREVIEW_CHARS) return
  cache.set(key, preview)
  if (cache.size > MAX_PREVIEWS) cache.delete(cache.keys().next().value)
}

// A definitive denial wins over every older same-key read, including cards
// already painted from the cache. Registrations live only while cards mount.
export function trackArtifactPreviewRead(cache, key, onUnavailable) {
  if (!cache) return { invalidated: false, finish() {} }
  let keys = activeReads.get(cache)
  if (!keys) {
    keys = new Map()
    activeReads.set(cache, keys)
  }
  let reads = keys.get(key)
  if (!reads) {
    reads = new Set()
    keys.set(key, reads)
  }
  const read = {
    invalidated: false,
    finish() {
      reads.delete(read)
      if (!reads.size) keys.delete(key)
    },
    onUnavailable,
  }
  reads.add(read)
  return read
}

export function invalidateArtifactPreview(cache, key) {
  if (!cache || cache !== getArtifactPreviewCache()) return
  cache.delete(key)
  for (const read of activeReads.get(cache)?.get(key) || []) {
    read.invalidated = true
    read.onUnavailable()
  }
}
