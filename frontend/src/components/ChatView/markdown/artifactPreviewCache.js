/* Keep only small prepared previews in the current owner's browser session. */

import { getAuthSessionCacheKey, getToken, OWNER_TOKEN_CHANGED_EVENT } from '../../../api/client.js'

const MAX_PREVIEWS = 12
// Do not retain large, self-contained pages (for example with embedded photos).
const MAX_PREVIEW_CHARS = 256 * 1024
let ownerToken = null
let cache = null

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

export function rememberArtifactPreview(cache, key, preview) {
  if (!cache || cache !== getArtifactPreviewCache()) return
  cache.delete(key)
  if (preview.html.length > MAX_PREVIEW_CHARS) return
  cache.set(key, preview)
  if (cache.size > MAX_PREVIEWS) cache.delete(cache.keys().next().value)
}
