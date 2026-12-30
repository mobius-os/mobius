/* A component in a chunk of its own: outside the first paint, yet downloaded
 * once the page is idle, before the owner first opens it. */
import { lazy } from 'react'

// Safari has no idle callback.
export const whenIdle = globalThis.requestIdleCallback ?? (callback => setTimeout(callback, 500))

/**
 * `load` downloads the chunk, `loaded` is its component or null until then,
 * and `Component` renders it inside a Suspense boundary.
 *
 * A plain React.lazy shows its fallback even when the chunk is already here,
 * because a Promise never settles at once, and React keeps a fallback it has
 * shown for 300 ms. So a loaded chunk is handed over as a thenable that
 * settles at once, and `Component` then renders without its fallback.
 */
export function idleChunk(importModule) {
  let loaded = null
  const load = async () => {
    loaded = await importModule()
    return loaded
  }
  return {
    load,
    loaded: () => loaded?.default ?? null,
    Component: lazy(() => (loaded ? { then: resolve => resolve(loaded) } : load())),
  }
}
