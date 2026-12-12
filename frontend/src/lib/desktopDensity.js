/**
 * Desktop density: one definition shared by the CSS build step
 * (scripts/postcss-desktop-density.mjs) and the few desktop sizes JavaScript
 * owns (sidebar widths, pane tiers).
 *
 * The shell window from 1024px reads at 0.9 of its phone size. The build step
 * emits whole-pixel copies of each rule for that case, gated on
 * DESKTOP_DENSITY_CLASS on <html>, which only the shell sets: login, setup,
 * embedded chats and standalone/shared pages keep their native sizes.
 */
export const DESKTOP_DENSITY = 0.9
export const DESKTOP_DENSITY_MEDIA = '(min-width: 1024px)'
export const DESKTOP_DENSITY_CLASS = 'mobius-desktop-density'
// Set on <html> ('on' or 'off') by a frame whose desktop decision belongs to
// the window around it (a project's embedded chat): followDesktopBreakpoint.
export const DESKTOP_DENSITY_FOLLOW_ATTR = 'data-desktop-density'

/** The factor in force for this document right now (1 outside the shell). */
export function desktopDensityScale(win = typeof window === 'undefined' ? null : window) {
  const root = win?.document?.documentElement
  if (!root?.classList?.contains(DESKTOP_DENSITY_CLASS)) return 1
  const followed = root.getAttribute?.(DESKTOP_DENSITY_FOLLOW_ATTR)
  if (followed === 'on') return DESKTOP_DENSITY
  if (followed === 'off') return 1
  return win.matchMedia?.(DESKTOP_DENSITY_MEDIA).matches ? DESKTOP_DENSITY : 1
}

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

/**
 * A CSS pixel length as the stylesheet renders it right now: the whole-pixel
 * desktop copy inside the dense shell (the same rounding as the build step;
 * `even` for box sizes), the written value elsewhere. Code that mirrors a CSS
 * length (a row height, a tile width, a gap) uses this so the two agree.
 */
export function dpx(px, { even = false } = {}) {
  const scale = desktopDensityScale()
  return scale === 1 ? px : densityRound(px, scale, { even })
}

/**
 * The one rounding rule, shared with the build step: whole pixels, box sizes
 * that were even stay even (a glyph centred in its button stays centred),
 * anything of at least 1px stays at least 1px, sub-pixel lengths unchanged.
 */
export function densityRound(px, factor = DESKTOP_DENSITY, { even = false } = {}) {
  if (!Number.isFinite(px) || px === 0 || Math.abs(px) < 1) return px
  const exact = Math.abs(px) * factor
  let scaled = even && Math.abs(px) % 2 === 0 ? 2 * Math.round(exact / 2) : Math.round(exact)
  if (scaled < 1) scaled = 1
  return px < 0 ? -scaled : scaled
}

/**
 * A pixel tolerance (how close counts as "at" an edge) at the current
 * density. Tolerances scale like the lengths they compare against but round
 * down, never up: a rounded-up margin could swallow a whole-pixel movement
 * the old zoomed layout still registered (a reader's 3px scroll before Submit
 * must still leave the tail).
 */
export function dpxTolerance(px) {
  const scale = desktopDensityScale()
  return scale === 1 ? px : Math.floor(px * scale)
}
