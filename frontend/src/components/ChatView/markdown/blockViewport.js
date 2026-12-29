/* Where a passive block is relative to the viewport. `near` (within a 400 px
   prefetch margin) decides whether it may have a hidden frame; `distance`
   (from the viewport's centre) ranks blocks competing for an app's idle
   slots. The distance is measured, not remembered from when the block crossed
   the margin: on entry and then at most once per animation frame while the
   page scrolls or resizes. */
import { useContext, useEffect, useLayoutEffect, useState } from 'react'
import { ChatSurfaceHiddenContext } from '../chatSurfaceHiddenContext.js'

export const NEAR_MARGIN = '400px 0px'

export function viewportDistance(rect, viewportHeight) {
  return Math.round(Math.abs((rect.top + rect.bottom) / 2 - viewportHeight / 2))
}

/** Reports whether `node` is in view, or within `margin` of it. Silent while its
 *  chat is off screen: the browser skips such a chat and would report everything
 *  in it as out of view, and a chat shown again must have its blocks as they
 *  were left, from its first frame. Keep `report` stable. */
export function useViewReports(node, report, margin = '0px') {
  const hidden = useContext(ChatSurfaceHiddenContext)
  useLayoutEffect(() => {
    if (!node || hidden || typeof IntersectionObserver === 'undefined') return undefined
    const observer = new IntersectionObserver(entries => report(entries.at(-1).isIntersecting), { rootMargin: margin })
    observer.observe(node)
    return () => observer.disconnect()
  }, [node, hidden, report, margin])
}

/** A callback ref, so the observer follows whichever section is mounted. */
export function useNearViewport() {
  const [node, setNode] = useState(null)
  const [near, setNear] = useState(false)
  const [distance, setDistance] = useState(Infinity)
  const hidden = useContext(ChatSurfaceHiddenContext)
  useViewReports(node, setNear, NEAR_MARGIN)
  useEffect(() => {
    if (!node || !near || hidden) return undefined
    let frame = null
    const measure = () => {
      frame = null
      setDistance(viewportDistance(node.getBoundingClientRect(), window.innerHeight))
    }
    const schedule = () => { if (frame === null) frame = requestAnimationFrame(measure) }
    measure()
    window.addEventListener('scroll', schedule, { capture: true, passive: true })
    window.addEventListener('resize', schedule, { passive: true })
    return () => {
      if (frame !== null) cancelAnimationFrame(frame)
      window.removeEventListener('scroll', schedule, { capture: true })
      window.removeEventListener('resize', schedule)
    }
  }, [node, near, hidden])
  return [setNode, { near, distance: near ? distance : Infinity }]
}
