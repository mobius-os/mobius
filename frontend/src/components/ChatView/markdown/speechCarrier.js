/* The spoken companion an agent adds to a reply: one hidden HTML block holding
   a Speech Document (the Voice app's skill, voice.md, tells agents to write it).
   Raw HTML never renders in a reply, so a block that fails these checks simply
   stays invisible; one that passes is drawn as the Listen control. */

import { tokenize } from './markdownParser.js'

const MARK = '<section data-chat-speech hidden>'
const CARRIER = /^<section data-chat-speech hidden>\s*<script type="application\/mobius-speech\+json">([\s\S]*?)<\/script>\s*<\/section>\s*$/
const MAX_CARRIER_CHARS = 32_768

/** The Speech Document in a Markdown token, or null. Only its outline is
 *  checked here; normalizeSpeechInput validates it fully before it is read. */
export function speechFromToken(token) {
  if (token?.type !== 'html' || typeof token.raw !== 'string') return null
  if (token.raw.length > MAX_CARRIER_CHARS || !token.raw.startsWith(MARK)) return null
  const match = CARRIER.exec(token.raw)
  if (!match) return null
  let document
  try { document = JSON.parse(match[1]) } catch { return null }
  const spoken = document?.version === 1 && Array.isArray(document.segments)
    && document.segments.some(segment => typeof segment?.text === 'string' && segment.text.trim())
  return spoken ? document : null
}

/** Reply Markdown without its spoken companion, as Copy should give it. A
 *  carrier quoted in a code block is prose and stays. */
export function withoutSpeech(markdown) {
  if (typeof markdown !== 'string' || !markdown.includes(MARK)) return markdown
  const tokens = tokenize(markdown)
  if (!tokens.some(speechFromToken)) return markdown
  return tokens.filter(token => !speechFromToken(token)).map(token => token.raw).join('').trimEnd()
}
