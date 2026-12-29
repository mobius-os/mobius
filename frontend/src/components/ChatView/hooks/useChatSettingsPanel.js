/* Loads the brain menu's settings panel, a separate chunk so it stays out of
 * the chat's first paint, before the owner opens the menu. */
import { useEffect, useState } from 'react'

let loadedPanel = null

const loadPanel = () => import('../ChatSettingsPanel.jsx')
  .then(module => { loadedPanel = module.default })

// Safari has no idle callback.
const whenIdle = globalThis.requestIdleCallback ?? (callback => setTimeout(callback, 500))

/**
 * The panel component, or null until its chunk has loaded. React.lazy is not
 * used: it paints its fallback for a frame even when the chunk is already
 * here, and that frame is the flash this avoids. A failed load leaves null and
 * is tried again when the menu next opens.
 */
export default function useChatSettingsPanel(open) {
  const [, setReady] = useState(!!loadedPanel)
  useEffect(() => {
    if (loadedPanel) return
    const load = () => loadPanel().then(() => setReady(true), () => {})
    if (open) load()
    else whenIdle(load)
  }, [open])
  return loadedPanel
}
