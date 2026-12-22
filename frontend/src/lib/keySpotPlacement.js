/*
 * Where an app's key requests are drawn while its window is open: in a spot
 * the app marked in its own page, or in the dialog over the app, and the
 * in-page card's box. Pure and unit-tested.
 *
 * Only the lazily loaded AppKeyRequestCard.jsx imports this, so it stays out
 * of the shell's first download (scripts/check-bundle-budget.mjs). The
 * spot messages the canvas reads at once live in keyRequestPlaces.js.
 */

/**
 * Where app ``requests`` (appKeyRequestsToShow, newest first) are asked, given
 * the ``spots`` its live frame marked (``[{id, key, rect}]``): a request whose
 * key has a spot is drawn in that spot, inside the app's page; any other is
 * asked in the dialog over the app as before. While the dialog shows, it is
 * the only question (it is modal), so the spots stay empty until it is answered.
 * ``dialog`` is the request for the dialog (or null) and ``more`` how many
 * follow it there; ``inSpots`` pairs each spotted request with its first spot.
 * A spot the frame withdrew (``rect`` null: the owner moved to a page without
 * it) still claims its key: that request waits, unasked, until the page shows
 * a spot for it again, rather than following the owner as a dialog. The app
 * that marked the spot owns where it is asked, and the app list still marks
 * the app as waiting for the owner.
 * ``holdDialog``: the app has only just come into view and may not have marked
 * its spots yet, so a request without one waits rather than flashing up as
 * the dialog before moving into its spot; spotted ones show meanwhile.
 * A spot whose area is too short to answer in, even fully in view (its
 * ``clip.room`` under KEY_SPOT_MIN_ROOM: a small inset scroller), can't show
 * the card's answers by touch, so its request is asked in the dialog instead.
 * ``moved`` names those requests (keySpotRequestId); passed back as
 * ``inDialog``, they stay in the dialog until answered, so a request never
 * jumps back and forth as the page changes size.
 */
export function placeAppKeyRequests(requests, spots, { holdDialog = false, inDialog = null } = {}) {
  const inSpots = []
  const elsewhere = []
  const moved = []
  for (const request of requests) {
    const id = keySpotRequestId(request)
    const spot = spots.find(candidate => candidate.key === request.key && candidate.rect)
    if (inDialog?.has(id)) elsewhere.push(request)
    else if (spot && tooShort(spot)) { elsewhere.push(request); moved.push(id) }
    else if (spot) inSpots.push({ request, spot })
    else if (!spots.some(candidate => candidate.key === request.key)) elsewhere.push(request)
  }
  if (elsewhere.length > 0 && !holdDialog) return { dialog: elsewhere[0], more: elsewhere.length - 1, inSpots: [], moved }
  return { dialog: null, more: 0, inSpots, moved }
}

// Below this an area can't show the card's answers with room to read and
// tap them, so the request is asked in the dialog.
export const KEY_SPOT_MIN_ROOM = 200

function tooShort(spot) {
  return Number.isFinite(spot.clip?.room) && spot.clip.room < KEY_SPOT_MIN_ROOM
}

/** One ask of one request: a new ticket is a new ask, placed afresh. */
export function keySpotRequestId(request) {
  return `${request.id}:${request.ticket}`
}

// A card narrower than this can't show its sites and answers readably.
export const KEY_SPOT_MIN_WIDTH = 280
const KEY_SPOT_MARGIN = 8

/**
 * The card's box for a spot at ``rect`` (frame viewport pixels, which are the
 * canvas's own: the frame fills it) in a canvas ``width`` pixels wide: the
 * spot's top and left, as wide as the spot but never narrower than
 * KEY_SPOT_MIN_WIDTH, and pulled back inside the canvas so it is never cut off
 * at the sides. Its height is its own; the page makes room for it. With
 * ``clip`` (the part of the page the spot shows in, keySpotFromMessage) the
 * card is cut to it on every side (KeySpotCard), so it scrolls out of its
 * container like the page around it. A spot wholly inside the clip's sides
 * keeps its card between them; a spot scrolled partly or wholly out of them
 * (the next step of a sideways setup) keeps its own place, so its card is cut
 * there too instead of being pulled over what the owner sees. A card wider
 * than such a spot grows away from the clip (leftward for a spot out to the
 * left), so its minimum width never reaches back into view. Keyboard focus
 * still reaches it, and scrolls it into view (KeySpotCard's reveal).
 */
export function keySpotCardBox(rect, width, clip = null) {
  const inside = !clip || (rect.left >= clip.left - 1 && rect.left + rect.width <= clip.right + 1)
  if (!inside) {
    const cardWidth = Math.max(rect.width, KEY_SPOT_MIN_WIDTH)
    const left = rect.left < clip.left ? rect.left + rect.width - cardWidth : rect.left
    return { top: rect.top, left, width: cardWidth }
  }
  const low = Math.max(KEY_SPOT_MARGIN, clip ? clip.left : 0)
  const high = Math.min(width - KEY_SPOT_MARGIN, clip ? clip.right : width)
  const room = Math.max(0, high - low)
  const cardWidth = Math.min(Math.max(rect.width, KEY_SPOT_MIN_WIDTH), room)
  const left = Math.min(Math.max(rect.left, low), Math.max(low, high - cardWidth))
  return { top: rect.top, left, width: cardWidth }
}

/**
 * The tallest a spot's card at ``rect`` may be: from its top to the bottom of
 * the part of the page it shows in (``clip``), so a card cut off below can
 * always be scrolled by swiping on it, like the dialog's card (a swipe that
 * starts on the shell's card can't scroll the app's page). It changes as the
 * page scrolls, but the page reserves the card's whole height (KeySpotCard
 * reports that, not the capped box), so nothing reflows. Never more than
 * the part that shows, so every answer can be reached by swiping on the card:
 * a card near the bottom is a short window until the page, swiped above it,
 * brings it up. With no clip (an older frame), the canvas's height.
 */
export function keySpotCardMaxHeight(rect, clip) {
  return clip ? Math.max(clip.bottom - rect.top, 0) : '100%'
}
