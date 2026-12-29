/* Keeps a held item's finger from becoming a scroll.

   The browser decides whether a touch can still be taken away from it as the
   finger lands. A listener added later, once a hold is recognized, reaches some
   phones too late: moving a held pin up or down then scrolls the list and
   cancels the drag. So a draggable item in a scrolling list listens from the
   start, and only cancels movement while its own hold is active. Every quicker
   swipe is left alone and scrolls natively. */
import { useLayoutEffect } from 'react'

const heldSources = new WeakSet()

// Holds panning back on `source` until the returned release runs.
export function reserveHeldTouchPan(source) {
  heldSources.add(source)
  return () => heldSources.delete(source)
}

export function watchHeldTouchPan(source) {
  const preventHeldPan = event => {
    if (heldSources.has(source) && event.touches.length === 1) event.preventDefault()
  }
  source.addEventListener('touchmove', preventHeldPan, { passive: false })
  return () => source.removeEventListener('touchmove', preventHeldPan)
}

export default function useHeldTouchPan(sourceRef, enabled = true) {
  useLayoutEffect(() => (
    enabled && sourceRef.current ? watchHeldTouchPan(sourceRef.current) : undefined
  ), [enabled, sourceRef])
}
