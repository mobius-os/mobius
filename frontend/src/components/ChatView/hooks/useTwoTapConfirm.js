/* Two taps for a control that ends something: clearing a Goal, stopping a
   wait or a helper. The first tap arms it; a second tap inside the window
   acts. With no second tap it disarms by itself, so a stray tap never leaves
   a control one touch away from acting. Every such control uses this one
   window, so they all behave alike. */
import { useCallback, useEffect, useRef, useState } from 'react'

export const TWO_TAP_WINDOW_MS = 3000

/** `resetKey` names what the control acts on; a new one disarms it. */
export default function useTwoTapConfirm(onConfirm, { resetKey } = {}) {
  const [armed, setArmed] = useState(false)
  const confirmRef = useRef(onConfirm)
  confirmRef.current = onConfirm
  useEffect(() => {
    if (!armed) return undefined
    const timer = setTimeout(() => setArmed(false), TWO_TAP_WINDOW_MS)
    return () => clearTimeout(timer)
  }, [armed])
  useEffect(() => { setArmed(false) }, [resetKey])
  const tap = useCallback(() => {
    if (!armed) {
      setArmed(true)
      return
    }
    setArmed(false)
    confirmRef.current?.()
  }, [armed])
  return { armed, tap }
}
