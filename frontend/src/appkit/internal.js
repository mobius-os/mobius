/* Small helpers the @mobius/ui components share: class joining, stable ids,
   the stylesheet injection and focus handling. Not part of the public API. */
import { useEffect, useId, useLayoutEffect, useRef } from 'react'
import { KIT_CSS } from './styles.js'

export const VERSION = '1.4.0'

export function cx(...parts) {
  return parts.filter(Boolean).join(' ')
}

/* One <style id="mobius-ui"> per document, before the app's own styles so
   an app rule of equal weight still wins by coming later. */
export function ensureStyles(doc = typeof document === 'undefined' ? null : document) {
  if (!doc) return
  const existing = doc.getElementById('mobius-ui')
  // Same text, nothing to do; a newer kit in a frame that stayed open (live
  // swap after an apply) replaces the older rules in place.
  if (existing && existing.textContent === KIT_CSS) return
  const style = existing || doc.createElement('style')
  style.id = 'mobius-ui'
  style.dataset.version = VERSION
  style.textContent = KIT_CSS
  if (!existing) {
    const first = doc.head.querySelector('style:not(#mobius-theme), link[rel="stylesheet"]')
    doc.head.insertBefore(style, first ? first : null)
  }
}

export const useIsoLayoutEffect = typeof window === 'undefined' ? useEffect : useLayoutEffect

/* The newest props for a listener that outlives the render that added it. */
export function useLatest(value) {
  const ref = useRef(value)
  useIsoLayoutEffect(() => { ref.current = value })
  return ref
}

export function useStableId(given, prefix = 'm') {
  const auto = useId()
  return given || `${prefix}-${auto.replace(/:/g, '')}`
}

export const FOCUSABLE = [
  'a[href]', 'button:not([disabled])', 'input:not([disabled]):not([type="hidden"])',
  'select:not([disabled])', 'textarea:not([disabled])', '[tabindex]:not([tabindex="-1"])',
  'summary',
].join(',')

export function focusables(root) {
  if (!root) return []
  return [...root.querySelectorAll(FOCUSABLE)].filter((el) => !el.closest('[inert]') && el.getClientRects().length > 0)
}

/* Arrow keys move between items of a group: roving focus for tabs,
   segmented controls, menus and bottom navigation. orientation "both" is for
   radio groups, where all four arrows count. */
export function rovingKeyDown(event, items, { orientation = 'horizontal', loop = true, onMove } = {}) {
  // Alt, Ctrl and Cmd with an arrow belong to the browser (Back, line start).
  if (event.altKey || event.ctrlKey || event.metaKey) return false
  const next = []
  const prev = []
  if (orientation !== 'horizontal') { next.push('ArrowDown'); prev.push('ArrowUp') }
  if (orientation !== 'vertical') { next.push('ArrowRight'); prev.push('ArrowLeft') }
  const list = items.filter((el) => el && !el.disabled && el.getAttribute('aria-disabled') !== 'true')
  const index = list.indexOf(document.activeElement)
  let target = null
  if (next.includes(event.key)) target = list[index + 1] || (loop ? list[0] : null)
  else if (prev.includes(event.key)) target = list[index - 1] || (loop ? list[list.length - 1] : null)
  else if (event.key === 'Home') target = list[0]
  else if (event.key === 'End') target = list[list.length - 1]
  if (!target) return false
  event.preventDefault()
  target.focus()
  onMove?.(target)
  return true
}
