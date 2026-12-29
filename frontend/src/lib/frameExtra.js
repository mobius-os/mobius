/* What an app's component in a frame may report (building-apps.md "Adding to
   Möbius's screens"): how tall it is, whether it is in use, that it is done,
   or that it has nothing to draw for what it was given. The host knows nothing about what a component is for. */

export const FRAME_FEATURE = 'component-v1'
export const FRAME_HEIGHT = Object.freeze({ min: 24, start: 50, max: 640 })

/** What one app-block-state message reports, or null when it is not a usable
 *  report for this session. `insert` is text for the owner's draft, given with
 *  `done`; only the message box has a use for it. */
export function frameReport(message, sessionId) {
  const raw = message?.view
  if (message?.type !== 'moebius:app-block-state' || message.sessionId !== sessionId
    || !raw || typeof raw !== 'object') return null
  if (raw.declined === true) return { declined: true }
  const done = raw.done === true ? { done: true, insert: typeof raw.insert === 'string' ? raw.insert : '' } : null
  if (!Number.isFinite(raw.height)) return done
  return {
    height: Math.round(Math.min(FRAME_HEIGHT.max, Math.max(FRAME_HEIGHT.min, raw.height))),
    active: raw.active === true,
    ...done,
  }
}

/** The part of a scene an app may know. Where the caret stands after each key
 *  gives the words away (letters differ in width), and so does the rhythm of
 *  the keys, so an app that may not read them gets no caret and hears of every
 *  tenth edit. */
export function layerScene(scene, readsDraft) {
  if (readsDraft) return scene
  const { text, caret, ...known } = scene
  return { ...known, edits: Math.ceil(known.edits / 10) }
}

const within = (value, low, high, otherwise) => (Number.isFinite(value) ? Math.min(high, Math.max(low, value)) : otherwise)

/** What a drawing over a new chat reports: that it is drawing, or done, and, if
 *  it moves the greeting's picture, how far round (degrees) and how big. */
export function layerReport(message, sessionId) {
  const raw = message?.view
  if (message?.type !== 'moebius:app-block-state' || message.sessionId !== sessionId
    || !raw || typeof raw !== 'object') return null
  const { turn, scale } = raw.picture || {}
  return {
    done: raw.done === true || raw.declined === true,
    picture: raw.picture ? { turn: within(turn, -360, 360, 0), scale: within(scale, 0.8, 1.25, 1) } : null,
  }
}

/** An app has at most one component in use at a time. The newest claim wins
 *  and the one it replaces starts over, or closes if a button opened it, so
 *  two never act (or sound) at once. */
export function createActiveFrames() {
  const active = new Map()
  const listeners = new Set()
  const notify = () => listeners.forEach(listener => listener())
  return {
    claim(appId, id) {
      if (active.get(appId) === id) return
      active.set(appId, id)
      notify()
    },
    release(appId, id) {
      if (active.get(appId) !== id) return
      active.delete(appId)
      notify()
    },
    current: appId => active.get(appId) ?? null,
    subscribe(listener) {
      listeners.add(listener)
      return () => listeners.delete(listener)
    },
  }
}

export const activeFrames = createActiveFrames()
