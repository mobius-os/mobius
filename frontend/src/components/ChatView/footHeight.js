/* What the foot's rows open draws over the chat: the transcript keeps the
   clearance it had with everything closed, so opening the Goal, a wait, a list
   or a queued message never moves the text (FootRise.jsx). */

// Lists that scroll inside the foot; they keep their lower end in place, so
// what does not fit goes above the top edge.
export const FOOT_SCROLLER = '.chat__handoffs, .queued__items'
const OPENED = '.chat__foot-rise:not([data-reserved])'

// The laid-out height with its fraction, which offsetHeight rounds away: two
// rounded heights would leave a pixel over. Transforms do not change it.
const heightOf = node => Number.parseFloat(getComputedStyle(node).height)

// How much of a list is scrolled out of sight, inside its padding and borders.
const hiddenIn = scroller => {
  const style = getComputedStyle(scroller)
  const edges = [style.paddingTop, style.paddingBottom, style.borderTopWidth, style.borderBottomWidth]
  const inside = edges.reduce((left, edge) => left - (Number.parseFloat(edge) || 0), Number.parseFloat(style.height))
  return Math.max(0, heightOf(scroller.firstElementChild) - inside)
}

/** The foot's height with everything its rows opened taken out. */
export function restingFootHeight(foot) {
  const opened = [...foot.querySelectorAll(OPENED)].filter(region => !region.parentElement.closest(OPENED))
  if (!opened.length) return foot.offsetHeight
  const byScroller = new Map()
  for (const region of opened) {
    const scroller = region.closest(FOOT_SCROLLER)
    byScroller.set(scroller, (byScroller.get(scroller) || 0) + heightOf(region))
  }
  let height = heightOf(foot)
  // A full list grew by less than what opened in it; the rest is scrolled off.
  for (const [scroller, grown] of byScroller) {
    height -= scroller ? Math.max(0, grown - hiddenIn(scroller)) : grown
  }
  return Math.round(height)
}
