/*
 * Where a key request is asked, in the moment: an app's over that app's
 * window while it is open (AppKeyRequestCard.jsx), and an agent's on the card
 * its request_key control saved in the chat that asked (KeyQuestionCard.jsx).
 * Pure and unit-tested. A card only ever answers through the owner-only
 * routes, so nothing here grants anything. Where an app's card is placed is in
 * keySpotPlacement.js, which only the lazily loaded card imports.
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
