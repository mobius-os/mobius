/**
 * Serve the current shell while online and one coherent precached generation
 * while offline. Navigation HTML is never written to a second runtime cache.
 */

/**
 * The browser's navigation preload, when it produced a usable full document.
 *
 * Navigation preload starts the document request in parallel with waking the
 * service worker, so an installed launch no longer pays worker start-up before
 * its network round-trip. The preload is an ordinary navigation request: the
 * shell document is `no-cache`, so it always revalidates with the server and
 * stays exactly as fresh as the explicit reload fetch it replaces.
 *
 * Resolves `null` when there is no preload or it is not a 200 (the caller
 * then makes its own request, exactly as before preload existed). Rejects when
 * the network is unreachable or the preload outlives `timeoutMs`, which callers
 * treat like their own failed fetch rather than trying the network twice.
 */
export async function usableNavigationPreload(preloadResponse, timeoutMs) {
  if (!preloadResponse) return null
  let timer
  try {
    const response = await Promise.race([
      preloadResponse,
      new Promise((_, reject) => {
        timer = setTimeout(() => reject(new Error('sw-preload-timeout')), timeoutMs)
      }),
    ])
    return response?.status === 200 ? response : null
  } finally {
    clearTimeout(timer)
  }
}

export async function serveShellNavigation({
  request,
  preloadResponse,
  timeoutMs,
  fetchFresh,
  matchPrecache,
  errorResponse,
}) {
  try {
    const response = (await usableNavigationPreload(preloadResponse, timeoutMs))
      || await fetchFresh(request)
    if (response?.ok) return response
  } catch { /* offline — use the coherent precached generation below */ }
  return (
    (await matchPrecache('/index.html'))
    || (await matchPrecache('/offline.html'))
    || errorResponse()
  )
}
