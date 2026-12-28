import { useLayoutEffect, useState } from 'react'

// Whether `element` is narrower than `width`, kept current as it resizes. A
// project can sit in a narrow pane on a wide screen, so this follows the
// project's own width rather than the window's. Measured before paint, so a
// narrow pane never flashes the wide layout. Null until first measured.
export default function useNarrowerThan(element, width) {
  const [narrow, setNarrow] = useState(null)
  useLayoutEffect(() => {
    if (!element || typeof ResizeObserver === 'undefined') return undefined
    const measure = () => setNarrow(element.getBoundingClientRect().width < width)
    measure()
    const observer = new ResizeObserver(measure)
    observer.observe(element)
    return () => observer.disconnect()
  }, [element, width])
  return narrow
}
