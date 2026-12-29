/* The chat's one Markdown parser: every surface that lexes chat Markdown (the
   renderer, steer-replay cuts, Copy's plain text for text not on screen) uses
   these instances, so they cannot read the same text differently.

   Configured marked instances with math token support. Tokenization stays tiny
   and synchronous; the renderer loads KaTeX only when a math token is present.

   Owner messages and replies share this one formatter. Owner-written text
   differs in exactly two ways, both so the bubble shows what was typed:
     - a typed single line break stays a line break (marked's `breaks`), where
       replies keep CommonMark's soft-break joining;
     - tag-like text stays literal text. The renderer drops raw HTML tokens,
       which is right for replies but would silently hide pasted `Promise<void>`
       or a stack trace's `<anonymous>`. A tokenizer returning undefined (not
       false, which falls back to the default) leaves that text to the
       paragraph and text tokenizers; autolinks such as `<https://…>` still work.
   Agent text shown outside a reply, such as a question card, also keeps
   tag-like text literal (`literalTags`): a choice like `Return Promise<void>`
   must read the same as the answer it submits.
   These are separate instances rather than per-call options because
   `Marked#lexer(src, options)` replaces the instance defaults, extensions
   included. */
import { Marked } from 'marked'
import { mathTokens } from './mathTokens.js'

function configuredMarked(options = {}) {
  const instance = new Marked(options)
  instance.use(mathTokens())
  return instance
}

const literalTagTokenizer = { html: () => undefined, tag: () => undefined }
/** The reply parser: chat Markdown with math. */
export const md = configuredMarked()
const mdOwnerText = configuredMarked({ breaks: true, tokenizer: literalTagTokenizer })
const mdLiteralTags = configuredMarked({ tokenizer: literalTagTokenizer })
// Agent-written chat notes are plain Markdown: a `$` there is a shell variable
// or a price, never TeX, so they lex without math tokens.
const plainMd = new Marked()

function parserFor({ writtenByOwner = false, literalTags = false, math = true } = {}) {
  if (!math) return plainMd
  if (writtenByOwner) return mdOwnerText
  return literalTags ? mdLiteralTags : md
}

export function tokenize(text, options) {
  return parserFor(options).lexer(text || '')
}

/** A fenced block whose closing fence has not arrived: text still being
 *  written. The closing rule is marked's: the opening fence, then any more
 *  fence characters, then spaces. */
export function fencedCodeIsOpen(token) {
  if (token.codeBlockStyle === 'indented') return false
  const raw = token.raw || ''
  const fence = /^ {0,3}(`{3,}|~{3,})/.exec(raw)?.[1]
  if (!fence) return false
  let end = raw.length
  while (end > 0 && raw[end - 1] === '\n') end -= 1
  const lastBreak = raw.lastIndexOf('\n', end - 1)
  if (lastBreak < 0) return true
  return !new RegExp(`^ {0,3}${fence}[~\`]* *$`).test(raw.slice(lastBreak + 1, end))
}

/* Streaming re-lexing. A streamed answer's text only grows, and re-lexing all
   of it on every revealed frame makes a long answer's total work quadratic.
   createAppendTokenizer() remembers the blocks that later text can no longer
   change and re-lexes only from the first block that still can, returning
   exactly what tokenize() returns for the whole text (earlier tokens keep
   their object identity).

   A block is final once a blank line follows it and another block has begun
   after that blank line, provided the block is one a blank line closes:
   a paragraph, heading, rule, table, block quote, fenced code or display math.
   A list or indented code can continue past a blank line, and an HTML block
   or a display-math opener (`$$` alone on its line) can run on to its end
   marker, so the re-lexed tail starts at or before them.
   Three things reach back across that boundary, and each falls back to a
   whole-text lex: a link reference definition (it changes every earlier
   reference link, and marked lets its label span blank lines, so a later
   `]:` can complete a definition that began in an earlier block), an
   `<a ` tag outside code (its link state carries into later inline text), and a
   carriage return (the lexer normalises it, so raw text no longer maps back
   to source offsets). */
const BLANK_LINE_CLOSED = new Set(['paragraph', 'heading', 'hr', 'table', 'blockquote', 'blockKatex'])
const BLOCK_START_BRACKET = /^ {0,3}\[/
const ANCHOR_TAG = /<a /i
// An unclosed display-math opener lexes as a paragraph until its closing
// delimiter arrives, which may be several blank lines later.
const OPEN_MATH = /^\$\$?(?:\n|$)/

function closedByBlankLine(token) {
  if (token.type === 'code') return token.codeBlockStyle !== 'indented'
  return BLANK_LINE_CLOSED.has(token.type)
}

function definesLinks(tokens) {
  for (const _ in tokens.links) return true
  return false
}

// How many leading tokens are final: the last cut that ends in a blank line
// after a block that blank line closed, with another token after it.
function finalTokenCount(tokens) {
  for (let count = tokens.length - 1; count >= 1; count -= 1) {
    const last = tokens[count - 1]
    if (last.type === 'blockKatex') return count
    if (last.type === 'space' && count >= 2 && closedByBlankLine(tokens[count - 2])) return count
  }
  return 0
}

export function createAppendTokenizer() {
  // { parser, text, stable, stableLength, bracketFrom }: the final tokens of
  // the last text and how much of it they cover.
  let state = null

  return function tokenizeAppended(text, options) {
    const source = text || ''
    const parser = parserFor(options)
    let stable = []
    let stableLength = 0
    let bracketFrom = -1
    let tail = null
    if (state && state.parser === parser && source.startsWith(state.text)
      && !(state.bracketFrom >= 0 && source.includes(']:', state.stableLength))) {
      ({ stable, stableLength, bracketFrom } = state)
      tail = parser.lexer(source.slice(stableLength))
      if (definesLinks(tail)) {
        tail = null
        stable = []
        stableLength = 0
        bracketFrom = -1
      }
    }
    tail ||= parser.lexer(source)

    const tailStart = stableLength
    const promotable = definesLinks(tail) || source.includes('\r', tailStart)
      ? 0 : finalTokenCount(tail)
    let promoted = 0
    for (; promoted < promotable; promoted += 1) {
      const { raw, type } = tail[promoted]
      if (OPEN_MATH.test(raw) || (type !== 'code' && ANCHOR_TAG.test(raw))
        || !source.startsWith(raw, stableLength)) break
      if (bracketFrom < 0 && BLOCK_START_BRACKET.test(raw)) bracketFrom = stableLength
      stableLength += raw.length
    }
    if (promoted) stable = stable.concat(tail.slice(0, promoted))

    state = { parser, text: source, stable, stableLength, bracketFrom }
    if (!tailStart) return tail
    const tokens = stable.slice(0, stable.length - promoted).concat(tail)
    tokens.links = tail.links
    return tokens
  }
}

/** One-line agent text such as a choice label: emphasis, code and math only.
 *  `1. Fast` or `# Plan` stay text, tag-like text stays literal, and a link or
 *  image is only its text. */
export function inlineTokens(text) {
  return textOnly(mdLiteralTags.Lexer.lexInline(text || '', mdLiteralTags.defaults))
}

function textOnly(tokens) {
  return tokens.flatMap(token => {
    if (token.type === 'link') return textOnly(token.tokens || [])
    if (token.type === 'image') return token.text ? [{ type: 'text', text: token.text }] : []
    return token.tokens ? [{ ...token, tokens: textOnly(token.tokens) }] : [token]
  })
}

export function markdownImages(text) {
  const images = []
  md.walkTokens(tokenize(text), token => {
    if (token.type === 'image') images.push(token)
  })
  return images
}

export function markdownImageHrefs(text) {
  return markdownImages(text).map(image => image.href)
}

const escapeHtml = text => text.replace(/[&<>"]/g, char => (
  { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[char]))
// Math renders as the TeX annotation KaTeX carries, which is what the
// clipboard rules read from the transcript.
const texHtml = (tag, className) => token => `<${tag} class="${className}">`
  + `<annotation encoding="application/x-tex">${escapeHtml(token.text)}</annotation></${tag}>`
// Renders the tokens above as plain HTML, without the live renderer's effects
// or app context, so an image keeps its alt text and an app link stays a link.
// Raw HTML renders as nothing, as in the transcript: an HTML block is not
// shown, and an inline tag drops while the text between tags stays.
const htmlRenderer = new Marked({ gfm: true }).use({ extensions: [
  { name: 'inlineKatex', renderer: texHtml('span', 'katex') },
  { name: 'blockKatex', renderer: texHtml('div', 'md-math-block') },
], renderer: { html: () => '' } })

/** Markdown as plain HTML, lexed exactly as `tokenize` lexes it. */
export function markdownHtml(text, options) {
  return tokensHtml(tokenize(text, options))
}

/** Block tokens from `tokenize` as plain HTML (see markdownHtml). */
export function tokensHtml(tokens) {
  return htmlRenderer.parser(tokens)
}

/** One line of agent text as plain HTML, lexed as `inlineTokens` lexes it. */
export function inlineMarkdownHtml(text) {
  return htmlRenderer.Parser.parseInline(inlineTokens(text), htmlRenderer.defaults)
}
