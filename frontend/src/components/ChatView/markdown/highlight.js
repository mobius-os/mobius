/**
 * Highlight.js wrapper loaded on the first code block.
 *
 * highlightSync() returns highlighted HTML if the library is already ready,
 * otherwise the CodeBlock renders plain text and upgrades once
 * whenHighlighterReady() resolves. Empty chats never download the parser or
 * language modules.
 *
 * settledCodeHtml() and liveCodeHtml() are what a code block renders: the
 * highlighted HTML already passed through DOMPurify, which loads with the
 * library because only highlighted HTML needs it. A finished block's HTML is
 * cached by (language, code), so re-rendering or remounting the same block
 * never highlights or sanitises it again; a block still streaming is
 * highlighted uncached, because each of its texts is seen only once.
 */
import { createRenderCache } from './renderCache.js'

// Set together: a block is highlighted only once its sanitiser is here too.
let hljs = null
let purify = null
let ready = null

function loadHighlighter() {
  if (ready) return ready
  ready = (async () => {
    try {
      const [{ default: core }, purifier, ...langs] = await Promise.all([
        import('highlight.js/lib/core'),
        import('dompurify'),
        import('highlight.js/lib/languages/javascript'),
        import('highlight.js/lib/languages/python'),
        import('highlight.js/lib/languages/bash'),
        import('highlight.js/lib/languages/json'),
        import('highlight.js/lib/languages/css'),
        import('highlight.js/lib/languages/xml'),
        import('highlight.js/lib/languages/typescript'),
        import('highlight.js/lib/languages/sql'),
        import('highlight.js/lib/languages/yaml'),
      ])
      const names = [
        'javascript', 'python', 'bash', 'json',
        'css', 'xml', 'typescript', 'sql', 'yaml',
      ]
      langs.forEach((lang, i) => core.registerLanguage(names[i], lang.default))
      purify = purifier.default
      hljs = core
      return hljs
    } catch {
      return null
    }
  })()
  return ready
}

/** Resolves once the highlighter has loaded (null if it failed to load). */
export function whenHighlighterReady() {
  return loadHighlighter()
}

/** Only a block that names its language is coloured: guessing one lights up
 *  words of a message meant for copying as if it were code. An empty subset is
 *  highlight.js's own escaped plain text. */
function highlightWith(h, code, language) {
  return language && h.getLanguage(language)
    ? h.highlight(code, { language }).value
    : h.highlightAuto(code, []).value
}

/**
 * Synchronous highlight — returns HTML string or null.
 * Returns null if hljs hasn't loaded yet (first few hundred ms).
 */
export function highlightSync(code, language) {
  if (!hljs) return null
  try {
    return highlightWith(hljs, code, language)
  } catch {
    return null
  }
}

// About forty 300-line blocks; one larger than the budget is simply uncached.
const settledCode = createRenderCache({ maxEntries: 256, maxChars: 2_000_000 })

function safeHighlight(code, language) {
  const html = highlightSync(code, language)
  return html == null ? null : purify.sanitize(html)
}

/** Sanitised highlighted HTML for a finished block, or null until the
 *  highlighter has loaded. */
export function settledCodeHtml(code, language = '') {
  return settledCode.read(`${language}\0${code}`, () => safeHighlight(code, language))
}

/** Sanitised highlighted HTML for a block still being written, uncached. */
export function liveCodeHtml(code, language = '') {
  return safeHighlight(code, language)
}

/** Test seam: forget cached block HTML. */
export function clearSettledCodeHtml() {
  settledCode.clear()
}
