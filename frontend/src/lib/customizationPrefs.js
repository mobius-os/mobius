/**
 * Settings → Customization choices the shell itself acts on (the sidebar and
 * the row density). They travel inside the served theme as custom properties
 * (`--m-pref-sidebar`, `--m-pref-density`, backend theme_custom.py), so they
 * arrive with the theme: cached offline, repainted on theme_updated, and
 * previewed live on the Customization page without a separate request.
 *
 * After each theme paint `syncCustomizationPrefs` mirrors them onto <html> as
 * `data-m-sidebar` / `data-m-density` (for CSS) and tells subscribers
 * (the shell's sidebar, the drawer's row windowing).
 *
 * Two copies are kept: what is painted now, and what was last painted from a
 * saved theme (a Customization preview paints without changing the second),
 * so the sidebar can tell a preview from a saved choice.
 */
import { useSyncExternalStore } from 'react'

export const SIDEBAR_PREFS = ['shown', 'icons', 'hidden', 'auto']
export const DENSITY_PREFS = ['comfortable', 'compact']
const DEFAULTS = { sidebar: SIDEBAR_PREFS[0], density: DENSITY_PREFS[0] }

let current = DEFAULTS
let committed = DEFAULTS
const listeners = new Set()
const differs = (a, b) => a.sidebar !== b.sidebar || a.density !== b.density

function readVar(root, name, allowed) {
  const value = globalThis.getComputedStyle?.(root)?.getPropertyValue(name).trim()
  return allowed.includes(value) ? value : allowed[0]
}

/** Read the choices from the painted theme and mirror them onto <html>.
 * `preview`: the paint is a Customization preview, not a saved theme. */
export function syncCustomizationPrefs(doc = globalThis.document, { preview = false } = {}) {
  const root = doc?.documentElement
  // Test doubles and non-DOM hosts have no attributes to mirror.
  if (typeof root?.setAttribute !== 'function' || typeof root.removeAttribute !== 'function') return current
  const next = {
    sidebar: readVar(root, '--m-pref-sidebar', SIDEBAR_PREFS),
    density: readVar(root, '--m-pref-density', DENSITY_PREFS),
  }
  for (const [key, value] of Object.entries(next)) {
    if (value === DEFAULTS[key]) root.removeAttribute(`data-m-${key}`)
    else root.setAttribute(`data-m-${key}`, value)
  }
  const nextCommitted = preview ? committed : next
  if (differs(next, current) || differs(nextCommitted, committed)) {
    current = next
    committed = nextCommitted
    listeners.forEach((listener) => listener())
  }
  return current
}

export function customizationPrefs() {
  return current
}

/** The choices of the last saved theme painted, ignoring any preview. */
export function committedCustomizationPrefs() {
  return committed
}

export function onCustomizationPrefsChange(listener) {
  listeners.add(listener)
  return () => listeners.delete(listener)
}

/** One choice, re-rendering when the theme brings a new value; with
 * `committed`, the saved choice, unchanged by a preview. */
export function useCustomizationPref(name, { committed: saved = false } = {}) {
  return useSyncExternalStore(
    onCustomizationPrefsChange,
    () => (saved ? committed : current)[name],
    () => DEFAULTS[name],
  )
}

// The prepaint script injects the cached theme before any module runs, so
// the first render already knows the choices (no rail flash on a reload).
if (globalThis.document?.getElementById?.('mobius-theme')) syncCustomizationPrefs()
