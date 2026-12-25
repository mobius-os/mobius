/* A project member's pass in this browser (`ProjectShare.jsx`), kept per
   project so that closing or reloading the tab, or the phone discarding it,
   does not lock them out of a link that works only once.

   It lives in localStorage, like the owner's own sign-in (`api/client.js`):
   readable by this origin only, and sent only as a Bearer header, never as
   an ambient cookie. The server confines it to one project and one
   membership, renews it while they keep coming back, and voids every copy
   at once when they leave or the owner removes them
   (`routes/project_member_access.py`). Each tab also keeps a copy of the
   pass it works with, so that it reopens as the same member (`settlePass`).
   What the tab had open in the project (`projectOpenTabs.js`) belongs to
   that membership: it goes when the tab's pass goes, or is replaced by one
   of another membership (another invitation or handoff), and stays through
   a reload or a renewal. */

import { forgetProjectOpenTabs, projectOpenTabsKey } from './projectOpenTabs.js'

const PREFIX = 'mobius:project-session:'

function storage() {
  // Blocked storage (some private modes) throws on access: the tab then
  // works as long as it stays open.
  try { return globalThis.localStorage || null } catch { return null }
}

function tabStorage() {
  try { return globalThis.sessionStorage || null } catch { return null }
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

// True once the browser holds it; false when it could not keep it (blocked
// or full storage).
export function keepGuestSession(projectId, session) {
  const store = storage()
  if (!store) return false
  try {
    store.setItem(PREFIX + projectId, JSON.stringify(session))
    return true
  } catch {
    return false
  }
}

// The tab's own copy of the pass it works with, as a bare token under the
// same key in its sessionStorage (where every tab kept it before passes were
// kept for the browser). It survives a reload of that tab, so a tab comes
// back as the member it was, even when the browser keeps another
// membership's pass for the project or could not keep this one.
function tabPass(projectId) {
  try { return tabStorage()?.getItem(PREFIX + projectId) || '' } catch { return '' }
}

function keepTabPass(projectId, token) {
  const previous = tabPass(projectId)
  if (previous !== token && !sameMembership(previous, token)) forgetTabPlace(projectId)
  try { tabStorage()?.setItem(PREFIX + projectId, token) } catch { /* the tab goes on with the pass in memory */ }
}

// What the tab had open in the project, kept for its membership.
function forgetTabPlace(projectId) {
  forgetProjectOpenTabs(projectOpenTabsKey(projectId, { member: true }))
}

// The membership a pass belongs to and when it runs out, read (not verified)
// from the token the owner's Möbius signed: enough to choose between passes
// this browser already holds, never to grant anything.
function passClaims(token) {
  try {
    const encoded = token.split('.')[1].replace(/-/g, '+').replace(/_/g, '/')
    const claims = JSON.parse(atob(encoded.padEnd(Math.ceil(encoded.length / 4) * 4, '=')))
    const member = claims?.project_member
    const expires = Number(claims?.exp)
    return typeof member === 'string' && member && Number.isFinite(expires)
      ? { member: `${claims.project_id}/${member}`, expires }
      : null
  } catch {
    return null
  }
}

// The id of the member a pass is for, or ''.
export function passMember(token) {
  return passClaims(token || '')?.member.split('/').pop() || ''
}

// Whether two passes are of one membership, as far as their claims tell.
function sameMembership(one, other) {
  const a = one && passClaims(one)
  const b = other && passClaims(other)
  return !!(a && b && a.member === b.member)
}

// The one rule for the pass a tab goes on with, when it opens and after
// each renewal: the tab keeps its membership. Of two passes for that
// membership, the one issued last is kept, by the browser and the tab, so a
// late answer never replaces a newer pass and a tab that lost a renewal race
// takes the pass its sibling kept. A pass the browser keeps for another
// membership (the project joined again through another invitation), or one
// whose membership can't be read, is neither taken over nor overwritten.
// `replaced` is the pass `own` renewed: the browser's copy of it is
// superseded whatever its claims say.
function settlePass(projectId, own, replaced = '') {
  const saved = guestSession(projectId)
  let next = own
  if (!saved) {
    keepGuestSession(projectId, { token: own })
  } else if (saved.token === replaced) {
    keepGuestSession(projectId, { ...saved, token: own })
  } else if (saved.token !== own) {
    const kept = passClaims(saved.token)
    const mine = passClaims(own)
    if (kept && mine && kept.member === mine.member) {
      if (kept.expires >= mine.expires) next = saved.token
      else keepGuestSession(projectId, { ...saved, token: own })
    }
  }
  keepTabPass(projectId, next)
  return next
}

// A pass just given to this browser (an invitation redeemed, or a pass
// handed over by the member's own Möbius): kept for the browser, and for the
// tab even when the browser can't keep it, so reloading the tab finds it.
export function enterGuestSession(projectId, session) {
  keepGuestSession(projectId, session)
  keepTabPass(projectId, session.token)
  return session.token
}

// The pass a tab opens with, or '' when there is none: `chosen` (a pass
// just handed over, or the one kept for the invitation opened again), else
// the one the tab already worked with, else the one the browser keeps.
export function openGuestSession(projectId, chosen = '') {
  const own = chosen || tabPass(projectId) || guestSession(projectId)?.token || ''
  return own && settlePass(projectId, own)
}

// The pass a tab goes on with once it renewed `token` into `fresh`.
export function adoptRenewedToken(projectId, token, fresh) {
  return settlePass(projectId, fresh, token)
}

// Only while this browser still holds `token`: an answer about an older
// pass, from this tab or another, never drops a newer one.
export function forgetGuestSession(projectId, token) {
  if (!token) return
  try {
    if (tabStorage()?.getItem(PREFIX + projectId) === token) {
      tabStorage().removeItem(PREFIX + projectId)
      forgetTabPlace(projectId)
    }
  } catch { /* nothing kept for the tab */ }
  if (guestSession(projectId)?.token !== token) return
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
