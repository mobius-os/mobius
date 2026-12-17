/* Constant-size drawer windowing for the mixed Recent list. */

import { dpx } from '../../lib/desktopDensity.js'
import { customizationPrefs, onCustomizationPrefsChange } from '../../lib/customizationPrefs.js'

export const DRAWER_ROW_HEIGHT = 40
export const DRAWER_ROW_HEIGHT_TOUCH = 44
// Settings → Customization "Compact" (Drawer.css, fine pointer only).
export const DRAWER_ROW_HEIGHT_COMPACT = 34
export const DRAWER_ROW_TOUCH_QUERY = '(pointer: coarse)'
const touchRows = typeof matchMedia === 'function' ? matchMedia(DRAWER_ROW_TOUCH_QUERY) : null
// The on-screen row height: the CSS row is 40px (44px when the pointer is
// coarse), or its whole-pixel desktop density copy inside the dense shell
// (36px; the same rounding scales the touch 44px). Read live: the pointer
// type can change while the page is open. Spacers must match it exactly.
export const drawerRowHeight = () => dpx(
  touchRows?.matches ? DRAWER_ROW_HEIGHT_TOUCH
    : customizationPrefs().density === 'compact' ? DRAWER_ROW_HEIGHT_COMPACT
      : DRAWER_ROW_HEIGHT,
  { even: true },
)
/** Call `onChange` when the row height may have changed (pointer type or
 * density breakpoint). Returns the unsubscribe. */
export function onDrawerRowHeightChange(onChange) {
  const offDensity = onCustomizationPrefsChange(onChange)
  if (!touchRows?.addEventListener) return offDensity
  touchRows.addEventListener('change', onChange)
  return () => { touchRows.removeEventListener('change', onChange); offDensity() }
}
export const DRAWER_ROW_OVERSCAN = 8
export const DRAWER_INITIAL_WINDOW_ROWS = 48
// The chat list is paged; ask for more while this many loaded rows remain
// below the rendered window, so the next page lands before the owner gets there.
export const DRAWER_LOAD_AHEAD_ROWS = 24

function boundedTotal(total) {
  return Math.max(0, Number.isFinite(total) ? Math.floor(total) : 0)
}

export function initialDrawerRowWindow(total) {
  const count = boundedTotal(total)
  return { start: 0, end: Math.min(count, DRAWER_INITIAL_WINDOW_ROWS) }
}

/** Whether the rendered window is close enough to the loaded end to load more. */
export function drawerRowWindowNearsEnd(window, total) {
  return (window?.end ?? 0) >= boundedTotal(total) - DRAWER_LOAD_AHEAD_ROWS
}

export function clampDrawerRowWindow(window, total) {
  const count = boundedTotal(total)
  if (count === 0) return { start: 0, end: 0 }
  const width = Math.max(
    1,
    Number.isFinite(window?.end - window?.start)
      ? Math.floor(window.end - window.start)
      : DRAWER_INITIAL_WINDOW_ROWS,
  )
  const start = Math.min(
    Math.max(0, Math.floor(window?.start || 0)),
    Math.max(0, count - width),
  )
  return {
    start,
    end: Math.min(count, Math.max(start + 1, start + width)),
  }
}

/** Resolve the rows around the real scroll viewport, with fixed overscan above
 * and below. `sectionTop` is the Recent section's content-space Y inside the
 * drawer scroller; top and bottom spacers preserve the list's exact extent. */
export function drawerRowWindow({
  total,
  scrollTop,
  viewportHeight,
  sectionTop,
}) {
  const count = boundedTotal(total)
  if (count === 0) return { start: 0, end: 0 }
  const localTop = Math.max(0, (Number(scrollTop) || 0) - (Number(sectionTop) || 0))
  const visibleStart = Math.floor(localTop / drawerRowHeight())
  const viewportRows = Math.ceil(
    Math.max(drawerRowHeight(), Number(viewportHeight) || 0) / drawerRowHeight(),
  )
  // Move the React window in overscan-sized buckets instead of replacing one
  // row at every row boundary. The bucket still retains a full overscan band
  // around every viewport position it represents, but native momentum now gets
  // several uninterrupted frames between DOM swaps.
  const bucketStart = Math.floor(visibleStart / DRAWER_ROW_OVERSCAN)
    * DRAWER_ROW_OVERSCAN
  // The viewport may begin at the final row (and final fractional pixel) of the
  // bucket, so reserve the complete bucket width before the lower overscan.
  const bucketEnd = bucketStart + DRAWER_ROW_OVERSCAN + viewportRows
  return {
    start: Math.max(0, bucketStart - DRAWER_ROW_OVERSCAN),
    end: Math.min(
      count,
      bucketEnd + DRAWER_ROW_OVERSCAN,
    ),
  }
}

export function drawerRowWindowContaining(total, rowIndex, windowRows = DRAWER_INITIAL_WINDOW_ROWS) {
  const count = boundedTotal(total)
  if (!Number.isInteger(rowIndex) || rowIndex < 0 || rowIndex >= count) {
    return initialDrawerRowWindow(count)
  }
  const width = Math.max(1, Math.min(count, Math.floor(windowRows)))
  const before = Math.floor(width / 3)
  const start = Math.min(Math.max(0, rowIndex - before), Math.max(0, count - width))
  return { start, end: Math.min(count, start + width) }
}

/** Return the existing window when the row is already mounted or is not part
 * of Recents. Pinned rows deliberately have a Recent index of -1: preserving
 * object identity there prevents a layout effect from scheduling forever. */
export function drawerRowWindowForIndex(current, total, rowIndex) {
  const count = boundedTotal(total)
  if (!Number.isInteger(rowIndex) || rowIndex < 0 || rowIndex >= count) return current
  if (rowIndex >= current?.start && rowIndex < current?.end) return current
  return drawerRowWindowContaining(count, rowIndex)
}

export function drawerRowSpacerHeights(window, total) {
  const bounded = clampDrawerRowWindow(window, total)
  return {
    before: bounded.start * drawerRowHeight(),
    after: Math.max(0, boundedTotal(total) - bounded.end) * drawerRowHeight(),
  }
}

export function sameDrawerRowWindow(left, right) {
  return left?.start === right?.start && left?.end === right?.end
}

/** Minimum height for the lists section that keeps the viewport bottom
 * reachable after the list shrinks: the section's current `height` less the
 * content still `belowViewport`. Used when switching lists, and again on scroll
 * where it only shrinks; it resolves to 0 once the floor is no longer needed. */
export function drawerListMinHeight(height, belowViewport) {
  const floor = (Number(height) || 0) - (Number(belowViewport) || 0)
  return floor > 0 ? Math.ceil(floor) : 0
}
