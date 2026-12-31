import { useEffect, useState } from 'react'
import { createRenderCache } from './renderCache.js'

// Set together: a formula renders only once its sanitiser is here too.
let katex = null
let purify = null
let katexPromise = null

// KaTeX's MathML and SVG, which DOMPurify would otherwise strip, and no other
// HTML. Review it when bumping KaTeX.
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

// Remounting a saved answer, or re-rendering around a streaming reply, reuses
// the finished formula.
const safeMathHtml = createRenderCache({ maxEntries: 256, maxChars: 1_000_000 })

// Self-hosted under the stable alias the image links to the current KaTeX
// version (Dockerfile), so a KaTeX bump never edits this URL.
export const KATEX_STYLESHEET = '/vendor/katex/katex.min.css'

/**
 * Add KaTeX's stylesheet once. Resolves when it has loaded — or failed, in
 * which case math still renders, unstyled, rather than not at all.
 */
export function loadKatexStylesheet(doc = globalThis.document) {
  if (!doc?.head) return Promise.resolve()
  const existing = doc.head.querySelector(`link[data-katex-stylesheet]`)
  if (existing) return existing.katexReady ?? Promise.resolve()
  const link = doc.createElement('link')
  link.rel = 'stylesheet'
  link.href = KATEX_STYLESHEET
  link.setAttribute('data-katex-stylesheet', '')
  link.katexReady = new Promise(resolve => {
    link.addEventListener('load', resolve, { once: true })
    link.addEventListener('error', resolve, { once: true })
  })
  doc.head.append(link)
  return link.katexReady
}

function loadKatex() {
  if (katex) return Promise.resolve()
  if (!katexPromise) {
    // Hand out rendered math only once its stylesheet applies, so the first
    // formula never flashes as unstyled KaTeX markup.
    katexPromise = Promise.all([import('katex'), import('dompurify'), loadKatexStylesheet()])
      .then(([module, purifier]) => {
        purify = purifier.default
        katex = module.default || module
      })
      .catch(error => {
        katexPromise = null
        throw error
      })
  }
  return katexPromise
}

function renderMath(tex, displayMode) {
  if (!katex) return null
  try {
    return safeMathHtml.read(`${displayMode}\0${tex}`, () => purify.sanitize(
      katex.renderToString(tex, { displayMode, throwOnError: false }), KATEX_PURIFY_CONFIG,
    ))
  } catch {
    return null
  }
}

/** Sanitised HTML for a formula, or null until KaTeX has loaded.
 *
 * KaTeX and its sanitiser load on the first mathematical content. Plain chats,
 * setup, and the shell never pay their download, parse, or resident-memory cost. */
export function useMathHtml(tex, displayMode) {
  const [rendered, setRendered] = useState(() => ({
    tex,
    displayMode,
    html: renderMath(tex, displayMode),
  }))

  useEffect(() => {
    let cancelled = false
    loadKatex().then(() => {
      if (cancelled) return
      setRendered({
        tex,
        displayMode,
        html: renderMath(tex, displayMode),
      })
    }).catch(() => {})
    return () => { cancelled = true }
  }, [tex, displayMode])

  return rendered.tex === tex && rendered.displayMode === displayMode
    ? rendered.html
    : null
}
