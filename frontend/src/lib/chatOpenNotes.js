/**
 * How the shell tells the chat-opening timer (chatOpenTiming.js) what happened.
 *
 * Timing openings is not needed to paint, so the timer stays out of the
 * first-paint download (scripts/check-bundle-budget.mjs) and main.jsx loads it
 * on demand. Until it takes over, notes wait here, each with its own moment: a
 * few per chat opened, so there is no limit to keep.
 */

const waiting = []
let deliver = note => waiting.push(note)

/** Notes one `step` of the timer (a method it has) and that step's arguments. */
export function noteChatOpening(step, ...args) {
  deliver({ step, args, at: performance.now() })
}

/** Sends every later note to `receive`, and returns the ones made before. */
export function receiveChatOpenNotes(receive) {
  deliver = receive
  return waiting.splice(0)
}
