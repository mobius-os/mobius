/** Bring `target` (an element or Range) into a scroller's view, a third of the
 *  way down, unless it is already comfortably visible. */
export function revealInScroller(scroller, target, { always = false } = {}) {
  const box = scroller.getBoundingClientRect()
  const at = target.getBoundingClientRect()
  const margin = 32
  if (!always && at.top >= box.top + margin && at.bottom <= box.bottom - margin) return
  // Client pixels to the scroller's own, whatever zoom is in force.
  const ratio = scroller.offsetHeight / (box.height || 1)
  scroller.scrollTop += (at.top - box.top - box.height / 3) * ratio
}
