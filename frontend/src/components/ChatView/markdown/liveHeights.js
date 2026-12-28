/* The height each live block opens at, kept on this device. A block's frame is
   drawn only near the viewport and tells its height after that, so without this
   every first pass after a reload grows it from a guess, and moves the text
   the reader is scrolling. */
import { localStore } from '../../../lib/workspaceStorage.js'
import { hashText } from '../chatDiffs.js'
import { LIVE_HEIGHT } from './liveBlock.js'

export const LIVE_HEIGHTS_KEY = 'chat-live-block-heights'
export const LIVE_HEIGHTS_LIMIT = 300

// The memory copy mirrors one store: a shared grant has its own.
let store = null
let heights = null

function current() {
  const now = localStore()
  if (heights && now === store) return heights
  store = now
  let saved = null
  try { saved = JSON.parse(store?.getItem(LIVE_HEIGHTS_KEY)) } catch { /* starts empty */ }
  heights = new Map(Array.isArray(saved) ? saved.filter(entry => Array.isArray(entry) && Number.isFinite(entry[1])) : [])
  return heights
}

/** The height to draw a block at before its frame has told its own. */
export function liveHeightFor(html) {
  const height = current().get(hashText(html))
  return height ? Math.min(LIVE_HEIGHT.max, Math.max(LIVE_HEIGHT.min, height)) : LIVE_HEIGHT.start
}

export function rememberLiveHeight(html, height) {
  const known = current()
  const key = hashText(html)
  if (known.get(key) === height) return
  known.delete(key) // the newest last, so the oldest go first
  known.set(key, height)
  for (const oldest of known.keys()) {
    if (known.size <= LIVE_HEIGHTS_LIMIT) break
    known.delete(oldest)
  }
  try { store?.setItem(LIVE_HEIGHTS_KEY, JSON.stringify([...known])) } catch { /* this page still knows it */ }
}
