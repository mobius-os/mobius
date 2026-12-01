import { useCallback, useEffect, useState } from 'react'

export const DESKTOP_SIDEBAR_QUERY = '(min-width: 1024px)'
export const DESKTOP_SIDEBAR_STORAGE_KEY = 'mobius:desktop-sidebar-open:v1'
// v2 widths are native CSS px. v1 widths were saved while the desktop shell
// ran at a root zoom of 0.9, so a v1 value is read once at its on-screen size.
export const DESKTOP_SIDEBAR_WIDTH_STORAGE_KEY = 'mobius:desktop-sidebar-width:v2'
const LEGACY_ZOOMED_WIDTH_STORAGE_KEY = 'mobius:desktop-sidebar-width:v1'
const LEGACY_ZOOM = 0.9
// 320 keeps a common 1280px desktop window wide enough (960px of content) for
// the wide pane tier with the sidebar open.
export const DESKTOP_SIDEBAR_DEFAULT_WIDTH = 320
export const DESKTOP_SIDEBAR_MIN_WIDTH = 240
export const DESKTOP_SIDEBAR_MAX_WIDTH = 560
export const DESKTOP_RAIL_WIDTH = 58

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
} = {}) {
  const measured = Number(currentContentWidth)
  const contentWidth = Number.isFinite(measured) ? Math.max(0, measured) : 0
  const width = clampDesktopSidebarWidth(sidebarWidth)
  const currentReservation = currentReserved ? width : DESKTOP_RAIL_WIDTH
  const nextReservation = nextReserved ? width : DESKTOP_RAIL_WIDTH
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
      const width = clampDesktopSidebarWidth(legacy * LEGACY_ZOOM)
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
  const [open, setOpenState] = useState(() => readDesktopSidebarOpen(storage))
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
    setOpenState(value)
    writeDesktopSidebarOpen(storage, value)
  }, [storage])

  const setWidth = useCallback((nextWidth) => {
    const value = clampDesktopSidebarWidth(nextWidth)
    setWidthState(value)
    writeDesktopSidebarWidth(storage, value)
  }, [storage])

  return { desktop, open, setOpen, width, setWidth }
}
