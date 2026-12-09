/* Drawer Apps card: every installed app as one row of icons that expands to show them all. */
import { useCallback, useEffect, useLayoutEffect, useRef, useState } from 'react'
import { Grid } from '@openai/apps-sdk-ui/components/Icon'
import AppIcon from '../AppIcon.jsx'
import {
  ICON_STRIP_GAP as GAP, ICON_STRIP_TILE as TILE,
  IconStripToggle, updateIconStripEdges, useIconStripTooltip,
} from '../ui/IconStrip.jsx'
import InlineRenameInput from './InlineRenameInput.jsx'
import useItemMenuGestures, { itemMenuPlacement } from './useItemMenuGestures.js'
import { drawerNameMaxLength } from './drawerRename.js'
import { appTileLabel, appTileMarker, isPrimaryChordClick, mouseDragWentStale, reconcileStripOrder, visibleStripCount, wheelRowScrollDelta } from './drawerInformationArchitecture.js'
import { PRESS_DRAG_HOLD_MS, drawerRowMoveIntent } from '../Shell/dragController.js'
import { dpx } from '../../lib/desktopDensity.js'
import { itemDisplayName } from '../../lib/itemDisplayName.js'

const STORAGE_KEY = 'mobius.drawer.appsExpanded'
const ORDER_KEY = 'mobius.drawer.appsOrder'
// visibleStripCount still needs the shared strip's private 40px cap; the
// actual row fades are written by updateIconStripEdges below.
const EDGE_FADE = 40
// A wheel glide closes about 63% of its remaining distance every this many ms.
// It eases toward a target that later notches move, so it never restarts.
const WHEEL_EASE_MS = 60
// Wheel deltas below this are a trackpad's continuous stream: applied at once.
const WHEEL_STREAM_PX = 30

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

// Every way out of a row gesture must also retire its window release watch.
// A vertical move abandons the gesture before its eventual pointerup arrives.
export function endRowDragSession(dragRef, detachRelease, pointerId) {
  const drag = dragRef.current
  if (!drag || drag.id !== pointerId) return null
  dragRef.current = null
  detachRelease()
  return drag
}

export function abandonStaleMouseRowDrag(dragRef, detachRelease, row, pointerId, suppressReleaseClick) {
  const drag = endRowDragSession(dragRef, detachRelease, pointerId)
  if (!drag?.moving) return
  // A second button can keep capture alive after primary lifts. This is not a
  // pointerup, so neither the browser's capture cleanup nor our glide runs.
  try { row.releasePointerCapture?.(pointerId) } catch { /* capture optional */ }
  suppressReleaseClick?.('mouse')
}

// Read the shell's mouse decision only until this row has won a pan. Direction
// changes after that point cannot transfer the gesture to workspace dragging.
export function mouseRowMoveIntent(drag, dx, dy, row) {
  return drag.moving ? 'yield' : drawerRowMoveIntent(dx, dy, { strip: true, stripScroll: row })
}

export function workspaceOwnsMouseRowGesture(drag, pointerId) {
  return !drag.moving && !!drag.source?.hasPointerCapture?.(pointerId)
}

export function rowReleaseVelocity(drag, now, pointerType) {
  return pointerType === 'mouse' && now - drag.lastT > 80 ? 0 : -drag.velocity * 16
}

// One app icon. Touch press-and-hold, mouse drag into the workspace, and the
// held click all belong to the shell's shared drag controller (the same one
// every sidebar row uses), found through `data-drag-key`. Right-click and the
// keyboard menu keys come from the shared item-menu gestures.
function DrawerAppTile({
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
}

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

  // Finger or mouse drag for the collapsed row. iOS Safari will not natively
  // pan a sideways scroller inside the drawer (whose own touch handling
  // reserves horizontal swipes), and a mouse never pans one, so the row
  // follows the pointer itself and glides on release. Where the browser does
  // take over natively it sends pointercancel and this stands down. Movement
  // mostly up or down, or a touch held past the shared drag stage, belongs to
  // the drag controller (lift into the workspace, or the menu), so the row
  // only pans a sideways move (for a touch, one that starts before the hold).
  const dragRef = useRef(null)
  const glideRef = useRef(0)
  // An in-flight wheel glide: where it is heading and where it is now.
  const wheelGlideRef = useRef(null)
  // A pending mouse pan captures the pointer only once it actually moves, so
  // until then a button lifted anywhere on the page — most often off the row —
  // never reaches the row's own pointerup. These window listeners end such a
  // session wherever the release lands, so a stale drag can never survive to
  // scroll the row on the next buttonless hover. Torn down as the session ends.
  const releaseWatchRef = useRef(null)
  function detachRelease() {
    releaseWatchRef.current?.()
    releaseWatchRef.current = null
  }
  function watchRelease() {
    if (releaseWatchRef.current || typeof window === 'undefined') return
    const end = event => onRowPointerEnd(event)
    // A non-captured press can leave the row before its bubble move runs.
    // Observe that move too: once it cancels at an edge, returning to the
    // press point must not turn the release back into a click.
    const move = event => {
      // Row-targeted moves already passed through its own handler. Only an
      // uncaptured move outside the row needs this window fallback.
      if (!rowRef.current?.contains?.(event.target)) onRowPointerMove(event)
    }
    window.addEventListener('pointermove', move)
    window.addEventListener('pointerup', end)
    window.addEventListener('pointercancel', end)
    releaseWatchRef.current = () => {
      window.removeEventListener('pointermove', move)
      window.removeEventListener('pointerup', end)
      window.removeEventListener('pointercancel', end)
    }
  }
  function stopGlide() {
    cancelAnimationFrame(glideRef.current)
    glideRef.current = 0
    wheelGlideRef.current = null
  }
  function onRowPointerDown(event) {
    if (expanded || (event.pointerType === 'mouse' && event.button !== 0)) return
    const row = rowRef.current
    if (!row) return
    stopGlide()
    detachRelease()
    dragRef.current = {
      id: event.pointerId,
      pointerType: event.pointerType,
      x: event.clientX,
      y: event.clientY,
      source: event.target.closest?.('[data-drag-key]'),
      downAt: performance.now(),
      left: row.scrollLeft,
      moving: false,
      lastX: event.clientX,
      lastT: performance.now(),
      velocity: 0,
    }
    if (event.pointerType === 'mouse') watchRelease()
  }
  function onRowPointerMove(event) {
    const drag = dragRef.current
    const row = rowRef.current
    if (!drag || !row || event.pointerId !== drag.id) return
    // A sideways move past a non-pannable edge is still a drag, not a tap.
    // Keep its release watch until pointerup so that release owns the click,
    // even though neither the row nor the workspace owns any scrolling.
    if (drag.cancelled) return
    // Primary can lift while secondary stays held, even after capture. Retire
    // that pan without scrolling or gliding; a possible click is still ours.
    if (mouseDragWentStale(drag, event)) {
      abandonStaleMouseRowDrag(dragRef, detachRelease, row, event.pointerId, suppressReleaseClick)
      return
    }
    // The first lift may have left the row before its bubble handler saw that
    // move. The shell still captures the tile, so a later sideways move is
    // retargeted here; that existing capture is the workspace's ownership
    // signal, not an invitation for the row to take capture back.
    if (event.pointerType === 'mouse' && workspaceOwnsMouseRowGesture(drag, event.pointerId)) {
      endRowDragSession(dragRef, detachRelease, event.pointerId)
      return
    }
    const dx = event.clientX - drag.x
    const dy = event.clientY - drag.y
    // The shell's capture-phase move and this row must agree on the first
    // owner. A row pan remains row-owned even if the pointer later turns.
    const mouseIntent = event.pointerType === 'mouse' ? mouseRowMoveIntent(drag, dx, dy, row) : null
    if (mouseIntent === 'cancel') {
      drag.cancelled = true
      return
    }
    if (mouseIntent === 'workspace') {
      endRowDragSession(dragRef, detachRelease, event.pointerId)
      return
    }
    if (!drag.moving) {
      if (event.pointerType === 'mouse') {
        if (mouseIntent === 'pending') return
      } else if (Math.abs(dx) < 6 || Math.abs(dx) < Math.abs(dy)) {
        if (Math.abs(dy) > 10) endRowDragSession(dragRef, detachRelease, event.pointerId)
        return
      }
      if (event.pointerType !== 'mouse' && performance.now() - drag.downAt >= PRESS_DRAG_HOLD_MS) {
        endRowDragSession(dragRef, detachRelease, event.pointerId)
        return
      }
      drag.moving = true
      if (event.pointerType === 'mouse') {
        // A wheel may have started while this press was still undecided.
        // Keep any already-painted travel, then retire its remaining frame.
        // The full pointer delta below still applies from the live position.
        drag.left = row.scrollLeft
        stopGlide()
        try { row.setPointerCapture(event.pointerId) } catch { /* capture optional */ }
      }
    }
    const now = performance.now()
    const dt = Math.max(1, now - drag.lastT)
    drag.velocity = 0.8 * ((event.clientX - drag.lastX) / dt) + 0.2 * drag.velocity
    drag.lastX = event.clientX
    drag.lastT = now
    row.scrollLeft = drag.left - dx
  }
  function onRowPointerEnd(event) {
    const drag = endRowDragSession(dragRef, detachRelease, event.pointerId)
    const row = rowRef.current
    if (!drag) return
    if (event.type === 'pointercancel') return
    if (drag.cancelled) {
      // Releasing off the row cannot click a tile. Do not leave a guard for
      // some later unrelated click (the next press may be outside the drawer).
      if (row?.contains?.(event.target)) suppressReleaseClick?.('mouse')
      return
    }
    if (!drag.moving || !row) return
    // The lifted finger or released button must not also open the app under
    // it. The drawer owns this one-shot guard for both mouse and touch.
    if (event.pointerType === 'mouse') suppressReleaseClick?.('mouse')
    else suppressReleaseClick?.()
    // A wheel may have arrived while the pointer was down. The release takes
    // over the same animation slot rather than leaving its wheel frame alive.
    stopGlide()
    // A paused release must not revive the last move's stale velocity.
    let velocity = rowReleaseVelocity(drag, performance.now(), event.pointerType) // px per frame
    if (velocity === 0) return
    const step = () => {
      velocity *= 0.94
      if (Math.abs(velocity) < 0.5) {
        glideRef.current = 0
        return
      }
      row.scrollLeft += velocity
      glideRef.current = requestAnimationFrame(step)
    }
    glideRef.current = requestAnimationFrame(step)
  }
  useEffect(() => () => { stopGlide(); detachRelease() }, [])

  // A mouse wheel scrolls the collapsed row sideways while the row can still
  // move that way; at either end the wheel scrolls the sidebar as usual. A
  // notch is a large jump, so the row eases toward it; later notches move the
  // same glide's target rather than restarting it (a restarted smooth scroll
  // begins slowly each time, which stutters). A trackpad's small continuous
  // deltas apply at once. Registered natively because React's wheel listener
  // is passive.
  useEffect(() => {
    const row = rowRef.current
    if (!row || expanded) return undefined
    const step = (now) => {
      const glide = wheelGlideRef.current
      if (!glide) return
      const dt = Math.min(64, now - glide.at)
      glide.at = now
      glide.position += (glide.target - glide.position) * (1 - Math.exp(-dt / WHEEL_EASE_MS))
      if (Math.abs(glide.target - glide.position) < 1) glide.position = glide.target
      row.scrollLeft = glide.position
      if (glide.position === glide.target) {
        wheelGlideRef.current = null
        glideRef.current = 0
        return
      }
      glideRef.current = requestAnimationFrame(step)
    }
    const onWheel = (event) => {
      // Ctrl+wheel is browser zoom, even while the row owns a mouse pan.
      if (event.ctrlKey) return
      // Once the row owns a mouse pan, the pointer is its sole scroll writer.
      // Block both our wheel glide and native sideways scrolling until release;
      // a still-pending press (and touch) keeps ordinary wheel handoff.
      if (dragRef.current?.moving && dragRef.current.pointerType === 'mouse') {
        stopGlide()
        event.preventDefault()
        return
      }
      // Sideways trackpad and Shift+wheel belong to the browser. A pending
      // vertical notch must not paint over the native scroll on its next frame.
      if (event.shiftKey || (event.deltaX && Math.abs(event.deltaX) >= Math.abs(event.deltaY || 0))) {
        stopGlide()
        return
      }
      // An unpainted notch still reserves travel. Decide edge handoff from
      // that target, not the current pixel, so its reversal cancels the glide.
      const delta = wheelRowScrollDelta(event, {
        clientWidth: row.clientWidth,
        scrollWidth: row.scrollWidth,
        scrollLeft: wheelGlideRef.current?.target ?? row.scrollLeft,
      })
      if (!delta) return
      event.preventDefault()
      const max = row.scrollWidth - row.clientWidth
      const clamp = value => Math.max(0, Math.min(max, value))
      let glide = wheelGlideRef.current
      if (!glide) {
        stopGlide()
        glide = { target: row.scrollLeft, position: row.scrollLeft, at: performance.now() }
      }
      glide.target = clamp(glide.target + delta)
      const instant = Math.abs(delta) < WHEEL_STREAM_PX
        || window.matchMedia?.('(prefers-reduced-motion: reduce)').matches
      if (instant) glide.position = clamp(glide.position + delta)
      if (glide.position === glide.target) {
        row.scrollLeft = glide.position
        stopGlide()
        return
      }
      if (instant) row.scrollLeft = glide.position
      wheelGlideRef.current = glide
      if (!glideRef.current) {
        glide.at = performance.now()
        glideRef.current = requestAnimationFrame(step)
      }
    }
    row.addEventListener('wheel', onWheel, { passive: false })
    return () => { row.removeEventListener('wheel', onWheel); stopGlide() }
  }, [expanded, hasApps])

  // Opening an app found by scrolling moves it to the front at once, and the
  // row returns to its start to show it there. Scroll again once the reordered
  // list has rendered (a DOM reorder can cancel a smooth scroll mid-way,
  // notably in Safari), and then settle exactly at the start. An app already
  // in view keeps its place.
  const openedAppRef = useRef(null)
  const settleRef = useRef(0)
  function scrollRowToStart() {
    const row = rowRef.current
    if (!row) return
    stopGlide()
    const reduce = window.matchMedia?.('(prefers-reduced-motion: reduce)').matches
    row.scrollTo({ left: 0, behavior: reduce ? 'auto' : 'smooth' })
    clearTimeout(settleRef.current)
    settleRef.current = setTimeout(() => {
      if (rowRef.current && !dragRef.current) rowRef.current.scrollLeft = 0
    }, 500)
  }
  useLayoutEffect(() => {
    const opened = openedAppRef.current
    if (opened == null || String(apps[0]?.id) !== String(opened)) return
    openedAppRef.current = null
    scrollRowToStart()
  })
  useEffect(() => () => clearTimeout(settleRef.current), [])
  function openApp(app, index) {
    if (!expanded && index >= visibleCount) {
      const id = String(app.id)
      openedAppRef.current = id
      setOrder(current => reconcileStripOrder(current, recentIds, id, visibleCount))
    }
    onApp?.(app.id)
  }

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
  // the drawer re-measures whenever the card's height actually changes.
  useLayoutEffect(() => {
    const section = sectionRef.current
    if (!section || !onLayoutChange) return undefined
    let height = section.offsetHeight
    onLayoutChange()
    const observer = new ResizeObserver(() => {
      const next = section.offsetHeight
      if (next === height) return
      height = next
      onLayoutChange()
    })
    observer.observe(section)
    return () => observer.disconnect()
  }, [onLayoutChange])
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
            className={`drawer__apps-card-open${appsViewActive ? ' drawer__apps-card-open--active' : ''}`}
            aria-current={appsViewActive ? 'page' : undefined}
            aria-label={`Apps, ${apps.length} installed. Open all apps`}
            onClick={onOpenAll}
          >
            <Grid className="icon-strip__title-icon" width={16} height={16} aria-hidden="true" />
            Apps <span className="icon-strip__count">{apps.length}</span>
          </button>
        </h2>
        {apps.length > perRow && (
          <IconStripToggle
            expanded={expanded}
            controls="drawer-installed-apps"
            itemsLabel="installed apps"
            onToggle={() => setExpanded(value => !value)}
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
        onPointerDown={onRowPointerDown}
        onPointerMove={onRowPointerMove}
        onPointerUp={onRowPointerEnd}
        onPointerCancel={onRowPointerEnd}
      >
        {apps.map((app, index) => (
          <li key={app.id}>
            <DrawerAppTile
              app={app}
              active={activeAppId != null && Number(activeAppId) === Number(app.id)}
              needsYou={!!(app.chat_id && ownerInputSet.has(app.chat_id)) || keyWaitingSet.has(String(app.id))}
              building={!!(app.chat_id && streamingSet.has(app.chat_id))}
              fresh={newAppSet.has(Number(app.id))}
              actions={actions}
              drawerRowGesturesRef={drawerRowGesturesRef}
              onOpen={target => openApp(target, index)}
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
