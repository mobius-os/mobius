/**
 * PaneHost — where an overlay opened inside a workspace pane belongs.
 *
 * Every pane the workspace renders (a chat, an app, Settings, Projects, a
 * project, the Apps directory) provides its own element through
 * `PaneHostContext`, and a surface that is its own scroll world (a ChatView)
 * may provide a nearer one. A dialog, sheet or preview opened from inside a
 * pane mounts there: it centres in that pane, covers only that pane, and only
 * that pane's content goes inert, so a split workspace keeps its other panes
 * usable. On a phone (or any single-pane layout) the pane is the content area
 * below the shell header, so a pane overlay leaves the header usable, as chat
 * image viewers already do.
 *
 * Window scope is the exception and is always explicit: `useOverlayHost(
 * 'window')` is for overlays that belong to the whole workspace (search, the
 * shortcut reference, things opened from the drawer). A page with no panes at
 * all (the standalone app window) is its own single pane, so a pane overlay
 * there covers the page. Context passes through portals, so a window-scoped
 * dialog that itself opens a pane overlay should provide a null host
 * (`<PaneHostProvider hostRef={null}>`) around its content, or that overlay
 * would mount in the pane underneath it.
 *
 * `scripts/check-pane-overlays.mjs` keeps raw `document.body` portals and
 * `position: fixed` out of components unless an allowlist entry says why the
 * surface is window-scoped.
 */
import { createContext, useCallback, useContext, useEffect, useMemo, useReducer, useRef } from 'react'
import './overlayLayer.css'

export const PaneHostContext = createContext(null)

/** Provide `hostRef` (a ref to the pane's element) as the pane host. */
export function PaneHostProvider({ hostRef, children }) {
  return <PaneHostContext.Provider value={hostRef}>{children}</PaneHostContext.Provider>
}

/** Stable host refs for a workspace that renders many panes: `paneHostRef(
 *  kind, key)` returns the same ref object for one pane on every render, so a
 *  pane's element doubles as its context value without re-rendering
 *  consumers. Attach it as the pane element's `ref` and its provider's
 *  `hostRef`. One small ref per pane the session has shown. */
export function usePaneHostRefs() {
  const refs = useRef(new Map())
  return useCallback((kind, key) => {
    const id = `${kind}:${key}`
    if (!refs.current.has(id)) refs.current.set(id, { current: null })
    return refs.current.get(id)
  }, [])
}

/** The nearest pane host ref, or null outside every pane. */
export function usePaneHost() {
  return useContext(PaneHostContext)
}

// One pane shows one image viewer. Some viewers must fetch before they can
// show (a fresh media token), so two quick opens could each resolve into a
// dialog of their own, stacked and fighting over focus and the pane's inert
// state. Every viewer opener in a pane claims the pane's turn when it is
// asked to open; only the latest claim may present. Keyed by the pane's host
// ref (stable per pane), or one shared key outside every pane.
const viewerTurns = new WeakMap()
const NO_PANE_VIEWER = {}

/**
 * Returns `claim()`. Call it when the reader asks to open an image viewer; it
 * returns `isCurrent()`, which stays true until any later claim in the same
 * pane. Present the viewer only while it is current, and drop a stale open.
 */
export function usePaneViewerTurn() {
  const paneHostRef = usePaneHost()
  return useCallback(() => {
    const key = paneHostRef || NO_PANE_VIEWER
    const turn = (viewerTurns.get(key) || 0) + 1
    viewerTurns.set(key, turn)
    return () => viewerTurns.get(key) === turn
  }, [paneHostRef])
}

const NO_BOUNDARY = null

/**
 * Where an overlay mounts and how it holds focus.
 *
 * Returns `{ host, inPane, layerClass, focus }`: `host` is the element to
 * portal into (null until the pane has mounted), `layerClass` positions the
 * overlay's root over that host (absolute in a pane, fixed over the window),
 * and `focus` is the matching `useDialogFocus` options (spread them after the
 * overlay's own `open`): a pane overlay inerts only its pane and leaves the
 * page's scroll alone; a window overlay is a document-wide modal.
 */
export function useOverlayHost(scope = 'pane') {
  const paneHostRef = usePaneHost()
  const inPane = scope === 'pane' && !!paneHostRef
  const host = inPane
    ? paneHostRef.current
    : (typeof document !== 'undefined' ? document.body : null)
  // An overlay that is open as its pane first mounts renders before the pane
  // element is attached; look again once the commit has attached it.
  const [, lookAgain] = useReducer(count => count + 1, 0)
  useEffect(() => {
    if (inPane && !host && paneHostRef.current) lookAgain()
  })
  return useMemo(() => ({
    host,
    inPane,
    layerClass: inPane ? 'overlay-layer overlay-layer--pane' : 'overlay-layer overlay-layer--window',
    focus: {
      ...(inPane
        ? { modal: false, lockScroll: false, inertBoundaryRef: paneHostRef }
        : { modal: true, lockScroll: true, inertBoundaryRef: NO_BOUNDARY }),
      // Nothing to hold focus in until the overlay can mount; spread after
      // the caller's own `open`, so it holds focus once the host appears.
      ...(host ? {} : { open: false }),
    },
  }), [host, inPane, paneHostRef])
}
