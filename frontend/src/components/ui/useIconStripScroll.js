/* Sideways scrolling for a collapsed icon strip: mouse drag, wheel glide, and the roll back to its start. */
import { useEffect, useRef } from 'react'
import {
  mouseDragWentStale, shouldSuppressReleaseClick, wheelRowScrollDelta,
} from '../Drawer/drawerInformationArchitecture.js'
import { PRESS_DRAG_HOLD_MS, drawerRowMoveIntent } from '../Shell/dragController.js'

// A wheel glide closes about 63% of its remaining distance every this many ms.
// It eases toward a target that later notches move, so it never restarts.
const WHEEL_EASE_MS = 60
// Wheel deltas below this are a trackpad's continuous stream: applied at once.
const WHEEL_STREAM_PX = 30
// Fixed whatever the distance, so expanding never waits on a long row.
const ROLL_MS = 240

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

function prefersReducedMotion() {
  return !!window.matchMedia?.('(prefers-reduced-motion: reduce)').matches
}

// The Apps row, a project's artifacts and the Brain's artifacts all scroll
// through this. `present` is whether the row is rendered. `inDrawer` is for a
// row of the drawer's draggable icons: its swipe handling keeps the browser
// from panning the row, so the row pans touch itself, and a mouse drag the row
// cannot follow lifts the icon into the workspace. A container with its own
// release-click guard passes `suppressReleaseClick`; otherwise the row guards
// its own clicks.
export default function useIconStripScroll(rowRef, {
  expanded, present = true, inDrawer = false, suppressReleaseClick: containerGuard,
}) {
  const releasedPanRef = useRef(null)
  const suppressReleaseClick = containerGuard
    || ((pointerType = 'touch') => { releasedPanRef.current = pointerType })
  function onRowClickCapture(event) {
    const pointerType = releasedPanRef.current
    releasedPanRef.current = null
    if (!pointerType || !shouldSuppressReleaseClick(pointerType, event)) return
    event.preventDefault()
    event.stopPropagation()
  }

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
  const rollingRef = useRef(false)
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
    if (glideRef.current) cancelAnimationFrame(glideRef.current)
    glideRef.current = 0
    wheelGlideRef.current = null
    rollingRef.current = false
  }
  function onRowPointerDown(event) {
    releasedPanRef.current = null
    if (expanded || rollingRef.current) return
    if (event.pointerType === 'mouse' ? event.button !== 0 : !inDrawer) return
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
    if (mouseIntent === 'cancel' || (mouseIntent === 'workspace' && !inDrawer)) {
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
      if (rollingRef.current) {
        event.preventDefault()
        return
      }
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
        || prefersReducedMotion()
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
  }, [expanded, present, rowRef])

  // Bring the first icon back into view, then call `onArrive`. Expanding goes
  // through here: the first line keeps its place when the rest opens below it,
  // which only reads as such from the start of the row. Once asked for, the
  // roll finishes; leftover wheel momentum does not strand it half-way.
  function rollToStart(onArrive) {
    const row = rowRef.current
    // A press still held (Show all from the keyboard) must not scroll or end the roll.
    dragRef.current = null
    detachRelease()
    stopGlide()
    const from = row?.scrollLeft ?? 0
    if (from <= 0 || prefersReducedMotion()) {
      if (row) row.scrollLeft = 0
      onArrive?.()
      return
    }
    const startedAt = performance.now()
    rollingRef.current = true
    const step = (now) => {
      const left = 1 - Math.min(1, Math.max(0, now - startedAt) / ROLL_MS)
      row.scrollLeft = from * left ** 2
      if (left > 0) {
        glideRef.current = requestAnimationFrame(step)
        return
      }
      stopGlide()
      onArrive?.()
    }
    glideRef.current = requestAnimationFrame(step)
  }

  return {
    rowProps: {
      onPointerDown: onRowPointerDown,
      onPointerMove: onRowPointerMove,
      onPointerUp: onRowPointerEnd,
      onPointerCancel: onRowPointerEnd,
      onClickCapture: onRowClickCapture,
    },
    rollToStart,
  }
}
