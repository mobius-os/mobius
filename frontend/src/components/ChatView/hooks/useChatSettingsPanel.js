/* Loads the brain menu's settings panel, a separate chunk so it stays out of
 * the chat's first paint, before the owner opens the menu. */
import { useEffect, useState } from 'react'
import { idleChunk, whenIdle } from '../../../lib/idleChunk.js'

const panel = idleChunk(() => import('../ChatSettingsPanel.jsx'))

/**
 * The panel component, or null until its chunk has loaded, so the menu can
 * hold the panel's place with rows of the same size. A failed load leaves null
 * and is tried again when the menu next opens.
 */
export default function useChatSettingsPanel(open) {
  const [, setReady] = useState(!!panel.loaded())
  useEffect(() => {
    if (panel.loaded()) return
    const load = () => panel.load().then(() => setReady(true), () => {})
    if (open) load()
    else whenIdle(load)
  }, [open])
  return panel.loaded()
}
