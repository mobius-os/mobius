/* Drawer Apps card: every installed app as one row of icons that expands to show them all. */
import { memo, useCallback, useEffect, useLayoutEffect, useRef, useState } from 'react'
import { Grid } from '@openai/apps-sdk-ui/components/Icon'
import AppIcon from '../AppIcon.jsx'
import {
  ICON_STRIP_GAP as GAP, ICON_STRIP_TILE as TILE,
  IconStripToggle, updateIconStripEdges, useIconStripTooltip,
} from '../ui/IconStrip.jsx'
import useIconStripScroll from '../ui/useIconStripScroll.js'
import InlineRenameInput from './InlineRenameInput.jsx'
import useItemMenuGestures, { itemMenuPlacement } from './useItemMenuGestures.js'
import useHeldTouchPan from '../Shell/heldTouchPan.js'
import { drawerNameMaxLength } from './drawerRename.js'
import { appTileLabel, appTileMarker, isPrimaryChordClick, reconcileStripOrder, visibleStripCount } from './drawerInformationArchitecture.js'
import { dpx } from '../../lib/desktopDensity.js'
import { itemDisplayName } from '../../lib/itemDisplayName.js'

const STORAGE_KEY = 'mobius.drawer.appsExpanded'
const ORDER_KEY = 'mobius.drawer.appsOrder'
// visibleStripCount still needs the shared strip's private 40px cap; the
// actual row fades are written by updateIconStripEdges below.
const EDGE_FADE = 40
function readOrder() {
  try {
    const saved = JSON.parse(localStorage.getItem(ORDER_KEY) || 'null')
    return Array.isArray(saved) ? saved.map(String) : null
  } catch {
    return null
  }
}

function readExpanded() {
  try { return localStorage.getItem(STORAGE_KEY) === '1' } catch { return false }
}

// The gesture registry key for a strip tile. A pinned app also has a Pinned
// row under `app:<id>`, so the tile registers its own key and carries it as
// `data-drawer-key`; the drag key stays `app:<id>` so a drop opens the app.
export function stripTileGestureKey(appId) {
  return `apps-strip:${appId}`
}

// One app icon. Touch press-and-hold, mouse drag into the workspace, and the
// held click all belong to the shell's shared drag controller (the same one
// every sidebar row uses), found through `data-drag-key`. Right-click and the
// keyboard menu keys come from the shared item-menu gestures. Memoized: the row
// holds every installed app, and the drawer renders again each time it opens.
const DrawerAppTile = memo(function DrawerAppTile({
  app,
  active,
  needsYou,
  building,
  fresh,
  actions,
  drawerRowGesturesRef,
  onOpen,
  showTip,
  hideTip,
}) {
  const name = itemDisplayName('app', app.name)
  const buttonRef = useRef(null)
  useHeldTouchPan(buttonRef)
  function openMenuAt(point, trigger = buttonRef.current, { focusFirstAction = false } = {}) {
    actions?.openMenu({
      kind: 'app',
      id: app.id,
      surface: 'strip',
      placement: itemMenuPlacement(point, buttonRef.current),
      focusFirstAction,
      restoreFocusTarget: trigger,
    })
  }
  const { openItemMenu, openMenuFromKey, recordItemMenuPointer, beginSecondaryMenuPress } = useItemMenuGestures(openMenuAt)

  const gestureHandlerRef = useRef(null)
  gestureHandlerRef.current = {
    openMenu: point => openMenuAt(point, buttonRef.current),
    closeMenu: () => actions?.closeMenu({ restoreFocus: false }),
  }
  const gestureKey = stripTileGestureKey(app.id)
  useLayoutEffect(() => {
    const registry = drawerRowGesturesRef?.current
    if (!registry) return undefined
    registry.set(gestureKey, gestureHandlerRef)
    return () => {
      if (registry.get(gestureKey) === gestureHandlerRef) registry.delete(gestureKey)
    }
  }, [drawerRowGesturesRef, gestureKey])

  const marker = appTileMarker({ needsYou, fresh, building })
  return (
    <button
      ref={buttonRef}
      type="button"
      className={`icon-strip__tile${active ? ' icon-strip__tile--active' : ''}`}
      aria-label={appTileLabel(name, { needsYou, fresh, building })}
      aria-current={active ? 'page' : undefined}
      data-drag-key={`app:${app.id}`}
      data-drawer-key={gestureKey}
      onMouseEnter={(event) => showTip(event.currentTarget, name)}
      onMouseLeave={hideTip}
      onFocus={(event) => {
        if (event.currentTarget.matches(':focus-visible')) showTip(event.currentTarget, name)
      }}
      onBlur={hideTip}
      onPointerDown={(event) => {
        recordItemMenuPointer(event)
        beginSecondaryMenuPress(event)
      }}
      onClick={(event) => {
        if (isPrimaryChordClick(event)) {
          event.preventDefault()
          return
        }
        hideTip()
        onOpen(app)
      }}
      onContextMenu={openItemMenu}
      onKeyDown={openMenuFromKey}
    >
      <AppIcon item={app} label={name} className="icon-strip__icon" />
      {marker && <span className={`drawer__apps-card-dot drawer__apps-card-dot--${marker}`} aria-hidden="true" />}
    </button>
  )
})

export default function DrawerAppsStrip({
  apps: recentApps,
  activeAppId,
  ownerInputSet,
  keyWaitingSet = new Set(),
  streamingSet,
  newAppSet,
  onApp,
  actions,
  drawerRowGesturesRef,
  suppressReleaseClick,
  titleRef,
  appsViewActive,
  onOpenAll,
  renamingId,
  onLayoutChange,
}) {
  const [expanded, setExpanded] = useState(readExpanded)
  // How many icons show without scrolling; set by the width measurement below.
  const [visibleCount, setVisibleCount] = useState(5)
  const recentIds = recentApps.map(app => String(app.id))
  const recentKey = recentIds.join(',')
  const [order, setOrder] = useState(() => reconcileStripOrder(readOrder() || recentIds, recentIds, null, 0))
  const newestRef = useRef(recentIds[0] ?? null)
  useEffect(() => {
    const newest = recentIds[0] ?? null
    // The first load is not an open. An app opened elsewhere (another surface
    // or device) becomes the newest and is promoted here; a tap on the row
    // promotes directly in openApp.
    const promote = newestRef.current != null && newest !== newestRef.current ? newest : null
    newestRef.current = newest
    setOrder(current => {
      const next = reconcileStripOrder(current, recentIds, promote, visibleCount)
      return next.join(',') === current.join(',') ? current : next
    })
  // recentKey captures recentIds' content; visibleCount is read at change time.
  // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [recentKey])
  useEffect(() => {
    try { localStorage.setItem(ORDER_KEY, JSON.stringify(order)) } catch { /* private mode */ }
  }, [order])
  const byId = new Map(recentApps.map(app => [String(app.id), app]))
  const apps = order.map(id => byId.get(id)).filter(Boolean)
  const [perRow, setPerRow] = useState(6)
  const rowRef = useRef(null)
  // Use the shared strip edge writer; it follows the row's live scroll frame.
  const updateEdges = useCallback(() => {
    const row = rowRef.current
    if (!row) return
    updateIconStripEdges(row)
  }, [])
  const hasApps = apps.length > 0
  const sectionRef = useRef(null)
  const { showTip, hideTip, tooltip } = useIconStripTooltip(sectionRef, rowRef)

  const { rowProps, rollToStart } = useIconStripScroll(rowRef, {
    expanded, present: hasApps, inDrawer: true, suppressReleaseClick,
  })

  // Opening an app found by scrolling moves it to the front at once, and the
  // row rolls back to its start to show it there, once the reordered list has
  // rendered. An app already in view keeps its place.
  const openedAppRef = useRef(null)
  useLayoutEffect(() => {
    const opened = openedAppRef.current
    if (opened == null || String(apps[0]?.id) !== String(opened)) return
    openedAppRef.current = null
    rollToStart()
  })
  function openApp(app) {
    const id = String(app.id)
    if (!expanded && apps.findIndex(item => String(item.id) === id) >= visibleCount) {
      openedAppRef.current = id
      setOrder(current => reconcileStripOrder(current, recentIds, id, visibleCount))
    }
    onApp?.(app.id)
  }
  const openAppRef = useRef(openApp)
  useLayoutEffect(() => { openAppRef.current = openApp })
  const openTile = useCallback(app => openAppRef.current(app), [])

  useEffect(() => {
    try { localStorage.setItem(STORAGE_KEY, expanded ? '1' : '0') } catch { /* private mode */ }
  }, [expanded])

  // How many tiles fit on one line: the expanded grid's column count, and
  // whether the row overflows at all (which shows Show all).
  useLayoutEffect(() => {
    const row = rowRef.current
    const host = row?.parentElement
    if (!row || !host) return undefined
    const measure = () => {
      // TILE, GAP and the 4px side padding mirror Drawer.css: read them as
      // rendered (the whole-pixel desktop-density copy inside the dense shell),
      // so the fit maths agrees with what the row actually lays out. The row's
      // 4px side padding is not room for a tile.
      const tile = dpx(TILE, { even: true })
      const gap = dpx(GAP)
      const padding = dpx(4)
      const width = row.clientWidth
      setPerRow(Math.max(2, Math.floor((width - 2 * padding + gap) / (tile + gap))))
      // The collapsed row fills the sidebar and fades at an edge it can still
      // scroll past; tiles clear of that fade count as visible. A row whose
      // tiles already fit has no overflow and so no fade, so every tile is
      // visible and opening one never reorders an icon that was in plain view.
      setVisibleCount(visibleStripCount({
        width, tile, gap, padding, fade: dpx(EDGE_FADE), total: apps.length,
        // The expanded grid has different scrollWidth; derive its collapsed
        // excess from tile geometry until the collapsed row is rendered again.
        overflow: expanded ? undefined : row.scrollWidth - row.clientWidth,
      }))
      updateEdges()
    }
    measure()
    const observer = new ResizeObserver(measure)
    observer.observe(host)
    return () => observer.disconnect()
  }, [apps.length, expanded, updateEdges])

  // Any change to this card's height (expanding, the rename field, wrapping
  // to more grid rows on resize) moves the windowed Recents list below it, so
  // the drawer re-measures whenever the card's height actually changes. The
  // drawer hands over a new callback each time it opens or closes; measuring
  // again for that alone would force a layout inside that very commit.
  const onLayoutChangeRef = useRef(onLayoutChange)
  useLayoutEffect(() => { onLayoutChangeRef.current = onLayoutChange })
  useLayoutEffect(() => {
    const section = sectionRef.current
    if (!section) return undefined
    let height = section.offsetHeight
    onLayoutChangeRef.current?.()
    const observer = new ResizeObserver(() => {
      const next = section.offsetHeight
      if (next === height) return
      height = next
      onLayoutChangeRef.current?.()
    })
    observer.observe(section)
    return () => observer.disconnect()
  }, [])
  useLayoutEffect(() => { updateEdges() }, [expanded, apps.length, perRow, updateEdges])

  const renamingApp = renamingId != null
    ? apps.find(app => String(app.id) === String(renamingId))
    : null

  return (
    <section ref={sectionRef} className="drawer__apps-card" aria-labelledby="drawer-apps-label">
      <div className="icon-strip__header">
        <h2 id="drawer-apps-label" className="icon-strip__title">
          {/* The heading is the sidebar's way into the full Apps screen
              (search, every installed app, install and share). */}
          <button
            ref={titleRef}
            type="button"
            className="drawer__apps-card-open"
            aria-current={appsViewActive ? 'page' : undefined}
            aria-label={`Apps, ${apps.length} installed. Open all apps`}
            onClick={onOpenAll}
          >
            <Grid className="drawer__section-icon" width={16} height={16} aria-hidden="true" />
            <span className="drawer__apps-card-name">Apps<span className="icon-strip__count">{apps.length}</span></span>
          </button>
        </h2>
        {apps.length > perRow && (
          <IconStripToggle
            expanded={expanded}
            controls="drawer-installed-apps"
            itemsLabel="installed apps"
            onToggle={() => {
              hideTip()
              if (expanded) setExpanded(false)
              else rollToStart(() => setExpanded(true))
            }}
          />
        )}
      </div>
      {renamingApp && (
        <div key={renamingApp.id} className="drawer__apps-card-rename">
          <AppIcon item={renamingApp} label={itemDisplayName('app', renamingApp.name)} className="icon-strip__icon" />
          <InlineRenameInput
            className="drawer__rename-input"
            initialValue={renamingApp.name || ''}
            maxLength={drawerNameMaxLength('app')}
            ariaLabel="Rename app"
            onSubmit={next => actions?.submitRename('app', renamingApp.id, renamingApp.name, next)}
            onCancel={() => actions?.cancelRename()}
          />
        </div>
      )}
      {apps.length > 0 && <ul
        id="drawer-installed-apps"
        ref={rowRef}
        className={`icon-strip__grid icon-strip__grid--${expanded ? 'expanded' : 'row'}`}
        onScroll={expanded ? undefined : () => { hideTip(); updateEdges() }}
        data-drawer-hscroll={expanded ? undefined : ''}
        {...rowProps}
      >
        {apps.map(app => (
          <li key={app.id}>
            <DrawerAppTile
              app={app}
              active={activeAppId != null && Number(activeAppId) === Number(app.id)}
              needsYou={!!(app.chat_id && ownerInputSet.has(app.chat_id)) || keyWaitingSet.has(String(app.id))}
              building={!!(app.chat_id && streamingSet.has(app.chat_id))}
              fresh={newAppSet.has(Number(app.id))}
              actions={actions}
              drawerRowGesturesRef={drawerRowGesturesRef}
              onOpen={openTile}
              showTip={showTip}
              hideTip={hideTip}
            />
          </li>
        ))}
      </ul>}
      {tooltip}
    </section>
  )
}
