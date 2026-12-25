/* What draws itself in a reply rather than saying something: a live block, or
   the Listen control of a spoken companion. */
import { LIVE_LANG, liveBlockFromToken } from './liveBlock.js'
import { tokenize } from './markdownParser.js'
import { withoutSpeech } from './speechCarrier.js'

/** Reply Markdown without them: they are controls, not prose, so Copy and the
 *  reply's length leave them out. One quoted inside another code block is
 *  prose and stays. */
export function withoutViews(markdown) {
  const rest = withoutSpeech(markdown)
  if (typeof rest !== 'string' || !rest.includes(LIVE_LANG)) return rest
  const tokens = tokenize(rest)
  if (!tokens.some(liveBlockFromToken)) return rest
  return tokens.filter((token, i) => !liveBlockFromToken(token) && !(token.type === 'space' && tokens[i - 1] && liveBlockFromToken(tokens[i - 1])))
    .map(token => token.raw).join('').trimEnd()
}
