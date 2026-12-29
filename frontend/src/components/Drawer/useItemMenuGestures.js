/* Right-click, keyboard (ContextMenu, Shift+F10), and touch-hold gestures that
   open one item's action menu, shared by drawer rows, launcher cards, and
   project chat rows. */

import { useEffect, useRef } from 'react'
import {
  HELD_MOVE_PX, PRESS_HOLD_MS, PRE_HOLD_MOVE_PX, releasedInPlace,
} from '../Shell/dragController.js'
import { isHoldLongPress, pulseHold } from '../Shell/holdPulse.js'

const TOUCH_CONTEXT_MENU_PROVENANCE_MS = 1500

function isMenuKey(event) {
  return event.key === 'ContextMenu' || (event.shiftKey && event.key === 'F10')
}

// Where an item's action menu opens. Pointer gestures use their real release
// point; keyboard invocations report 0,0 and fall back to the bottom-center of
// the item they were invoked on. The item travels along so the menu can mark
// whose actions it shows.
export function itemMenuPlacement(point, trigger) {
  const rect = trigger?.getBoundingClientRect?.()
  const hasPoint = Number.isFinite(Number(point?.x))
    && Number.isFinite(Number(point?.y))
    && (Number(point.x) !== 0 || Number(point.y) !== 0)
  return {
    clientX: hasPoint ? Number(point.x) : (rect?.left || 0) + (rect?.width || 0) / 2,
    clientY: hasPoint ? Number(point.y) : rect?.bottom || 0,
    trigger,
  }
}

// `openMenuAt(point, trigger, { focusFirstAction })` places the menu. Pointer
// gestures pass their real point; keyboard invocations pass the event's 0,0,
// which the caller replaces with its trigger's position. `closeMenu` lets a
// press that turns into a scroll take back the menu its hold just opened.
export default function useItemMenuGestures(openMenuAt, closeMenu) {
  const openMenuAtRef = useRef(openMenuAt)
  openMenuAtRef.current = openMenuAt
  const closeMenuRef = useRef(closeMenu)
  closeMenuRef.current = closeMenu
  const holdTimerRef = useRef(null)
  // { x, y, dx, dy, endPulse } while a touch hold's finger is down; endPulse is
  // set once the hold has opened its menu.
  const holdRef = useRef(null)
  const suppressHeldClickRef = useRef(false)
  const secondaryReleaseCleanupRef = useRef(null)
  // iOS may dispatch its long-press contextmenu AFTER pointercancel. Keep the
  // touch provenance independent of the live pointer session so that delayed
  // native event cannot open actions before a release. It expires, and keyboard
  // or mouse input clears it, so accessibility and desktop context menus remain.
  const touchMenuPointerAtRef = useRef(0)

  useEffect(() => () => {
    if (holdTimerRef.current) clearTimeout(holdTimerRef.current)
    holdRef.current?.endPulse?.()
    secondaryReleaseCleanupRef.current?.()
  }, [])

  function suppressTouchContextMenu(event) {
    // On Android, contextmenu is itself a PointerEvent and may arrive before
    // pointerup or pointercancel. Stop it during capture so React's bubble-phase
    // menu opener cannot mistake the browser's hold threshold for our release.
    // Provenance remains as a fallback for browsers that expose it as a plain
    // MouseEvent; keyboard input clears that provenance below.
    const contextPointerType = event.nativeEvent?.pointerType || ''
    const freshTouchPointer = touchMenuPointerAtRef.current > 0
      && performance.now() - touchMenuPointerAtRef.current < TOUCH_CONTEXT_MENU_PROVENANCE_MS
    const fromTouch = contextPointerType === 'touch' || contextPointerType === 'pen'
    if (event.type !== 'contextmenu' || (!fromTouch && !freshTouchPointer)) return false
    if (isHoldLongPress(event)) return true
    event.preventDefault()
    event.stopPropagation()
    event.nativeEvent?.stopImmediatePropagation?.()
    return true
  }

  function openItemMenu(event) {
    // Touch menus open only from a stationary hold. Native contextmenu would
    // steal that timing and re-open actions on release, so suppress it; mouse
    // and keyboard remain semantic.
    if (suppressTouchContextMenu(event)) return
    event.preventDefault()
    event.stopPropagation()
    // Chromium raises mouse contextmenu on secondary-button DOWN. The matching
    // UP below owns that gesture and opens only after release, so focus cannot
    // snap back to the source or select a collision-flipped menu item.
    if (event.type === 'contextmenu' && secondaryReleaseCleanupRef.current) return
    openMenuAtRef.current({
      x: event.clientX,
      y: event.clientY,
    }, event.currentTarget, {
      focusFirstAction: event.type === 'keydown',
    })
  }

  // A held click is owned by the hold that opened the menu. Any new press or
  // key is a new interaction and retires that claim first, so a hold whose
  // release produced no click (pointercancel) cannot swallow a later tap.
  function openMenuFromKey(event) {
    suppressHeldClickRef.current = false
    touchMenuPointerAtRef.current = 0
    if (isMenuKey(event)) openItemMenu(event)
  }

  function recordItemMenuPointer(event) {
    suppressHeldClickRef.current = false
    touchMenuPointerAtRef.current = event.pointerType === 'mouse'
      ? 0
      : performance.now()
  }

  function beginSecondaryMenuPress(event) {
    if (event.pointerType !== 'mouse' || event.button !== 2) return false
    event.preventDefault()
    secondaryReleaseCleanupRef.current?.()
    const sourceBtn = event.currentTarget
    const pointerId = event.pointerId
    const openingPoint = { x: event.clientX, y: event.clientY }
    let timer = null
    const cleanup = () => {
      window.removeEventListener('pointerup', onSecondaryPointerUp, true)
      window.removeEventListener('pointercancel', cleanup, true)
      window.removeEventListener('blur', cleanup, true)
      if (timer !== null) clearTimeout(timer)
      if (secondaryReleaseCleanupRef.current === cleanup) {
        secondaryReleaseCleanupRef.current = null
      }
    }
    const onSecondaryPointerUp = upEvent => {
      if (upEvent.pointerId !== pointerId || upEvent.button !== 2) return
      upEvent.preventDefault()
      cleanup()
      openMenuAtRef.current(openingPoint, sourceBtn)
    }
    window.addEventListener('pointerup', onSecondaryPointerUp, true)
    window.addEventListener('pointercancel', cleanup, true)
    window.addEventListener('blur', cleanup, true)
    timer = setTimeout(cleanup, 1500)
    secondaryReleaseCleanupRef.current = cleanup
    return true
  }

  function beginHold(event) {
    if (event.pointerType === 'mouse' || event.button !== 0) return
    endHold()
    const trigger = event.currentTarget
    holdRef.current = { x: event.clientX, y: event.clientY, dx: 0, dy: 0, endPulse: null }
    holdTimerRef.current = setTimeout(() => {
      holdTimerRef.current = null
      suppressHeldClickRef.current = true
      const { x, y } = holdRef.current
      // Ahead of the menu, so drawing it cannot delay the pulse.
      holdRef.current.endPulse = pulseHold(trigger)
      openMenuAtRef.current({ x, y }, trigger)
    }, PRESS_HOLD_MS)
  }

  function endHold() {
    if (holdTimerRef.current) clearTimeout(holdTimerRef.current)
    holdTimerRef.current = null
    holdRef.current?.endPulse?.()
    holdRef.current = null
  }

  function moveHold(event) {
    const hold = holdRef.current
    if (!hold) return
    hold.dx = event.clientX - hold.x
    hold.dy = event.clientY - hold.y
    if (Math.hypot(hold.dx, hold.dy) <= (hold.endPulse ? HELD_MOVE_PX : PRE_HOLD_MOVE_PX)) return
    endHold()
    if (hold.endPulse) closeMenuRef.current?.()
  }

  // The browser cancels a travelling press once it scrolls with it, often
  // before reporting enough travel for moveHold.
  function cancelHold() {
    const hold = holdRef.current
    endHold()
    if (hold?.endPulse && !releasedInPlace(hold.dx, hold.dy)) closeMenuRef.current?.()
  }

  // The release that ends a menu-opening hold still produces a click; it must
  // not also open the item.
  function consumeHeldClick() {
    if (!suppressHeldClickRef.current) return false
    suppressHeldClickRef.current = false
    return true
  }

  // A standalone trigger owns every gesture itself. Drawer rows instead hand
  // touch holds to the drawer's shared row controller and use the pieces.
  const triggerProps = {
    onContextMenuCapture: suppressTouchContextMenu,
    onContextMenu: openItemMenu,
    onPointerDown(event) {
      recordItemMenuPointer(event)
      if (beginSecondaryMenuPress(event)) return
      beginHold(event)
    },
    onPointerUp: endHold,
    onPointerCancel: cancelHold,
    onPointerMove: moveHold,
    onKeyDown: openMenuFromKey,
  }

  return {
    triggerProps,
    consumeHeldClick,
    openItemMenu,
    openMenuFromKey,
    recordItemMenuPointer,
    beginSecondaryMenuPress,
  }
}
