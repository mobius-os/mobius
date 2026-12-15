import test from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { withChatArchive, withPendingChatArchives } from '../chatListProjection.js'

const css = readFileSync(
  new URL('../workspace.css', import.meta.url),
  'utf8',
)
const shell = readFileSync(new URL('../Shell.jsx', import.meta.url), 'utf8')

const shellChatLifecycle = readFileSync(
  new URL('../useShellChatRunLifecycle.js', import.meta.url),
  'utf8',
)
const app = readFileSync(new URL('../../../App.jsx', import.meta.url), 'utf8')
const index = readFileSync(new URL('../../../../index.html', import.meta.url), 'utf8')
const appFrameCache = readFileSync(
  new URL('../useAppFrameCache.js', import.meta.url),
  'utf8',
)
const workspaceSession = readFileSync(
  new URL('../useWorkspaceSession.js', import.meta.url),
  'utf8',
)
const shellBrand = readFileSync(new URL('../ShellBrand.jsx', import.meta.url), 'utf8')
const newChatLanding = readFileSync(new URL('../NewChatLanding.jsx', import.meta.url), 'utf8')
const chatView = readFileSync(new URL('../../ChatView/ChatView.jsx', import.meta.url), 'utf8')
const chatInputBar = readFileSync(new URL('../../ChatView/ChatInputBar.jsx', import.meta.url), 'utf8')
const composerPopover = readFileSync(new URL('../../ChatView/ComposerPopover.jsx', import.meta.url), 'utf8')
const workspaceViewSrc = readFileSync(new URL('../workspaceView.js', import.meta.url), 'utf8')
const modeViewTransitionSrc = readFileSync(new URL('../useModeViewTransition.js', import.meta.url), 'utf8')
const modeControllerSrc = readFileSync(new URL('../useModeController.js', import.meta.url), 'utf8')
const drawer = readFileSync(new URL('../../Drawer/Drawer.jsx', import.meta.url), 'utf8')
const pinnedItemMutations = readFileSync(new URL('../../Drawer/usePinnedItemMutations.js', import.meta.url), 'utf8')
const itemMenuGestures = readFileSync(
  new URL('../../Drawer/useItemMenuGestures.js', import.meta.url),
  'utf8',
)
const drawerItemActionMenu = readFileSync(
  new URL('../../Drawer/DrawerItemActionMenu.jsx', import.meta.url),
  'utf8',
)
const contextMenuOutsideDismiss = readFileSync(
  new URL('../../../hooks/useContextMenuOutsideDismiss.js', import.meta.url),
  'utf8',
)
const paneModelSrc = readFileSync(new URL('../paneModel.js', import.meta.url), 'utf8')
const chrome = readFileSync(new URL('../WorkspaceChrome.jsx', import.meta.url), 'utf8')
const dragBinding = readFileSync(new URL('../useWorkspaceDrag.js', import.meta.url), 'utf8')
const paneStrip = readFileSync(new URL('../PaneStrip.jsx', import.meta.url), 'utf8')
const settingsView = readFileSync(
  new URL('../../SettingsView/SettingsView.jsx', import.meta.url), 'utf8',
)
const walkthrough = readFileSync(
  new URL('../../Walkthrough/WalkthroughOverlay.jsx', import.meta.url), 'utf8',
)
const walkthroughCss = readFileSync(
  new URL('../../Walkthrough/WalkthroughOverlay.css', import.meta.url), 'utf8',
)

test('the workspace menu avoids an oversized border-and-shadow card', () => {
  const rule = css.match(/\.workspace__menu\s*\{[\s\S]*?\}/)?.[0] || ''
  assert.match(rule, /border:\s*1px/)
  assert.match(rule, /box-shadow:\s*0 4px 8px/)
  assert.doesNotMatch(rule, /box-shadow:[^;]*(?:1[6-9]|[2-9]\d)px/)
})

test('the app catalog runs the bounded storage cutover before any app opens', () => {
  assert.match(shell, /migrateLegacyAppFrameStorage/)
  assert.match(shell,
    /const apps = appsQuery\.data \?\? EMPTY_LIST[\s\S]*?useEffect\(\(\) => \{[\s\S]*?for \(const app of apps\) migrateLegacyAppFrameStorage\(app\.id, app\.slug\)[\s\S]*?\}, \[apps\]\)/)
  const checkpoint = shell.slice(
    shell.indexOf('const apps = appsQuery.data ?? EMPTY_LIST'),
    shell.indexOf('const artifactsAppId'),
  )
  assert.doesNotMatch(checkpoint, /renderedAppIds/)
})

test('the workspace tab menu stays close-only, edge-clamped, and keyboard navigable', () => {
  const menuMarkup = shell.slice(
    shell.indexOf('{tabMenu &&'),
    shell.indexOf('</HistoryDismissProvider>'),
  )
  assert.match(shell, /aria-label="Tab actions"/)
  assert.match(menuMarkup, /Close tab/)
  assert.match(menuMarkup, /Close all other tabs/)
  assert.match(menuMarkup, /Close tabs to the left/)
  assert.match(menuMarkup, /Close tabs to the right/)
  assert.doesNotMatch(
    menuMarkup,
    /type: 'MOVE_TAB'|type: 'CLOSE_PANE'|Split |Move to |Close pane/,
  )
  assert.match(shell, /placeContextMenu\(\{/)
  assert.match(shell, /event\.key === 'ArrowDown'/)
  assert.match(shell, /querySelector\('\[role="menuitem"\]'\)\?\.focus\(\)/)
  assert.match(shell, /tabMenuReturnFocusRef\.current = event\.currentTarget/)
  assert.match(shell, /returnTarget\?\.focus\?\.\(\{ preventScroll: true \}\)/)
  assert.match(shell, /const openTabMenuAt = useCallback/)
  assert.match(shell, /const openTabMenuAtRef = useRef\(openTabMenuAt\)/)
  assert.match(shell, /\{tabMenu &&/)
  assert.doesNotMatch(shell, /tabActionsAvailable/)
  assert.match(shell, /useContextMenuOutsideDismiss\(\{[\s\S]*?open: Boolean\(tabMenu\)/)
  assert.doesNotMatch(shell, /workspace__menu-handle|workspace__menu-header|workspace__menu-close/)
  assert.doesNotMatch(css, /workspace__menu-handle|workspace__menu-header|workspace__menu-close|workspace-tab-sheet-in/)
})

test('an implicit home tab does not engage the single-pane tab strip', () => {
  // Only a fallback workspace may be treated as implicit. A valid one-leaf
  // single-screen blob intentionally has an empty legacy mirror; resetting it
  // on a deep link would silently change its view mode back to builder.
  assert.match(workspaceSession, /const replaceImplicitBootTab = !blobValid\s*\n?\s*&& Object\.keys\(workspace\.panes\)\.length === 1/)
  assert.doesNotMatch(shell, /tabStripEngaged/)
  assert.match(shell, /const tabStripVisible = !immersiveActive\s*\n?\s*&& effectiveViewMode === 'panes'\s*\n?\s*&& openTabs\.length >= 1/)
  assert.doesNotMatch(shell, /mobius-open-tabs|flattenRollbackPriority|writeOpenTabs/)
  // v2 DELETED the legacy sole-tab "unpin" shortcut (deletion list): the sole-tab
  // close is always a real CLOSE_TAB now, so an emptied builder auto-returns to
  // single. The ONE unified close takes a tab object + opts (INV 13).
  assert.doesNotMatch(shell, /openTabs\.length === 1 && kind !== 'settings'/)
  assert.match(shell, /const closeTab = useCallback\(\(tab, \{ reason \} = \{\}\)/)
})

test('the canonical workspace snapshot survives a closed PWA relaunch', () => {
  assert.match(shell, /const workspaceStorage = isSharedBrowserAccess \? sharedWorkspaceStorage : ownerStore\(\)/)
  assert.match(shell, /const tabStorage = isSharedBrowserAccess \? sharedWorkspaceStorage : sessionStore\(\)/)
  assert.match(
    shell,
    /useWorkspaceSession\(\{\s*storage: workspaceStorage,\s*legacyStorage: sharedBrowserAccess \? null : tabStorage,\s*recoveringFromCrash,\s*\}\)/,
    'owner durability and one-time migration remain canonical; guest storage is separate',
  )
  assert.doesNotMatch(
    shell,
    /sessionStorage\.setItem\(paneModel\.STORAGE_KEY/,
  )
  assert.match(
    workspaceSession,
    /storage\.setItem\(\s*paneModel\.STORAGE_KEY,\s*paneModel\.serializeWorkspace\(workspace\)/,
  )
})

test('the drop preview reads as a 2px accent outline over a faint neutral fill, and morphs', () => {
  const rule = css.match(/\.workspace__drop-preview\s*\{[\s\S]*?\}/)?.[0] || ''
  assert.match(rule, /position:\s*fixed/)
  assert.match(rule, /border:\s*2px solid var\(--accent\)/)
  assert.match(rule, /background:\s*color-mix\(in srgb, var\(--text\) 6%, transparent\)/)
  assert.match(rule, /border-radius:\s*10px/)
  // First-appear fade (60ms) + zone-to-zone morph (90ms cubic-bezier) — the faster
  // morph makes the larger uncapped bands feel even more responsive.
  assert.match(rule, /opacity 60ms/)
  assert.match(rule, /90ms cubic-bezier\(0\.2, 0, 0, 1\)/)
  const previewZ = Number(rule.match(/z-index:\s*(\d+)/)?.[1] || 0)
  const shieldRule = css.match(/\.workspace__drag-shield\s*\{[\s\S]*?\}/)?.[0] || ''
  const chipRule = css.match(/\.workspace__drag-chip\s*\{[\s\S]*?\}/)?.[0] || ''
  const shieldZ = Number(shieldRule.match(/z-index:\s*(\d+)/)?.[1] || 0)
  const chipZ = Number(chipRule.match(/z-index:\s*(\d+)/)?.[1] || 0)
  assert.ok(previewZ > shieldZ && previewZ < chipZ,
    'the landing marker stays above the drag layer and below its label')
  assert.match(dragBinding, /document\.body\.appendChild\(previewEl\)/)
  assert.match(dragBinding, /clientPointToLayout\(\{\s*x: box\.clientLeft,/)
  assert.match(dragBinding, /value \* box\.zoom/,
    'content-local lengths cross into the fixed root layout exactly once')
  assert.doesNotMatch(dragBinding, /clientDeltaToLayout/)
  assert.match(dragBinding, /contentElRef\.current\?\.closest\?\.\('\.shell'\)/)
  assert.match(dragBinding, /refreshSceneStrips\(scene, box\)/,
    'the live frame follows the Builder strip that mounted after preview reveal')
  assert.match(dragBinding, /renderPreview\(next, box\)/,
    'the frame passes its existing geometry read into preview rendering')
})

test('the strip caret variant drops the fill and border for a solid bar', () => {
  const rule = css.match(/\.workspace__drop-preview--caret\s*\{[\s\S]*?\}/)?.[0] || ''
  assert.match(rule, /border:\s*none/)
  assert.match(rule, /background:\s*var\(--accent\)/)
})

test('the drag chip is a pointer-transparent fixed layer with a [hidden] guard', () => {
  const rule = css.match(/\.workspace__drag-chip\s*\{[\s\S]*?\}/)?.[0] || ''
  assert.match(rule, /position:\s*fixed/)
  assert.match(rule, /pointer-events:\s*none/)
  assert.match(css, /\.workspace__drag-chip\[hidden\]\s*\{\s*display:\s*none/)
})

test('the drag layer covers the viewport visually but can never block navigation', () => {
  const rule = css.match(/\.workspace__drag-shield\s*\{[\s\S]*?\}/)?.[0] || ''
  assert.match(rule, /position:\s*fixed/)
  assert.match(rule, /inset:\s*0/)
  assert.match(rule, /pointer-events:\s*none/)
  assert.match(rule, /cursor:\s*grabbing/)
  // The visual layer may out-layer the drawer, but pointer capture — not this
  // transparent DOM node — owns a live drag. An orphaned layer therefore cannot
  // leave a visible drawer untappable.
  const z = Number(rule.match(/z-index:\s*(\d+)/)?.[1] || 0)
  assert.ok(z >= 100, `drag layer z-index ${z} must paint above the drawer (95)`)
})

test('reduced motion makes the drop preview instant', () => {
  const block = css.match(/@media \(prefers-reduced-motion: reduce\)\s*\{[\s\S]*?\n\}/)?.[0] || ''
  assert.match(block, /\.workspace__drop-preview\s*\{\s*transition:\s*none/)
})

test('the retired first-use drag hint cannot reappear in the shell', () => {
  assert.doesNotMatch(shell, /workspaceCoachmarkVisible|Drag a tab to move or split it/)
  assert.doesNotMatch(css, /\.workspace__coachmark/)
})

test('genuine hidden failures have durable red drawer attention while restart parks stay neutral', () => {
  assert.match(shell, /failedChatIds\(chats, visibleChatIds\)/)
  assert.match(shell, /invalidateShellListCache\('chats'\)\.then\(refreshChats\)/)
  assert.match(shell, /api\.chats\.markFailureSeen/)
  assert.match(drawer, /needsOwnerInput[\s\S]*streaming[\s\S]*waiting[\s\S]*failed[\s\S]*building/)
  assert.match(drawer, /<DrawerStatusMarker/)
  // Accessible marker names and recovery/failure precedence are mounted in dependencyPresentation.test.js.
  const failureRule = statusBadgeCss.match(/\.status-badge--failed\s*\{[\s\S]*?\}/)?.[0] || ''
  assert.match(failureRule, /color:\s*var\(--danger\)/)
  assert.match(statusBadgeCss, /\.status-badge__mark:not\(\.status-badge__mark--glyph\)::before\s*\{[\s\S]*?border-radius:\s*50%/)
  assert.match(drawer, /recoveryLabel, failed, building, attentionDot/)
  const recoveryRule = statusBadgeCss.match(/\.status-badge--recovery \.status-badge__mark\s*\{[\s\S]*?\}/)?.[0] || ''
  assert.match(recoveryRule, /border:/)
  assert.doesNotMatch(recoveryRule, /--danger/)
})

test('post-drag click suppression is source-scoped and expires on fresh input', () => {
  assert.match(dragBinding, /function suppressNextSourceClick\(sourceEl\)/)
  assert.match(dragBinding, /path\.includes\(sourceEl\)/)
  assert.match(dragBinding, /if \(!belongsToSource\) return/)
  assert.match(dragBinding, /window\.addEventListener\('pointerdown', clear, true\)/)
  assert.match(dragBinding, /window\.removeEventListener\('pointerdown', clear, true\)/)
  assert.match(dragBinding, /suppressNextSourceClick\(srcEl\)/)
})

test('the undo chord defers to focused inputs', () => {
  assert.match(shell, /isEditableTarget\(document\.activeElement\)/)
  assert.match(shell, /dispatchWorkspace\(\{ type: 'UNDO_LAST' \}\)/)
})

test('the first-run walkthrough remains dismissible in a short landscape viewport wider than 520px', () => {
  const shortLandscape = { width: 700, height: 360 }
  assert.ok(shortLandscape.width > 520)
  assert.ok(shortLandscape.height < 520)

  const baseCardRule = walkthroughCss.match(/\.wt__card\s*\{[\s\S]*?\n\}/)?.[0] || ''
  assert.match(
    baseCardRule,
    /max-height:\s*calc\(100dvh - 80px - env\(safe-area-inset-top,\s*0px\)\)/,
    'the viewport-height cap must apply outside the phone-width media query',
  )
  assert.match(baseCardRule, /overflow-y:\s*auto/,
    'clipped actions must remain reachable by scrolling')
  assert.match(baseCardRule, /overscroll-behavior:\s*contain/,
    'scrolling the coach card must not move the workspace behind it')
  assert.doesNotMatch(baseCardRule, /overflow:\s*hidden/,
    'the width-independent card rule must never clip its final actions')
})

test('the authenticated shell offers a keyboard skip link', () => {
  assert.match(shell, /href="#main-content"/)
  assert.match(shell, /event\.preventDefault\(\)[\s\S]*?contentElRef\.current\?\.focus\(\{ preventScroll: true \}\)/)
  assert.match(
    shell,
    /<main\s+[\s\S]*?className=\{`shell__content\$\{shellTabStripVisible[\s\S]*?id="main-content"[\s\S]*?tabIndex=\{-1\}/,
  )
})

test('drawer lists distinguish loading, error, and confirmed empty data', () => {
  assert.match(shell, /appsStatus=\{appsStatus\}/)
  assert.match(shell, /chatsStatus=\{chatsStatus\}/)
  assert.match(drawer, /chatsStatus === 'loading' \|\| appsStatus === 'loading'/)
  assert.match(drawer, /chatsStatus === 'error' \|\| appsStatus === 'error'/)
  assert.match(drawer, /Loading \{showingArchived \? 'archived chats' : 'recents'\}…/)
  assert.match(drawer, /\{showingArchived \? 'Archived chats' : 'Recents'\} unavailable\./)
  assert.match(drawer, /No archived chats\. Archive one from its menu to file it here\./)
  assert.match(drawer, /Nothing recent yet/)
})

test('a pointer press switches drawer lists without leaving a latent keyboard ring', () => {
  const tab = drawer.match(/<button\s+type="button"\s+role="tab"[\s\S]*?>\n/)?.[0] ?? ''
  assert.match(tab, /data-list-tab=\{tab\}/)
  assert.match(tab, /onMouseDown=\{event => event\.preventDefault\(\)\}/)
  assert.match(tab, /onClick=\{\(\) => selectListTab\(tab\)\}/)
})

test('a crashed app pane is isolated by a per-pane ErrorBoundary', () => {
  // The AppCanvas wrapper is wrapped in its own LazySurface (an inline
  // ErrorBoundary by default) so one canvas throw or failed chunk download
  // degrades locally instead of replacing the whole shell.
  assert.match(
    shell,
    /<LazySurface[^>]*key=\{`ab-\$\{id\}`\}[^>]*label="app"[^>]*recoveryKey=\{`app:\$\{id\}`\}/,
  )
})

test('the divider drag tears down from the window, surviving a mid-drag unmount', () => {
  // Window-bound listeners + a lostpointercapture teardown restore body
  // user-select even if the divider handle unmounts mid-drag.
  assert.match(chrome, /window\.addEventListener\('lostpointercapture', end\)/)
  assert.match(chrome, /document\.body\.style\.userSelect = prevUserSelect/)
})

test('the context menu offers pane-scoped bulk close actions only when useful', () => {
  assert.match(shell, /const hasSiblingTabs = Boolean\(menuPane && menuPane\.tabs\.length > 1\)/)
  assert.match(shell, /type: 'CLOSE_OTHER_TABS',[\s\S]*?tabKey: tabMenu\.tabKey/)
  assert.match(shell, /Close all other tabs/)
  assert.match(shell, /const hasTabsToLeft = Boolean\(/)
  assert.match(shell, /type: 'CLOSE_TABS_TO_LEFT',[\s\S]*?tabKey: tabMenu\.tabKey/)
  assert.match(shell, /Close tabs to the left/)
  assert.match(shell, /const hasTabsToRight = Boolean\(/)
  assert.match(shell, /type: 'CLOSE_TABS_TO_RIGHT',[\s\S]*?tabKey: tabMenu\.tabKey/)
  assert.match(shell, /Close tabs to the right/)
})

test('tab labels resolve through memoized id Maps, not per-render linear scans', () => {
  // labelForTab and the single-pane strip use O(1) Map lookups keyed by id.
  assert.match(shell, /const chatById = useMemo/)
  assert.match(shell, /const appById = useMemo/)
  assert.match(shell, /chatById\.get\(tab\.id\)/)
  assert.doesNotMatch(shell, /chats\.find\(c => String\(c\.id\) === tab\.id\)/)
})

test('the divider and drag paths coalesce their per-move work into a rAF', () => {
  assert.match(chrome, /rafId = requestAnimationFrame\(\(\) => \{ rafId = 0; paint/)
  assert.match(dragBinding, /moveRAF = requestAnimationFrame\(doMoveWork\)/)
})

test('paned wrappers carry NO layout-property transition and NO resize guard (v2)', () => {
  // v2 (exit-presentation): the 180ms geometry bloom, BOTH guard classes
  // (workspace--container-resizing / workspace--divider-dragging), and the 200ms
  // ResizeObserver timer are DELETED. A mode beat animates transform only, and a
  // divider drag writes rects imperatively — there is no layout interpolation to
  // suppress, so discrete commits simply snap.
  const rule = css.match(/\.shell__view--paned\s*\{[\s\S]*?\}/)?.[0] || ''
  assert.doesNotMatch(rule, /transition:/)
  assert.doesNotMatch(css, /workspace--container-resizing/)
  assert.doesNotMatch(css, /workspace--divider-dragging/)
  assert.doesNotMatch(shell, /workspace--container-resizing/)
  assert.doesNotMatch(chrome, /workspace--divider-dragging/)
})

test('strips sit above dividers so the 44px grab never occludes a tab', () => {
  const rule = css.match(/\.workspace__strip\s*\{[\s\S]*?\}/)?.[0] || ''
  assert.match(rule, /z-index:\s*5/)
})

test('divider hover feedback stays compositor-only', () => {
  const rule = css.match(/\.workspace__divider-bar\s*\{[\s\S]*?\}/)?.[0] || ''
  assert.match(rule, /transition:\s*background 120ms ease, transform 120ms ease/)
  assert.doesNotMatch(rule, /transition:[^;]*(?:width|height)/)
  assert.match(css, /workspace__divider--v:focus-visible \.workspace__divider-bar,[\s\S]*?transform: scaleX\(3\)/)
  assert.match(css, /workspace__divider--h:focus-visible \.workspace__divider-bar,[\s\S]*?transform: scaleY\(3\)/)
})

test('divider drag exposes the sticky screen-center snap without React work per frame', () => {
  assert.match(chrome, /const centerCandidate = screenCenterRatio\(divider, contentRect\)/)
  assert.match(chrome, /snapRatioToScreenCenter\(raw, centerTarget, divider\.span, centerSnapped\)/)
  assert.match(chrome, /toggleAttribute\('data-center-snapped'/)
  assert.match(css, /workspace__divider\[data-center-snapped\] \.workspace__divider-bar/)
})

test('pane strips use a complete horizontal tab keyboard and ownership contract', () => {
  assert.match(paneStrip, /export function stripKeyDown/)
  assert.match(paneStrip, /tabIndex=\{active \? 0 : -1\}/)
  assert.match(paneStrip, /\(i \+ 1\) % buttons\.length/)
  assert.match(paneStrip, /\(i - 1 \+ buttons\.length\) % buttons\.length/)
  assert.doesNotMatch(paneStrip, /e\.key === 'ArrowDown'/)
  assert.doesNotMatch(paneStrip, /e\.key === 'ArrowUp'/)
  assert.match(paneStrip, /if \(neighbour\) neighbour\.focus\(\)/)
  assert.match(paneStrip, /document\.querySelector\('\.shell__brand'\)\?\.focus\(\)/)
  assert.match(paneStrip, /aria-controls=\{role === 'tab' \? controlsId : undefined\}/)
  assert.match(paneStrip, /export function paneTabDomId/)
  assert.match(paneStrip, /export function panePanelDomId/)
  assert.match(shell, /role=\{paned \? 'tabpanel' : undefined\}/)
  assert.match(shell, /aria-labelledby=\{paned \? paneTabDomId\(paned\.paneId, tabKey\) : undefined\}/)
  // Both containers route their keydown through the shared roving helper.
  assert.match(paneStrip, /stripKeyDown\(e, pane\.tabs, onClose\)/)
  assert.match(shell, /stripKeyDown\(e, openTabs,/)
})

test('middle-click closes a tab through the shared close path (web/desktop only)', () => {
  // auxclick with button 1 routes to the SAME onClose the ✕ uses — no parallel
  // close mechanism (identical undo/history semantics). Shared by both strips
  // because PaneTab is the one tab implementation.
  assert.match(paneStrip, /onAuxClick=\{\(e\) => \{ if \(e\.button === 1\) \{ e\.preventDefault\(\); onClose\(\) \} \}\}/)
  // mousedown button 1 is prevented so the platform autoscroll circle never shows.
  assert.match(paneStrip, /onMouseDown=\{\(e\) => \{ if \(e\.button === 1\) e\.preventDefault\(\) \}\}/)
  // A middle press can never arm a drag: the drag hook bails on any non-primary
  // mouse button before it reads data-drag-key.
  assert.match(dragBinding, /if \(e\.pointerType === 'mouse' && e\.button !== 0\) return/)
})

test('the single-pane strip derives active from the workspace, retiring isTabActive', () => {
  assert.match(shell, /active = key === focusedActiveKey/)
  // No live CALL to the retired legacy-triple predicate.
  assert.doesNotMatch(shell, /tabModel\.isTabActive\(/)
  assert.doesNotMatch(paneStrip, /isTabActive\(/)
})

test('builder mode has no extra top-right pane affordance', () => {
  assert.doesNotMatch(chrome, /Layers|Show panes|workspace__pane-chip|workspace__sheet/)
  assert.doesNotMatch(css, /\.workspace__pane-chip|\.workspace__sheet/)
})

test('workspace mutations update the undo slot silently, with no notice', () => {
  // The reducer still mints an undo slot every mutation (its own tests lock
  // that), but the shell no longer surfaces a "Moved X · Undo" / agent-placement
  // notice — the owner found them noisy. Recovery is the Cmd/Ctrl+Z chord.
  assert.doesNotMatch(shell, /wsUndo:\s*true/)
  assert.doesNotMatch(shell, /notifyShell\([^)]*(?:Moved|arranged)/)
  // The chord itself must remain.
  assert.match(shell, /dispatchWorkspace\(\{ type: 'UNDO_LAST' \}\)/)
})

test('pane chrome carries no always-on focus ring or underline', () => {
  // No persistent ring element or its stylesheet rule.
  assert.doesNotMatch(chrome, /data-focus-ring/)
  assert.doesNotMatch(chrome, /workspace__focus-ring/)
  assert.doesNotMatch(css, /\.workspace__focus-ring\s*\{/)
  // The active tab is a fill only: no accent edge, ring or shadow in any pane,
  // and an unfocused pane's active tab drops even the fill.
  assert.doesNotMatch(css, /\.shell__tab--active\s*\{[^}]*(box-shadow|border-color: color-mix)/)
  assert.doesNotMatch(shellCss, /\.shell__tab--active\s*\{[^}]*var\(--accent\)/)
  assert.match(css, /\.workspace__strip:not\(\.workspace__strip--focused\) \.shell__tab--active\s*\{\s*background: transparent;/)
})

test('keyboard pane focus is visible but stays off for mouse and touch', () => {
  // A keyboard-only outline on the pane's strip — never an always-on ring.
  assert.match(css, /\.workspace__strip:has\(\.shell__tab-open:focus-visible\)\s*\{[\s\S]*?outline:/)
})

// ── Builder-mode control + logo shortcuts ──────────────────────────────────

const logoGestureSrc = readFileSync(new URL('../useLogoModeGesture.js', import.meta.url), 'utf8')
const shellCss = readFileSync(new URL('../Shell.css', import.meta.url), 'utf8')
const drawerCss = readFileSync(new URL('../../Drawer/Drawer.css', import.meta.url), 'utf8')
const statusBadgeCss = readFileSync(new URL('../../ui/StatusBadge.css', import.meta.url), 'utf8')

test('the docked sidebar offsets only direct shell layout rows', () => {
  // Pane strips reuse .shell__tabstrip inside .shell__content. A descendant
  // selector would apply the 320px sidebar margin twice and detach every strip
  // from the pane rectangle that owns it.
  assert.match(shellCss, /\.shell--drawer-docked > \.shell__tabstrip,/)
  assert.match(shellCss, /\.shell--drawer-docked > \.shell__content/)
  // Both full-bleed games and app-owned bar collapse use the shared hidden-bar
  // layout owner; either must release the docked drawer's reserved width.
  assert.match(shellCss, /\.shell--barhidden\.shell--drawer-docked > \.shell__tabstrip,/)
  assert.match(shellCss, /\.shell--barhidden\.shell--drawer-docked > \.shell__content/)
  assert.doesNotMatch(shellCss, /\.shell--drawer-docked \.shell__tabstrip/)
})

test('the header never grows a standalone pane-mode icon', () => {
  assert.match(shell, /<header\s+[\s\S]*?className="shell__bar"/)
  // Owner contract: hold/swipe the top-left Möbius brand or drag from the drawer.
  // A second top-right affordance is redundant and must not quietly return.
  assert.doesNotMatch(shell, /PanelsTopLeft|shell__mode-toggle|Use panes|Use single screen/)
  assert.doesNotMatch(shell, /ViewModeToggle|shell__viewmode/)
  assert.doesNotMatch(shellCss, /\.shell__(?:mode-toggle|viewmode)\b/)
})

test('the SINGLE tap keeps its drawer job — instant, NO setTimeout on the tap path', () => {
  // The brand button is the drawer trigger; onClick toggles it synchronously after
  // a suppressed-gesture check, with zero timers.
  assert.match(shellBrand, /className=\{`shell__brand/)
  assert.match(shellBrand, /aria-expanded=\{navigationOpen\}/)
  const onClick = shellBrand.match(/onClick=\{\(e\) => \{[\s\S]*?\n {8}\}\}/)?.[0] || ''
  assert.match(onClick, /if \(logoGesture\.consumeSuppressedClick\(e\.detail\)\) return/)
  assert.match(onClick, /activateNavigation\(\)/)
  assert.doesNotMatch(onClick, /setTimeout\(/, 'the tap path must carry no timer')
  // A click (mouse, keyboard) and a gesture-resolved touch tap share ONE
  // activation that toggles the drawer synchronously.
  const activation = shellBrand.match(/const activateNavigation = \(\) => \{[\s\S]*?\n {2}\}/)?.[0] || ''
  assert.match(activation, /onToggleNavigation\(\)/)
  assert.doesNotMatch(activation, /setTimeout\(/)
  assert.match(shellBrand, /onTap: activateNavigation/)
})

test('touch taps on the brand bypass the browser gesture, so a hold buzzes exactly once', () => {
  // Chrome Android runs its own long-press on an uncancelled touch and buzzes at
  // ~500ms even with contextmenu prevented, doubling the hold's single pulse.
  // The brand cancels its single-finger touchstart (non-passive) and resolves the
  // tap itself on pointerup, within a thumb-sized slop, never after a hold/swipe.
  assert.match(logoGestureSrc, /el\.addEventListener\('touchstart', onTouchStart, \{ passive: false \}\)/)
  assert.match(logoGestureSrc, /e\.touches\.length === 1 && e\.cancelable\) e\.preventDefault\(\)/)
  assert.match(logoGestureSrc, /const TAP_SLOP_PX = 24/)
  assert.match(logoGestureSrc, /e\.pointerType === 'mouse'\s*\? null/)
  // Hold completion and swipes consume the candidate; a tap re-arms the click guard.
  assert.match(logoGestureSrc, /tapCandidateRef\.current = null\s*\n\s*const receipt = onToggleMode\?\.\('hold'\)/)
  assert.match(logoGestureSrc, /armClickSuppression\(candidate\.pointerId\)\s*\n\s*onTap\?\.\(\)/)
})

test('HOLD (~450ms) and touch swipe-right flip the mode; the hook never touches the drawer', () => {
  // Thresholds + predicates are the pure machine; the hook composes them.
  const machineSrc = readFileSync(new URL('../logoHoldMachine.js', import.meta.url), 'utf8')
  assert.match(machineSrc, /export const HOLD_MS = 450/)
  assert.match(machineSrc, /export const SWIPE_DX = 28/)
  // The hook drives completion off the rAF loop (no setTimeout), fires the mode
  // flip, and marks the click suppressed so the gesture never also opens the drawer.
  assert.match(logoGestureSrc, /p >= 1\) \{ completeHold\(\); return \}/)
  assert.doesNotMatch(logoGestureSrc, /setTimeout\(/, 'no timer — the rAF loop owns the hold')
  // pointerType gates the swipe (finding F12): mouse drags classify as cancel.
  assert.match(logoGestureSrc, /decidePointerMove\(dx, dy, press\.pointerType\)/)
  assert.match(logoGestureSrc, /decision === 'swipe'/)
  // The gesture threads the HONEST cause (finding F13): 'hold' on a completed hold,
  // 'swipe' on a swipe — never a bare onToggleMode?.() that the controller mislabels.
  assert.match(logoGestureSrc, /onToggleMode\?\.\('hold'\)/)
  assert.match(logoGestureSrc, /onToggleMode\?\.\('swipe'\)/)
  assert.match(logoGestureSrc, /endPress\(\{ suppressClick: true \}\)/)
  // Suppresses the native long-press context menu for a FRESH touch/pen (or any
  // live press) so a hold activates builder mode instead of raising a menu.
  assert.match(logoGestureSrc, /\(\(pt === 'touch' \|\| pt === 'pen'\) && fresh\) \|\| pressRef\.current\) e\.preventDefault\(\)/)
  // The hook itself never opens/closes the drawer — that stays the caller's.
  assert.doesNotMatch(logoGestureSrc, /openDrawer|closeDrawer/)
})

test('the press state machine is pointer-captured, keyed, and classified by time+displacement', () => {
  // §5: pointerId stored + pointer capture taken; move/up/cancel ignore other pointers.
  assert.match(logoGestureSrc, /pointerId: e\.pointerId/)
  assert.match(logoGestureSrc, /setPointerCapture\?\.\(e\.pointerId\); capturedPointerRef\.current = e\.pointerId/)
  // Capture is released by id, and only once the pointer is fully done — no live
  // press AND no tap pending — so a drift that abandons the hold keeps capture and
  // a later out-and-back excursion is still delivered here (real Chromium stops
  // routing off-brand moves the moment capture drops).
  assert.match(logoGestureSrc, /releasePointerCapture\?\.\(id\)/)
  assert.match(logoGestureSrc, /if \(!pressRef\.current && !tapCandidateRef\.current\) releaseCapture\(\)/)
  assert.match(logoGestureSrc, /e\.pointerId !== press\.pointerId\) return/)
  assert.match(logoGestureSrc, /if \(pressRef\.current\) return \/\/ a press is already live/)
  // §4: pointerup classifies by elapsed + displacement, not liveness.
  assert.match(logoGestureSrc, /if \(swipeAllowed\(press\.pointerType\) && isSwipeRight\(dx, dy\)\) \{ onToggleMode\?\.\('swipe'\); endPress\(\{ suppressClick: true \}\) \}/)
  // Displacement rules out the mode FLIP only. The flag passed to endPress stays
  // false on the abandon paths so a MOUSE keeps its native-click tap decision, and
  // touch/pen drift still resolves as a tap within the wider tap slop. endPress
  // itself then suppresses the trailing click for touch/pen (the hook owns their
  // activation) while leaving a mouse's alone — see ownsClick.
  assert.match(logoGestureSrc, /else if \(movedBeyondSlop\(dx, dy\)\) \{ endPress\(\{ suppressClick: false \}\); releaseAsTap\(e, candidate\) \}/)
  assert.equal((logoGestureSrc.match(/endPress\(\{ suppressClick: false \}\)/g) || []).length, 5,
    'the abandon paths (move-cancel, up-with-drift, pointercancel, lost capture) plus '
    + 'the plain tap all pass the flag false; endPress owns the touch/pen click')
  // A pen's trailing compat click is owned by the hook, like touch — a rejected pen
  // drag must not ALSO open the drawer through it; a mouse keeps its native click.
  assert.match(logoGestureSrc, /const ownsClick = !!press && \(press\.pointerType === 'touch' \|\| press\.pointerType === 'pen'\)/)
  assert.match(logoGestureSrc, /if \(suppressClick \|\| ownsClick\) armClickSuppression\(press\?\.pointerId\)/)
  assert.match(logoGestureSrc, /else if \(holdComplete\(elapsed\)\) \{ completeHold\(\) \}/)
  // §6: a drawer-open from any path cancels a live hold.
  assert.match(logoGestureSrc, /if \(!drawerOpen\) return[\s\S]*?tapCandidateRef\.current = null\s*\n\s*if \(pressRef\.current\) endPress\(\{ suppressClick: true \}\)/)
  // §13: a keyboard click (detail 0) is never suppressed.
  assert.match(logoGestureSrc, /if \(detail === 0\) return false/)
})

test('completion feedback (SINGLE PULSE): one completion haptic, NO mid-hold ramp ticks', () => {
  // navigator.vibrate is feature-detected (iOS has none → graceful no-op).
  assert.match(logoGestureSrc, /typeof navigator\.vibrate === 'function'/)
  assert.match(logoGestureSrc, /runHoldCompletion\(\{/)
  // Direction is read from the CURRENT mode: entering builder springs, exiting snaps.
  assert.match(logoGestureSrc, /const entering = !builderModeActive/)
  // Owner call 2026-07-19: the mid-hold ramp ticks (50% + 85%) are GONE — three
  // pulses in a ~450ms hold read as a buzzy double/triple tap ("feels like two
  // vibrations instead of one"). No ramp state, no ramp constants anywhere, and
  // the rAF tick loop fires no haptic — the single completion pulse is the ONLY
  // vibration.
  const machineSrc = readFileSync(new URL('../logoHoldMachine.js', import.meta.url), 'utf8')
  assert.doesNotMatch(logoGestureSrc, /rampRef|ramp\.t1|ramp\.t2|RAMP_TICK/)
  assert.doesNotMatch(machineSrc, /RAMP_TICK/)
  const tickBody = logoGestureSrc.match(/const tick = useCallback\(\(\) => \{[\s\S]*?\}, \[[^\]]*\]\)/)?.[0] || ''
  assert.doesNotMatch(tickBody, /vibrate/, 'the hold tick loop fires no haptic — only completeHold does')
  // The spring/snap one-shot is restarted (clear-then-set) and cleared on animationend.
  assert.match(logoGestureSrc, /setFlourish\(''\)\s*\n\s*requestAnimationFrame\(\(\) => setFlourish\(isEntering \? 'igniting' : 'snapping'\)\)/)
  assert.match(logoGestureSrc, /const onAnimationEnd = useCallback\(\(\) => \{ setFlourish\(''\) \}, \[\]\)/)
  // The rAF is cancelled on unmount so a hold in flight can't tick a dead component,
  // and the click guard and its document-level release observer go with it.
  assert.match(logoGestureSrc, /useEffect\(\(\) => \(\) => \{\s*stopRaf\(\); clearClickSuppression\(\); stopOwnerReleaseObserver\(\)\s*\}, \[stopRaf, clearClickSuppression, stopOwnerReleaseObserver\]\)/)
})

test('ShellBrand shows the Staging badge only on the staging launcher side', () => {
  assert.match(shellBrand, /api\.platform\.launcherSide\(\)[\s\S]*?setOnStaging\(value\?\.side === 'staging'\)/)
  assert.match(shellBrand, /\{showWordmark && onStaging && \(\s*<span className="shell__launcher-badge"/)
  // The bar is the size container; with no room for the label (the 58px rail, or a
  // sidebar of 304px or less that would meet search and bell) the pill shrinks to a dot.
  // The query measures the bar's content box (sidebar width minus 25px), so 279px is a 304px sidebar.
  assert.match(shellCss, /\.shell__bar \{\s*container: shell-bar \/ inline-size;/)
  assert.match(shellCss, /@container shell-bar \(max-width: 279px\) \{\s*\.shell__launcher-badge \{[^}]*font-size: 0;/)
  // In the rail the dot sits on the logo's corner; in a narrow sidebar it keeps its own slot.
  assert.match(shellCss, /\.shell:not\(\.shell--drawer-docked\) \.shell__launcher-badge \{[^}]*position: absolute;/)
})

test('ShellBrand isolates gesture state and wires the brand ref + Shift+Enter', () => {
  const handler = shell.match(/const handleToggleViewMode = useCallback\(\(cause\) => \{[\s\S]*?\}, \[[^\]]*\]\)/)?.[0] || ''
  // The toggle builds one captured-scene plan and commits the durable world in the
  // transition callback; there is no Settings conversion call.
  assert.doesNotMatch(handler, /convertSettingsForModeTransition/)
  assert.match(handler, /return modeView\.run\(\{/)
  assert.match(handler, /dispatchWorkspace\(\{ type: 'SET_VIEW_MODE', mode: to \}\)/)
  assert.doesNotMatch(handler, /mode\.toggle/)
  assert.doesNotMatch(handler, /openDrawer|closeDrawer/)
  // The gesture hook receives the toggle + the brand ref (for the ring var). The
  // ref is UNIFIED with the desktop-sidebar focus ref (one ref, both jobs) after
  // the sidebar rebase.
  assert.doesNotMatch(shell, /useLogoModeGesture\(/)
  assert.match(shellBrand, /const ShellBrand = memo\(function ShellBrand/)
  assert.match(shellBrand, /useLogoModeGesture\(\{[\s\S]*?onToggleMode,/)
  assert.match(shell, /<ShellBrand[\s\S]*?brandRef=\{brandButtonRef\}/)
  // The drag-deny vibrate is DEAD (point 15: dragging is building, never denied).
  assert.doesNotMatch(shell, /viewModeVibrateRef|onDragBlocked/)
  // Keyboard path: the discoverable Shift+Enter binding flips the mode
  // (preventDefault keeps it off the drawer).
  assert.match(
    shellBrand,
    /shortcutMatches\(e, SHELL_SHORTCUTS\.toggleBuilder\)/,
  )
  assert.match(shellBrand, /keyboardModeClickRef\.current = true/)
  assert.match(shellBrand, /keyboardModeClickRef\.current && e\.detail === 0/)
})

test('the logo mark IS the indicator (CHARGE): compress on hold + spring/snap + 180° twist + tint + static shared halo', () => {
  const brand = shellCss.match(/\.shell__brand\s*\{[\s\S]*?\}/)?.[0] || ''
  assert.match(brand, /touch-action:\s*pan-y pinch-zoom/)
  assert.match(brand, /-webkit-touch-callout:\s*none/)
  // The conic hold RING is gone — the mark itself is the hold indicator.
  assert.doesNotMatch(shellCss, /\.shell__logo-ring/)
  assert.doesNotMatch(shellCss, /conic-gradient/)
  // Hold COMPRESS: base scale tracks --hold-progress; twist rides an independent
  // rotate property (so compress and twist compose, never clobber).
  const logoRule = shellCss.match(/\.shell__logo\s*\{[\s\S]*?\}/)?.[0] || ''
  assert.match(logoRule, /scale:\s*calc\(1 - var\(--hold-progress, 0\) \* 0\.16\)/)
  assert.match(logoRule, /rotate:\s*var\(--logo-twist, 0deg\)/)
  assert.match(logoRule, /transition:\s*rotate 300ms cubic-bezier/)
  // The 180° twist is a var flip in builder mode (not a transform override).
  assert.match(shellCss, /\.shell__brand--builder \.shell__logo\s*\{[\s\S]*?--logo-twist:\s*180deg/)
  // The wordmark stays in the text colour; the flame carries the builder accent.
  assert.match(shellCss, /\.shell__brand--builder \.shell__wordmark\s*\{[^}]*?color:\s*var\(--text\)/)
  // INSTANT flip (empty tree) completion keeps the immediate ignite/snap (0.84→1);
  // an ANIMATED beat emits is-beat-held instead (round 4 item 1). Polish item 5's
  // same-beat timing survives (280ms ignite, not 480ms).
  assert.match(shellCss, /\.shell__brand\.is-igniting \.shell__logo\s*\{[\s\S]*?animation:\s*shell-logo-ignite 280ms cubic-bezier\(0\.16, 1, 0\.3, 1\)/)
  assert.match(shellCss, /\.shell__brand\.is-snapping \.shell__logo\s*\{[\s\S]*?animation:\s*shell-logo-snap 140ms cubic-bezier\(0\.25, 0\.8, 0\.25, 1\)/)
  assert.match(shellCss, /@keyframes shell-logo-ignite\s*\{[\s\S]*?scale:\s*0\.84[\s\S]*?scale:\s*1/)
  assert.match(shellCss, /@keyframes shell-logo-snap\s*\{[\s\S]*?scale:\s*0\.84/)
  // Round 4 item 1: a HOLD-owned animated beat holds .84 and RELEASES over the
  // terminal --logo-release-ms after --logo-release-delay (both fill), so the mark's
  // first full-size frame lands at completion. Two identical keyframes alternate by
  // epoch parity (a|b) so a retoggle restarts the delay by swapping the name.
  assert.match(shellCss, /\.shell__brand\.is-beat-held-a \.shell__logo\s*\{[\s\S]*?animation:\s*[\s\S]*?shell-logo-beat-release-a[\s\S]*?var\(--logo-release-ms, 120ms\)[\s\S]*?var\(--logo-release-delay, 0ms\)[\s\S]*?both/)
  assert.match(shellCss, /\.shell__brand\.is-beat-held-b \.shell__logo\s*\{[\s\S]*?animation:\s*[\s\S]*?shell-logo-beat-release-b[\s\S]*?var\(--logo-release-ms, 120ms\)[\s\S]*?var\(--logo-release-delay, 0ms\)[\s\S]*?both/)
  assert.match(shellCss, /@keyframes shell-logo-beat-release-a\s*\{[\s\S]*?scale:\s*0\.84[\s\S]*?scale:\s*1/)
  assert.match(shellCss, /@keyframes shell-logo-beat-release-b\s*\{[\s\S]*?scale:\s*0\.84[\s\S]*?scale:\s*1/)
  // Item 5 + round 4 item 1: logo rotate rides --mode-total (the plan's own totalMs)
  // so the twist settles with the panes — for a world reveal, at the end of the
  // pane beat. The wordmark tint keeps pace.
  assert.match(shellCss, /\.shell__bar\[data-mode-phase="entering"\] \.shell__logo\s*\{[\s\S]*?rotate var\(--mode-total, 260ms\) cubic-bezier\(0\.2, 1, 0\.32, 1\)/)
  assert.match(shellCss, /\.shell__bar\[data-mode-phase="exiting"\] \.shell__logo\s*\{[\s\S]*?rotate var\(--mode-total, 220ms\) cubic-bezier\(0\.25, 0\.8, 0\.25, 1\)/)
  assert.match(shellCss, /\.shell__bar\[data-mode-phase="entering"\] \.shell__wordmark \{ transition-duration: 220ms; \}/)
  assert.match(shellCss, /\.shell__bar\[data-mode-phase="exiting"\] \.shell__wordmark \{ transition-duration: 140ms; \}/)
  assert.match(shell, /<header[\s\S]*?className="shell__bar"[\s\S]*?style=\{brandBeatStyle \|\| undefined\}[\s\S]*?data-mode-phase=\{modeView\.active\?\.phase \|\| undefined\}/)
  // Builder mode: the mark carries the flame (below) instead of a drop-shadow;
  // the wordmark keeps its faint static glow. Neither leaf animates itself.
  const builderLogo = shellCss.match(/\.shell__brand--builder \.shell__logo\s*\{[\s\S]*?\}/)?.[0] || ''
  const builderWordmark = shellCss.match(/\.shell__brand--builder \.shell__wordmark\s*\{[\s\S]*?\}/)?.[0] || ''
  assert.doesNotMatch(builderLogo, /filter:/)
  assert.match(builderWordmark, /text-shadow:/)
  assert.match(builderWordmark, /var\(--accent\) 30%/)
  assert.doesNotMatch(`${builderLogo}\n${builderWordmark}`, /animation:|transition:/)
  assert.doesNotMatch(shellCss, /\.shell__brand::after/)
  assert.doesNotMatch(shellCss, /shell__logo-halo|halo-opacity|halo-alpha/)
  assert.doesNotMatch(shellBrand, /useLivingHalo|requestAnimationFrame|logo-halo/)
  // Reduced motion: twist + compression/release snap immediately and spring/snap
  // is skipped (haptic still fires in JS).
  assert.match(shellCss, /\.shell__logo \{ transition: none; \}/)
  // The ignite/snap AND the hold's descriptor-owned beat-release are all disabled
  // under reduced motion (round 4 item 1 — belt-and-braces; is-beat-held is not even
  // emitted since the toggle commits instantly).
  assert.match(shellCss, /\.shell__brand\.is-igniting \.shell__logo,\s*\n\s*\.shell__brand\.is-snapping \.shell__logo,\s*\n\s*\.shell__brand\.is-beat-held-a \.shell__logo,\s*\n\s*\.shell__brand\.is-beat-held-b \.shell__logo \{ animation: none; \}/)
})

test('the brand logo img is pointer-inert so a hold never raises the native image preview', () => {
  // Owner phone report: "sometimes holding the logo opens up the image" - the
  // native long-press image callout/preview. Structural fix: the decorative img
  // (alt="") is pointer-inert so the BUTTON owns every pointer event and the
  // browser never sees a long-pressable image.
  const logoRule = shellCss.match(/\.shell__logo\s*\{[\s\S]*?\}/)?.[0] || ''
  assert.match(logoRule, /pointer-events:\s*none/)
  assert.match(logoRule, /-webkit-touch-callout:\s*none/)
  assert.match(logoRule, /user-select:\s*none/)
  assert.match(logoRule, /-webkit-user-select:\s*none/)
  // The element itself is not draggable (kills the drag-image path).
  assert.match(shellBrand, /<img\s+className="shell__logo"[\s\S]*?draggable=\{false\}[\s\S]*?\/>/)
  // The button suppresses the native contextmenu for a FRESH touch/pen press —
  // recent pointer provenance, not merely a live press — closing the timing race
  // that leaked the native image menu just after a completed hold, while letting
  // a keyboard-invoked contextmenu on the focused brand reach the native menu
  // (provenance expires; keydown clears it).
  // while a press is live — which closes the timing race that leaked the menu: the
  // browser's long-press contextmenu can fire just AFTER the ~450ms hold completes
  // and nulls pressRef, so a press-only guard let the native image menu through.
  assert.match(logoGestureSrc, /const pt = lastPointerTypeRef\.current/)
  assert.match(logoGestureSrc, /\(\(pt === 'touch' \|\| pt === 'pen'\) && fresh\) \|\| pressRef\.current\) e\.preventDefault\(\)/)
})

test('drawer taps pulse the logo and wordmark as one without scaling the button', () => {
  assert.match(shellBrand, /<span className="shell__brand-mark">\s*<span className="shell__logo-wrap">[\s\S]*?<\/span>\s*(\{\/\*[\s\S]*?\*\/\}\s*)?\{showWordmark && <span className="shell__wordmark">Möbius<\/span>\}\s*<\/span>/)
  const pulseRules = shellCss.match(/\.shell__brand\.is-tap-pulse-[ab][^{]+\{/g) || []
  assert.equal(pulseRules.length, 2, 'both keyframes can restart the shared tap pulse')
  for (const selector of pulseRules) assert.match(selector, / \.shell__brand-mark \{$/)
  assert.match(shellBrand, /if \(\/\^shell-brand-tap-\/\.test\(e\.animationName \|\| ''\)\) \{\s*setTapPulse\(''\)/)
})

test('logo pointer provenance EXPIRES so a keyboard context menu reaches the native menu (finding 5)', () => {
  // The touch/pen provenance justifies suppression only within a short window of the
  // pointerdown that stamped it (POINTER_PROVENANCE_MS) — otherwise a keyboard
  // contextmenu (Menu key / Shift+F10) on the focused brand, which has no pointer
  // event, inherits a stale 'touch'/'pen' and is wrongly suppressed (a11y regression).
  assert.match(logoGestureSrc, /const POINTER_PROVENANCE_MS = \d+/)
  assert.match(logoGestureSrc, /lastPointerTypeAtRef\.current = performance\.now\(\)/)
  assert.match(logoGestureSrc, /const fresh = \(performance\.now\(\) - lastPointerTypeAtRef\.current\) < POINTER_PROVENANCE_MS/)
  // A keydown on the brand also clears provenance so the next contextmenu is treated
  // as keyboard-invoked; Shell wires it into the brand's onKeyDown.
  assert.match(logoGestureSrc, /const onKeyDown = useCallback\(\(\) => \{\s*\n?\s*lastPointerTypeRef\.current = ''\s*\n?\s*lastPointerTypeAtRef\.current = 0/)
  assert.match(logoGestureSrc, /onKeyDown, onLostPointerCapture,\s*\n?\s*consumeSuppressedClick/)
  assert.match(shellBrand, /logoGesture\.onKeyDown\(\)/)
})

test('the Builder flame is compositor-only and has no perpetual frame loop', () => {
  // The old living halo wrote CSS vars from a rAF loop every frame, competing
  // with chat scrolling. The flame (owner choice 2026-11-28, "Silk Wick") is
  // pure CSS: no JS loop, no per-frame var writes, and its keyframes animate
  // only transform and opacity so the compositor runs them off the main thread.
  assert.doesNotMatch(shellBrand, /useLivingHalo|haloRef|logo-halo|requestAnimationFrame/)
  assert.doesNotMatch(shell, /haloActive=/)
  assert.doesNotMatch(shellCss, /shell__logo-halo|@keyframes [^{]*halo/)
  // Mounted only in builder mode.
  assert.match(shellBrand, /\{builderModeActive && \(\s*<span className="shell__flame" aria-hidden="true">/)
  const flameKeyframes = shellCss.match(/@keyframes shell-flame-[\w-]+\s*\{[\s\S]*?\n\}/g) || []
  assert.ok(flameKeyframes.length >= 5)
  for (const block of flameKeyframes) {
    const props = [...block.matchAll(/([a-z-]+)\s*:/g)].map(m => m[1])
    for (const prop of props) assert.ok(['transform', 'opacity'].includes(prop), `${prop} in ${block.slice(0, 40)}`)
  }
  assert.doesNotMatch(shellCss.match(/\.shell__flame[\s\S]*?@keyframes shell-flame-kindle/)?.[0] || '', /filter:|blur\(/)
  // Reduced motion keeps a still flame.
  // !important: the pulse :not() guards and per-tongue nth-child rules outrank it.
  assert.match(shellCss, /prefers-reduced-motion[\s\S]*?\.shell__brand \.shell__brand-mark,\s*\.shell__flame,\s*\.shell__flame::before,\s*\.shell__flame-tongue \{ animation: none !important; \}/)
  assert.match(shellCss, /\.shell__brand--builder \.shell__wordmark\s*\{[\s\S]*?text-shadow:/)
})

test('mode changes animate captured scenes rather than live chat layout', () => {
  assert.match(modeViewTransitionSrc, /document\.startViewTransition/)
  assert.match(modeViewTransitionSrc, /flushSync\(\(\) => setActive\(descriptor\)\)[\s\S]*?document\.startViewTransition/)
  assert.match(modeViewTransitionSrc, /document\.startViewTransition\(\(\) => \{[\s\S]*?flushSync\(\(\) => \{[\s\S]*?update\(\)/)
  assert.match(css, /html\[data-mode-view-transition\] \.shell__content \{\s*view-transition-name: mode-workspace;/)
  assert.doesNotMatch(css, /@keyframes shell-mode-slide|data-mode-motion|shell__view--exit-underlay/)
  assert.doesNotMatch(shell, /wrapperMotion|beatParticipants|modeUnderlayKey/)
})

test('entry and exit share one linear document timeline', () => {
  assert.match(modeViewTransitionSrc, /const startTime = document\.timeline\?\.currentTime/)
  assert.match(modeViewTransitionSrc, /animation\.startTime = startTime/)
  assert.match(modeViewTransitionSrc, /duration: durationMs, easing: 'linear', fill: 'both'/)
  assert.match(modeViewTransitionSrc, /direction === 'enter'[\s\S]*?translate3d\(0, 0, 0\)/)
  assert.match(modeViewTransitionSrc, /direction === 'enter'[\s\S]*?direction === 'enter'[\s\S]*?opacity: 1, transform: away/)
  assert.doesNotMatch(modeViewTransitionSrc, /setTimeout|delay:/)
})

test('pane surfaces and strips are captured individually; dividers remain outside moving snapshots', () => {
  assert.match(shell, /data-mode-pane-vt=\{paned \? paned\.paneId : undefined\}/)
  assert.match(shell, /modeViewTransitionStyle\('pane', paned\.paneId, tabKey\)/)
  assert.match(shell, /modeViewTransitionStyle\('strip', navPaneId, 'single'\)/)
  assert.match(chrome, /modeViewTransitionStyle\('strip', paneId, paneId\)/)
  assert.doesNotMatch(chrome, /modeViewTransitionStyle\('divider'/)
  assert.match(css, /html\[data-mode-view-transition\]::view-transition-old\(\*\),[\s\S]*?opacity: 0;/)
})

test('navigation is a stationary foreground capture above travelling panes', () => {
  assert.match(css, /html\[data-mode-view-transition\] \.shell__bar \{\s*view-transition-name: mode-navigation-bar;/)
  assert.match(css, /html\[data-mode-view-transition\] \.drawer--open \{\s*view-transition-name: mode-navigation-drawer;/)
  assert.match(css, /::view-transition-group\(mode-navigation-bar\) \{\s*z-index: 100;/)
  assert.match(css, /::view-transition-group\(mode-navigation-drawer\) \{\s*z-index: 95;/)
  assert.match(modeViewTransitionSrc, /const stationaryNames = stationarySnapshotNames\(shell\)/)
  assert.match(modeViewTransitionSrc, /::view-transition-new\(\$\{name\}\)/)
  assert.match(shellCss, /\.shell__bar \{[\s\S]*?background: var\(--bg\);[\s\S]*?border-right: 1px solid var\(--border-light\);/)
})

test('the mode handler commits one final world inside the scene transaction', () => {
  const handler = shell.match(/const handleToggleViewMode = useCallback\(\(cause\) => \{[\s\S]*?\}, \[[^\]]*\]\)/)?.[0] || ''
  assert.match(handler, /deriveModeSnapshotPlan\(\{ workspace: ws, projection, contentRect \}\)/)
  assert.match(handler, /return modeView\.run\(\{/)
  assert.match(handler, /direction: leavingBuilder \? 'exit' : 'enter'/)
  assert.match(handler, /update: \(\) => \{[\s\S]*?dispatchWorkspace\(\{ type: 'SET_VIEW_MODE', mode: to \}\)/)
  assert.match(shell, /onWorkspaceTransitionRef\.current = \(prevWs, nextWs\) => \{[\s\S]*?mode\.syncCommitted\(nextWs\.viewMode\)/)
  assert.match(modeViewTransitionSrc, /!prefersReducedMotion\(\)/)
  assert.match(modeViewTransitionSrc, /if \(!supported\) \{[\s\S]*?flushSync\(update\)/)
})

test('the logo keeps the stable "Toggle navigation" name; gesture rides aria-description + live region', () => {
  // The accessible NAME stays stable (drawer semantics + e2e selectors depend on
  // it); the hold/keyboard path is a supplementary aria-description, and mode state
  // rides a polite live region (not a conflicting aria-pressed).
  assert.match(shellBrand, /aria-label="Toggle navigation"/)
  assert.match(shellBrand, /aria-description="Hold or press Shift\+Enter for builder mode"/)
  assert.match(shellBrand, /role="status" aria-live="polite"/)
  assert.match(shellBrand, /builderModeActive \? 'Builder mode' : 'Single screen'/)
})

test('one held drawer-row gesture resolves menu, reorder, or workspace drag', () => {
  assert.match(shellCss, /\.shell__tabstrip\s*\{[\s\S]*?touch-action:\s*pan-x pinch-zoom/)
  assert.match(shellCss, /\.shell__tab-open\[data-drag-key\]\s*\{[\s\S]*?touch-action:\s*pinch-zoom/)
  assert.doesNotMatch(shellCss, /data-touch-drag-handle/)
  assert.doesNotMatch(paneStrip, /data-touch-drag-handle/)
  assert.doesNotMatch(paneStrip, /GripVertical|shell__tab-drag-handle/)
  assert.equal((paneStrip.match(/data-drag-key=\{dragKey\}/g) || []).length, 1,
    'the tab button is the one drag source')
  assert.match(drawerCss, /\.drawer__row \.drawer__item\[data-drag-key\]\s*\{[\s\S]*?touch-action:\s*pan-y pinch-zoom/)
  assert.doesNotMatch(drawerCss, /\.drawer__row \.drawer__item\[data-pinned-key\]\s*\{[\s\S]*?touch-action:\s*pinch-zoom/)
  assert.match(dragBinding, /touchTabMoveIntent\(dx, dy\)/)
  assert.doesNotMatch(
    dragBinding,
    /sourceKind === 'drawer' && e\.pointerType !== 'mouse'\) return/,
    'touch drawer rows must remain available to the workspace drag controller',
  )
  assert.match(dragBinding, /\}, PRESS_DRAG_HOLD_MS\)/,
    'tabs and drawer rows share one first hold stage — no divergent tab timing')
  assert.doesNotMatch(dragBinding, /TAB_HOLD_MS/,
    'the separate longer tab hold is gone; a short hold moves a tab too')
  assert.match(dragBinding, /PRESS_MENU_HOLD_MS - PRESS_DRAG_HOLD_MS/,
    'one sequential timer owns both hold stages for drawer rows and tabs')
  assert.match(dragBinding, /drawerRowMoveIntent\(dx, dy, \{[\s\S]*?held,[\s\S]*?isTouch,[\s\S]*?data-pinned-key/,
    'one pure decision boundary owns the held row directions')
  assert.match(dragBinding, /intent === 'reorder'[\s\S]*?beginReorder/,
    'the reorder outcome hands off to the row implementation')
  assert.match(dragBinding, /intent === 'workspace'\) arm\(\)/,
    'the workspace outcome arms the shared drag implementation')
  assert.match(dragBinding, /sourceKind === 'drawer' && !glided[\s\S]*?positionChip/,
    'a captured drawer session suppresses preview until its own glide completes')
  assert.match(dragBinding, /sourceKind === 'drawer' && drawerEdgeX != null && !glided[\s\S]*?crossedDrawerExit/,
    'the captured drawer edge owns glide-close even if preview rendering has already changed the drawer ref')
  assert.match(dragBinding, /const drawerSpace = captureLayoutSpace\(drawer\)[\s\S]*?drawerSpace\.clientLeft \+ drawerSpace\.width \* drawerSpace\.zoom/,
    'the drawer exit threshold and pointer clientX share client-pixel space under document zoom')
  assert.doesNotMatch(dragBinding, /drawerEdgeX = [^\n]*getBoundingClientRect\(\)\.right/,
    'raw zoom-sensitive rectangle coordinates cannot own the drawer exit threshold')
  assert.doesNotMatch(dragBinding, /sourceKind === 'drawer' && drawerOpenRef\.current[\s\S]{0,160}?glided/,
    'drawer-session behavior must not depend on a render-world ref that can change before the drawer DOM leaves')
  assert.match(dragBinding, /const point = \{ \.\.\.lastPoint \}[\s\S]*?menuOpened = true[\s\S]*?handler\.openMenu\(point\)/,
    'a stationary long hold opens actions before release')
  assert.doesNotMatch(dragBinding, /const point = \{ \.\.\.lastPoint \}[\s\S]{0,120}?cleanup\(/,
    'selection suppression must stay active while the opening contact is still down')
  const drawerPointerUp = dragBinding.match(/const onUp = \(ev\) => \{[\s\S]*?\n      \}/)?.[0] || ''
  assert.doesNotMatch(drawerPointerUp, /openMenu/,
    'releasing a shorter stationary hold remains a normal tap')
  assert.match(drawerPointerUp, /if \(menuOpened\)[\s\S]*?cleanup\(\{ suppressClick: true \}\)/,
    'the menu-opening gesture restores selection only when its pointer ends')
  assert.match(dragBinding, /const openTabMenu = openTabMenuAtRef\?\.current[\s\S]*?openTabMenu\(point\.x, point\.y, tabFromKey\(key\), paneId\)/,
    'a stationary tab hold opens actions from the shared hold timer, while still held')
  assert.doesNotMatch(drawerPointerUp, /openTabMenuAtRef/,
    'releasing a tab hold no longer opens actions — the hold timer does, like the drawer')
  assert.match(
    dragBinding,
    /ctxListener = \(ev\) => \{[\s\S]*?preventDefault\(\)[\s\S]*?stopImmediatePropagation\(\)/,
    'touch contextmenu must not bypass the shared hold timer',
  )
  assert.match(dragBinding, /reserveHeldTouchPan\(srcEl\)/)
  assert.match(shell, /const drawerRowGesturesRef = useRef\(new Map\(\)\)/)
  assert.match(drawer, /const registry = drawerRowGesturesRef\.current[\s\S]*?registry\.set\(key, drawerGestureHandlerRef\)/)
  assert.doesNotMatch(drawer, /pinnedReorderIntent|heldDrawerRowIntent/,
    'the row implementation must not classify the same gesture a second time')
  assert.doesNotMatch(drawer, /onTouchStart|addEventListener\('touchmove'|addEventListener\('touchend'/,
    'reordering has one Pointer Events lifecycle')
  assert.doesNotMatch(drawer, /beginTouchMenuHold|touchMenuCleanupRef|drawerGestureEndPoint/,
    'drawer menu access must not own a parallel custom touch lifecycle')
  assert.match(itemMenuGestures, /const TOUCH_CONTEXT_MENU_PROVENANCE_MS = 1500/)
  assert.match(itemMenuGestures, /function suppressTouchContextMenu\(event\)[\s\S]*?event\.nativeEvent\?\.pointerType[\s\S]*?contextPointerType === 'touch'[\s\S]*?freshTouchPointer[\s\S]*?event\.preventDefault\(\)[\s\S]*?event\.stopPropagation\(\)[\s\S]*?stopImmediatePropagation/)
  assert.match(itemMenuGestures, /const triggerProps = \{\s*onContextMenuCapture: suppressTouchContextMenu,/,
    'a standalone trigger still suppresses native contextmenu during its own hold')
  assert.equal((drawer.match(/\{\.\.\.cardMenuTriggerProps\}/g) || []).length, 1,
    'only the card, not the drawer row, owns its own hold')
  assert.doesNotMatch(drawerCss, /\.drawer__row \.drawer__item\s*\{[\s\S]*?-webkit-touch-callout:/,
    'the shared controller owns callout suppression for its full hold window')
  assert.doesNotMatch(drawer, /data-hold-ready/)
  assert.match(drawer, /if \(dragging\) \{[\s\S]*?settle\(false\)/,
    'a cancelled pinned reorder still rolls back')
  assert.doesNotMatch(drawerCss, /data-hold-ready/)
})

test('drawer whitespace stays native while pinned rows reserve the shared pointer path', () => {
  assert.match(drawerCss, /\.drawer\s*\{[\s\S]*?touch-action:\s*pan-y pinch-zoom/)
  assert.match(drawer, /onPointerDown=\{onDrawerPointerDown\}/)
  assert.match(drawer, /onPointerMove=\{onDrawerPointerMove\}/)
  assert.match(drawer, /onPointerCancel=\{onDrawerPointerCancel\}/)
  assert.doesNotMatch(drawer, /addEventListener\('touchmove', move/,
    'the panel must never install a scroll-blocking touch listener')
  assert.match(drawer, /if \(dx < 0 && isHorizontalSwipe\) gesture\.panning = true/)
  assert.match(drawer, /setPointerCapture\?\.\(e\.pointerId\)/)
})

test('workspace tabs spend their chrome on names rather than redundant kind icons', () => {
  assert.doesNotMatch(paneStrip, /shell__tab-kind|AppWindow|MessageSquare|Settings/)
  assert.match(shellCss, /\.shell__tab-text\s*\{[\s\S]*?flex:\s*1[\s\S]*?max-width:\s*128px/)
})

test('an active overflowing chat title cycles once, then becomes idle', () => {
  assert.match(paneStrip, /new ResizeObserver\(measure\)/)
  assert.match(paneStrip, /!active \|\| !focused \|\| tab\.kind !== 'chat'/)
  assert.match(paneStrip, /\}, \[active, focused, label, tab\.kind\]\)/,
    'only the focused active tab should retain a ResizeObserver')
  assert.match(paneStrip, /title\.style\.setProperty\('--tab-title-shift'/)
  assert.match(paneStrip, /title\.style\.setProperty\('--tab-title-duration'/)
  assert.match(paneStrip, /Math\.round\(shift \* TITLE_CYCLE_MS_PER_PX\)/)
  assert.doesNotMatch(paneStrip, /TITLE_CYCLE_MIN_MS/,
    'clipped titles must not share a fixed duration; distance owns the cadence')
  assert.doesNotMatch(paneStrip, /TITLE_CYCLE_MAX_MS|Math\.min/,
    'long titles must not accelerate through a duration cap')
  assert.match(paneStrip, /const TITLE_CYCLE_MS_PER_PX = 1000 \/ 14\.4/)
  assert.match(paneStrip, /className="shell__tab-text-inner"/)
  const cycle = shellCss.match(/\.shell__tabstrip:not\(\.workspace__strip\)[\s\S]*?shell-tab-title-cycle var\(--tab-title-duration\) linear 700ms 1 backwards/)?.[0] || ''
  assert.match(cycle, /\.workspace__strip--focused/)
  assert.doesNotMatch(cycle, /infinite/)
  const keyframes = shellCss.match(/@keyframes shell-tab-title-cycle\s*\{[\s\S]*?\n\}/)?.[0] || ''
  assert.match(keyframes, /0%, 5% \{ transform: translate3d\(0, 0, 0\)/,
    'the opening rest stays short even when the travel duration scales')
  assert.match(keyframes, /95%, 100% \{ transform: translate3d\(0, 0, 0\)/,
    'the one pass returns to the beginning and rests there')
  assert.match(shellCss, /\.shell__tab-text-inner \{ animation: none !important; \}/)
})

test('mouse hover slides any clipped tab title to its end, measured on pointerenter only', () => {
  assert.match(paneStrip, /const TITLE_HOVER_PX_PER_S = 40/)
  assert.match(paneStrip, /\(shift \/ TITLE_HOVER_PX_PER_S\)\.toFixed\(2\)\}s/,
    'duration is the measured distance divided by 40px/s')
  assert.match(paneStrip, /onPointerEnter=\{\(e\) => \{ if \(e\.pointerType === 'mouse'\) measureTitleClip\(titleRef\.current\) \}\}/,
    'only a mouse pointerenter measures; touch and pen do nothing')
  const effect = paneStrip.match(/One-off measurement per label[\s\S]*?\}, \[label\]\)/)?.[0] || ''
  assert.match(effect, /measureTitleClip\(titleRef\.current\)/)
  assert.doesNotMatch(effect, /ResizeObserver/, 'hover adds no observer')
  assert.equal((paneStrip.match(/new ResizeObserver/g) || []).length, 2,
    'no observer is added by hover (the two existing ones are untouched)')
  const hover = shellCss.match(/@media \(hover: hover\) and \(pointer: fine\) and \(prefers-reduced-motion: no-preference\) \{\s*\.shell__tab-open:hover \.shell__tab-text\[data-clipped="true"\][\s\S]*?\n\}/)?.[0] || ''
  assert.match(hover, /:is\(:not\(\[data-overflow="true"\]\), \[data-hover-ready="true"\]\)/,
    'hover waits for a pending or running cycle')
  assert.doesNotMatch(hover, /animation/, 'hover never touches the cycle animation')
  assert.match(paneStrip, /e\.animationName !== 'shell-tab-title-cycle'\) return/)
  assert.match(paneStrip, /setAttribute\('data-cycled', 'true'\)\s*requestAnimationFrame\(\(\) => requestAnimationFrame\([\s\S]*?setAttribute\('data-hover-ready', 'true'\)/,
    'hover is enabled frames after the animation is removed, so the transition starts instead of jumping')
  assert.match(shellCss, /\[data-cycled="true"\] \.shell__tab-text-inner \{\s*animation: none !important;/,
    'a finished cycle is removed so it can never restart')
  assert.match(hover, /transform: translate3d\(var\(--tab-hover-shift\), 0, 0\)/)
  assert.match(hover, /transition: transform var\(--tab-hover-duration\) linear 300ms/,
    'slide starts after 300ms at constant speed')
  assert.match(hover, /--tab-fade: 0px/, 'the edge fade leaves as the end is reached')
  assert.match(shellCss, /\.shell__tab-text\[data-clipped="true"\] \{\s*-webkit-mask-image: linear-gradient\(to right, #000 calc\(100% - var\(--tab-fade\)\), transparent\)/,
    'only clipped titles get the 16px edge fade (alpha mask, no colour)')
  assert.match(shellCss, /initial-value: 16px/)
  assert.match(shellCss, /transform var\(--tab-return-duration, 200ms\) cubic-bezier\(0\.4, 0, 0\.2, 1\),\s*--tab-fade var\(--tab-return-duration, 200ms\) cubic-bezier\(0\.4, 0, 0\.2, 1\)/,
    'leaving returns in about 200ms on a smooth curve, fade on the same one')
  assert.doesNotMatch(hover, /width|padding|margin/, 'hover never changes tab geometry')
})

test('tab hover and selection never change a tab\'s size or tint its text', () => {
  const base = shellCss.match(/\n\.shell__tab \{[\s\S]*?\n\}/)?.[0] || ''
  assert.match(base, /border: 1px solid var\(--border-light\);/, 'unselected tabs keep visible bounds')
  const active = shellCss.match(/\n\.shell__tab--active \{[\s\S]*?\n\}/)?.[0] || ''
  assert.match(active, /border-color: transparent;/)
  assert.doesNotMatch(active, /width|padding|font-weight/)
  assert.doesNotMatch(shellCss, /\.shell__tab(-open|-text)[^{,]*\{[^}]*color: var\(--accent/,
    'tab text never turns purple (the project and artifact identity icons may)')
  // The close X is always laid out; with a pointer it only fades in.
  const close = shellCss.match(/\n\.shell__tab-close \{[\s\S]*?\n\}/)?.[0] || ''
  assert.match(close, /display: flex;/)
  assert.doesNotMatch(shellCss, /\.shell__tab[^{]*:hover[^{]*\{[^}]*(padding|width|display)/)
  assert.match(shellCss, /@media \(hover: hover\) and \(pointer: fine\) \{\s*\.shell__tab:not\(\.shell__tab--active\) \.shell__tab-close \{ opacity: 0; \}/)
})

test('tab hover is lighter than selection, pointer-only, and an unfocused pane keeps a selected cue', () => {
  const hover = shellCss.match(/@media \(hover: hover\) and \(pointer: fine\) \{\s*\.shell__tab:not\(\.shell__tab--active\):hover \{([^}]*)\}/)
  assert.ok(hover, 'the hover fill only applies with a pointer')
  assert.match(hover[1], /color-mix\(in srgb, var\(--surface-2\) 50%, transparent\)/,
    'hover is lighter than the selected --surface-2 fill')
  assert.doesNotMatch(shellCss, /\n\.shell__tab:hover \{/, 'no unconditional hover fill')
  assert.doesNotMatch(shellCss, /\.shell__tab:hover \{/,
    'hover must exclude the selected tab (:not(.shell__tab--active)), or it would lighten it')
  const quiet = css.match(/\.workspace__strip:not\(\.workspace__strip--focused\) \.shell__tab--active \{([^}]*)\}/)
  assert.match(quiet[1], /border-color: var\(--border\);/)
})

test('the pane focus action uses one unambiguous accessible state contract', () => {
  assert.match(paneStrip, /const label = focused \? 'Show all panes' : 'Focus pane'/)
  assert.match(paneStrip, /aria-label=\{label\}/)
  assert.doesNotMatch(paneStrip, /aria-pressed/,
    'a button whose label changes with the action must not also announce a toggle state')
})

test('the pane focus action stays compact at the far edge and reachable on overflow', () => {
  const stripRule = css.match(/\.workspace__strip\s*\{[\s\S]*?\n\}/)?.[0] || ''
  const focusRule = css.match(/\.workspace__pane-focus\s*\{[\s\S]*?\n\}/)?.[0] || ''
  assert.match(stripRule, /padding-inline-end:\s*0/,
    'the strip owns removal of its trailing gutter')
  assert.match(focusRule, /position:\s*sticky/)
  assert.match(focusRule, /right:\s*0/)
  assert.match(focusRule, /flex:\s*0 0 28px/)
  assert.match(focusRule, /margin-left:\s*auto/,
    'free strip width belongs to the tabs; the focus action stays at the far edge')
  assert.doesNotMatch(focusRule, /margin-right|translateX/,
    'the control should not compensate for padding owned by its strip')
})

test('navigation surfaces keep the brand close path while the workspace is inert', () => {
  const header = shell.match(/<header className="shell__bar"[^>]*>/)?.[0] || ''
  assert.doesNotMatch(header, /inert=/)
  assert.match(shell, /const modalDrawerOpen = !persistentDrawer && drawerOpen/)
  assert.doesNotMatch(shell, /const modalDrawerOpen = .*apps/,
    'the canonical Apps tab is workspace content, not a modal navigation surface')
  assert.match(
    shell,
    /<main\s+[\s\S]*?className=\{`shell__content\$\{shellTabStripVisible[\s\S]*?inert=\{modalDrawerOpen\}/,
  )
  assert.match(shellBrand, /aria-expanded=\{navigationOpen\}/)
  assert.match(shell, /drawerOpen \? closeDrawer\(\) : openDrawer\(\)/)
})

test('the Apps tab never disables the mobile drawer layered above it', () => {
  assert.doesNotMatch(drawer, /drawer__body" inert=/,
    'workspace content is inert while the drawer is open; the drawer must stay interactive')
  assert.doesNotMatch(drawer, /interactionLocked \|\| appsActive/,
    'Apps is a tab underneath navigation, not a modal owner of Escape')
  assert.match(drawer, /appsViewActive=\{activeView === 'apps'\}/,
    'the Apps entry highlights from the focused-pane route, matching how chats do')
  assert.match(shell, /appsActive=\{appsVisibleAsTab\}/)
})

test('opening navigation is presentation-only and never refetches whole lists', () => {
  assert.doesNotMatch(shell, /if \(navigationOpen\) \{ refreshApps\(\); refreshChats\(\) \}/)
  assert.match(shell, /ev\.type === 'app_updated'[\s\S]*?ev\.type === 'app_created'[\s\S]*?ev\.type === 'app_preview_ready'[\s\S]*?refreshApps\(\)/,
    'app lifecycle events still own their authoritative refresh')
  const chatLifecycle = shell.slice(
    shell.indexOf("ev.type === 'chat_run_started'"),
    shell.indexOf("ev.type === 'shell_rebuilt'"),
  )
  assert.match(chatLifecycle, /markChatRunState\(ev\.chatId, true\)/)
  assert.match(chatLifecycle, /markChatRunState\(chatId, false\)/)
  assert.match(chatLifecycle,
    /ev\.type === 'chat_run_started'[\s\S]*?refreshChatRows\(ev\.chatId\)/,
    'a start reconciles its durable server row instead of guessing from a run')
  assert.match(shell, /projectChatList\(rows => withChatRunState\(rows, chatId, running\)\)/,
    'a waiting or background run changes its indicator without changing Recents order')
})

test('chat drawer indicators distinguish owner input, active work, waiting, and unseen completion', () => {
  assert.match(
    shell,
    /ev\.type === 'chat_owner_input_changed'[\s\S]*?markChatOwnerInput\(ev\.chatId, ownerInputChangeFromEvent\(ev\)\)[\s\S]*?invalidateShellListCache\('chats'\)\.then\(refreshChats\)/,
    'an owner-input event must project immediately and reconcile the durable PWA cache',
  )
  assert.match(
    shell,
    /ev\.type === 'chat_wait_changed'[\s\S]*?markChatRunReconcile\(changedChatId\)[\s\S]*?refreshChatRows\(changedChatId\)/,
    'a wait change must refresh both the visible chat and durable drawer state',
  )
  assert.match(
    shell,
    /ev\.type === 'chat_run_started'[\s\S]*?markStreamingAcknowledged\(ev\.chatId\)/,
    'a started run must raise and acknowledge the active-work dot',
  )
  assert.match(
    shellChatLifecycle,
    /const markStreamingStart = useCallback\(\(chatId\) => \{[\s\S]*?streamingChatIdsRef\.current = next[\s\S]*?setLocalStreamingChatIds/,
    'a send must publish activity before same-task placement decisions run',
  )
  assert.match(
    shell,
    /ev\.type === 'chat_run_finished'[\s\S]*?!visibleChatIdsRef\.current\.has\(String\(chatId\)\)(?:(?!chatQueries\.messages\.refresh)[\s\S])*?setAttentionChatIds/,
    'a hidden finished chat must raise attention without parsing its transcript',
  )
  assert.match(
    shell,
    /ev\.type === 'chat_run_finished'[\s\S]*?invalidateChatChangesQueries\(queryClient, chatId\)/,
    'completion must refresh Changes even when its local card missed the active-to-idle transition',
  )
  assert.match(
    shell.slice(shell.indexOf("ev.type === 'chat_run_finished'"), shell.indexOf("ev.type === 'shell_rebuilt'")),
    /projectChatLookup[\s\S]*?dispatchEvent\(new CustomEvent\('mobius:project-change'/,
    'a project agent run completion must refresh an open project file without waiting for its backed-off cursor poll',
  )
  assert.doesNotMatch(
    shell.slice(shell.indexOf("ev.type === 'chat_run_finished'"), shell.indexOf("ev.type === 'shell_rebuilt'")),
    /markChatOwnerInput\(chatId, \{ kind: null, questionId: null \}\)/,
    'run completion must not erase an owner-input request that is still pending',
  )
  assert.doesNotMatch(
    shell,
    /ev\.type === 'delegation_changed'/,
    'the retired attached-work status event has no publisher and no shell consumer',
  )
  assert.match(
    shell,
    /for \(const cid of visibleChatIds\) clearChatAttention\(cid\)/,
    'viewing a chat must clear its completion dot',
  )
  assert.match(drawer, /<DrawerStatusMarker/, 'the single marker owner is mounted in each drawer row')
  // Shape, accessible names and precedence are rendered behavior contracts in
  // dependencyPresentation.test.js, rather than a second source-code copy.
  assert.doesNotMatch(
    drawer,
    /drawer__contribution-pending|chatFlags|pendingContribution/,
    'chat rows carry no persistent not-upstream-yet marker',
  )
  assert.match(statusBadgeCss, /--status-badge-needs-you:[^;]*var\(--warning\)/)
  assert.match(statusBadgeCss, /\.status-badge--working\s*\{[^}]*color:\s*var\(--accent\)/)
  assert.match(statusBadgeCss, /\.status-badge--waiting\s*\{[^}]*color:\s*var\(--accent\)/)
  assert.match(statusBadgeCss, /\.status-badge--done \.status-badge__mark::before\s*\{[\s\S]*?border:\s*1\.5px solid currentColor/)
  assert.doesNotMatch(drawerCss, /\.drawer__contribution-pending/)
})

test('live preview reveal keeps the workspace controller distinct from device mode', () => {
  assert.match(shell, /const deviceMode = paneModel\.modeForRect\(contentRect\)/)
  assert.doesNotMatch(shell, /opensLivePreview|mode\.toggle\(\{ cause: 'auto'/,
    'preview intent must not predict a mode change the placement resolver may reject')
  assert.match(shell, /prevWs\.viewMode !== nextWs\.viewMode[\s\S]*?mode\.syncCommitted\(nextWs\.viewMode\)/,
    'presentation follows only the resolver actual workspace transition')
  assert.match(shell, /resolveWorkspaceRequests\(ws, requests, \{[\s\S]*?mode: deviceMode,/)
  assert.doesNotMatch(shell, /const mode = paneModel\.modeForRect\(contentRect\)/)
})

test('large drawer lists memoize ordering and row actions without changing row ownership', () => {
  assert.match(
    pinnedItemMutations,
    /const projectedItems = useMemo\(\(\) => projectPendingDrawerPins\([\s\S]*?\), \[chats, apps, projects, pendingPins\]\)/,
  )
  assert.match(
    drawer,
    /const projectedDrawerItems = pins\.projectedItems[\s\S]*?useMemo\(\(\) => buildDrawerSections\([\s\S]*?\), \[projectedDrawerItems\]\)/,
  )
  assert.match(drawer, /const filteredApps = useMemo\(/)
  assert.match(drawer, /const rowActions = useMemo\(/)
  assert.match(drawer, /const DrawerRow = memo\(function DrawerRow/)
  assert.match(drawer, /visibleListItems\.map\(\(\{ kind, item \}\)[\s\S]*?item=\{item\}[\s\S]*?actions=\{rowActions\}/)
  assert.match(drawer, /item=\{app\}[\s\S]*?actions=\{rowActions\}/)
  assert.doesNotMatch(drawer, /onSelect=\{\(\) => on(?:Chat|App)/)
  assert.equal((drawer.match(/<DrawerItemMenu/g) || []).length, 1,
    'the drawer must render one item-menu controller')
})

test('built artifacts open from their project, never as Recents rows', () => {
  assert.doesNotMatch(drawer, /DrawerArtifactRow/, 'artifacts are not Recents rows')
  // The sidebar has no artifact or project rows, so it takes no inputs to
  // open, rename, recolour, or delete them.
  assert.doesNotMatch(drawer, /kind === 'artifact'|kind === 'project'|onArtifact|activeArtifactRef|onProjectRename|onProjectDelete/)
})

// Projects are not sidebar rows, so pinning a project happens on the Projects
// list, where pinned projects lead and can be unpinned in place.
test('projects are pinned and unpinned from the Projects list', () => {
  const directory = readFileSync(new URL('../../Projects/ProjectsDirectory.jsx', import.meta.url), 'utf8')
  const actions = readFileSync(new URL('../../Projects/ProjectActions.jsx', import.meta.url), 'utf8')
  // One pin owner: the list shows pending pins and writes through pins.pin,
  // never a second writer that a stale list read could undo.
  assert.match(shell, /<ProjectsDirectory\s+projects=\{pins\.projectedItems\.projects\}/)
  assert.match(shell, /onPin=\{pinProject\}/)
  assert.match(shell, /function pinProject\(project, pinned\) \{\s+return pins\.pin\('project', project\.id, pinned\)/)
  assert.doesNotMatch(shell, /api\.projects\.setPinned/)
  // Pinned projects lead under their own heading, then Recent; every sort
  // keeps them first.
  assert.match(directory, /\.sort\(\(a, b\) => \(Boolean\(b\.pinned_at\) - Boolean\(a\.pinned_at\)\)/)
  assert.match(directory, /title: 'Pinned'/)
  assert.match(directory, /sort === 'activity' \? 'Recent'/)
  assert.match(directory, /aria-label=\{`Unpin \$\{project\.name\}`\}/)
  // The pin owner projects the change and reports failures itself, so the
  // menu closes at once instead of waiting on the server.
  assert.match(actions, /onClick=\{\(\) => \{ close\(\); onPin\(project, !project\.pinned_at\) \}\}/)
})

test('artifact previews keep recovery actions visible without a build-log drawer', () => {
  const artifactWorkspace = readFileSync(
    new URL('../../Projects/ArtifactWorkspace.jsx', import.meta.url),
    'utf8',
  )
  const projectsCss = readFileSync(
    new URL('../../Projects/Projects.css', import.meta.url),
    'utf8',
  )
  assert.match(artifactWorkspace, /The last build failed\. Fix the source and build again\./)
  assert.doesNotMatch(artifactWorkspace, /BuildLog|Build log|artifactLog/)
  assert.doesNotMatch(projectsCss, /artifact-log/)
})

test('a selected project-owned chat Recent includes its project chip in one row surface, while an artifact row stands alone', () => {
  assert.doesNotMatch(drawer, /drawer__row--artifact drawer__row--project-owned/,
    'a built artifact is its own destination and carries no project belonging')
  assert.match(drawer, /projectChip \? ' drawer__row--project-owned'/)
  assert.match(
    drawerCss,
    /\n\.drawer__row--project-owned\.drawer__row--active \{[^}]*background:\s*var\(--drawer-selected\);\s*background-clip: padding-box;/,
  )
  assert.match(
    drawerCss,
    /\.drawer__row--project-owned\.drawer__row--active \.drawer__item\s*\{[\s\S]*?background:\s*transparent/,
  )
})

test('a selected Recent is a full-contrast title on the composer pigment with a one-pixel rim, with no accent or weight change', () => {
  const active = drawerCss.match(/\n\.drawer__item\.drawer__item--active \{[\s\S]*?\n\}/)?.[0] || ''
  assert.match(active, /color: var\(--text\);/)
  // Selection and unread state change ink, never weight, so a title keeps its width.
  assert.doesNotMatch(drawerCss, /(drawer__item--active|drawer__row--active|drawer__item-text--unread)[^{]*\{[^}]*font-weight/)
  // The pigment is the row's own background (the contrast audit reads it
  // there), clipped to the padding box so the row gutters stay clear.
  const fill = active.match(/background: var\(--drawer-selected, (.+)\);\s*background-clip: padding-box;/)?.[1]
  assert.ok(fill, 'the selected row is visible at a glance')
  // Its fallback is the composer's own recipe, so the audit measures the
  // pigment that actually paints.
  const indexCss = readFileSync(new URL('../../../index.css', import.meta.url), 'utf8')
  assert.equal(fill, indexCss.match(/--composer-fill: ([^;]+);/)?.[1])
  // The rim traces the padding box's 10px-by-8px corner, so pigment and rim
  // are one rounded shape.
  const paint = drawerCss.match(/\.drawer__row--project-owned\.drawer__row--active::before \{([^}]+)\}/)?.[1] || ''
  assert.match(paint, /inset: 0;/)
  assert.match(paint, /border-radius: 10px \/ 8px;/)
  assert.doesNotMatch(paint, /background/, 'the rim never paints a second fill')
  assert.match(paint, /border: 1px solid var\(--surface-rim\);/)
  assert.match(paint, /border-top-color: var\(--surface-rim-light\);/)
  assert.match(drawerCss, /--drawer-selected: var\(--composer-fill\);/)
  // Transparent top and bottom edges inset every fill, so a selected and a
  // hovered neighbour keep a gap while the whole row stays the tap target.
  const row = drawerCss.match(/\n\.drawer__item \{[\s\S]*?\n\}/)?.[0] || ''
  assert.match(row, /color: var\(--drawer-row\);/, 'unselected titles sit one step below the selected title')
  assert.match(drawerCss, /\n\.drawer,\n\.project-nav \{[^}]*--drawer-heading: [^}]*--drawer-row: var\(--shell-secondary-ink\);/,
    'the project sidebar reuses drawer rows and labels outside .drawer, so it carries the same text levels')
  assert.match(drawerCss, /\n\.drawer,\n\.project-nav \{\n  --drawer-heading: color-mix\(in srgb, var\(--text\) 74%, var\(--bg\)\);/,
    'headings derive from the theme\'s own text and page, so they keep its contrast')
  assert.equal(drawerCss.match(/--drawer-heading:/g)?.length, 1,
    'one heading level at every width: no fixed-white desktop override')
  assert.match(drawerCss, /\.drawer__row--project-owned:hover \.drawer__item \{[^}]*color: var\(--text\);/,
    'a hovered project-owned row brightens its title like any hovered row')
  assert.match(row, /border: 0 solid transparent;\s*border-block-width: 2px;\s*background-clip: padding-box;/)
  // The gutters come out of the padding, not on top of it: a pinned row's
  // 28px icon plus the vertical inset still fits the fixed 40px row slot, and
  // the desktop override keeps no vertical padding.
  const px = (re, source = drawerCss) => Number(source.match(re)?.[1])
  const padBlock = px(/padding: (\d+)px \d+px;/, row)
  const edge = px(/border-block-width: (\d+)px;/, row)
  const slot = px(/\n\.drawer__row \{[^}]*height: (\d+)px;/)
  const icon = px(/\.drawer__app-icon \{[^}]*height: (\d+)px;/)
  assert.equal(slot, 40)
  assert.equal(padBlock + edge, 6, 'the fill keeps main\'s 6px inset')
  assert.ok(icon + 2 * (padBlock + edge) <= slot, `a ${icon}px app icon row fits ${slot}px`)
  assert.match(drawerCss, /@media \(min-width: 1024px\) \{[\s\S]*?\.drawer__item,\s*\.drawer__item--new \{\s*min-height: 40px;\s*padding: 0 11px;/)
  // Hover fills set only the colour: the background shorthand would reset the
  // clip and paint over the gutters.
  for (const selector of ['.drawer__item:hover', '.drawer__item--new:hover', '.drawer__row--project-owned:not(.drawer__row--active):hover']) {
    const hover = drawerCss.match(new RegExp(`${selector.replace(/[.()]/g, '\\$&')} \\{([^}]*)\\}`))?.[1] || ''
    assert.match(hover, /background-color: var\(--surface\);/, selector)
    assert.doesNotMatch(hover, /background:/, selector)
  }
  // It is declared after the pointer hover rule with the same specificity, so
  // hovering the selected row never swaps its fill for the hover fill.
  assert.ok(drawerCss.indexOf('\n.drawer__item.drawer__item--active {') > drawerCss.indexOf('.drawer__item:hover {'))
  assert.doesNotMatch(drawerCss, /drawer__row--active[^{]*\{[^}]*(accent-dim|var\(--accent)/)
  // Forced colours paint transparent borders: the gutters are hidden on the
  // canvas and the forced ::before rim alone marks the selection.
  assert.match(drawerCss, /@media \(forced-colors: active\) \{\s*\.drawer__item,\s*\.drawer__row--project-owned \{ border-block-color: Canvas; \}/)
  assert.doesNotMatch(drawerCss, /drawer__row--active[^{]*\{[^}]*outline: 1px solid CanvasText/)
})

test('the Pinned heading and the Recents switch share one section level without excluding the switch', () => {
  assert.match(drawer, /id="drawer-pinned-label" className="drawer__label drawer__label--section"/)
  assert.match(drawer, /className="drawer__label drawer__tabs"/)
  assert.match(drawerCss, /\n\.drawer__label \{[^}]*font-size: 13px;[^}]*color: var\(--drawer-heading\);/)
  assert.doesNotMatch(drawerCss, /\.drawer__label:not\(\.drawer__tabs\)/)
})

test('pinned and recent drawer rows show app artwork but no leading chat icons', () => {
  assert.match(drawer, /kind === 'app'[\s\S]*?<AppIcon/)
  // Section headings may carry an icon; chat rows never do.
  assert.doesNotMatch(drawer, /drawer__(?:pin-)?chat-icon|<Chat(?:NavIcon)?\b|<Clock\b(?![^>]*drawer__section-icon)|<PinFilled\b/)
})

test('New chat and Apps share one compact navigation rhythm', () => {
  assert.match(
    drawerCss,
    /\.drawer__item--new\s*\{[\s\S]*?margin:\s*0;/,
  )
  assert.match(
    drawerCss,
    /\.drawer__scroll--navigation\s*\{[\s\S]*?margin-top:\s*0;[\s\S]*?padding-top:\s*0;/,
  )
})

test('the Möbius header keeps its phone divider but flows into desktop navigation', () => {
  assert.match(
    shellCss,
    /\.shell__bar\s*\{[\s\S]*?border-bottom:\s*1px solid var\(--border-light\);/,
  )
  assert.match(
    shellCss,
    /@media \(max-width: 620px\)[\s\S]*?\.shell\s*\{[\s\S]*?--shell-bar-height:\s*46px;/,
  )
  assert.match(
    shellCss,
    /@media \(min-width: 1024px\)[\s\S]*?\.shell__bar\s*\{[\s\S]*?border:\s*0;/,
  )
  assert.match(
    shellCss,
    /\.shell--drawer-docked \.shell__bar\s*\{[\s\S]*?border-bottom:\s*0;/,
  )
  assert.match(
    drawerCss,
    /var\(--drawer-top-offset,\s*var\(--shell-bar-height,\s*58px\)\)/,
  )
  assert.match(
    shellCss,
    /@media \(min-width: 1024px\)[\s\S]*?\.shell\s*\{[\s\S]*?--drawer-top-offset:\s*58px;[\s\S]*?--shell-bar-height:\s*0px;/,
  )
  assert.match(
    shellCss,
    /\.shell__tabstrip--single-builder\s*\{[\s\S]*?top:\s*calc\(var\(--shell-bar-height,\s*58px\) \+ env\(safe-area-inset-top,\s*0px\)\);/,
  )
})

test('drawer rows keep action and reorder chrome out of the list', () => {
  assert.match(drawer, /<DrawerItemActionMenu[\s\S]*?itemKind=\{kind\}/)
  assert.doesNotMatch(
    drawer,
    /triggerHidden|drawer__menu-anchor|drawer__more|drawer__row-actions|drawer__reorder-handle|DotsHorizontalMoreMenu|DotsVerticalMoreMenu|GripVertical/,
  )
  assert.doesNotMatch(drawerCss, /drawer__menu-anchor|drawer__more|drawer__row-actions|drawer__reorder-handle/)
  assert.match(drawer, /onContextMenu=\{openItemMenu\}/)
  assert.match(drawer, /openMenuFromKey\(event\)/)
  assert.match(
    itemMenuGestures,
    /event\.key === 'ContextMenu' \|\| \(event\.shiftKey && event\.key === 'F10'\)/,
  )
  assert.match(drawer, /if \(openMenu\) return[\s\S]*?onClose\?\.\(\)/,
    'Escape must close a row menu before dismissing the mobile drawer beneath it')
  assert.match(itemMenuGestures, /focusFirstAction: event\.type === 'keydown'/,
    'only keyboard invocation should focus the first drawer action')
  assert.match(drawer, /focusFirstAction=\{menu\?\.focusFirstAction === true\}/)
  assert.match(
    drawerItemActionMenu,
    /if \(!focusFirstAction && confirmation === null\) return/,
    'pointer-opened menus must not paint the first keyboard focus ring',
  )
})

test('chat deletion is immediate while app deletion still requires confirmation', () => {
  assert.match(
    drawerItemActionMenu,
    /function handleDeleteAction\(\)[\s\S]*?itemKind === 'chat'[\s\S]*?run\(onDelete, \{ restoreFocus: false \}\)[\s\S]*?return[\s\S]*?setConfirmation\('delete'\)/,
  )
  assert.match(
    drawerItemActionMenu,
    /className="drawer__item-action-item drawer__item-action-item--danger"\s*\n\s*onClick=\{handleDeleteAction\}/,
  )
  assert.match(
    drawerItemActionMenu,
    /confirmation === 'delete-data'[\s\S]*?confirmation === 'delete'/,
    'app and app-data deletion must retain their confirmation paths',
  )
})

test('drawer row actions have one opening path without a custom touch hold', () => {
  assert.match(drawer, /import \{ useHistoryDismiss \} from '\.\.\/\.\.\/hooks\/useHistoryDismiss\.jsx'/)
  assert.match(drawer, /open: openItemMenuHistory,[\s\S]*?close: closeItemMenu,[\s\S]*?useHistoryDismiss\(\(\) => setOpenMenu\(null\)\)/)
  assert.match(drawer, /function showItemMenu\(\{ restoreFocusTarget, \.\.\.menu \}\) \{[\s\S]*?openItemMenuHistory\(\)[\s\S]*?setOpenMenu\(menu\)/,
    'Back ownership must be registered before the portaled menu paints')
  assert.match(drawer, /function openItemMenuAt\(\s*point,[\s\S]*?actions\.openMenu\(\{[\s\S]*?restoreFocusTarget: trigger,/)
  assert.match(drawer, /onContextMenu=\{openItemMenu\}/)
  assert.match(itemMenuGestures, /onContextMenu: openItemMenu,/,
    'app cards and drawer rows must share one semantic opening function')
  assert.match(drawer, /\} = useItemMenuGestures\(openItemMenuAt\)/)
  assert.match(itemMenuGestures, /if \(suppressTouchContextMenu\(event\)\) return/,
    'native touch contextmenu must never pre-empt the shared held gesture')
  assert.doesNotMatch(
    dragBinding,
    /srcEl\.closest\('\.drawer__row'\)\?\.querySelector\('\.drawer__more'\)\?\.click\(\)/,
    'touch hold must not depend on a synthetic trigger click',
  )
  assert.doesNotMatch(drawer, /function beginTouchMenuHold/,
    'drawer rows must not add a second touch lifecycle beside the shared controller')
  assert.match(drawerCss, /\.drawer__item-action-layer\s*\{[\s\S]*?pointer-events:\s*none/)
  assert.match(drawerCss, /\.drawer__item-action-menu\s*\{[\s\S]*?pointer-events:\s*auto/,
    'the menu stays interactive while the next outside tap reaches its real destination')
  assert.doesNotMatch(drawer, /navigator\.vibrate/,
    'drawer rows rely on platform long-press feedback instead of adding a second vibration')
})

test('both context menus dismiss without stealing the destination press, including app frames', () => {
  assert.match(shell, /useContextMenuOutsideDismiss\(\{[\s\S]*?open: Boolean\(tabMenu\)/)
  assert.match(drawerItemActionMenu, /useContextMenuOutsideDismiss\(\{[\s\S]*?open,[\s\S]*?menuRef,[\s\S]*?onDismiss: closeFromOutside/)
  assert.match(
    drawerItemActionMenu,
    /const closeFromOutside = useCallback\(\(\) => \{[\s\S]*?pointerOwnerRef\.current = \{ press: null, clickAction: null \}[\s\S]*?restoreOnCloseRef\.current = false[\s\S]*?onClose\(\)/,
    'outside dismissal retires stale activation ownership and does not restore focus over the destination',
  )
  assert.match(contextMenuOutsideDismiss, /document\.addEventListener\('pointerdown', dismissFromOutsidePointer, true\)/)
  assert.match(contextMenuOutsideDismiss, /menuRef\.current\?\.contains\(event\.target\)/)
  assert.match(contextMenuOutsideDismiss, /window\.addEventListener\('blur', dismissFromFrameFocus, true\)/)
  assert.match(contextMenuOutsideDismiss, /document\.activeElement\?\.tagName === 'IFRAME'/,
    'focus transfer owns the cross-document seam because iframe pointer events cannot bubble to the shell')
})

test('a secondary-button release cannot immediately select a flipped drawer menu item', () => {
  assert.match(itemMenuGestures, /event\.type === 'contextmenu' && secondaryReleaseCleanupRef\.current/)
  assert.match(itemMenuGestures, /event\.pointerType !== 'mouse' \|\| event\.button !== 2/)
  assert.match(itemMenuGestures, /window\.addEventListener\('pointerup', onSecondaryPointerUp, true\)/)
  assert.match(itemMenuGestures, /upEvent\.pointerId !== pointerId \|\| upEvent\.button !== 2/)
  assert.match(itemMenuGestures, /const openingPoint = \{ x: event\.clientX, y: event\.clientY \}/)
  assert.match(itemMenuGestures, /cleanup\(\)[\s\S]*?openMenuAtRef\.current\(openingPoint, sourceBtn\)/,
    'the release path must not normalize the pointer point twice')
  assert.match(itemMenuGestures, /timer = setTimeout\(cleanup, 1500\)/)
})

test('launcher cards and drawer rows share the stationary menu threshold', () => {
  const dragImports = itemMenuGestures.match(
    /import \{([\s\S]*?)\} from '\.\.\/Shell\/dragController\.js'/,
  )?.[1] || ''
  assert.match(dragImports, /PRESS_MENU_HOLD_MS/)
  assert.match(dragImports, /PRE_HOLD_MOVE_PX/)
  assert.match(itemMenuGestures, /\}, PRESS_MENU_HOLD_MS\)/)
  assert.match(itemMenuGestures, /> PRE_HOLD_MOVE_PX/)
  assert.match(dragBinding, /\}, PRESS_DRAG_HOLD_MS\)/,
    'the drag stage timing is shared across drawer rows and tabs')
  assert.doesNotMatch(
    drawer.match(/function beginPinnedReorder\([\s\S]*?\n  function onRowPointerDown/)?.[0] || '',
    /PRESS_(?:DRAG|MENU)_HOLD_MS/,
    'the shared controller, not the reorder implementation, owns hold timing',
  )
  assert.doesNotMatch(drawer, /520/)
})

test('drawer artwork is loaded only by rows that are actually mounted', () => {
  assert.match(drawer, /<AppIcon/)
  assert.doesNotMatch(drawer, /preloadAppIcons|APP_ICON_(?:PRIORITY_COUNT|WARM_LIMIT)/)
})

test('double-click edits a drawer row name instead of duplicating its context menu', () => {
  assert.match(drawer, /onDoubleClick=\{event => \{[\s\S]*?actions\.startRename\(kind, id, surface\)/)
})

test('the Settings surface responds to PANE width via a query container', () => {
  const settingsCss = readFileSync(
    new URL('../../SettingsView/SettingsView.css', import.meta.url), 'utf8',
  )
  const urmCss = readFileSync(
    new URL('../../SettingsView/UpdateReviewModal.css', import.meta.url), 'utf8',
  )
  // The pane-sized wrapper is the query container.
  const wrap = shellCss.match(/\.shell__settings-view\s*\{[\s\S]*?\}/)?.[0] || ''
  assert.match(wrap, /container:\s*settings \/ inline-size/)
  // SettingsView reads that container, not the viewport, so a narrow builder pane
  // in a wide screen gets the compact layout (the @media miss the design names).
  assert.match(settingsCss, /@container settings \(max-width: 620px\)/)
  assert.match(settingsCss, /@container settings \(max-width: 400px\)/)
  assert.doesNotMatch(settingsCss, /@media \(max-width: 620px\)/)
  // The update review is modal, but its backdrop belongs to the Settings pane.
  assert.match(urmCss, /\.urm__overlay\s*\{[\s\S]*?position:\s*absolute/)
})

test('a manual platform reconcile refreshes the persistent Settings surface', () => {
  assert.match(shell, /const \[settingsRefreshToken, setSettingsRefreshToken\] = useState\(0\)/)
  assert.match(
    shell,
    /if \(ev\.type === 'shell_apply_now'\) \{\s*setSettingsRefreshToken\(token => token \+ 1\)/,
  )
  assert.match(shell, /active=\{settingsFullBleed \|\| !!settingsPaned\}/)
  assert.match(shell, /refreshToken=\{settingsRefreshToken\}/)
  assert.match(settingsView, /active = true,\s*refreshToken = 0,/)
  assert.match(
    settingsView, /<PlatformUpdates active=\{active\} refreshToken=\{refreshToken\}/,
  )
  const updateOwner = readFileSync(new URL('../../SettingsView/usePlatformUpdates.js', import.meta.url), 'utf8')
  assert.match(
    updateOwner, /useEffect\(\(\) => \{\s*if \(!active\) return\s*refreshPlatform\(\)\s*refreshRebuild\(\)\s*\}, \[active, refreshToken, refreshPlatform, refreshRebuild\]\)/,
  )
})

test('shell generations advertise one explicit update without intercepting navigation', () => {
  assert.match(shell, /markShellUpdateAvailable\(\)/)
  assert.match(shell, /updateAvailable=\{shellUpdateAvailable\}/)
  assert.match(shell, /onUpdateNow=\{applyShellUpdate\}/)
  assert.doesNotMatch(shell, /notifyShell\('A Möbius update is ready\.'/)
  assert.doesNotMatch(shell, /requestShellReload|beforeNavigateRef/)
})

test('the builder no-full-screen invariant scopes to DESTINATIONS, not transient dialogs (§2)', () => {
  // The invariant governs navigable destinations (Settings, takeover views,
  // immersive), NOT dismissible dialogs layered over the workspace. The update
  // review remains modal while its backdrop is scoped to the Settings pane.
  const navSrc = readFileSync(new URL('../../../hooks/useNavigation.js', import.meta.url), 'utf8')
  assert.match(navSrc, /DESTINATIONS, NOT DIALOGS/)
  // The first-use guide is a modal dialog: focus stays inside it and the page behind is inert.
  assert.match(walkthrough, /role="dialog"/)
  assert.match(walkthrough, /aria-modal="true"/)
  assert.match(walkthrough, /aria-label="Dismiss welcome"/)
  const urmCss = readFileSync(
    new URL('../../SettingsView/UpdateReviewModal.css', import.meta.url), 'utf8',
  )
  assert.match(urmCss, /\.urm__overlay\s*\{[\s\S]*?position:\s*absolute/)
})

test('Shell threads the (drag-preview) viewMode into the content derivation and the per-pane chat gate', () => {
  // effectiveViewMode is the ONE descriptor derivation (INV 4): 'panes' during a
  // single-mode drag preview OR the builder EXIT beat, committed mode otherwise.
  assert.match(shell, /const effectiveViewMode = modeMachine\.effectiveViewMode\(modeState/)
  assert.match(shell, /viewMode: effectiveViewMode/)
  // The single-mode drag arms the 'drag-preview' phase through the controller by id
  // (INV 5), and the drop's committed 'panes' is picked up by the committedMode
  // reconcile — no separate SET_VIEW_MODE on commit.
  assert.match(shell, /dragPreviewIdRef\.current = mode\.dragArm\(/)
  assert.match(shell, /mode\.dragCancel\(dragPreviewIdRef\.current\)/)
  assert.match(shell, /multiPane, single, focusedActiveKey, fullBleedKey,[\s\S]*visibleAppIds, visibleChatIds/)
  // Each retained owner paints only in its own world. Standard and Builder can
  // retain the same chat without sharing geometry or activating both runtimes.
  assert.match(shell, /const standardOwner = world === STANDARD_CHAT_WORLD/)
  assert.match(shell, /const builderPainted = !standardOwner[\s\S]*effectiveViewMode === 'panes'/)
  assert.match(shell, /runtimeActive=\{surfaceVisible && chatPanesVisible && role !== 'held'\}/)
})

test('DRAG IS BUILDING: arming in single mode unfolds a builder preview; any drop commits panes', () => {
  // No drag-deny anymore — arming always proceeds; a single-mode arm turns on the
  // render-only builder preview (Shell flips it via onPreviewBuilder / effectiveViewMode).
  assert.doesNotMatch(dragBinding, /dragArmingBlocked|onDragBlocked/)
  assert.match(dragBinding, /if \(workspaceStateRef\.current\.ws\.viewMode === 'single'\) onPreviewBuilder\?\.\(true\)/)
  assert.match(dragBinding, /onPreviewBuilder\?\.\(false\)/) // cleared on cleanup (commit AND cancel)
  // ANY single-mode drop commits builder mode (folds in the former single-leaf flip);
  // the flip is folded into OPEN_TAB_AT so ONE undo reverts both tree and viewMode.
  assert.match(dragBinding, /const flipToPanes = before\.viewMode === 'single'/)
  assert.match(dragBinding, /flipViewMode: flipToPanes \? 'panes' : null/)
  assert.doesNotMatch(dragBinding, /dispatchWorkspace\(\{ type: 'SET_VIEW_MODE'/)
  // §8: "committed" is the ACTUAL workspace change, not a stale lit-zone flag.
  assert.match(dragBinding, /return workspaceStateRef\.current\.ws !== before/)
  assert.match(dragBinding, /if \(moveRAF\) \{[\s\S]*?cancelAnimationFrame\(moveRAF\)[\s\S]*?doMoveWork\(\)/)
  assert.match(dragBinding, /const didCommit = curZone \? commitDrop\(\) : false/)
  // The drag-deny shake is gone from the CSS too.
  assert.doesNotMatch(shellCss, /is-vibrating|shell-brand-shake|shell-brand-pulse/)
})

test('the builder preview cannot outlive its drag session past one visibility boundary', () => {
  // The render-only builder preview (dragPreviewBuilder) is a SHARED effectiveViewMode
  // override; a session that strands it true wedges the workspace tiled forever. Two
  // guards keep it bounded:
  // (1) SOURCE — pagehide joins the per-session teardown, so a BFCache freeze that
  //     fires no pointercancel/blur/visibilitychange still cancels the drag.
  assert.match(dragBinding, /const onPageHide = \(\) => cleanup\(\{ suppressClick: menuOpened \|\| armed \|\| scrolling \}\)/)
  assert.match(dragBinding, /window\.addEventListener\('pagehide', onPageHide\)/)
  assert.match(dragBinding, /window\.removeEventListener\('pagehide', onPageHide\)/)
  // (2) BACKSTOP — a persistent foreground reconcile force-cleans any session still
  //     standing at a visible/pageshow edge (its going-out teardown was skipped) and
  //     asserts the override is off. suppressClick:true so a late click after the
  //     force-clean cannot activate the source (finding 4). It acts on the OPPOSITE
  //     edge from the teardown, so the two never double-handle, and it never cancels
  //     a genuinely live drag (a live drag never receives these edges).
  assert.match(dragBinding, /function reconcileStaleSession\(\) \{[\s\S]*?activeCleanup\?\.\(\{ suppressClick: true \}\)[\s\S]*?onPreviewBuilder\?\.\(false\)/)
  assert.match(dragBinding, /if \(document\.visibilityState === 'visible'\) reconcileStaleSession\(\)/)
  assert.match(dragBinding, /window\.addEventListener\('pageshow', reconcileStaleSession\)/)
  assert.match(dragBinding, /document\.addEventListener\('visibilitychange', onForegroundVisible\)/)
  // Both foreground listeners are torn down with the effect.
  assert.match(dragBinding, /window\.removeEventListener\('pageshow', reconcileStaleSession\)/)
  assert.match(dragBinding, /document\.removeEventListener\('visibilitychange', onForegroundVisible\)/)
  // (3) NEXT-INTERACTION — a visible->visible steal (partial occlusion / split-screen)
  //     fires NEITHER edge; the next pointerdown reconciles a standing session whose
  //     pointer is dead (no live capture), then proceeds. Pointer identity is NOT a
  //     liveness signal because mobile reuses ids across sequential gestures. This
  //     newer boundary needs no old-gesture click guard; adding one would eat the
  //     fresh tap on the same drawer row. A live drag keeps its capture, so it stays.
  assert.match(dragBinding, /function standingSessionPointerIsLive\(\) \{[\s\S]*?hasPointerCapture\?\.\(activePointerId\)/)
  assert.match(dragBinding, /if \(!standingSessionPointerIsLive\(\)\) \{\s*activeCleanup\(\)/)
  assert.match(dragBinding, /clearPendingSourceClick\?\.\(\)[\s\S]*?if \(activeCleanup\)/)
  // The invariant now spans one boundary OR one subsequent interaction.
  assert.match(dragBinding, /may outlive its session by at most ONE visibility\/foreground boundary,\s*\n?\s*\/\/ or at most one subsequent user interaction/)
})

test('workspace focus, drag label, and cancel visuals remain coherent', () => {
  // The focused pane's active tab is the base fill: no workspace override that
  // could restore an accent border or the old persistent underline.
  assert.doesNotMatch(css, /\.workspace__strip--focused \.shell__tab--active \{/)
  // Fixed drag chrome remains clamped inside the viewport edge.
  assert.match(dragBinding, /const viewportWidth = viewport\.width \|\| window\.innerWidth/)
  assert.match(dragBinding, /const maxLeft = Math\.max\(margin, viewportWidth - chipWidth - margin\)/)
  assert.match(dragBinding, /Math\.max\(margin, Math\.min\(left, maxLeft\)\)/)
  // V6: a CANCELLED drag blurs the drag-origin row so its focus ring clears; a
  // committed drop keeps focus (the tab moved).
  assert.match(dragBinding, /if \(suppressClick && !committed\) srcEl\.blur\?\.\(\)/)
})

test('workspace drag batches geometry reads before frame writes', () => {
  assert.match(dragBinding, /chipWidth = chipEl\.offsetWidth \|\| 0/,
    'the drag label width is measured once when it becomes visible')
  const frame = dragBinding.match(/const doMoveWork = \(\) => \{[\s\S]*?\n      \}/)?.[0] || ''
  assert.ok(frame.indexOf('const box = contentBox()') >= 0)
  assert.ok(frame.indexOf('const box = contentBox()') < frame.lastIndexOf('positionChip(cx, cy, isTouch, key)'))
  assert.match(frame, /updateAutoScroll\(cx, cy, box\)/)
  assert.match(frame, /toLocal\(cx, cy, box\)/)
  assert.match(dragBinding, /measureStrip\(autoPaneId, box\)/,
    'auto-scroll shares its content rect across strip and pointer measurements')
})

// ── H1 (was M5): a slot app uninstalled while closed must not survive the first
// reconcile — BUT absence from the NetworkFirst list is not deletion evidence ─────
test('H1: the initial slot-app reconcile confirms absence with an authoritative 404 probe', () => {
  // The single-world slot app is pinned even while builder paints, so the present->
  // absent eviction (gated on seenAppIds) never fires for a slot app uninstalled
  // while the browser was CLOSED — it was never "seen present" this session. Its
  // one-shot check must NOT trust the /api/apps/ list's absence (NetworkFirst → a
  // stale SW cache fallback is indistinguishable from a live response); it probes the
  // AUTHORITATIVE per-app endpoint and deletes ONLY on a real 404, mirroring the chat
  // 404-probe (cancelled + stale guards).
  const effect = appFrameCache.match(
    /A Standard-world slot restored from disk[\s\S]*?\[apps, appsLiveFetched, closeRemovedApp, workspaceStateRef\]\)/,
  )?.[0] || ''
  assert.ok(effect.length > 0, 'found the slot-app probe effect')
  assert.match(effect, /if \(!appsLiveFetched \|\| initialSlotReconciledRef\.current\) return/)
  assert.match(effect, /const slot = workspaceStateRef\.current\.ws\.singleScreen/)
  // Fast path: a slot app the live list already vouches for is skipped, no probe.
  assert.match(effect, /if \(apps\.some\(app => Number\(app\.id\) === Number\(slot\.id\)\)\) return/)
  // The authoritative per-app probe via the shared deletion-evidence contract, and
  // teardown ONLY on a 'deleted' verdict (a real 404).
  assert.match(effect, /probeDeletion\(`\/apps\/\$\{encodeURIComponent\(slotId\)\}`\)/)
  assert.match(effect, /if \(verdict === 'deleted'\) closeRemovedApp\(slotId, 'uninstalled'\)/)
  // Stale-guard: a slot change mid-probe must never delete the new slot.
  assert.match(effect, /const current = workspaceStateRef\.current\.ws\.singleScreen/)
  assert.match(effect, /Number\(current\.id\) !== Number\(slotId\)[\s\S]*?\) return/)
  // Cancelled-guard cleanup, like the chat cold-restore probe.
  assert.match(effect, /let cancelled = false/)
  assert.match(effect, /return \(\) => \{ cancelled = true \}/)
  // Close as deleted (the reducer clears the slot); the shared dispatch boundary,
  // tested below, owns the New Chat landing rather than this effect patching it.
  assert.match(appFrameCache, /reason: 'deleted'/)
  assert.doesNotMatch(effect, /requestEmptySingleNewChat/)
})

// The shared deletion-evidence contract both cold-restore probes route through: list
// absence is a HINT, an authoritative per-resource 404 is the only proof of deletion.
test('deletion-evidence contract: probeDeletion classifies 404 vs exists vs unknown', () => {
  const client = readFileSync(new URL('../../../api/client.js', import.meta.url), 'utf8')
  assert.match(client, /export async function probeDeletion\(path\)/)
  assert.match(client, /if \(res\.status === 404\) return 'deleted'/)
  assert.match(client, /if \(res\.ok\) return 'exists'/)
  assert.match(client, /return 'unknown'/)
  // Both cold-restore probes read the SAME contract (rhyme, not two copies).
  assert.match(appFrameCache, /probeDeletion\(`\/apps\//)
  assert.match(shell, /probeDeletion\(`\/chats\//)
  assert.match(shell, /probeDeletion\(`\/projects\//)
})

// A tab for a project deleted elsewhere renders nothing, so restoring it used to
// leave a blank shell that never finished loading. It must be closed, and only on
// a direct 404, with the Projects list shown if it was on screen.
test('a deleted project tab is closed on proof of deletion, never left blank', () => {
  const start = shell.indexOf('const projectsLiveFetched')
  const effect = shell.slice(start, shell.indexOf('// App delete lives here', start))
  assert.ok(start > 0)
  assert.match(effect, /projectsQuery\.isSuccess && projectsQuery\.isFetchedAfterMount/)
  assert.match(effect, /projectById\.has\(id\) \|\| parseAppSourceProjectId\(id\)/)
  assert.match(effect, /verdict === 'deleted' && !reappeared\) closeRemovedProject\(projectId\)/)
  const helper = shell.slice(shell.indexOf('function closeRemovedProject'), start)
  assert.match(helper, /if \(showProjects \|\| showing\) navTo\('projects'\)/)
  // One reducer action clears builder panes AND the Standard single-screen slot;
  // a per-tab close would miss a result saved only in that slot.
  assert.match(helper, /dispatchWorkspace\(\{ type: 'CLOSE_PROJECT_TABS', projectId: id \}\)/)
  assert.doesNotMatch(helper, /type: 'CLOSE_TAB'/)
  // Deleting a project here takes the same path.
  assert.match(shell, /closeRemovedProject\(projectId, \{ showProjects: true \}\)/)
})

test('round4-3: the null-slot landing is passive and interactive New Chat uses ChatView', () => {
  assert.match(workspaceViewSrc, /export const EMPTY_SINGLE_SURFACE_KEY = 'home:new-chat'/)
  assert.match(shell,
    /fullBleedKey === EMPTY_SINGLE_SURFACE_KEY && \([\s\S]*<NewChatLanding[\s\S]*failure=\{newChatLandingFailure\}/)
  assert.match(shell,
    /setNewChatPresentation\(presentation\)[\s\S]*applyModeDestination\(\{[\s\S]*chatId,[\s\S]*paneId: ws\.focusedPaneId/,
    'the final client id must mount in the workspace immediately')
  assert.match(shell,
    /<PaneChatView[\s\S]*newChatSession=\{newChatSession\}[\s\S]*onNewChatSubmit=\{queueDraftFirstNewChat\}/)
  assert.match(shell,
    /materialized: true,[\s\S]*chatInfo: createdChatDetailCache\(result\.chat\)\?\.chatInfo \?\? null/,
    'the accepted create response must unlock the model picker without another read')
  assert.match(shell, /retryDraftFirstNewChat/)
  assert.match(chatView,
    /const provisionalNewChat = !!newChatSession[\s\S]*onSubmit=\{provisionalNewChat \? handleProvisionalNewChatSubmit : handleSubmit\}/,
    'the canonical composer owns both pre-allocation and ordinary Send')
  // Big uploads may first pass the shared-folder prompt, which still hands
  // every file to the same canonical owner.
  assert.match(chatView,
    /useSharedFolderUploadGate\(\{\s*chatId, addFiles: addChatFiles,/,
    'the upload gate delegates to the canonical draft/file owner')
  assert.match(chatView,
    /pendingFiles=\{pendingFiles\}[\s\S]*onAddFiles=\{uploadGate\.addFiles\}[\s\S]*onAttachClick=\{\(\) => attachTriggerRef\.current\?\.\(\)\}/,
    'the canonical draft/file owner is available before allocation')
  assert.match(composerPopover, /\{onAttachClick && \(/,
    'the canonical New Chat Brain exposes Files or photos')
  assert.match(composerPopover, /\{!embedded && onOpenChanges && \(/,
    'the canonical New Chat Brain exposes Changes')
  assert.match(composerPopover,
    /\{\(onOpenUsage \|\| onOpenSummary \|\| onOpenInspector\) && \(/,
    'the full canonical option set cannot be stranded behind a temporary composer')
  assert.doesNotMatch(newChatLanding, /ChatInputBar|ComposerPopover|inputRef/,
    'the passive landing must never become a second interactive owner')
  assert.match(newChatLanding, /className="chat chat--empty"/)
  assert.match(newChatLanding, /className="chat__empty-wrap"/)
  assert.match(newChatLanding, /className="chat__empty-glyph"/)
  assert.match(newChatLanding, /What&apos;s on your mind\?/)
  assert.match(newChatLanding, /Couldn’t start a new chat/)
})

// ── Retired live-layout mode plumbing is gone ───────────────────────────────
test('mode transitions have one browser scene owner and no legacy CSS controller', () => {
  const controller = modeControllerSrc
  assert.match(shell, /mode\.dragArm\(\)/)
  assert.doesNotMatch(controller, /getAnimations|animationName|setTimeout|presentation/)
  assert.doesNotMatch(css, /shell-mode-(?:slide|promote|strip)|data-mode-motion/)
  assert.doesNotMatch(workspaceViewSrc, /deriveExitPlan|deriveEnterPlan|transitionSignature/)
  assert.match(modeViewTransitionSrc, /transition\.finished\.then\([\s\S]*?settle\(id\)/)
  assert.match(shell, /const requestEmptySingleNewChat = useCallback\(\(\) =>/)
})

test('authenticated launch cover waits for the shell first frame', () => {
  const staticBoot = index.slice(
    index.indexOf('var isChatEmbed'),
    index.indexOf("// Prevent browser from scrolling to top on refresh."),
  )
  assert.match(staticBoot, /if \(isChatEmbed\) \{[\s\S]*?s\.remove\(\)/,
    'only the inert embed may remove the cover before React starts')
  assert.doesNotMatch(staticBoot, /isChatEmbed \|\| hasOwnerToken/,
    'an owner token alone is not visual readiness')

  assert.match(app,
    /const \[shellVisualReady, setShellVisualReady\] = useState\(false\)[\s\S]*?const markShellVisualReady = useCallback/,
    'App must wait for a shell-owned visual readiness signal')
  assert.match(app,
    /if \(!hasToken \|\| status !== 'shell' \|\| isRestoring\) return[\s\S]*?STANDALONE_APP \|\| shellVisualReady \|\| showingDegradedNotice[\s\S]*?removeSplash\(\)/,
    'restored authenticated shells keep the cover until a safe visible surface exists')
  assert.match(app, /<Shell onInitialVisualReady=\{markShellVisualReady\} \/>/)

  assert.match(shell,
    /PaneChatView calls this after the destination's display-ready frame has[\s\S]*?markInitialVisualReady\(\)/,
    'a real chat releases the cover only after its own stable frame')
  assert.match(shell,
    /if \(activeView === 'chat' && activeChatId\) return undefined/,
    'the generic fallback must not pre-empt a concrete chat restoration')
})

test('root recovery releases the authenticated launch cover', () => {
  const app = readFileSync(new URL('../../../App.jsx', import.meta.url), 'utf8')
  const boundary = readFileSync(
    new URL('../../ErrorBoundary/ErrorBoundary.jsx', import.meta.url),
    'utf8',
  )
  assert.match(app, /<ErrorBoundary label="app" onError=\{removeSplash\}>/)
  assert.match(boundary, /componentDidCatch\(error, info\)[\s\S]*?this\.props\.onError\?\.\(error\)/)
})

// Execute the Shell's actual callback with provider-free dependencies. This
// catches promise-ordering regressions that source-shape assertions cannot.
const source = shell
const start = source.indexOf('  const setChatArchived = useCallback(')
const end = source.indexOf('  const archivedChatIds =', start)
assert.ok(start > 0 && end > start)
const makeCallback = new Function('deps', `with (deps) { ${source.slice(start, end)} return setChatArchived }`)

test('complete and scoped reads both preserve pending archive intent', () => {
  assert.match(source, /const reconcileCreatedChats = useCallback\([\s\S]*?withPendingChatArchives\([\s\S]*?archiveActionsRef\.current/)
  assert.match(source, /applyRows: \(ids, fresh\) => \{[\s\S]*?withPendingChatArchives\(fresh, archiveActionsRef\.current\)/)
})

function deferred() {
  let resolve, reject
  const promise = new Promise((res, rej) => { resolve = res; reject = rej })
  return { promise, resolve, reject }
}

function harness() {
  let rows = [{ id: 'a', archived_at: null, pinned_at: 'pin' }]
  let server = { ...rows[0] }
  const chatsRef = { current: rows }
  const archiveActionsRef = { current: new Map() }
  const archiveRequestsRef = { current: new Map() }
  const calls = []
  const notices = []
  const refreshes = []
  const requests = []
  const request = archived => {
    const pending = deferred()
    calls.push(archived ? 'archive' : 'restore')
    requests.push({ ...pending, archived })
    return pending.promise.then(response => {
      if (response.ok) server = {
        ...server,
        archived_at: archived ? 'server-archive' : null,
        pinned_at: archived ? null : server.pinned_at,
      }
      return response
    })
  }
  const deps = {
    useCallback: fn => fn,
    chatsRef, archiveActionsRef, archiveRequestsRef, withChatArchive,
    projectChatList(project) { rows = project(rows); chatsRef.current = rows },
    api: { chats: { archive: () => request(true), unarchive: () => request(false) } },
    refreshChatRows(id) {
      refreshes.push(id)
      rows = withPendingChatArchives([{ ...server }], archiveActionsRef.current)
      chatsRef.current = rows
    },
    notifyShell(message, options) { notices.push({ message, options }) },
  }
  return {
    act: makeCallback(deps), calls, notices, refreshes, requests,
    get row() { return rows[0] },
    fullRead(row) {
      rows = withPendingChatArchives([row], archiveActionsRef.current)
      chatsRef.current = rows
    },
  }
}

async function tick() { await Promise.resolve(); await Promise.resolve() }

test('rapid archive then restore serializes writes; first failure cannot undo latest intent', async () => {
  const h = harness()
  const first = h.act('a', true)
  const second = h.act('a', false)
  assert.equal(h.row.archived_at, null, 'second intent projects immediately')
  await tick()
  assert.deepEqual(h.calls, ['archive'], 'restore waits for first write')
  h.fullRead({ id: 'a', archived_at: 'stale-server', pinned_at: null })
  assert.equal(h.row.archived_at, null, 'complete list read cannot clobber pending restore')
  h.requests[0].resolve({ ok: false })
  await first
  await tick()
  assert.deepEqual(h.calls, ['archive', 'restore'])
  assert.equal(h.row.archived_at, null)
  assert.deepEqual(h.refreshes, [], 'stale settlement cannot refresh or roll back')
  h.requests[1].resolve({ ok: true })
  await second
  assert.deepEqual(h.refreshes, ['a'])
  assert.equal(h.row.archived_at, null, 'last scoped read reflects committed server state')
  assert.equal(h.notices.length, 1)
  assert.equal(h.notices[0].options.action.label, 'Undo')
})

test('failed last intent refreshes server truth and successful archive retains Undo', async () => {
  const h = harness()
  const first = h.act('a', true)
  await tick()
  h.requests[0].resolve({ ok: true })
  await first
  assert.equal(h.row.archived_at, 'server-archive')
  assert.equal(h.notices[0].options.action.label, 'Undo')
  const second = h.act('a', false)
  await tick()
  h.requests[1].resolve({ ok: false })
  await second
  assert.equal(h.row.archived_at, 'server-archive', 'failed restore uses authoritative scoped row')
  assert.match(h.notices[1].message, /Couldn’t restore/)
})

test('archiving a chat the list has not read yet files it and brings its row in', async () => {
  const h = harness()
  h.fullRead({ id: 'other', archived_at: null, pinned_at: null })
  const pending = h.act('a', true)
  await tick()
  assert.deepEqual(h.calls, ['archive'], 'an unseen id still reaches the server')
  h.requests[0].resolve({ ok: true })
  assert.equal(await pending, true)
  assert.deepEqual(h.refreshes, ['a'])
  assert.equal(h.row.archived_at, 'server-archive')
  assert.equal(h.notices[0].options.action.label, 'Undo')
})

test('unreachable archive says so and offers Try again', async () => {
  const h = harness()
  const first = h.act('a', true)
  await tick()
  h.requests[0].reject(new TypeError('Load failed'))
  assert.equal(await first, false)
  assert.equal(h.row.archived_at, null, 'failure settles from the server row')
  assert.match(h.notices[0].message, /Couldn’t archive that chat: Möbius couldn’t be reached\./)
  assert.equal(h.notices[0].options.variant, 'error')
  assert.equal(h.notices[0].options.action.label, 'Try again')
  const retry = h.notices[0].options.action.onAction()
  await tick()
  assert.deepEqual(h.calls, ['archive', 'archive'])
  h.requests[1].resolve({ ok: true })
  assert.equal(await retry, true)
  assert.equal(h.row.archived_at, 'server-archive')
})

test('a server error reads differently from an unreachable server', async () => {
  const h = harness()
  const first = h.act('a', true)
  await tick()
  h.requests[0].resolve({ ok: false })
  await first
  assert.match(h.notices[0].message, /Couldn’t archive that chat: Möbius hit an error\./)
})

test('Undo reverses a committed archive without creating another Undo', async () => {
  const h = harness()
  const first = h.act('a', true)
  await tick()
  h.requests[0].resolve({ ok: true })
  await first
  h.notices[0].options.action.onAction()
  await tick()
  assert.deepEqual(h.calls, ['archive', 'restore'])
  h.requests[1].resolve({ ok: true })
  await tick()
  assert.equal(h.row.archived_at, null)
  assert.equal(h.notices.length, 1)
})

test('pane layout actions live in the pane menu, apart from show-all and the close-only tab menu', () => {
  // Splitting makes a pane; "Show all panes" only reveals the ones that exist.
  assert.match(paneStrip, /export function PaneMenuButton\(/)
  assert.match(paneStrip, /aria-label="Pane actions"/)
  assert.match(paneStrip, /label: 'Split right', run: \(\) => onSplit\(paneId, 'right'\)/)
  assert.match(paneStrip, /label: 'Split down', run: \(\) => onSplit\(paneId, 'bottom'\)/)
  assert.match(paneStrip, /label: 'Close pane', run: \(\) => onClose\(paneId\)/)
  assert.match(paneStrip, /\{paneActions && !paneFocused && \(\s*<PaneMenuButton/,
    'a maximized pane offers only "Show all panes"')
  // Same bounds as a drag split, and only while every pane is shown.
  assert.match(chrome, /if \(!onSplitPane \|\| !onClosePane \|\| focusedPaneViewId != null\) return null/)
  assert.match(chrome, /splitRight: canSplit\(workspace, paneId, 'right', mode, contentRect\)/)
  assert.match(chrome, /close: projection\.visibleLeaves\.length > 1/)
  // Split opens a new chat beside the pane (never steals a tab); close is undoable CLOSE_PANE.
  assert.match(shell, /onSplitPane=\{\(paneId, edge\) => \{ void openNewChatPane\(\{ paneId, edge \}\) \}\}/)
  assert.match(shell, /onClosePane=\{paneId => dispatchWorkspace\(\{ type: 'CLOSE_PANE', paneId \}\)\}/)
  assert.match(shell, /target: \{ paneId: paneId \?\? ws\.focusedPaneId, edge \}/)
  // The menu button is a trailing control the hidden-tab measurement respects.
  assert.match(paneStrip, /':scope > \.shell__tab-overflow, :scope > \.workspace__pane-menu, :scope > \.workspace__pane-focus'/)
})

test('"+N" opens a searchable list of every tab in the strip, each closable', () => {
  // Every tab, not only the hidden ones, so 20-30 open tabs stay findable.
  assert.match(paneStrip, /const listed = tabs\s*\.map\(\(tab, index\) => \(\{ tab, label: fullLabels\[index\] \|\| '', key: tabModel\.tabKey\(tab\) \}\)\)\s*\.filter\(row => !needle \|\| row\.label\.toLowerCase\(\)\.includes\(needle\)\)/)
  assert.match(paneStrip, /aria-label="All tabs"/)
  assert.match(paneStrip, /placeholder="Search tabs"/)
  assert.match(paneStrip, /focusSelector: '\.shell__tab-list-search input'/,
    'opening the list puts the caret in search')
  assert.match(paneStrip, /if \(event\.key === 'Enter' && listed\[0\]\)[\s\S]*?choose\(listed\[0\]\.tab\)/,
    'Enter opens the first match')
  assert.match(paneStrip, /aria-current=\{key === activeKey \? 'true' : undefined\}/)
  assert.match(paneStrip, /aria-label=\{`Close \$\{title\}`\}[\s\S]*?onClick=\{\(\) => onClose\(tab\)\}/)
  // Both strips pass the one shared close action.
  assert.match(paneStrip, /onChoose=\{\(tab\) => onActivate\(pane\.id, tab\)\}\s*onClose=\{onClose\}/)
  assert.match(shell, /onChoose=\{activateTab\}\s*onClose=\{closeTab\}/)
  // The search field keeps its own caret keys inside the menu.
  assert.match(paneStrip, /if \(event\.target\?\.tagName === 'INPUT' && event\.key !== 'Tab' && event\.key !== 'ArrowDown'\) return/)
})
