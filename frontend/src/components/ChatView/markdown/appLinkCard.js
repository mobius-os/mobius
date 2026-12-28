/* Derive a card from a standalone link to one item of any app:
   /shell/?app=<slug>&intent=<kind>:<item>. */

const ITEM_RE = /^([a-z][a-z0-9-]*):([^\s]{1,256})$/
// Item kinds whose picture Möbius can read (AppLinkPreview.jsx).
const PICTURED = ['artifact', 'map']

function inlineText(tokens) {
  return (tokens || []).map((token) => {
    if (typeof token?.text === 'string') return token.text
    return inlineText(token?.tokens)
  }).join('')
}

function previewTitle(value) {
  const text = String(value || '').trim().replace(/\s*→\s*$/, '')
  const quoted = /^Open\s+["“](.+)["”]$/i.exec(text)
  if (quoted) return quoted[1].trim()
  return text.replace(/^Open\s+/i, '').trim() || 'Open app item'
}

export function appLinkCardFromParagraph(token, base = 'https://mobius.local') {
  if (token?.type !== 'paragraph') return null
  const meaningful = (token.tokens || []).filter((child) => (
    child?.type !== 'text' || String(child.text || '').trim()
  ))
  if (meaningful.length !== 1 || meaningful[0]?.type !== 'link') return null

  let url
  let root
  try {
    root = new URL(base)
    url = new URL(meaningful[0].href, root)
  } catch {
    return null
  }
  if (url.origin !== root.origin || !/^\/shell\/?$/.test(url.pathname)) return null

  const app = String(url.searchParams.get('app') || '')
  const item = ITEM_RE.exec(url.searchParams.get('intent') || '')
  if (!/^[a-z0-9][a-z0-9-]*$/.test(app) || !item) return null
  const [, kind, itemId] = item
  return {
    href: `${url.pathname}${url.search}`,
    app,
    itemId,
    picture: PICTURED.includes(kind) && /^[A-Za-z0-9_-]{1,64}$/.test(itemId) ? kind : null,
    title: previewTitle(inlineText(meaningful[0].tokens)),
    iconSrc: `/apps/${encodeURIComponent(app)}/icon-192.png`,
  }
}
