export const LOW_MEMORY_APP_CACHE_MAX = 4
export const BASE_APP_CACHE_MAX = 6
export const HIGH_MEMORY_APP_CACHE_MAX = 10

/**
 * Keep the established six-frame budget unless the browser positively reports
 * a memory tier through the Device Memory API. Unknown devices (including
 * browsers that omit the API) must not take on additional iframe pressure, and
 * must not lose warm frames on a guess either.
 *
 * The API rounds down to a power of two, so a reported 4 means at least 4 GB
 * (most current mid-range phones report 4) and keeps six frames. Only a device
 * reporting 2 GB or less, which has under 4 GB, keeps four: every hidden frame
 * holds its own React and app heap, and on such a device the browser
 * discarding the whole shell costs far more than remounting an old app.
 */
export function appFrameCacheMaxForDeviceMemory(deviceMemoryGb) {
  if (!Number.isFinite(deviceMemoryGb)) return BASE_APP_CACHE_MAX
  if (deviceMemoryGb >= 8) return HIGH_MEMORY_APP_CACHE_MAX
  if (deviceMemoryGb < 4) return LOW_MEMORY_APP_CACHE_MAX
  return BASE_APP_CACHE_MAX
}

export function deriveRenderedAppIds({
  visibleAppIds,
  singleScreen,
  warmIds,
  max = BASE_APP_CACHE_MAX,
}) {
  const result = new Set()
  for (const id of visibleAppIds) result.add(String(id))
  if (singleScreen?.kind === 'app') result.add(String(singleScreen.id))
  for (const id of warmIds) {
    if (result.size >= max) break
    result.add(String(id))
  }
  return [...result].sort((a, b) => Number(a) - Number(b))
}
