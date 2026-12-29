// Immersive mode — the `moebius:immersive` postMessage protocol's shell-side
// state (.pm/128). An app (games, primarily) posts
// {type:'moebius:immersive', value, appId} to ask the shell to hide its top
// bar so the canvas fills the entire viewport, including under the phone
// notch. This module is the pure state core; Shell.jsx owns the reducer
// instance and AppCanvas.jsx feeds it verified messages.
//
// Trust model: the appId in a dispatched action comes from the AppCanvas
// that VERIFIED event.source === its own iframe's contentWindow — never from
// the message payload — so a frame can only toggle immersive for itself.
//
// The state maps each requesting app to the mode it asked for, so an app in
// between cannot take another app's request and a mode cannot leak from one
// app to the next. Holding a request is not the same as immersive being
// APPLIED: application additionally requires that app to be the active canvas
// (see isImmersiveActive).
//
// Taking the screen ('full', 'bar') is deliberately SESSIONAL, not sticky
// navigation state. Leaving an app releases its request, and returning does not
// resurrect a previously recorded `true`: the app must make a fresh request
// while it is visible. This makes the owner's shell-level Exit action durable
// across an app switch and prevents an eager game from repeatedly taking the
// workspace over merely because its cached iframe stayed mounted. A live frame
// promotion is the one replay boundary; AppCanvas owns that distinction below.
//
// The compact menu ('menu') is different: it never takes the menu away, so
// there is no Exit to respect. It describes how the app's header looks, so the
// app may declare it before it is first shown and it stays across visits.
// Otherwise the app appears under the Möbius bar and then jumps as it asks.

// Only the opt-in menu lease uses this ceiling. It does not set the shell's
// drawer or pane layout breakpoints.
const COMPACT_MENU_MAX_WIDTH = 768

export function immersiveReducer(requests, action) {
  const id = String(action.appId)
  const held = requests[id]
  switch (action.type) {
    case 'request':
      if (action.value) {
        const mode = action.mode === 'bar' || action.mode === 'menu' ? action.mode : 'full'
        return held === mode ? requests : { ...requests, [id]: mode }
      }
      // AppCanvas dispatches value:false both for an app's own cleanup-post
      // and on iframe teardown (unmount / eviction / version remount), so
      // "unmount always restores" holds even though tearing down an iframe
      // never runs the app's own effects.
      return without(requests, id)
    case 'exit':
      // The shell's floating exit button — the user always wins. The app
      // is NOT consulted; it only re-enters immersive by posting again
      // (which a mounted app won't do until it remounts).
      return without(requests, id)
    default:
      return requests
  }
}

function without(requests, id) {
  if (!(id in requests)) return requests
  const { [id]: _released, ...rest } = requests
  return rest
}

/** The active app's own request as { appId, mode }, or null. */
export function immersiveRequestFor(requests, appId) {
  const mode = appId == null ? undefined : requests[String(appId)]
  return mode ? { appId, mode } : null
}

// Immersive is applied only while the requesting app is what the user is
// actually looking at. Everything else — chat, settings, another app —
// keeps normal chrome, which is what makes app-switch restoration
// automatic: no event needs to fire, the condition just stops holding.
//
// Side-by-side panes are the owner's choice to look at several things at once,
// so an app sharing the screen keeps its pane; the request is held, not applied,
// and takes effect once that pane has the screen (maximized or single view).
// Applying it would also resize the requester, and an app that decides by its
// own width would then release and re-request in a loop.
export function isImmersiveActive(request, activeView, activeAppId, {
  sharesScreen = false,
  compactMenuViewportWidth = 0,
} = {}) {
  return request?.appId != null
    && !sharesScreen
    // Measure the shell, not the iframe: a desktop pane can be phone-narrow.
    && (request.mode !== 'menu' || (
      compactMenuViewportWidth > 0 && compactMenuViewportWidth <= COMPACT_MENU_MAX_WIDTH
    ))
    && activeView === 'canvas'
    && sameApp(request.appId, activeAppId)
}

/**
 * Decide whether AppCanvas should drive Shell from a lifecycle transition.
 *
 * Real-time frame messages are forwarded directly and do not pass through
 * this helper. Lifecycle replay is narrower:
 *   - a compact menu is kept for as long as the live frame declares it;
 *   - becoming inactive releases any other request;
 *   - returning to the same cached frame does not resurrect a request made
 *     on an earlier visit (no sticky re-entry);
 *   - a request the frame made on THIS return, while it was already shown but
 *     before it became the active canvas (`requestedOnReturn`), is honoured on
 *     activation: the shell tells a frame it is visible before it marks the
 *     pane active, so an app that asks as soon as it reappears would otherwise
 *     lose that fresh request to ordering alone;
 *   - promoting a newly loaded frame while continuously active replays that
 *     new frame's recorded intent, so an in-place app update stays seamless.
 *
 * `null` means no callback. A boolean is the value to send to Shell.
 */
export function immersiveLifecycleValue(previous, current, recordedIntent, requestedOnReturn = false, mode = null) {
  if (!current?.appId) return null
  if (mode === 'menu' && recordedIntent === true) return true
  if (!current.active) return false

  const sameCanvas = previous?.appId != null
    && String(previous.appId) === String(current.appId)
  if (!sameCanvas) return null

  if (previous.active !== true) {
    return requestedOnReturn && recordedIntent === true ? true : null
  }
  if (previous.liveVersion === current.liveVersion) return null
  return recordedIntent === true
}

/**
 * One canvas's immersive bookkeeping between frame messages and lifecycle
 * transitions. AppCanvas reports what happened; this decides what reaches
 * Shell, so the visit-bounded rules stay in one testable place.
 *
 * A live frame that posts while shown but not active leaves a pending
 * request. It lives for exactly one showing: the next lifecycle transition
 * consumes it, and the frame being hidden discards it. That keeps a post made
 * during Shell's chat handoff (frame still painted after the pane went
 * inactive) from replaying on a later return. An unfocused split pane is
 * shown but inactive too; its request is honoured when the pane is focused,
 * because the user could see the app when it asked and AppCanvas cannot tell
 * that apart from a return. A later `false` post cancels it.
 */
export function createImmersiveLifecycle() {
  let previous = null
  let pendingVersion = null
  return {
    // A frame's moebius:immersive post. Returns whether to forward it to
    // Shell now: only the live frame of the active canvas drives chrome, but a
    // hidden one may declare the compact menu, or withdraw what it holds.
    frameRequested({ version, liveVersion, active, frameVisible, value, mode }) {
      if (version !== liveVersion) return false
      if (active || mode === 'menu' || value === false) return true
      if (frameVisible) pendingVersion = version
      return false
    },
    frameHidden() {
      pendingVersion = null
    },
    // `current` is { appId, liveVersion, active }; returns immersiveLifecycleValue's result.
    transition(current, recordedIntent, mode) {
      const value = immersiveLifecycleValue(
        previous,
        current,
        recordedIntent,
        pendingVersion != null && pendingVersion === current.liveVersion,
        mode,
      )
      pendingVersion = null
      previous = current
      return value
    },
  }
}

/**
 * The verdict one app's frame is told. A visible app hears what is applied. A
 * hidden compact-menu app hears what it will get when shown, so its own header
 * is already in place at that moment. `conditions` are isImmersiveActive's.
 */
export function immersiveModeForFrame(requests, appId, { applied, visible, conditions }) {
  if (applied) return immersiveRequestFor(requests, appId)?.mode ?? null
  if (visible) return null
  const request = immersiveRequestFor(requests, appId)
  return request?.mode === 'menu' && isImmersiveActive(request, 'canvas', appId, conditions)
    ? 'menu' : null
}

// App ids are numeric from /api/apps but arrive as strings on some paths
// (deep links, dataset reads); compare by value, not identity.
function sameApp(a, b) {
  return a != null && b != null && String(a) === String(b)
}
