import { useEffect, useState } from 'react'

let katex = null
let katexPromise = null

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
  if (katex) return Promise.resolve(katex)
  if (!katexPromise) {
    // Hand out rendered math only once its stylesheet applies, so the first
    // formula never flashes as unstyled KaTeX markup.
    katexPromise = Promise.all([import('katex'), loadKatexStylesheet()])
      .then(([module]) => {
        katex = module.default || module
        return katex
      })
      .catch(error => {
        katexPromise = null
        throw error
      })
  }
  return katexPromise
}

function renderMath(renderer, tex, displayMode) {
  if (!renderer) return null
  try {
    return renderer.renderToString(tex, { displayMode, throwOnError: false })
  } catch {
    return null
  }
}

/** Loads the single KaTeX module on first mathematical content. Plain chats,
 * setup, and the shell never pay its download, parse, or resident-memory cost. */
export function useMathHtml(tex, displayMode) {
  const [rendered, setRendered] = useState(() => ({
    tex,
    displayMode,
    html: renderMath(katex, tex, displayMode),
  }))

  useEffect(() => {
    let cancelled = false
    loadKatex().then(renderer => {
      if (cancelled) return
      setRendered({
        tex,
        displayMode,
        html: renderMath(renderer, tex, displayMode),
      })
    }).catch(() => {})
    return () => { cancelled = true }
  }, [tex, displayMode])

  return rendered.tex === tex && rendered.displayMode === displayMode
    ? rendered.html
    : null
}
