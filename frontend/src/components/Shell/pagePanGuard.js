/* Stop a finger drag from panning the whole page while the iOS keyboard is up.
 *
 * With the keyboard up, iOS lets the page pan by the keyboard's height even
 * when it has nothing to scroll, and a drag nothing else can use moves it
 * (WebKit bug 332417: `overflow: hidden` and `overscroll-behavior` don't help).
 * Correcting that pan from script shakes the screen until the finger lifts, so
 * the drag has to be refused before the browser starts it. */

// Below this a scroller has no real travel left (fractional layout, and the
// 1px a short transcript keeps to stay scrollable).
const MIN_TRAVEL = 1

// A finger wobbles by a pixel or two before a pull and during a tap. Deciding on
// that would refuse a pull the other way, or cancel the tap, so wait for a real
// drag. Keep it small: iOS starts its own pan after roughly 10px, and it can't be
// refused after that.
const DRAG_SLOP = 4

/** Whether anything from `target` up can scroll by a finger moving `dy`. */
function canScrollVertically(target, dy, win) {
  for (let el = target; el && el !== win.document.body; el = el.parentElement) {
    const travel = dy > 0
      ? el.scrollTop
      : el.scrollHeight - el.clientHeight - el.scrollTop
    if (travel > MIN_TRAVEL && /auto|scroll/.test(win.getComputedStyle(el).overflowY)) return true
  }
  return false
}

/** Selection handles and sliders are dragged too; those drags are not pans. */
function draggingControl(target, win) {
  if (target?.closest?.('input[type="range"]')) return true
  if (win.getSelection?.()?.isCollapsed === false) return true
  const field = win.document.activeElement
  return field?.selectionStart != null && field.selectionStart !== field.selectionEnd
}

/**
 * Refuse page pans until the returned cleanup runs. `shouldGuard()` is asked
 * per gesture. The touchmove listener has to be non-passive, which makes
 * scrolling wait for it, so install this only while the keyboard is up.
 */
export function guardPagePan({ win = window, shouldGuard }) {
  let start = null

  const onStart = event => {
    const touch = event.touches[0]
    start = event.touches.length === 1 && shouldGuard()
      ? { x: touch.clientX, y: touch.clientY, refused: false }
      : null
  }
  const onMove = event => {
    if (!start || !event.cancelable) return
    if (event.touches.length !== 1) { start = null; return }
    if (!start.refused) {
      const dx = event.touches[0].clientX - start.x
      const dy = event.touches[0].clientY - start.y
      // Sideways swipes keep their own handling until they turn vertical.
      if (Math.abs(dy) < DRAG_SLOP || Math.abs(dx) > Math.abs(dy)) return
      // Once a scroller has the drag it keeps it, edge bounce included. A long
      // press selects text after the touch began, so ask about that here too.
      if (draggingControl(event.target, win) || canScrollVertically(event.target, dy, win)) {
        start = null
        return
      }
      start.refused = true
    }
    event.preventDefault()
  }

  win.addEventListener('touchstart', onStart, { capture: true, passive: true })
  win.addEventListener('touchmove', onMove, { capture: true, passive: false })
  return () => {
    win.removeEventListener('touchstart', onStart, { capture: true })
    win.removeEventListener('touchmove', onMove, { capture: true })
  }
}
