/* The grip on a desktop sidebar's edge: drag, arrow keys or a double-click
   resize the one shared sidebar width (--desktop-sidebar-width on .shell), so
   the Möbius sidebar and a project's sidebar are always the same width. Drawn
   with the Möbius sidebar's own handle (Drawer.css .drawer__resize-handle). */
import { useRef } from 'react'
import { drawerWidthFromPointerDelta } from '../../lib/drawerLifecycle.js'
import { captureLayoutSpace, clientLengthToLayout } from '../../lib/layoutSpace.js'
import {
  clampDesktopSidebarWidth,
  DESKTOP_SIDEBAR_DEFAULT_WIDTH,
  DESKTOP_SIDEBAR_MAX_WIDTH,
  DESKTOP_SIDEBAR_MIN_WIDTH,
} from './useDesktopSidebar.js'

export default function SidebarResizeHandle({ width, onWidthChange, panelRef, resizingClass, label = 'Resize navigation drawer' }) {
  const resizeRef = useRef(null)

  function applyWidth(nextWidth) {
    const next = clampDesktopSidebarWidth(nextWidth)
    resizeRef.current.width = next
    panelRef.current?.closest('.shell')?.style.setProperty('--desktop-sidebar-width', `${next}px`)
  }

  function onPointerDown(e) {
    if (e.button !== 0) return
    e.preventDefault()
    e.stopPropagation()
    const panel = panelRef.current
    const panelRect = panel?.getBoundingClientRect()
    const handleRect = e.currentTarget.getBoundingClientRect()
    const handleCenter = handleRect.left + (handleRect.width / 2)
    const panelCenter = panelRect ? panelRect.left + (panelRect.width / 2) : handleCenter
    resizeRef.current = {
      pointerId: e.pointerId,
      startX: e.clientX,
      startWidth: clampDesktopSidebarWidth(width),
      edgeDirection: handleCenter < panelCenter ? -1 : 1,
      width: clampDesktopSidebarWidth(width),
      layoutSpace: captureLayoutSpace(panel || document.documentElement),
    }
    e.currentTarget.setPointerCapture(e.pointerId)
    panel?.classList.add(resizingClass)
  }

  function onPointerMove(e) {
    if (resizeRef.current?.pointerId !== e.pointerId) return
    const delta = clientLengthToLayout(e.clientX - resizeRef.current.startX, resizeRef.current.layoutSpace)
    applyWidth(drawerWidthFromPointerDelta({
      startWidth: resizeRef.current.startWidth,
      delta,
      edgeDirection: resizeRef.current.edgeDirection,
    }))
  }

  function finish(e) {
    if (resizeRef.current?.pointerId !== e.pointerId) return
    const next = resizeRef.current.width
    resizeRef.current = null
    panelRef.current?.classList.remove(resizingClass)
    if (e.currentTarget.hasPointerCapture(e.pointerId)) e.currentTarget.releasePointerCapture(e.pointerId)
    onWidthChange?.(next)
  }

  function onKeyDown(e) {
    let next = width
    const step = e.shiftKey ? 48 : 16
    if (e.key === 'ArrowLeft') next -= step
    else if (e.key === 'ArrowRight') next += step
    else if (e.key === 'Home') next = DESKTOP_SIDEBAR_MIN_WIDTH
    else if (e.key === 'End') next = DESKTOP_SIDEBAR_MAX_WIDTH
    else return
    e.preventDefault()
    onWidthChange?.(next)
  }

  return (
    <div
      className="drawer__resize-handle"
      role="separator"
      tabIndex={0}
      aria-label={label}
      aria-orientation="vertical"
      aria-valuemin={DESKTOP_SIDEBAR_MIN_WIDTH}
      aria-valuemax={DESKTOP_SIDEBAR_MAX_WIDTH}
      aria-valuenow={clampDesktopSidebarWidth(width)}
      title="Drag to resize navigation"
      onPointerDown={onPointerDown}
      onPointerMove={onPointerMove}
      onPointerUp={finish}
      onPointerCancel={finish}
      onLostPointerCapture={finish}
      onKeyDown={onKeyDown}
      onDoubleClick={() => onWidthChange?.(DESKTOP_SIDEBAR_DEFAULT_WIDTH)}
    >
      <span className="drawer__resize-grip" aria-hidden="true" />
    </div>
  )
}
