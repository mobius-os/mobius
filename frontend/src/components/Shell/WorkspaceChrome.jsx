import { useCallback } from 'react'
import * as tabModel from './tabModel.js'
import {
  projectLayout, stripH,
} from './paneModel.js'
import { ARROW_STEP_RATIO } from '../../lib/splitHelper.js'
import { PaneStrip } from './PaneStrip.jsx'
import { modeViewTransitionStyle } from './useModeViewTransition.js'
import { captureLayoutSpace, clientPointToLayout } from '../../lib/layoutSpace.js'
import {
  dividerDistanceFromScreenCenter,
  screenCenterRatio,
  snapRatioToScreenCenter,
} from './dividerCenterSnap.js'

// The chrome layer for a tiled (≥2 visible leaves) workspace (design §2). It is
// a sibling AFTER the flat content wrappers, absolute inset:0, pointer-events
// none except its own children, and carries its OWN `inert` (Shell passes it).
// Nothing here reparents content — panes are rectangles the content wrappers are
// positioned into; this layer only draws the strips and dividers. There is no
// always-on focused-pane ring: which
// tab each pane shows and which pane has focus both read from the strips' active
// tab (see workspace.css), so no chrome frames any pane's content.
//
// Divider drag is imperative and React-free per frame (design §2): pointerdown
// caches the affected wrapper/strip/divider elements, each move re-projects with
// a ratio override and writes their rects directly, pointerup commits SET_RATIO.
// No reducer dispatch happens per move.

// The divider's grab: the gap between two panes plus a reach into each. It
// sits above the panes, so whatever it reaches over can no longer be clicked.
// A finger (a coarse primary pointer) keeps a 44px target. A mouse reaches
// only DIVIDER_MOUSE_REACH px into each pane, within the margin content keeps
// at a pane's edge, so a control there (the question block's paperclip sits
// 4px in) takes its whole box rather than losing its outer part to a resize.
export const DIVIDER_TOUCH_HIT = 44
export const DIVIDER_MOUSE_REACH = 4
function coarsePointer() {
  try { return !!globalThis.matchMedia?.('(pointer: coarse)')?.matches } catch { return false }
}

function cssEsc(v) {
  return (typeof CSS !== 'undefined' && CSS.escape) ? CSS.escape(String(v)) : String(v)
}

function setRect(el, rect) {
  if (!el) return
  el.style.left = `${rect.x}px`
  el.style.top = `${rect.y}px`
  el.style.width = `${rect.w}px`
  el.style.height = `${rect.h}px`
}

// A pane's CONTENT rect is its pane rect minus the strip row on top.
function contentRectOfPane(paneRect) {
  return {
    x: paneRect.x,
    y: paneRect.y + stripH(),
    w: paneRect.w,
    h: Math.max(0, paneRect.h - stripH()),
  }
}

// The hit rectangle around a divider's thin visible gap.
export function dividerHitRect(d, coarse = coarsePointer()) {
  const gap = d.dir === 'row' ? d.w : d.h
  const hit = coarse ? Math.max(DIVIDER_TOUCH_HIT, gap) : gap + 2 * DIVIDER_MOUSE_REACH
  if (d.dir === 'row') {
    return { x: Math.round(d.x + d.w / 2 - hit / 2), y: d.y, w: hit, h: d.h }
  }
  return { x: d.x, y: Math.round(d.y + d.h / 2 - hit / 2), w: d.w, h: hit }
}

function Divider({ divider, onPointerDown, onKeyDown, onDoubleClick }) {
  const hit = dividerHitRect(divider)
  const vertical = divider.dir === 'row'
  return (
    <div
      className={`workspace__divider workspace__divider--${vertical ? 'v' : 'h'}`}
      data-divider={divider.splitId}
      role="separator"
      tabIndex={0}
      aria-orientation={vertical ? 'vertical' : 'horizontal'}
      aria-valuenow={Math.round(divider.ratio * 100)}
      aria-valuemin={10}
      aria-valuemax={90}
      aria-label="Resize panes"
      style={{ left: hit.x, top: hit.y, width: hit.w, height: hit.h }}
      onPointerDown={(e) => onPointerDown(e, divider)}
      onKeyDown={(e) => onKeyDown(e, divider)}
      onDoubleClick={() => onDoubleClick(divider)}
    >
      <span className="workspace__divider-bar" aria-hidden="true" />
    </div>
  )
}

export default function WorkspaceChrome({
  inert = false,
  workspace,
  projection,
  mode,
  contentRect,
  contentElRef,
  dispatchWorkspace,
  navTo,
  labelForTab,
  resultForTab,
  onTabContextMenu,
  // The ONE shared user-close action (INV 13) — Shell owns it, this layer no longer
  // dispatches CLOSE_TAB itself. Called with a tab object.
  onCloseTab,
  focusedPaneViewId = null,
  onTogglePaneFocus,
  onChatPaneSelected,
  revealKey = 0,
}) {
  const focusPane = useCallback((paneId) => {
    const newlyFocused = workspace.focusedPaneId !== paneId
    const pane = workspace.panes[paneId]
    dispatchWorkspace({ type: 'FOCUS', paneId })
    if (!newlyFocused) return
    const activeTab = pane?.tabs?.find(tab => tabModel.tabKey(tab) === pane.activeTabKey)
    if (activeTab?.kind === 'chat') onChatPaneSelected?.(activeTab.id)
  }, [dispatchWorkspace, onChatPaneSelected, workspace])

  // Tab activation in a pane routes through navTo (design §1): navTo's one
  // OPEN_TAB into `paneId` activates the tab AND focuses the pane, and its
  // back-target snapshot is the pane we're leaving. Clicking a pane's
  // ALREADY-ACTIVE tab, though, is a focus-only action — focus is UI-local and
  // must NOT push history (design §5); navTo would push a duplicate entry so Back
  // appears to do nothing (finding: dup history entry for a focus-only click). So
  // that case just focuses the pane. Either route hands a selected chat to its
  // composer on desktop, so the tab click finishes where typing begins.
  const activateTab = useCallback((paneId, tab) => {
    const pane = workspace.panes[paneId]
    const key = tabModel.tabKey(tab)
    if (pane && pane.activeTabKey === key) {
      dispatchWorkspace({ type: 'FOCUS', paneId })
      if (tab.kind === 'chat') onChatPaneSelected?.(tab.id)
      return
    }
    const { view, opts } = tabModel.tabNavTarget(tab)
    navTo(view, { ...opts, paneId })
    if (tab.kind === 'chat') onChatPaneSelected?.(tab.id)
  }, [navTo, workspace, dispatchWorkspace, onChatPaneSelected])

  // ── Divider drag (imperative, React-free per frame) ──────────────────────
  const beginDrag = useCallback((e, divider) => {
    if (e.button != null && e.button !== 0) return
    const contentEl = contentElRef.current
    if (!contentEl) return
    e.preventDefault()
    const handle = e.currentTarget
    try { handle.setPointerCapture(e.pointerId) } catch { /* not captured */ }
    const prevUserSelect = document.body.style.userSelect
    document.body.style.userSelect = 'none'
    // No guard class needed anymore (v2 deleted the paned/strip layout transition):
    // the rects are written imperatively per frame and there is no interpolation to
    // suppress. A divider drag also cannot overlap a mode beat — the chrome is inert
    // during one.
    const contentSpace = captureLayoutSpace(contentEl)
    const { dir, splitId } = divider
    const startPoint = clientPointToLayout({ x: e.clientX, y: e.clientY }, contentSpace)
    const startAxis = dir === 'row' ? startPoint.x : startPoint.y

    // Cache the elements to move; no React render fires during the drag, so the
    // DOM is stable and one lookup suffices.
    const paneEls = new Map()
    for (const paneId of projection.visibleLeaves) {
      const pane = workspace.panes[paneId]
      const activeKey = pane?.activeTabKey
      paneEls.set(paneId, {
        wrapper: activeKey
          ? contentEl.querySelector(`[data-tab-key="${cssEsc(activeKey)}"]`)
          : null,
        strip: contentEl.querySelector(`[data-pane-strip="${cssEsc(paneId)}"]`),
      })
    }
    const dividerEls = new Map()
    for (const d of projection.dividers) {
      dividerEls.set(d.splitId, contentEl.querySelector(`[data-divider="${cssEsc(d.splitId)}"]`))
    }

    let committed = divider.ratio
    let centerSnapped = false
    // Resolve the one reachable ratio that puts this divider on the viewport's
    // actual midpoint. Re-project once to prove pane minimums do not clamp that
    // candidate elsewhere; an unreachable center is not advertised as a snap.
    const centerCandidate = screenCenterRatio(divider, contentRect)
    const centeredProjection = centerCandidate == null
      ? null
      : projectLayout(workspace, mode, contentRect, { splitId, ratio: centerCandidate })
    const centeredDivider = centeredProjection?.dividers.find(d => d.splitId === splitId)
    const centerTarget = centeredDivider
      && dividerDistanceFromScreenCenter(centeredDivider, contentRect) <= 1
      ? centeredDivider.ratio
      : null

    const paint = (clientX, clientY) => {
      const point = clientPointToLayout({ x: clientX, y: clientY }, contentSpace)
      const pointerAxis = dir === 'row'
        ? point.x
        : point.y
      const raw = divider.span > 0
        ? divider.ratio + (pointerAxis - startAxis) / divider.span
        : 0.5
      const snap = snapRatioToScreenCenter(raw, centerTarget, divider.span, centerSnapped)
      centerSnapped = snap.snapped
      const proj = projectLayout(workspace, mode, contentRect, { splitId, ratio: snap.ratio })
      committed = proj.dividers.find(d => d.splitId === splitId)?.ratio ?? committed
      for (const paneId of proj.visibleLeaves) {
        const rect = proj.rects[paneId]
        const els = paneEls.get(paneId)
        if (!rect || !els) continue
        if (els.wrapper) setRect(els.wrapper, contentRectOfPane(rect))
        if (els.strip) setRect(els.strip, { x: rect.x, y: rect.y, w: rect.w, h: stripH() })
      }
      for (const d of proj.dividers) {
        const el = dividerEls.get(d.splitId)
        if (!el) continue
        setRect(el, dividerHitRect(d))
        el.setAttribute('aria-valuenow', String(Math.round(d.ratio * 100)))
        el.toggleAttribute('data-center-snapped', d.splitId === splitId && centerSnapped)
      }
    }

    let finished = false
    let rafId = 0
    let lastX = 0
    let lastY = 0
    // rAF-coalesce the imperative repaint: a pointermove can fire several times
    // per frame, and each paint re-projects and resizes BOTH panes' live chat/app
    // wrappers. One paint per frame keeps a mid-range phone smooth.
    const onMove = (ev) => {
      lastX = ev.clientX
      lastY = ev.clientY
      if (rafId) return
      rafId = requestAnimationFrame(() => { rafId = 0; paint(lastX, lastY) })
    }
    // Teardown is bound to WINDOW (not the divider handle) and also runs on
    // lostpointercapture/blur: an out-of-band tree change — a chat/app delete or
    // an incoming agent placement — can unmount THIS split's handle mid-drag, and
    // handle-bound listeners would then never fire, leaving body user-select stuck
    // 'none' and the whole app unselectable until the next completed drag (finding:
    // stuck user-select on divider unmount). setPointerCapture'd events still
    // bubble to window while the handle lives; when it unmounts, lostpointercapture
    // routes here. A splitId that vanished makes SET_RATIO a safe no-op.
    const end = () => {
      if (finished) return
      finished = true
      if (rafId) { cancelAnimationFrame(rafId); rafId = 0 }
      window.removeEventListener('pointermove', onMove)
      window.removeEventListener('pointerup', end)
      window.removeEventListener('pointercancel', end)
      window.removeEventListener('lostpointercapture', end)
      window.removeEventListener('blur', end)
      try { handle.releasePointerCapture(e.pointerId) } catch { /* released */ }
      handle.removeAttribute('data-center-snapped')
      document.body.style.userSelect = prevUserSelect
      dispatchWorkspace({ type: 'SET_RATIO', splitId, ratio: committed })
    }
    window.addEventListener('pointermove', onMove)
    window.addEventListener('pointerup', end)
    window.addEventListener('pointercancel', end)
    window.addEventListener('lostpointercapture', end)
    window.addEventListener('blur', end)
  }, [contentElRef, dispatchWorkspace, mode, contentRect, projection, workspace])

  const onDividerKeyDown = useCallback((e, divider) => {
    const step = e.shiftKey ? 0.10 : ARROW_STEP_RATIO
    const grow = divider.dir === 'row'
      ? { ArrowRight: step, ArrowLeft: -step }
      : { ArrowDown: step, ArrowUp: -step }
    let ratio = divider.ratio
    if (e.key in grow) ratio += grow[e.key]
    else if (e.key === 'Home') ratio = 0.1
    else if (e.key === 'End') ratio = 0.9
    else if (e.key === 'Enter') ratio = 0.5
    else return
    e.preventDefault()
    dispatchWorkspace({ type: 'SET_RATIO', splitId: divider.splitId, ratio })
  }, [dispatchWorkspace])

  const resetDivider = useCallback((divider) => {
    dispatchWorkspace({ type: 'SET_RATIO', splitId: divider.splitId, ratio: 0.5 })
  }, [dispatchWorkspace])

  const canFocusPane = Object.keys(workspace.panes).length > 1

  return (
    <div className="workspace__chrome" data-workspace-chrome inert={inert || undefined}>
      {projection.visibleLeaves.map(paneId => {
        const pane = workspace.panes[paneId]
        const rect = projection.rects[paneId]
        if (!pane || !rect) return null
        return (
          <PaneStrip
            key={paneId}
            pane={pane}
            paneRect={rect}
            focused={paneId === workspace.focusedPaneId}
            labelForTab={labelForTab}
            resultForTab={resultForTab}
            onActivate={activateTab}
            onClose={onCloseTab}
            onFocus={focusPane}
            onTabContextMenu={onTabContextMenu}
            canFocusPane={canFocusPane}
            paneFocused={focusedPaneViewId === paneId}
            onTogglePaneFocus={onTogglePaneFocus}
            revealKey={revealKey}
            viewTransitionStyle={modeViewTransitionStyle('strip', paneId, paneId)}
          />
        )
      })}

      {projection.dividers.map(divider => (
        <Divider
          key={divider.splitId}
          divider={divider}
          onPointerDown={beginDrag}
          onKeyDown={onDividerKeyDown}
          onDoubleClick={resetDivider}
        />
      ))}
    </div>
  )
}
