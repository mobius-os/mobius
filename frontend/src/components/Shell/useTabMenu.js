import { useCallback, useEffect, useLayoutEffect, useRef, useState } from 'react'
import useContextMenuOutsideDismiss from '../../hooks/useContextMenuOutsideDismiss.js'
import { projectQueries } from '../../hooks/queries.js'
import { placeContextMenu } from '../../lib/contextMenuGeometry.js'
import { captureLayoutSpace, clientPointToLayout } from '../../lib/layoutSpace.js'
import { projectSourceAction } from '../../lib/projectSourceAction.js'
import * as paneModel from './paneModel.js'
import * as tabModel from './tabModel.js'

// Tabs expose one compact browser-style close menu without adding permanent
// chrome: right-click or the keyboard menu key on desktop, and a stationary
// hold on touch. Movement after the touch hold still enters tab dragging. The
// same state drives both the single strip and tiled pane strips.
export default function useTabMenu({ workspace, workspaceStateRef, projects }) {
  const [tabMenu, setTabMenu] = useState(null)
  const tabMenuRef = useRef(null)
  const tabMenuReturnFocusRef = useRef(null)
  const openTabMenu = useCallback((event, tab, paneId) => {
    event.preventDefault()
    const owner = paneId || paneModel.paneOf(workspace, tabModel.tabKey(tab))?.id
    if (!owner) return
    const triggerRect = event.currentTarget.getBoundingClientRect()
    const keyboardPlacement = event.clientX === 0 && event.clientY === 0
    tabMenuReturnFocusRef.current = event.currentTarget
    setTabMenu({
      x: keyboardPlacement
        ? triggerRect.left + Math.min(triggerRect.width / 2, 28)
        : event.clientX,
      y: keyboardPlacement ? triggerRect.bottom : event.clientY,
      tab,
      tabKey: tabModel.tabKey(tab),
      paneId: owner,
    })
  }, [workspace])
  const openTabMenuAt = useCallback((x, y, tab, paneId) => {
    if (!tab) return
    const owner = paneId
      || paneModel.paneOf(workspaceStateRef.current.ws, tabModel.tabKey(tab))?.id
    if (!owner) return
    tabMenuReturnFocusRef.current = null
    setTabMenu({ x, y, tab, tabKey: tabModel.tabKey(tab), paneId: owner })
  // workspaceStateRef is useWorkspaceSession's stable ref.
  // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [])
  const closeTabMenu = useCallback((restoreFocus = true) => {
    setTabMenu(null)
    if (!restoreFocus) return
    const returnTarget = tabMenuReturnFocusRef.current
    queueMicrotask(() => returnTarget?.focus?.({ preventScroll: true }))
  }, [])
  const closeTabMenuFromOutside = useCallback(() => {
    closeTabMenu(false)
  }, [closeTabMenu])
  const tabImportSources = projectQueries.importSources.useQuery(Boolean(tabMenu && ['app', 'artifact'].includes(tabMenu.tab.kind)))
  const tabProjectAction = projectSourceAction(projects, tabImportSources.data, tabMenu?.tab?.kind, tabMenu?.tab?.id)

  useContextMenuOutsideDismiss({
    open: Boolean(tabMenu),
    menuRef: tabMenuRef,
    onDismiss: closeTabMenuFromOutside,
  })
  useLayoutEffect(() => {
    if (!tabMenu || !tabMenuRef.current) return
    const menu = tabMenuRef.current
    const root = document.documentElement
    const rootSpace = captureLayoutSpace(root)
    const position = placeContextMenu({
      point: clientPointToLayout({ x: tabMenu.x, y: tabMenu.y }, rootSpace),
      viewport: { width: rootSpace.width, height: rootSpace.height },
      menuSize: { width: menu.offsetWidth, height: menu.offsetHeight },
    })
    menu.style.setProperty('--workspace-menu-x', `${position.x}px`)
    menu.style.setProperty('--workspace-menu-y', `${position.y}px`)
    menu.dataset.positioned = 'true'
    if (!menu.contains(document.activeElement)) menu.querySelector('[role="menuitem"]')?.focus()
  }, [tabMenu, tabProjectAction?.label])
  const handleTabMenuKeyDown = useCallback((event) => {
    const items = [...(tabMenuRef.current?.querySelectorAll('[role="menuitem"]') || [])]
    if (items.length === 0) return
    const current = Math.max(0, items.indexOf(document.activeElement))
    let next = null
    if (event.key === 'ArrowDown') next = (current + 1) % items.length
    else if (event.key === 'ArrowUp') next = (current - 1 + items.length) % items.length
    else if (event.key === 'Home') next = 0
    else if (event.key === 'End') next = items.length - 1
    if (next == null) return
    event.preventDefault()
    items[next].focus()
  }, [])
  useEffect(() => {
    if (!tabMenu) return undefined
    const onKey = (event) => {
      if (event.key === 'Escape') closeTabMenu()
    }
    document.addEventListener('keydown', onKey, true)
    return () => document.removeEventListener('keydown', onKey, true)
  }, [closeTabMenu, tabMenu])

  return {
    tabMenu, tabMenuRef, tabProjectAction, openTabMenu, openTabMenuAt, closeTabMenu, handleTabMenuKeyDown,
  }
}
