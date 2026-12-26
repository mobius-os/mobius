/* What the foot's rows open draws over the chat: the transcript keeps the
   clearance it had with everything closed, so opening the Goal, a wait, a list
   or a queued message never moves the text (FootRise.jsx). */

// Lists that scroll inside the foot; they keep their lower end in place, so
// what does not fit goes above the top edge.
export const FOOT_SCROLLER = '.chat__handoffs, .queued__items'
const OPENED = '.chat__foot-rise:not([data-reserved])'
const ROW_OPENED = '.chat__wait-card > .chat__foot-rise, .queued__row > .chat__foot-rise'

// The laid-out height with its fraction, which offsetHeight rounds away: two
// rounded heights would leave a pixel over. Transforms do not change it.
const heightOf = node => Number.parseFloat(getComputedStyle(node).height)
const total = nodes => nodes.reduce((sum, node) => sum + heightOf(node), 0)

const openRows = (list, without) => [...list.querySelectorAll(ROW_OPENED)]
  .filter(row => !without.some(region => region.contains(row)))

/** A full list makes room for what its rows open by growing over the chat, by
 *  no more than that: growing further would leave less to scroll and shift the
 *  tapped row. ChatView.css caps it. */
export function growList(list, closing) {
  list.style.setProperty('--foot-list-grown', `${total(openRows(list, closing ? [closing] : []))}px`)
}

/** How tall a list would be without `regions`, which are open in it. */
export function listHeightWithout(list, regions) {
  const style = getComputedStyle(list)
  const px = name => Number.parseFloat(style.getPropertyValue(name)) || 0
  const edges = px('padding-top') + px('padding-bottom') + px('border-top-width') + px('border-bottom-width')
  const content = heightOf(list.firstElementChild) - total(regions) + edges
  // max-height is min(rest * lift, rest + grown); so is what it would become.
  const [lift, max] = [px('--foot-list-lift') || 1, px('max-height') || Infinity]
  const rest = Math.max(max / lift, max - px('--foot-list-grown'))
  return Math.min(content, rest * lift, rest + total(openRows(list, regions)))
}

/** The foot's height with everything its rows opened taken out. */
export function restingFootHeight(foot) {
  const opened = [...foot.querySelectorAll(OPENED)].filter(region => !region.parentElement.closest(OPENED))
  if (!opened.length) return foot.offsetHeight
  const byList = new Map()
  for (const region of opened) {
    const list = region.closest(FOOT_SCROLLER)
    byList.set(list, [...(byList.get(list) || []), region])
  }
  let height = heightOf(foot)
  for (const [list, regions] of byList) {
    height -= list
      ? heightOf(list) - listHeightWithout(list, regions)
      : total(regions)
  }
  return Math.round(height)
}
