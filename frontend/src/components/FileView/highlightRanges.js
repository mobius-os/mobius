/* Paints text ranges with the CSS Highlight API, which leaves the file's own
   elements alone. Each name is styled by a ::highlight() rule. */

/** Paints `ranges` until the returned function is called. Two panes can use one
 *  name at once, so each adds and removes only its own ranges. */
export function highlightRanges(name, ranges, priority = 0) {
  const { CSS, Highlight } = globalThis
  const registry = CSS?.highlights
  if (!registry || !Highlight) return () => {}
  if (!registry.has(name)) {
    const created = new Highlight()
    created.priority = priority
    registry.set(name, created)
  }
  const highlight = registry.get(name)
  ranges.forEach(range => highlight.add(range))
  return () => ranges.forEach(range => highlight.delete(range))
}
