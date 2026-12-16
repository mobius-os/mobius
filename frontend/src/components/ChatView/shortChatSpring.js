// Visual feedback for a vertical touch drag when a phone transcript has no scroll travel.
import { INTERACTIVE_TARGET } from '../../lib/interactiveTarget.js'
import { nestedScrollRange } from './scroll/policy.js'

const DRAG_SLOP = 6
const MAX_PULL = 6

export function attachShortChatSpring(scrollEl) {
  const view = scrollEl.ownerDocument.defaultView
  const enabled = view.matchMedia('(max-width: 620px) and (prefers-reduced-motion: no-preference)')
  let start = null
  let pull = 0
  let returning = null

  const isShort = () => scrollEl.scrollTop === 0 && scrollEl.scrollHeight === scrollEl.clientHeight
  const isSelecting = () => {
    const selection = view.getSelection()
    return selection && !selection.isCollapsed && scrollEl.contains(selection.anchorNode)
  }
  const clearPaint = () => {
    scrollEl.style.removeProperty('translate')
    scrollEl.removeAttribute('data-short-chat-pull')
  }
  const clear = () => {
    start = null
    if (pull || returning) clearPaint()
    returning?.cancel()
    returning = null
    pull = 0
  }
  const release = () => {
    start = null
    if (!pull) return
    const animation = scrollEl.animate(
      [{ translate: `0 ${pull}px` }, { translate: '0 0' }],
      { duration: 180, easing: 'cubic-bezier(0.16, 1, 0.3, 1)' },
    )
    returning = animation
    animation.onfinish = () => {
      if (returning !== animation) return
      returning = null
      clearPaint()
    }
    pull = 0
    scrollEl.style.removeProperty('translate')
  }
  const onStart = (event) => {
    if (event.touches.length !== 1) {
      if (start) clear()
      return
    }
    if (!scrollEl.contains(event.target) || !enabled.matches || !isShort()
        || event.target.closest?.(INTERACTIVE_TARGET) || nestedScrollRange(event.target, scrollEl)) return
    clear()
    start = event.touches[0]
  }
  const onMove = (event) => {
    if (!start) return
    const finger = event.touches[0]
    if (event.touches.length !== 1 || finger.identifier !== start.identifier || !isShort() || isSelecting()) {
      clear()
      return
    }
    const dy = finger.clientY - start.clientY
    const dx = Math.abs(finger.clientX - start.clientX)
    if (!pull && dx > DRAG_SLOP && dx >= Math.abs(dy)) {
      clear()
      return
    }
    const drag = Math.max(0, Math.abs(dy) - DRAG_SLOP)
    if (!drag && !pull) return
    pull = Math.sign(dy) * MAX_PULL * drag / (drag + 28)
    // Move the existing scrollport as a layer, so its client/scroll heights
    // and all message positions relative to it stay in the scroll owner's space.
    if (pull) {
      scrollEl.setAttribute('data-short-chat-pull', '')
      scrollEl.style.translate = `0 ${pull}px`
    } else {
      clearPaint()
    }
  }

  const listeners = new AbortController()
  const passive = { passive: true, signal: listeners.signal }
  // Observers only: no preventDefault or touch-action changes, so scrolling,
  // selection and other native gestures still belong to the browser.
  view.addEventListener('touchstart', onStart, { ...passive, capture: true })
  scrollEl.addEventListener('touchmove', onMove, passive)
  scrollEl.addEventListener('touchend', release, passive)
  scrollEl.addEventListener('touchcancel', clear, passive)
  scrollEl.addEventListener('scroll', clear, passive)
  view.addEventListener('resize', clear, passive)
  view.addEventListener('blur', clear, passive)
  enabled.addEventListener('change', clear, passive)
  return () => {
    listeners.abort()
    clear()
  }
}
