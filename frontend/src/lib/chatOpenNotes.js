/**
 * The shell's calls into the chat-opening timer (chatOpenTiming.js).
 *
 * Timing openings is not needed to paint, so the timer stays out of the
 * first-paint download (scripts/check-bundle-budget.mjs). Its chunk is fetched
 * as soon as this module runs; calls made before it arrives are held with the
 * moment they happened and replayed in order. Telemetry only: every failure,
 * a chunk that never arrives included, is swallowed.
 */

// Calls held for a timer that has not arrived. A page that piles up more has
// a stalled chunk: holding stops, and the timer, if it ever comes, is not used
// rather than timing from half a history.
const HELD_LIMIT = 200

/**
 * Sends each call to the timer `load()` resolves to (null where the browser
 * cannot time openings), holding calls stamped with `now()` until it arrives.
 */
export function createChatOpenNotes(load, now) {
  let timer = null
  // Null once the timer has arrived or will never be used.
  let held = []
  Promise.resolve().then(load).then(loaded => {
    // A call made while replaying is held too, and replayed after.
    while (loaded && held?.length) {
      const batch = held
      held = []
      loaded.replay(batch)
    }
    if (loaded && held) timer = loaded
    held = null
  }).catch(() => { held = null })
  return (method, ...args) => {
    try {
      if (timer) timer[method](...args)
      else if (held?.length >= HELD_LIMIT) held = null
      else held?.push({ method, args, at: now() })
    } catch { /* telemetry only */ }
  }
}

const inBrowser = typeof window !== 'undefined'
  && typeof document !== 'undefined' && typeof document.addEventListener === 'function'
  && typeof performance !== 'undefined' && typeof performance.now === 'function'

const note = inBrowser
  ? createChatOpenNotes(
    () => import('./chatOpenTiming.js').then(timing => timing.startChatOpenTimer()),
    () => performance.now(),
  )
  : () => {}

if (inBrowser) {
  // From the entry code on; a page that starts hidden says so at once.
  const noteVisibility = () => note('noteVisibility', document.visibilityState === 'hidden')
  if (document.visibilityState === 'hidden') noteVisibility()
  document.addEventListener('visibilitychange', noteVisibility)
}

export function noteChatShellRequested() {
  note('shellRequested')
}

// `listChatIds` is read only where openings are timed.
export function noteChatPageRestored(listChatIds) {
  if (!inBrowser) return
  try { note('pageRestored', listChatIds()) } catch { /* telemetry only */ }
}

export function noteChatRouteChanged(paneId, chatId) {
  note('routeChanged', paneId, chatId)
}

export function noteChatViewStarted(chatId) {
  note('viewStarted', chatId)
}

export function noteChatViewStopped(chatId) {
  note('viewStopped', chatId)
}

export function noteChatOpeningSettled(chatId) {
  note('openingSettled', chatId)
}

export function noteChatTranscriptShown(chatId, details) {
  note('transcriptShown', chatId, details)
}

export function noteChatTranscriptGone(chatId) {
  note('transcriptGone', chatId)
}
