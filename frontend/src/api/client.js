/**
 * Fetch wrapper that attaches the JWT token and handles 401 responses.
 * BASE strips the trailing slash from Vite's BASE_URL so paths like
 * /api/chats work regardless of deployment prefix (e.g. /proxy/8001/).
 */
import { del as idbDel } from 'idb-keyval'
import * as setupSession from '../lib/setupSession.js'
import { clearLatchedTokens } from '../lib/appToken.js'
import { clearAppNavLocations } from '../lib/appNavLocationStore.js'
import { clearProjectOpenTabs } from '../lib/projectOpenTabs.js'
import { clearOwnerDraftStorage } from '../lib/ownerDraftStorage.js'
import { clearReadingPositions } from '../components/ChatView/scroll/readingPositions.js'
import { clearDurableComposerDrafts } from '../components/ChatView/composerDraft.js'
import { clearChatOutbox } from '../components/ChatView/chatOutbox.js'
import { setActiveSharedBrowserGrantId, sharedBrowserCacheBuster } from '../lib/sharedBrowserWorkspace.js'
import { notifyAppSignedOut } from '../lib/nativeSession.js'
import { MOBIUS_RUNTIME_URL } from '../lib/publicFile.js'
import {
  reportNetworkReachable,
  verifyConnectivity,
} from '../lib/connectivityStore.js'
import {
  cachesToDeleteOnLogout,
  SHELL_DATA_CACHE,
} from '../sw-cache-policy.js'

export const BASE = (import.meta.env?.BASE_URL || '/').replace(/\/$/, '')
export const SHELL_INSTALL_PASS_TIMEOUT_MS = 5000
export const PINNED_MUTATION_TIMEOUT_MS = 15_000
const PINNED_CACHE_INVALIDATION_TIMEOUT_MS = 1_000
const PIN_INTENT_STORAGE_KEY = 'mobius:pin-intent:v1'
const PIN_INTENT_LOCK = 'mobius:pin-intent-allocation:v1'
let fallbackPinIntentState = null
export const OWNER_TOKEN_CHANGED_EVENT = 'mobius:owner-token-changed'

// The opaque embedded-chat document must never read or receive the owner's
// browser token. App.jsx enables this mode before ChatEmbed mounts; the only
// credential exposed through getToken() is then the short-lived chat session
// established by the server-verified bootstrap exchange.
let ephemeralAuthEnabled = false
let ephemeralToken = null
let ephemeralInstanceId = null
let ephemeralSessionGeneration = 0
// A shared-browser session is not an owner or an opaque chat embed. Its bearer
// lives only in this document. The HttpOnly cookie behind renewal changes only
// when this browser redeems an invitation or finalizes an account sign-in, and
// renewal never rewrites it. Tabs therefore need no shared coordination: the
// last sign-in wins and every other tab sees SHARED_ACCESS_GRANT_CHANGED on its
// next renewal.
let sharedBrowserEnabled = false
let sharedBrowserToken = null
let sharedBrowserGrantId = null
let sharedBrowserExpiresAt = 0
// Changes whenever this tab starts a sign-in or ends its session. Work begun
// under one authority never installs a session or sends a request under another.
let sharedBrowserAuthority = 0
let sharedBrowserRenewal = null
let sharedBrowserAccountFinalization = null
let pendingSharedBrowserLogoutGrantId = null
let sharedBrowserClosed = false

export function beginSharedBrowserAuth() {
  sharedBrowserEnabled = true
  sharedBrowserClosed = false
}

export function isSharedBrowserAuth() { return sharedBrowserEnabled }

function acceptSharedBrowserSession(data, { renewal = false } = {}) {
  if (!data?.access_token || data.token_type?.toLowerCase() !== 'bearer'
      || !data.grant?.id || !Number.isFinite(Number(data.expires_in))) {
    throw new Error('SHARED_ACCESS_INVALID_SESSION')
  }
  if (renewal && sharedBrowserGrantId !== null
      && String(data.grant.id) !== sharedBrowserGrantId) {
    throw new Error('SHARED_ACCESS_GRANT_CHANGED')
  }
  sharedBrowserClosed = false
  sharedBrowserToken = data.access_token
  sharedBrowserGrantId = String(data.grant.id)
  setActiveSharedBrowserGrantId(sharedBrowserGrantId)
  sharedBrowserExpiresAt = Date.now() + Math.min(900, Number(data.expires_in)) * 1000
  return data
}

function endSharedBrowserAuthority() {
  sharedBrowserAuthority += 1
  sharedBrowserClosed = true
  sharedBrowserToken = null
  sharedBrowserGrantId = null
  setActiveSharedBrowserGrantId(null)
  sharedBrowserExpiresAt = 0
  sharedBrowserRenewal = null
  sharedBrowserAccountFinalization = null
}

export function clearSharedBrowserSession() {
  endSharedBrowserAuthority()
  try { window.dispatchEvent(new CustomEvent('mobius:shared-browser-auth-ended')) } catch {}
}

async function sharedBrowserSessionRequest(path, body) {
  const authority = sharedBrowserAuthority
  const response = await fetch(`${BASE}/api/connect/browser-access/${path}`, {
    method: 'POST', credentials: 'same-origin',
    headers: { 'Content-Type': 'application/json' },
    ...(body ? { body: JSON.stringify(body) } : {}),
  })
  if (!response.ok) throw new Error('SHARED_ACCESS_ENDED')
  const data = await response.json()
  if (authority !== sharedBrowserAuthority) throw new Error('SHARED_ACCESS_SUPERSEDED')
  return acceptSharedBrowserSession(data, { renewal: path === 'session' })
}

// A sign-in replaces this tab's current session before it starts, so nothing
// can be sent with the previous grant while the new one is being established.
function signInSharedBrowser(path, body) {
  endSharedBrowserAuthority()
  return sharedBrowserSessionRequest(path, body)
}

export function redeemSharedBrowserInvite(invite) {
  if (!sharedBrowserEnabled || !invite) throw new Error('SHARED_ACCESS_INVALID_INVITE')
  return signInSharedBrowser('session/redeem', { invite })
}

export function finalizeSharedBrowserAccount(pendingId) {
  if (!sharedBrowserEnabled || !pendingId) throw new Error('SHARED_ACCESS_INVALID_ACCOUNT_FLOW')
  // The pending sign-in is one-use. React's repeated effect setup must observe
  // the same operation instead of spending it twice.
  if (sharedBrowserAccountFinalization?.id === pendingId) {
    return sharedBrowserAccountFinalization.promise
  }
  const operation = { id: pendingId }
  operation.promise = signInSharedBrowser('session/account/finalize', { pending_id: pendingId })
    .finally(() => {
      if (sharedBrowserAccountFinalization === operation) sharedBrowserAccountFinalization = null
    })
  sharedBrowserAccountFinalization = operation
  return operation.promise
}

export function renewSharedBrowserSession() {
  if (!sharedBrowserEnabled) throw new Error('SHARED_ACCESS_NOT_ENABLED')
  if (sharedBrowserClosed) throw new Error('SHARED_ACCESS_ENDED')
  if (!sharedBrowserRenewal) {
    const authority = sharedBrowserAuthority
    const renewal = sharedBrowserSessionRequest('session').catch(error => {
      if (sharedBrowserAuthority === authority) clearSharedBrowserSession()
      throw error
    }).finally(() => {
      if (sharedBrowserRenewal === renewal) sharedBrowserRenewal = null
    })
    sharedBrowserRenewal = renewal
  }
  return sharedBrowserRenewal
}

export async function leaveSharedBrowserSession() {
  const grantId = sharedBrowserGrantId || pendingSharedBrowserLogoutGrantId
  if (!grantId) throw new Error('SHARED_ACCESS_LOGOUT_UNAVAILABLE')
  pendingSharedBrowserLogoutGrantId = grantId
  clearSharedBrowserSession()
  const response = await fetch(`${BASE}/api/connect/browser-access/session/logout`, {
    method: 'POST', credentials: 'same-origin',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ grant_id: grantId }),
  })
  if (!response.ok) throw new Error('SHARED_ACCESS_LOGOUT_FAILED')
  if (pendingSharedBrowserLogoutGrantId === grantId) pendingSharedBrowserLogoutGrantId = null
  return true
}

export function beginEphemeralAuth() {
  ephemeralAuthEnabled = true
}

export function setEphemeralAuthSession(token, instanceId) {
  if (!ephemeralAuthEnabled) throw new Error('Ephemeral auth is not enabled')
  const nextToken = token || null
  const nextInstanceId = instanceId || null
  if (nextToken !== ephemeralToken || nextInstanceId !== ephemeralInstanceId) {
    ephemeralSessionGeneration += 1
  }
  ephemeralToken = nextToken
  ephemeralInstanceId = nextInstanceId
}

export function clearEphemeralAuthSession() {
  if (ephemeralToken !== null || ephemeralInstanceId !== null) {
    ephemeralSessionGeneration += 1
  }
  ephemeralToken = null
  ephemeralInstanceId = null
}

// Media credentials minted by an embedded chat are chained to the exact
// chat_embed session. This memory-only generation lets mediaToken.js replace
// its per-chat cache entry atomically when that session changes, without
// exposing or decoding the bearer itself.
export function getAuthSessionCacheKey() {
  return sharedBrowserEnabled ? `shared:${sharedBrowserAuthority}`
    : ephemeralAuthEnabled ? `embed:${ephemeralSessionGeneration}` : 'owner'
}

export function isEphemeralAuth() {
  return ephemeralAuthEnabled
}

// localStorage access can throw in private-browsing modes or when the
// storage quota is hit. App.jsx reads getToken() during initial render
// to decide between Shell / Login / SetupWizard — an uncaught throw
// here would crash the splash. Wrap all three helpers defensively.
export function getToken() {
  if (sharedBrowserEnabled) return sharedBrowserToken
  if (ephemeralAuthEnabled) return ephemeralToken
  try { return localStorage.getItem('token') } catch { return null }
}

export function getAuthHeaders(extra = {}) {
  const token = getToken()
  if (sharedBrowserEnabled) {
    const safeExtra = Object.fromEntries(Object.entries(extra).filter(
      ([name]) => name.toLowerCase() !== 'authorization',
    ))
    return { ...safeExtra, ...(token ? { Authorization: `Bearer ${token}` } : {}) }
  }
  return {
    ...(token ? { Authorization: `Bearer ${token}` } : {}),
    ...(ephemeralAuthEnabled && ephemeralInstanceId
      ? { 'X-Mobius-Embed-Instance': ephemeralInstanceId }
      : {}),
    ...extra,
  }
}

export function setToken(token) {
  if (sharedBrowserEnabled) throw new Error('Owner token cannot be set in shared access')
  try { localStorage.setItem('token', token) } catch {}
  try { window.dispatchEvent(new Event(OWNER_TOKEN_CHANGED_EVENT)) } catch {}
}

export function clearToken() {
  if (sharedBrowserEnabled) {
    clearSharedBrowserSession()
    return
  }
  if (ephemeralAuthEnabled) {
    clearEphemeralAuthSession()
    return
  }
  try { localStorage.removeItem('token') } catch {}
  try { window.dispatchEvent(new Event(OWNER_TOKEN_CHANGED_EVENT)) } catch {}
  // Setup-wizard resume state assumes an active token. If the token
  // is gone (logout / expiry), clear the resume key + in-progress
  // flag so the user doesn't get bounced back into the wizard after
  // they re-login.
  setupSession.clearResumeStep()
  setupSession.setInProgress(false)
  // The walkthrough's local-completion flag is keyed by browser, not
  // by owner. Without this clear, a logout + new-owner setup would
  // hide the walkthrough for the new account AND trigger a
  // reconciliation POST against the new owner (see fetchWalkthrough
  // in hooks/queries.js — server-completed=false + localCompleted=true
  // fires `/owner/walkthrough/complete`). Both are wrong: the new
  // owner hasn't seen the walkthrough, and the server stamp should
  // reflect their own dismissal, not a stale browser flag.
  try { localStorage.removeItem('mobius:walkthrough-completed') } catch {}
  // Reading positions became durable so they survive a PWA relaunch, which
  // also means they now outlive a session unless cleared here. Where the owner
  // had scrolled to in each conversation is owner-scoped, so it leaves with
  // the rest of their persisted state.
  try { clearReadingPositions() } catch {}
}

// Wipes persisted client state on logout / token expiry: the
// TanStack Query cache (IndexedDB) AND the SW Cache Storage
// entries. `mobius-*` runtime caches are cleared because they include
// owner-projected shell data and private app responses. Workbox's public shell
// precache is deliberately retained: deleting it underneath an active worker
// leaves that worker installed but unable to serve `/index.html` or its bundle,
// so the next launch can fail before login even appears.
// The TanStack Query cache (IDB) holds owner-scoped chat/app
// lists; that's the primary privacy reason for the wipe. An expired-token path
// may preserve only the separately principal-partitioned chat outbox so the
// same owner can resume accepted intent after signing back in; explicit logout
// uses the default and removes it too. Returns
// a promise so callers can `await` it before reloading the page
// (otherwise the browser would abort the in-flight delete).
function clearOwnerClientState({ preserveChatOutbox }) {
  // Owner-scoped in-memory state: the AppCanvas token latch holds resolved
  // app/owner tokens across iframe remounts; drop it on logout so a remount
  // after the session ends can't reuse the previous owner's token.
  try { clearLatchedTokens() } catch {}
  // Composer text and question choices are owner-authored content. Unlike
  // harmless shell preferences, they must not survive logout/token expiry and
  // appear in a later owner's session on the same browser.
  clearOwnerDraftStorage()
  // Where each app was (a search query, an open item) is owner app data too,
  // and so are the files and chats each project had open.
  clearAppNavLocations()
  clearProjectOpenTabs()
  // Media token cache is per-owner (tokens carry the owner's epoch). Clear
  // on logout so a new session doesn't inherit stale media tokens.
  try {
    import('./mediaToken.js').then(m => m.clearMediaTokenCache()).catch(() => {})
  } catch {}
  return Promise.all([
    clearDurableComposerDrafts().catch(() => {}),
    idbDel('mobius-query-cache').catch(() => {}),
    delOutboxDb().catch(() => {}),
    ...(preserveChatOutbox
      ? []
      : [clearChatOutbox()]),
    delDatabase('mobius-signals', 'signal queue').catch(() => {}),
    delDatabase('mobius-listings', 'directory listing cache').catch(() => {}),
    // Folder permissions this owner granted must not carry over to a later
    // owner signing in on the same browser.
    delDatabase('mobius-shared-folders', 'shared folders').catch(() => {}),
    wipeSwCaches().catch(() => {}),
    // Queued precise positions and this phone's tracking state are owner data:
    // stop recording and erase them. Loaded lazily — the controller itself
    // imports this module.
    import('../lib/nativeLocation.js')
      .then((m) => m.endLocationSession())
      .catch(() => {}),
  ])
}

/** Remove every browser-local trace owned by the current signed-in owner. */
export function clearQueryCache() {
  if (sharedBrowserEnabled) return Promise.resolve()
  return clearOwnerClientState({ preserveChatOutbox: false })
}

/**
 * Retire an expired credential while retaining only intent that is already
 * partitioned by owner and epoch. The same owner may replay that intent after
 * signing in again; an explicit logout still uses clearQueryCache() and wipes
 * it with the rest of the owner-scoped browser state.
 */
export async function clearExpiredOwnerSession() {
  if (sharedBrowserEnabled) {
    clearSharedBrowserSession()
    return
  }
  clearToken()
  try { sessionStorage.setItem('auth_expired', '1') } catch {}
  await clearOwnerClientState({ preserveChatOutbox: true })
}

// Whether a rejected owner credential was cancelled before its own expiry (for
// example "sign out everywhere"), as opposed to simply timing out.
function credentialEndedEarly(credential, now = Date.now()) {
  try {
    const encoded = String(credential || '').split('.')[1]
    if (!encoded) return false
    const normalized = encoded.replace(/-/g, '+').replace(/_/g, '/')
    const payload = JSON.parse(atob(normalized.padEnd(Math.ceil(normalized.length / 4) * 4, '=')))
    const expiresAt = Number(payload?.exp) * 1000
    return Number.isFinite(expiresAt) && expiresAt > now
  } catch {
    return false
  }
}

/**
 * The one place the shell ends an owner session it found expired or revoked:
 * retire the credential, then reload into the sign-in screen. The reload is
 * deferred one tick so callers' error handling can settle first.
 *
 * Only a credential cancelled early is handed to the Möbius phone app (it
 * signs its own account out, closes the page and shows its start screen). An
 * ordinary timeout is not: the app's own sign-in outlives the workspace
 * credential, so signing it out would only add a second sign-in.
 */
export async function endExpiredOwnerSession({ credential } = {}) {
  await clearExpiredOwnerSession()
  // A shared-browser guest is not the app's account holder.
  if (!sharedBrowserEnabled && credentialEndedEarly(credential)
      && await notifyAppSignedOut()) return
  setTimeout(() => window.location.reload(), 100)
}

// Remove browser-local queues and mirrors after an explicit app-data wipe.
// Soft uninstall intentionally preserves these records so Undo can restore
// offline work. The runtime owns the IndexedDB schemas, so keep the record
// traversal there rather than duplicating it in bundled code.
export async function clearAppRuntimeData(appId) {
  const cleanups = []
  try {
    const runtime = await import(/* @vite-ignore */ MOBIUS_RUNTIME_URL)
    cleanups.push(runtime.purgeAppRuntimeData?.(appId))
  } catch {
    // The server-side wipe already succeeded. Local cleanup is best-effort and
    // the rotated installation nonce still prevents stale record reuse.
  }
  try {
    const deviceAssets = await import('../lib/deviceAssetCache.js')
    cleanups.push(deviceAssets.purgeDeviceAssetCache?.(appId))
  } catch {
    // Browser support and module loading are best-effort during data removal.
  }
  try {
    const deviceStorage = await import('../lib/deviceStorage.js')
    cleanups.push(deviceStorage.purgeDeviceStorage?.(appId))
  } catch {
    // Browser support and module loading are best-effort during data removal.
  }
  await Promise.allSettled(cleanups)
}

// The offline outbox and signal queue (mobius-runtime.js) are their OWN
// IndexedDB databases, not idb-keyval keys — so both must be dropped with
// deleteDatabase, not idbDel. The outbox holds queued writes and the read-through cache
// mirror (the `cache` store in the same DB), both owner-scoped — clearing it
// on logout keeps the next owner on a shared device from inheriting either.
// `onblocked` does NOT mean done: an open runtime connection is holding the DB.
// The runtime now closes its handles per-transaction and on `versionchange`,
// so a delete should not stay blocked; if it does we still resolve (logout must
// not hang) but warn, rather than silently claiming a clean wipe.
function delOutboxDb() {
  return delDatabase('mobius-outbox', 'outbox')
}

function delDatabase(name, label) {
  return new Promise((resolve) => {
    try {
      const req = indexedDB.deleteDatabase(name)
      req.onsuccess = req.onerror = () => resolve()
      req.onblocked = () => {
        console.warn(`mobius: ${label} DB delete blocked by an open connection on logout`)
        resolve()
      }
    } catch {
      resolve()
    }
  })
}

async function wipeSwCaches() {
  if (typeof caches === 'undefined') return
  const keys = await caches.keys()
  await Promise.all(
    cachesToDeleteOnLogout(keys).map(k => caches.delete(k))
  )
}

// A 401 from apiFetch does NOT prove the OWNER session is dead. Relay endpoints
// (/proxy, /github, /community, …) forward an UPSTREAM or provider 401 while the
// owner's Authorization header is still attached, so `status === 401 && sent a
// credential` used to sign the owner out mid-session on an unrelated failure
// (e.g. a link/map preview whose remote returned 401). Before tearing the
// session down, affirmatively confirm the owner credential itself is rejected by
// probing a cheap owner-only endpoint with the SAME token. Only a definitive 401
// from that probe means the session is genuinely invalid; anything else (200, a
// 5xx, a network error, or a token that changed underneath us) leaves the owner
// signed in. Genuine expiry is still caught here on the next owner-authenticated
// request, and independently by the system event stream on /api/events/system.
const OWNER_SESSION_PROBE_PATH = '/api/notifications/unread-count'
const OWNER_SESSION_PROBE_TIMEOUT_MS = 8000

async function ownerSessionConfirmedInvalid(ownerToken) {
  // No token to invalidate, or the stored token already moved on (a newer login
  // superseded the one that got the 401): never let a stale 401 wipe a fresher
  // session.
  if (!ownerToken || getToken() !== ownerToken) return false
  const ctrl = new AbortController()
  const timer = setTimeout(() => ctrl.abort(), OWNER_SESSION_PROBE_TIMEOUT_MS)
  try {
    const probe = await fetch(`${BASE}${OWNER_SESSION_PROBE_PATH}`, {
      method: 'GET',
      headers: { Authorization: `Bearer ${ownerToken}` },
      signal: ctrl.signal,
    })
    reportNetworkReachable()
    if (probe.status !== 401) return false
    // Re-check the token did not change while the probe was in flight.
    return getToken() === ownerToken
  } catch {
    // Network error / timeout: invalidity is unproven — fail safe, do not wipe.
    return false
  } finally {
    clearTimeout(timer)
  }
}

// A FormData body must let the browser write its own multipart boundary.
function jsonContentType(body) {
  return body instanceof FormData ? {} : { 'Content-Type': 'application/json' }
}

// A project that lives on another Möbius, opened from this one, is known
// here as `remote-<invitation id>`: its own id on its host could equal a
// project's here. Its project calls go to this Möbius's forwarding route
// (backend routes/remote_projects), which reaches the host with the member's
// own token.
const REMOTE_PROJECT_PREFIX = 'remote-'

export function remoteProjectId(inviteId) {
  return `${REMOTE_PROJECT_PREFIX}${String(inviteId)}`
}

// The accepted invitation a remote project's id here names, or null for a
// project of this Möbius.
export function remoteProjectInvite(projectId) {
  const value = String(projectId ?? '')
  return value.startsWith(REMOTE_PROJECT_PREFIX) && value.length > REMOTE_PROJECT_PREFIX.length
    ? value.slice(REMOTE_PROJECT_PREFIX.length)
    : null
}

// Where this document's API calls go. Normally this Möbius's own `/api`. An
// embedded chat from a remote project instead uses the root its opener got
// from routes/remote_project_chats, which passes the calls to the host. A
// document has one root: it holds one chat.
const REMOTE_CHAT_ROOT = /^\/api\/remote-project-chats\/[^/?#]+\/[^/?#]+$/
let apiRootPath = '/api'

export function setRemoteChatApiRoot(root) {
  if (typeof root !== 'string' || !REMOTE_CHAT_ROOT.test(root)) throw new Error('Not a remote chat root')
  apiRootPath = root
}

// The URL for an absolute `/api/...` path in this document.
export function apiUrl(path) {
  const local = BASE && path.startsWith(`${BASE}/`) ? path.slice(BASE.length) : path
  if (!/^\/api(?=[/?#]|$)/.test(local)) throw new Error(`Not an API path: ${path}`)
  return `${BASE}${apiRootPath}${local.slice(4)}`
}

export function remoteProjectPath(path) {
  const match = /^\/projects\/([^/?#]+)(.*)$/.exec(path)
  const invite = match && remoteProjectInvite(decodeURIComponent(match[1]))
  return invite ? `/remote-projects/${encodeURIComponent(invite)}${match[2]}` : path
}

// A shared browser's bearer is missing or about to expire, so the next use
// renews it first (api/projectFiles.js; apiFetch checks the same inline).
export function sharedBrowserRenewalDue() {
  return sharedBrowserEnabled && (!sharedBrowserToken || Date.now() >= sharedBrowserExpiresAt - 30_000)
}

export async function apiFetch(requestPath, options = {}) {
  const path = remoteProjectPath(requestPath)
  if (sharedBrowserEnabled) {
    // An API operation belongs to the authority that initiated it, even if
    // renewal rotates its bearer. Never send its body with a later grant.
    const authority = sharedBrowserAuthority
    const assertAuthority = () => {
      if (authority !== sharedBrowserAuthority || !sharedBrowserToken) {
        throw new Error('SHARED_ACCESS_SUPERSEDED')
      }
    }
    if (!sharedBrowserToken || Date.now() >= sharedBrowserExpiresAt - 30_000) {
      await renewSharedBrowserSession()
    }
    assertAuthority()
    const guestPath = (options.method || 'GET').toUpperCase() !== 'GET'
      ? path
      : path === '/theme'
        ? `${path}?shared_browser=${encodeURIComponent(sharedBrowserCacheBuster())}`
        : ['/chats', '/apps/'].includes(path)
        ? `${path}?shared_browser=1`
        : path
    const send = () => {
      assertAuthority()
      return fetch(`${BASE}/api${guestPath}`, {
        ...options, credentials: 'same-origin',
        headers: { ...jsonContentType(options.body), ...getAuthHeaders(options.headers), 'X-Mobius-Shared-Browser': '1' },
      })
    }
    const tokenAtSend = sharedBrowserToken
    let response = await send()
    assertAuthority()
    if (response.status === 401) {
      if (sharedBrowserToken === tokenAtSend) await renewSharedBrowserSession()
      assertAuthority()
      response = await send()
      assertAuthority()
      if (response.status === 401) {
        clearSharedBrowserSession()
        throw new Error('SHARED_ACCESS_ENDED')
      }
    }
    return response
  }
  const headers = {
    ...jsonContentType(options.body),
    ...getAuthHeaders(options.headers),
  }
  const sentCredential = Object.entries(headers).some(
    ([name, value]) => name.toLowerCase() === 'authorization' && !!value,
  )
  // Capture the exact owner token this request rode with, so a later 401 is
  // confirmed and cleared against THAT credential, not whatever is stored by the
  // time the response lands.
  const ownerTokenAtSend = ephemeralAuthEnabled ? null : getToken()
  // Likewise the scoped session: a refusal of a pass this document has since
  // replaced (a renewed project pass) says nothing about the current one.
  const ephemeralGenerationAtSend = ephemeralSessionGeneration

  // Opt-in timeout: callers that must not hang forever (e.g. the background
  // reconcile poll and message fetches — see ChatView) pass `timeoutMs`.
  // Compose it with a caller-owned lifecycle signal instead of making the two
  // mutually exclusive: a visible request is time-boxed, while hiding/unmounting
  // its owner can still release the connection immediately.
  const { timeoutMs, ...fetchOptions } = options
  let signal = fetchOptions.signal
  let timeoutTimer
  let removeCallerAbort
  if (timeoutMs) {
    const ctrl = new AbortController()
    if (signal) {
      const callerSignal = signal
      const relayCallerAbort = () => ctrl.abort(callerSignal.reason)
      if (callerSignal.aborted) relayCallerAbort()
      else {
        callerSignal.addEventListener('abort', relayCallerAbort, { once: true })
        removeCallerAbort = () => {
          callerSignal.removeEventListener('abort', relayCallerAbort)
        }
      }
    }
    timeoutTimer = setTimeout(() => {
      const error = new Error('Request timed out')
      error.name = 'TimeoutError'
      ctrl.abort(error)
    }, timeoutMs)
    signal = ctrl.signal
  }

  let res
  try {
    res = await fetch(apiUrl(`/api${path}`), { ...fetchOptions, headers, signal })
    // HTTP status is application evidence, not transport evidence. Even a 401
    // or 500 proves that this live server answered and must repair a stale
    // Offline/Checking verdict before the caller handles the status itself.
    reportNetworkReachable()
  } catch (error) {
    // The request is evidence, not a verdict. Ask the shared reachability store
    // to verify promptly; its hysteresis still prevents one transient failure
    // from flapping every retained chat offline. A caller-owned lifecycle abort
    // is not network evidence; checking connectivity for routine pane switches
    // would add needless requests. Our deadline aborts with TimeoutError and does
    // still enter the verification path.
    if (error?.name !== 'AbortError') void verifyConnectivity()
    throw error
  } finally {
    if (timeoutTimer) clearTimeout(timeoutTimer)
    removeCallerAbort?.()
  }

  // The setup wizard's grace covers only the owner's own sign-in: a scoped
  // session's refusal always ends it, even in a tab that once ran setup.
  if (res.status === 401 && sentCredential && (ephemeralAuthEnabled || !setupSession.isInProgress())) {
    if (ephemeralAuthEnabled) {
      // Handed back like any other error status: it neither ends the live
      // session nor is replayed with it.
      if (ephemeralGenerationAtSend !== ephemeralSessionGeneration) return res
      clearEphemeralAuthSession()
      window.dispatchEvent(new CustomEvent('mobius:ephemeral-auth-expired'))
      window.dispatchEvent(new CustomEvent('mobius:chat-embed-auth-expired'))
      throw new Error('EMBED_AUTH_EXPIRED')
    }
    // Not proof the OWNER session failed: an upstream/provider 401 relayed by
    // /proxy, /github, or /community carries the owner header too. Confirm the
    // owner credential itself is rejected before wiping; otherwise hand the 401
    // back to the caller to handle like any other error status.
    if (!(await ownerSessionConfirmedInvalid(ownerTokenAtSend))) {
      return res
    }
    // Await the cache wipe before reloading. Without this, the page
    // reload aborts the IndexedDB delete and the next owner could see
    // stale chats/messages from the cached query data.
    // Keep accepted chat intent through an expired credential. Each record is
    // partitioned by owner+epoch and can only replay after a matching login;
    // explicit Settings logout still uses the default full wipe.
    await endExpiredOwnerSession({ credential: ownerTokenAtSend })
    // Throw a typed error so callers' try/catch/finally blocks run (stopping
    // spinners) before the page goes away. Previously we returned a
    // never-resolving promise, which left finally{} clauses dangling for the
    // entire reload window — visible as stuck loading state.
    throw new Error('AUTH_EXPIRED')
  }

  return res
}

// Shell-owned UI sometimes needs to invoke a generic app-attributed contract
// (for example, starting an app-owned agent handoff without navigating away).
// Keep that short-lived authority separate from apiFetch's OWNER-session 401
// handling: an expired app token must never sign the owner out.
async function appScopedFetch(path, appToken, options = {}) {
  if (!appToken) throw new Error('App authorization is unavailable')
  const headers = {
    'Content-Type': 'application/json',
    ...(options.headers || {}),
    Authorization: `Bearer ${appToken}`,
  }
  const response = await fetch(`${BASE}/api${path}`, { ...options, headers })
  reportNetworkReachable()
  return response
}

/**
 * Evict one offline shell projection after a confirmed list-affecting write.
 *
 * `/api/chats` and `/api/apps/` are NetworkFirst so the drawer remains useful
 * offline. That cache is intentionally allowed to be stale for a read, but a
 * successful mutation is stronger evidence: keeping the pre-write cached GET
 * lets the very next refetch resurrect a deleted row (or hide a recovered
 * one). CacheStorage is shared by every tab on this device, so this also
 * repairs their fallback layer. Best-effort by contract: a storage/quota
 * failure must never turn a committed server mutation into a client failure.
 */
export async function invalidateShellListCache(kind, {
  cacheStorage = typeof caches === 'undefined' ? null : caches,
  origin = typeof location === 'undefined' ? null : location.origin,
  timeoutMs,
} = {}) {
  if (!cacheStorage || !origin) return false
  const pathname = kind === 'chats'
    ? `${BASE}/api/chats`
    : kind === 'apps'
      ? `${BASE}/api/apps/`
      : null
  if (!pathname) return false
  const invalidate = async () => {
    const cache = await cacheStorage.open(SHELL_DATA_CACHE)
    return await cache.delete(new URL(pathname, origin).href)
  }
  try {
    if (!timeoutMs) return await invalidate()
    let timer
    return await Promise.race([
      invalidate(),
      new Promise(resolve => {
        timer = setTimeout(() => resolve(false), timeoutMs)
      }),
    ]).finally(() => clearTimeout(timer))
  } catch {
    return false
  }
}

async function listAffectingMutation(kind, path, options) {
  const response = await apiFetch(path, options)
  // A 404 on DELETE is authoritative too: the local projection is stale and
  // must not keep falling back to a cache that claims the row still exists.
  if (response.ok || (options?.method === 'DELETE' && response.status === 404)) {
    await invalidateShellListCache(kind)
  }
  return response
}

/**
 * A list-affecting write whose repeat is harmless (the server leaves an
 * already-applied state unchanged), resent once if the connection fails.
 *
 * A phone returning from the background often sends its first request on a
 * connection the network has already dropped; fetch then rejects with a
 * TypeError before any response. One immediate resend opens a fresh
 * connection. Only transport failures repeat: an HTTP status is the server's
 * answer, and aborts or expired sessions are deliberate. Use only for
 * operations that are safe to apply twice.
 */
async function repeatableListMutation(kind, path, options) {
  try {
    return await listAffectingMutation(kind, path, options)
  } catch (error) {
    if (!(error instanceof TypeError)) throw error
    return await listAffectingMutation(kind, path, options)
  }
}

async function pinnedMutation(path, {
  method,
  body,
  cacheKinds,
  label,
  timeoutMs = PINNED_MUTATION_TIMEOUT_MS,
}) {
  const controller = new AbortController()
  let timer
  if (timeoutMs) {
    timer = setTimeout(() => {
      const error = new Error('Request timed out')
      error.name = 'TimeoutError'
      controller.abort(error)
    }, timeoutMs)
  }
  try {
    const response = await apiFetch(path, {
      method,
      body: JSON.stringify(body),
      signal: controller.signal,
    })
    return await jsonOrThrow(response, label)
  } finally {
    if (timer) clearTimeout(timer)
    // A timed-out write is ambiguous: it may have committed after the client
    // stopped waiting. Retire the stale offline snapshot on both success and
    // failure so the caller's recovery read can converge on live truth.
    await Promise.all(cacheKinds.map(kind => invalidateShellListCache(kind, {
      timeoutMs: PINNED_CACHE_INVALIDATION_TIMEOUT_MS,
    })))
  }
}

async function pinnedResourceMutation(
  kind,
  path,
  pinned,
  {
    timeoutMs = PINNED_MUTATION_TIMEOUT_MS,
    intentWitness = null,
  } = {},
) {
  const witness = intentWitness || await reservePinnedIntent()
  return pinnedMutation(path, {
    method: 'PATCH',
    body: { pinned, ...witness },
    cacheKinds: kind ? [kind] : [],
    label: 'Pin update failed',
    timeoutMs,
  })
}

async function pinnedOrderMutation(
  items,
  {
    timeoutMs = PINNED_MUTATION_TIMEOUT_MS,
    intentWitness = null,
  } = {},
) {
  const witness = intentWitness || await reservePinnedIntent()
  // The combined order spans both NetworkFirst shell projections. Evict both
  // even after an ambiguous timeout; in-memory queries retain the current UI
  // while the next live read establishes the committed order.
  return pinnedMutation('/chats/pinned-order', {
    method: 'PUT',
    body: { items, ...witness },
    cacheKinds: ['chats', 'apps'],
    label: 'Pinned reorder failed',
    timeoutMs,
  })
}

function allocatePinIntentWitness(storage) {
  let state = fallbackPinIntentState
  try {
    const stored = JSON.parse(storage.getItem(PIN_INTENT_STORAGE_KEY))
    if (
      typeof stored?.client === 'string'
      && stored.client.length > 0
      && stored.client.length <= 64
      && Number.isSafeInteger(stored.version)
      && stored.version >= 0
    ) state = stored
  } catch {}
  if (!state) {
    state = {
      client: globalThis.crypto?.randomUUID?.()
        || `${Date.now().toString(36)}-${Math.random().toString(36).slice(2)}`,
      version: 0,
    }
  }
  state = { client: state.client, version: state.version + 1 }
  fallbackPinIntentState = state
  try { storage.setItem(PIN_INTENT_STORAGE_KEY, JSON.stringify(state)) } catch {}
  return {
    pin_intent_client: state.client,
    pin_intent_version: state.version,
  }
}

export async function reservePinnedIntent() {
  // Web Locks makes the shared localStorage increment atomic across sibling
  // tabs. Where that primitive or storage is unavailable, sessionStorage gives
  // each tab an isolated client identity and the module fallback still orders
  // the one queue whose timed-out request can overlap its successor.
  if (
    typeof navigator !== 'undefined'
    && navigator.locks?.request
    && typeof localStorage !== 'undefined'
  ) {
    return navigator.locks.request(
      PIN_INTENT_LOCK,
      () => allocatePinIntentWitness(localStorage),
    )
  }
  // Do not use sessionStorage here: a newly opened tab may inherit a snapshot
  // from its opener. One module-local client keeps the fallback honestly
  // document-scoped instead of creating equal cross-document witnesses.
  return allocatePinIntentWitness({ getItem: () => null, setItem: () => {} })
}

/**
 * Decode a JSON API response at the client boundary. Endpoints that expose a
 * data-object contract (rather than the raw Fetch Response contract used by
 * most existing query hooks) should use this helper so callers cannot confuse
 * Response fields such as `url` with fields from the response body.
 */
export async function jsonOrThrow(response, label = 'Request failed') {
  let body = null
  try {
    body = await response.json()
  } catch (error) {
    // Preserve lifecycle and deadline outcomes from a body stream. Replacing
    // them with "invalid JSON" would hide why a bounded operation stopped and
    // prevent its owner from choosing the right recovery path.
    if (error?.name === 'AbortError' || error?.name === 'TimeoutError') throw error
    if (response.ok) throw new Error(`${label}: invalid JSON response`)
  }
  if (!response.ok) {
    const detail = body?.detail
    const reason = typeof detail === 'string'
      ? detail
      : (detail?.message || `${label} (${response.status})`)
    // A compile refusal's reason and location live in its sanitized
    // diagnostic; the message alone only says that compilation failed.
    const diagnostic = detail?.code === 'compile_failed' && typeof detail.stderr === 'string'
      ? detail.stderr.trim()
      : ''
    const message = diagnostic ? `${reason}\n${diagnostic}` : reason
    const error = new Error(message)
    error.status = response.status
    error.detail = detail
    if (detail && typeof detail === 'object' && typeof detail.code === 'string') {
      error.code = detail.code
    }
    throw error
  }
  return body
}

// The platform's DELETION-EVIDENCE CONTRACT. A resource missing from a LIST read is
// only a HINT, never proof it was deleted: the /api/{chats,apps,...}/ list routes are
// NetworkFirst (sw.js), so a slow or offline read can resolve from a stale SW cache
// fallback that is byte-indistinguishable from a live response — and a filtered list
// (e.g. /api/chats hides app-attributed chats) or a lagging list can omit a live one.
// The ONLY authoritative deletion evidence is a direct per-resource GET returning 404
// (the backend's live_*_or_404 tombstone). This helper classifies one such probe so
// every caller reads the contract the same way instead of re-deriving it:
//   'deleted' — a real 404: the resource is genuinely gone; safe to tear it down.
//   'exists'  — a 2xx: present, merely off the filtered/lagging list; keep it.
//   'unknown' — any other status, or a network / timeout / offline / auth error: NOT
//               deletion evidence, so the caller must leave the resource alone.
// It owns only "what counts as gone"; each caller owns its own stale-guard + teardown.
export async function probeDeletion(path) {
  try {
    const res = await apiFetch(path, { timeoutMs: 15000 })
    if (res.status === 404) return 'deleted'
    if (res.ok) return 'exists'
    return 'unknown'
  } catch {
    return 'unknown'
  }
}

/** The API path of one chat, with its id kept to a single path segment.
 * Chat ids reach the shell from links, app frames and restored storage; a raw
 * `../` id would otherwise climb to another authenticated /api route. Build
 * every `/chats/<id>` request with this (or `encodeURIComponent`); the
 * chat-path guard in internalNavigation.test.js refuses raw interpolation. */
export function chatPath(chatId, suffix = '') {
  return `/chats/${encodeURIComponent(chatId)}${suffix}`
}

export const api = {
  // Public build identity. Used by Settings to show the served platform build
  // and frontend bundle identity.
  version: () => apiFetch('/version'),
  auth: {
    /**
     * Login runs before any JWT exists, so the auth interceptor adds no
     * Authorization header. It still goes through apiFetch so the path
     * and base-prefix logic stay centralized.
     */
    login: ({ username, password }) => apiFetch('/auth/token', {
      method: 'POST',
      headers: { 'Content-Type': 'application/x-www-form-urlencoded' },
      body: new URLSearchParams({ username, password }),
    }),
    mobius: {
      // This is a top-level browser navigation, not an API fetch. The fetch
      // base may be a container-local address in production builds; the login
      // handoff must begin on the origin the owner is actually viewing.
      startUrl: () => '/api/auth/mobius/login/start',
      session: () => apiFetch('/auth/mobius/login/session', { method: 'POST' }),
    },
    // One-time sign-in pass for an app being added to the iOS home screen,
    // where the new web app gets its own empty storage container. `mint`
    // needs the current session; `redeem` runs in the installed app, which
    // by definition has none yet.
    installPass: {
      mint: (slug) => apiFetch('/auth/install-pass', {
        method: 'POST',
        body: JSON.stringify({ slug }),
      }),
      redeem: (installPass, slug) => apiFetch('/auth/install-pass/redeem', {
        method: 'POST',
        body: JSON.stringify({ install_pass: installPass, slug }),
      }),
    },
    // iOS copies cookies, but not localStorage, into a newly installed Home
    // Screen web app. Prepare places only an opaque one-use reference in an
    // HttpOnly cookie; the installed shell exchanges it for its own session.
    shellInstallPass: {
      prepare: ({ signal, timeoutMs = SHELL_INSTALL_PASS_TIMEOUT_MS } = {}) => (
        apiFetch('/auth/shell-install-pass', { method: 'POST', signal, timeoutMs })
      ),
      redeem: ({ signal, timeoutMs = SHELL_INSTALL_PASS_TIMEOUT_MS } = {}) => (
        apiFetch('/auth/shell-install-pass/redeem', { method: 'POST', signal, timeoutMs })
      ),
      revoke: ({ signal, timeoutMs = SHELL_INSTALL_PASS_TIMEOUT_MS } = {}) => (
        apiFetch('/auth/shell-install-pass/revoke', { method: 'POST', signal, timeoutMs })
      ),
    },
    // One-use sign-in the desktop app carries into a locally hosted
    // workspace's fresh window. The native window can't copy a cookie into the
    // webview the way iOS can, so the opaque pass travels in the body. The
    // caller owns the deadline: its signal also bounds the body read, which
    // apiFetch's own timeoutMs would not.
    desktopSignIn: {
      redeem: (pass, { signal } = {}) => apiFetch('/auth/desktop-sign-in/redeem', {
        method: 'POST',
        body: JSON.stringify({ pass }),
        signal,
      }),
    },
    setup: {
      status: () => apiFetch('/auth/setup/status'),
      create: (payload) => apiFetch('/auth/setup', {
        method: 'POST',
        body: JSON.stringify(payload),
      }),
    },
    provider: {
      statuses: () => apiFetch('/auth/providers/status'),
      appToken: (appId) => apiFetch('/auth/app-token', {
        method: 'POST',
        body: JSON.stringify({ app_id: appId }),
      }),
      disconnect: (provider) => apiFetch(`/auth/provider/${encodeURIComponent(provider)}/disconnect`, { method: 'POST' }),
      claude: {
        startLogin: () => apiFetch('/auth/provider/login', { method: 'POST' }),
        submitCode: (code) => apiFetch('/auth/provider/code', {
          method: 'POST',
          body: JSON.stringify({ code }),
        }),
      },
      codex: {
        startLogin: () => apiFetch('/auth/provider/codex/login', { method: 'POST' }),
        status: () => apiFetch('/auth/provider/codex/status'),
      },
      mobius: {
        startLogin: () => apiFetch('/auth/provider/mobius/login', { method: 'POST' }),
      },
    },
  },
  chats: {
    // One bounded drawer page; `query` continues it (lib/chatListPages.js).
    // The first read stays the bare `/chats` the service worker keeps for
    // offline launches.
    list: (options = {}, query = '') => apiFetch(query ? `/chats?${query}` : '/chats', options),
    // The drawer rows for just these chats: same projection as `list`.
    rows: (ids, options = {}) => apiFetch(
      `/chats?${ids.map(id => `ids=${encodeURIComponent(id)}`).join('&')}`,
      options,
    ),
    search: (query, options = {}) => apiFetch(
      `/chats/search?q=${encodeURIComponent(query)}`,
      { timeoutMs: 10000, ...options },
    ),
    create: (payload, options = {}) => listAffectingMutation('chats', '/chats', {
      ...options,
      method: 'POST',
      body: JSON.stringify(payload),
    }),
    // A new chat continuing this one through the reply stored as
    // `throughId`; answers the same shape as `create`.
    branch: (chatId, throughId) => listAffectingMutation(
      'chats', `/chats/${encodeURIComponent(chatId)}/branch`, {
        method: 'POST',
        body: JSON.stringify({ through_id: throughId }),
      },
    ),
    send: (chatId, payload, options = {}) => apiFetch(`/chats/${encodeURIComponent(chatId)}/messages`, {
      ...options,
      method: 'POST',
      body: JSON.stringify(payload),
    }),
    // In-place compaction: optional owner guidance shapes the fresh briefing;
    // omitting it preserves the bodyless route used by older clients.
    compact: (chatId, { instructions = '', batch_id, recovery_id, ...options } = {}) => apiFetch(
      `/chats/${encodeURIComponent(chatId)}/compact`,
      {
        ...options,
        method: 'POST',
        ...(instructions || batch_id || recovery_id
          ? { body: JSON.stringify({ ...(instructions ? { instructions } : {}), batch_id, recovery_id }) }
          : {}),
      },
    ),
    compactProgress: (chatId, options = {}) => apiFetch(
      `/chats/${encodeURIComponent(chatId)}/compact-progress`, options,
    ),
    compactStop: (chatId, options = {}) => apiFetch(
      `/chats/${encodeURIComponent(chatId)}/compact-stop`, { ...options, method: 'POST' },
    ),
    runtime: (chatId, options = {}) => apiFetch(
      `/chats/${encodeURIComponent(chatId)}/runtime`,
      options,
    ),
    // Every chat's open approvals: `[{ chat_id, title, requests }]`.
    openApprovals: () => apiFetch('/chats/input-requests/approvals'),
    // Answer some of the chat's open owner requests:
    // `{ answers: [{ request_id, revision, selected?, text? }], attachments, cid }`.
    ownerAnswers: (chatId, body) => apiFetch(
      `/chats/${encodeURIComponent(chatId)}/input-requests/answers`,
      { method: 'POST', body: JSON.stringify(body) },
    ),
    // Mute or unmute the open requests shown: `{ muted, requests: [{ request_id, revision }] }`.
    // Only whether they need the owner changes; they stay open as they are.
    ownerMute: (chatId, body) => apiFetch(
      `/chats/${encodeURIComponent(chatId)}/input-requests/mute`,
      { method: 'POST', body: JSON.stringify(body) },
    ),
    // Restart now on one restart request, at the revision shown; while the
    // block is pinned, at the reply it is pinned at (`answerSiteRunId`).
    ownerRestart: (chatId, requestId, revision, { answerSiteRunId } = {}) => apiFetch(
      `/chats/${encodeURIComponent(chatId)}/input-requests/${encodeURIComponent(requestId)}/restart`,
      { method: 'POST', body: JSON.stringify({ revision, ...(answerSiteRunId ? { answer_site_run_id: answerSiteRunId } : {}) }) },
    ),
    activity: (chatId, { before, limit = 50, ...options } = {}) => apiFetch(
      `/chats/${encodeURIComponent(chatId)}/activity?${new URLSearchParams({ limit, ...(before ? { before } : {}) })}`,
      options,
    ),
    usage: (chatId, options = {}) => apiFetch(
      `/chats/${encodeURIComponent(chatId)}/usage`,
      options,
    ),
    // Estimated tokens of each part Möbius adds to the context (/context).
    contextSizes: (chatId, options = {}) => apiFetch(
      `/chats/${encodeURIComponent(chatId)}/context-sizes`,
      options,
    ),
    // `/btw`: an answer from a temporary copy of the chat. The copy rereads the
    // whole chat first, so it can take far longer than an ordinary read.
    askSideQuestion: (chatId, question, options = {}) => apiFetch(
      `/chats/${encodeURIComponent(chatId)}/btw`,
      {
        timeoutMs: 200_000,
        ...options,
        method: 'POST',
        body: JSON.stringify({ question }),
      },
    ),
    // "Add to chat" for a side question; `cid` makes a retried add idempotent.
    keepSideQuestion: (chatId, payload, options = {}) => apiFetch(
      `/chats/${encodeURIComponent(chatId)}/side-questions`,
      { ...options, method: 'POST', body: JSON.stringify(payload) },
    ),
    goalPlan: (chatId, options = {}) => apiFetch(
      `/chats/${encodeURIComponent(chatId)}/goal-plan`,
      options,
    ),
    stop: (chatId, options = {}) => apiFetch('/chat/stop', {
      ...options,
      method: 'POST',
      body: JSON.stringify({ chat_id: chatId }),
    }),
    detail: (chatId, { limit, compact, anchor, signal, timeoutMs } = {}) => {
      const params = new URLSearchParams()
      if (limit !== undefined) params.set('limit', String(limit))
      if (compact !== undefined) params.set('compact', compact ? '1' : '0')
      if (anchor) params.set('anchor', String(anchor))
      const query = params.toString()
      return apiFetch(
        chatPath(chatId, query ? `?${query}` : ''),
        { signal, timeoutMs },
      )
    },
    currentUsage: (chatId, { provider, providerSessionId, signal } = {}) => {
      const params = new URLSearchParams({
        provider,
        provider_session_id: providerSessionId,
      })
      return apiFetch(
        `/chats/${encodeURIComponent(chatId)}/usage/current?${params}`,
        { signal },
      )
    },
    update: (chatId, payload) => listAffectingMutation('chats', chatPath(chatId), {
      method: 'PATCH',
      body: JSON.stringify(payload),
    }),
    setPinned: (chatId, pinned, options) => pinnedResourceMutation(
      'chats', chatPath(chatId), pinned, options,
    ),
    markFailureSeen: (chatId, activityVersion) => apiFetch(
      `/chats/${encodeURIComponent(chatId)}/failure-activity/seen`,
      {
        method: 'POST',
        body: JSON.stringify({ activity_version: activityVersion }),
      },
    ),
    // Chats and apps share one pinned section, so its order is one transaction
    // even though the rows live in two resource tables.
    reorderPinned: pinnedOrderMutation,
    // Archiving files a chat under Archived without touching its history or
    // work; restoring returns it to Recents. Both answer the persisted
    // `{ archived_at, pinned_at }` so the drawer can settle its rows.
    archive: (chatId) => repeatableListMutation(
      'chats', `/chats/${encodeURIComponent(chatId)}/archive`, { method: 'POST' },
    ),
    unarchive: (chatId) => repeatableListMutation(
      'chats', `/chats/${encodeURIComponent(chatId)}/unarchive`, { method: 'POST' },
    ),
    remove: (chatId) => listAffectingMutation(
      'chats', chatPath(chatId), { method: 'DELETE' },
    ),
    recover: (chatId, payload) => listAffectingMutation(
      'chats', chatPath(chatId, '/recover'), {
        method: 'POST',
        body: payload ? JSON.stringify(payload) : undefined,
      },
    ),
  },
  appChats: {
    listWithToken: (appToken, { scope } = {}) => {
      const query = scope ? `?scope=${encodeURIComponent(scope)}` : ''
      return appScopedFetch(`/app-chats${query}`, appToken)
    },
    startWithToken: (appToken, payload) => appScopedFetch(
      '/app-chats/start', appToken, {
        method: 'POST',
        body: JSON.stringify(payload),
      },
    ),
  },
  secureInputs: {
    savedState: (chatId, requestId) => apiFetch(
      `/secure-inputs/${encodeURIComponent(chatId)}/${encodeURIComponent(requestId)}/saved-state`,
    ),
    submit: (chatId, requestId, payload) => apiFetch(
      `/secure-inputs/${encodeURIComponent(chatId)}/${encodeURIComponent(requestId)}/submit`,
      { method: 'POST', body: JSON.stringify(payload) },
    ),
    // A request names the revision the owner was shown (`{ request_revision }`),
    // so a stale tab cancels nothing.
    cancel: (chatId, requestId, shown = {}) => apiFetch(
      `/secure-inputs/${encodeURIComponent(chatId)}/${encodeURIComponent(requestId)}/cancel`,
      { method: 'POST', body: JSON.stringify(shown) },
    ),
  },
  // Settings › Keys. Only reveal (the owner's Show) ever returns a value.
  keys: {
    list: (options = {}) => apiFetch('/keys', options),
    put: (name, body) => apiFetch(`/keys/${encodeURIComponent(name)}`, {
      method: 'PUT',
      body: JSON.stringify(body),
    }),
    revoke: (name) => apiFetch(`/keys/${encodeURIComponent(name)}`, { method: 'DELETE' }),
    // Signs a sign-in key out: the vault revokes its refresh token and forgets it.
    signOut: (name) => apiFetch(`/keys/${encodeURIComponent(name)}/oauth2/disconnect`, { method: 'POST' }),
    reveal: (name, part) => apiFetch(`/keys/${encodeURIComponent(name)}/value${part && part !== 'value' ? `?part=${encodeURIComponent(part)}` : ''}`),
    // Sends one request with the key added by the vault (`host/path?query`).
    use: (name, destination, init = {}) => apiFetch(`/keys/use/${encodeURIComponent(name)}/${destination}`, init),
    approve: (requestId, body = {}) => apiFetch(`/keys/requests/${encodeURIComponent(requestId)}/approve`, {
      method: 'POST',
      body: JSON.stringify(body),
    }),
    // The ticket names the exact request the owner saw, so a card left open
    // never answers a newer request that reuses the same id.
    deny: (requestId, ticket) => apiFetch(`/keys/requests/${encodeURIComponent(requestId)}/deny`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(ticket ? { ticket } : {}),
    }),
    forgetRequest: (requestId) => apiFetch(`/keys/requests/${encodeURIComponent(requestId)}`, { method: 'DELETE' }),
    // The vault password: typed only here, in the owner's own session.
    setPassword: (body) => apiFetch('/keys/lock/password', { method: 'PUT', body: JSON.stringify(body) }),
    checkPassword: (password) => apiFetch('/keys/lock/check', { method: 'POST', body: JSON.stringify({ password }) }),
    unlock: (name, password, forGood = false) => apiFetch(`/keys/${encodeURIComponent(name)}/unlock`, {
      method: 'POST',
      body: JSON.stringify({ password, ...(forGood ? { for_good: true } : {}) }),
    }),
    relock: (name) => apiFetch(`/keys/${encodeURIComponent(name)}/relock`, { method: 'POST' }),
    // Email reset of a forgotten vault password: a code from the owner's mobius.you account.
    recovery: (options = {}) => apiFetch('/keys/lock/recovery', options),
    turnOnRecovery: (password) => apiFetch('/keys/lock/recovery', { method: 'POST', body: JSON.stringify({ password }) }),
    sendResetCode: () => apiFetch('/keys/lock/recovery/code', { method: 'POST' }),
    checkResetCode: (code) => apiFetch('/keys/lock/recovery/check', { method: 'POST', body: JSON.stringify({ code }) }),
    resetPassword: (code, password) => apiFetch('/keys/lock/recovery/reset', {
      method: 'POST',
      body: JSON.stringify({ code, password }),
    }),
    usage: (name, limit = 8) => apiFetch(
      `/keys/usage?${new URLSearchParams({ key: name, limit: String(limit) })}`,
    ),
  },
  apps: {
    list: (options = {}) => apiFetch('/apps/', options),
    // Apps in their 7-day recovery window (undo with `recover`, below).
    uninstalled: (options = {}) => apiFetch('/apps/uninstalled', options),
    chatArtifacts: (chatId, options = {}) => apiFetch(
      `/apps/chat-artifacts/${encodeURIComponent(chatId)}`,
      options,
    ),
    markChatArtifactsSeen: (chatId, touches) => apiFetch(
      `/apps/chat-artifacts/${encodeURIComponent(chatId)}/seen`, {
        method: 'POST',
        body: JSON.stringify({ touches }),
      },
    ),
    sourceFiles: (appId, path = '', { signal, recursive = false } = {}) => apiFetch(
      `/apps/${encodeURIComponent(appId)}/source/files?path=${encodeURIComponent(path)}${recursive ? '&recursive=true' : ''}`,
      { signal },
    ),
    sourceGitStatus: (appId, { signal } = {}) => apiFetch(
      `/apps/${encodeURIComponent(appId)}/source/git/status`,
      { signal },
    ),
    sourceGitDiff: (appId, path, { signal } = {}) => apiFetch(
      `/apps/${encodeURIComponent(appId)}/source/git/diff?path=${encodeURIComponent(path)}`,
      { signal },
    ),
    readSourceFile: (appId, path, { download = false, signal } = {}) => apiFetch(
      `/apps/${encodeURIComponent(appId)}/source/file?path=${encodeURIComponent(path)}${download ? '&download=true' : ''}`,
      { signal },
    ),
    writeSourceFile: (appId, path, content, expectedRevision) => apiFetch(
      `/apps/${encodeURIComponent(appId)}/source/file?path=${encodeURIComponent(path)}`,
      {
        method: 'PUT',
        body: JSON.stringify({
          content,
          ...(expectedRevision !== undefined
            ? { expected_revision: expectedRevision }
            : {}),
        }),
      },
    ),
    writeSourceBytes: (appId, path, bytes, expectedRevision = undefined) => apiFetch(
      `/apps/${encodeURIComponent(appId)}/source/file-bytes?path=${encodeURIComponent(path)}`,
      {
        method: 'PUT',
        headers: {
          'Content-Type': 'application/octet-stream',
          ...(expectedRevision === null
            ? { 'If-None-Match': '*' }
            : typeof expectedRevision === 'string'
              ? { 'If-Match': expectedRevision }
              : {}),
        },
        body: bytes,
      },
    ),
    createSourceFolder: (appId, path) => apiFetch(
      `/apps/${encodeURIComponent(appId)}/source/folder`,
      { method: 'POST', body: JSON.stringify({ path }) },
    ),
    deleteSourcePath: (appId, path) => apiFetch(
      `/apps/${encodeURIComponent(appId)}/source/file?path=${encodeURIComponent(path)}`,
      { method: 'DELETE' },
    ),
    moveSourcePath: (appId, { from_path, to_path, create_parents, expect_source }) => apiFetch(
      `/apps/${encodeURIComponent(appId)}/source/move`,
      { method: 'POST', body: JSON.stringify({ from_path, to_path, create_parents, expect_source }) },
    ),
    applySource: payload => apiFetch('/apps/apply', {
      method: 'POST', body: JSON.stringify(payload),
    }),
    markOpened: (appId) => apiFetch(`/apps/${appId}/opened`, {
      method: 'POST',
    }),
    // First-open consent: what a Store app asks for, and the owner's answer.
    consent: (appId) => apiFetch(`/apps/${appId}/consent`),
    acceptConsent: (appId, digest) => apiFetch(`/apps/${appId}/consent`, {
      method: 'POST', body: JSON.stringify({ digest }),
    }),
    creditsBalance: () => apiFetch('/identity/credits/balance'),
    // Every credits charge waits for the owner's Pay or Cancel.
    waitingPayments: (appId) => apiFetch(`/apps/${appId}/credits-charges`),
    answerPayment: (appId, paymentId, pay) => apiFetch(`/apps/${appId}/credits-charges/${encodeURIComponent(paymentId)}`, {
      method: 'POST', body: JSON.stringify({ pay }),
    }),
    markActivitySeen: (appId, activityVersion, appCreatedAt) => apiFetch(`/apps/${appId}/activity/seen`, {
      method: 'POST',
      body: JSON.stringify({ activity_version: activityVersion, app_created_at: appCreatedAt }),
    }),
    update: (appId, payload) => listAffectingMutation('apps', `/apps/${appId}`, {
      method: 'PATCH',
      body: JSON.stringify(payload),
    }),
    setPinned: (appId, pinned, options) => pinnedResourceMutation(
      'apps', `/apps/${appId}`, pinned, options,
    ),
    publishHosted: (appId) => listAffectingMutation(
      'apps', `/apps/${appId}/hosted-publication`, { method: 'PUT' },
    ),
    stopHosted: (appId) => listAffectingMutation(
      'apps', `/apps/${appId}/hosted-publication`, { method: 'DELETE' },
    ),
    remove: (appId) => listAffectingMutation(
      'apps', `/apps/${appId}`, { method: 'DELETE' },
    ),
    recover: (appId, payload) => listAffectingMutation(
      'apps', `/apps/${appId}/recover`, {
        method: 'POST',
        body: payload ? JSON.stringify(payload) : undefined,
      },
    ),
    // Erases an uninstalled app now instead of at the end of its 7-day window.
    // Final: there is no recover afterwards.
    deletePermanently: (appId) => apiFetch(
      `/apps/${appId}/permanent`, { method: 'DELETE' },
    ),
    // Wipes the app's runtime storage back to empty while KEEPING it
    // installed — distinct from `remove` (which tombstones the whole app).
    deleteData: (appId) => apiFetch(`/apps/${appId}/data`, { method: 'DELETE' }),
    // Stable base URL. AppCanvas appends `?v=<app.frame_version>` so the
    // service worker can serve cached offline-capable apps cache-first while
    // app edits naturally become cache misses. The backend still sends ETags
    // for browser-cache revalidation on non-SW/cold paths.
    frameUrl: (appId) => `${BASE}/api/apps/${appId}/frame`,
    // AppCanvas fetches compiled code from the controlled shell document and
    // transfers it to the opaque frame. Keep the stable base URL here; the
    // broker appends the scoped token + versioned service-worker cache key.
    moduleUrl: (appId) => `${BASE}/api/apps/${appId}/module`,
  },
  chatWaits: {
    // The whole claim texts a Goal or wait view showed in part.
    dependencyText: (dependencyId, options = {}) => apiFetch(
      `/chat-waits/dependencies/${encodeURIComponent(dependencyId)}/text`,
      options,
    ),
  },
  agentCoordination: {
    history: (chatId, { before, limit = 50 } = {}) => apiFetch(
      `/agent-coordination/chats/${encodeURIComponent(chatId)}/history?${new URLSearchParams({ limit, ...(before ? { before } : {}) })}`,
    ),
    chat: (chatId, options = {}) => apiFetch(
      `/agent-coordination/chats/${encodeURIComponent(chatId)}`,
      options,
    ),
    message: (chatId, messageId, options = {}) => apiFetch(
      `/agent-coordination/chats/${encodeURIComponent(chatId)}/messages/${encodeURIComponent(messageId)}`,
      options,
    ),
    project: (projectId, options = {}) => apiFetch(
      `/agent-coordination/projects/${encodeURIComponent(projectId)}`,
      options,
    ),
  },
  projects: {
    list: (options = {}) => apiFetch('/projects', options),
    templates: () => apiFetch('/projects/templates'),
    importSources: () => apiFetch('/projects/import-sources'),
    detail: (projectId) => apiFetch(`/projects/${encodeURIComponent(projectId)}`),
    theme: (projectId, options = {}) => apiFetch(`/projects/${encodeURIComponent(projectId)}/theme`, options),
    markOpened: (projectId) => apiFetch(
      `/projects/${encodeURIComponent(projectId)}/opened`, { method: 'POST' },
    ),
    markArtifactOpened: (projectId, artifactId) => apiFetch(
      `/projects/${encodeURIComponent(projectId)}/artifacts/${encodeURIComponent(artifactId)}/opened`,
      { method: 'POST' },
    ),
    create: (payload) => apiFetch('/projects', {
      method: 'POST',
      body: JSON.stringify(payload),
    }),
    importGithub: (payload) => apiFetch('/projects/import-github', {
      method: 'POST',
      body: JSON.stringify(payload),
    }),
    importSource: (payload) => apiFetch('/projects/import', {
      method: 'POST',
      body: JSON.stringify(payload),
    }),
    // What a link opens, without spending it: { member_name } when it is a
    // new link for someone already in the project. The page shows nothing
    // until it hears, so an unanswered one gives up, as a renewal does below.
    checkInvite: (invite) => apiFetch('/projects/invites/check', {
      method: 'POST', body: JSON.stringify({ invite }), signal: AbortSignal.timeout(10_000),
    }),
    redeemInvite: (payload) => apiFetch('/projects/invites/redeem', {
      method: 'POST', body: JSON.stringify(payload),
    }),
    // A member's own pass (routes/project_member_access). The shared page
    // waits for a renewal before it opens, so an unanswered one gives up:
    // the deadline covers reading the new pass too, not only the headers.
    renewMemberAccess: (projectId) => apiFetch(
      `/projects/${encodeURIComponent(projectId)}/member-access/renew`,
      { method: 'POST', signal: AbortSignal.timeout(10_000) },
    ),
    leaveProject: (projectId) => apiFetch(
      `/projects/${encodeURIComponent(projectId)}/member-access/leave`,
      { method: 'POST', timeoutMs: 15_000 },
    ),
    collaboration: (projectId) => apiFetch(
      `/projects/${encodeURIComponent(projectId)}/collaboration`,
    ),
    // The chats members shared with the owner's project, which she reads.
    memberChats: (projectId) => apiFetch(`/projects/${encodeURIComponent(projectId)}/member-chats`),
    // A member's own assistant chats (routes/project_guest_chats).
    guestChats: (projectId) => apiFetch(`/projects/${encodeURIComponent(projectId)}/guest-chats`),
    startGuestChat: (projectId, body) => apiFetch(`/projects/${encodeURIComponent(projectId)}/guest-chats`, {
      method: 'POST',
      ...(body ? { body: JSON.stringify(body) } : {}),
    }),
    updateGuestChat: (projectId, chatId, patch) => apiFetch(
      `/projects/${encodeURIComponent(projectId)}/guest-chats/${encodeURIComponent(chatId)}`,
      { method: 'PATCH', body: JSON.stringify(patch) },
    ),
    deleteGuestChat: (projectId, chatId) => apiFetch(
      `/projects/${encodeURIComponent(projectId)}/guest-chats/${encodeURIComponent(chatId)}`,
      { method: 'DELETE' },
    ),
    trust: (projectId) => apiFetch(
      `/projects/${encodeURIComponent(projectId)}/trust`, { method: 'POST' },
    ),
    heartbeat: (projectId) => apiFetch(
      `/projects/${encodeURIComponent(projectId)}/presence`, { method: 'POST' },
    ),
    createInvite: (projectId, payload) => apiFetch(
      `/projects/${encodeURIComponent(projectId)}/invites`, {
        method: 'POST', body: JSON.stringify(payload),
      },
    ),
    // A new one-use link for someone who joined by link (routes/projects create_member_link).
    createMemberLink: (projectId, memberId) => apiFetch(
      `/projects/${encodeURIComponent(projectId)}/members/${encodeURIComponent(memberId)}/link`,
      { method: 'POST' },
    ),
    revokeInvite: (projectId, inviteId) => apiFetch(
      `/projects/${encodeURIComponent(projectId)}/invites/${encodeURIComponent(inviteId)}`,
      { method: 'DELETE' },
    ),
    // Invitations by Möbius @handle: sent to, and received from, other Möbius.
    sendHandleInvite: (payload) => apiFetch('/project-invites/send', {
      method: 'POST', body: JSON.stringify(payload),
    }),
    receivedInvites: () => apiFetch('/project-invites'),
    acceptReceivedInvite: (inviteId) => apiFetch(
      `/project-invites/${encodeURIComponent(inviteId)}/accept`, { method: 'POST' },
    ),
    openReceivedProject: (inviteId) => apiFetch(
      `/project-invites/${encodeURIComponent(inviteId)}/open`, { method: 'POST' },
    ),
    // Notes about this person's edits that a newer clashing edit replaced.
    clashes: (projectId, { signal } = {}) => apiFetch(
      `/projects/${encodeURIComponent(projectId)}/clashes`, { signal },
    ),
    answerClash: (projectId, clashId, action) => apiFetch(
      `/projects/${encodeURIComponent(projectId)}/clashes/${encodeURIComponent(clashId)}`, {
        method: 'POST', body: JSON.stringify({ action }),
      },
    ),
    declineReceivedInvite: (inviteId) => apiFetch(
      `/project-invites/${encodeURIComponent(inviteId)}/decline`, { method: 'POST' },
    ),
    removeReceivedInvite: (inviteId) => apiFetch(
      `/project-invites/${encodeURIComponent(inviteId)}`, { method: 'DELETE' },
    ),
    revokeMember: (projectId, memberId) => apiFetch(
      `/projects/${encodeURIComponent(projectId)}/members/${encodeURIComponent(memberId)}`,
      { method: 'DELETE' },
    ),
    update: (projectId, payload) => apiFetch(`/projects/${encodeURIComponent(projectId)}`, {
      method: 'PATCH',
      body: JSON.stringify(payload),
    }),
    setPinned: (projectId, pinned, options) => pinnedResourceMutation(
      null, `/projects/${encodeURIComponent(projectId)}`, pinned, options,
    ),
    remove: (projectId) => apiFetch(`/projects/${encodeURIComponent(projectId)}`, {
      method: 'DELETE',
    }),
    // `linkAccess` ('keep' or 'end'): whether people who joined by link come
    // back with it; a project that had any answers 409 link_access_choice
    // until it is given.
    recover: (projectId, payload, linkAccess = null) => apiFetch(`/projects/${encodeURIComponent(projectId)}/recover${linkAccess ? `?link_access=${linkAccess}` : ''}`, {
      method: 'POST',
      body: payload ? JSON.stringify(payload) : undefined,
    }),
    chats: (projectId) => apiFetch(`/projects/${encodeURIComponent(projectId)}/chats`),
    // Share one of the owner's project chats with its members (read-only), or stop.
    shareChat: (projectId, chatId, shared) => apiFetch(
      `/projects/${encodeURIComponent(projectId)}/chats/${encodeURIComponent(chatId)}/sharing`,
      { method: 'PUT', body: JSON.stringify({ shared }) },
    ),
    agents: (projectId) => apiFetch(`/projects/${encodeURIComponent(projectId)}/agents`),
    // Every agent on the project and the notes between them; another
    // person's unshared chat appears only as theirs.
    agentNetwork: (projectId) => apiFetch(`/projects/${encodeURIComponent(projectId)}/agent-network`),
    agentMessages: (projectId, chatId) => apiFetch(
      `/projects/${encodeURIComponent(projectId)}/agent-messages?chat_id=${encodeURIComponent(chatId)}`,
    ),
    sendAgentMessage: (projectId, payload) => apiFetch(
      `/projects/${encodeURIComponent(projectId)}/agent-messages`, {
        method: 'POST', body: JSON.stringify(payload),
      },
    ),
    createChat: (projectId, payload) => apiFetch(`/projects/${encodeURIComponent(projectId)}/chats`, {
      method: 'POST',
      body: JSON.stringify(payload),
    }),
    // The project's knowledge (project_knowledge): instructions, memory and skills.
    knowledge: (projectId, { signal } = {}) => apiFetch(
      `/projects/${encodeURIComponent(projectId)}/knowledge`, { signal },
    ),
    // The project's shared memory as linked notes (project_notes).
    notes: (projectId, { signal } = {}) => apiFetch(
      `/projects/${encodeURIComponent(projectId)}/knowledge/notes`, { signal },
    ),
    // The owner has the facts agents saved filed into notes now, not tonight.
    fileFacts: projectId => apiFetch(
      `/projects/${encodeURIComponent(projectId)}/knowledge/notes/file-facts`, { method: 'POST' },
    ),
    // Take a saved fact back before it becomes a note.
    removeFact: (projectId, factId) => apiFetch(
      `/projects/${encodeURIComponent(projectId)}/knowledge/notes/waiting/${factId}`, { method: 'DELETE' },
    ),
    // The owner turns on an imported repository's instructions and skills.
    reviewKnowledge: projectId => apiFetch(
      `/projects/${encodeURIComponent(projectId)}/knowledge/review`, { method: 'POST' },
    ),
    // Files one of the owner's existing chats under the project (moving it from another).
    linkChat: (projectId, chatId) => apiFetch(
      `/projects/${encodeURIComponent(projectId)}/chats/${encodeURIComponent(chatId)}/link`,
      { method: 'PUT' },
    ),
    // Takes the chat out of the project, back to the owner's ordinary chats; the chat is kept.
    unlinkChat: (projectId, chatId) => apiFetch(
      `/projects/${encodeURIComponent(projectId)}/chats/${encodeURIComponent(chatId)}/link`,
      { method: 'DELETE' },
    ),
    files: (projectId, path = '', { signal, recursive = false } = {}) => apiFetch(
      `/projects/${encodeURIComponent(projectId)}/files?path=${encodeURIComponent(path)}${recursive ? '&recursive=true' : ''}`,
      { signal },
    ),
    gitStatus: (projectId, { signal } = {}) => apiFetch(
      `/projects/${encodeURIComponent(projectId)}/git/status`,
      { signal },
    ),
    gitDiff: (projectId, path, { signal } = {}) => apiFetch(
      `/projects/${encodeURIComponent(projectId)}/git/diff?path=${encodeURIComponent(path)}`,
      { signal },
    ),
    // The versions Möbius saves of a project by itself, newest first.
    history: (projectId, before = null, { signal } = {}) => apiFetch(
      `/projects/${encodeURIComponent(projectId)}/history${before ? `?before=${encodeURIComponent(before)}` : ''}`,
      { signal },
    ),
    version: (projectId, versionId, { signal } = {}) => apiFetch(
      `/projects/${encodeURIComponent(projectId)}/history/${encodeURIComponent(versionId)}`,
      { signal },
    ),
    versionDiff: (projectId, versionId, path, { signal } = {}) => apiFetch(
      `/projects/${encodeURIComponent(projectId)}/history/${encodeURIComponent(versionId)}/diff?path=${encodeURIComponent(path)}`,
      { signal },
    ),
    undoVersion: (projectId, versionId) => apiFetch(
      `/projects/${encodeURIComponent(projectId)}/history/${encodeURIComponent(versionId)}/undo`, { method: 'POST' },
    ),
    commitGit: (projectId, payload) => apiFetch(
      `/projects/${encodeURIComponent(projectId)}/git/commit`, {
        method: 'POST', body: JSON.stringify(payload),
      },
    ),
    // Take the listed changed files back to the last commit.
    discardChanges: (projectId, paths) => apiFetch(
      `/projects/${encodeURIComponent(projectId)}/git/discard`, {
        method: 'POST', body: JSON.stringify({ paths }),
      },
    ),
    remoteStatus: (projectId, { signal } = {}) => apiFetch(
      `/projects/${encodeURIComponent(projectId)}/git/remote`, { signal },
    ),
    connectRemote: (projectId, repository) => apiFetch(
      `/projects/${encodeURIComponent(projectId)}/git/remote`, {
        method: 'POST', body: JSON.stringify({ repository }),
      },
    ),
    fetchRemote: (projectId) => apiFetch(
      `/projects/${encodeURIComponent(projectId)}/git/fetch`, { method: 'POST' },
    ),
    pullRemote: (projectId, expectedHead) => apiFetch(
      `/projects/${encodeURIComponent(projectId)}/git/pull`, {
        method: 'POST', body: JSON.stringify({ expected_head: expectedHead || null }),
      },
    ),
    pushRemote: (projectId, expectedHead, expectedPushBranch, expectedRepository) => apiFetch(
      `/projects/${encodeURIComponent(projectId)}/git/push`, {
        method: 'POST',
        body: JSON.stringify({
          expected_head: expectedHead || null,
          expected_push_branch: expectedPushBranch || null,
          expected_repository: expectedRepository || null,
          confirmed: true,
        }),
      },
    ),
    // One page of names and lines matching `query` across the project's files;
    // the page's `next` cursor asks for the rest.
    search: (projectId, query, cursor, { signal } = {}) => apiFetch(
      `/projects/${encodeURIComponent(projectId)}/search?q=${encodeURIComponent(query)}${cursor ? `&cursor=${encodeURIComponent(cursor)}` : ''}`,
      { signal },
    ),
    readFile: (projectId, path, { download = false, signal } = {}) => apiFetch(
      `/projects/${encodeURIComponent(projectId)}/file?path=${encodeURIComponent(path)}${download ? '&download=true' : ''}`,
      { signal },
    ),
    changes: (projectId, after, { signal } = {}) => apiFetch(
      `/projects/${encodeURIComponent(projectId)}/changes${after == null ? '' : `?after=${encodeURIComponent(after)}`}`,
      { signal },
    ),
    workClaims: (projectId, { signal } = {}) => apiFetch(
      `/projects/${encodeURIComponent(projectId)}/work-claims`, { signal },
    ),
    claimWork: (projectId, payload) => apiFetch(
      `/projects/${encodeURIComponent(projectId)}/work-claim`, {
        method: 'PUT', body: JSON.stringify(payload),
      },
    ),
    releaseWork: (projectId, chatId = null) => apiFetch(
      `/projects/${encodeURIComponent(projectId)}/work-claim${chatId ? `?chat_id=${encodeURIComponent(chatId)}` : ''}`,
      { method: 'DELETE' },
    ),
    writeBytes: (projectId, path, bytes, expectedRevision = undefined) => apiFetch(
      `/projects/${encodeURIComponent(projectId)}/file-bytes?path=${encodeURIComponent(path)}`,
      {
        method: 'PUT',
        headers: {
          'Content-Type': 'application/octet-stream',
          ...(expectedRevision === null
            ? { 'If-None-Match': '*' }
            : typeof expectedRevision === 'string'
              ? { 'If-Match': expectedRevision }
              : {}),
        },
        body: bytes,
      },
    ),
    createFolder: (projectId, path) => apiFetch(
      `/projects/${encodeURIComponent(projectId)}/folder`,
      { method: 'POST', body: JSON.stringify({ path }) },
    ),
    deleteFile: (projectId, path) => apiFetch(
      `/projects/${encodeURIComponent(projectId)}/file?path=${encodeURIComponent(path)}`,
      { method: 'DELETE' },
    ),
    // Rename or move a file/dir within the project tree. The backend confines
    // both paths, rejects symlink escape / dst-exists / into-descendant, and
    // maps an os.replace failure to a 4xx rather than a 500 (see the build spec).
    // create_parents: false refuses a missing destination folder
    // (409 parent_folder_missing, naming the item as `source`) instead of
    // creating it; a confirmed retry sends that back as expect_source, so only
    // the same item moves (409 source_changed otherwise).
    move: (projectId, { from_path, to_path, create_parents, expect_source }) => apiFetch(
      `/projects/${encodeURIComponent(projectId)}/move`,
      { method: 'POST', body: JSON.stringify({ from_path, to_path, create_parents, expect_source }) },
    ),
    // ── Artifacts (buildable outputs: website / latex) ───────────────────────
    artifacts: (projectId, { signal } = {}) => apiFetch(
      `/projects/${encodeURIComponent(projectId)}/artifacts`,
      { signal },
    ),
    createArtifact: (projectId, payload) => apiFetch(
      `/projects/${encodeURIComponent(projectId)}/artifacts`,
      { method: 'POST', body: JSON.stringify(payload) },
    ),
    deleteArtifact: (projectId, artifactId) => apiFetch(
      `/projects/${encodeURIComponent(projectId)}/artifacts/${encodeURIComponent(artifactId)}`,
      { method: 'DELETE' },
    ),
    buildArtifact: (projectId, artifactId) => apiFetch(
      `/projects/${encodeURIComponent(projectId)}/artifacts/${encodeURIComponent(artifactId)}/build`,
      { method: 'POST' },
    ),
    artifactLog: (projectId, artifactId) => apiFetch(
      `/projects/${encodeURIComponent(projectId)}/artifacts/${encodeURIComponent(artifactId)}/log`,
    ),
    // Bytes of one confined output file (pdfjs fetches the latex pdf through
    // this via apiFetch so the owner Bearer authenticates the read).
    // Artifact output bytes always go through apiFetch with the Bearer header
    // (pdfjs for latex, and the shell fetching + inlining a website into a
    // sandboxed srcDoc). The owner token is NEVER placed in a URL a sandboxed
    // artifact could read from window.location.
    // `no-cache` revalidates every read: a rebuild rewrites the same output
    // path (the server also sends `private, no-cache`).
    artifactOutput: (projectId, artifactId, path, { signal } = {}) => apiFetch(
      `/projects/${encodeURIComponent(projectId)}/artifacts/${encodeURIComponent(artifactId)}/output/${path.split('/').map(encodeURIComponent).join('/')}`,
      { signal, cache: 'no-cache' },
    ),
  },
  sharedApps: {
    list: () => apiFetch('/shared-apps'),
    create: payload => apiFetch('/shared-apps', { method: 'POST', body: JSON.stringify(payload) }),
    detail: instanceId => apiFetch(`/shared-apps/${encodeURIComponent(instanceId)}`),
    publishRelease: instanceId => apiFetch(
      `/shared-apps/${encodeURIComponent(instanceId)}/release`, { method: 'PUT' },
    ),
    remove: instanceId => apiFetch(`/shared-apps/${encodeURIComponent(instanceId)}`, { method: 'DELETE' }),
    recover: instanceId => apiFetch(
      `/shared-apps/${encodeURIComponent(instanceId)}/recover`, { method: 'POST' },
    ),
    redeemInvite: payload => apiFetch('/shared-apps/invites/redeem', {
      method: 'POST', body: JSON.stringify(payload),
    }),
    collaboration: instanceId => apiFetch(`/shared-apps/${encodeURIComponent(instanceId)}/collaboration`),
    createInvite: (instanceId, payload) => apiFetch(
      `/shared-apps/${encodeURIComponent(instanceId)}/invites`,
      { method: 'POST', body: JSON.stringify(payload) },
    ),
    revokeInvite: (instanceId, inviteId) => apiFetch(
      `/shared-apps/${encodeURIComponent(instanceId)}/invites/${encodeURIComponent(inviteId)}`,
      { method: 'DELETE' },
    ),
    updateMember: (instanceId, memberId, payload) => apiFetch(
      `/shared-apps/${encodeURIComponent(instanceId)}/members/${encodeURIComponent(memberId)}`,
      { method: 'PATCH', body: JSON.stringify(payload) },
    ),
    removeMember: (instanceId, memberId) => apiFetch(
      `/shared-apps/${encodeURIComponent(instanceId)}/members/${encodeURIComponent(memberId)}`,
      { method: 'DELETE' },
    ),
    state: instanceId => apiFetch(`/shared-apps/${encodeURIComponent(instanceId)}/state`),
    changes: (instanceId, after) => apiFetch(
      `/shared-apps/${encodeURIComponent(instanceId)}/changes?after=${encodeURIComponent(after)}`,
    ),
    writeState: (instanceId, path, payload) => apiFetch(
      `/shared-apps/${encodeURIComponent(instanceId)}/state/${encodeURIComponent(path)}`,
      { method: 'PUT', body: JSON.stringify(payload) },
    ),
    output: (instanceId, path, options) => apiFetch(
      `/shared-apps/${encodeURIComponent(instanceId)}/output/${String(path || '').split('/').map(encodeURIComponent).join('/')}`,
      options,
    ),
  },
  services: {
    surface: async (slug) => jsonOrThrow(
      await apiFetch(`/local-services/${encodeURIComponent(slug)}/surface`),
      'Service surface request failed',
    ),
  },
  // The instance-wide GitHub account. Settings owns connect/disconnect;
  // apps only read status through their own github_connect grant.
  github: {
    status: (options = {}) => apiFetch('/github/status', options),
    connectStart: (privateRepos, options = {}) => apiFetch('/github/connect/start', {
      ...options, method: 'POST', body: JSON.stringify({ private_repos: !!privateRepos }),
    }),
    connectPoll: (attemptId, options = {}) => apiFetch('/github/connect/poll', {
      ...options, method: 'POST', body: JSON.stringify({ attempt_id: attemptId }),
    }),
    connectCancel: (attemptId, options = {}) => apiFetch('/github/connect/cancel', {
      ...options, method: 'POST', body: JSON.stringify({ attempt_id: attemptId }),
    }),
    disconnect: (options = {}) => apiFetch('/github/connect', { ...options, method: 'DELETE' }),
  },
  // The sign-in behind a connection's permission card (Allow opens it).
  connectorConfirmations: {
    signIn: (id, options = {}) => apiFetch(`/connector-confirmations/sign-in/${encodeURIComponent(id)}`, {
      ...options, method: 'POST',
    }),
    // The sign-in window closed: the waiting call stops waiting for it.
    signInClosed: (id, options = {}) => apiFetch(`/connector-confirmations/sign-in/${encodeURIComponent(id)}/closed`, {
      ...options, method: 'POST',
    }),
  },
  // Settings › Google: Gmail, Calendar and Drive through the owner's personal-mode client.
  googleConnection: {
    status: (options = {}) => apiFetch('/google-connection', options),
    connect: (choice, options = {}) => apiFetch('/google-connection', {
      ...options, method: 'POST', body: JSON.stringify(choice),
    }),
    disconnect: (options = {}) => apiFetch('/google-connection', { ...options, method: 'DELETE' }),
    emailStyle: (options = {}) => apiFetch('/google-connection/email-style', options),
  },
  settings: {
    get: () => apiFetch('/settings'),
    providerUsage: (provider) => apiFetch(
      `/settings/provider-usage/${encodeURIComponent(provider)}`,
    ),
    setClaudeExtraUsage: (enabled, expectedEnabled) => apiFetch(
      '/settings/provider-usage/claude/extra-usage',
      {
        method: 'POST',
        body: JSON.stringify({
          enabled: !!enabled,
          expected_enabled: !!expectedEnabled,
          confirm: true,
        }),
      },
    ),
    redeemCodexReset: (creditId = null) => apiFetch(
      '/settings/provider-usage/codex/redeem-reset',
      {
        method: 'POST',
        // The server refuses to spend a reset without this explicit flag; it is
        // sent only from the UI's Confirm step, never on a bare/accidental call.
        body: JSON.stringify({ credit_id: creditId, confirm: true }),
      },
    ),
    redeemClaudeReset: (creditId, expectedResetsLeft) => apiFetch(
      '/settings/provider-usage/claude/redeem-reset',
      {
        method: 'POST',
        // Claude chooses the next usable grant. Echoing that exact id lets the
        // backend reject a stale confirmation instead of spending a new offer.
        body: JSON.stringify({
          credit_id: creditId,
          expected_resets_left: expectedResetsLeft,
          confirm: true,
        }),
      },
    ),
    save: (payload) => apiFetch('/settings', {
      method: 'POST',
      body: JSON.stringify(payload),
    }),
  },
  models: {
    list: () => apiFetch('/models'),
  },
  owner: {
    modelPrefs: {
      get: () => apiFetch('/owner/model-prefs'),
      // `hidden` maps only the changed model ids to true (hide) or false
      // (show); the server applies them to the owner's list and answers with
      // the whole list. Callers save through modelQueries.prefs.saveChanges,
      // which orders saves and owns the cache.
      update: (hidden, { timeoutMs } = {}) => apiFetch('/owner/model-prefs', {
        method: 'PATCH',
        body: JSON.stringify({ hidden }),
        timeoutMs,
      }),
    },
    walkthrough: {
      get: () => apiFetch('/owner/walkthrough'),
      // Idempotent — completion is a single bit. No body needed.
      complete: () => apiFetch('/owner/walkthrough/complete', {
        method: 'POST',
      }),
    },
    // Idempotent: the server writes only when the zone changed.
    timezone: {
      save: (timezone) => apiFetch('/owner/timezone', {
        method: 'PUT',
        body: JSON.stringify({ timezone }),
      }),
    },
  },
  theme: {
    get: () => apiFetch('/theme'),
    // Moves /data/shared/theme.css aside on the server so
    // DEFAULT_THEME paints again. The previous theme is preserved
    // as theme.css.reset-bak-<unix-ts> for rollback. Used by the
    // `?reset-theme=1` URL-parameter recovery flow in useTheme.
    reset: () => apiFetch('/theme/reset', { method: 'POST' }),
    // The light/dark switch: the server rewrites theme.css for `mode` and
    // returns the theme it now serves, shaped like `get`.
    setMode: (mode) => apiFetch('/theme/mode', {
      method: 'POST',
      body: JSON.stringify({ mode }),
    }),
    // Settings → Customization (backend theme_custom.py): accent and corners
    // over any theme. `previewCustomization` saves nothing.
    customization: () => apiFetch('/theme/customization'),
    previewCustomization: (values) => apiFetch('/theme/customization/preview', {
      method: 'POST',
      body: JSON.stringify(values),
    }),
    saveCustomization: (values) => apiFetch('/theme/customization', {
      method: 'PUT',
      body: JSON.stringify(values),
    }),
    resetCustomization: () => apiFetch('/theme/customization', { method: 'DELETE' }),
  },
  notify: {
    send: (payload) => apiFetch('/notify', {
      method: 'POST',
      body: JSON.stringify(payload),
    }),
  },
  screenControl: {
    start: async (payload) => jsonOrThrow(
      await apiFetch('/screen-control/sessions', {
        method: 'POST',
        body: JSON.stringify(payload),
      }),
      'Could not start screen control',
    ),
    respond: (sessionId, payload) => apiFetch(
      `/screen-control/sessions/${encodeURIComponent(sessionId)}/responses`,
      {
        method: 'POST',
        body: JSON.stringify(payload),
      },
    ),
    stop: (sessionId) => apiFetch(
      `/screen-control/sessions/${encodeURIComponent(sessionId)}`,
      { method: 'DELETE' },
    ),
  },
  // The shell's owner confirmation of one sensitive app action: the server
  // describes it in words (preview), then records the owner's tap (mint).
  // Errors carry the platform's sentence as `message` and its `code`.
  ownerGrants: {
    preview: async (payload, options = {}) => jsonOrThrow(
      await apiFetch('/owner-grants/preview', {
        ...options, method: 'POST', body: JSON.stringify(payload),
      }),
      'Could not check this request',
    ),
    mint: async (payload, options = {}) => jsonOrThrow(
      await apiFetch('/owner-grants', {
        ...options, method: 'POST', body: JSON.stringify(payload),
      }),
      'Could not confirm this request',
    ),
  },
  sharedFolders: {
    list: () => apiFetch('/shared-folders'),
    report: (subscriptionId, body) => apiFetch(
      `/shared-folders/devices/${encodeURIComponent(subscriptionId)}`,
      { method: 'PUT', body: JSON.stringify(body) },
    ),
    respond: (body) => apiFetch('/shared-folders/responses', {
      method: 'POST',
      body: JSON.stringify(body),
    }),
    // Stop on every device at once; no ids means every shared folder.
    pause: (folderIds = null) => apiFetch('/shared-folders/pause', {
      method: 'POST',
      body: JSON.stringify(folderIds ? { folderIds } : {}),
    }),
  },
  events: {
    // `keepalive` lets the report sent as the page hides outlive the page
    // being frozen or unloaded; a lost "hidden" report would withhold pushes.
    reportVisibleApps: (subscriptionId, sequence, appIds) => apiFetch(
      `/events/system/${encodeURIComponent(subscriptionId)}/visible-apps`,
      {
        method: 'POST',
        keepalive: true,
        body: JSON.stringify({ sequence, app_ids: appIds }),
      },
    ),
  },
  notifications: {
    // Carry the last row's sort key so paging survives its deletion elsewhere.
    list: ({ before, beforeAt, limit } = {}) => {
      const params = new URLSearchParams()
      if (before) params.set('before', String(before))
      if (beforeAt) params.set('before_at', String(beforeAt))
      if (limit) params.set('limit', String(limit))
      const qs = params.toString()
      return apiFetch(`/notifications${qs ? `?${qs}` : ''}`)
    },
    unreadCount: () => apiFetch('/notifications/unread-count'),
    newCount: () => apiFetch('/notifications/new-count'),
    // Opening acknowledges arrivals, but reading an item stays explicit.
    seenAll: async () => jsonOrThrow(
      await apiFetch('/notifications/seen-all', { method: 'POST' }),
      'Could not acknowledge notifications:',
    ),
    readAll: async () => jsonOrThrow(
      await apiFetch('/notifications/read-all', { method: 'POST' }),
      'Could not mark notifications read:',
    ),
    read: async (notificationId) => jsonOrThrow(
      await apiFetch(
        `/notifications/${encodeURIComponent(notificationId)}/read`,
        { method: 'POST' },
      ),
      'Could not mark notification read:',
    ),
    // Owner action from the preview: clear ordinary history, retaining active Undo receipts.
    clearAll: async () => jsonOrThrow(
      await apiFetch('/notifications', { method: 'DELETE' }),
      'Could not clear notifications:',
    ),
    // Per-item dismissal is limited by the server to ordinary notifications.
    dismiss: async (notificationId) => jsonOrThrow(
      await apiFetch(
        `/notifications/${encodeURIComponent(notificationId)}`,
        { method: 'DELETE' },
      ),
      'Could not dismiss notification:',
    ),
  },
  // What uses memory, by chat (owner only); Stop ends one chat's work and
  // keeps the chat.
  memory: {
    consumers: async () => jsonOrThrow(
      await apiFetch('/memory/consumers'),
      'Could not read memory use:',
    ),
    stop: async (chatId) => jsonOrThrow(
      await apiFetch(
        `/memory/consumers/${encodeURIComponent(chatId)}/stop`,
        { method: 'POST' },
      ),
      'Could not stop that work:',
    ),
  },
  admin: {
    restart: () => apiFetch('/admin/restart', { method: 'POST' }),
    rebuildStatus: () => apiFetch('/admin/rebuild'),
    // Drop an unclaimed host request so a stalled self-hosted update can retry.
    withdrawRebuildRequest: () => apiFetch('/admin/rebuild/request', { method: 'DELETE' }),
  },
  platform: {
    status: () => apiFetch('/platform/status'),
    check: () => apiFetch('/platform/check', { method: 'POST' }),
    // Read-only preview of the incoming update, shown for review before Apply.
    updatePreview: ({ intent = 'update' } = {}) => apiFetch(`/platform/update-preview?intent=${encodeURIComponent(intent)}`),
    updateFileDiff: ({ base, target, path }) => apiFetch(`/platform/update-preview/file-diff?${new URLSearchParams({ base, target, path })}`),
    updateProgress: () => apiFetch('/platform/update-progress'),
    apply: (plan) => apiFetch('/platform/apply', {
      method: 'POST',
      body: JSON.stringify(plan),
    }),
    rebuild: (plan) => apiFetch('/platform/rebuild', {
      method: 'POST',
      body: JSON.stringify(plan),
    }),
    cancelUnfinishedUpdate: () => apiFetch('/platform/unfinished-update', { method: 'DELETE' }),
    keepSettlingUpdate: () => apiFetch('/platform/unfinished-update/keep', { method: 'POST' }),
    parkForAgent: (plan) => apiFetch('/platform/park-for-agent', {
      method: 'POST',
      body: JSON.stringify(plan),
    }),
    conflictResolverChat: (body) => apiFetch('/platform/conflict-resolver-chat', {
      method: 'POST',
      ...(body ? { body: JSON.stringify(body) } : {}),
    }),
    restart: () => apiFetch('/platform/restart', { method: 'POST' }),
    // The owner's automatic update schedule, its next and last run.
    autoUpdate: () => apiFetch('/platform/auto-update'),
    saveAutoUpdate: (schedule) => apiFetch('/platform/auto-update', {
      method: 'PUT',
      body: JSON.stringify(schedule),
    }),
    // The release channel and the running version.
    version: () => apiFetch('/platform/version'),
    chooseChannel: (channel) => apiFetch('/platform/channel', {
      method: 'PUT',
      body: JSON.stringify({ channel }),
    }),
    // Whether the agent may change Möbius itself; only the owner saves it.
    editMode: () => apiFetch('/platform/edit-mode'),
    saveEditMode: (allowed) => apiFetch('/platform/edit-mode', {
      method: 'PUT',
      body: JSON.stringify({ agent_may_change_mobius: allowed }),
    }),
    launcherSide: () => apiFetch('/platform/launcher-side'),
    chooseLauncherSide: (side) => apiFetch('/platform/launcher-side', {
      method: 'POST',
      body: JSON.stringify({ side }),
    }),
  },
  push: {
    vapidKey: () => apiFetch('/push/vapid-key'),
    subscribe: (payload) => apiFetch('/push/subscribe', {
      method: 'POST',
      body: JSON.stringify(payload),
    }),
    unsubscribe: (payload) => apiFetch('/push/subscribe', {
      method: 'DELETE',
      body: JSON.stringify(payload),
    }),
    // Native push for the Möbius mobile app (lib/nativePush.js).
    devices: {
      register: (payload) => apiFetch('/push/devices', {
        method: 'PUT',
        body: JSON.stringify(payload),
      }),
      forget: (payload) => apiFetch('/push/devices', {
        method: 'DELETE',
        body: JSON.stringify(payload),
        // Sign-out reloads the page right after; let the request finish.
        keepalive: true,
      }),
    },
  },
}
