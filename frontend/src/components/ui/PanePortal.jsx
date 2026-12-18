/* Render children in the nearest pane host (PaneHost.jsx): a chat's own
   `.chat`, or the workspace pane it sits in, so a viewer opened inside a pane
   stays above that pane and never above its siblings. A page without panes
   (a shared project page) is its own single pane. */
import { createPortal } from 'react-dom'
import { useOverlayHost } from './PaneHost.jsx'

export default function PanePortal({ children }) {
  const { host } = useOverlayHost()
  return host ? createPortal(children, host) : null
}
