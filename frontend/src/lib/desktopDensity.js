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

/** The factor in force for this document right now (1 outside the shell). */
export function desktopDensityScale(win = typeof window === 'undefined' ? null : window) {
  if (!win?.document?.documentElement?.classList?.contains(DESKTOP_DENSITY_CLASS)) return 1
  return win.matchMedia?.(DESKTOP_DENSITY_MEDIA).matches ? DESKTOP_DENSITY : 1
}
