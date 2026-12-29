import { createContext, lazy, memo, Suspense, useContext, useEffect, useLayoutEffect, useRef, useState } from 'react'
import DOMPurify from 'dompurify'
import Check from 'lucide-react/dist/esm/icons/check.mjs'
import Copy from 'lucide-react/dist/esm/icons/copy.mjs'
import InlineContent from './InlineContent.jsx'
import { copyPlainText, writeClipboard } from '../messageCopy.js'
import { plainTextFromFragment } from '../markdownClipboard.js'
import './codeColors.css'
import { useMathHtml } from './math.js'
import { liveCodeHtml, settledCodeHtml, whenHighlighterReady } from './highlight.js'
import { createRenderCache } from './renderCache.js'
import AppBlock from './AppBlock.jsx'
import { appBlockFromToken } from './appBlock.js'
import { visualFromToken } from './nativeVisual.js'
import { fencedCodeIsOpen } from './markdownParser.js'
import LiveBlock from './LiveBlock.jsx'
import { part } from '../../AppExtras/part.jsx'
import { liveBlockFromToken } from './liveBlock.js'
import { followTableScrollbarPointer, tableScrollbarThumb } from './tableScrollbar.js'

/**
 * Block-level markdown components.
 * Each handles its own overflow and styling.
 */

export function Paragraph({ token, onInternalNav, mediaDimensions }) {
  return (
    <p className="md-paragraph">
      <InlineContent
        tokens={token.tokens}
        onInternalNav={onInternalNav}
        mediaDimensions={mediaDimensions}
      />
    </p>
  )
}

export function Heading({ token, onInternalNav, mediaDimensions }) {
  const Tag = `h${token.depth}`
  return (
    <Tag className={`md-heading md-heading--${token.depth}`}>
      <InlineContent
        tokens={token.tokens}
        onInternalNav={onInternalNav}
        mediaDimensions={mediaDimensions}
      />
    </Tag>
  )
}

// A block still being written changes on every streamed frame. It shows its
// latest highlight, refreshed at most this often, followed by the text written
// since as plain text; once its fence closes it is highlighted once more,
// through the shared cache, exactly as a saved block renders.
export const LIVE_HIGHLIGHT_INTERVAL_MS = 250

// A lexing rule: it lives with the parser so Copy, which loads no
// components, reads a fence exactly as this renderer does.
export { fencedCodeIsOpen }

/** The sanitised highlighted HTML a code block shows. A finished block reads
 *  the shared cache during render; an open one is highlighted off the render
 *  path at most every LIVE_HIGHLIGHT_INTERVAL_MS, and `rest` is the text
 *  written after that highlight. Null until the highlighter has loaded. */
function useCodeHtml(code, lang, open) {
  const settled = open ? null : settledCodeHtml(code, lang)
  const [latest, setLatest] = useState(null)
  const lastLiveRunRef = useRef(-Infinity)
  const pending = settled == null
    && !(latest?.code === code && latest.lang === lang && latest.open === open)

  useEffect(() => {
    if (!pending) return undefined
    let active = true
    const delay = open
      ? Math.max(0, lastLiveRunRef.current + LIVE_HIGHLIGHT_INTERVAL_MS - Date.now())
      : 0
    const timer = setTimeout(() => {
      whenHighlighterReady().then(ready => {
        if (!active || !ready) return
        if (open) lastLiveRunRef.current = Date.now()
        const html = open ? liveCodeHtml(code, lang) : settledCodeHtml(code, lang)
        if (html != null) setLatest({ code, lang, open, html })
      })
    }, delay)
    return () => {
      active = false
      clearTimeout(timer)
    }
  }, [pending, code, lang, open])

  if (settled != null) return { html: settled, rest: null }
  if (!latest || latest.lang !== lang) return null
  if (!open) return latest.code === code ? { html: latest.html, rest: null } : null
  return code.startsWith(latest.code) ? { html: latest.html, rest: code.slice(latest.code.length) } : null
}

/** The copy button in a block's lower-right corner, with a brief check-icon
 *  acknowledgement. `copy(button)` resolves to whether anything was copied. */
function BlockCopyButton({ label, copy }) {
  const [copied, setCopied] = useState(false)
  const copyTimerRef = useRef(null)

  useEffect(() => () => clearTimeout(copyTimerRef.current), [])

  async function handleCopy(event) {
    if (!(await copy(event.currentTarget))) return
    setCopied(true)
    clearTimeout(copyTimerRef.current)
    copyTimerRef.current = setTimeout(() => setCopied(false), 1600)
  }

  return (
    <button
      type="button"
      className={`md-block-copy${copied ? ' md-block-copy--copied' : ''}`}
      onClick={handleCopy}
      aria-label={copied ? 'Copied' : label}
      title={label}
    >
      {copied
        ? <Check size={13} strokeWidth={2.3} aria-hidden="true" />
        : <Copy size={13} strokeWidth={2} aria-hidden="true" />}
    </button>
  )
}

function PlainCodeBlock({ token }) {
  const lang = token.lang || ''
  const code = token.text || ''
  const highlighted = useCodeHtml(code, lang, fencedCodeIsOpen(token))

  const codeClass = `md-code language-${lang}`
  let codeElement = <code className={codeClass}>{code}</code>
  if (highlighted?.rest != null) {
    codeElement = (
      <code className={codeClass}>
        <span dangerouslySetInnerHTML={{ __html: highlighted.html }} />
        {highlighted.rest}
      </code>
    )
  } else if (highlighted) {
    codeElement = <code className={codeClass} dangerouslySetInnerHTML={{ __html: highlighted.html }} />
  }

  return (
    <div className="md-code-wrap">
      <pre className="md-code-block">
        {lang && <span className="md-code-lang">{lang}</span>}
        {codeElement}
      </pre>
      {/* The raw token text, never the highlighted HTML. */}
      <BlockCopyButton label="Copy code" copy={() => copyPlainText(code)} />
    </div>
  )
}

export const CodeBlock = part('code-block', PlainCodeBlock)

/** A table that cannot fit even with wrapped cells scrolls sideways behind a
 * drawn bar. Native scrollbars cannot carry it: the shell hides them, and
 * iOS WebKit never paints styled ones in a page (WebKit bug 198858). Since it
 * scrolls anyway, it also gets SCROLLING_TABLE, which gives its prose back a
 * readable width instead of wrapping it to the longest word (markdown.css). */
const SCROLLING_TABLE = 'md-table-wrap--scrolls'

/** `content` is what the table shows (its token): a change to it can change
 * whether the table fits without resizing its box, as when a streamed link
 * closes and its long destination becomes a short label. */
function useTableScrollbar(content) {
  const scrollRef = useRef(null)
  const measureRef = useRef(null)
  const thumbRef = useRef(null)
  const dragRef = useRef(null)
  const [overflowing, setOverflowing] = useState(false)

  const sync = () => {
    const scroller = scrollRef.current
    const thumb = thumbRef.current
    if (!scroller || !thumb) return
    const { widthPercent, offsetPercent } = tableScrollbarThumb(scroller)
    thumb.style.width = `${widthPercent}%`
    thumb.style.transform = `translateX(${offsetPercent}%)`
  }

  // Before paint, so a table that cannot fit is never first drawn squeezed.
  useLayoutEffect(() => {
    const scroller = scrollRef.current
    if (!scroller || typeof ResizeObserver === 'undefined') return undefined
    const measure = () => {
      // Whether the table fits is a question for the wrapping layout, so a
      // widened table is measured without its readable width, which goes
      // straight back with any scroll position the narrower table clamped.
      // A changed answer reaches the class by a render: resizing the table in
      // this callback would resize the observed scroller in the same loop.
      const widened = scroller.classList.contains(SCROLLING_TABLE)
      const scrollLeft = scroller.scrollLeft
      scroller.classList.remove(SCROLLING_TABLE)
      setOverflowing(scroller.scrollWidth > scroller.clientWidth + 1)
      if (widened) {
        scroller.classList.add(SCROLLING_TABLE)
        scroller.scrollLeft = scrollLeft
      }
      sync()
    }
    measureRef.current = measure
    const observer = new ResizeObserver(measure)
    observer.observe(scroller)
    if (scroller.firstElementChild) observer.observe(scroller.firstElementChild)
    measure()
    return () => { observer.disconnect(); measureRef.current = null }
  }, [])

  // A widened table keeps its box when its content changes, so no resize
  // says it may fit now: measure the wrapping layout again before paint.
  useLayoutEffect(() => { measureRef.current?.() }, [content])

  // Before paint, so a newly shown bar never flashes a full-width thumb.
  useLayoutEffect(sync, [overflowing])
  useEffect(() => () => dragRef.current?.abort(), [])

  const onPointerDown = (event) => {
    const scroller = scrollRef.current
    const thumb = thumbRef.current
    if (!scroller || !thumb || event.button !== 0) return
    event.preventDefault()
    dragRef.current?.abort()
    dragRef.current = followTableScrollbarPointer(event, scroller, thumb)
  }

  return { scrollRef, thumbRef, overflowing, sync, onPointerDown }
}

export function Table({ token, onInternalNav, mediaDimensions }) {
  const bar = useTableScrollbar(token)
  return (
    <div className="md-table-frame">
      <div
        className={bar.overflowing ? `md-table-wrap ${SCROLLING_TABLE}` : 'md-table-wrap'}
        ref={bar.scrollRef}
        onScroll={bar.sync}
      >
        <table className="md-table">
          <thead>
            <tr>
              {token.header.map((cell, i) => (
                <th key={i} style={token.align?.[i] ? { textAlign: token.align[i] } : undefined}>
                  <div className="md-table-cell">
                    <InlineContent
                      tokens={cell.tokens}
                      onInternalNav={onInternalNav}
                      mediaDimensions={mediaDimensions}
                    />
                  </div>
                </th>
              ))}
            </tr>
          </thead>
          <tbody>
            {token.rows.map((row, i) => (
              <tr key={i}>
                {row.map((cell, j) => (
                  <td key={j} style={token.align?.[j] ? { textAlign: token.align[j] } : undefined}>
                    <div className="md-table-cell">
                      <InlineContent
                        tokens={cell.tokens}
                        onInternalNav={onInternalNav}
                        mediaDimensions={mediaDimensions}
                      />
                    </div>
                  </td>
                ))}
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      {bar.overflowing && (
        <div className="md-table-scrollbar" aria-hidden="true" onPointerDown={bar.onPointerDown}>
          <div className="md-table-scrollbar__thumb" ref={bar.thumbRef} />
        </div>
      )}
    </div>
  )
}

/** Copies what a quote says, without the quote markers: a quote in a reply is
 *  usually a draft to send somewhere else. */
function copyQuote(quote, markdown) {
  const range = document.createRange()
  range.selectNodeContents(quote)
  return writeClipboard({ plainText: plainTextFromFragment(range.cloneContents()), markdown })
}

/** Set inside a quote: a quote in it is copied with it. */
const InsideQuote = createContext(false)

export function BlockQuote({ token, onInternalNav, mediaDimensions, allowAppBlocks = false }) {
  // Only in the owner's assistant replies, like the other extras, and only
  // once a quote still being written has something to copy.
  const copyable = !useContext(InsideQuote) && allowAppBlocks && !!token.text?.trim()
  return (
    <blockquote className="md-blockquote">
      <InsideQuote.Provider value>
        {token.tokens?.map((child, i) => (
          <BlockToken
            key={i}
            token={child}
            onInternalNav={onInternalNav}
            mediaDimensions={mediaDimensions}
            allowAppBlocks={allowAppBlocks}
          />
        ))}
      </InsideQuote.Provider>
      {copyable && (
        <BlockCopyButton label="Copy text" copy={button => copyQuote(button.parentNode, token.text)} />
      )}
    </blockquote>
  )
}

export function ListBlock({ token, onInternalNav, mediaDimensions, allowAppBlocks = false }) {
  const Tag = token.ordered ? 'ol' : 'ul'
  const start = typeof token.start === 'number' ? token.start : 1
  return (
    <Tag className="md-list" start={token.ordered ? token.start : undefined}>
      {token.items.map((item, i) => (
        // An explicit `value` keeps each item's number on the element itself,
        // so a copied selection that starts mid-list still reads "3. 4. …".
        <li key={i} className="md-list-item" value={token.ordered ? start + i : undefined}>
          {item.tokens?.map((child, j) => {
            if (child.type === 'text' && child.tokens) {
              return (
                <InlineContent
                  key={j}
                  tokens={child.tokens}
                  onInternalNav={onInternalNav}
                  mediaDimensions={mediaDimensions}
                />
              )
            }
            return (
              <BlockToken
                key={j}
                token={child}
                onInternalNav={onInternalNav}
                mediaDimensions={mediaDimensions}
                allowAppBlocks={allowAppBlocks}
              />
            )
          })}
        </li>
      ))}
    </Tag>
  )
}

// KaTeX produces MathML elements — the same allow-list used in InlineContent.
// Keep the two in sync when bumping KaTeX.
const KATEX_PURIFY_CONFIG = {
  ADD_TAGS: ['math', 'mrow', 'mn', 'mo', 'mi', 'mspace', 'msup', 'msub',
             'msubsup', 'mfrac', 'msqrt', 'mroot', 'mtext', 'mstyle',
             'mover', 'munder', 'munderover', 'mtable', 'mtr', 'mtd',
             'menclose', 'mpadded', 'mphantom', 'semantics', 'annotation',
             'annotation-xml'],
  ADD_ATTR: ['xmlns', 'display', 'encoding', 'columnalign', 'mathvariant',
             'mathsize', 'stretchy', 'symmetric', 'lspace', 'rspace',
             'rowalign', 'columnspacing', 'rowspacing', 'width', 'height',
             'depth', 'voffset'],
  FORCE_BODY: true,
}

// Sanitised display math by KaTeX output: remounting a saved answer, or the
// renderer re-rendering around a streaming reply, reuses the clean HTML.
const safeMathHtml = createRenderCache({ maxEntries: 256, maxChars: 1_000_000 })

/** Display math. Memoised on its TeX, so a streaming reply's frames never
 *  re-render (or re-sanitise) the formulas above its growing tail. */
export const MathBlock = memo(function MathBlock({ tex }) {
  const html = useMathHtml(tex, true)
  if (html) {
    const clean = safeMathHtml.read(html, () => DOMPurify.sanitize(html, KATEX_PURIFY_CONFIG))
    return <div className="md-math-block" dangerouslySetInnerHTML={{ __html: clean }} />
  }
  return <div className="md-math-block">{tex}</div>
})

export function HorizontalRule() {
  return <hr className="md-hr" />
}

// If an old tab can no longer fetch this chunk, keep the data readable.
const NativeVisual = lazy(() => import('./NativeVisual.jsx').catch(() => ({ default: CodeBlock })))

/**
 * Renders a single block-level token.
 * Used by BlockQuote and other nesting containers.
 */
export function BlockToken({
  token, onInternalNav, mediaDimensions, allowAppBlocks = false, allowVisuals = false,
}) {
  switch (token.type) {
    case 'paragraph': return (
      <Paragraph
        token={token}
        onInternalNav={onInternalNav}
        mediaDimensions={mediaDimensions}
      />
    )
    case 'heading': return (
      <Heading
        token={token}
        onInternalNav={onInternalNav}
        mediaDimensions={mediaDimensions}
      />
    )
    case 'code': {
      // Validate first: invalid data never waits on the renderer, and valid
      // data keeps its code readable until the renderer has loaded.
      const visual = allowVisuals ? visualFromToken(token) : null
      if (visual) {
        return (
          <Suspense fallback={<CodeBlock token={token} />}>
            <NativeVisual token={token} visual={visual} />
          </Suspense>
        )
      }
      // Only the owner's assistant replies opt in; peer notes, documents,
      // errors and every other Markdown surface keep the fence as plain code.
      const code = <CodeBlock token={token} />
      if (!allowAppBlocks) return code
      const live = liveBlockFromToken(token)
      if (live) return <LiveBlock block={live} open={fencedCodeIsOpen(token)} fallback={code} />
      const block = appBlockFromToken(token)
      return block ? <AppBlock block={block} onInternalNav={onInternalNav} /> : code
    }
    case 'table': return (
      <Table
        token={token}
        onInternalNav={onInternalNav}
        mediaDimensions={mediaDimensions}
      />
    )
    case 'blockquote': return (
      <BlockQuote
        token={token}
        onInternalNav={onInternalNav}
        mediaDimensions={mediaDimensions}
        allowAppBlocks={allowAppBlocks}
      />
    )
    case 'list': return (
      <ListBlock
        token={token}
        onInternalNav={onInternalNav}
        mediaDimensions={mediaDimensions}
        allowAppBlocks={allowAppBlocks}
      />
    )
    case 'hr': return <HorizontalRule />
    // Display math, at the top level and nested in a quote or list item.
    case 'blockKatex': return <MathBlock tex={token.text} />
    case 'html': return null
    case 'space': return null
    default: return token.raw ? <p className="md-paragraph">{token.raw}</p> : null
  }
}

/**
 * Memoized block wrapper for progressive (streaming) rendering.
 * Compares token raw text to decide if re-render is needed.
 */
export const MemoBlock = memo(BlockToken, (prev, next) => {
  return prev.token.raw === next.token.raw
    && prev.token.rangeContext === next.token.rangeContext
    && prev.token.rangeReferences === next.token.rangeReferences
    && prev.onInternalNav === next.onInternalNav
    && prev.mediaDimensions === next.mediaDimensions
    && prev.allowAppBlocks === next.allowAppBlocks
    && prev.allowVisuals === next.allowVisuals
})
