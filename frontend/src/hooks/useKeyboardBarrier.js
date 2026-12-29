import { useLayoutEffect } from 'react'
import { holdInert, releaseInert } from './useDialogFocus.js'

const returnFocus = ({ target, relatedTarget }) => {
  if (relatedTarget?.isConnected) relatedTarget.focus({ preventScroll: true })
  else target.blur()
}

/* Keep the keyboard out of parts of the page that are covered or off screen.

   `inert` does this, but every element below inherits it, so setting it on a
   whole workspace restyles the whole page in the frame that should start an
   animation. Only the keyboard needs it here: the caller already keeps pointers
   and screen readers out. So it is set at the first Tab, before the browser
   looks for the next control, and someone who never presses Tab never pays.

   blockedElements: returns the elements to block. Keep it stable (useCallback);
     a new function starts a new phase and lifts the previous block.
   takeFocusBack: called with the focus event when focus lands inside a blocked
     element some other way (a late focus() call). By default focus returns to
     where it was. Keep it stable too. */
export default function useKeyboardBarrier(blockedElements, takeFocusBack = returnFocus) {
  useLayoutEffect(() => {
    let held = null
    const onKeyDown = event => {
      if (event.key !== 'Tab' || held) return
      held = blockedElements().filter(Boolean)
      held.forEach(holdInert)
    }
    const onFocusIn = event => {
      if (blockedElements().some(element => element?.contains(event.target))) takeFocusBack(event)
    }
    window.addEventListener('keydown', onKeyDown, true)
    window.addEventListener('focusin', onFocusIn)
    return () => {
      window.removeEventListener('keydown', onKeyDown, true)
      window.removeEventListener('focusin', onFocusIn)
      held?.forEach(releaseInert)
    }
  }, [blockedElements, takeFocusBack])
}
