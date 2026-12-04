/* A bounded least-recently-used memo from a rendering's source text to its
   finished HTML (highlighted code, sanitised KaTeX). Chat history remounts
   the same blocks on every scroll, chat switch and answer handoff, so caching
   across component instances saves far more than per-instance memoisation.
   It is bounded twice: by entry count and by the characters it holds (keys
   plus values), because one pasted log can be megabytes. An entry larger than
   the character budget is returned uncached rather than evicting everything. */
export function createRenderCache({ maxEntries, maxChars }) {
  const entries = new Map()
  let chars = 0

  function evictOldest() {
    const [oldestKey, oldestValue] = entries.entries().next().value
    entries.delete(oldestKey)
    chars -= oldestKey.length + oldestValue.length
  }

  return {
    /** The cached value for `key`, computing and keeping it on a miss. A
     *  compute that returns null (not ready yet) is not cached. */
    read(key, compute) {
      const hit = entries.get(key)
      if (hit !== undefined) {
        // Re-insert so Map order tracks recency.
        entries.delete(key)
        entries.set(key, hit)
        return hit
      }
      const value = compute()
      if (value == null) return null
      const size = key.length + value.length
      if (size > maxChars) return value
      entries.set(key, value)
      chars += size
      while (entries.size > maxEntries || chars > maxChars) evictOldest()
      return value
    },
    get size() { return entries.size },
    clear() {
      entries.clear()
      chars = 0
    },
  }
}
