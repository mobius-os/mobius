/*
 * Where a key request is asked, in the moment: an app's over that app's
 * window while it is open (AppKeyRequestCard.jsx), and an agent's on the card
 * its request_key control saved in the chat that asked (KeyQuestionCard.jsx).
 * Pure and unit-tested. A card only ever answers through the owner-only
 * routes, so nothing here grants anything.
 */

/**
 * The pending requests app ``appId`` made, newest first, for the dialog over
 * that app's window.
 */
export function appKeyRequestsToShow(data, appId) {
  return (data?.requests || []).filter(request => request.status === 'pending'
    && request.requester !== 'agent' && String(request.app) === String(appId))
}

/**
 * The apps (by string id) with a key request waiting for the owner, so the
 * app list can mark them as needing the owner until they open the app.
 */
export function appsWaitingForKeys(data) {
  return new Set((data?.requests || []).filter(request => request.status === 'pending'
    && request.requester !== 'agent' && request.app != null).map(request => String(request.app)))
}

/**
 * The pending requests Settings › Keys answers: every one your agents made,
 * so none is ever stranded, whether its chat still shows its card, its turn
 * was stopped before the owner answered, or its chat was deleted. An app's is
 * answered over its window, which shows it whenever the owner opens the app.
 */
export function settingsKeyRequests(data) {
  return (data?.requests || []).filter(request => request.status === 'pending'
    && request.requester === 'agent')
}

const SPOT_KEY_RE = /^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$/
const SPOT_ID_RE = /^spot-[0-9]{1,9}$/
// A spot is only a place: anything past these bounds is a frame's mistake,
// not a reason to draw a card the owner cannot see.
const SPOT_MAX_PX = 100000

/**
 * A live frame's ``moebius:key-spot`` message (runtime/keySpots.js) as
 * ``{id, key, rect, clip}`` (``rect`` null withdraws the spot; ``clip`` is the
 * box of the frame's viewport the spot can show in, or null for all of it,
 * with ``room``, how tall that box is while fully in view, when the frame
 * says),
 * or null when it is not one. The frame's own words, so every field is checked.
 */
export function keySpotFromMessage(message) {
  if (message?.type !== 'moebius:key-spot') return null
  const { id, key, rect, clip } = message
  if (typeof id !== 'string' || !SPOT_ID_RE.test(id)) return null
  if (typeof key !== 'string' || !SPOT_KEY_RE.test(key)) return null
  if (rect === null) return { id, key, rect: null, clip: null }
  const number = value => Number.isFinite(value) && Math.abs(value) <= SPOT_MAX_PX
  if (!rect || !number(rect.top) || !number(rect.left) || !number(rect.width) || rect.width <= 0) return null
  let box = null
  if (clip != null) {
    if (![clip.top, clip.left, clip.bottom, clip.right].every(number)) return null
    if (clip.bottom < clip.top || clip.right < clip.left) return null
    box = { top: clip.top, left: clip.left, bottom: clip.bottom, right: clip.right }
    if (clip.room != null) {
      if (!number(clip.room) || clip.room < 0) return null
      box.room = clip.room
    }
  }
  return { id, key, rect: { top: rect.top, left: rect.left, width: rect.width }, clip: box }
}

/**
 * The spots of the frames in one canvas, each kept for the exact document
 * that marked it: ``Map<version, {generation, spots: Map<id, spot>}>``, where
 * ``generation`` names the document load (appBlockSessionHost's
 * createBlockDocuments). Every document numbers its spots from ``spot-1``, so
 * a spot is known by its document as well as its id: a promotion or a reload
 * gives a new card, and its height goes only to the document that owns it.
 */
export function recordKeySpot(byVersion, version, generation, spot) {
  const current = byVersion.get(version)
  const spots = new Map(current?.generation === generation ? current.spots : [])
  spots.set(spot.id, spot)
  return new Map(byVersion).set(version, { generation, spots })
}

/** A frame's document went away or reloaded: its spots go with it. */
export function forgetKeySpots(byVersion, version) {
  if (!byVersion.has(version)) return byVersion
  const next = new Map(byVersion)
  next.delete(version)
  return next
}

/**
 * The live frame's spots, each with ``doc`` (``"<version>:<generation>"``),
 * ``version`` and ``generation``: the document a card's height and reveal
 * messages are for, and part of the card's identity.
 */
export function liveKeySpots(byVersion, liveVersion) {
  const entry = byVersion.get(liveVersion)
  if (!entry) return []
  return [...entry.spots.values()].map(spot => ({
    ...spot, version: liveVersion, generation: entry.generation, doc: `${liveVersion}:${entry.generation}`,
  }))
}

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
