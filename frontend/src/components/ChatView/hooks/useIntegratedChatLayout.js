/* Dock the integrated chat preview only when its chat pane has room for both
   columns; otherwise it is a sheet over that pane. */
import { useLayoutEffect, useState } from 'react'

// Measured on the pane, not the window: a wide desktop can still hold a narrow
// workspace pane, which reads better as a sheet than as two cramped columns.
export const DOCK_MIN_HOST_WIDTH = 1000

export function integratedChatLayout(hostWidth) {
  return hostWidth >= DOCK_MIN_HOST_WIDTH ? 'dock' : 'sheet'
}

const layoutOf = host => integratedChatLayout(host?.clientWidth || 0)

// `host` is the pane element itself, so a replaced pane is observed in place
// of the old one.
export default function useIntegratedChatLayout(host) {
  const [layout, setLayout] = useState(() => layoutOf(host))
  useLayoutEffect(() => {
    if (!host) return undefined
    setLayout(layoutOf(host))
    if (typeof ResizeObserver === 'undefined') return undefined
    const observer = new ResizeObserver(() => setLayout(layoutOf(host)))
    observer.observe(host)
    return () => observer.disconnect()
  }, [host])
  return layout
}
