/* Keep only small prepared previews in the current owner's browser session. */

import { getAuthSessionCacheKey, getToken, OWNER_TOKEN_CHANGED_EVENT } from '../../../api/client.js'

const MAX_PREVIEWS = 12
// Do not retain large, self-contained pages (for example with embedded photos).
const MAX_PREVIEW_CHARS = 256 * 1024
let ownerToken = null
let cache = null
// One shared read lifecycle per key, scoped to the owner's cache instance.
const channels = new WeakMap()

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

function readCachedPreview(store, key) {
  const preview = store?.get(key)
  if (preview) {
    // Keep recently used previews ahead of eviction.
    store.delete(key)
    store.set(key, preview)
  }
  return preview
}

function storeCachedPreview(store, key, preview) {
  if (!store) return
  store.delete(key)
  if (preview.html.length <= MAX_PREVIEW_CHARS) {
    store.set(key, preview)
    if (store.size > MAX_PREVIEWS) store.delete(store.keys().next().value)
  }
}

function channelFor(store, key) {
  let keyed = channels.get(store)
  if (!keyed) {
    keyed = new Map()
    channels.set(store, keyed)
  }
  let channel = keyed.get(key)
  if (!channel) {
    channel = {
      store,
      key,
      subscribers: new Set(),
      controller: null,
      revalidating: false,
      state: null, // { preview } | { hidden: true }
    }
    keyed.set(key, channel)
  }
  return channel
}

function publish(channel, state) {
  channel.state = state
  for (const notify of channel.subscribers) notify(state)
}

// A fresh success is the only authority that restores a preview. A transient
// hiccup keeps a good frame; once a conflict has hidden the key, nothing but a
// fresh success may bring it back.
function onTransientFailure(channel, revalidation) {
  if (channel.revalidating || revalidation) {
    channel.store?.delete(channel.key)
    channel.revalidating = false
    publish(channel, { hidden: true })
    return
  }
  // A momentary read failure must not blank an already-shown frame.
  if (channel.state?.preview) return
  publish(channel, { hidden: true })
}

// A denial that contradicts an already-shown success cannot be trusted against
// it (client read order is not server permission order). Hide every mounted
// card, discard the cached frame and the pending read, and settle the key with
// exactly one shared fresh revalidation.
function onDenial(channel, load, revalidation) {
  const contradictsShown = Boolean(channel.state?.preview) && !revalidation
  channel.store?.delete(channel.key)
  if (contradictsShown) {
    channel.revalidating = true
    publish(channel, { hidden: true })
    runSharedRead(channel, load, true)
    return
  }
  channel.revalidating = false
  publish(channel, { hidden: true })
}

function runSharedRead(channel, load, revalidation) {
  const store = channel.store
  const controller = new AbortController()
  channel.controller = controller
  const cached = revalidation ? undefined : readCachedPreview(store, channel.key)
  Promise.resolve(load(controller.signal, cached)).then(
    (result) => {
      if (controller.signal.aborted || (store && store !== getArtifactPreviewCache())) return
      channel.controller = null
      if (result && result.failure) {
        if (result.failure === 'unavailable') onDenial(channel, load, revalidation)
        else onTransientFailure(channel, revalidation)
        return
      }
      storeCachedPreview(store, channel.key, result)
      channel.revalidating = false
      publish(channel, { preview: result })
    },
    () => {
      if (controller.signal.aborted) return
      channel.controller = null
      onTransientFailure(channel, revalidation)
    },
  )
}

// Subscribe one mounted card to the shared per-key preview lifecycle. `load`
// performs the actual read: load(signal, cached) resolves to a preview record
// ({ version, html }) or { failure: 'temporary' | 'unavailable' }. `notify`
// receives { preview } or { hidden: true }. Returns an unsubscribe for unmount.
export function openArtifactPreview(store, key, load, notify) {
  if (!store) {
    // Embedded chats may render, but never retain or coordinate.
    const controller = new AbortController()
    Promise.resolve(load(controller.signal, undefined)).then(
      (result) => {
        if (controller.signal.aborted) return
        notify(result && result.failure ? { hidden: true } : { preview: result })
      },
      () => { if (!controller.signal.aborted) notify({ hidden: true }) },
    )
    return () => controller.abort()
  }
  const channel = channelFor(store, key)
  channel.subscribers.add(notify)
  if (channel.state) {
    notify(channel.state)
  } else {
    const cached = readCachedPreview(store, key)
    if (cached) publish(channel, { preview: cached })
  }
  // Share only concurrent reads: a card arriving while a read is in flight
  // joins it, while a card arriving after one settles shows any usable cache
  // and starts one new shared read (the page may have changed between mounts).
  if (!channel.controller) runSharedRead(channel, load, false)
  return () => {
    channel.subscribers.delete(notify)
    if (channel.subscribers.size) return
    channel.controller?.abort()
    channels.get(store)?.delete(key)
  }
}
