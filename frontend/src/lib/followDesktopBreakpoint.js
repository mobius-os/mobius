/* A project's embedded chat frame follows the shell window's desktop
   decision (lib/desktopDensity.js). Only that frame (ChatEmbed) uses this,
   so it stays out of the shell's first-paint JavaScript. */
import { DESKTOP_DENSITY_FOLLOW_ATTR } from './desktopDensity.js'

// As written, and as the minifier emits it (range syntax).
const BREAKPOINT = /\(\s*(?:min-width\s*:\s*1024px|width\s*>=\s*1024px)\s*\)/gi
const ALWAYS = '(min-width: 0px)'
const NEVER = '(min-width: 1000000px)'

/**
 * Make this document's 1024px breakpoint follow another window's decision.
 *
 * The shell is desktop when its WINDOW is at least 1024px wide; a frame inside
 * it (a project's embedded chat beside the project sidebar) can be narrower
 * while the window is desktop, so its own `(min-width: 1024px)` rules (the
 * density copies and the desktop reading sizes) would say phone. This rewrites
 * that one condition in every media rule of the document's stylesheets, in
 * place so the cascade order is untouched, to always or never match, keeps it
 * so for stylesheets that arrive later, and marks <html> for dpx(). Returns
 * a stop() that puts every rule back.
 */
export function followDesktopBreakpoint(doc, desktop) {
  const original = new WeakMap()
  const root = doc.documentElement
  const current = !!desktop

  function rewrite(rules) {
    for (const rule of Array.from(rules || [])) {
      if (rule.media && typeof rule.media.mediaText === 'string') {
        const text = original.has(rule) ? original.get(rule) : rule.media.mediaText
        BREAKPOINT.lastIndex = 0
        if (BREAKPOINT.test(text)) {
          original.set(rule, text)
          const next = text.replace(BREAKPOINT, current ? ALWAYS : NEVER)
          if (rule.media.mediaText !== next) rule.media.mediaText = next
        }
      }
      let inner = null
      try { inner = rule.cssRules } catch { inner = null }
      if (inner) rewrite(inner)
    }
  }

  function apply() {
    root.setAttribute(DESKTOP_DENSITY_FOLLOW_ATTR, current ? 'on' : 'off')
    for (const sheet of Array.from(doc.styleSheets || [])) {
      let rules = null
      try { rules = sheet.cssRules } catch { rules = null } // a cross-origin sheet
      if (rules) rewrite(rules)
    }
  }

  // Lazy routes add <link>/<style> later; a link's rules exist once it loads.
  const isSheet = node => node?.nodeName === 'STYLE' || node?.nodeName === 'LINK'
  const touchesSheets = records => records.some(record => isSheet(record.target)
    || isSheet(record.target?.parentNode)
    || Array.from(record.addedNodes || []).some(isSheet))
  const observer = typeof MutationObserver === 'function'
    ? new MutationObserver(records => { if (touchesSheets(records)) apply() })
    : null
  observer?.observe(doc.head || root, { childList: true, subtree: true, characterData: true })
  const onLoad = event => { if (isSheet(event.target)) apply() }
  doc.addEventListener?.('load', onLoad, true)
  apply()

  return function stop() {
    observer?.disconnect()
    doc.removeEventListener?.('load', onLoad, true)
    root.removeAttribute(DESKTOP_DENSITY_FOLLOW_ATTR)
    for (const sheet of Array.from(doc.styleSheets || [])) {
      let rules = null
      try { rules = sheet.cssRules } catch { rules = null }
      if (rules) restore(rules)
    }
  }

  function restore(rules) {
    for (const rule of Array.from(rules || [])) {
      if (original.has(rule)) rule.media.mediaText = original.get(rule)
      let inner = null
      try { inner = rule.cssRules } catch { inner = null }
      if (inner) restore(inner)
    }
  }
}
