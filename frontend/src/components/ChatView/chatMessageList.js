/**
 * Structural equality for one message of the rendered chat window, or for the
 * activity notes placed beside it.
 *
 * False negatives are safe (one redundant render). False positives are not.
 */

function sameMessage(a, b) {
  if (a === b) return true
  if (!a || !b) return false
  // Messages are JSON-domain values by contract. Comparing their serialized
  // shape catches every current and future render-affecting field (tool output,
  // question options, attachments, pause metadata, hidden/optimistic flags)
  // instead of maintaining another field allowlist that can become stale.
  // Property-order drift can only create a safe false negative / extra render.
  return JSON.stringify(a) === JSON.stringify(b)
}

/**
 * `next`, with every message that did not change kept as `prior`'s object.
 * A refreshed page arrives as new objects even when nothing in it changed, and
 * the transcript redraws a reply whenever its message object is a new one.
 * Rows are matched by id (server or client), or from the end for rows without
 * one, since a window grows at its start. A wrong match cannot do harm: only an
 * equal message is kept. Returns `prior` itself when the lists are the same, and
 * `next` itself when it already holds every unchanged object.
 *
 * Comparing every row is intentional: a terminal/reconnect fetch can finish an
 * EARLIER assistant row after a newer user row is already visible. A
 * last-row-only shortcut calls those snapshots equal and updates the query
 * cache without updating mounted React state, so the completed reply stays
 * missing until a remount.
 */
export function keepUnchangedMessages(prior, next) {
  if (prior === next || !Array.isArray(prior) || !Array.isArray(next)) return next
  const idOf = message => message?.id ?? message?.cid
  const byId = new Map()
  for (const message of prior) if (idOf(message) != null) byId.set(idOf(message), message)
  const shift = prior.length - next.length
  let changed = shift !== 0
  let replaced = false
  const kept = next.map((message, index) => {
    const old = idOf(message) != null ? byId.get(idOf(message)) : prior[index + shift]
    const row = old && sameMessage(old, message) ? old : message
    if (row !== prior[index]) changed = true
    if (row !== message) replaced = true
    return row
  })
  if (!changed) return prior
  return replaced ? kept : next
}

/** The same promise for a Map of rows placed beside messages: equal values keep
 *  `prior`'s objects, and an equal Map is `prior` itself. */
export function keepUnchangedEntries(prior, next) {
  if (prior === next || !prior || !next) return next
  let changed = prior.size !== next.size
  const kept = new Map()
  for (const [key, value] of next) {
    const old = prior.get(key)
    const same = prior.has(key) && sameMessage(old, value)
    if (!same) changed = true
    kept.set(key, same ? old : value)
  }
  return changed ? kept : prior
}
