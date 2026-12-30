// Chat markdown media uses one authenticated original URL for disclosure and
// an optional display-sized derivative for the inline transcript. Keep that
// distinction at the URL boundary so galleries, lightboxes, and downloads all
// continue to receive the original without rebuilding query strings.

import { workspaceFilePath } from '../../../lib/workspaceFile.js'

const CHAT_MEDIA_PATH_RE = /^(?:.*)?\/api\/chats\/([^/]+)\/(uploads|media|generated-files)\//

export function getMediaChatId(src) {
  const match = String(src || '').match(CHAT_MEDIA_PATH_RE)
  return match ? match[1] : null
}

// A public chat's picture (routes/chat_public.py). Its address alone opens it,
// so it needs no token and is never given one.
export function isPublicChatMedia(path) {
  return /\/api\/public-chats\/[^/]+\/media\/[^/]+$/.test(path)
}

// A plain link to this instance's chat media needs the signed-in viewer: a new
// tab has no credential. Never treat a lookalike path on another origin, a URL
// that carries its own query or fragment, or another API resource as one.
export function privateChatImageLink(href, origin, base = '') {
  try {
    const url = new URL(href, origin)
    if (url.origin !== origin || url.search || url.hash) return null
    const prefix = `${base}/api/chats/`
    if (!url.pathname.startsWith(prefix)) return null
    const match = url.pathname.slice(prefix.length)
      .match(/^([A-Za-z0-9-]+)\/media\/([A-Za-z0-9][A-Za-z0-9._-]*\.(?:png|jpe?g|gif|webp|avif|bmp))$/i)
    if (!match || match[2].includes('..')) return null
    return { chatId: match[1], path: url.pathname }
  } catch {
    return null
  }
}

export function previewSrcForChatMedia(src) {
  const value = String(src || '')
  const match = value.match(CHAT_MEDIA_PATH_RE)
  if (!match) return src

  try {
    const absolute = /^[a-z][a-z0-9+.-]*:/i.test(value)
    const url = new URL(value, 'https://mobius.local')
    url.searchParams.set('preview', 'true')
    return absolute
      ? url.href
      : `${url.pathname}${url.search}${url.hash}`
  } catch {
    return src
  }
}

// Markdown percent-encodes what it reads, so a path arrives as an address.
function dataFilePath(src) {
  try {
    return workspaceFilePath(decodeURIComponent(src))
  } catch {
    return null
  }
}

/** The picture reference (toolImageResult.js) an embedded image's checked
 * address names: this instance's chat media by file, a picture the agent named
 * by its path under /data, anything else by URL. */
export function pictureReferenceForSrc(src) {
  if (!src) return null
  const path = dataFilePath(src)
  if (path) return { kind: 'file', src: path }
  const { pathname } = new URL(src, 'https://mobius.local')
  const match = pathname.match(CHAT_MEDIA_PATH_RE)
  if (!match) return { kind: 'url', src }
  try {
    return {
      kind: match[2] === 'generated-files' ? 'generated' : 'chat',
      chatId: match[1],
      collection: match[2],
      filename: decodeURIComponent(pathname.slice(match[0].length)),
    }
  } catch {
    return { kind: 'url', src }
  }
}
