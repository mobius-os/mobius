/* A live block: a small page the agent writes straight into its answer
   (skill/core.md "Live blocks"), for what is clearer to see or try than to
   read. It runs in a frame with no origin, storage or sign-in that may load
   nothing, so it can only draw, react to the reader, and offer text for the
   message box. That policy does not cover peer connections (WebRTC), so a
   block must never be handed anything secret. */

export const LIVE_LANG = 'mobius-live'
/** Tallest a block may be before it scrolls inside, in CSS pixels. */
export const LIVE_HEIGHT = Object.freeze({ min: 24, start: 160, max: 720 })

/** `{title, html}` of a `mobius-live` code block, or null. */
export function liveBlockFromToken(token) {
  if (token?.type !== 'code' || typeof token.text !== 'string') return null
  const [lang, ...title] = (token.lang || '').trim().split(/\s+/)
  if (lang !== LIVE_LANG) return null
  return { title: title.join(' ') || 'Live view', html: token.text }
}
