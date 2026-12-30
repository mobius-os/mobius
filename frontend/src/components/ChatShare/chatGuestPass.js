/* A shared chat guest's pass in this browser tab, the join it came from, and
   what a join link that opens nothing says. Both live in sessionStorage only:
   they never reach the owner's persisted state or another tab, and they end
   with the tab. */

const KEY = 'mobius:chat-guest-pass'
const JOIN_KEY = 'mobius:chat-guest-join'

export function readGuestPass(storage = globalThis.sessionStorage) {
  try {
    const kept = JSON.parse(storage?.getItem(KEY) || 'null')
    return typeof kept?.pass === 'string' && typeof kept?.chatId === 'string'
      ? { pass: kept.pass, chatId: kept.chatId, handle: typeof kept.handle === 'string' ? kept.handle : '' }
      : null
  } catch { return null }
}

export function rememberGuestPass(pass, storage = globalThis.sessionStorage) {
  try { storage?.setItem(KEY, JSON.stringify(pass)) } catch { /* this tab works with it in memory */ }
}

export function forgetGuestPass(storage = globalThis.sessionStorage) {
  try { storage?.removeItem(KEY) } catch { /* nothing kept */ }
}

const newKey = () => Array.from(crypto.getRandomValues(new Uint8Array(16)),
  byte => byte.toString(16).padStart(2, '0')).join('')

// The join to send: `{ secret, key }`, or null when this tab has none. A link
// works once, but the server answers the same key again (chat_shares.redeem),
// so the key is kept from before the first try and a join whose answer was
// lost can be sent again, also after a reload.
export function joinToSend(secret, storage = globalThis.sessionStorage) {
  let kept = null
  try { kept = JSON.parse(storage?.getItem(JOIN_KEY) || 'null') } catch { /* none kept */ }
  if (typeof kept?.secret !== 'string' || typeof kept?.key !== 'string') kept = null
  if (!secret || kept?.secret === secret) return kept
  const join = { secret, key: newKey() }
  try { storage?.setItem(JOIN_KEY, JSON.stringify(join)) } catch { /* the page still holds it, until a reload */ }
  return join
}

export function forgetJoin(storage = globalThis.sessionStorage) {
  try { storage?.removeItem(JOIN_KEY) } catch { /* nothing kept */ }
}

// Whether a failed join may still work when sent again: no answer, a busy
// server or one starting up, rather than a refusal.
export const joinMayWorkLater = status => !(status >= 400 && status < 500) || status === 429

// Whether an opening or renewed chat grant was refused, which means the
// access ended (removed, link off, chat deleted, signed out everywhere).
export const grantRefused = text => /\((401|403|404|410)\)/.test(String(text))

// The same for a chat opened through the owner's own Möbius, which answers 410
// for an ended share: a 401 or 403 there is about her own sign-in instead.
export const shareEnded = text => /\((404|410)\)/.test(String(text))

// Why a join link opened nothing, in plain words; the server's own message
// for a used, expired or revoked link (410/409) wins when it has one.
export function guestJoinProblem(status, body) {
  const detail = typeof body?.detail === 'string' ? body.detail : ''
  if (status === 404) return 'The chat it was for has been deleted.'
  if (status === 410 || status === 409 || status === 401 || status === 403) {
    return detail || 'It was used already or has expired. Ask the person who shared it for a new one.'
  }
  if (status === 429) return 'Too many tries. Wait a minute and try again.'
  return 'Check your connection and try again.'
}
