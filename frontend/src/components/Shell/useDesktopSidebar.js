import { DESKTOP_DENSITY, DESKTOP_DENSITY_MEDIA } from '../../lib/desktopDensity.js'
import { createContext, useCallback, useEffect, useRef, useState } from 'react'
import { committedCustomizationPrefs, customizationPrefs } from '../../lib/customizationPrefs.js'

// The one shared desktop sidebar width, for sidebars drawn inside the shell's
// content (a project's), so they resize together with the Möbius sidebar.
// Null outside the shell or when there is no persistent desktop sidebar.
export const DesktopSidebarContext = createContext(null)

export const DESKTOP_SIDEBAR_QUERY = DESKTOP_DENSITY_MEDIA
export const DESKTOP_SIDEBAR_STORAGE_KEY = 'mobius:desktop-sidebar-open:v1'
// Desktop sizes are whole on-screen px at the 0.9 desktop density (see
// scripts/postcss-desktop-density.mjs). v1 widths were saved in the old
// zoomed layout space, so a v1 value is read once at its on-screen size.
export const DESKTOP_SIDEBAR_WIDTH_STORAGE_KEY = 'mobius:desktop-sidebar-width:v2'
const LEGACY_ZOOMED_WIDTH_STORAGE_KEY = 'mobius:desktop-sidebar-width:v1'
export const DESKTOP_SIDEBAR_DEFAULT_WIDTH = 324
export const DESKTOP_SIDEBAR_MIN_WIDTH = 216
export const DESKTOP_SIDEBAR_MAX_WIDTH = 504
export const DESKTOP_RAIL_WIDTH = 52

export function clampDesktopSidebarWidth(width) {
  const numericWidth = Number(width)
  if (!Number.isFinite(numericWidth)) return DESKTOP_SIDEBAR_DEFAULT_WIDTH
  return Math.min(
    DESKTOP_SIDEBAR_MAX_WIDTH,
    Math.max(DESKTOP_SIDEBAR_MIN_WIDTH, Math.round(numericWidth)),
  )
}

/**
 * Project the content width for one desktop-sidebar open/close toggle.
 *
 * Shell uses this before dispatching the sidebar preference update so
 * React receives the CSS reservation and the pane geometry in one render. The
 * current content measurement is live DOM truth; adding back the current
 * reservation recovers the shell width without duplicating viewport math.
 */
export function desktopContentWidthAfterSidebarToggle(currentContentWidth, {
  currentReserved = false,
  nextReserved = false,
  sidebarWidth = DESKTOP_SIDEBAR_DEFAULT_WIDTH,
  railWidth = DESKTOP_RAIL_WIDTH,
} = {}) {
  const measured = Number(currentContentWidth)
  const contentWidth = Number.isFinite(measured) ? Math.max(0, measured) : 0
  const width = clampDesktopSidebarWidth(sidebarWidth)
  // The closed sidebar keeps the rail, or nothing when Customization hides it.
  const currentReservation = currentReserved ? width : railWidth
  const nextReservation = nextReserved ? width : railWidth
  const shellWidth = contentWidth
    + currentReservation
  const projected = shellWidth
    - nextReservation
  return Math.max(0, Math.round(projected))
}

export function readDesktopSidebarOpen(storage) {
  try {
    return storage?.getItem(DESKTOP_SIDEBAR_STORAGE_KEY) !== 'false'
  } catch {
    return true
  }
}

export function writeDesktopSidebarOpen(storage, open) {
  try {
    storage?.setItem(DESKTOP_SIDEBAR_STORAGE_KEY, String(Boolean(open)))
  } catch {
    // Private browsing and disabled storage keep the in-memory preference.
  }
}

export function readDesktopSidebarWidth(storage) {
  try {
    const stored = storage?.getItem(DESKTOP_SIDEBAR_WIDTH_STORAGE_KEY)
    if (stored != null && stored !== '') return clampDesktopSidebarWidth(stored)
    const legacy = Number(storage?.getItem(LEGACY_ZOOMED_WIDTH_STORAGE_KEY))
    if (legacy > 0) {
      const width = clampDesktopSidebarWidth(legacy * DESKTOP_DENSITY)
      writeDesktopSidebarWidth(storage, width)
      storage?.removeItem?.(LEGACY_ZOOMED_WIDTH_STORAGE_KEY)
      return width
    }
    return DESKTOP_SIDEBAR_DEFAULT_WIDTH
  } catch {
    return DESKTOP_SIDEBAR_DEFAULT_WIDTH
  }
}

export function writeDesktopSidebarWidth(storage, width) {
  try {
    storage?.setItem(
      DESKTOP_SIDEBAR_WIDTH_STORAGE_KEY,
      String(clampDesktopSidebarWidth(width)),
    )
  } catch {
    // Private browsing and disabled storage keep the in-memory preference.
  }
}

function desktopQueryMatches() {
  return typeof window !== 'undefined'
    && Boolean(window.matchMedia?.(DESKTOP_SIDEBAR_QUERY).matches)
}

/**
 * Desktop navigation is ordinary layout state, deliberately separate from the
 * mobile drawer's history-backed virtual route in useNavigation.
 */
export default function useDesktopSidebar(storage = globalThis.localStorage) {
  const [desktop, setDesktop] = useState(desktopQueryMatches)
  // Settings → Customization: any sidebar choice but "shown" starts closed
  // (as icons, hidden or auto-hide); the owner can still open it.
  //
  // `follow` tracks the sidebar choice painted now and the owner's own
  // open/closed state under the SAVED choice (`anchor`), kept apart from what
  // a choice applies on startup or on save: a preview shows what its choice
  // would, and Cancel (back to the saved choice) puts the anchor back, so a
  // sidebar the owner opened under Icons is open again after Hidden → Cancel.
  const follow = useRef(null)
  if (!follow.current) {
    const value = readDesktopSidebarOpen(storage) && customizationPrefs().sidebar === 'shown'
    follow.current = {
      painted: customizationPrefs().sidebar,
      anchor: { pref: committedCustomizationPrefs().sidebar, open: value },
      open: value,
    }
  }
  const [open, setOpenState] = useState(follow.current.open)
  const show = useCallback((value) => {
    follow.current.open = value
    setOpenState(value)
  }, [])
  const [width, setWidthState] = useState(() => readDesktopSidebarWidth(storage))

  useEffect(() => {
    const query = window.matchMedia?.(DESKTOP_SIDEBAR_QUERY)
    if (!query) return undefined
    const update = () => setDesktop(query.matches)
    update()
    query.addEventListener('change', update)
    return () => query.removeEventListener('change', update)
  }, [])

  const setOpen = useCallback((nextOpen) => {
    const value = Boolean(nextOpen)
    show(value)
    writeDesktopSidebarOpen(storage, value)
    // Under the saved choice this is the state Cancel returns to; during a
    // preview of another choice it is not, so Cancel still restores the
    // state from before the preview.
    const state = follow.current
    if (state.painted === state.anchor.pref) state.anchor = { pref: state.anchor.pref, open: value }
  }, [storage, show])

  // A Customization sidebar choice changes what is shown, never what is
  // remembered: `pref` is the choice painted now, `committed` the saved one
  // (they differ only during a preview). Back on the saved choice the owner's
  // own state returns; any other choice folds the sidebar, except "shown",
  // which brings back the remembered open/closed state. A newly saved choice
  // (Save, Reset, an edit elsewhere) becomes the anchor with what is shown.
  const followPref = useCallback((pref, committed = pref) => {
    const state = follow.current
    if (pref !== state.painted) {
      state.painted = pref
      if (pref === state.anchor.pref) show(state.anchor.open)
      else show(pref === 'shown' ? readDesktopSidebarOpen(storage) : false)
    }
    if (committed !== state.anchor.pref) state.anchor = { pref: committed, open: state.open }
  }, [storage, show])

  const setWidth = useCallback((nextWidth) => {
    const value = clampDesktopSidebarWidth(nextWidth)
    setWidthState(value)
    writeDesktopSidebarWidth(storage, value)
  }, [storage])

  return { desktop, open, setOpen, followPref, width, setWidth }
}
