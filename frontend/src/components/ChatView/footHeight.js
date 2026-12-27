/* What the foot's rows open draws over the chat: the transcript keeps the
   clearance it had with everything closed, so opening the Goal, a wait, a list
   or a queued message never moves the text (FootRise.jsx). */

// Lists that scroll inside the foot; they keep their lower end in place, so
// what does not fit goes above the top edge.
export const FOOT_SCROLLER = '.chat__handoffs, .queued__items'
const OPENED = '.chat__foot-rise:not([data-reserved])'
const RESERVED = '.chat__foot-rise[data-reserved]'
const ROW_OPENED = '.chat__wait-card > .chat__foot-rise, .queued__row > .chat__foot-rise'

// The laid-out height with its fraction, which offsetHeight rounds away: two
// rounded heights would leave a pixel over. Transforms do not change it.
const heightOf = node => Number.parseFloat(getComputedStyle(node).height)
const total = nodes => nodes.reduce((sum, node) => sum + heightOf(node), 0)

// Open rows share the room above the closed foot, so nothing they open can push
// a row off the top of the chat, where no scroll reaches it.
const TOP_GAP = 8
// The jump to the latest message and the nudges float above the foot's top edge.
export const FOOT_FLOATING = '.chat__floating-actions'
// Left for each row above, so that one still has something to show when tapped.
const SPARE = 96
// The least a list, and what the top row opens, keep in a very short chat.
const LIST_LEAST = 96
const TOP_LEAST = 48
// Set on the foot while a helper's conversation stands on it (useRiseFromFoot).
const PREVIEWING = 'data-previewing'
// The share of the pane that conversation keeps, with the margin above it.
const PREVIEW_SHARE = 0.45

/** The foot's opened regions (not those inside another), and its lists from the
 *  bottom up with their height at rest: everything closed. */
function measureFoot(foot) {
  const regions = [...foot.querySelectorAll(OPENED)].filter(region => !region.parentElement.closest(OPENED))
  const lists = [...foot.querySelectorAll(FOOT_SCROLLER)].reverse().map(list => {
    const px = name => Number.parseFloat(getComputedStyle(list).getPropertyValue(name)) || 0
    const edges = px('padding-top') + px('padding-bottom') + px('border-top-width') + px('border-bottom-width')
    // max-height is limit + grown (ChatView.css).
    const limit = px('max-height') - px('--foot-list-grown')
    const content = heightOf(list.firstElementChild) + edges
    const closed = content - total(regions.filter(region => list.contains(region)))
    return { list, limit, content, resting: Math.min(closed, limit), now: heightOf(list) }
  })
  const top = regions.filter(region => !region.closest(FOOT_SCROLLER))
  const resting = heightOf(foot) - total(top) - lists.reduce((sum, { now, resting }) => sum + now - resting, 0)
  return { lists, top, resting }
}

/** How the foot shares out its room, without the `closing` regions. The lowest
 *  list is served first and never looks at what is open above it: opening a row
 *  must not move that row, or anything below it. */
function shareRoom(foot, closing = []) {
  const measured = measureFoot(foot)
  const { top } = measured
  // A list that closes as a whole (the queue) also gives back its rest height.
  const shut = closing.filter(region => region.matches(RESERVED) && foot.contains(region))
  const within = ({ list }) => shut.some(region => region.contains(list))
  const lists = measured.lists.filter(entry => !within(entry))
  const resting = measured.lists.filter(within)
    .reduce((sum, { now, resting }) => sum + now - resting, measured.resting - total(shut))
  const pane = foot.offsetParent?.clientHeight || 0
  const previewing = foot.hasAttribute(PREVIEWING)
  let room = pane - Number.parseFloat(getComputedStyle(foot).bottom) - resting
    - (previewing ? pane * PREVIEW_SHARE : TOP_GAP + (foot.querySelector(FOOT_FLOATING)?.offsetHeight || 0))
  for (const entry of lists) {
    const gone = closing.filter(region => entry.list.contains(region))
    entry.rows = total([...entry.list.querySelectorAll(ROW_OPENED)].filter(row => !gone.some(region => region.contains(row))))
    // Only what a row opens makes the list grow; its rows alone keep its limit.
    entry.plain = Math.min(entry.content - total(gone) - entry.rows, entry.limit)
    // Under a conversation every list keeps its rows, and what they opened
    // shares the rest.
    if (previewing) room -= entry.plain - entry.resting
  }
  let opened = false
  let above = lists.length - (foot.querySelector('.chat__progress-rail') ? 0 : 1)
  for (const entry of lists) {
    const from = previewing ? entry.plain : entry.resting
    opened ||= entry.rows > 0
    // Short of room, a list also gives up some of its own rows to scrolling, but
    // only for what is open in it or below: nothing above may move it.
    const share = previewing ? Math.max(0, room)
      : room < 0 ? (opened ? room : 0) : Math.max(room - SPARE * above, room / (above + 1))
    entry.height = Math.min(entry.plain + entry.rows, Math.max(LIST_LEAST, from + share))
    room -= entry.height - from
    above -= 1
  }
  return { lists, top, room: Math.max(TOP_LEAST, room) }
}

// Heights are measured in fractions: writing one back for less than half a pixel
// would resize the foot, and measure it again, on every frame.
function setLength(node, name, value) {
  const now = Number.parseFloat(node.style.getPropertyValue(name))
  if (!(Math.abs(now - value) < 0.5)) node.style.setProperty(name, `${value}px`)
}

/** Give every list, and what the top row opens, its share (ChatView.css). */
export function fitFoot(foot, closing) {
  if (![...foot.querySelectorAll(OPENED)].some(region => !closing?.includes(region))) {
    for (const list of foot.querySelectorAll(FOOT_SCROLLER)) list.style.removeProperty('--foot-list-grown')
    return
  }
  if (!foot.offsetParent) return
  const { lists, top, room } = shareRoom(foot, closing)
  for (const { list, limit, resting, height } of lists) {
    if (height === resting) list.style.removeProperty('--foot-list-grown')
    else setLength(list, '--foot-list-grown', height - limit)
  }
  for (const region of top) setLength(region, '--foot-rise-room', room)
}

/** A helper's conversation rises from the top of the foot's card, so what the
 *  rows opened leaves it room. `row`, which closes it again, stays in view. */
export function makeRoomForPreview(foot, row) {
  foot.setAttribute(PREVIEWING, '')
  fitFoot(foot)
  const list = row?.closest?.(FOOT_SCROLLER)
  const hidden = list ? list.getBoundingClientRect().top - row.getBoundingClientRect().top : 0
  if (hidden > 0) list.scrollTop -= hidden
  return () => {
    foot.removeAttribute(PREVIEWING)
    fitFoot(foot)
  }
}

/** How tall a list would be without `regions`, which are open in it. */
export function listHeightWithout(list, regions) {
  return shareRoom(list.closest('.chat__foot'), regions).lists.find(entry => entry.list === list).height
}

/** What else gets shorter to make room for `region`: from its size without the
 *  region to the size it has now, as the length that ChatView.css reads. */
export function makesRoomFor(region) {
  const foot = region.closest('.chat__foot')
  const [before, now] = [shareRoom(foot, [region]), shareRoom(foot)]
  const steps = now.lists.filter(({ list }) => !list.contains(region) && !region.contains(list)).map(({ list, limit, height }) => ({
    node: list, property: '--foot-list-grown', to: height - limit,
    from: before.lists.find(entry => entry.list === list).height - limit,
  }))
  for (const node of now.top.filter(node => node !== region)) {
    const heightIn = room => {
      node.style.setProperty('--foot-rise-room', `${room}px`)
      return heightOf(node)
    }
    // Its content may not have filled the room it had.
    const taller = heightIn(before.room) - heightIn(now.room)
    steps.push({ node, property: '--foot-rise-room', from: now.room + taller, to: now.room })
  }
  return steps.filter(({ from, to }) => Math.abs(from - to) >= 0.5)
}

/** The foot's height with everything its rows opened taken out. */
export function restingFootHeight(foot) {
  if (!foot.querySelectorAll(OPENED).length) return foot.offsetHeight
  return Math.round(measureFoot(foot).resting)
}
