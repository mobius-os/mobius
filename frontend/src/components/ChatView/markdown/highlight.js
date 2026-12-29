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
      ])
      const names = [
        'javascript', 'python', 'bash', 'json',
        'css', 'xml', 'typescript', 'sql',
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

/**
 * Auto-detection runs every registered grammar over the whole block and keeps
 * the best score: about eight times a tagged highlight, growing with the
 * block. While an untagged block is still being written and is past this many
 * characters, its language is chosen from its opening sample (about a hundred
 * lines, plenty to tell these eight languages apart) and the block is
 * highlighted once in that language. Finished blocks always use full
 * auto-detection, so they render exactly as before.
 */
export const AUTO_DETECT_SAMPLE_CHARS = 4000

function highlightWith(h, code, language, { sampleDetection = false } = {}) {
  if (language && h.getLanguage(language)) {
    return h.highlight(code, { language }).value
  }
  if (!sampleDetection || code.length <= AUTO_DETECT_SAMPLE_CHARS) return h.highlightAuto(code).value
  const detected = h.highlightAuto(code.slice(0, AUTO_DETECT_SAMPLE_CHARS)).language
  // No language beats plain text: an empty subset returns highlight.js's own
  // escaped plain-text result, exactly as full detection would.
  return detected
    ? h.highlight(code, { language: detected }).value
    : h.highlightAuto(code, []).value
}

/**
 * Synchronous highlight — returns HTML string or null.
 * Returns null if hljs hasn't loaded yet (first few hundred ms).
 */
export function highlightSync(code, language, options) {
  if (!hljs) return null
  try {
    return highlightWith(hljs, code, language, options)
  } catch {
    return null
  }
}

/** Async highlight — waits for the library to load. */
export async function highlightCode(code, language) {
  const h = await loadHighlighter()
  if (!h) return null
  try {
    return highlightWith(h, code, language)
  } catch {
    return null
  }
}

// About forty 300-line blocks; one larger than the budget is simply uncached.
const settledCode = createRenderCache({ maxEntries: 256, maxChars: 2_000_000 })

function safeHighlight(code, language, options) {
  const html = highlightSync(code, language, options)
  return html == null ? null : purify.sanitize(html)
}

/** Sanitised highlighted HTML for a finished block, or null until the
 *  highlighter has loaded. */
export function settledCodeHtml(code, language = '') {
  return settledCode.read(`${language}\0${code}`, () => safeHighlight(code, language))
}

/** Sanitised highlighted HTML for a block still being written, uncached. */
export function liveCodeHtml(code, language = '') {
  return safeHighlight(code, language, { sampleDetection: true })
}

/** Test seam: forget cached block HTML. */
export function clearSettledCodeHtml() {
  settledCode.clear()
}
