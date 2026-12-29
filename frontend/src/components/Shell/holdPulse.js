/* One vibration for a touch hold, at the moment the hold opens something.

   Android Chrome runs its own long press about half a second into any still
   touch, and vibrates when the page claims it. Cancelling its `contextmenu`
   event is a claim, so blocking the native menu costs a second, late pulse.
   Cancelling touchstart avoids that (the logo does), but would also stop a row
   from scrolling. Instead the long press lands on a target of ours that leaves
   the document while the event is being handled: with no document left to open
   a menu for, Chrome neither shows one nor vibrates. If a browser ever decides
   differently, the only cost is that late pulse again. */
import { HOLD_HAPTIC_ENTER_MS } from './logoHoldMachine.js'

const TARGET_ATTRIBUTE = 'data-hold-target'
// Two fingers can hold two items; the page stays in its hold state for both.
let activeHolds = 0

// The hold's own long press: nobody else may cancel this `contextmenu`.
export function isHoldLongPress(event) {
  return Boolean(event.target?.hasAttribute?.(TARGET_ATTRIBUTE))
}

// Vibrates once and takes over the rest of this press on `source`. The target
// sits inside `source` so a press that moves on still scrolls the list around
// it. Returns the function that ends the press.
export function pulseHold(source) {
  try { navigator.vibrate?.(HOLD_HAPTIC_ENTER_MS) } catch { /* unsupported */ }

  const target = document.createElement('span')
  target.setAttribute(TARGET_ATTRIBUTE, '')
  target.setAttribute('aria-hidden', 'true')
  target.addEventListener('contextmenu', event => {
    event.stopPropagation()
    document.implementation.createHTMLDocument('').adoptNode(target)
  })
  const previousPosition = source.style.position
  if (getComputedStyle(source).position === 'static') source.style.position = 'relative'
  source.append(target)
  // index.css keeps the menu opening under the finger, and icons, from being
  // hit instead of the target.
  activeHolds += 1
  document.documentElement.setAttribute('data-touch-hold', '')

  return () => {
    target.remove()
    source.style.position = previousPosition
    activeHolds -= 1
    if (!activeHolds) document.documentElement.removeAttribute('data-touch-hold')
  }
}
