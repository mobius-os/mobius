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
    return () => {
      clearTimeout(timer)
      ACTIVITY.forEach(type => element.removeEventListener(type, wake, options))
    }
  }, [ref])
  return idle
}
