/* What draws itself in a reply rather than saying something: an app's view
   (components/AppExtras) or a live block. */
import { appBlockFromToken } from './appBlock.js'
import { LIVE_LANG, liveBlockFromToken } from './liveBlock.js'
import { tokenize } from './markdownParser.js'

// Replies written while Listen was part of Möbius (#2867) end in one of these.
// It never renders; it only has to stay out of Copy and the reply's length.
const OLD_SPEECH = '<section data-chat-speech hidden>'

/** Reply Markdown without them: they are controls, not prose, so Copy and the
 *  reply's length leave them out. One quoted inside another code block is
 *  prose and stays. */
export function withoutViews(markdown) {
  if (typeof markdown !== 'string' || !['mobius-app', LIVE_LANG, OLD_SPEECH].some(mark => markdown.includes(mark))) return markdown
  const tokens = tokenize(markdown)
  const isView = token => Boolean(liveBlockFromToken(token)) || appBlockFromToken(token)?.view === true
    || token?.type === 'html' && token.raw.startsWith(OLD_SPEECH)
  if (!tokens.some(isView)) return markdown
  return tokens.filter((token, i) => !isView(token) && !(token.type === 'space' && isView(tokens[i - 1]))).map(token => token.raw).join('').trimEnd()
}
