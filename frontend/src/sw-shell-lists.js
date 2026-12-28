// Require live list evidence while retaining successful responses for offline viewing.
import { Strategy } from 'workbox-strategies/Strategy.js'

// Asks the server whether the offline copy is still the current list. A 304 is
// the server's own live answer, so the copy then stands in for the download it
// saved. The server tags a list to opt in (GET /api/apps/); the copy lives only
// in this cache, which logout wipes, never in the browser's HTTP cache.
export const reuseUnchangedList = cacheName => ({
  requestWillFetch: async ({ request, state }) => {
    const cache = await caches.open(cacheName).catch(() => null)
    const copy = await cache?.match(request.url).catch(() => null)
    const etag = copy?.headers.get('ETag')
    if (!etag) return request
    state.copy = copy
    const headers = new Headers(request.headers)
    headers.set('If-None-Match', etag)
    return new Request(request, { headers })
  },
  fetchDidSucceed: async ({ response, state }) => (response.status === 304 && state.copy) || response,
})

export class LiveShellList extends Strategy {
  async _handle(request, handler) {
    const response = await handler.fetch(request)
    request.signal.throwIfAborted()
    // CacheStorage is an optional offline copy, not a condition of live success.
    // Workbox owns response eligibility and extends the fetch event for the write.
    handler.waitUntil(handler.cachePut(request, response.clone()).catch(() => false))
    return response
  }
}
