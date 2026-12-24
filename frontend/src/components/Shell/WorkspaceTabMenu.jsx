import * as tabModel from './tabModel.js'

// The tab menu's items: close actions scoped to the tab's own pane, offered
// only when they would close something, plus the Projects action for an app or
// artifact tab. useTabMenu owns its state, placement and keyboard handling.
export default function WorkspaceTabMenu({
  menu, menuRef, pane, projectAction, onKeyDown, onClose,
  onCloseTab, dispatchWorkspace, onOpenProject, onAddSource,
}) {
  const menuTabIndex = pane?.tabs.findIndex(
    tab => tabModel.tabKey(tab) === menu.tabKey,
  ) ?? -1
  const hasSiblingTabs = Boolean(pane && pane.tabs.length > 1)
  const hasTabsToLeft = Boolean(
    pane && menuTabIndex > 0,
  )
  const hasTabsToRight = Boolean(
    pane && menuTabIndex >= 0 && menuTabIndex < pane.tabs.length - 1,
  )
  return (
    <div className="workspace__menu-layer">
      <div
        ref={menuRef}
        className="workspace__menu"
        role="menu"
        aria-label="Tab actions"
        style={{
          '--workspace-menu-x': `${menu.x}px`,
          '--workspace-menu-y': `${menu.y}px`,
        }}
        onKeyDown={onKeyDown}
      >
        <div className="workspace__menu-items">
          {projectAction && <button type="button" role="menuitem" className="workspace__menu-item" onClick={() => {
            if (projectAction.project) onOpenProject(projectAction.project)
            else void onAddSource(projectAction.source)
            onClose()
          }}>{projectAction.label}</button>}

          <button
            type="button"
            role="menuitem"
            className="workspace__menu-item"
            onClick={() => {
              onCloseTab(menu.tab)
              onClose()
            }}
          >
            Close tab
          </button>
          {hasSiblingTabs && (
            <button
              type="button"
              role="menuitem"
              className="workspace__menu-item"
              onClick={() => {
                dispatchWorkspace({
                  type: 'CLOSE_OTHER_TABS',
                  tabKey: menu.tabKey,
                })
                onClose()
              }}
            >
              Close all other tabs
            </button>
          )}
          {hasTabsToLeft && (
            <button
              type="button"
              role="menuitem"
              className="workspace__menu-item"
              onClick={() => {
                dispatchWorkspace({
                  type: 'CLOSE_TABS_TO_LEFT',
                  tabKey: menu.tabKey,
                })
                onClose()
              }}
            >
              Close tabs to the left
            </button>
          )}
          {hasTabsToRight && (
            <button
              type="button"
              role="menuitem"
              className="workspace__menu-item"
              onClick={() => {
                dispatchWorkspace({
                  type: 'CLOSE_TABS_TO_RIGHT',
                  tabKey: menu.tabKey,
                })
                onClose()
              }}
            >
              Close tabs to the right
            </button>
          )}
        </div>
      </div>
    </div>
  )
}
