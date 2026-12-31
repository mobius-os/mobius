import { useState, useEffect, useRef, useCallback } from 'react'
import {
  dropPopsForEntry,
  isMobiusNavState,
  isTopmostAppEntry,
  isCurrentRetiredAppEntry,
  retireAppEntries,
  navEntryId,
  navEntryIndex,
  navTraversalDirection,
  ownerKeyOf,
  pushNavEntry,
  replaceNavEntry,
  selectNavPopTarget,
  updateCurrentNavEntry,
} from '../lib/navHistory.js'
import { requestChatQuestionReveal } from '../lib/chatQuestionReveal.js'
import { isShellLinkId } from '../lib/notificationTarget.js'
import { resolveInitialNav } from '../lib/resolveInitialNav.js'
import {
  consumeReturnView,
  parseShellDeepLink,
  persistActiveNavigation,
  previousPageDied,
  readRestoredCanvas,
  readStoredChatId,
  rememberReturnView,
} from '../lib/navigationPersistence.js'
import { parseAppSourceProjectId } from '../lib/appSourceProject.js'
import { drawerOpenBlockedByDrag } from '../lib/drawerLifecycle.js'
import { shellReload } from '../lib/shellReloadState.js'
import { isOwnerWorkspace, localStore, ownerStore } from '../lib/workspaceStorage.js'
import { recordClientError } from '../lib/errorLog.js'
import { noteChatOpening } from '../lib/chatOpenNotes.js'
import * as tabModel from '../components/Shell/tabModel.js'
import { openLinkedFile } from '../components/Shell/workspacePlacement.js'
import * as paneModel from '../components/Shell/paneModel.js'

const MAX_APP_SENTINELS = 20

// How long a drawer close may wait for its history traversal before openDrawer
// treats the traversal as LOST and reconciles from the classic store (see
// openDrawer). Real same-document commits land within tens of milliseconds;
// this is deliberately far above that so a merely-slow traversal is never
// raced, while a wedged-engine loss (WebKit Navigation API) stays recoverable
// by the user's next tap instead of requiring a full relaunch.
const DRAWER_CLOSE_TRAVERSAL_GRACE_MS = 1500

// Returns true if ANY (paneId, appId) owner in the per-owner sentinel map has
// pending back-targets. Used by the popstate / onNavigate early-return guards:
// even when the currently-visible app has zero sentinels (e.g. you just switched
// to Notes), an INACTIVE app's sentinels (Klix at comment depth) are still real
// back-targets — the OS back-gesture should be intercepted so handleBack can
// route them properly.
function _anyAppHasSentinels(map) {
  for (const n of map.values()) {
    if (n > 0) return true
  }
  return false
}

// A shell `nav` entry above the first one has a shell entry behind it. After a
// reload resumes such an entry, the destructive navStack is empty, but Back
// still belongs to the shell rather than leaving Möbius.
function hasShellEntryBelow(state) {
  return navEntryIndex(state) > 0 && state?.kind === 'nav'
}

// A restorable route carries a `paneId` HINT (design §5). The hint is never a
// foreign key — it may be stale after a close, move, reload, or Forward — so no
// restore fails solely because the hinted pane is dead; `restoreRoute` degrades
// a dead hint to the focused pane.
function navRoute(view, chatId, appId, paneId, extra = null) {
  return {
    view,
    chatId: chatId ?? null,
    appId: appId ?? null,
    paneId: typeof paneId === 'string' ? paneId : null,
    ...(extra || {}),
  }
}

function isRestorableRoute(route) {
  return route && ['chat', 'canvas', 'apps', 'projects', 'project', 'artifact', 'remote-chat', 'settings', 'file'].includes(route.view)
}

function sameRoute(a, b) {
  return a?.view === b?.view
    && String(a?.chatId ?? '') === String(b?.chatId ?? '')
    && String(a?.appId ?? '') === String(b?.appId ?? '')
    && String(a?.projectId ?? '') === String(b?.projectId ?? '')
    && String(a?.filePath ?? '') === String(b?.filePath ?? '')
    && String(a?.artifactRef ?? '') === String(b?.artifactRef ?? '')
    && String(a?.remoteChatRef ?? '') === String(b?.remoteChatRef ?? '')
    && String(a?.paneId ?? '') === String(b?.paneId ?? '')
}

// Last active chat id, read defensively (private-mode / disabled storage throws).
const safeStoredChatId = readStoredChatId

// Parse deep-link URL. A COLD notification tap lands on the in-scope
// shell form `/shell/?app=<id-or-slug>` (or `?chat=<id>`) — this reopens
// the installed standalone PWA instead of a browser tab, because it's
// inside the manifest scope (`/shell/`).
export const deepLink = parseShellDeepLink(window.location)
// Seed once per page load, not once per Shell/ChatView mount. An unconsumed
// request stays available to the first eligible visible chat surface.
if (deepLink?.view === 'chat' && deepLink.focusQuestion) {
  requestChatQuestionReveal(deepLink.chatId, deepLink.questionId)
}

// Read once per page load: the browser killed this tab's previous page. The
// workspace boots without any app mounted (paneModel.withoutBootApps) and the
// cold-restored app is not pre-mounted, so a crashing app cannot loop.
export const recoveringFromCrash = previousPageDied()

// Cold-restore of the active view/app (mirror of moebius_active_chat) so a
// COLD relaunch of the shell PWA lands on the app the user was viewing
// instead of defaulting to a chat. Only the canvas needs an explicit
// signal (chat is the default). shellReload / deepLink (an explicit
// destination for THIS load) take precedence — see below.
// A guest has no owner cold-restore or return view; it restores from its own
// navigationStorage when the hook mounts.
const ownerWorkspace = isOwnerWorkspace()
const restored = readRestoredCanvas(ownerStore())

const returnView = ownerWorkspace ? consumeReturnView() : null

// The app id cold-restored to the canvas (null unless the storage-restore
// — not shellReload/deepLink — drove it). The restore is OPTIMISTIC: this
// hook can't see the apps list, so Shell validates this id against the
// live /api/apps list ONCE and demotes a restored-but-uninstalled canvas
// to chat. See ARCHITECTURE.md (Navigation back-stack + drawer model).
export const coldRestoredCanvasAppId =
  (!recoveringFromCrash && !shellReload?.activeView && !deepLink?.view
    && restored?.view === 'canvas')
    ? restored.appId
    : null

/**
 * Navigation: an ADAPTER above the workspace reducer (design §1 ownership
 * boundary) + drawer-as-virtual-route + custom navStack.
 *
 * **READ ARCHITECTURE.md "Workspace model" and "Navigation back-stack +
 * drawer model"**, plus the focused navigation/workspace tests, before
 * editing this file.
 *
 * The workspace reducer (paneModel.js) is the single live authority for what is
 * on screen: pane contents, per-pane active tabs, and `focusedPaneId`. This hook
 * OWNS only navigation mechanics — drawer state, the Settings overlay flag,
 * history refs/queues, and the per-(pane,app) sentinel registry — and DERIVES
 * the legacy `{activeView, activeChatId, activeAppId}` triple from the focused
 * pane's active tab. `navTo`/`restoreRoute` dispatch workspace actions rather
 * than owning parallel state; Settings is the only view state navigation owns.
 *
 * Args:
 *   workspace           the render-time `ws` used to derive the returned triple.
 *   workspaceStateRef   the synchronously-advanced reducer state (`{ws, undo}`)
 *                       that event/history callbacks read as `.current.ws`.
 *   dispatchWorkspace   Shell's synchronous dispatch adapter (advances the ref
 *                       before the raw reducer dispatch), never raw React
 *                       dispatch — so two events in one React batch observe each
 *                       other.
 *   visiblePaneIds      the renderer's committed set of visible pane ids.
 *   replaceImplicitBootTab
 *                       true when the only boot tab is the unpinned home
 *                       surface, which an explicit deep link replaces.
 *   beforeDrawerOpenRef   captures focus before the modal makes content inert.
 *   beforeRestoreRouteRef optional synchronous Back/Forward destination hook,
 *                       run after validation but before workspace mutation.
 *   openEmptyChatHomeRef  Shell's Builder New chat for a Back that reaches the
 *                       empty home with no previous chat. It must make that
 *                       chat the focused tab synchronously, before and apart
 *                       from allocation, which Shell owns.
 *   showInProjectRef    (chatId) => the id of the project that chat belongs to,
 *                       asking it to show the chat, or null for a chat of this
 *                       Möbius. A project's chat opens only inside its project,
 *                       whoever opens it.
 *   showInReceivedRef   (chatId) => the id of the chat shared with the owner
 *                       that her own agent works on in that one, picking her
 *                       agent there, or null for any other chat.
 *   homeProjectRef      (chatId) => the project that chat belongs to, asking
 *                       nothing of it.
 *
 * Three load-bearing pieces remain: `openDrawer` pushes one mobile sentinel;
 * `navTo` retags that sentinel or pushes one ordinary destination; every modal
 * close funnels through `history.back()` → `handleBack`'s drawer-first guard.
 * Desktop sidebar preference and visibility intentionally live outside this
 * hook in Shell/useDesktopSidebar.
 */
export default function useNavigation({
  workspace,
  workspaceStateRef,
  dispatchWorkspace,
  visiblePaneIds,
  blobValid,
  replaceImplicitBootTab,
  dragActiveRef,
  beforeRestoreRouteRef,
  beforeDrawerOpenRef,
  openEmptyChatHomeRef,
  showInProjectRef,
  showInReceivedRef,
  homeProjectRef,
  navigationStorage = localStore(),
  routePath = '/shell/',
}) {
  // Monotonic presentation signal for re-revealing an already-active tab. The
  // semantic route remains a no-op (no history or workspace write), but a drawer
  // activation can still bring a horizontally clipped tab back into view.
  const [tabRevealRevision, setTabRevealRevision] = useState(0)
  // Resolve the initial view AND whether HOME must be seeded beneath it as the
  // back-stack root, in ONE place (resolveInitialNav) — enforces "HOME is always
  // the root of the shell back-stack" so a deep entry (notification deep-link,
  // cold-restore, shell-reload) can never strand Back with nothing to pop. Lazy
  // so it's computed exactly once; `seedHome` is consumed by the mount effect.
  const [initialNav] = useState(() => resolveInitialNav({
    shellReload,
    deepLink,
    returnView,
    restored: ownerWorkspace ? restored : readRestoredCanvas(navigationStorage),
    storedChatId: safeStoredChatId(navigationStorage),
  }))
  // Settings is the ONLY view state navigation owns globally (§1). It is the
  // full-workspace TAKEOVER overlay used in single mode (and when the builder
  // flag is off); in builder mode Settings is a pane TAB instead, so the overlay
  // stays closed and the tab drives the surface. `settingsOpen` therefore means
  // strictly "the takeover overlay is up" — NOT "the focused content is Settings"
  // (a builder tab is that without the overlay). The render tells the two apart
  // via this flag alone, never via `activeView` (design: structural separation).
  //
  // A reload/return-to-settings opens the overlay ONLY when Settings is NOT a
  // builder tab; in builder mode the persisted blob restores the Settings tab and
  // the boot effect re-opens it, so the overlay must start closed.
  const [settingsOpen, setSettingsOpen] = useState(
    initialNav.view === 'settings'
    && workspace.viewMode !== 'panes',
  )
  // Visual visibility is intentionally separate from history ownership.
  // An explicit tap/swipe close can start the panel transition immediately
  // while drawerOpenRef remains true until Back consumes the drawer sentinel.
  const [drawerVisible, setDrawerVisible] = useState(false)
  // Set from the opening tap until the drawer commits. An app under the opening
  // drawer stops competing for the device at once, not two painted frames later.
  const [drawerOpening, setDrawerOpening] = useState(false)
  // Android's embedded-surface hit-test map can lag the input that opens the
  // drawer. When opening over an app, wait through one painted frame before
  // exposing the scrim so that input/compositor ownership settles first. The
  // app stays rendered throughout; this is only a private timing boundary.

  // ── Derived legacy triple (the projection, design §1) ────────────────────
  // World-aware (two-worlds design): the single world's slot in single mode, the
  // focused pane's active tab in builder. So the legacy triple — and everything
  // downstream (reload snapshot, deep-link resolution, immersive) — reflects what
  // the CURRENT world actually shows, and a single-world reload restores the slot,
  // not the builder focus.
  const contentRoute = paneModel.activeContentRoute(workspace)
  // The single-world takeover overlay counts only where it can PAINT — single mode
  // (or flag-off). In builder it is SUSPENDED (deriveContentVisibility gates it
  // off), so activeView reflects the tree, not the suspended flag — else a builder
  // session would report activeView:'settings' while painting the tree. Two-worlds
  // (finding 2): Settings is context-independent — a single overlay + a builder
  // tab, each shown only in its own world, NEVER destructively converted between
  // them (INV 6/7).
  const overlayShowing = settingsOpen
    && workspace.viewMode === 'single'
  const activeView = overlayShowing ? 'settings' : contentRoute.view
  const activeChatId = contentRoute.chatId
  const activeAppId = contentRoute.appId
  const activeProjectId = contentRoute.projectId ?? null
  const activeFilePath = contentRoute.filePath ?? null
  // The composite `<projectId>:<artifactId>` id of the artifact tab the current
  // world is showing, or null. Shell resolves it back to its project + artifact
  // to mount the right ArtifactWorkspace.
  const activeArtifactRef = contentRoute.artifactRef ?? null
  // The tab id of the chat from another Möbius the current world is showing, or
  // null (tabModel.receivedChatTab).
  const activeRemoteChatRef = contentRoute.remoteChatRef ?? null

  // Guards the one-shot HOME seed against a StrictMode double-mount / any
  // remount (pushNavEntry is not idempotent). See the mount effect below.
  const seededHomeRef = useRef(false)
  const historyInitializedRef = useRef(false)
  // The first commit renders the restored workspace; the mount effect below
  // then applies an explicit boot destination (deep link, reload claim). Shell
  // mounts content surfaces only after that decision, so a restored chat that
  // the launch replaces never starts its own transcript reads.
  const [bootRouteApplied, setBootRouteApplied] = useState(false)

  const navStackRef = useRef([])
  // Monotonic shell-route generation. Delayed cold-boot slug resolution uses
  // this to avoid reopening an app after the user navigated elsewhere.
  const navigationEpochRef = useRef(0)
  const projectedRouteRef = useRef({ activeView, activeChatId, activeAppId, activeProjectId })
  const projectedRoute = projectedRouteRef.current
  if (
    projectedRoute.activeView !== activeView
    || projectedRoute.activeChatId !== activeChatId
    || projectedRoute.activeAppId !== activeAppId
    || projectedRoute.activeProjectId !== activeProjectId
  ) {
    // Catch workspace-only route changes (for example, closing the active tab)
    // that do not pass through navTo/restoreRoute. The explicit increments in
    // those functions remain synchronous guards before React's next render.
    navigationEpochRef.current += 1
    projectedRouteRef.current = { activeView, activeChatId, activeAppId, activeProjectId }
  }
  // The refs mirror the render-time projection so Shell's asynchronous callbacks
  // (system events, shell-reload snapshot, restore probes) read the current
  // focused-pane triple without a stale closure. Assigned during render:
  // idempotent, no side effect.
  const activeChatIdRef = useRef(activeChatId)
  activeChatIdRef.current = activeChatId
  const activeViewRef = useRef(activeView)
  activeViewRef.current = activeView
  const activeAppIdRef = useRef(activeAppId)
  activeAppIdRef.current = activeAppId
  const activeProjectIdRef = useRef(activeProjectId)
  activeProjectIdRef.current = activeProjectId
  const settingsOpenRef = useRef(settingsOpen)
  settingsOpenRef.current = settingsOpen
  // Logical/history ownership — never mirror drawerVisible during render.
  // Every history transition advances this ref synchronously at its owning
  // boundary; coupling it back to the visual state made an early close render
  // turn the subsequent drawer-sentinel Back into ordinary navigation.
  const drawerOpenRef = useRef(false)
  const drawerPreparingRef = useRef(false)
  const drawerPrepareRafRef = useRef(0)
  // The PAINTED Settings takeover for a given workspace snapshot — the render-time
  // `overlayShowing` above, generalized to any `ws` and read from the ref for the
  // async callbacks below. The takeover only PAINTS where the world is single (or
  // the builder-Settings flag is off); in builder it is SUSPENDED and the tree
  // paints (deriveContentVisibility gates it off). Nav bookkeeping that decides
  // "what is actually visible" must consult THIS, never the raw `settingsOpen`
  // flag — else a suspended takeover in builder rejects the visible app's nav
  // pushes/pops and records/restores Settings for Back instead of the surface the
  // user was really looking at (finding M1).
  const overlayShowingForWs = useCallback(
    (ws) => settingsOpenRef.current
      && ws.viewMode === 'single',
    [],
  )
  // The committed set of visible pane ids (excludes phone-deck-hidden panes).
  // `isVisibleApp` reads this; Settings-open covered panes are excluded by the
  // separate settingsOpenRef check, not by this set.
  const visiblePaneIdsRef = useRef(visiblePaneIds)
  visiblePaneIdsRef.current = visiblePaneIds
  // Non-authoritative: the last non-null active chat id, used ONLY to resolve
  // the semantic-home (`homeSeed`) route. It never decides what renders while a
  // pane has an active tab.
  const lastChatIdRef = useRef(initialNav.chatId ?? safeStoredChatId(navigationStorage))
  if (activeChatId) lastChatIdRef.current = activeChatId

  // Android back gesture synthesizes a click on the logo ~300ms later.
  const backFiredRef = useRef(false)
  // True when openDrawer pushed an entry that hasn't been consumed by
  // a navigation or a back-gesture yet.
  const drawerPushedRef = useRef(false)
  // A close may have to traverse untagged iframe-created entries before it
  // reaches the tagged entry beneath the drawer sentinel. Keep that traversal
  // serialized so the modal stays inert until the sentinel is truly consumed.
  const drawerClosePendingRef = useRef(false)
  // When that close began (ms epoch). A wedged WebKit Navigation API can LOSE
  // the close's traversal outright (never fired, dropped mid-flight, or
  // misrouted while the mirror store is unreadable — see onNavigate). The
  // pending flag must not brick the drawer forever: openDrawer reconciles from
  // the classic History store once the traversal is provably stale.
  const drawerClosePendingAtRef = useRef(0)
  // Exact identity of the drawer sentinel whose explicit close issued the
  // outstanding history.back(). A close declared lost after the grace window
  // may still arrive after that sentinel was re-adopted and retagged by a row
  // selection. Keep the correlation until the traversal settles so that late
  // bookkeeping can never be mistaken for a fresh owner Back.
  const drawerCloseTraversalRef = useRef(null)
  // A first open press while close bookkeeping still traverses history is
  // intent, not noise. Keep it until the close settles; a bounded retry reuses
  // stale-close recovery if WebKit loses the traversal completely.
  const drawerOpenAfterCloseRef = useRef(false)
  const drawerOpenAfterCloseTimerRef = useRef(0)
  // Per-(pane, app) pending nav-sentinel counts installed via the
  // moebius:nav-push postMessage protocol. Keyed by ownerKeyOf(paneId, appId).
  const appSentinelCountsRef = useRef(new Map())
  // entryId -> { paneId, appId, status:'live'|'consumed'|'retired' }. The
  // History API cannot enumerate old entries during eviction, so this registry
  // records every physical app entry's owner and lifecycle. Every count
  // increment/decrement/retirement updates both structures exactly once.
  const appEntryOwnersRef = useRef(new Map())
  // A nav-pop initiated by the app still traverses browser history, but that
  // traversal is only acknowledging the app's own close. One GLOBAL FIFO (there
  // is one browser session-history cursor) so handleBack can consume it without
  // echoing moebius:nav-back and closing a second nested level.
  const appLocalPopsRef = useRef([])
  const appLocalPopInFlightRef = useRef(false)
  const appLocalPopInFlightEntryRef = useRef(null)
  const localPopSeqRef = useRef(0)
  const drawerOpenAfterLocalPopRef = useRef(false)
  // Forward reference to resumeLocalAppPops (defined below): retireAppHistory is
  // declared before the pump, so it re-pumps through this ref to avoid a TDZ in
  // its dependency list.
  const resumeLocalAppPopsRef = useRef(null)
  // Last tagged entry reached by the shell. popstate does not expose its source
  // entry, so this is the fallback browser's direction cursor. It deliberately
  // stays put while traversing iframe-created phantom entries; the next tagged
  // destination can then still be compared with the last shell position.
  const currentNavStateRef = useRef(null)
  // Highest shell-relative position on the CURRENT forward branch. Every
  // pushState prunes the browser's former forward branch, so pushShellEntry
  // replaces (rather than maxes) this value. This gives shortcut-triggered
  // Forward a shell-owned boundary even where the Navigation API is absent.
  const furthestNavIndexRef = useRef(navEntryIndex(history.state) ?? 0)
  // Transient shell surfaces (currently the chat image viewer) own real Back
  // sentinels but no route. The callback registry lets handleBack dismiss the
  // exact mounted surface without teaching it about that surface's React state.
  const historyDismissalsRef = useRef(new Map())
  // Explicit closes dismiss synchronously, then ask History to consume their
  // sentinel. The traversal can be delayed past the opening of another surface
  // (or dropped entirely), so correlate each request with the exact entry it
  // was issued for instead of treating the next dismissible traversal as the
  // currently mounted surface's Back gesture.
  const pendingHistoryDismissTraversalsRef = useRef([])
  // One-way entries closed while another entry sat above them, by entry id,
  // with their return state. History cannot remove an entry from beneath
  // another, so the Back that later lands on one steps over it at once
  // (handleBack) instead of leaving a Back that changes nothing.
  const retiredHistoryDismissalsRef = useRef(new Map())
  // Legacy app-local levels are destructive: Back tells the iframe to close
  // them, and Forward cannot recreate them. Remember those physical entries so
  // revisiting one can safely degrade to the app base. Reversible entries use
  // their runtime correlation instead; retired entries stay consumed too.
  const consumedAppEntryIdsRef = useRef(new Set())
  // Forward into a reversible app entry is tentative until the exact runtime
  // explicitly acknowledges or rejects the matching request. This is keyed by
  // app + request id because browser/device timing is not a restoration signal.
  const pendingAppForwardsRef = useRef(new Map())
  // Resources deleted this session, as `chat:<id>` / `app:<id>` keys. The in-
  // memory navStack is scrubbed on delete, but a PHYSICAL history route payload
  // can survive; restoreRoute rejects a tombstoned target so Back/Forward cannot
  // recreate the deleted tab through the branch-(5) route fallback (§5.1.1).
  const tombstonedRouteRef = useRef(new Set())
  const tombstoneRoute = useCallback((kind, id) => {
    if (id != null) tombstonedRouteRef.current.add(`${kind}:${String(id)}`)
  }, [])

  // Visibility gate: an app is visible iff Settings is closed, the app is its
  // pane's active tab, and that pane is in the renderer's committed visible set
  // (design §5, contract §3.1.1). NOT "mounted in the cache" and NOT merely
  // "contained by a pane".
  // The pane that OWNS an app's in-app Back history + mount: its real visible tree
  // pane, or the SYNTHETIC single-world owner when the app is the current slot app
  // painted full-bleed in single mode but absent from the tree (finding 8; INV 4).
  // Returns null when the app is not currently painted anywhere.
  const appOwnerPaneId = useCallback((ws, appId) => {
    if (appId == null || overlayShowingForWs(ws)) return null
    ws = paneModel.paintedWorkspace(ws)
    const key = tabModel.tabKey(tabModel.makeTab('app', appId))
    // WORLD-AWARE (finding F5): mirror deriveContentVisibility's slot derivation so
    // the nav adapter and the renderer can NEVER disagree about what paints. In
    // SINGLE mode the only painted app is the slot — the builder projection (paneOf
    // + visiblePaneIds) names HIDDEN tree panes that do not paint, so consulting it
    // there would classify an unpainted app as visible and let Back FOCUS + nav-back
    // into an invisible iframe. Only the BUILDER world reads the tree/visible set.
    const mode = ws.viewMode
    if (mode === 'single') {
      if ('singleScreen' in ws) {
        const slot = ws.singleScreen
        if (slot && slot.kind === 'app' && String(slot.id) === String(appId)) {
          // Renders + pins even though paneOf() misses it (tree-absent slot), so it
          // installs history under a stable synthetic owner.
          return paneModel.SINGLE_SLOT_PANE
        }
        return null
      }
      // Legacy (absent-slot) blob: the pre-two-worlds collapse painted the focused
      // pane's active tab, so that pane is the visible owner — exactly the renderer's
      // focused-pane fallback for an uninitialized slot.
      const focused = ws.panes[ws.focusedPaneId]
      return (focused && focused.activeTabKey === key) ? ws.focusedPaneId : null
    }
    const pane = paneModel.paneOf(ws, key)
    if (pane && pane.activeTabKey === key && visiblePaneIdsRef.current.has(pane.id)) {
      return pane.id
    }
    return null
  }, [overlayShowingForWs])
  const isVisibleApp = useCallback(
    (ws, appId) => appOwnerPaneId(ws, appId) != null, [appOwnerPaneId],
  )

  // Register a new live app entry: record its owner + increment its count. Both
  // structures, exactly once (contract §3.1.3).
  const addAppEntry = useCallback((entryId, paneId, appId, appNav = null) => {
    if (!entryId) return
    appEntryOwnersRef.current.set(entryId, {
      paneId: String(paneId), appId: String(appId), status: 'live', appNav,
    })
    const key = ownerKeyOf(paneId, appId)
    const m = appSentinelCountsRef.current
    m.set(key, (m.get(key) || 0) + 1)
  }, [])

  // Consume one physical app entry: decrement its owner count and flip its
  // registry status. Legacy/retired slots enter the consumed set; reversible
  // slots become dormant so Forward can revive their runtime correlation.
  // `ownerKey` is passed when the caller already resolved it (the entry may
  // have moved panes, so its ORIGINAL owner key governs accounting even when
  // focus is elsewhere).
  const consumeAppEntry = useCallback((entryId, ownerKey, appNav = null) => {
    if (!entryId) return
    const rec = appEntryOwnersRef.current.get(entryId)
    const reversible = appNav?.reversible === true || rec?.appNav?.reversible === true
    // Consumption is idempotent. A Forward→Back traversal or a synthetic/user
    // race can revisit an already-consumed physical entry; it must not decrement
    // a different still-live level owned by the same pane/app.
    if (!rec || rec.status !== 'live') {
      if (reversible && rec?.status === 'dormant') {
        consumedAppEntryIdsRef.current.delete(entryId)
      } else {
        consumedAppEntryIdsRef.current.add(entryId)
      }
      return
    }
    const key = ownerKey || (rec ? ownerKeyOf(rec.paneId, rec.appId) : null)
    if (key) {
      const m = appSentinelCountsRef.current
      const n = m.get(key) || 0
      if (n === 1) m.delete(key)
      else if (n > 1) m.set(key, n - 1)
    }
    rec.status = reversible ? 'dormant' : 'consumed'
    if (reversible) consumedAppEntryIdsRef.current.delete(entryId)
    else consumedAppEntryIdsRef.current.add(entryId)
  }, [])

  // Retire every live physical entry for an app before its iframe unmounts
  // (contract §4). Marks them consumed (so handleBack discards them atomically),
  // drops all of the app's owner-count keys, and clears ALL of its local pops —
  // queued AND in-flight (H1/M1: a lingering in-flight SEEK request would jam the
  // FIFO head forever, since isVisibleApp is false every pump). An in-flight
  // traversal's identity is kept ONLY on appLocalPopInFlightEntryRef so its
  // inevitable popstate is absorbed as a completing traversal, and its target is
  // remembered-consumed; the frame is never messaged. Then re-pump so the next
  // app's request runs. `reason` is stored on the record for diagnostics.
  // Idempotent: re-running for already-retired records is a no-op, so AppCanvas's
  // unmount cleanup can call it as a backstop.
  const retireAppHistory = useCallback((appId, reason = 'evict') => {
    const target = String(appId)
    for (const entryId of retireAppEntries(appEntryOwnersRef.current, target, reason)) {
      consumedAppEntryIdsRef.current.add(entryId)
    }
    for (const [key, pending] of pendingAppForwardsRef.current) {
      if (pending.appId !== target) continue
      clearTimeout(pending.timer)
      pendingAppForwardsRef.current.delete(key)
    }
    const m = appSentinelCountsRef.current
    for (const key of [...m.keys()]) {
      try {
        const parsed = JSON.parse(key)
        if (Array.isArray(parsed) && String(parsed[1]) === target) m.delete(key)
      } catch { /* ignore a malformed key */ }
    }
    const inFlight = appLocalPopInFlightRef.current ? appLocalPopInFlightEntryRef.current : null
    // Drop every request for this app from the queue, including the in-flight one
    // (its identity survives on appLocalPopInFlightEntryRef to absorb its popstate).
    appLocalPopsRef.current = appLocalPopsRef.current.filter((req) => req.appId !== target)
    if (inFlight && inFlight.appId === target) {
      consumedAppEntryIdsRef.current.add(inFlight.targetEntryId)
    }
    setTimeout(() => resumeLocalAppPopsRef.current?.(), 0)
  }, [])

  const snapshotRoute = useCallback(() => {
    // CURRENT-WORLD route, not the builder focus: in single mode the visible
    // surface is the slot, and snapshotting the hidden builder focus corrupted
    // every single-mode Back target and same-route short-circuit (with builder
    // focus A + slot B, opening C recorded A — Back then rewrote the slot to A,
    // and re-opening A from the drawer was rejected as "same route").
    // activeContentRoute is the one world-aware projection (two-worlds design).
    const ws = workspaceStateRef.current.ws
    const content = paneModel.activeContentRoute(ws)
    // Record Settings ONLY when the takeover actually PAINTS in this world (the
    // painted overlay, not the raw flag): in builder the takeover is suspended and
    // the tree is what shows, so snapshotting 'settings' there would make Back
    // record/restore Settings instead of the builder surface the user saw (M1). It
    // still retains the focused content ids + pane hint (contract §2.2.1).
    const view = overlayShowingForWs(ws) ? 'settings' : content.view
    return navRoute(
      view,
      content.chatId,
      content.appId,
      content.paneId,
      content.filePath ? { filePath: content.filePath } : content.projectId ? {
        projectId: content.projectId,
        ...(content.artifactRef ? { artifactRef: content.artifactRef } : {}),
      } : content.remoteChatRef ? { remoteChatRef: content.remoteChatRef } : null,
    )
  }, [workspaceStateRef, overlayShowingForWs])

  const pushShellEntry = useCallback((kind, route, appNav = null) => {
    const state = pushNavEntry(kind, route, {
      currentState: currentNavStateRef.current,
      appNav,
    })
    currentNavStateRef.current = state
    furthestNavIndexRef.current = navEntryIndex(state) ?? furthestNavIndexRef.current
    return state
  }, [])

  const openHistoryDismiss = useCallback((onDismiss, onRestore) => {
    if (typeof onDismiss !== 'function') return null
    // The classic store can land on an untagged iframe phantom beneath this
    // sentinel. Capture the shell cursor BEFORE pushing so either history path
    // can restore that authoritative model even when no browser store can name
    // the committed shell entry.
    const returnState = currentNavStateRef.current
    let state
    try {
      state = pushShellEntry('dismissible', snapshotRoute())
    } catch {
      return null
    }
    const entryId = navEntryId(state)
    if (!entryId) return null
    historyDismissalsRef.current.set(entryId, { onDismiss, onRestore, returnState, active: true })
    return entryId
  }, [pushShellEntry, snapshotRoute])

  // Traverse off the current dismissible entry as bookkeeping, correlated with
  // that entry (settleDismissibleTraversal) rather than read as a Back gesture.
  const consumeHistoryDismissEntry = useCallback((entryId, returnState) => {
    const pending = { entryId, returnState }
    pendingHistoryDismissTraversalsRef.current.push(pending)
    try {
      history.back()
    } catch (error) {
      // Do not swallow an unobserved History failure. Remove only the request
      // that was never issued, then preserve the browser's error; a dismissal
      // has already completed synchronously before this.
      const index = pendingHistoryDismissTraversalsRef.current.indexOf(pending)
      if (index >= 0) pendingHistoryDismissTraversalsRef.current.splice(index, 1)
      throw error
    }
  }, [])

  // An explicit close DISMISSES SYNCHRONOUSLY and only then consumes its
  // sentinel; the traversal is bookkeeping, never the thing that closes the
  // surface. Waiting on that traversal made the close button unreliable on a
  // wedged WebKit Navigation store (iOS 18.4+, see navHistory.mirrorCurrentEntry):
  // the mirror write fails, the traversal comes back untagged, the phantom guard
  // discards it, and the image viewer stayed open with a permanently dead X —
  // a pending-close flag then swallowed every later tap (field report
  // 2026-08-01, standalone iOS PWA). Back/swipe dismissal still routes through
  // handleBack, which finds this registration only while the surface is live.
  const closeHistoryDismiss = useCallback((entryId) => {
    const dismissal = historyDismissalsRef.current.get(entryId)
    if (!dismissal) return false
    if (!dismissal.onRestore) historyDismissalsRef.current.delete(entryId)
    const current = currentNavStateRef.current
    // Close the surface before touching session history. A throwing or lost
    // traversal must never strand the UI open again.
    dismissal.active = false
    dismissal.onDismiss()
    if (current?.kind === 'dismissible' && navEntryId(current) === entryId) {
      consumeHistoryDismissEntry(entryId, dismissal.returnState)
    } else if (!dismissal.onRestore) {
      retiredHistoryDismissalsRef.current.set(entryId, dismissal.returnState)
    }
    return true
  }, [consumeHistoryDismissEntry])

  const unregisterHistoryDismiss = useCallback((entryId) => {
    historyDismissalsRef.current.delete(entryId)
  }, [])

  function clearDrawerOpenAfterClose() {
    drawerOpenAfterCloseRef.current = false
    if (drawerOpenAfterCloseTimerRef.current) {
      clearTimeout(drawerOpenAfterCloseTimerRef.current)
      drawerOpenAfterCloseTimerRef.current = 0
    }
  }

  useEffect(() => () => {
    if (drawerOpenAfterCloseTimerRef.current) {
      clearTimeout(drawerOpenAfterCloseTimerRef.current)
    }
    if (drawerPrepareRafRef.current) {
      cancelAnimationFrame(drawerPrepareRafRef.current)
    }
  }, [])

  function openDrawer() {
    // Stand down while a workspace drag is live — symmetric to the Drawer's
    // swipe-CLOSE handlers (both touch and pointer). A tab dragged toward the
    // left root edge otherwise surfaces the drawer over the drop target instead
    // of splitting a left pane (owner report, live testing).
    if (drawerOpenBlockedByDrag(dragActiveRef?.current)) return
    // Preserve a reopen that races the drawer sentinel's asynchronous close.
    // commitDrawerOpen records that intent against the in-flight traversal;
    // delaying it first would let the traversal cancel the preparation.
    if (drawerClosePendingRef.current) {
      commitDrawerOpen()
      return
    }
    // A redundant activation must not create a preparation that closeDrawer
    // mistakes for the whole open drawer. A close already in flight is the
    // exception: commitDrawerOpen owns remembering that reopen intent.
    if (drawerOpenRef.current) return
    // A traversal cancels the canvas rAF prep, so record the deferred open
    // durably first; commitDrawerOpen keeps its own check for opens that start
    // after prep.
    if (appLocalPopInFlightRef.current) {
      drawerOpenAfterLocalPopRef.current = true
      return
    }
    if (activeViewRef.current === 'canvas') {
      if (drawerPreparingRef.current) return
      drawerPreparingRef.current = true
      setDrawerOpening(true)
      drawerPrepareRafRef.current = requestAnimationFrame(() => {
        drawerPrepareRafRef.current = requestAnimationFrame(() => {
          drawerPrepareRafRef.current = 0
          drawerPreparingRef.current = false
          setDrawerOpening(false)
          commitDrawerOpen()
        })
      })
      return
    }
    commitDrawerOpen()
  }

  function cancelDrawerPreparation() {
    if (!drawerPreparingRef.current) return false
    if (drawerPrepareRafRef.current) {
      cancelAnimationFrame(drawerPrepareRafRef.current)
      drawerPrepareRafRef.current = 0
    }
    drawerPreparingRef.current = false
    setDrawerOpening(false)
    return true
  }

  function commitDrawerOpen() {
    if (drawerOpenBlockedByDrag(dragActiveRef?.current)) return
    // A close owns an asynchronous history traversal. Do not "re-adopt" the
    // sentinel while that traversal is unresolved: the cursor may already have
    // left it even though popstate has not run, and treating the boolean flag as
    // proof that it is still current makes the next close over-pop a real route.
    //
    // …unless the traversal is provably LOST. A wedged WebKit Navigation API
    // can drop the close's traversal outright, and a permanently-pending close
    // used to refuse every later open until a full relaunch. Real commits land
    // in tens of milliseconds; once the close is far staler than that, the
    // user's open must win. Reconcile from the authoritative classic store:
    // the sentinel still being the CURRENT entry means the back() never
    // committed — re-adopt it (logically open again, one sentinel, no second
    // push). Otherwise the traversal landed but its consumption never reached
    // handleBack — clear the stranded flags and open fresh.
    if (drawerClosePendingRef.current) {
      const elapsed = Date.now() - drawerClosePendingAtRef.current
      if (elapsed < DRAWER_CLOSE_TRAVERSAL_GRACE_MS) {
        drawerOpenAfterCloseRef.current = true
        if (!drawerOpenAfterCloseTimerRef.current) {
          drawerOpenAfterCloseTimerRef.current = setTimeout(() => {
            drawerOpenAfterCloseTimerRef.current = 0
            if (drawerOpenAfterCloseRef.current) openDrawer()
          }, DRAWER_CLOSE_TRAVERSAL_GRACE_MS - elapsed)
        }
        return
      }
      clearDrawerOpenAfterClose()
      drawerClosePendingRef.current = false
      if (drawerPushedRef.current
          && isMobiusNavState(history.state) && history.state.kind === 'drawer') {
        const closeTraversal = drawerCloseTraversalRef.current
        if (closeTraversal
            && closeTraversal.entryId === navEntryId(history.state)) {
          closeTraversal.recovered = true
        }
        drawerOpenRef.current = true
        beforeDrawerOpenRef?.current?.()
        setDrawerVisible(true)
        return
      }
      drawerCloseTraversalRef.current = null
      drawerOpenRef.current = false
      drawerPushedRef.current = false
    }
    // Synchronous guard for a rapid double activation before React has rendered
    // `drawerOpen=true`. One drawer owns exactly one physical sentinel.
    if (drawerOpenRef.current) return
    // Do not let a just-issued app history traversal consume a drawer entry
    // pushed after it began. Preserve the user's intent and open once the
    // serialized local-pop pump is idle.
    if (appLocalPopInFlightRef.current) {
      drawerOpenAfterLocalPopRef.current = true
      return
    }
    clearDrawerOpenAfterClose()
    const returnState = currentNavStateRef.current
    const drawerState = pushShellEntry('drawer', snapshotRoute())
    drawerCloseTraversalRef.current = {
      entryId: navEntryId(drawerState),
      returnEntryId: navEntryId(returnState),
      recovered: false,
      selectedRoute: null,
      selectionChanged: false,
    }
    drawerPushedRef.current = true
    // Advance the ref synchronously so a same-batch open→close sees "open" and
    // does not leave the just-pushed sentinel dangling (§5.3.2).
    drawerOpenRef.current = true
    beforeDrawerOpenRef?.current?.()
    setDrawerVisible(true)
  }

  // Returns true when this call owns the close (the drawer WILL read closed),
  // false when it is refused. The refusal is what lets a swipe-close snap back
  // instead of parking the panel off-screen under a still-open `open` prop.
  function closeDrawer({ preserveModalUntilTraversal = false } = {}) {
    if (cancelDrawerPreparation()) return true
    // A modal close owns one serialized traversal. Escape, overlay, toggle, and
    // breakpoint cleanup can arrive in the same frame; a second back() would
    // skip past the drawer's sentinel before the first traversal settles.
    if (!drawerOpenRef.current || drawerClosePendingRef.current) return false
    if (drawerPushedRef.current) {
      beforeRestoreRouteRef?.current?.(snapshotRoute())
      const closeTraversal = drawerCloseTraversalRef.current
      if (closeTraversal?.recovered
          && closeTraversal.entryId === navEntryId(history.state)) {
        // history.back() was already issued before stale-close recovery. Do
        // not issue a second traversal: retire the visible drawer immediately
        // and correlate whichever Back arrives with this same-route close.
        const route = snapshotRoute()
        closeTraversal.selectedRoute = route
        closeTraversal.selectionChanged = false
        currentNavStateRef.current = updateCurrentNavEntry(route, { kind: 'nav' })
          || currentNavStateRef.current
        drawerPushedRef.current = false
        drawerOpenRef.current = false
        setDrawerVisible(false)
        return true
      }
      clearDrawerOpenAfterClose()
      drawerClosePendingRef.current = true
      drawerClosePendingAtRef.current = Date.now()
      // A tap/swipe close should acknowledge immediately. Keep the logical ref
      // true until Back consumes the drawer sentinel (so handleBack still owns
      // navigation correctness), but begin the visual close before that async
      // traversal and its anti-stutter rAF settle. A breakpoint transition is
      // different: desktop content must remain behind the complete mobile
      // modal boundary until the sentinel is actually consumed.
      if (!preserveModalUntilTraversal) setDrawerVisible(false)
      // Funnel through history.back() so handleBack handles the state
      // transition. This makes back-gesture and overlay-tap follow
      // exactly the same code path through handleBack, with the
      // drawer-first guard there preventing navStack over-pop.
      history.back()
    } else {
      // Defensive: drawer open without a sentinel (shouldn't happen
      // in normal flow). Just close it directly.
      clearDrawerOpenAfterClose()
      drawerOpenRef.current = false
      drawerClosePendingRef.current = false
      drawerCloseTraversalRef.current = null
      setDrawerVisible(false)
    }
    return true
  }

  /**
   * Mini-app nav-bridge: install a back-sentinel on behalf of a VISIBLE
   * mini-app. Pushing a real top-level history entry makes Android's swipe-back
   * gesture snapshot the current view as the preview — which iframe-internal
   * history can't do. On back-gesture, handleBack consumes one of these
   * sentinels by forwarding moebius:nav-back to the iframe.
   *
   * Returns true on success, false on rejection (not visible, or cap hit),
   * or "deferred" when background restoration would grow history.
   * `appNavPush(appId)` keeps the AppCanvas callback signature; the owner pane is
   * DERIVED from the workspace, so a stale `paneId` prop during a no-reparent
   * cross-pane move can't mis-route the install (contract §3.2.1).
   *
   * Kept referentially stable (all state read via refs) because AppCanvas's
   * message-listener effect depends on it — a churning identity would tear it
   * down and re-register on every Shell render, dropping frame-mounted messages.
   */
  const appNavPush = useCallback((appId, navMeta = {}) => {
    if (appId == null) return false
    const ws = workspaceStateRef.current.ws
    const ownerPaneId = appOwnerPaneId(ws, appId)
    if (ownerPaneId == null) return false
    const ownerKey = ownerKeyOf(ownerPaneId, appId)
    const current = currentNavStateRef.current
    const entryId = navEntryId(current)
    const record = appEntryOwnersRef.current.get(entryId)
    // Check the host's own cursor identity; child-frame history is not visible
    // in top-level history.state or navigation.entries().
    const reuse = isCurrentRetiredAppEntry(record, entryId, navEntryId(history.state))
      && current.kind === 'app'
      && String(current.appNav?.appId) === String(appId)
      && String(current.route?.paneId) === String(ownerPaneId)
      && (!record || ownerKeyOf(record.paneId, record.appId) === ownerKey)
    // Restoration never moves focus. Reusing a retired slot needs no new Back
    // target; only history growth waits for the owner to focus the pane.
    if (!reuse && navMeta.userActivated === false
        && ownerPaneId !== paneModel.SINGLE_SLOT_PANE
        && ownerPaneId !== ws.focusedPaneId) return 'deferred'
    if ((appSentinelCountsRef.current.get(ownerKey) || 0) >= MAX_APP_SENTINELS) return false
    if (navMeta.userActivated !== false && ownerPaneId !== paneModel.SINGLE_SLOT_PANE) {
      dispatchWorkspace({ type: 'FOCUS', paneId: ownerPaneId })
    }
    const appNav = {
      appId: String(appId),
      requestId: typeof navMeta.requestId === 'string' ? navMeta.requestId : null,
      label: typeof navMeta.label === 'string' ? navMeta.label : null,
      reversible: navMeta.reversible === true,
    }
    let state
    try {
      const route = navRoute('canvas', null, Number(appId), ownerPaneId)
      if (reuse) {
        state = updateCurrentNavEntry(route, { kind: 'app', appNav })
        currentNavStateRef.current = state
        consumedAppEntryIdsRef.current.delete(entryId)
      } else {
        state = pushShellEntry('app', route, appNav)
      }
    } catch { return false }
    addAppEntry(navEntryId(state), ownerPaneId, appId, appNav)
    return true
  }, [addAppEntry, appOwnerPaneId, dispatchWorkspace, pushShellEntry, workspaceStateRef])

  const appNavForwardResult = useCallback((appId, requestId, restored) => {
    if (typeof requestId !== 'string') return
    const ownerId = String(appId)
    const key = `${ownerId}:${requestId}`
    const pending = pendingAppForwardsRef.current.get(key)
    if (!pending || pending.appId !== ownerId) return
    pendingAppForwardsRef.current.delete(key)
    clearTimeout(pending.timer)

    const current = currentNavStateRef.current
    if (!restored) {
      if (navEntryId(current) === pending.entryId && current?.kind === 'app') {
        currentNavStateRef.current = updateCurrentNavEntry(
          current.route,
          { kind: 'nav', appNav: null },
        )
      }
      return
    }

    const stillCurrent = navEntryId(current) === pending.entryId && current?.kind === 'app'
    const stillUnderCurrent = Number.isInteger(current?.index)
      && Number.isInteger(pending.index)
      && current.index > pending.index
    if (!stillCurrent && !stillUnderCurrent) {
      // The owner backed out before the restoration reply arrived. Balance the
      // late runtime activation rather than keeping hidden detail state without
      // a live shell sentinel.
      const iframe = document.querySelector(`iframe[data-app-id="${ownerId}"]`)
      iframe?.contentWindow?.postMessage({
        type: 'moebius:nav-back',
        requestId,
      }, '*')
      return
    }

    const rec = appEntryOwnersRef.current.get(pending.entryId)
    if (!rec || rec.status === 'retired') {
      const iframe = document.querySelector(`iframe[data-app-id="${ownerId}"]`)
      iframe?.contentWindow?.postMessage({
        type: 'moebius:nav-back',
        requestId,
      }, '*')
      if (stillCurrent) {
        currentNavStateRef.current = updateCurrentNavEntry(
          current.route,
          { kind: 'nav', appNav: null },
        )
      }
      return
    }
    if (rec.status !== 'live') {
      rec.status = 'live'
      const ownerKey = ownerKeyOf(rec.paneId, rec.appId)
      const counts = appSentinelCountsRef.current
      counts.set(ownerKey, (counts.get(ownerKey) || 0) + 1)
    }
    consumedAppEntryIdsRef.current.delete(pending.entryId)
  }, [])

  const pumpLocalAppPop = useCallback(() => {
    if (appLocalPopInFlightRef.current) return
    if (drawerOpenRef.current) return
    // Drop any FIFO heads whose physical entry was already consumed (an ordinary
    // Back can satisfy a hidden app's queued pop directly). A consumed entry can
    // never be topmost again, so leaving it at the head would wedge the pump.
    while (appLocalPopsRef.current.length
      && consumedAppEntryIdsRef.current.has(appLocalPopsRef.current[0].targetEntryId)) {
      appLocalPopsRef.current = appLocalPopsRef.current.slice(1)
    }
    const next = appLocalPopsRef.current[0]   // ONLY the global FIFO head
    if (!next) return
    const ws = workspaceStateRef.current.ws
    if (!isVisibleApp(ws, next.appId)) return
    const state = history.state
    if (isMobiusNavState(state)) {
      // A tagged entry for another kind, or another owner's app entry, is a hard
      // stop — queue until this request's own tagged entry is topmost.
      if (state.kind !== 'app') return
      if (!isTopmostAppEntry({
        state,
        head: next,
        inFlight: appLocalPopInFlightRef.current,
        drawerOpen: drawerOpenRef.current,
        registry: appEntryOwnersRef.current,
        consumed: consumedAppEntryIdsRef.current,
      })) return
      next.phase = 'consume'
    } else {
      // Untagged phantom on top: seek toward the nearest tagged source.
      next.phase = 'seek'
    }
    appLocalPopInFlightRef.current = true
    appLocalPopInFlightEntryRef.current = next
    history.back()
  }, [isVisibleApp, workspaceStateRef])

  const resumeLocalAppPops = useCallback(() => {
    if (appLocalPopsRef.current.length > 0) {
      pumpLocalAppPop()
      // A queued pop may be waiting for its owning app to become visible. That
      // must not starve an unrelated drawer-open intent once no traversal is
      // actually in flight.
      if (appLocalPopInFlightRef.current) return
    }
    if (drawerOpenAfterLocalPopRef.current) {
      drawerOpenAfterLocalPopRef.current = false
      openDrawer()
    }
  }, [pumpLocalAppPop])
  resumeLocalAppPopsRef.current = resumeLocalAppPops

  /** Consume one app-sentinel (e.g. user tapped the in-app back button inside
   *  the mini-app). Enqueues one FIFO request for the newest live physical entry
   *  of that app that no queued/in-flight request has already claimed, then calls
   *  the pump. No-op if the app has no such entry — which also collapses a
   *  double-tap before the first popstate to a single close (H1). */
  const appNavPop = useCallback((appId) => {
    if (appId == null) return
    const claimed = new Set(appLocalPopsRef.current.map((r) => r.targetEntryId))
    const target = selectNavPopTarget(
      [...appEntryOwnersRef.current.entries()], String(appId), claimed,
    )
    if (!target) return
    appLocalPopsRef.current.push({
      requestId: (localPopSeqRef.current += 1),
      targetEntryId: target.entryId,
      appId: String(target.appId),
      ownerKey: ownerKeyOf(target.paneId, target.appId),
      paneId: String(target.paneId),
      phase: 'queued',
    })
    pumpLocalAppPop()
  }, [pumpLocalAppPop])

  /** AppCanvas calls this on iframe unmount / live-frame swap. It retires the
   *  frame's physical history so orphan entries never route Back into a dead
   *  browsing context (contract §4.1.1). */
  const appNavReset = useCallback((appId) => {
    if (appId == null) return
    retireAppHistory(appId, 'reset')
  }, [retireAppHistory])

  // The ONE mode-conditional destination for Settings — and the template for any
  // future takeover-class surface (design: branch in the nav adapter, not the
  // reducer or the render). Every Settings entry point — navTo('settings'),
  // Back/Forward restore, and the reload-return boot — routes through here so the
  // tab-vs-overlay choice lives in exactly one place.
  //
  // ABSOLUTE INVARIANT (owner's words): "we only get single screens when we are in
  // single screen mode, otherwise everything we click goes into a tab." In builder
  // mode NOTHING renders full-screen — Settings, and every takeover-class surface,
  // opens as a TAB in the focused pane (existing dedup ⇒ single-instance). The
  // full-screen takeover exists ONLY in single-screen mode.
  //
  // SCOPE: DESTINATIONS, NOT DIALOGS (adjudicated, review §2). The invariant governs
  // navigable DESTINATIONS — screens you go TO (Settings, future takeover views,
  // immersive-solo). It does NOT govern transient, dismissible DIALOGS layered over
  // the workspace — the walkthrough overlay, the update-review modal (the design doc
  // keeps it fixed), chat dialogs — which are gates/modals, not screens, and each
  // carries its own dismiss. Reclassifying one of those as a destination is an
  // explicit owner call, not this invariant's job.
  //   - builder enabled + viewMode 'panes' → close the takeover overlay and open
  //     the canonical Settings tab in the target pane (dedup focuses an existing one);
  //   - single mode / flag off → today's full-screen takeover overlay.
  // Refs advance synchronously alongside the setState so a second nav in the same
  // React batch snapshots the correct overlay flag (mirrors navTo's own pattern).
  const applySettingsDestination = useCallback((paneId) => {
    const ws = workspaceStateRef.current.ws
    if (ws.viewMode === 'panes') {
      const targetPaneId = (typeof paneId === 'string' && ws.panes[paneId])
        ? paneId
        : ws.focusedPaneId
      setSettingsOpen(false)
      settingsOpenRef.current = false
      dispatchWorkspace({
        type: 'OPEN_TAB', paneId: targetPaneId, tab: tabModel.settingsTab(), activate: true,
      })
      dispatchWorkspace({ type: 'OPEN_PROJECT', projectId: null })
    } else {
      setSettingsOpen(true)
      settingsOpenRef.current = true
    }
  }, [dispatchWorkspace, workspaceStateRef])

  // ── The ONE navigation decision point (two-worlds design) ──────────────────
  // applySettingsDestination generalized to ALL destinations. Every path that
  // APPLIES a chat/app/Apps/settings destination — navTo, restoreRoute, boot/deep-link,
  // no-history opens, app-history restoration — funnels here, so the single-vs-
  // builder branch lives in EXACTLY ONE place and no caller can accidentally
  // OPEN_TAB into the pane tree while in single mode (design risk 4: nav bypasses).
  // It only APPLIES the destination; history construction stays in navTo/restoreRoute.
  //   Settings → applySettingsDestination (single/off = takeover overlay, builder = tab).
  //   Chat/app:
  //     single  → SET_SINGLE_SCREEN (the pane tree is NEVER touched; slot only).
  //     builder → OPEN_TAB in the hinted/focused pane (today's behavior).
  // `item` null/absent in single mode sets the empty/home screen. Returns nothing.
  const applyModeDestination = useCallback((route, { preserveSettings = false } = {}) => {
    if (!route || route.view === 'settings') {
      applySettingsDestination(route?.paneId)
      return
    }
    const ws = workspaceStateRef.current.ws
    // Kill-switch clamp BEFORE the world branch (finding 9; INV 16): with splits
    // disabled the presentation is single, so a chat/app nav must set the SLOT,
    // never OPEN_TAB into the hidden pane tree.
    const mode = ws.viewMode
    // A USER-initiated chat/app open leaves any Settings takeover (they chose to go
    // elsewhere). A BACKGROUND repair/seed passes preserveSettings (R1): it writes
    // the destination BENEATH an open takeover without dismissing it, so a boot-seed
    // or async 404-repair never yanks the owner out of the Settings view they are
    // reading — the repaired surface is simply there when they close Settings.
    if (!preserveSettings) {
      setSettingsOpen(false)
      settingsOpenRef.current = false
    }
    // The nav dispatch is SYNCHRONOUS: it commits the workspace route in the same
    // tick as the tap, so the bootstrap/materialization effects never race a
    // deferred commit (deferring the whole dispatch double-created starter chats).
    // Switch cost — a heavy transcript mount + its layout reads — is kept off the
    // tap INSIDE ChatView, which defers the transcript apply/reflow at the layer
    // that owns it, rather than out here by deferring all of navigation.
    if (route.view === 'file' && !ownerWorkspace) return
    // An open project covers both worlds, so going anywhere else leaves it once
    // that destination is in place. A background write lands beneath it, as it
    // does beneath Settings.
    if (route.view === 'project' && !parseAppSourceProjectId(route.projectId)) {
      dispatchWorkspace({ type: 'OPEN_PROJECT', projectId: route.projectId })
      return
    }
    const tab = tabModel.tabFromContentRoute(route)
    if (mode === 'single') {
      dispatchWorkspace({ type: 'SET_SINGLE_SCREEN', item: tab })
    } else {
      const targetPaneId = ws.panes[route.paneId] ? route.paneId : ws.focusedPaneId
      dispatchWorkspace({ type: 'OPEN_TAB', paneId: targetPaneId, tab, activate: true })
    }
    if (!preserveSettings) dispatchWorkspace({ type: 'OPEN_PROJECT', projectId: null })
  }, [applySettingsDestination, dispatchWorkspace, workspaceStateRef])

  // Settings is context-independent across a world toggle (two-worlds design):
  // the SINGLE world owns the takeover overlay (`settingsOpen`, painted only in
  // single mode), the BUILDER world owns its own Settings TAB in the pane tree.
  // Toggling worlds changes which is VISIBLE — it does NOT destructively convert one
  // into the other or CLOSE a builder Settings tab (the old conversion permanently
  // destroyed an unfocused Settings-only pane on exit). A stray Settings tab in
  // single mode is simply hidden (single paints the slot). There is nothing to
  // convert, so the former no-op mode-conversion hook (v1) is gone — the toggle no
  // longer calls it, and no reducer branch removes a Settings tab on entry.

  // Dismiss the single-world Settings TAKEOVER overlay (R2). A FOREGROUND agent open
  // that writes the single slot goes through the pure placement resolver (batchable),
  // not applyModeDestination, so it cannot clear the takeover itself — Shell calls
  // this alongside it so the foregrounded item is actually visible, exactly as a
  // user-initiated open would leave Settings. A no-op when no takeover is open.
  const dismissSettings = useCallback(() => {
    if (!settingsOpenRef.current) return
    setSettingsOpen(false)
    settingsOpenRef.current = false
  }, [])

  function targetPaneFor(paneId) {
    const ws = workspaceStateRef.current.ws
    return (typeof paneId === 'string' && ws.panes[paneId]) ? paneId : ws.focusedPaneId
  }

  // The history half of one navigation. Ensure exactly one history entry sits
  // above the current one to serve as its back-target: retag a consumed drawer
  // sentinel, else push a fresh nav entry. Exactly one pushState/retag per
  // navigation (§5.3.12). Callers reject a same-route no-op first and apply the
  // destination afterwards.
  function recordNavigation(previousRoute, nextRoute) {
    navigationEpochRef.current += 1
    noteChatOpening('routeChanged', nextRoute)
    if (drawerPushedRef.current) {
      const closeTraversal = drawerCloseTraversalRef.current
      const recoveredClose = closeTraversal?.recovered
        && closeTraversal.entryId === navEntryId(history.state)
      drawerPushedRef.current = false
      currentNavStateRef.current = updateCurrentNavEntry(nextRoute, { kind: 'nav' })
      if (recoveredClose) {
        closeTraversal.selectedRoute = nextRoute
        closeTraversal.selectionChanged = true
      } else {
        drawerCloseTraversalRef.current = null
      }
    } else {
      try {
        pushShellEntry('nav', nextRoute)
      } catch { /* history unavailable — leave the entry as-is */ }
    }
    navStackRef.current.push(previousRoute)
    // This navigation resolved the drawer's history state, so clear ALL of the
    // drawer's flags together. Leaving the pending-close flag set would make a later
    // open try to re-adopt a sentinel this navigation has already retagged.
    drawerClosePendingRef.current = false
    drawerOpenRef.current = false
    setDrawerVisible(false)
  }

  // A chat destination applied outside navTo still owes Back the same target.
  // The draft-first New Chat mounts its presentation before the chat exists
  // server-side, so it applies its own destination. Call this first, while
  // snapshotRoute() is still the route being left. Returns false when there is
  // nothing to record.
  function recordChatNavigation(chatId, { paneId } = {}) {
    if (chatId == null || !isShellLinkId(String(chatId))) return false
    const previousRoute = snapshotRoute()
    const nextRoute = navRoute('chat', String(chatId), null, targetPaneFor(paneId))
    if (sameRoute(previousRoute, nextRoute)) return false
    cancelDrawerPreparation()
    recordNavigation(previousRoute, nextRoute)
    return true
  }
  function navTo(view, opts = {}) {
    if (view === 'chat') {
      const chatId = 'chatId' in opts ? opts.chatId : activeChatIdRef.current
      const projectId = chatId == null ? null : showInProjectRef?.current?.(String(chatId))
      if (projectId != null) {
        navTo('project', { projectId })
        return
      }
      const inviteId = chatId == null ? null : showInReceivedRef?.current?.(String(chatId))
      if (inviteId != null) {
        navTo('remote-chat', { inviteId })
        return
      }
    }
    // A route change supersedes a drawer open that has not reached its painted
    // commit yet. Otherwise its queued callback can install a drawer sentinel
    // over the newly selected or restored route.
    cancelDrawerPreparation()
    // App-sentinels from other apps stay in browser history — each is still a
    // valid back-target for its owner, routed by its tag when consumed. An
    // earlier revision cleared sentinels here via history.go(-stale) + a
    // suppress-popstate counter; that desynchronized iframe depth and swallowed
    // a real user Back in the synthetic-pop window (regression history at §5.3.1).
    const targetPaneId = targetPaneFor(opts.paneId)
    const previousRoute = snapshotRoute()

    let nextRoute
    let openTab = null

    if (view === 'settings') {
      // The destination is a Settings route; its paneId is the focused pane hint
      // behind the overlay.
      nextRoute = navRoute('settings', previousRoute.chatId, previousRoute.appId, targetPaneId)
    } else if (view === 'apps') {
      nextRoute = navRoute('apps', null, null, targetPaneId)
      openTab = tabModel.appsTab()
    } else if (view === 'projects') {
      nextRoute = navRoute('projects', null, null, targetPaneId)
      openTab = tabModel.projectsTab()
    } else if (view === 'project') {
      const projectId = 'projectId' in opts ? opts.projectId : activeProjectIdRef.current
      if (projectId == null || String(projectId).trim() === '') return
      nextRoute = navRoute('project', null, null, targetPaneId, { projectId: String(projectId) })
      openTab = tabModel.projectTab(projectId)
    } else if (view === 'file') {
      openTab = ownerWorkspace && tabModel.fileTab(opts.filePath)
      if (!openTab) return
      const ws = workspaceStateRef.current.ws
      // Beside what the owner is reading; nothing opens beside a project.
      if (opts.contentRect && !ws.project) {
        const next = openLinkedFile(ws, openTab, opts.contentRect)
        nextRoute = paneModel.activeContentRoute(next)
        if (!sameRoute(previousRoute, nextRoute)) recordNavigation(previousRoute, nextRoute)
        dismissSettings()
        if (next !== ws) dispatchWorkspace({
          type: 'APPLY_PLACEMENT',
          resolve: current => openLinkedFile(current, openTab, opts.contentRect),
        })
        return
      }
      nextRoute = navRoute('file', null, null, targetPaneId, { filePath: openTab.id })
    } else if (view === 'artifact') {
      const projectId = opts.projectId
      const artifactId = opts.artifactId
      if (projectId == null || String(projectId).trim() === ''
        || artifactId == null || String(artifactId).trim() === '') return
      const artifactRef = tabModel.artifactTabId(projectId, artifactId)
      nextRoute = navRoute('artifact', null, null, targetPaneId, {
        projectId: String(projectId), artifactRef,
      })
      openTab = tabModel.makeTab('artifact', artifactRef)
    } else if (view === 'remote-chat') {
      // A chat someone shared with the owner, named by its invitation.
      const { inviteId } = opts
      if (inviteId == null || String(inviteId).trim() === '') return
      const remoteChatRef = tabModel.receivedChatTabId(inviteId)
      nextRoute = navRoute('remote-chat', null, null, targetPaneId, { remoteChatRef })
      openTab = tabModel.makeTab('remote-chat', remoteChatRef)
    } else if (view === 'canvas') {
      const appId = 'appId' in opts ? opts.appId : activeAppIdRef.current
      const tab = tabModel.makeTab('app', appId)
      const { opts: target } = tabModel.tabNavTarget(tab)
      // Reject a malformed payload before any history write (§1.3.1): a non-finite
      // app id (tabNavTarget yields NaN) would push history for a tab the reducer
      // then rejects.
      if (target.appId == null || !Number.isFinite(target.appId)) return
      nextRoute = navRoute('canvas', null, target.appId, targetPaneId)
      openTab = tab
    } else if (view === 'chat') {
      const chatId = 'chatId' in opts ? opts.chatId : activeChatIdRef.current
      // Reject a missing or non-id chat before any history write (§1.3.1).
      // Every chat source (links, app frames, notifications, restored tabs)
      // funnels through here, so a new entry point cannot open a `../` id.
      if (chatId == null || !isShellLinkId(String(chatId))) return
      nextRoute = navRoute('chat', String(chatId), null, targetPaneId)
      openTab = tabModel.makeTab('chat', chatId)
    } else {
      return
    }

    // Clicking the current destination is a close/no-op, not a new semantic
    // route. This matters for a persistent desktop sidebar, where the active row
    // remains visible and repeated activations must not create dead Back steps.
    if (sameRoute(previousRoute, nextRoute)) {
      if (openTab) setTabRevealRevision(revision => revision + 1)
      if (drawerOpenRef.current) closeDrawer()
      return
    }

    recordNavigation(previousRoute, nextRoute)

    // One reducer action makes payload+view atomic (§1.3.2). The ONE decision
    // point applies the destination to the correct world: a chat/app nav in single
    // mode sets the slot (tree untouched), in builder opens the pane tab; Settings
    // routes to tab-or-overlay. This is what stops a single-mode nav from mutating
    // the pane tree (two-worlds design). openTab is no longer needed — the route
    // carries the payload — but is still built above for the early malformed guard.
    void openTab
    applyModeDestination(nextRoute)
  }

  // Restore a route on Back/Forward. Hoisted (not defined in the mount effect)
  // and stable so the history listeners capture one identity. Settings-only
  // routes flip the overlay flag; chat/canvas routes dispatch exactly one
  // pane-targeted OPEN_TAB (workspace-wide dedup follows a moved tab to its
  // current owner) and close Settings (contract §2.3).
  const restoreRoute = useCallback((route) => {
    if (!isRestorableRoute(route)) return
    navigationEpochRef.current += 1
    // The semantic home is the freshest active chat at Back-time, and empty when
    // that one lives in a project: Back out of the project would return to it.
    const itemRoute = !route.homeSeed ? route
      : { ...route, chatId: homeProjectRef?.current?.(lastChatIdRef.current) ? null : lastChatIdRef.current }
    // Back and Forward open chats too.
    noteChatOpening('routeChanged', itemRoute)
    if (route.view === 'settings') {
      // Same mode-conditional destination as a fresh nav: builder restores the
      // Settings tab into the route's pane hint (dedup follows a moved tab),
      // single/flag-off restores the takeover overlay.
      applySettingsDestination(route.paneId)
      return
    }
    const ws = workspaceStateRef.current.ws
    const paneId = ws.panes[route.paneId] ? route.paneId : ws.focusedPaneId
    const single = ws.viewMode === 'single'
    // Last-guard against a Back/Forward that lands on a physical route for a
    // resource deleted this session: never recreate it (§5.1.1). homeSeed chat
    // routes carry no concrete id, so they are exempt. In single mode the deleted
    // item already cleared the slot (reducer reconciliation), so degrade to the
    // empty/home screen; in builder just refocus.
    const tombstoneKey = route.view === 'canvas'
      ? (route.appId != null ? `app:${route.appId}` : null)
      : (route.view === 'project'
        ? (route.projectId != null ? `project:${route.projectId}` : null)
        : (route.view === 'artifact'
          ? (route.artifactRef != null ? `artifact:${route.artifactRef}` : null)
          : (route.view === 'remote-chat'
            ? (route.remoteChatRef != null ? `remote-chat:${route.remoteChatRef}` : null)
            : (!route.homeSeed && route.chatId != null ? `chat:${route.chatId}` : null))))
    if (tombstoneKey && tombstonedRouteRef.current.has(tombstoneKey)) {
      if (single) dispatchWorkspace({ type: 'SET_SINGLE_SCREEN', item: null })
      else dispatchWorkspace({ type: 'FOCUS', paneId })
      dispatchWorkspace({ type: 'OPEN_PROJECT', projectId: null })
      setSettingsOpen(false)
      settingsOpenRef.current = false
      return
    }
    // Back to a chat that has since joined a project goes to it there.
    const restoredProjectId = route.view === 'chat' && !route.homeSeed && route.chatId != null
      ? showInProjectRef?.current?.(String(route.chatId)) : null
    if (restoredProjectId != null) {
      applyModeDestination(navRoute('project', null, null, paneId, { projectId: restoredProjectId }))
      return
    }
    // Route through the ONE decision point so single restores the slot and
    // builder the pane tab — restoreRoute no longer dispatches OPEN_TAB directly
    // (design risk 4). A still-null semantic home stays empty.
    if (tabModel.tabFromContentRoute(itemRoute)) {
      beforeRestoreRouteRef?.current?.(itemRoute)
      applyModeDestination(itemRoute)
      return
    }
    // Empty semantic home (a zero-chat install) or a stray no-app canvas route.
    if (single) {
      // The single world's home is an explicit-null slot.
      dispatchWorkspace({ type: 'SET_SINGLE_SCREEN', item: null })
    } else if (!ws.project) { // Out of a project, the tabs beneath it stay as they are.
      // Builder: FOCUS alone would leave an app active in the pane, so
      // focusedContentRoute keeps projecting canvas and Back is a no-op — the
      // "can't get out of the restored app" trap. Close the active APP tab so the
      // pane projects the empty CHAT surface; the chat bootstrap then creates the
      // first chat (§2.3.3). Any other non-chat surface (a cold-opened file or
      // project) stays open as a tab while Builder's New chat opens in front of
      // it. A pane already showing chat/empty just gets focus.
      const pane = ws.panes[paneId]
      const active = pane?.tabs.find(t => tabModel.tabKey(t) === pane.activeTabKey)
      if (active && active.kind === 'app') {
        dispatchWorkspace({ type: 'CLOSE_TAB', paneId, tabKey: pane.activeTabKey })
      } else {
        dispatchWorkspace({ type: 'FOCUS', paneId })
        if (active && active.kind !== 'chat') openEmptyChatHomeRef?.current?.()
      }
    }
    dispatchWorkspace({ type: 'OPEN_PROJECT', projectId: null })
    setSettingsOpen(false)
    settingsOpenRef.current = false
  }, [
    applyModeDestination,
    applySettingsDestination,
    beforeRestoreRouteRef,
    dispatchWorkspace,
    homeProjectRef,
    openEmptyChatHomeRef,
    showInProjectRef,
    workspaceStateRef,
  ])

  useEffect(() => {
    let bootPaneId = workspaceStateRef.current.ws.focusedPaneId
    if (!historyInitializedRef.current) {
      historyInitializedRef.current = true
      // An EXPLICIT deep link (notification tap, PWA launch-at-app) opens its
      // target into the focused pane, overriding even a valid persisted workspace
      // (§5.3.11). A shell-reload snapshot is NOT an override — a VALID workspace
      // blob already restored those tabs and is authoritative (§5.3.10), so the
      // legacy triple (initialNav) seeds ONLY when the blob is absent/invalid.
      // "focused pane empty" is NOT a proxy for that — a flat-tab fallback yields
      // a non-empty pane with no blob — so gate on `blobValid` directly. A seeded
      // chat is validated against the live list by Shell's chat-restore effect.
      const openBootTab = (tab) => {
        dispatchWorkspace(replaceImplicitBootTab
          ? { type: 'RESET_FLAT', tabs: [tab] }
          : { type: 'OPEN_TAB', paneId: bootPaneId, tab, activate: true })
        bootPaneId = workspaceStateRef.current.ws.focusedPaneId
      }
      // A deep link routes through the ONE decision point (finding 3; INV 2/4):
      // an initialized SINGLE world changes only its slot, while a fresh SINGLE
      // world seeds BOTH retained representations to the explicit destination.
      // RESET_FLAT deliberately preserves a slot, so omitting the second write
      // would leave the implicit starter chat mounted behind the requested chat.
      const bootDeepLink = (route, tab) => {
        const mode = workspaceStateRef.current.ws.viewMode
        if (mode === 'single') {
          if (!blobValid) openBootTab(tab)
          applyModeDestination(route)
        } else {
          openBootTab(tab)
          dispatchWorkspace({ type: 'OPEN_PROJECT', projectId: null })
        }
        bootPaneId = workspaceStateRef.current.ws.focusedPaneId
      }
      // A provider return or explicit result launch replaces a stale claimed reload.
      const claimedReloadDestination = shellReload?.destinationClaimed && !deepLink?.providerReturn
        && deepLink?.view !== 'artifact' && deepLink?.view !== 'file'
        ? {
            view: shellReload.activeView,
            appId: shellReload.activeAppId ?? null,
            chatId: shellReload.activeChatId ?? null,
          }
        : null
      if (claimedReloadDestination) {
        if (
          claimedReloadDestination.view === 'canvas'
          && Number.isFinite(claimedReloadDestination.appId)
        ) {
          bootDeepLink(
            {
              view: 'canvas',
              appId: claimedReloadDestination.appId,
              chatId: null,
              paneId: bootPaneId,
            },
            tabModel.makeTab('app', claimedReloadDestination.appId),
          )
        } else if (
          claimedReloadDestination.view === 'chat'
          && claimedReloadDestination.chatId
        ) {
          bootDeepLink(
            {
              view: 'chat',
              chatId: claimedReloadDestination.chatId,
              appId: null,
              paneId: bootPaneId,
            },
            tabModel.makeTab('chat', claimedReloadDestination.chatId),
          )
        } else if (claimedReloadDestination.view === 'apps') {
          bootDeepLink(
            {
              view: 'apps',
              appId: null,
              chatId: null,
              paneId: bootPaneId,
            },
            tabModel.appsTab(),
          )
        } else if (
          claimedReloadDestination.view === 'settings'
          && workspaceStateRef.current.ws.viewMode === 'panes'
        ) {
          applySettingsDestination(bootPaneId)
          bootPaneId = workspaceStateRef.current.ws.focusedPaneId
        }
      } else if (deepLink?.view === 'canvas' && Number.isFinite(deepLink.appId)) {
        bootDeepLink(
          { view: 'canvas', appId: deepLink.appId, chatId: null, paneId: bootPaneId },
          tabModel.makeTab('app', deepLink.appId),
        )
      } else if (deepLink?.view === 'chat' && deepLink.chatId) {
        bootDeepLink(
          { view: 'chat', chatId: deepLink.chatId, appId: null, paneId: bootPaneId },
          tabModel.makeTab('chat', deepLink.chatId),
        )
      } else if (deepLink?.view === 'projects') {
        bootDeepLink(
          { view: 'projects', chatId: null, appId: null, paneId: bootPaneId },
          tabModel.projectsTab(),
        )
      } else if (deepLink?.view === 'file') {
        bootDeepLink(
          navRoute('file', null, null, bootPaneId, { filePath: deepLink.filePath }),
          tabModel.fileTab(deepLink.filePath),
        )
      } else if (deepLink?.view === 'artifact' && deepLink.projectId && deepLink.artifactId) {
        const artifactRef = tabModel.artifactTabId(deepLink.projectId, deepLink.artifactId)
        bootDeepLink(
          { view: 'artifact', projectId: deepLink.projectId, artifactRef, chatId: null, appId: null, paneId: bootPaneId },
          tabModel.artifactTab(deepLink.projectId, deepLink.artifactId),
        )
      } else if (deepLink?.view === 'project' && deepLink.projectId) {
        applyModeDestination(
          navRoute('project', null, null, bootPaneId, { projectId: deepLink.projectId }),
        )
      } else if (
        initialNav.view === 'settings'
        && workspaceStateRef.current.ws.viewMode === 'panes'
      ) {
        // Settings wins over the fallback chat tab even when a stored chat id
        // exists and the workspace blob is invalid.
        applySettingsDestination(bootPaneId)
        bootPaneId = workspaceStateRef.current.ws.focusedPaneId
      } else if (!blobValid && initialNav.view === 'canvas' && initialNav.appId != null) {
        // No valid blob: the retained active-destination keys name the item to
        // restore. openBootTab replaces the lone implicit-home fallback and
        // normalizes the destination into the current workspace shape.
        openBootTab(tabModel.makeTab('app', initialNav.appId))
      } else if (!blobValid && initialNav.chatId != null) {
        openBootTab(tabModel.makeTab('chat', initialNav.chatId))
      }

      // A page killed while showing an app (iOS Safari kills a page that runs out
      // of memory, then reloads it) must not reopen that app on its own: it would
      // crash again until Safari gives up with "A problem repeatedly occurred".
      // The restored workspace already mounts no app (a restored app screen is
      // the empty home); a reload or launch target that names an app is
      // overridden here. Go home (the latest chat, or the empty chat home); the
      // app stays one tap away.
      if (recoveringFromCrash && snapshotRoute().view === 'canvas') {
        restoreRoute(navRoute('chat', null, null, bootPaneId, { homeSeed: true }))
        bootPaneId = workspaceStateRef.current.ws.focusedPaneId
      }

      // Reset URL to /shell/ once on mount (must match the manifest scope). The
      // deep-link path is now in workspace/Settings state, no need to keep it
      // visible. Whether to seed HOME is derived from the ACTUAL booted view — not
      // the (possibly stale) shellReload triple: seed iff we landed on a non-chat
      // surface, so a valid canvas workspace + stale chat reload still gets a home
      // seed, and a valid chat workspace + stale canvas reload does not get a dead
      // extra Back edge (§5.3.10, fixes AC10).
      const initialRoute = snapshotRoute()
      const seedHome = initialRoute.view !== 'chat'
      const baseRoute = seedHome
        ? navRoute('chat', lastChatIdRef.current, null, bootPaneId, { homeSeed: true })
        : initialRoute
      // A reload stays on the same physical shell entry. Replacing it with a
      // fresh base erases its position (and Forward branch) while the browser
      // still retains the surrounding entries. Explicit launch destinations
      // instead start a new shell-relative history model as before.
      const existing = history.state
      // App sentinels use the visible owner (the synthetic slot in single
      // mode), not the hidden builder pane carried by ordinary route hints.
      const resumeRoute = existing?.kind === 'app' && initialRoute.view === 'canvas'
        ? navRoute('canvas', null, initialRoute.appId,
          appOwnerPaneId(workspaceStateRef.current.ws, initialRoute.appId))
        : initialRoute
      const resumeEntry = !deepLink?.view && !returnView
        && !claimedReloadDestination
        // A base entry showing a non-chat surface still needs the HOME seed
        // behind it, so only a chat base entry is resumed as-is.
        && (existing?.kind === 'nav' || existing?.kind === 'app'
          || (existing?.kind === 'base' && !seedHome))
        && isMobiusNavState(existing)
        && sameRoute(existing.route, resumeRoute)
      currentNavStateRef.current = resumeEntry
        ? existing
        : replaceNavEntry('base', routePath, baseRoute)
      const resumedIndex = navEntryIndex(currentNavStateRef.current) ?? 0
      furthestNavIndexRef.current = resumedIndex
        + (currentNavStateRef.current.hasShellForward === true ? 1 : 0)

      // Seed HOME as the back-stack root when this load booted into a deep
      // destination (canvas/settings) so Back always reaches the chat surface.
      // The home entry carries chatId:null so it is immune to chat-delete
      // scrubbing; handleBack resolves it to the freshest active chat.
      if (!resumeEntry && seedHome && !seededHomeRef.current) {
        seededHomeRef.current = true
        try {
          pushShellEntry('nav', initialRoute)
          navStackRef.current = [navRoute('chat', null, null, null, { homeSeed: true })]
        } catch { /* history unavailable — leave navStack empty */ }
      }

      // The chats this page load put on screen open as part of it; any chat
      // opened after this point is timed from its own navigation.
      const bootWs = paneModel.paintedWorkspace(workspaceStateRef.current.ws)
      noteChatOpening('pageRestored', bootWs.viewMode === 'single'
        ? [paneModel.singleScreenRoute(bootWs).chatId]
        : [...paneModel.visibleChatIds(bootWs)])
    } else {
      // StrictMode re-runs effect setup. Do not replace the already-pushed deep
      // destination with another base entry.
      currentNavStateRef.current = history.state
    }
    setBootRouteApplied(true)

    function handleForward(destination, sourceRoute) {
      // A forward traversal abandons any in-flight drawer close: clear the LOGICAL
      // open ref alongside the pending flag. Clearing the pending flag alone left
      // drawerOpenRef stuck true behind an already-hidden panel, which then refused
      // every subsequent open.
      if (drawerClosePendingRef.current) {
        clearDrawerOpenAfterClose()
        drawerClosePendingRef.current = false
        drawerOpenRef.current = false
        drawerCloseTraversalRef.current = null
      }
      // A transient surface is deliberately not recreated by Forward: its
      // resource may have streamed away or its owner may have unmounted. Keep
      // this physical entry as a no-op sentinel so the next Back consumes only
      // the duplicate history position rather than a real shell route.
      if (destination?.kind === 'dismissible') {
        const entry = historyDismissalsRef.current.get(navEntryId(destination))
        // A surface may opt into reconstruction while its owner is mounted;
        // transient dialogs keep the deliberately one-way dismissal contract.
        if (entry?.onRestore) {
          restoreRoute(destination.route)
          entry.active = true
          entry.onRestore()
        }
        return
      }
      const route = destination?.route
      // A nav entry represents a shell-level transition. Back destructively
      // removed its source from navStack, so Forward rebuilds that one edge.
      // App entries are nested within their shell route, so they do not add a
      // shell edge here. Reversible ones restore through the explicit runtime
      // handshake below; legacy ones remain intentionally destructive.
      if (destination?.kind === 'nav' && isRestorableRoute(sourceRoute)) {
        navStackRef.current.push(sourceRoute)
      }
      restoreRoute(route)

      // A legacy app has no reconstruction callback. Forward lands at its base
      // route and promotes this physical slot to an ordinary shell entry, so
      // the next Back is never swallowed by a dead app sentinel.
      if (destination?.kind === 'app'
          && !destination.appNav?.reversible
          && isConsumedAppEntry(destination)) {
        const entryId = navEntryId(destination)
        if (entryId) consumedAppEntryIdsRef.current.delete(entryId)
        currentNavStateRef.current = updateCurrentNavEntry(
          route,
          { kind: 'nav', appNav: null },
        )
      }

      // A reversible entry is tentative until the retained runtime explicitly
      // says whether its closure survived. Counts/registry state are revived
      // only in appNavForwardResult after the correlated acknowledgement.
      if (destination?.kind === 'app' && destination.appNav?.reversible) {
        const ownerId = String(destination.appNav.appId ?? route?.appId ?? '')
        const requestId = destination.appNav.requestId
        const entryId = navEntryId(destination)
        if (ownerId && typeof requestId === 'string' && entryId) {
          const pendingKey = `${ownerId}:${requestId}`
          const existing = pendingAppForwardsRef.current.get(pendingKey)
          if (existing) clearTimeout(existing.timer)
          const pending = {
            appId: ownerId,
            entryId,
            index: destination.index,
            timer: null,
          }
          pending.timer = setTimeout(() => {
            if (pendingAppForwardsRef.current.get(pendingKey) !== pending) return
            pendingAppForwardsRef.current.delete(pendingKey)
            const current = currentNavStateRef.current
            if (navEntryId(current) !== entryId || current?.kind !== 'app') return
            // Transport-failure cleanup only: if a runtime restored but its ack
            // was lost, balance that activation before retiring the slot.
            const iframe = document.querySelector(`iframe[data-app-id="${ownerId}"]`)
            iframe?.contentWindow?.postMessage({
              type: 'moebius:nav-back',
              requestId,
            }, '*')
            currentNavStateRef.current = updateCurrentNavEntry(
              current.route,
              { kind: 'nav', appNav: null },
            )
          }, 5000)
          pendingAppForwardsRef.current.set(pendingKey, pending)
          setTimeout(() => {
            const iframe = document.querySelector(`iframe[data-app-id="${ownerId}"]`)
            iframe?.contentWindow?.postMessage({
              type: 'moebius:nav-forward',
              requestId,
            }, '*')
          }, 0)
        } else {
          currentNavStateRef.current = updateCurrentNavEntry(
            route,
            { kind: 'nav', appNav: null },
          )
        }
      }
      if (destination?.kind === 'drawer') {
        drawerPushedRef.current = true
        drawerOpenRef.current = true
        beforeDrawerOpenRef?.current?.()
        setDrawerVisible(true)
      } else {
        drawerPushedRef.current = false
        drawerOpenRef.current = false
        setDrawerVisible(false)
      }
    }

    function finishPhantomLocalPop() {
      if (!appLocalPopInFlightRef.current) return
      setTimeout(() => {
        const localPop = appLocalPopInFlightEntryRef.current
        appLocalPopInFlightRef.current = false
        appLocalPopInFlightEntryRef.current = null
        if (localPop?.phase === 'consume') {
          appLocalPopsRef.current = appLocalPopsRef.current.filter(
            (entry) => entry !== localPop,
          )
          consumeAppEntry(localPop.targetEntryId, localPop.ownerKey)
        }
        resumeLocalAppPops()
      }, 0)
    }

    function continueDrawerCloseAfterPhantom() {
      if (!drawerClosePendingRef.current) return
      setTimeout(() => {
        if (drawerClosePendingRef.current) history.back()
      }, 0)
    }

    function isConsumedAppEntry(state) {
      const id = state?.kind === 'app' ? navEntryId(state) : null
      return !!(id && consumedAppEntryIdsRef.current.has(id))
    }

    function markConsumedAppEntry(state) {
      // Reversible entries are dormant after Back, not destroyed. Forward may
      // reactivate the same runtime handle and the next Back must reach it.
      if (state?.appNav?.reversible) return
      const id = state?.kind === 'app' ? navEntryId(state) : null
      if (id) consumedAppEntryIdsRef.current.add(id)
    }

    function settleDismissibleTraversal(destination, source) {
      const sourceEntryId = navEntryId(source)
      const registration = sourceEntryId
        ? historyDismissalsRef.current.get(sourceEntryId)
        : null
      // History serializes traversal requests. If an explicit close is waiting,
      // this event answers the oldest request even when the engine reports the
      // newly-current sentinel as its source.
      const pending = pendingHistoryDismissTraversalsRef.current.shift() || null
      const returnState = registration?.returnState
        || (pending?.entryId === sourceEntryId ? pending.returnState : null)
      const committed = isMobiusNavState(destination)
        ? destination
        : (isMobiusNavState(history.state)
            ? history.state
            : (isMobiusNavState(returnState) ? returnState : null))

      // A close for an older entry arrived after another surface opened. It is
      // bookkeeping for `pending.entryId`, NOT a Back gesture for the live
      // `sourceEntryId`: do not invoke that newer registration. The traversal
      // has nevertheless crossed its physical sentinel, so re-arm the same
      // logical surface at the committed cursor. When we landed on the older
      // sentinel itself, repurpose that slot; when the engine jumped all the
      // way to its return state, push a replacement above it. In both cases the
      // mounted hook keeps the same entry id and its next close consumes one
      // sentinel in one Back.
      if (pending && pending.entryId !== sourceEntryId) {
        if (registration && sourceEntryId) {
          let rearmed
          if (navEntryId(committed) === pending.entryId) {
            rearmed = updateCurrentNavEntry(source.route, {
              kind: 'dismissible',
              entryId: sourceEntryId,
            })
          } else {
            rearmed = pushNavEntry('dismissible', source.route, {
              currentState: committed || registration.returnState,
              entryId: sourceEntryId,
            })
            furthestNavIndexRef.current = navEntryIndex(rearmed)
              ?? furthestNavIndexRef.current
          }
          if (rearmed) {
            currentNavStateRef.current = rearmed
            return
          }
        }
        if (committed) currentNavStateRef.current = committed
        return
      }

      if (committed) currentNavStateRef.current = committed
      handleBack(committed, source)
    }

    function recoveredDrawerCloseFor(source) {
      const closeTraversal = drawerCloseTraversalRef.current
      return closeTraversal?.recovered
        && closeTraversal.selectedRoute
        && closeTraversal.entryId === navEntryId(source)
        ? closeTraversal
        : null
    }

    function settleRecoveredDrawerClose(destination, source) {
      const closeTraversal = recoveredDrawerCloseFor(source)
      if (!closeTraversal) return false
      const committed = isMobiusNavState(destination)
        ? destination
        : (isMobiusNavState(history.state) ? history.state : null)

      // A sandboxed iframe phantom can sit beneath the drawer sentinel. The
      // original explicit close owns the seek through it; do not let the
      // ordinary phantom guard drop this correlated traversal and strand the
      // selected route above an untagged cursor.
      if (!committed) {
        setTimeout(() => history.back(), 0)
        return true
      }

      const diagnostic = {
        sourceKind: source?.kind ?? null,
        destinationKind: committed.kind ?? null,
        sourceIndex: navEntryIndex(source),
        destinationIndex: navEntryIndex(committed),
        expectedReturn: !closeTraversal.returnEntryId
          || closeTraversal.returnEntryId === navEntryId(committed),
        selectionChanged: closeTraversal.selectionChanged,
      }
      currentNavStateRef.current = committed
      drawerCloseTraversalRef.current = null

      if (closeTraversal.selectionChanged) {
        // The late close moved the physical cursor beneath the selected route.
        // Rebase that already-painted route above the committed cursor without
        // restoring the old destination or popping navStack a second time.
        try {
          pushShellEntry('nav', closeTraversal.selectedRoute)
        } catch {
          currentNavStateRef.current = updateCurrentNavEntry(
            closeTraversal.selectedRoute,
            { kind: 'nav' },
          ) || committed
        }
      }

      recordClientError({
        where: 'useNavigation.recoveredDrawerClose',
        message: 'A recovered drawer close settled after a newer drawer action.',
        stack: JSON.stringify(diagnostic),
      })
      return true
    }

    // A Back that lands on a retired entry steps over it once this traversal
    // has settled, while the cursor is still on that entry: never another.
    function stepOverRetiredDismissal(destination) {
      const entryId = destination?.kind === 'dismissible' ? navEntryId(destination) : null
      const retired = retiredHistoryDismissalsRef.current
      if (!entryId || !retired.has(entryId)) return
      const returnState = retired.get(entryId)
      retired.delete(entryId)
      setTimeout(() => {
        if (navEntryId(currentNavStateRef.current) !== entryId) {
          retired.set(entryId, returnState)
          return
        }
        consumeHistoryDismissEntry(entryId, returnState)
      }, 0)
    }

    function handleBack(destination, source) {
      stepOverRetiredDismissal(destination)
      // Android can synthesize a delayed logo click after a PHYSICAL Back
      // gesture. closeDrawer also traverses history, but that traversal is our
      // own bookkeeping: arming the same guard there made a quick post-swipe
      // iOS tap disappear when WebKit delivered click without pointerdown.
      const userBackTraversal = !drawerClosePendingRef.current
      if (userBackTraversal) {
        backFiredRef.current = true
        setTimeout(() => { backFiredRef.current = false }, 400)
      }
      const closeDrawerNextFrame = () => {
        const closeIfStillClosed = () => {
          if (!drawerOpenRef.current) setDrawerVisible(false)
        }
        if (typeof requestAnimationFrame === 'function') {
          requestAnimationFrame(closeIfStillClosed)
        } else {
          closeIfStillClosed()
        }
      }
      // (1) A transient dismissible consumes Back before any shell route. The
      // callback is consumed once; only reconstructable file entries are retained.
      if (source?.kind === 'dismissible') {
        const entryId = navEntryId(source)
        const dismissal = entryId ? historyDismissalsRef.current.get(entryId) : null
        if (entryId && !dismissal?.onRestore) historyDismissalsRef.current.delete(entryId)
        if (dismissal?.active) {
          dismissal.active = false
          dismissal.onDismiss()
        }
        return
      }
      // (2) Drawer-first: a back that consumes the drawer's own sentinel closes
      // the drawer only — never pops navStack. Catches real back-gestures on a
      // drawer-open view AND closeDrawer's history.back().
      if (drawerOpenRef.current && drawerPushedRef.current) {
        if (userBackTraversal) {
          const returnRoute = isRestorableRoute(destination?.route)
            ? destination.route
            : snapshotRoute()
          beforeRestoreRouteRef?.current?.(returnRoute)
        }
        const reopenAfterClose = drawerOpenAfterCloseRef.current
        clearDrawerOpenAfterClose()
        drawerPushedRef.current = false
        drawerClosePendingRef.current = false
        drawerOpenRef.current = false
        drawerCloseTraversalRef.current = null
        if (!reopenAfterClose) closeDrawerNextFrame()
        appLocalPopInFlightRef.current = false
        setTimeout(() => {
          if (reopenAfterClose) openDrawer()
          resumeLocalAppPops()
        }, 0)
        return
      }
      const sourceEntryId = source?.kind === 'app' ? navEntryId(source) : null
      // Back can race the explicit Forward acknowledgement. The physical
      // traversal already returns to the app base; do not pop a shell edge while
      // the runtime decides. A late positive ack is balanced by
      // appNavForwardResult with the same request id.
      const pendingForward = sourceEntryId
        ? [...pendingAppForwardsRef.current.values()].find(
          (pending) => pending.entryId === sourceEntryId,
        )
        : null
      if (source?.appNav?.reversible && pendingForward) return
      // (2) Consumed/retired app source: atomic semantic discard. The physical
      // traversal is real, but there is no nested level to close a second time
      // and no shell edge to pop. If the retired source is ALSO the in-flight
      // pump's target, unwedge the one global pump so a queued/drawer request can
      // still run (contract §4.2.2).
      if (isConsumedAppEntry(source)) {
        const inFlight = appLocalPopInFlightEntryRef.current
        if (inFlight && sourceEntryId && sourceEntryId === inFlight.targetEntryId) {
          appLocalPopInFlightRef.current = false
          appLocalPopInFlightEntryRef.current = null
          appLocalPopsRef.current = appLocalPopsRef.current.filter((e) => e !== inFlight)
          setTimeout(resumeLocalAppPops, 0)
        }
        return
      }
      // Resolve the popped app entry's ORIGINAL owner from the registry, else the
      // route's pane hint. Identity comes from the popped entry, never from
      // focus — React can focus another pane between history.back() and this
      // event (contract §5.3.6).
      const sourceOwnerRec = sourceEntryId ? appEntryOwnersRef.current.get(sourceEntryId) : null
      const sourceOwner = sourceOwnerRec
        || (source?.kind === 'app' && source.route && source.route.appId != null
          ? { paneId: source.route.paneId, appId: String(source.route.appId) }
          : null)
      const sourceOwnerKey = sourceOwner ? ownerKeyOf(sourceOwner.paneId, sourceOwner.appId) : null
      // (3) In-flight local pop, ONLY when the popped source carries the in-flight
      // request's owner key. An owner mismatch leaves the request queued and
      // continues into branch (4) — the reentrancy defense if a user Back lands
      // while a synthetic traversal is scheduled (contract §3.4.2).
      const inFlightPop = appLocalPopInFlightRef.current ? appLocalPopInFlightEntryRef.current : null
      if (inFlightPop && sourceOwnerKey && sourceOwnerKey === inFlightPop.ownerKey) {
        appLocalPopInFlightRef.current = false
        appLocalPopInFlightEntryRef.current = null
        if (inFlightPop.phase === 'seek') {
          // Reached a tagged entry but have not traversed the app sentinel yet.
          // Re-evaluate the current entry and continue once.
          setTimeout(resumeLocalAppPops, 0)
          return
        }
        appLocalPopsRef.current = appLocalPopsRef.current.filter((e) => e !== inFlightPop)
        consumeAppEntry(inFlightPop.targetEntryId, inFlightPop.ownerKey, source?.appNav)
        // Only remember THIS entry consumed when it is actually the request's
        // target (L2) — a coincidental owner match on a different entry must not
        // tombstone an unrelated live sentinel.
        if (sourceEntryId && sourceEntryId === inFlightPop.targetEntryId) {
          markConsumedAppEntry(source)
        }
        setTimeout(resumeLocalAppPops, 0)
        return
      }
      // (4) Ordinary app sentinel, routed by the popped source's own tag: restore
      // its cached app into a visible pane when necessary, forward nav-back to
      // that app's unique iframe, and decrement its owner count. This restoration
      // is load-bearing for a direct tab close/focus change, which does not create
      // a shell nav entry above the still-live app sentinel. Accounting keeps the
      // physical entry's ORIGINAL owner key even if the tab moved.
      if (source?.kind === 'app' && sourceOwner && sourceOwner.appId != null) {
        const ws = workspaceStateRef.current.ws
        const n = appSentinelCountsRef.current.get(sourceOwnerKey) || 0
        const iframe = document.querySelector(`iframe[data-app-id="${sourceOwner.appId}"]`)
        if (iframe?.contentWindow && n > 0) {
          if (!isVisibleApp(ws, sourceOwner.appId)) {
            // Restore through the ONE decision point (finding F5), NOT a raw
            // OPEN_TAB: single mode sets the SLOT — the painted surface — so the app
            // genuinely reappears; a raw OPEN_TAB would seed the HIDDEN tree and this
            // branch would then nav-back into an iframe the user cannot see (design
            // risk 4, the funnel restoreRoute already honors but this branch did not).
            applyModeDestination({
              view: 'canvas', appId: Number(sourceOwner.appId), chatId: null, paneId: sourceOwner.paneId,
            })
          }
          consumeAppEntry(sourceEntryId, sourceOwnerKey, source.appNav)
          // This ordinary Back consumed the sentinel directly, so any queued
          // nav-pop for the SAME physical entry is now satisfied — drop it or the
          // dead request wedges the FIFO head forever (finding: FIFO wedge).
          appLocalPopsRef.current = dropPopsForEntry(appLocalPopsRef.current, sourceEntryId)
          // Re-derive the owner in the CURRENT world (post-apply): builder yields a
          // real tree pane to FOCUS; single yields SINGLE_SLOT_PANE — already the
          // painted surface — so no tree FOCUS fires. Mirrors appNavPush's handling.
          const ownerPaneId = appOwnerPaneId(workspaceStateRef.current.ws, sourceOwner.appId)
          if (ownerPaneId && ownerPaneId !== paneModel.SINGLE_SLOT_PANE
              && ownerPaneId !== workspaceStateRef.current.ws.focusedPaneId) {
            dispatchWorkspace({ type: 'FOCUS', paneId: ownerPaneId })
          }
          iframe.contentWindow.postMessage({
            type: 'moebius:nav-back',
            requestId: source.appNav?.requestId,
          }, '*')
          // Defensive re-pump (L1): a queued request behind this one can now run.
          setTimeout(resumeLocalAppPops, 0)
          return
        }
      }
      // (5) Plain route: pop navStack and restore into the hinted (else focused)
      // pane. The route payload is the compatibility fallback for a tagged entry
      // whose in-memory stack was lost.
      clearDrawerOpenAfterClose()
      drawerPushedRef.current = false
      drawerClosePendingRef.current = false
      drawerOpenRef.current = false
      drawerCloseTraversalRef.current = null
      setDrawerVisible(false)
      const entry = navStackRef.current.pop()
      if (entry) restoreRoute(entry)
      else if (isRestorableRoute(destination?.route)) restoreRoute(destination.route)
    }

    // Navigation API path (modern Chrome): intercept() suppresses the
    // back-forward slide on desktop and gives us a cleaner handler
    // invocation than popstate.
    if (typeof navigation !== 'undefined' && navigation.addEventListener) {
      function onNavigate(e) {
        if (e.navigationType !== 'traverse') return
        cancelDrawerPreparation()
        // The Navigation store is a best-effort MIRROR of the authoritative
        // classic History store (see navHistory.mirrorCurrentEntry) — on the
        // READ side too. A wedged WebKit Navigation API (iOS 18.4+) throws
        // from its own entry accessors just as it does from
        // updateCurrentEntry, and returns undefined for entries whose mirror
        // write failed. Treat every mirror read as optional.
        let destination
        try { destination = e.destination.getState() } catch { destination = undefined }
        let sourceEntry = null
        try { sourceEntry = navigation.currentEntry } catch { /* wedged engine */ }
        let sourceEntryState
        try { sourceEntryState = sourceEntry?.getState?.() } catch { sourceEntryState = undefined }
        let currentEntryIndex
        try { currentEntryIndex = sourceEntry?.index } catch { currentEntryIndex = undefined }
        let destinationEntryIndex
        try { destinationEntryIndex = e.destination?.index } catch { destinationEntryIndex = undefined }
        const source = sourceEntryState || currentNavStateRef.current
        // A programmatic close whose traversal was declared lost can still
        // commit after the recovered drawer selected a route. Correlate it by
        // the retagged sentinel's stable entry id, but never claim an explicitly
        // user-initiated Back gesture as our bookkeeping.
        let userInitiated = false
        try { userInitiated = e.userInitiated === true } catch { /* wedged engine */ }
        const recoveredSource = isMobiusNavState(source)
          ? source
          : currentNavStateRef.current
        if (!userInitiated && recoveredDrawerCloseFor(recoveredSource)) {
          const consumeRecoveredClose = () => {
            settleRecoveredDrawerClose(destination, recoveredSource)
          }
          if (e.canIntercept) {
            e.intercept({ handler: consumeRecoveredClose, focusReset: 'manual' })
          }
          else setTimeout(consumeRecoveredClose, 0)
          return
        }
        // A drawer-sentinel consumption is recognized FIRST — before the
        // phantom guard, and even when the destination's mirror state is
        // unreadable. On a wedged engine the sentinel's mirror write failed, so
        // destination.getState() comes back untagged and the phantom guard
        // below misreads our own close as an iframe phantom: it re-issues
        // history.back() per traversal (walking the session history all the
        // way out of the shell) and drawerClosePendingRef never clears, so
        // every later open is silently refused until a full relaunch
        // (observed in the field 2026-07-29, standalone iOS PWA, alongside
        // the mirrorCurrentEntry InvalidStateError reports). Our own state —
        // the close intent with a drawer-tagged source, or an open drawer
        // whose live sentinel a Back gesture is consuming — is stronger
        // evidence than a missing mirror tag. (An iframe-owned traversal
        // never raises the TOP window's navigate event, so a top-level
        // traverse with the sentinel live is ours.)
        const pendingDrawerClose = drawerClosePendingRef.current && source?.kind === 'drawer'
        const unreadableSentinelConsumption = !isMobiusNavState(destination)
          && drawerOpenRef.current && drawerPushedRef.current
        if (pendingDrawerClose || unreadableSentinelConsumption) {
          const consume = () => {
            // Post-commit the CLASSIC store is authoritative for where we
            // landed; fall back to it when the mirror state is untagged.
            const committed = isMobiusNavState(destination)
              ? destination
              : (isMobiusNavState(history.state) ? history.state : null)
            if (committed) currentNavStateRef.current = committed
            // Untagged in the CLASSIC store too? Then this is not a wedged
            // mirror read but a GENUINE phantom beneath the sentinel (a
            // sandboxed iframe pushed it before the drawer opened): the
            // close's tagged home is still deeper. Keep the close pending and
            // keep seeking — the same behavior the phantom guard gives a
            // healthy engine — instead of finishing here, which would clear
            // the pending flags and strand the shell on an untagged entry.
            if (!committed && drawerClosePendingRef.current) {
              continueDrawerCloseAfterPhantom()
              return
            }
            handleBack(committed, source)
          }
          // Intercept when the engine allows it (suppresses the traversal
          // slide); otherwise let the traversal commit and consume right
          // after — the drawer branch of handleBack keys on our own refs,
          // not on the destination.
          // A tap, toggle, or swipe close has already handed focus back (to
          // the restored composer or Drawer's previous target) before this
          // traversal starts. The Navigation API's default focus reset would
          // then move focus to <body> and drop a restored touch keyboard.
          if (e.canIntercept) e.intercept({ handler: consume, focusReset: 'manual' })
          else setTimeout(consume, 0)
          return
        }
        // A traversal off a dismissible sentinel is ALWAYS ours: the tag comes
        // from our own ref when the mirror read fails. Recognize it here — before
        // the phantom guard would misread an untagged destination as an iframe
        // entry, and before the canIntercept gate — so the sentinel is consumed
        // and the shell never keeps pointing at an entry it has already left.
        if (source?.kind === 'dismissible') {
          const consumeDismissible = () => {
            settleDismissibleTraversal(destination, source)
          }
          if (e.canIntercept) e.intercept({ handler: consumeDismissible })
          else setTimeout(consumeDismissible, 0)
          return
        }
        if (!e.canIntercept) return
        const direction = navTraversalDirection(source, destination, {
          currentEntryIndex,
          destinationEntryIndex,
        })
        const sourceRoute = snapshotRoute()
        // Phantom-entry guard: ignore a traversal landing on an UNTAGGED entry —
        // one a sandboxed app/preview iframe pushed onto the shared session
        // history. Treating it as our sentinel over-pops navStack.
        if (!isMobiusNavState(destination)) {
          if (appLocalPopInFlightEntryRef.current?.phase === 'consume') {
            markConsumedAppEntry(source)
          }
          finishPhantomLocalPop()
          continueDrawerCloseAfterPhantom()
          return
        }
        // Seek reached its pinned target: clear the in-flight seek and re-pump so
        // the pump issues the consuming back() (§3.3.4). The Navigation API source
        // can be the untagged phantom's own state, which branch (3) cannot owner-
        // match — without this, execution would fall to the plain-route branch and
        // over-pop navStackRef. Keyed on the in-flight ref, not source identity.
        const inFlightSeekN = appLocalPopInFlightRef.current
          ? appLocalPopInFlightEntryRef.current : null
        if (inFlightSeekN && inFlightSeekN.phase === 'seek'
            && destination.kind === 'app'
            && navEntryId(destination) === inFlightSeekN.targetEntryId) {
          e.intercept({ handler() {
            currentNavStateRef.current = destination
            appLocalPopInFlightRef.current = false
            appLocalPopInFlightEntryRef.current = null
            setTimeout(resumeLocalAppPops, 0)
          } })
          return
        }
        if (direction === 'forward') {
          e.intercept({ handler() {
            currentNavStateRef.current = destination
            handleForward(destination, sourceRoute)
          } })
          return
        }
        if (direction === 'same') return
        if (direction === 'unknown') {
          e.intercept({ handler() {
            currentNavStateRef.current = destination
            restoreRoute(destination.route)
          } })
          return
        }
        // Nothing to go back to — let the browser handle it (exits PWA). Check
        // every back-target source: navStack, open drawer, any app's pending
        // sentinels, a queued local pop, or a consumed/retired app source.
        if (navStackRef.current.length === 0
            && !drawerOpenRef.current
            && !_anyAppHasSentinels(appSentinelCountsRef.current)
            && appLocalPopsRef.current.length === 0
            && !isConsumedAppEntry(source)
            && !hasShellEntryBelow(source)) return
        e.intercept({ handler() {
          currentNavStateRef.current = destination
          handleBack(destination, source)
        } })
      }
      navigation.addEventListener('navigate', onNavigate)
      return () => navigation.removeEventListener('navigate', onNavigate)
    }

    // popstate fallback (Safari, older Chrome).
    function onPopState() {
      cancelDrawerPreparation()
      const destination = history.state
      const source = currentNavStateRef.current
      if (settleRecoveredDrawerClose(destination, source)) return
      const direction = navTraversalDirection(source, destination)
      const sourceRoute = snapshotRoute()
      // A pop off a dismissible sentinel is ours whatever it lands on: the tag
      // comes from our own ref, so an untagged landing (an iframe phantom that
      // sits BENEATH the sentinel) must still consume it rather than fall into
      // the phantom guard below and strand the surface (mirrors onNavigate).
      if (source?.kind === 'dismissible') {
        settleDismissibleTraversal(destination, source)
        return
      }
      // Phantom-entry guard: a pop landing on an UNTAGGED entry is a phantom
      // pushed onto the shared session history by a sandboxed app/preview
      // iframe, not one of our sentinels — ignore it.
      if (!isMobiusNavState(destination)) {
        if (appLocalPopInFlightEntryRef.current?.phase === 'consume') {
          markConsumedAppEntry(source)
        }
        finishPhantomLocalPop()
        continueDrawerCloseAfterPhantom()
        return
      }
      currentNavStateRef.current = destination
      // Seek that reached its pinned target on the POPSTATE path (the primary iOS
      // Safari path): popstate carries no index hints, so a back() that lands on
      // the target reads source===destination -> 'same' and would return below,
      // wedging appLocalPopInFlightRef true forever (H2). Drive seek->consume off
      // the in-flight ref instead: clear it and re-pump — the pump now sees the
      // target topmost and issues the consuming back(). (Chrome's Navigation API
      // path has index hints, reads 'back', and handles this in handleBack §3.)
      const inFlightSeek = appLocalPopInFlightRef.current
        ? appLocalPopInFlightEntryRef.current : null
      if (inFlightSeek && inFlightSeek.phase === 'seek'
          && destination.kind === 'app'
          && navEntryId(destination) === inFlightSeek.targetEntryId) {
        appLocalPopInFlightRef.current = false
        appLocalPopInFlightEntryRef.current = null
        setTimeout(resumeLocalAppPops, 0)
        return
      }
      // Safari's popstate path has no traversal indices. Even when the generic
      // direction classifier returns same/unknown, a pending close whose source
      // is the drawer sentinel must consume that sentinel through handleBack.
      if (drawerClosePendingRef.current && source?.kind === 'drawer') {
        handleBack(destination, source)
        return
      }
      if (direction === 'forward') {
        handleForward(destination, sourceRoute)
        return
      }
      if (direction === 'same') return
      if (direction === 'unknown') {
        restoreRoute(destination.route)
        return
      }
      if (navStackRef.current.length === 0
            && !drawerOpenRef.current
            && !_anyAppHasSentinels(appSentinelCountsRef.current)
            && appLocalPopsRef.current.length === 0
            && !isConsumedAppEntry(source)
            && !hasShellEntryBelow(source)) return
      handleBack(destination, source)
    }
    window.addEventListener('popstate', onPopState)
    return () => window.removeEventListener('popstate', onPopState)
  // initialNav is a stable useState value (no setter); all refs and the passed
  // dispatch/restoreRoute are stable across renders.
  // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [])

  const navigateBackward = useCallback(() => {
    if (cancelDrawerPreparation()) return true
    const current = currentNavStateRef.current
    const hasShellTarget = navStackRef.current.length > 0
      || hasShellEntryBelow(current)
      || drawerOpenRef.current
      || current?.kind === 'drawer'
      || current?.kind === 'dismissible'
      || current?.kind === 'app'
      || _anyAppHasSentinels(appSentinelCountsRef.current)
      || appLocalPopsRef.current.length > 0
    if (!hasShellTarget) return false
    if (typeof navigation !== 'undefined' && navigation.canGoBack === false) return false
    try {
      history.back()
      return true
    } catch {
      return false
    }
  }, [])

  const navigateForward = useCallback(() => {
    const current = currentNavStateRef.current
    const currentIndex = navEntryIndex(current)
    // Guard against drift in the shell's own history tracking. Child-frame
    // entries do not change these top-level state or Navigation API stores.
    if (!isMobiusNavState(history.state)
        || navEntryId(history.state) !== navEntryId(current)) return false
    if (currentIndex == null || (
      currentIndex >= furthestNavIndexRef.current
      && current?.hasShellForward !== true
    )) return false
    if (typeof navigation !== 'undefined' && navigation.canGoForward === false) return false
    try {
      history.forward()
      return true
    } catch {
      return false
    }
  }, [])

  // Keep the current physical entry self-contained. snapshotRoute() re-stamps
  // the current focused pane + content ids; a derived projection cannot be
  // repaired by a scalar setter, so this only refreshes the entry's route.
  // contentRoute.paneId is a dependency because moving the CURRENTLY-ACTIVE tab
  // across panes changes only the owning pane — activeView/chatId/appId stay the
  // same item — so without it the current entry keeps the OLD owner hint and Back
  // targets the wrong pane (finding: restamp misses pane-only changes).
  useEffect(() => {
    if (!isMobiusNavState(history.state)) return
    const kind = history.state.kind === 'drawer' && !drawerPushedRef.current
      ? 'nav'
      : history.state.kind
    const route = snapshotRoute()
    if (kind === 'app' && route.view === 'canvas'
        && String(history.state.appNav?.appId) === String(route.appId)) {
      route.paneId = appOwnerPaneId(workspaceStateRef.current.ws, route.appId) ?? route.paneId
    }
    currentNavStateRef.current = updateCurrentNavEntry(route, { kind })
  }, [activeView, activeChatId, activeAppId, activeProjectId, activeFilePath, contentRoute.paneId,
    snapshotRoute, appOwnerPaneId, workspaceStateRef])

  // A queued close from a hidden cached app becomes safe once shell Back restores
  // that app and its sentinel to the current tagged entry — or once a split/focus
  // change makes the app visible in a pane (L3: visiblePaneIds gates isVisibleApp,
  // so a parked pop whose owner just became visible must re-pump).
  useEffect(() => {
    resumeLocalAppPops()
  }, [activeView, activeAppId, visiblePaneIds, resumeLocalAppPops])

  // Fade back in after shell-reload.
  useEffect(() => {
    if (!shellReload) return
    document.body.style.transition = 'opacity 0.2s ease'
    document.body.style.opacity = '1'
  }, [])

  useEffect(() => {
    persistActiveNavigation(navigationStorage, {
      activeView, activeChatId, activeAppId,
    })
    if (ownerWorkspace) rememberReturnView(activeView)
  }, [activeView, activeChatId, activeAppId, navigationStorage])

  return {
    initialNav,
    bootRouteApplied,
    activeView,
    activeAppId,
    activeChatId,
    activeProjectId,
    activeFilePath,
    activeArtifactRef,
    activeRemoteChatRef,
    drawerOpen: drawerVisible,
    drawerOpening,
    // Strictly "the full-workspace takeover overlay is up" — NOT "focused content
    // is Settings" (a builder tab is the latter without the overlay). The render
    // gates pane suppression on THIS, never on activeView, so builder Settings
    // never hides sibling panes (design: the named risk, made structural).
    settingsOverlayOpen: overlayShowing,
    // The RAW suspended overlay intent (finding F3), NOT gated by the committed
    // world. Settings is context-independent across a world toggle (INV 6/7): the
    // takeover is SUSPENDED (overlayShowing false) in builder but `settingsOpen`
    // survives, so Shell mounts SettingsView on THIS and only PAINTS it on the
    // effective-gated flag — the component stays mounted-hidden across world flips
    // (mount-identity rule, like the slot chat), never torn down mid-flip.
    settingsOpenRaw: settingsOpen,
    openDrawer,
    closeDrawer,
    navTo,
    recordChatNavigation,
    navigateBackward,
    navigateForward,
    tabRevealRevision,
    applyModeDestination,
    dismissSettings,
    backFiredRef,
    drawerPushedRef,
    drawerOpenRef,
    navStackRef,
    navigationEpochRef,
    activeViewRef,
    activeChatIdRef,
    activeAppIdRef,
    activeProjectIdRef,
    appNavPush,
    appNavPop,
    appNavReset,
    appNavForwardResult,
    retireAppHistory,
    openHistoryDismiss,
    closeHistoryDismiss,
    unregisterHistoryDismiss,
    tombstoneRoute,
  }
}
