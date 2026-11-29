/* Two taps for a control that ends something: clearing a Goal, stopping a
   wait or a helper. The first tap arms it; a second tap inside the window
   acts. With no second tap it disarms by itself, so a stray tap never leaves
   a control one touch away from acting. Every such control uses this one
   window, so they all behave alike.

   An arming belongs to one target: it holds only while `resetKey` is the key
   it was armed for, so a wait that fires into a follow-up, or a Goal that
   changes, is never confirmed by a tap meant for the old one. While the
   control has keyboard focus the window waits for the reader, and leaving it
   disarms. Focus from a tap or click (not :focus-visible) keeps the window,
   so touch behaves the same whether or not the button takes focus. */
import { useCallback, useEffect, useRef, useState } from 'react'

export const TWO_TAP_WINDOW_MS = 3000

// Keyboard focus is :focus-visible; a browser that cannot say is treated as
// keyboard, which only lengthens the window until focus leaves.
function keyboardFocus(event) {
  try {
    return event?.currentTarget?.matches?.(':focus-visible') ?? true
  } catch {
    return true
  }
}

/** `resetKey` names what the control acts on; a new one disarms it. */
export default function useTwoTapConfirm(onConfirm, { resetKey, disabled = false } = {}) {
  // The target an arming was made for, boxed so an undefined key still arms.
  const [armedFor, setArmedFor] = useState(null)
  const [focused, setFocused] = useState(false)
  const confirmRef = useRef(onConfirm)
  confirmRef.current = onConfirm
  // Derived, not synced: the render that brings a new target is already
  // disarmed, with no frame in which a tap could confirm it.
  const armed = !disabled && armedFor !== null && Object.is(armedFor.key, resetKey)
  // Drop a stale arming while rendering, so a key that comes back does not
  // re-arm. React re-renders at once; the next pass finds nothing to drop.
  if (armedFor !== null && !armed) setArmedFor(null)
  useEffect(() => {
    // A disabled button loses focus without a dependable blur.
    if (disabled) setFocused(false)
  }, [disabled])
  useEffect(() => {
    if (!armed || focused) return undefined
    const timer = setTimeout(() => setArmedFor(null), TWO_TAP_WINDOW_MS)
    return () => clearTimeout(timer)
  }, [armed, focused])
  const tap = useCallback(() => {
    if (!armed) {
      setArmedFor({ key: resetKey })
      return
    }
    setArmedFor(null)
    confirmRef.current?.()
  }, [armed, resetKey])
  const onFocus = useCallback(event => setFocused(keyboardFocus(event)), [])
  const onBlur = useCallback(() => {
    setFocused(false)
    setArmedFor(null)
  }, [])
  return { armed, tap, onFocus, onBlur }
}
