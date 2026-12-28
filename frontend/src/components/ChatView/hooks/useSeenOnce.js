/* True once an element has come within `margin` of view, and from then on, so
   expensive previews load only when the reader gets near them. */
import { useEffect, useState } from 'react'

/** `rootSelector` names the scrolling ancestor to measure against: a margin
 * around the window cannot reach through that ancestor's overflow clip, so
 * without it nothing loads ahead of the scroll. */
export function useSeenOnce(ref, { margin = '180px', rootSelector } = {}) {
  const [seen, setSeen] = useState(false)
  useEffect(() => {
    const element = ref.current
    if (!element || typeof IntersectionObserver === 'undefined') {
      setSeen(true)
      return undefined
    }
    const observer = new IntersectionObserver(entries => {
      if (entries.some(entry => entry.isIntersecting)) {
        setSeen(true)
        observer.disconnect()
      }
    }, { root: rootSelector ? element.closest(rootSelector) : null, rootMargin: margin })
    observer.observe(element)
    return () => observer.disconnect()
  }, [ref, margin, rootSelector])
  return seen
}
