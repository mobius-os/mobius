/* A project member's pass in this browser (`ProjectShare.jsx`), kept per
   project so that closing or reloading the tab, or the phone discarding it,
   does not lock them out of a link that works only once.

   It lives in localStorage, like the owner's own sign-in (`api/client.js`):
   readable by this origin only, and sent only as a Bearer header, never as
   an ambient cookie. The server confines it to one project and one
   membership, renews it while they keep coming back, and voids every copy
   at once when they leave or the owner removes them
   (`routes/project_member_access.py`). */

const PREFIX = 'mobius:project-session:'

function storage() {
  // Blocked storage (some private modes) throws on access: the tab then
  // works as long as it stays open.
  try { return globalThis.localStorage || null } catch { return null }
}

// `{ token, invite? }`, or null when this browser holds no pass for it.
export function guestSession(projectId) {
  try {
    const session = JSON.parse(storage()?.getItem(PREFIX + projectId) || 'null')
    return typeof session?.token === 'string' && session.token ? session : null
  } catch {
    return null
  }
}

export function keepGuestSession(projectId, session) {
  try { storage()?.setItem(PREFIX + projectId, JSON.stringify(session)) } catch { /* the tab stays usable */ }
}

// A tab opened before passes were kept for the browser holds its pass in
// its own sessionStorage, as a bare token under the same key: keep that one
// for the browser now, or null when the tab holds none.
export function adoptTabSession(projectId) {
  try {
    const token = globalThis.sessionStorage?.getItem(PREFIX + projectId)
    if (!token) return null
    globalThis.sessionStorage.removeItem(PREFIX + projectId)
    keepGuestSession(projectId, { token })
    return { token }
  } catch {
    return null
  }
}

// The pass a tab goes on with once it renewed `token` into `fresh`. Only
// while this browser still holds `token` is it replaced, so an answer about
// an older pass never overwrites a newer one. The kept pass is the one every
// tab follows: when another tab has already renewed or replaced it, this tab
// takes that one rather than its own answer, so the pass kept for the next
// visit is always one an open tab goes on renewing. With nothing kept
// (blocked storage, or the pass was forgotten meanwhile), the tab goes on
// with its own.
export function adoptRenewedToken(projectId, token, fresh) {
  const session = guestSession(projectId)
  if (!session) return fresh
  if (session.token !== token) return session.token
  keepGuestSession(projectId, { ...session, token: fresh })
  return fresh
}

// Only while this browser still holds `token`: an answer about an older
// pass, from this tab or another, never drops a newer one.
export function forgetGuestSession(projectId, token) {
  if (!token || guestSession(projectId)?.token !== token) return
  try { storage()?.removeItem(PREFIX + projectId) } catch { /* nothing kept */ }
}

// When a tab renews its pass again: a day after its last renewal, and after
// a failed attempt at most every few minutes, so an unreachable owner's
// Möbius neither waits a whole day nor is asked on every return to the tab.
export const RENEW_AFTER_MS = 24 * 60 * 60 * 1000
export const RENEW_CHECK_MS = 60 * 60 * 1000
export const RENEW_RETRY_MS = 5 * 60 * 1000

export function renewalDue({ token, renewedAt = 0, triedAt = 0 }, now) {
  return !!token && now - renewedAt >= RENEW_AFTER_MS && now - triedAt >= RENEW_RETRY_MS
}

// The invitation's secret is spent once redeemed; only its digest is kept,
// to recognise the same link when it is opened again.
export async function inviteDigest(secret) {
  try {
    const bytes = await crypto.subtle.digest('SHA-256', new TextEncoder().encode(secret))
    return Array.from(new Uint8Array(bytes), byte => byte.toString(16).padStart(2, '0')).join('')
  } catch {
    return ''
  }
}

// The project an invitation already opened in this browser, or ''.
export function projectForInvite(digest) {
  const store = storage()
  if (!digest || !store) return ''
  try {
    for (let index = 0; index < store.length; index += 1) {
      const key = store.key(index)
      const projectId = key?.startsWith(PREFIX) ? key.slice(PREFIX.length) : ''
      if (projectId && guestSession(projectId)?.invite === digest) return projectId
    }
  } catch { /* nothing to find */ }
  return ''
}
