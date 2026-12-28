/* Floating controls that step back while the owner is only looking. */
import { useEffect, useState } from 'react'

const IDLE_AFTER_MS = 2400
const ACTIVITY = ['pointermove', 'pointerdown', 'wheel', 'keydown', 'scroll']

/** True once nothing has happened inside `ref` for a moment. */
export default function useIdleControls(ref) {
  const [idle, setIdle] = useState(false)
  useEffect(() => {
    const element = ref.current
    if (!element) return undefined
    let timer
    const wake = () => {
      setIdle(false)
      clearTimeout(timer)
      timer = setTimeout(() => setIdle(true), IDLE_AFTER_MS)
    }
    const options = { passive: true, capture: true }
    ACTIVITY.forEach(type => element.addEventListener(type, wake, options))
    wake()
    // Faded controls let a tap through to what is under them. That tap brings
    // them back before its click lands, so a click on them counts only when its
    // press began there too.
    let beganOutside = false
    const press = event => {
      beganOutside = event.type === 'pointerdown' && !event.target.closest('.file-controls')
    }
    const click = event => {
      if (beganOutside && event.target.closest('.file-controls')) event.stopPropagation()
      beganOutside = false
    }
    const PRESS = ['pointerdown', 'pointercancel']
    PRESS.forEach(type => element.addEventListener(type, press, options))
    element.addEventListener('click', click, true)
    return () => {
      clearTimeout(timer)
      ACTIVITY.forEach(type => element.removeEventListener(type, wake, options))
      PRESS.forEach(type => element.removeEventListener(type, press, options))
      element.removeEventListener('click', click, true)
    }
  }, [ref])
  return idle
}
