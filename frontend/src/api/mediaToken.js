/**
 * Short-lived media tokens for serving uploads and chat media.
 *
 * The serve routes (/api/chats/{id}/{uploads,media}/{file}; `media` is where
 * agent screenshots and agent-created images land)
 * accept the auth token from a ?token= query param because <img> tags can't set
 * Authorization headers. Passing the full 30-day owner JWT as a query param leaks it
 * into server access logs, browser history, and Referer headers.
 *
 * Instead, this helper fetches a 15-minute media-scoped token from
 * POST /api/chats/{id}/media-token and caches it for ~10 minutes per chat.
 * An <img> request cannot run application retry logic, so a 401 is not
 * automatically retried; embedded-session changes invalidate the cache entry
 * before the next URL is built. The serve routes only accept media-scoped
 * tokens on ?token= — owner JWTs are explicitly rejected.
 */

import { apiFetch, apiUrl, getAuthSessionCacheKey, chatPath } from './client.js'
import { saveFileAs } from '../lib/saveFile.js'
import { closeAuthWindow, navigateAuthWindow } from '../utils/authWindow.js'

// Per-chat token cache: { token: string, expiresAt: number }
// Cache for 10 minutes (server TTL is 15 min, giving 5 min buffer for clock skew
// and the window between fetch and use).
const _CACHE_MS = 10 * 60 * 1000
const _cache = new Map()
// Per-chat token request in flight: { authKey, promise }, so callers that ask
// at once (a link press and its click) share one request.
const _pending = new Map()

function pruneExpiredMediaTokens(now) {
  for (const [chatId, entry] of _cache) {
    if (entry.expiresAt <= now) _cache.delete(chatId)
  }
}

/**
 * Returns a ?token=<media-token> query suffix for media URLs on the given chat.
 *
 * Fetches a media token if none is cached or the cached one is about to expire.
 * Returns an empty string if token fetch fails (the request will 401, but the
 * image just won't render rather than crashing the page).
 *
 * @param {string} chatId
 * @returns {Promise<string>} e.g. "?token=eyJ..." or ""
 */
export async function mediaTokenParam(chatId) {
  const authKey = getAuthSessionCacheKey()
  const now = Date.now()
  pruneExpiredMediaTokens(now)
  const cached = _cache.get(chatId)
  if (cached && cached.authKey === authKey) {
    return `?token=${cached.token}`
  }
  // Never retain media authority from a previous embedded auth session.
  if (cached) _cache.delete(chatId)
  const pending = _pending.get(chatId)
  if (pending && pending.authKey === authKey) return pending.promise
  const promise = mintMediaToken(chatId, authKey).finally(() => {
    if (_pending.get(chatId)?.promise === promise) _pending.delete(chatId)
  })
  _pending.set(chatId, { authKey, promise })
  return promise
}

async function mintMediaToken(chatId, authKey) {
  try {
    const res = await apiFetch(`${chatPath(chatId)}/media-token`, { method: 'POST' })
    if (!res.ok) return ''
    const data = await res.json()
    if (!data.token) return ''
    const mintedAt = Date.now()
    _cache.set(chatId, {
      token: data.token,
      authKey,
      expiresAt: mintedAt + _CACHE_MS,
    })
    return `?token=${data.token}`
  } catch {
    return ''
  }
}

/**
 * Builds a full media URL for a chat resource (upload or media file).
 * Appends the cached/fetched media token as a query param.
 *
 * @param {string} path  e.g. "/api/chats/{id}/uploads/{file}"
 * @param {string} chatId
 * @returns {Promise<string>}
 */
export async function buildMediaUrl(path, chatId) {
  const param = await mediaTokenParam(chatId)
  return `${apiUrl(path)}${param}`
}

/**
 * The cached ?token= suffix for a chat while it is still fresh, read without
 * waiting; '' when a new token has to be fetched first.
 *
 * @param {string} chatId
 * @returns {string}
 */
function cachedMediaTokenParam(chatId) {
  const cached = _cache.get(chatId)
  if (!cached || cached.expiresAt <= Date.now()) return ''
  if (cached.authKey !== getAuthSessionCacheKey()) return ''
  return `?token=${cached.token}`
}

/**
 * Follows a plain left click on a chat file link with a token that is valid
 * now. The token in a rendered href expires 15 minutes after the message
 * appeared, so a link clicked later would open "Invalid token".
 *
 * With a fresh cached token the link's own href is refreshed and the browser
 * follows it as usual, which behaves the same everywhere, including installed
 * iPhone apps where script-opened tabs are not available. Otherwise the click
 * is held while a token is fetched: a tab is reserved inside the click, as
 * popup blockers require, and pointed at the file, or the download starts.
 *
 * Resolves to 'followed' (the browser follows the link), 'opened' (the file
 * opened or downloaded), 'cancelled' (the owner closed the reserved tab),
 * 'failed' (no token could be fetched or the tab could not be navigated;
 * nothing was left open) or 'refreshed' (no tab could be reserved; the link
 * now carries a fresh token, so following it again opens the file).
 *
 * @param {MouseEvent} event  a plain left click on the link
 * @param {string} chatId
 * @param {(param: string) => string} hrefFor  the file's URL for a token suffix
 * @param {{ download?: string }} [options]  save under this name instead of opening
 * @returns {Promise<'followed' | 'opened' | 'cancelled' | 'failed' | 'refreshed'>}
 */
export async function followFreshMediaLink(event, chatId, hrefFor, { download } = {}) {
  const link = event.currentTarget
  const cached = cachedMediaTokenParam(chatId)
  if (cached) {
    link.href = hrefFor(cached)
    return 'followed'
  }
  event.preventDefault()
  let tab = null
  if (!download) {
    try {
      tab = window.open('', '_blank')
    } catch {
      tab = null
    }
  }
  const param = await mediaTokenParam(chatId)
  if (!param) {
    closeAuthWindow(tab)
    return 'failed'
  }
  const href = hrefFor(param)
  link.href = href
  if (download) {
    saveFileAs(href, download)
    return 'opened'
  }
  if (tab) {
    if (tab.closed) return 'cancelled'
    // The shared helper severs the opener; a tab it cannot navigate is closed
    // rather than left blank.
    if (navigateAuthWindow(tab, href)) return 'opened'
    closeAuthWindow(tab)
    return 'failed'
  }
  return 'refreshed'
}

/**
 * Clears all cached media tokens. Called on logout so tokens don't persist
 * to the next user on a shared device.
 */
export function clearMediaTokenCache() {
  _cache.clear()
  _pending.clear()
}
