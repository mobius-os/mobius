/* Keep the full-screen shell inside the actually visible mobile viewport. */

import { useLayoutEffect } from 'react'
import { guardPagePan } from './pagePanGuard.js'
import {
  captureLayoutSpace,
  clientLengthToLayout,
} from '../../lib/layoutSpace.js'

// Ignore small browser-bar changes; a software keyboard consumes much more.
const MIN_KEYBOARD_INSET = 80

function clearShellFrame(root) {
  root.style.removeProperty('top')
  root.style.removeProperty('bottom')
  root.style.removeProperty('height')
  root.style.removeProperty('--shell-bottom-inset')
}

/**
 * Fit the shell to a keyboard-shrunken visual viewport. Removing the previous
 * inline frame first makes the shell's own CSS layout the only baseline, so a
 * browser cannot poison the next opening with a stale window-height reading.
 */
export function fitShellToVisualViewport(root, viewport) {
  if (!root) return false
  clearShellFrame(root)

  const space = captureLayoutSpace(root)
  const visibleClientHeight = Number(viewport?.height)
  if (!(visibleClientHeight > 0)) return false
  const visibleHeight = clientLengthToLayout(visibleClientHeight, space)
  const layoutHeight = space.height
  const coveredHeight = layoutHeight - visibleHeight
  if (coveredHeight < clientLengthToLayout(MIN_KEYBOARD_INSET, space)) return false

  const visibleTop = Math.min(
    coveredHeight,
    Math.max(0, clientLengthToLayout(Number(viewport.offsetTop) || 0, space)),
  )
  root.style.setProperty('top', `${visibleTop}px`)
  root.style.setProperty('bottom', 'auto')
  root.style.setProperty('height', `${visibleHeight}px`)
  // The keyboard covers the Home indicator, so the chat composer and an app
  // frame rest directly on it (UIKit's keyboardLayoutGuide behaves the same).
  // Only this fitted, keyboard-open frame zeroes the inset; otherwise both fall
  // back to the device's bottom safe area.
  root.style.setProperty('--shell-bottom-inset', '0px')
  return true
}

/**
 * Keep the shell inside the visible viewport until the returned cleanup runs.
 *
 * To reveal a focused field, iOS pans the whole page by up to the keyboard's
 * height. Following that pan with `top` keeps the shell in view, but the page's
 * bottom edge still travels behind the translucent keyboard and leaves black
 * where the page ends. Everything in `content` is already refitted above the
 * keyboard, so there the pan reveals nothing: it is undone, and a drag may not
 * start another. A field anywhere else (search, a window dialog) can still need
 * the pan, so there it stays.
 */
export function keepShellInVisualViewport({ root, getContent, win = window }) {
  const viewport = win.visualViewport
  let frameRequest = 0
  let touching = false
  let releasePan = null

  const typingInContent = () => {
    const field = win.document.activeElement
    // Touches inside an app's frame never reach this page, so a pan there can't
    // be refused, and undoing it mid-drag would shake the screen.
    return field?.tagName !== 'IFRAME' && !!getContent()?.contains(field)
  }
  const holdPage = held => {
    if (held === !!releasePan) return
    if (held) releasePan = guardPagePan({ win, shouldGuard: typingInContent })
    else { releasePan(); releasePan = null }
  }
  const apply = () => {
    frameRequest = 0
    // A pinch-zoomed page pans on purpose.
    const keyboardUp = fitShellToVisualViewport(root, viewport) && !(viewport.scale > 1.01)
    holdPage(keyboardUp)
    // Moving the page under a finger would fight the drag; touchend settles it.
    if (keyboardUp && !touching && viewport.offsetTop > 0 && typingInContent()) win.scrollTo(0, 0)
  }
  const applySoon = () => {
    if (!frameRequest) frameRequest = win.requestAnimationFrame(apply)
  }
  const trackTouch = event => {
    touching = event.touches.length > 0
    if (!touching && viewport.offsetTop > 0) applySoon()
  }

  const touchOptions = { capture: true, passive: true }
  const listeners = [
    [viewport, 'resize', applySoon],
    [viewport, 'scroll', applySoon],
    [win, 'resize', applySoon],
    [win, 'pageshow', applySoon],
    [win, 'touchstart', trackTouch, touchOptions],
    [win, 'touchend', trackTouch, touchOptions],
    [win, 'touchcancel', trackTouch, touchOptions],
  ]

  listeners.forEach(([target, ...args]) => target.addEventListener(...args))
  apply()
  return () => {
    if (frameRequest) win.cancelAnimationFrame(frameRequest)
    listeners.forEach(([target, ...args]) => target.removeEventListener(...args))
    holdPage(false)
    clearShellFrame(root)
  }
}

export default function useShellVisualViewport(rootRef, contentRef) {
  useLayoutEffect(() => {
    const root = rootRef.current
    if (!window.visualViewport || !root) return undefined
    return keepShellInVisualViewport({ root, getContent: () => contentRef.current })
  }, [rootRef, contentRef])
}
