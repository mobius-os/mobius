/* What draws itself in a reply rather than saying something: an app's view
   (components/AppExtras) or a live block. */
import { appBlockFromToken } from './appBlock.js'
import { LIVE_LANG, liveBlockFromToken } from './liveBlock.js'
import { tokenize } from './markdownParser.js'

/** Reply Markdown without them: they are controls, not prose, so Copy and the
 *  reply's length leave them out. One quoted inside another code block is
 *  prose and stays. */
export function withoutViews(markdown) {
  if (typeof markdown !== 'string' || !(markdown.includes('mobius-app') || markdown.includes(LIVE_LANG))) return markdown
  const tokens = tokenize(markdown)
  const isView = token => Boolean(liveBlockFromToken(token)) || appBlockFromToken(token)?.view === true
  if (!tokens.some(isView)) return markdown
  return tokens.filter((token, i) => !isView(token) && !(token.type === 'space' && isView(tokens[i - 1]))).map(token => token.raw).join('').trimEnd()
}
