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
// the window around it (a project's embedded chat): followDesktopBreakpoint.js.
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
