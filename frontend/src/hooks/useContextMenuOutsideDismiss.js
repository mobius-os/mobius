import { useEffect } from 'react'

// The click a swallowed mouse press still produces. Any newer press, which can
// only follow the old one's click, retires this first.
function swallowPressClick() {
  const stop = () => {
    window.removeEventListener('pointerdown', stop, true)
    window.removeEventListener('click', onClick, true)
  }
  const onClick = event => {
    // Keyboard and assistive activation report no click count.
    if (!event.detail) return
    stop()
    event.preventDefault()
    event.stopPropagation()
  }
  window.addEventListener('pointerdown', stop, true)
  window.addEventListener('click', onClick, true)
}

/**
 * Dismiss a menu on a press outside it. That press only closes the menu: what
 * is underneath never sees it. A `modeless` panel the owner works beside
 * instead lets the press reach its destination.
 *
 * Focus transfer covers presses entering an app iframe, whose pointer stream
 * never bubbles into the shell document.
 */
export default function useContextMenuOutsideDismiss({
  open,
  menuRef,
  onDismiss,
  modeless = false,
}) {
  useEffect(() => {
    if (!open) return undefined
    let active = true
    let lifting = false
    let sendsTouch = false

    function dismissFromOutsidePointer(event) {
      if (menuRef.current?.contains(event.target)) return
      // A secondary press goes on to open the menu of what it lands on.
      if (modeless || event.button > 0) { onDismiss(); return }
      event.stopPropagation()
      if (event.pointerType === 'mouse') {
        swallowPressClick()
        onDismiss()
      } else {
        lifting = true
        sendsTouch = false
      }
    }

    function noteTouch() {
      sendsTouch = true
    }

    // A pen on a computer sends no touch events: its lift is all there is, and
    // the click it makes is a mouse's.
    function finishPen() {
      if (!lifting || sendsTouch) return
      lifting = false
      swallowPressClick()
      onDismiss()
    }

    // A touch closes the menu as it lifts, while cancelling its touchend can
    // still keep the browser from turning it into a tap on whatever is there.
    function finishTouch(event) {
      if (!lifting) return
      lifting = false
      if (event.type === 'touchend') event.preventDefault()
      onDismiss()
    }

    function dismissFromFrameFocus() {
      // Browsers disagree about whether activeElement changes before or just
      // after the parent window's blur listener. Check at the microtask edge so
      // the iframe owns focus in either ordering without delaying its click.
      queueMicrotask(() => {
        if (active && document.activeElement?.tagName === 'IFRAME') onDismiss()
      })
    }

    // On window, so a menu's press is settled before any document listener
    // (the drag controller's, for one) can start something with it.
    window.addEventListener('pointerdown', dismissFromOutsidePointer, true)
    window.addEventListener('touchstart', noteTouch, { capture: true, passive: true })
    window.addEventListener('pointerup', finishPen, true)
    window.addEventListener('touchend', finishTouch, { capture: true, passive: false })
    window.addEventListener('pointercancel', finishTouch, true)
    window.addEventListener('blur', dismissFromFrameFocus, true)
    return () => {
      active = false
      window.removeEventListener('pointerdown', dismissFromOutsidePointer, true)
      window.removeEventListener('touchstart', noteTouch, true)
      window.removeEventListener('pointerup', finishPen, true)
      window.removeEventListener('touchend', finishTouch, true)
      window.removeEventListener('pointercancel', finishTouch, true)
      window.removeEventListener('blur', dismissFromFrameFocus, true)
    }
  }, [menuRef, modeless, onDismiss, open])
}
