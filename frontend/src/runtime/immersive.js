// window.mobius.immersive — app-driven control of the Möbius shell top bar.
//
// Hiding the top bar lets an app that already has its OWN header take the whole
// pane, so the owner never sees two stacked toolbars. This is the friendly
// wrapper over the `moebius:immersive` postMessage protocol; the shell-side
// state contract lives in src/lib/immersive.js and AppCanvas.jsx.
//
// The applied state is authoritative from the SHELL, not the app: AppCanvas
// echoes `moebius:immersive-state` on every applied change — the app's own
// request, the shell's floating exit button, and an app switch, which ends a
// request to take the screen but keeps a compact menu. The helper mirrors that echo
// so `toggle()` and `.hidden` stay correct even when the shell released the bar
// on its own. Trust is the sender check `event.source === window.parent`
// (matching navigation.js), because the opaque frame's origin string is not
// reliable.
//
// Standalone `/apps/<slug>/` has no Möbius top bar, so the request is harmlessly
// ignored there — the same app code is portable across both hosts.

const HOLD_MS = 450
const MOVE_TOL_PX = 10

export function makeImmersive({ appId } = {}) {
  let hidden = false
  let appliedMode = null
  const listeners = new Set()
  const holds = new WeakMap()
  const hasParent = typeof window !== 'undefined'
    && window.parent && window.parent !== window

  function update(nextHidden, nextMode) {
    if (nextHidden === hidden && nextMode === appliedMode) return
    hidden = nextHidden
    appliedMode = nextMode
    for (const cb of [...listeners]) {
      try { cb(hidden, appliedMode) } catch (e) {}
    }
  }

  // Shell → app: the authoritative applied verdict for THIS app.
  if (typeof window !== 'undefined' && hasParent) {
    window.addEventListener('message', (e) => {
      if (e.source !== window.parent) return
      const msg = e.data
      if (!msg || msg.type !== 'moebius:immersive-state') return
      const next = msg.value === true
      const mode = msg.mode === 'menu' || msg.mode === 'bar' || msg.mode === 'full'
        ? msg.mode : null
      update(next, next ? mode : null)
    })
  }

  function post(value, menu) {
    // The documented immersive channel targets '*': the opaque frame cannot
    // name the parent origin reliably (see building-apps.md).
    // mode:'bar' asks the shell for the lighter "look like a standalone app"
    // collapse — hide the Möbius toolbar but keep the status-bar/notch strip so
    // the app's own header sits below it (NOT the full-viewport takeover a
    // game gets with the default mode:'full' where the OS allows it).
    try {
      window.parent.postMessage(
        menu
          ? { type: 'moebius:immersive-menu', value, appId }
          : { type: 'moebius:immersive', value, mode: 'bar', appId },
        '*',
      )
    } catch (e) {}
  }

  // set(true) requests the traditional bar collapse optimistically. The menu
  // variant waits for the host to confirm it owns the menu before the app
  // removes its own fallback. set(false) releases either mode.
  function set(nextHidden, options) {
    const v = !!nextHidden
    const menu = v && options?.mode === 'menu'
    if (!menu && v !== hidden) update(v, null)
    if (hasParent) post(v, menu)
    return hidden
  }

  function toggle() { return set(!hidden) }

  // cb(hidden, appliedMode) fires immediately and again on change. The mode is
  // null until confirmed by an equipped shell, or when the bar is visible.
  // Returns an unsubscribe function.
  function subscribe(cb) {
    if (typeof cb !== 'function') return () => {}
    listeners.add(cb)
    try { cb(hidden, appliedMode) } catch (e) {}
    return () => { listeners.delete(cb) }
  }

  // Wire a press-AND-HOLD on an element (the app's own top-left logo) to toggle
  // full-width. HOLD ONLY — a plain click never toggles, so an accidental tap on
  // the logo can't collapse the app. Idempotent: safe to call on every React
  // render via a callback ref — `ref={el => window.mobius.immersive.holdToToggle(el)}`
  // — the second call returns the same cleanup instead of double-wiring. Returns
  // a cleanup function.
  function holdToToggle(el) {
    if (!el || typeof el.addEventListener !== 'function') return () => {}
    if (holds.has(el)) return holds.get(el)
    let timer = null
    let startX = 0
    let startY = 0
    let fired = false
    let pointerId = null

    // Make the element a reliable long-press target on touch. Without
    // `touch-action: none` the browser claims the touch for scrolling and fires
    // pointercancel before the hold completes — the "holding does nothing on my
    // phone" bug. We also suppress the iOS image/callout + text selection a
    // long-press would otherwise raise, and show a pointer cursor so the logo
    // reads as interactive. Saved/restored so cleanup is clean.
    const prev = {
      cursor: el.style.cursor,
      touchAction: el.style.touchAction,
      userSelect: el.style.userSelect,
      webkitUserSelect: el.style.webkitUserSelect,
      webkitTouchCallout: el.style.webkitTouchCallout,
    }
    el.style.cursor = 'pointer'
    el.style.touchAction = 'none'
    el.style.userSelect = 'none'
    el.style.webkitUserSelect = 'none'
    el.style.webkitTouchCallout = 'none'

    function clearTimer() {
      if (timer !== null) { clearTimeout(timer); timer = null }
    }
    function release() {
      clearTimer()
      if (pointerId !== null) {
        try { el.releasePointerCapture(pointerId) } catch (e2) {}
        pointerId = null
      }
    }
    function onPointerDown(e) {
      if (e.pointerType === 'mouse' && e.button !== 0) return
      fired = false
      startX = e.clientX
      startY = e.clientY
      pointerId = e.pointerId
      // Capture so a slight finger drift keeps sending events here and the
      // gesture can't be silently handed to an ancestor.
      try { el.setPointerCapture(e.pointerId) } catch (e2) {}
      clearTimer()
      timer = setTimeout(() => {
        timer = null
        fired = true
        try { if (navigator.vibrate) navigator.vibrate(10) } catch (e2) {}
        toggle()
      }, HOLD_MS)
    }
    function onPointerMove(e) {
      if (timer === null) return
      if (Math.abs(e.clientX - startX) > MOVE_TOL_PX
        || Math.abs(e.clientY - startY) > MOVE_TOL_PX) clearTimer()
    }
    function onPointerEnd() { release() }
    function onClickCapture(e) {
      if (!fired) return
      // A hold just toggled; don't also fire the logo's own click.
      e.preventDefault()
      e.stopPropagation()
      fired = false
    }
    function onContextMenu(e) {
      // Touch long-press raises the native context menu — always suppress it on
      // this element so the press reads as our gesture.
      e.preventDefault()
    }

    el.addEventListener('pointerdown', onPointerDown)
    el.addEventListener('pointermove', onPointerMove)
    el.addEventListener('pointerup', onPointerEnd)
    el.addEventListener('pointercancel', onPointerEnd)
    el.addEventListener('click', onClickCapture, true)
    el.addEventListener('contextmenu', onContextMenu)

    const cleanup = () => {
      release()
      holds.delete(el)
      el.style.cursor = prev.cursor
      el.style.touchAction = prev.touchAction
      el.style.userSelect = prev.userSelect
      el.style.webkitUserSelect = prev.webkitUserSelect
      el.style.webkitTouchCallout = prev.webkitTouchCallout
      el.removeEventListener('pointerdown', onPointerDown)
      el.removeEventListener('pointermove', onPointerMove)
      el.removeEventListener('pointerup', onPointerEnd)
      el.removeEventListener('pointercancel', onPointerEnd)
      el.removeEventListener('click', onClickCapture, true)
      el.removeEventListener('contextmenu', onContextMenu)
    }
    holds.set(el, cleanup)
    return cleanup
  }

  return {
    set,
    toggle,
    subscribe,
    holdToToggle,
    get hidden() { return hidden },
  }
}
