import {
  chatIdsToReconcileAfterReconnect,
  fetchFreshShellList,
  letSystemStreamOwnListRefresh,
} from './shellListReconciliation.js'
import { invalidateEventFedCachesAfterReconnect } from './eventFedCaches.js'
import { workspaceFileLine, workspaceFileLink, workspaceFileName } from '../../lib/workspaceFile.js'
import { ownerStore, sessionStore } from '../../lib/workspaceStorage.js'
import { requestChatChanges } from '../../lib/chatChangesNavigation.js'
import { notifyChatRun, notifyChatRunsReopened } from '../../lib/chatRunEvents.js'
import { openChatWithAppDraft, openExistingChat } from '../../lib/appChatNavigation.js'
import { clearAppNavLocation } from '../../lib/appNavLocationStore.js'
import { lazy, Suspense, useState, useEffect, useLayoutEffect, useCallback, useMemo, useReducer, useRef } from 'react'
import { flushSync } from 'react-dom'
import { useQueries, useQuery, useQueryClient } from '@tanstack/react-query'
import { CollapseSm } from '@openai/apps-sdk-ui/components/Icon'
import {
  AppsNavIcon,
  NewChatNavIcon,
  ProjectsNavIcon,
  SettingsNavIcon,
} from '../navigationIcons.js'
import SafeModeNote from '../AppExtras/SafeModeNote.jsx'
import Drawer from '../Drawer/Drawer.jsx'
import UpdateWaitingDot from '../Drawer/UpdateWaitingDot.jsx'
import { refreshUninstalledForSystemEvent } from '../Drawer/uninstalledAppsEvents.js'
import {
  copyChatSettings as copyNewChatSettings,
  withCopiedSettings,
  startChatFromCommand as startNewChatFromCommand,
} from './newChatCommand.js'
import NotificationCenter from '../NotificationBell/NotificationCenter.jsx'
import {
  api, apiFetch, chatPath, jsonOrThrow, probeDeletion, clearAppRuntimeData,
  invalidateShellListCache, remoteProjectId, remoteProjectInvite,
} from '../../api/client.js'
import usePushSubscription from '../../hooks/usePushSubscription.js'
import useNativePush from '../../hooks/useNativePush.js'
import useNavigation, { deepLink, recoveringFromCrash } from '../../hooks/useNavigation.js'
import useLatch from '../../hooks/useLatch.js'
import { makeAppChatController } from '../../lib/appChatControl.js'
import { subscribeShellLaunchTargets } from '../../lib/shellLaunchTargets.js'
import { requestChatQuestionReveal } from '../../lib/chatQuestionReveal.js'
import { requestedSettingsSection, settingsFocusRequest, settingsSectionOrNull } from '../../lib/settingsSections.js'
import { recordClientError } from '../../lib/errorLog.js'
import { setChatCompacting } from '../ChatView/chatCompactionStore.js'
import useSystemEventStream from '../../hooks/useSystemEventStream.js'
import { useManagedAppEvents } from '../../hooks/useManagedAppEvents.js'
import useTheme from '../../hooks/useTheme.js'
import useProviderAuthStatus from '../../hooks/useProviderAuthStatus.js'
import useUpdateNeedsOwner from '../../hooks/useUpdateNeedsOwner.js'
import {
  useReachabilityPhase,
  useDeliveryReady,
  useRecoveryGeneration,
} from '../../hooks/useOnlineStatus.js'
import useRestartPending from '../../hooks/useRestartPending.js'
import useDelayedConnectionNotice from '../../hooks/useDelayedConnectionNotice.js'
import useOutboxDrain from '../../hooks/useOutboxDrain.js'
import { useLocationBoot } from '../../hooks/useLocationTracking.js'
import { ReachabilityPhase, requireDeliveryReady, setRestartPending, verifyConnectivity } from '../../lib/connectivityStore.js'
import {
  notificationQueries,
  appQueries,
  appSourceQueries,
  chatAppArtifactQueries,
  chatMessagesQueryKey,
  chatQueries,
  modelQueries,
  ownerQueries,
  platformAutoUpdateQueries,
  projectQueries,
  settingsQueries,
  WaitingPaymentsPushedContext,
} from '../../hooks/queries.js'
import { consumeProjectCopyRequest, clearProjectCopyRequest } from '../../lib/projectCopyLink.js'
import { waitingPaymentNotice } from '../../lib/creditsPayment.js'
import { defaultProjectName } from '../Projects/ProjectTypeIcon.jsx'
import { buildEventProjectId, isArtifactBuildEvent, resultDisplayName } from '../../lib/projectArtifacts.js'
import { settleTabRequest } from '../../lib/projectOpenTabs.js'
import { liveProjectChat, projectChatTabLabel } from '../../lib/projectChats.js'
import { guestChatsQuery } from '../../lib/projectGuestChats.js'
import { receivedInvitesQuery, remoteProjectsById } from '../../lib/receivedProjectInvites.js'
import { ownAgentPicks } from '../../lib/ownAgentPicks.js'
import { RECEIVED_CHATS_KEY, receivedChatRows, receivedChatsQuery, receivedChatTitle } from '../../lib/receivedChats.js'
import { refreshProjectKnowledge, refreshProjectTopics } from '../../lib/projectRefresh.js'
import {
  appSourceProjectId,
  linkedProjectAppId,
  parseAppSourceProjectId,
} from '../../lib/appSourceProject.js'
import {
  immersiveModeForFrame,
  immersiveReducer,
  immersiveRequestFor,
  isImmersiveActive,
} from '../../lib/immersive.js'
import { invalidateChatChangesQueries } from '../ChatView/chatChangesQueries.js'
import { creationAppsFrom, creationAppsKey } from '../ChatView/chatArtifacts.js'
import {
  invalidateChatActivityForSystemEvent,
} from '../ChatView/chatActivityQueries.js'
import {
  clearAppFrameStorage,
  clearCachedAppToken,
  migrateLegacyAppFrameStorage,
} from '../../lib/appFrameStorage.js'
import * as tabModel from './tabModel.js'
import * as paneModel from './paneModel.js'
import { releaseFocusFromHiddenAppFrame } from './appFrameFocus.js'
import {
  attentionForRequest,
  resolveWorkspaceRequests,
  workspaceRequestFromSystemEvent,
  workspaceRequestsForBuiltApps,
  ACTIVATE_FOREGROUND,
} from './workspacePlacement.js'
import { appCrashReportDraft, appReportChatId } from '../../lib/appRecovery.js'
import {
  acknowledgeAppActivity,
  appAttentionIds,
  freshChatBuiltApps,
  freshAppIds,
  applyAppActivityEvent,
  applyAppActivitySeenEvent,
  reconcileSeenAppActivity,
  rememberSeenAppActivity,
  withAppActivitySeen,
  withAppsFlagged,
  withoutAppFlagged,
} from './newAppAttention.js'
import {
  acknowledgeChatFailure,
  failedChatIds,
  withChatFailureSeen,
} from './chatFailureAttention.js'
import {
  addCreatedChatToList,
  cachedDetailHoldsMessages,
  cachedDetailShowsBlank,
  clearNewChatIntent,
  createdChatDetailCache,
  currentReusableEmptyChat,
  failedNewChatPresentation,
  mergeChatListWithCreatedGuards,
  newChatIsAllocating,
  newChatPresentationIsCurrent,
  nextNewChatIntent,
  readNewChatIntent,
  reconcileCreatedChatGuard,
  reconcileNewChatIntentCreate,
  rememberCreatedChat,
  resolveNewChatIntentId,
  resumableNewChatIntent,
  resumedNewChatPresentation,
  reusableChatDetailVerdict,
  reusableProjectChatDetailVerdict,
  reusableProjectEmptyChat,
  shouldRetryNewChatAllocation,
  stageVerifiedNewChatHandoff,
  startingChatReusesBlank,
  withNewChatChoice,
  writeNewChatIntent,
} from './newChatPolicy.js'
import { saveDrawerRename } from '../Drawer/drawerRename.js'
import usePinnedItemMutations from '../Drawer/usePinnedItemMutations.js'
import {
  forgetConfirmedDeletion,
  forgetConfirmedDeletionIfExists,
  rememberConfirmedDeletion,
  withoutConfirmedDeletions,
} from './confirmedDeletion.js'
import {
  chatWaitsOnOwner,
  ownerInputChangeFromEvent,
  reconcileChatRenameGuards,
  withChatOwnerActivity,
  withChatArchive,
  withPendingChatArchives,
  withChatOwnerInput,
  withChatRename,
  withChatRunState,
  withRefreshedChatRows,
} from './chatListProjection.js'
import { createChatRowRefresh } from './chatRowRefresh.js'
import {
  clearComposerDraft,
  consumeComposerHandoff,
  persistComposerDraft,
  readComposerDraft,
  readComposerDraftAsync,
  readComposerHandoff,
  stageComposerHandoff,
} from '../ChatView/composerDraft.js'
import {
  beginTouchComposerFocusLease,
  composerDraftWantsKeyboard,
  releaseComposerFocusLease,
} from './composerFocusLease.js'
import { shouldRestoreDrawerFocus, suspendDrawerComposer } from '../../lib/drawerLifecycle.js'
import { isTouchPrimary } from '../../lib/pointerPrimary.js'
import './Shell.css'
import './workspace.css'
import WorkspaceChrome from './WorkspaceChrome.jsx'
import useWorkspaceDrag from './useWorkspaceDrag.js'
import useModeController from './useModeController.js'
import useModeViewTransition, { modeViewTransitionStyle } from './useModeViewTransition.js'
import useShellChatRunLifecycle from './useShellChatRunLifecycle.js'
import * as modeMachine from './modeMachine.js'
import { undoKeyPressed, isEditableTarget } from './workspaceOnboarding.js'
import PaneChatView from './PaneChatView.jsx'
import { captureChatModePosition } from '../ChatView/scroll/policy.js'
import {
  BUILDER_CHAT_WORLD,
  FOCUSED_BUILDER_CHAT_SURFACE,
  STANDARD_CHAT_WORLD,
  deriveAppToChatCover,
  nextFileCover,
  deriveChatSurfaceLayers,
  deriveChatSurfaceOwners,
  parkedChatOwners,
  oneChatModeHandoff,
  oneChatSurfaceKey,
  standardContentSurface,
} from './chatSurfaceModel.js'
import { deriveWorkspaceVisualState } from './visualReadiness.js'
import {
  shouldFocusComposerAfterPanePointer,
  supportsDesktopPaneComposerFocus,
} from './paneChatFocus.js'
import LazySurface, { SurfaceLoading, createLaunchCoverHold } from '../ErrorBoundary/LazySurface.jsx'
import {
  deriveContentVisibility, deriveModeSnapshotPlan,
  MODE_MOTION, EMPTY_SINGLE_SURFACE_KEY, panesShareScreen, screenShareRect,
  withProjectChatsOnScreen,
} from './workspaceView.js'
import NewChatLanding from './NewChatLanding.jsx'
import {
  PaneTab, panePanelDomId, paneTabDomId, scrollStripWheel, stripKeyDown,
} from './PaneStrip.jsx'
import useAppIntentNavigation from './useAppIntentNavigation.js'
import useProjectTarget from './useProjectTarget.js'
import useRecencyMarks from './useRecencyMarks.js'
import useTabMenu from './useTabMenu.js'
import WorkspaceTabMenu from './WorkspaceTabMenu.jsx'
import { watchSidebarPeek } from './sidebarPeek.js'
import { useCustomizationPref } from '../../lib/customizationPrefs.js'
import { markWhatsNewSeen, unseenWhatsNew } from '../../lib/whatsNew.js'
import useDesktopSidebar, {
  DESKTOP_RAIL_WIDTH,
  DesktopSidebarContext,
  desktopContentWidthAfterSidebarToggle,
} from './useDesktopSidebar.js'
import useWorkspaceSession from './useWorkspaceSession.js'
import useDeferredNewChatMaterialization from './useDeferredNewChatMaterialization.js'
import useShellUpdateController from './useShellUpdateController.js'
import useVisibleAppPresence from './useVisibleAppPresence.js'
import useSharedFolderHost from './useSharedFolderHost.js'
import SharedFolderActivity from './SharedFolderActivity.jsx'
import {
  SHARED_FOLDER_ACTIVITY_EVENT,
  SHARED_FOLDER_COMMAND_EVENT,
  SHARED_FOLDER_PAUSE_EVENT,
  withSharedFolderHost,
} from '../../lib/sharedFolders/deferredHost.js'
import useAppFrameCache from './useAppFrameCache.js'
import useShellVisualViewport from './useShellVisualViewport.js'
import useShellShortcuts from '../../hooks/useShellShortcuts.js'
import { appFrameShortcutBindings } from '../../lib/keyboardShortcuts.js'
import ShellBrand from './ShellBrand.jsx'
import ScreenControlButton from './ScreenControlButton.jsx'
import { createMediaSessionOwner } from './mediaSessionOwner.js'
import { HistoryDismissProvider } from '../../hooks/useHistoryDismiss.jsx'
import { rememberRecentDestination } from '../../lib/recentSelections.js'
import { isSharedBrowserRoute, sharedBrowserRoutePath, sharedBrowserStorageForGrant } from '../../lib/sharedBrowserWorkspace.js'
import { KEYS_QUERY, useKeys } from '../SettingsView/keysQueries.js'
import { appsWaitingForKeys } from '../../lib/keyRequestPlaces.js'
import { hostEdgeSwipeBack } from '../../utils/installPlatform.js'
import { DESKTOP_DENSITY_CLASS } from '../../lib/desktopDensity.js'
import AppChatPreview, { useAppChatPreviews } from './AppChatPreview.jsx'
import { PaneHostProvider, usePaneHostRefs } from '../ui/PaneHost.jsx'

const EMPTY_LIST = Object.freeze([])
// Reconnect list reads order durable state ahead of buffered system events, so
// they need a short deadline rather than holding notifications behind a stalled request.
const SYSTEM_RECONNECT_LIST_TIMEOUT_MS = 5_000
// A list read that is merely slow (a busy server building every drawer row) would
// miss the same short bound on every retry, and the abandoned reads keep the server
// busy. Each retry doubles the bound, below the stream's 30s connect deadline.
const SYSTEM_RECONNECT_LIST_MAX_TIMEOUT_MS = 20_000
function reconnectListTimeoutMs(failedAttempts = 0) {
  return Math.min(
    SYSTEM_RECONNECT_LIST_TIMEOUT_MS * 2 ** Math.max(0, failedAttempts),
    SYSTEM_RECONNECT_LIST_MAX_TIMEOUT_MS,
  )
}
// Run/wait events arriving this close together share one scoped rows read.
const CHAT_ROW_REFRESH_BATCH_MS = 250
// Mode timing lives with the pure snapshot geometry in workspaceView.js; browser
// transition completion owns its lifetime, so Shell has no animation timers.
// Chat panes rendered before the boot destination is applied: none.
const NO_CHAT_PANE_LAYERS = Object.freeze([])
// Shown once per account, so it stays out of the main bundle.
const WalkthroughOverlay = lazy(() => import('../Walkthrough/WalkthroughOverlay.jsx'))
const SettingsView = lazy(() => import('../SettingsView/SettingsView.jsx'))
// Surfaces a chat-only launch never paints stay off the startup path: an app
// pane, the Projects launcher, and per-project workspaces. Each loads on first
// render; the service worker's precache makes later first opens local. Each
// render site wraps its surface in LazySurface, which keeps a failed download
// local to that surface and holds the launch cover while a visible one loads.
const AppCanvas = lazy(() => import('../AppCanvas/AppCanvas.jsx'))
const ProjectsDirectory = lazy(() => import('../Projects/ProjectsDirectory.jsx'))
const loadProjectWorkspace = () => import('../Projects/ProjectWorkspace.jsx')
const ProjectWorkspace = lazy(loadProjectWorkspace)
const AppSourceWorkspace = lazy(() => import('../Projects/AppSourceWorkspace.jsx'))
const FileWorkspace = lazy(() => import('./FileWorkspace.jsx'))
const ArtifactWorkspace = lazy(() => import('../Projects/ArtifactWorkspace.jsx'))
// A project that lives on another Möbius, its results and its chats.
const RemoteProject = lazy(() => import('../Projects/RemoteProject.jsx'))
const RemoteArtifact = lazy(() => import('../Projects/RemoteProject.jsx').then(module => ({ default: module.RemoteArtifact })))
const ReceivedChatPane = lazy(() => import('../ChatShare/ReceivedChatPane.jsx'))
const RemoteProjectChat = lazy(() => import('../Projects/RemoteProject.jsx').then(module => ({ default: module.RemoteProjectChat })))
const ProjectCopyImport = lazy(() => import('../Projects/ProjectCopyImport.jsx'))

// Capture the incoming fragment before navigation normalizes the URL; consume
// the tab-scoped one-shot carry if identity sign-in redirected through /shell/.
const incomingProjectCopy = (() => {
  if (isSharedBrowserRoute(window.location.pathname)) return ''
  let session
  try { session = window.sessionStorage } catch { /* fragment-only in restricted browsers */ }
  return consumeProjectCopyRequest(window.location.href, session)
})()

// How long a file may cover a chat that is still loading.
const FILE_COVER_CAP_MS = 1200

export default function Shell({ onInitialVisualReady, sharedBrowserAccess = null }) {
  // Desktop density (whole-pixel 0.9 sizes from 1024px) belongs to the shell
  // window only; login, embedded chats and standalone pages stay native. The
  // class is set during the first render (idempotent) so children that
  // measure in their own layout effects already see the shell's density.
  if (typeof document !== 'undefined') document.documentElement.classList.add(DESKTOP_DENSITY_CLASS)
  useLayoutEffect(() => {
    const root = document.documentElement
    root.classList.add(DESKTOP_DENSITY_CLASS)
    return () => root.classList.remove(DESKTOP_DENSITY_CLASS)
  }, [])
  const sharedGrantId = sharedBrowserAccess?.grant.id
  const isSharedBrowserAccess = Boolean(sharedBrowserAccess)
  const sharedWorkspaceStorage = useMemo(() => sharedGrantId
    ? sharedBrowserStorageForGrant(sharedGrantId)
    : null, [sharedGrantId])
  const workspaceStorage = isSharedBrowserAccess ? sharedWorkspaceStorage : ownerStore()
  const tabStorage = isSharedBrowserAccess ? sharedWorkspaceStorage : sessionStore()
  const [projectCopyUrl, setProjectCopyUrl] = useState(incomingProjectCopy)
  function closeProjectCopy() {
    setProjectCopyUrl('')
    window.history.replaceState(window.history.state, '', clearProjectCopyRequest(window.location.href))
  }
  function acceptProjectCopy(project) {
    projectsRef.current = [project, ...projectsRef.current.filter(row => String(row.id) !== String(project.id))]
    queryClient.setQueryData(projectQueries.keys.all, projectsRef.current)
    closeProjectCopy()
    openProject(project)
  }

  const {
    desktop: desktopSidebarMode,
    open: desktopSidebarOpen,
    setOpen: setDesktopSidebarOpen,
    followPref: followDesktopSidebarPref,
    width: desktopSidebarWidth,
    setWidth: setDesktopSidebarWidth,
  } = useDesktopSidebar(workspaceStorage)

  const {
    workspace,
    workspaceStateRef,
    dispatchWorkspace,
    blobValid,
    replaceImplicitBootTab,
    dragActiveRef,
    onWorkspaceTransitionRef,
    requestEmptySingleNewChatRef,
    focusedPaneViewId,
    focusedPaneViewIdRef,
    setFocusedPaneViewId,
    toggleFocusedPaneView,
    contentElRef,
    contentRect,
    contentRectRef,
    primeContentRect,
    syncContentRect,
    workspaceMode,
    baseProjection,
    projection,
    visiblePaneIds,
    persistWorkspaceSnapshot,
  } = useWorkspaceSession({
    storage: workspaceStorage,
    recoveringFromCrash,
  })
  // Back/Forward can reserve a draft's mobile writing session before the
  // outgoing surface becomes inert. The callback is filled after the shared
  // composer handoff exists below.
  const beforeRestoreRouteRef = useRef(null)
  const openEmptyChatHomeRef = useRef(null)
  const beforeDrawerOpenRef = useRef(null)

  const {
    initialNav,
    activeView,
    activeAppId,
    activeChatId,
    activeProjectId,
    activeFilePath,
    activeArtifactRef,
    activeRemoteChatRef,
    bootRouteApplied,
    drawerOpen, drawerOpening, settingsOverlayOpen, settingsOpenRaw, openDrawer, closeDrawer,
    navTo, recordChatNavigation, navigateBackward, navigateForward,
    tabRevealRevision, applyModeDestination, dismissSettings,
    backFiredRef, drawerPushedRef, navStackRef, navigationEpochRef,
    activeViewRef, activeChatIdRef,
    drawerOpenRef,
    appNavPush, appNavPop, appNavReset, appNavForwardResult,
    retireAppHistory, tombstoneRoute,
    openHistoryDismiss, closeHistoryDismiss, unregisterHistoryDismiss,
  } = useNavigation({
    workspace,
    workspaceStateRef,
    dispatchWorkspace,
    visiblePaneIds,
    blobValid,
    replaceImplicitBootTab,
    dragActiveRef,
    openEmptyChatHomeRef,
    beforeRestoreRouteRef,
    beforeDrawerOpenRef,
    navigationStorage: workspaceStorage,
    routePath: sharedBrowserAccess ? sharedBrowserRoutePath() : '/shell/',
  })

  // Navigation owns the search MRU so drawer, history, deep-link, and search
  // activations all contribute the same current destination.
  useEffect(() => {
    if (isSharedBrowserAccess) return
    rememberRecentDestination({
      view: activeView,
      chatId: activeChatId,
      appId: activeAppId,
    })
  }, [activeAppId, activeChatId, activeView, isSharedBrowserAccess])

  // A mobile drawer is a history-backed virtual route. A desktop sidebar is a
  // saved layout preference. Keep those state machines separate: while a mobile
  // sentinel is being consumed after a resize, the UI remains modal and inert;
  // only once it closes does the desktop layout become interactive.
  const persistentDrawer = desktopSidebarMode && !drawerOpen
  const drawerModeTransitioning = desktopSidebarMode && drawerOpen
  // Settings → Customization sidebar choice (customizationPrefs.js). "hidden"
  // drops the closed rail for a slim edge handle; "auto" also slides the
  // sidebar over the content while the pointer is at the left edge (a peek:
  // nothing is reserved, so panes never reflow).
  const sidebarPref = useCustomizationPref('sidebar')
  const railless = sidebarPref === 'hidden' || sidebarPref === 'auto'
  const [sidebarPeek, setSidebarPeek] = useState(false)
  const railHidden = persistentDrawer && !desktopSidebarOpen && railless
  const peekActive = railHidden && sidebarPref === 'auto' && sidebarPeek
  const navigationOpen = persistentDrawer ? (desktopSidebarOpen || peekActive) : drawerOpen
  const modalDrawerOpen = !persistentDrawer && drawerOpen
  const [appsDirectoryHost, setAppsDirectoryHost] = useState(null)
  // A project in front is its own workspace: it covers the content area and
  // the Möbius tab strips (it shows only its own tabs), and on desktop its own
  // sidebar takes the place of the Möbius sidebar and rail. The pane tree, the
  // tabs and the saved sidebar preference are untouched, so leaving the
  // project returns to the same workspace.
  const projectOpen = activeView === 'project' && !parseAppSourceProjectId(activeProjectId)
  const projectFocus = persistentDrawer && projectOpen
  // On a phone the project's own bar replaces the Möbius bar.
  const projectPhone = projectOpen && !desktopSidebarMode
  // This is the single semantic owner of reserved desktop navigation space.
  // Both the root class and the content-geometry transaction below read it.
  const desktopSidebarReserved = persistentDrawer && desktopSidebarOpen && !projectFocus
  // Live mirrors for async project cleanup (closeRemovedProject).
  const activeProjectIdRef = useRef(activeProjectId)
  activeProjectIdRef.current = activeProjectId
  const activeArtifactRefRef = useRef(activeArtifactRef)
  activeArtifactRefRef.current = activeArtifactRef
  const activeRemoteChatRefRef = useRef(activeRemoteChatRef)
  activeRemoteChatRefRef.current = activeRemoteChatRef
  const primeDesktopSidebarContentRect = useCallback((nextReserved) => {
    const el = contentElRef.current
    if (!el) return
    const w = desktopContentWidthAfterSidebarToggle(el.clientWidth, {
      currentReserved: desktopSidebarReserved,
      nextReserved,
      sidebarWidth: desktopSidebarWidth,
      railWidth: railless ? 0 : DESKTOP_RAIL_WIDTH,
    })
    const h = Math.round(el.clientHeight)
    primeContentRect({ w, h })
  }, [desktopSidebarReserved, desktopSidebarWidth, primeContentRect, railless])
  // A new sidebar choice (saved or previewed) folds the sidebar away, or for
  // "shown" brings back the remembered open/closed state; it never writes it.
  // A preview is told apart from a saved choice, so Cancel can restore the
  // open/closed state from before the preview (useDesktopSidebar).
  const savedSidebarPref = useCustomizationPref('sidebar', { committed: true })
  const sidebarPrefRef = useRef(sidebarPref)
  useEffect(() => {
    if (sidebarPrefRef.current !== sidebarPref) setSidebarPeek(false)
    sidebarPrefRef.current = sidebarPref
    followDesktopSidebarPref(sidebarPref, savedSidebarPref)
  }, [sidebarPref, savedSidebarPref, followDesktopSidebarPref])
  // The peek closes when the pointer leaves it (at its own boundary, so an app
  // frame cannot keep it open), on a press outside it, Escape, or focus moving
  // into a frame (sidebarPeek.js).
  useEffect(() => (peekActive ? watchSidebarPeek(() => setSidebarPeek(false)) : undefined), [peekActive])
  const closeDrawerRef = useRef(closeDrawer)
  closeDrawerRef.current = closeDrawer
  useEffect(() => {
    if (desktopSidebarMode && drawerOpen) {
      closeDrawerRef.current({ preserveModalUntilTraversal: true })
    }
  }, [desktopSidebarMode, drawerOpen])

  const brandButtonRef = useRef(null)
  const immersiveExitRef = useRef(null)
  const previousPersistentDrawerRef = useRef(persistentDrawer)
  useLayoutEffect(() => {
    const wasPersistent = previousPersistentDrawerRef.current
    previousPersistentDrawerRef.current = persistentDrawer
    const focused = document.activeElement
    const drawer = document.getElementById('navigation-drawer')
    if (!drawer?.contains(focused)) return
    if ((persistentDrawer && !navigationOpen) || (wasPersistent && !persistentDrawer)) {
      brandButtonRef.current?.focus()
    }
  }, [navigationOpen, persistentDrawer])

  // The COMMITTED-mode-gated overlay flag from the nav adapter — the DERIVATION
  // INPUT to deriveContentVisibility only (finding F3). It counts the takeover
  // wherever the COMMITTED world is single; deriveContentVisibility re-gates it by
  // the EFFECTIVE mode and returns `settingsOverlay`, which every PAINT gate reads.
  // The render never uses `activeView === 'settings'` for pane suppression (that
  // would hide every pane behind a builder Settings tab — the named risk).
  const settingsActive = settingsOverlayOpen
  // Builder mode is the tiled 'panes' view-mode. The logo itself is the
  // persistent mode indicator and gesture surface;
  // there is deliberately no separate header control.
  // Durable mode and drag-preview stay in the small mode reducer. The visual
  // Standard ↔ Builder scene belongs independently to the browser transition.
  const shellRootRef = useRef(null)
  useShellVisualViewport(shellRootRef)
  const mode = useModeController({
    committedMode: workspace.viewMode,
  })
  const modeView = useModeViewTransition({
    rootRef: shellRootRef,
    durationMs: MODE_MOTION.slideMs,
  })
  const modeState = mode.state
  // Keep the focused presentation through a Builder -> Standard scene so the
  // captured old world is exactly what the user saw. Once the scene idles,
  // discard it; Standard mode has no pane-focus presentation to restore.
  useEffect(() => {
    if (workspace.viewMode === 'single' && !modeView.active && !modeState.transition
        && focusedPaneViewIdRef.current != null) {
      setFocusedPaneViewId(null)
    }
  }, [workspace.viewMode, modeView.active, modeState.transition, setFocusedPaneViewId])

  // Builder mode = the committed 'panes' world. It flips synchronously with the
  // toggle, matching the gesture's own spring/snap.
  const builderModeActive = modeMachine.builderModeActive(modeState)
  // Drag-preview alone may project the tiled world before it is committed.
  const effectiveViewMode = modeMachine.effectiveViewMode(modeState)
  // The final React world is already committed during this window; only browser
  // snapshots move. Shield that settled DOM until the scene transaction ends.
  const modeBeatActive = !!modeView.active
  // The logo spring-back window on ShellBrand while an animated beat is live
  // (round 4 item 1): the mark holds .84 through the beat and releases over the
  // terminal logoReleaseMs so its first full-size frame lands at completion. `both`
  // fill on the CSS keyframe holds .84 through the release DELAY. The twist rides
  // --mode-total so rotation, panes, and logo settle together. A short plan clamps
  // the release to the whole beat. Null (no vars) when idle.
  const brandBeatStyle = useMemo(() => {
    const visualBeat = modeView.active
    if (!visualBeat) return null
    const total = visualBeat.totalMs
    const release = Math.min(MODE_MOTION.logoReleaseMs, total)
    return {
      '--mode-total': `${total}ms`,
      '--logo-release-ms': `${release}ms`,
      '--logo-release-delay': `${Math.max(0, total - MODE_MOTION.logoReleaseMs)}ms`,
    }
  }, [modeView.active])
  const shellRootStyle = useMemo(() => ({
    '--desktop-sidebar-width': `${desktopSidebarWidth}px`,
    '--shell-tabstrip-height': `${paneModel.stripH()}px`,
    // desktopSidebarMode tracks the density breakpoint, so the strip height
    // follows a window resized across it.
  }), [desktopSidebarWidth, desktopSidebarMode])
  // Immersive mode (moebius:immersive, .pm/128). One state value holds each
  // app's requested mode; the active app's is APPLIED — bar hidden, canvas
  // full-viewport — only while that app is the active canvas of the FOCUSED
  // pane, so switching to chat/settings/another app restores chrome
  // automatically. A compact-menu request stays for the app's next visit; the
  // others are asked for again. The request reaches us through AppCanvas, which
  // verifies the message's event.source against its own iframe before
  // forwarding — the ACTIVE-iframe-only guarantee lives there. Declared here
  // (before the content-visibility derivation) so immersive can solo its pane
  // over the whole workspace (§4/§9). Full contract: lib/immersive.js.
  const [immersiveRequests, dispatchImmersive] = useReducer(immersiveReducer, {})
  const immersiveRequest = immersiveRequestFor(immersiveRequests, activeAppId)
  const immersiveAppId = immersiveRequest?.appId ?? null
  const immersiveMode = immersiveRequest?.mode ?? 'full'
  const [nowPlaying, setNowPlaying] = useState(null)
  const mediaSessionOwnerRef = useRef(null)
  if (!mediaSessionOwnerRef.current) {
    mediaSessionOwnerRef.current = createMediaSessionOwner(setNowPlaying)
  }
  const handleMediaSession = useCallback((appId, event, sendControl) => {
    mediaSessionOwnerRef.current.receive(appId, event, sendControl)
  }, [])
  const handleNowPlayingControl = useCallback((action) => {
    mediaSessionOwnerRef.current.control(action)
  }, [])
  // Stable identity — AppCanvas's message-listener effect depends on it.
  const handleImmersive = useCallback((appId, value, mode) => {
    dispatchImmersive({ type: 'request', appId, value, mode })
  }, [])
  // Immersive is a temporary overlay lease, independent of the durable builder /
  // single worlds. A verified request from the focused app may therefore solo
  // that app over EITHER world once it has the screen to itself (never while
  // side-by-side panes share it); clearing the lease reveals the exact world below
  // without changing its workspace mode, pane tree, tabs, or single-screen slot.
  // Settings keeps its builder invariant because isImmersiveActive additionally
  // requires the active shell view to be the requesting canvas, and AppCanvas
  // forwards live requests only from its focused active frame.
  // The share decision reads its layout mode from a box immersive cannot grow
  // (screenShareRect); the live workspaceMode would loop at a phone split.
  const immersiveShareLatchRef = useRef({ applied: false, rect: contentRect })
  const shareRect = screenShareRect(immersiveShareLatchRef.current, contentRect)
  const immersiveConditions = (mode) => ({
    compactMenuViewportWidth: desktopSidebarMode || isSharedBrowserAccess ? 0 : contentRect.w,
    sharesScreen: panesShareScreen({
      viewMode: effectiveViewMode, projection,
      layoutMode: paneModel.modeForRect(shareRect),
      immersiveMode: mode,
    }),
  })
  const immersiveActive = isImmersiveActive(
    immersiveRequest, activeView, activeAppId, immersiveConditions(immersiveMode),
  )
  const immersiveMenuActive = immersiveActive && immersiveMode === 'menu'
  const immersiveHidesDrawer = immersiveActive && !immersiveMenuActive
  useLayoutEffect(() => {
    immersiveShareLatchRef.current = { applied: immersiveActive, rect: shareRect }
  }, [immersiveActive, shareRect])
  useLayoutEffect(() => {
    if (!immersiveHidesDrawer) return
    const drawer = document.getElementById('navigation-drawer')
    if (drawer?.contains(document.activeElement)) immersiveExitRef.current?.focus()
  }, [immersiveHidesDrawer])
  // Immersive hides the drawer panel (Shell.css), so a modal drawer cannot stay
  // logically open underneath it: its dimming, tap-blocking scrim would cover
  // the app with nothing visible to dismiss. This happens when an app claims
  // immersive while the owner has the drawer open (e.g. during a game's load).
  useLayoutEffect(() => {
    if (immersiveHidesDrawer && modalDrawerOpen) closeDrawerRef.current()
  }, [immersiveHidesDrawer, modalDrawerOpen])
  // The single derivation of what content the render paints and where (design
  // §2/§4/§5). Pure + memoized so the immersive-solo and Settings-overlay
  // branches are unit-tested in workspaceView.test.js, and so one commit flips
  // every dependent flag together.
  const contentVisibility = useMemo(
    () => deriveContentVisibility({
      workspace, projection, settingsOverlayOpen: settingsActive,
      immersiveActive, immersiveAppId,
      viewMode: effectiveViewMode, // 'panes' during a single-mode drag preview
      focusedPaneView: focusedPaneViewId != null,
    }),
    [workspace, projection, settingsActive, immersiveActive, immersiveAppId,
      effectiveViewMode, focusedPaneViewId],
  )
  const {
    multiPane, single, focusedActiveKey, fullBleedKey,
    visibleAppIds, visibleChatIds: layoutVisibleChatIds,
  } = contentVisibility
  // projectId -> the chat that project shows in front while it is visible.
  const [projectChatsOnScreen, setProjectChatsOnScreen] = useState(() => new Map())
  const reportProjectChatOnScreen = useCallback((projectId, chatId) => {
    const key = String(projectId)
    setProjectChatsOnScreen(current => {
      if ((current.get(key) ?? null) === (chatId ?? null)) return current
      const next = new Map(current)
      if (chatId == null) next.delete(key)
      else next.set(key, String(chatId))
      return next
    })
  }, [])
  // Every chat on screen, a project's chat tab included.
  const visibleChatIds = useMemo(
    () => withProjectChatsOnScreen(layoutVisibleChatIds, projectChatsOnScreen.values()),
    [layoutVisibleChatIds, projectChatsOnScreen],
  )
  // Cached app frames stay mounted, and browsers keep keyboard focus in an
  // outgoing iframe even after its shell wrapper becomes hidden. Release only
  // that stale cross-document focus owner; visible companion panes and ordinary
  // shell controls retain focus exactly where the owner left it.
  useLayoutEffect(() => {
    releaseFocusFromHiddenAppFrame({ focusTarget: contentElRef.current })
  })
  // ChatView keeps its transcript hidden during the first scroll/stream
  // settlement frame. Chat-to-chat transitions retain the old ChatView's
  // geometry; an app has no ChatView to retain, so keep its wrapper until the
  // destination reports display-ready. CSS replaces either outgoing surface's
  // pixels with one neutral Opening-chat frame immediately.
  const standardSurface = useMemo(
    () => standardContentSurface({ single, fullBleedKey }),
    [fullBleedKey, single],
  )
  const lastStandardSurfaceRef = useRef(null)
  // Last chat that reached a stable painted frame on each presentation surface.
  // Physical pane ids own ordinary Builder handoffs; one synthetic surface owns
  // focused Builder presentation across pane changes. The map advances only from
  // the incoming ChatView's layout-ready callback, so rapid A -> B -> C
  // navigation keeps A painted and replaces only staging B.
  const [presentedChatBySurface, setPresentedChatBySurface] = useState(() => new Map())
  const presentedChatBySurfaceRef = useRef(presentedChatBySurface)
  presentedChatBySurfaceRef.current = presentedChatBySurface
  const appToChatCoverRef = useRef(null)
  const [appToChatCover, setAppToChatCover] = useState(null)
  useLayoutEffect(() => {
    const next = deriveAppToChatCover(
      lastStandardSurfaceRef.current,
      standardSurface,
      appToChatCoverRef.current,
      presentedChatBySurfaceRef.current.get(String(paneModel.SINGLE_SLOT_PANE)),
    )
    lastStandardSurfaceRef.current = standardSurface
    const current = appToChatCoverRef.current
    if (String(current?.appId ?? '') === String(next?.appId ?? '')
        && String(current?.chatId ?? '') === String(next?.chatId ?? '')) return
    appToChatCoverRef.current = next
    setAppToChatCover(next)
  }, [standardSurface])
  // Derived while rendering, so the outgoing file is never unmounted in between.
  const [fileExit, setFileExit] = useState({ key: fullBleedKey, cover: null })
  const currentFileExit = nextFileCover(fileExit, fullBleedKey)
  if (currentFileExit !== fileExit) setFileExit(currentFileExit)
  const fileCover = currentFileExit.cover
  const releaseFileCover = useCallback(chatId => setFileExit(current => (
    current.cover?.phase === 'held' && current.cover.chatId === String(chatId)
      ? { ...current, cover: { ...current.cover, phase: 'leaving' } } : current
  )), [])
  useEffect(() => {
    if (fileCover?.phase !== 'held') return undefined
    // A chat that is slow to load shows its own loading state instead.
    const timer = setTimeout(() => releaseFileCover(fileCover.chatId), FILE_COVER_CAP_MS)
    return () => clearTimeout(timer)
  }, [fileCover, releaseFileCover])
  // The EFFECTIVE-mode-gated Settings takeover flag (finding F3): true only when the
  // takeover actually PAINTS — false in builder AND during a single-mode drag
  // preview (effectiveViewMode 'panes'). Every PAINT gate below reads
  // THIS, not the committed-gated `settingsActive` (which is only the derivation
  // INPUT now), so those transient windows paint the tiled world with Settings
  // suspended exactly as the derived flags assume. MOUNT keys off `settingsOpenRaw`.
  const settingsOverlay = contentVisibility.settingsOverlay
  const workspaceChromeActive = contentVisibility.chromeActive
  // (v2: multiPaneRef / visibleLeavesRef are gone — handleToggleViewMode now builds
  // the whole latched plan from the live projection via deriveModeSnapshotPlan, and
  // the undo path reads sceneInputsRef, so no stale-closure ref latch is needed here.)
  const chatPanesVisible = contentVisibility.chatPanesVisible
  // navTo is a per-render function; stable callbacks (handleAppError, passed to
  // AppCanvas's []-dep message listener) reach the latest one through this ref
  // so their identity never churns and the listener never re-registers.
  const navToRef = useRef(navTo)
  navToRef.current = navTo
  // Stable shell callbacks reach the current per-render navigator through this
  // ref; useAppIntentNavigation owns the pane-aware app doorway used by chats.
  const handleNowPlayingOpen = useCallback((appId) => {
    navToRef.current('canvas', { appId })
  }, [])
  // Reconcile in-memory route hints after every workspace transition (design
  // §5.1.3). navStackRef is stable, so recreating this closure each render is
  // behaviourally identical. reconcileRoutePanes points each hint at the pane
  // that now holds its item (a cross-pane move follows its tab even when the
  // source pane survived) and degrades a dead-pane hint to the structural
  // sibling the collapse chose — NOT global focus, since a background split can
  // be removed while focus is elsewhere. Physical history hints self-correct at
  // restore time (OPEN_TAB dedups an open item to its true pane).
  onWorkspaceTransitionRef.current = (prevWs, nextWs) => {
    if (prevWs.viewMode !== nextWs.viewMode) {
      mode.syncCommitted(nextWs.viewMode)
    }
    navStackRef.current = paneModel.reconcileRoutePanes(navStackRef.current, prevWs, nextWs)
  }

  const { loadTheme } = useTheme()
  const queryClient = useQueryClient()
  // Before the list queries below mount: the system stream's open barrier is
  // their live read (see reconcileSystemStateOnOpen).
  useState(() => letSystemStreamOwnListRefresh(queryClient, [appQueries, chatQueries]))
  useRecencyMarks({ activeView, activeAppId, activeProjectId, activeArtifactRef, queryClient })
  const notificationCenterActionsRef = useRef(null)
  const reconcileNotifications = useCallback(() => {
    notificationCenterActionsRef.current?.reconcile()
  }, [])
  const onNotificationCreated = useCallback(() => {
    notificationCenterActionsRef.current?.onCreated()
  }, [])
  // Confirmed writes outrank offline-capable list reads. These session-scoped
  // tombstones filter every query completion (including an in-flight,
  // pre-delete NetworkFirst fallback) until a recovery succeeds.
  const deletedChatIdsRef = useRef(new Set())
  const deletedAppIdsRef = useRef(new Set())
  // Highest acknowledged version per app lifetime. Retain old lifetimes for
  // this mounted session so delayed receipts/events cannot cross ID reuse.
  const appActivitySeenThroughRef = useRef(new Map())
  const reconcileApps = useCallback(
    rows => reconcileSeenAppActivity(
      withoutConfirmedDeletions(rows, deletedAppIdsRef.current),
      appActivitySeenThroughRef.current,
    ),
    [],
  )
  const appsQuery = appQueries.list.useQuery({ reconcile: reconcileApps })
  const projectsQuery = projectQueries.list.useQuery()
  const projectTemplatesQuery = projectQueries.templates.useQuery()
  // Create responses are authoritative even when the next NetworkFirst list
  // request has to fall back to a just-stale service-worker copy. Reconcile at
  // the query function boundary so the protected row never disappears from
  // cache/render between fetch settlement and an after-the-fact patch.
  const recentlyCreatedChatsRef = useRef(new Map())
  // A committed rename event can overtake a list request that began before the
  // commit. Keep that exact row revision until a list read confirms it, just as
  // newly-created rows stay protected from an older in-flight snapshot.
  const chatRenameGuardsRef = useRef(new Map())
  const archiveActionsRef = useRef(new Map())
  const archiveRequestsRef = useRef(new Map())
  const reconcileCreatedChats = useCallback(
    rows => withPendingChatArchives(
      withoutConfirmedDeletions(
        reconcileChatRenameGuards(
          mergeChatListWithCreatedGuards(rows, recentlyCreatedChatsRef.current),
          chatRenameGuardsRef.current,
        ),
        deletedChatIdsRef.current,
      ),
      archiveActionsRef.current,
    ),
    [],
  )
  const chatsQuery = chatQueries.list.useQuery({
    reconcile: reconcileCreatedChats,
  })
  const chatListPaging = chatQueries.list.usePaging()
  const loadMoreChats = useCallback(
    segment => chatQueries.list.loadMore(queryClient, segment, {
      reconcile: reconcileCreatedChats,
    }),
    [queryClient, reconcileCreatedChats],
  )
  const apps = appsQuery.data ?? EMPTY_LIST
  useEffect(() => {
    for (const app of apps) migrateLegacyAppFrameStorage(app.id, app.slug)
  }, [apps])
  // Apps that list their creations in a chat's menu. Keyed by declaration so
  // an apps refetch does not hand every chat pane a new array.
  const creationAppsSignature = creationAppsKey(creationAppsFrom(apps))
  // eslint-disable-next-line react-hooks/exhaustive-deps
  const creationApps = useMemo(() => creationAppsFrom(apps), [creationAppsSignature])
  const projects = projectsQuery.data ?? EMPTY_LIST
  const projectTemplates = projectTemplatesQuery.data ?? EMPTY_LIST
  const chats = chatsQuery.data ?? EMPTY_LIST
  const appsStatus = apps.length > 0 || appsQuery.isSuccess
    ? 'success'
    : (appsQuery.isError ? 'error' : 'loading')
  const chatsStatus = chats.length > 0 || chatsQuery.isSuccess
    ? 'success'
    : (chatsQuery.isError ? 'error' : 'loading')
  const projectsStatus = projects.length > 0 || projectsQuery.isSuccess
    ? 'success'
    : (projectsQuery.isError ? 'error' : 'loading')
  // Warm the model registry as soon as a chat is open so the composer's
  // model picker is instant on the first '+'. The /api/models fetch
  // otherwise runs cold on the first picker open (it's 5-min cached after
  // that); this just moves that one fetch to chat-open time, in the
  // background. Shares the cache key, so the picker's own useQuery reuses it.
  modelQueries.registry.useQuery({ enabled: !!activeChatId })
  modelQueries.prefs.useQuery({ enabled: !!activeChatId })

  const [appIntents, setAppIntents] = useState({})
  const [settingsFocusTarget, setSettingsFocusTarget] = useState(() =>
    settingsFocusRequest(initialNav.section, { page: initialNav.page }))
  // Settings stays mounted across workspace transitions. An explicit shell
  // apply can therefore complete a platform-conflict repair without remounting
  // Settings; this token lets that live instance re-read authoritative status
  // even when a multi-pane workspace deliberately defers the full-page reload.
  const [settingsRefreshToken, setSettingsRefreshToken] = useState(0)
  const notifyShell = useCallback((message, options) => {
    notificationCenterActionsRef.current?.addNotice(message, options)
  }, [])
  const pins = usePinnedItemMutations({ chats, apps, projects, onNotice: notifyShell })
  const handleAppIntentDelivered = useCallback((appId, delivered) => {
    setAppIntents((prev) => {
      const key = String(appId)
      if (!prev[key] || prev[key].nonce !== delivered?.nonce) return prev
      const next = { ...prev }
      delete next[key]
      return next
    })
  }, [])
  const [composerRequest, setComposerRequest] = useState(null)
  const composerRequestRef = useRef(null)
  const composerRequestTokenRef = useRef(0)
  const composerFocusLeaseRef = useRef(null)
  const composerFocusLeaseDraftIdRef = useRef(null)
  const composerFocusLeaseDirtyRef = useRef(false)
  const newChatIntentLoadedRef = useRef(false)
  const newChatIntentRef = useRef(null)
  if (!newChatIntentLoadedRef.current) {
    newChatIntentLoadedRef.current = true
    newChatIntentRef.current = readNewChatIntent()
  }
  // One creation session owns the client id until allocation finishes, even
  // while another route is visible. Its presentation hints only authorize
  // focus/navigation; leaving that presentation must not erase row ownership.
  // The tiny focus lease carries mobile activation, never user text.
  //
  // A reload forgets the session but not the intent. An id still allocating or
  // failed was never created, so its session comes back: a 404 for it stays
  // "not created yet", and its creation is retried once below, with the same
  // id, when its chat is open. A materialized intent was created; a 404 for it
  // really is deletion.
  const [newChatPresentation, setNewChatPresentation] = useState(() => {
    const intent = newChatIntentRef.current
    if (!intent || intent.status === 'materialized') return null
    const ws = workspaceStateRef.current.ws
    const paneKey = `chat:${intent.chatId}`
    const panes = ws.viewMode === 'panes'
    return {
      token: 1,
      chatId: intent.chatId,
      materialized: false,
      chatInfo: null,
      choice: intent.choice ?? null,
      failure: null,
      failedAtRecoveryGeneration: null,
      submitted: readComposerHandoff(intent.chatId).autoSendDraft != null,
      leaseOwner: {},
      viewMode: ws.viewMode,
      paneId: panes ? (paneModel.paneOf(ws, paneKey)?.id ?? null) : null,
      paneActiveKey: panes ? paneKey : null,
    }
  })
  const newChatPresentationRef = useRef(newChatPresentation)
  const newChatPresentationSeqRef = useRef(newChatPresentation ? 1 : 0)
  const restoredNewChatRetryRef = useRef(newChatPresentation)
  const newChatAllocationPromisesRef = useRef(new Map())
  const settleDraftFirstNewChatRef = useRef(null)
  const rotateDraftFirstNewChatRef = useRef(null)
  const rememberOpenNewChatIntent = useCallback((intent) => {
    const next = nextNewChatIntent(newChatIntentRef.current, intent)
    newChatIntentRef.current = next
    writeNewChatIntent(next)
    return next
  }, [])
  const retireOpenNewChatIntent = useCallback((chatId) => {
    if (String(newChatIntentRef.current?.chatId ?? '') !== String(chatId ?? '')) return false
    clearNewChatIntent(chatId)
    newChatIntentRef.current = null
    return true
  }, [])
  const releaseTouchComposerFocusLease = useCallback((options) => {
    const released = releaseComposerFocusLease(composerFocusLeaseRef.current, options)
    if (released) {
      composerFocusLeaseDraftIdRef.current = null
      composerFocusLeaseDirtyRef.current = false
    }
    return released
  }, [])
  // App owns the static launch cover; Shell owns the first rendered workspace
  // surface. Publish this one-way readiness boundary once so a browser refresh
  // cannot reveal a chat while its scroll restoration is still deliberately
  // hidden.
  const initialVisualReadyRef = useRef(false)
  const onInitialVisualReadyRef = useRef(onInitialVisualReady)
  useLayoutEffect(() => {
    onInitialVisualReadyRef.current = onInitialVisualReady
  }, [onInitialVisualReady])
  // A visible surface whose code is still downloading (LazySurface onPending)
  // holds the cover, whichever view or pane shows it: lifting it earlier would
  // expose an empty pane. A failed download also releases the hold, so the
  // pane's own recovery panel shows instead of a cover that never lifts. The
  // hold is created once so its callbacks keep one identity across renders.
  const [launchCover] = useState(() => createLaunchCoverHold(() => {
    if (initialVisualReadyRef.current) return
    initialVisualReadyRef.current = true
    onInitialVisualReadyRef.current?.()
  }))
  const markInitialVisualReady = launchCover.request
  const holdLaunchCover = useCallback(() => (
    initialVisualReadyRef.current ? undefined : launchCover.hold()
  ), [launchCover])
  const requestComposer = useCallback((chatId, {
    draft,
    focus = false,
    submit = false,
    restoreExistingDraft = false,
    adoptSavedDraft = false,
  } = {}) => {
    if (chatId == null) return
    if (draft == null && !focus && !restoreExistingDraft && !adoptSavedDraft) return
    composerRequestTokenRef.current += 1
    const request = {
      chatId,
      token: composerRequestTokenRef.current,
      draft: draft == null ? null : String(draft),
      focus: focus === true,
      submit: submit === true,
      restoreExistingDraft: restoreExistingDraft === true,
      adoptSavedDraft: adoptSavedDraft === true,
    }
    composerRequestRef.current = request
    setComposerRequest(request)
  }, [])

  // A chat's saved draft changed outside its composer (an app's answer sheet
  // added a reply it could not send, with its files): a ChatView the shell
  // retains takes the saved draft whole, never as typed text.
  const adoptSavedChatDraft = useCallback(chatId => requestComposer(chatId, { adoptSavedDraft: true }), [requestComposer])

  function focusDesktopChatPaneComposer(chatId) {
    if (!supportsDesktopPaneComposerFocus()) return
    requestComposer(chatId, { focus: true })
  }

  const reserveTouchComposer = useCallback((chatId, saved = readComposerDraft(chatId)) => {
    const leased = beginTouchComposerFocusLease(composerFocusLeaseRef.current, {
      initialValue: saved?.input,
    })
    if (!leased) return false
    composerFocusLeaseDraftIdRef.current = String(chatId)
    composerFocusLeaseDirtyRef.current = false
    requestComposer(chatId, { focus: true, restoreExistingDraft: true })
    return true
  }, [requestComposer])

  function reserveTouchDraftComposer(chatId) {
    if (chatId == null) return false
    const saved = readComposerDraft(chatId)
    return composerDraftWantsKeyboard(saved) && reserveTouchComposer(chatId, saved)
  }

  function focusSelectedChatComposer(chatId) {
    if (chatId == null) return false
    if (reserveTouchDraftComposer(chatId)) return true
    focusDesktopChatPaneComposer(chatId)
    return true
  }

  // Navigation captures before the workspace becomes inert, regardless of
  // whether the drawer opens from the brand, an edge gesture, or Forward.
  // Only a previously focused composer asks to reopen the touch keyboard.
  const drawerComposerReturnRef = useRef(null)
  beforeDrawerOpenRef.current = () => {
    drawerComposerReturnRef.current = suspendDrawerComposer({
      activeElement: document.activeElement,
      touchPrimary: isTouchPrimary(),
      leaseElement: composerFocusLeaseRef.current,
      leaseChatId: composerFocusLeaseDraftIdRef.current,
    })
  }
  const restoreDrawerComposer = useCallback(() => {
    const chatId = drawerComposerReturnRef.current
    if (chatId == null || activeViewRef.current !== 'chat'
        || String(activeChatIdRef.current ?? '') !== chatId) return
    const active = document.activeElement
    if (active !== brandButtonRef.current && !shouldRestoreDrawerFocus({
      drawer: document.getElementById('navigation-drawer'),
      activeElement: active,
      body: document.body,
    })) return
    // Reserve within the close gesture while the real composer is still inert.
    // New Chat and destination selection keep their own existing focus policy.
    if (!reserveTouchComposer(chatId)) {
      requestComposer(chatId, { focus: true, restoreExistingDraft: true })
    }
  }, [activeViewRef, activeChatIdRef, requestComposer, reserveTouchComposer])
  useLayoutEffect(() => {
    if (modalDrawerOpen) return
    restoreDrawerComposer()
    drawerComposerReturnRef.current = null
  }, [modalDrawerOpen, restoreDrawerComposer])

  // Browser traversal bypasses the drawer and tab selection handlers. Use the
  // same destination-composer handoff as direct chat selection at
  // useNavigation's validated restore boundary, before the outgoing chat or
  // app can become inert. On touch this still reserves the software keyboard
  // only for a saved draft; on desktop it restores keyboard focus.
  beforeRestoreRouteRef.current = (route) => {
    if (route?.view !== 'chat' || route.chatId == null) return
    // Dismissing navigation restores the prior keyboard state, not merely a
    // saved draft. A draft whose keyboard was down must stay down.
    if (drawerOpenRef.current && isTouchPrimary()) {
      if (String(route.chatId) === drawerComposerReturnRef.current) restoreDrawerComposer()
      return
    }
    focusSelectedChatComposer(route.chatId)
  }

  // A restored single-screen chat has no click handler to request focus. Keep
  // that one startup intent separate from later workspace projection changes:
  // entering Standard mode must not turn a mode toggle into composer focus.
  const startupChatComposerFocusPendingRef = useRef(
    activeView === 'chat' && effectiveViewMode === 'single',
  )
  useEffect(() => {
    if (!startupChatComposerFocusPendingRef.current) return
    if (activeView !== 'chat' || activeChatId == null) return
    startupChatComposerFocusPendingRef.current = false
    focusDesktopChatPaneComposer(activeChatId)
  }, [activeView, activeChatId])

  const handleComposerRequestHandled = useCallback((token) => {
    const request = composerRequestRef.current
    if (request?.token !== token) return
    composerRequestRef.current = null
    if (typeof request.draft === 'string') {
      consumeComposerHandoff(request.chatId, request.draft)
    }
    setComposerRequest(current => (
      current?.token === token ? null : current
    ))
  }, [])

  // One readable status explains why sends are waiting locally. Reachability
  // remains separate so a service restart never masquerades as device Offline.
  // Delivery gating stays immediate, while a brief healthy foreground/proxy
  // check must settle before it becomes a human-facing reconnect notice.
  const reachabilityPhase = useReachabilityPhase()
  const deliveryReady = useDeliveryReady()
  const recoveryGeneration = useRecoveryGeneration()
  const recoveryGenerationRef = useRef(recoveryGeneration)
  recoveryGenerationRef.current = recoveryGeneration
  const online = reachabilityPhase !== ReachabilityPhase.OFFLINE
  const restartPending = useRestartPending()
  const showReconnectNotice = useDelayedConnectionNotice(
    !restartPending
      && reachabilityPhase !== ReachabilityPhase.OFFLINE
      && !deliveryReady,
  )
  const connectionStatusState = restartPending ? 'restarting'
    : reachabilityPhase === ReachabilityPhase.OFFLINE ? 'offline'
      : showReconnectNotice ? 'reconnecting' : null
  const connectionStatusLabel = connectionStatusState === 'restarting' ? 'Restarting…'
    : connectionStatusState === 'offline' ? 'Offline'
      : connectionStatusState === 'reconnecting' ? 'Reconnecting…' : null
  // Replay any durably-queued send/answer as soon as the shell reconnects,
  // regardless of which view is open. Single-flight, so it composes with a
  // mounted chat's own reconnect reconcile without double-posting.
  useOutboxDrain()
  // Re-arm native (mobile-app) location tracking after a reload in the same
  // app session, and flush any positions queued while the page was gone.
  useLocationBoot()
  const chatsLoadedRef = useRef(false)
  const knownExistingOffListChatIdsRef = useRef(new Set())
  // Always-current chats, for reading inside callbacks that may hold a stale
  // closure. ChatView's onChatMissing fires from an async /chats/{id} 404 and
  // captures `chats` from whenever its load effect was set up — which can be
  // the empty first-render list. Reading `chats[0]` from that stale closure
  // would demote to null instead of the newest live chat; read this ref
  // instead so we always demote to the current most-recent chat.
  const chatsRef = useRef(chats)
  useEffect(() => { chatsRef.current = chats }, [chats])
  // Whether a live list read has landed since mount. Until then a chat the
  // list lacks may only be unlisted yet, not gone (see the demotion below).
  // A later failed read does not undo it.
  const chatListLiveRef = useRef(false)
  if (chatsQuery.isSuccess && chatsQuery.isFetchedAfterMount) chatListLiveRef.current = true
  // Always-current apps, read by the STABLE handleAppError callback (below) so
  // it can stay `useCallback([])` — required to keep AppCanvas's message
  // listener registered once per appId mount (it lists onAppError in its deps).
  // The ref mirror lets a []-dep callback see later query results without
  // re-registering every mounted AppCanvas message listener.
  const appsRef = useRef(apps)
  useEffect(() => { appsRef.current = apps }, [apps])
  const appChatControllerRef = useRef(null)
  if (!appChatControllerRef.current) {
    appChatControllerRef.current = makeAppChatController({
      knownChats: () => chatsRef.current,
      chats: api.chats,
      readJson: jsonOrThrow,
    })
  }
  const projectsRef = useRef(projects)
  const projectTemplatesRef = useRef(projectTemplates)
  useEffect(() => { projectsRef.current = projects }, [projects])
  useEffect(() => { projectTemplatesRef.current = projectTemplates }, [projectTemplates])
  // Latest-`newChat` ref so the stable handleAppError can start a fresh chat
  // for a crash report without depending on newChat's identity (newChat is a
  // per-render function declaration with volatile inputs — chats, streaming,
  // online — that would churn any callback listing it as a dep).
  const newChatRef = useRef(null)
  // Chat panes are memoized on prop identity (paneChatProps.js), so they get
  // one stable `/new` handler that calls this render's closure.
  const startChatFromCommandRef = useRef(null)
  const handleNewChatCommand = useCallback(
    options => startChatFromCommandRef.current?.(options) ?? Promise.resolve(false),
    [],
  )
  const branchChatRef = useRef(null)
  const handleBranchChat = useCallback(
    (chatId, throughId) => branchChatRef.current?.(chatId, throughId) ?? Promise.resolve(false),
    [],
  )
  // Latest-materialize ref so the deferred-New-Chat watcher (stable deps) runs this
  // render's live closure without depending on the function's identity (round 4 item 3).
  const materializeNewChatHomeRef = useRef(null)
  // In-flight guard for newChat. The function POSTs unconditionally now
  // (the old empty-chat-reuse path was the implicit deduper); without
  // this guard a rapid double-tap on "+ New chat" before the API
  // returns races two creates and leaves an extra empty chat behind.
  const creatingChatRef = useRef(false)
  // Recently-recovered chat ids: excluded from reusable-empty checks until
  // they receive their first message. Without this, an
  // Undo that recovers a chat C (which has no messages in the live cache
  // yet because refreshChats hasn't propagated has_messages=true yet) lets
  // an owner-facing or deferred New Chat action reuse C as a genuine empty. The id
  // stays in this set until ChatView reports a first message, which
  // guarantees the has_messages flag is now true and the reuse guard
  // (which reads has_messages from the chats query) is reliable again.
  const recoveredChatIdsRef = useRef(new Set())
  // ── Deferred New Chat materialization (round 4 item 3) ─────────────────────
  // A null single-screen slot renders the New Chat landing NOW; the reusable-empty
  // validation + creation runs only AFTER the visual scene idles, so its settled
  // pixels cannot be replaced beneath a captured transition. The request is a
  // monotonic token + a candidate captured from the pre-transition active chat; a
  // watcher effect materializes it once the descriptor is idle, stale-guarded on token
  // + still-single + still-null. offline/failed creation leaves the landing with a
  // retry affordance — never a blank <main>, never chats[0].
  const newChatRequestSeqRef = useRef(0)
  const pendingNewChatRef = useRef(null) // { token, candidateId, resolvedChatId? } | null
  const materializingNewChatRef = useRef(false)
  const [pendingNewChatToken, setPendingNewChatToken] = useState(0)
  // A superseding request can arrive while the prior token is awaiting the server.
  // One revision bump after that await releases is enough to drain the latest token;
  // this is event-driven and only renders in that rare collision (no polling loop).
  const [materializeNewChatRevision, setMaterializeNewChatRevision] = useState(0)
  const [newChatLandingFailure, setNewChatLandingFailure] = useState(null)
  // Live mirror so async materialization cannot replace the captured New Chat
  // landing while a browser scene transition is still displaying it.
  const modeTransitionRef = useRef(modeView.active || modeState.transition)
  modeTransitionRef.current = modeView.active || modeState.transition
  // Every mounted chat pane owns a chat-scoped artifact query, so an unrelated
  // global app-list refresh cannot rerender all open transcripts.

  // ── Tabs: the flat projection of the workspace (the reducer + wrapper are
  // declared above useNavigation). openTabs is the in-order flat walk that
  // today's single top strip renders.
  const openTabs = useMemo(() => paneModel.flatten(workspace), [workspace])
  const {
    appsLiveFetched,
    dropFromWarmLru,
    renderedAppIds,
    versionForApp,
    warmAppCode,
  } = useAppFrameCache({
    apps,
    appsQuery,
    visibleAppIds,
    workspace,
    openTabs,
    queryClient,
    navStackRef,
    workspaceStateRef,
    retireAppHistory,
    tombstoneRoute,
    dispatchWorkspace,
    storage: workspaceStorage,
  })
  // Becoming a two-tab workspace engages the strip; returning to zero resets it.
  // A single implicit home tab on a fresh session stays visually identical to
  // the pre-workspace shell. State (rather than a render-time ref mutation) keeps
  // this safe under replayed or abandoned concurrent renders.
  // Pointer events inside an iframe do not bubble to its positioned shell
  // wrapper. The verified live frame sends a tiny focus signal so app panes have
  // the same click-to-focus semantics as native chat panes.
  const focusAppPane = useCallback((appId) => {
    const ws = workspaceStateRef.current.ws
    const pane = paneModel.paneOf(
      ws,
      tabModel.tabKey(tabModel.makeTab('app', appId)),
    )
    if (pane) dispatchWorkspace({ type: 'FOCUS', paneId: pane.id })
  }, [dispatchWorkspace])
  // Request the New Chat landing for an emptied single slot (round 4 item 3). A null
  // slot is a DEFINITE New Chat destination now — never the freshest chat — so this
  // leaves the slot null (the render paints the New Chat surface) and records a
  // tokenized pending request. The reusable-empty validation + creation runs only
  // AFTER the visual scene idles (the materialize watcher below). The candidate is
  // captured from the PRE-transition active chat but NOT targeted synchronously — the
  // reuse policy (newChatPolicy) is deliberately provisional (has_messages can be
  // stale cross-client), so it must survive its detail validation before it becomes
  // the slot. The workspace dispatch boundary calls this for every edge into an empty
  // single screen; the old "null is legitimate only at zero chats" invariant is
  // retired.
  const requestEmptySingleNewChat = useCallback(() => {
    // A pending creation owns its concrete chat id, not an unrelated empty
    // slot reached by closing a tab or switching workspace modes.
    const ws = workspaceStateRef.current.ws
    const single = ws.viewMode === 'single'
    if (!single || ws.singleScreen != null) return
    const candidate = currentReusableEmptyChat(chatsRef.current, {
      activeChatId: activeChatIdRef.current,
      recoveredChatIds: recoveredChatIdsRef.current,
      streamingChatIds: streamingChatIdsRef.current,
    })
    const token = newChatRequestSeqRef.current + 1
    newChatRequestSeqRef.current = token
    pendingNewChatRef.current = { token, candidateId: candidate ? candidate.id : null }
    setNewChatLandingFailure(null)
    setPendingNewChatToken(token)
  }, [workspaceStateRef, activeChatIdRef])
  requestEmptySingleNewChatRef.current = requestEmptySingleNewChat
  const closeTab = useCallback((tab, { reason } = {}) => {
    const key = tabModel.tabKey(tab)
    dispatchWorkspace({ type: 'CLOSE_TAB', tabKey: key, reason })
  }, [dispatchWorkspace])
  const placeInWorkspace = useCallback((requestOrRequests) => {
    const requests = Array.isArray(requestOrRequests)
      ? requestOrRequests
      : [requestOrRequests]
    // The device mode + live app list are stable within one React batch, so read
    // them once at dispatch time (keeping this callback stable). Prefer the live
    // element size over the ResizeObserver-committed ref while it is still the
    // {0,0} boot value — a placement dispatched in the sliver before the observer
    // first fires would otherwise resolve in phone mode on a wide screen. Pane
    // rects are re-derived per-workspace inside resolveWorkspaceRequests.
    let contentRect = contentRectRef.current
    if ((!contentRect.w || !contentRect.h) && contentElRef.current) {
      contentRect = { w: contentElRef.current.clientWidth, h: contentElRef.current.clientHeight }
    }
    const deviceMode = paneModel.modeForRect(contentRect)
    const liveApps = appsRef.current
    // R2: a FOREGROUND agent open in the SINGLE world writes the slot (via the pure
    // resolver's F4 branch) BENEATH an open Settings takeover, so the item would be
    // invisible. Dismiss the takeover alongside the placement — exactly as a
    // user-initiated open does — so the foregrounded item is actually shown. Only in
    // single (in builder the takeover is suspended, and clearing settingsOpen there
    // would unmount the mounted-hidden SettingsView). dismissSettings no-ops when no
    // takeover is open.
    const currentWs = workspaceStateRef.current.ws
    const world = currentWs.viewMode
    if (world === 'single'
        && requests.some(r => r && r.item && r.activation === ACTIVATE_FOREGROUND)) {
      dismissSettings()
    }
    // Dispatch the resolver as a FUNCTION (workspace → workspace): the reducer
    // runs it against the CURRENT reducer workspace, so placements landing in one
    // React batch compose (the second sees the first, splits and all) instead of
    // clobbering each other from a stale render snapshot. resolveWorkspaceRequests
    // folds FORWARD so a batch reaches the same result as the same requests
    // delivered one dispatch at a time (batch == sequential).
    dispatchWorkspace({
      type: 'APPLY_PLACEMENT',
      resolve: (ws) => resolveWorkspaceRequests(ws, requests, {
        mode: deviceMode,
        contentRect,
        liveApps,
      }),
    })
  }, [dispatchWorkspace, dismissSettings])
  // The tab strip is the BUILDER SURFACE: with splits ON it follows the
  // EFFECTIVE builder world exactly — always present in builder (even at a
  // single leaf, where this single-pane .shell__tabstrip stands in for the
  // tiled WorkspaceChrome strips, giving phone users the drag source), riding
  // a single-mode drag preview with the rest of the tiled presentation, and NEVER
  // rendered in single mode OR over an immersive lease (the shell exit replaces
  // every builder navigation surface). An empty workspace shows no strip.
  const tabStripVisible = !immersiveActive
    && effectiveViewMode === 'panes'
    && openTabs.length >= 1
  const shellTabStripVisible = tabStripVisible && !workspaceChromeActive

  // Reconcile React-owned chrome that changes the actual content box. The
  // one-pane Builder strip is overlaid and therefore deliberately absent here;
  // desktop drawer toggles prime contentRect in their event batch.
  useLayoutEffect(() => {
    syncContentRect({ settlePending: true })
  }, [
    desktopSidebarReserved,
    desktopSidebarWidth,
    immersiveActive,
    syncContentRect,
  ])

  // tabKey -> { paneId, CONTENT rect } (pane rect minus its strip) of the active
  // tab of each visible pane. A content wrapper matching a key is positioned +
  // shown; every other wrapper keeps the full-bleed hidden pattern.
  const visibleTabRects = useMemo(() => {
    const map = new Map()
    if (!workspaceChromeActive) return map
    for (const paneId of projection.visibleLeaves) {
      const pane = workspace.panes[paneId]
      const rect = projection.rects[paneId]
      if (!pane || !pane.activeTabKey || !rect) continue
      map.set(pane.activeTabKey, {
        paneId,
        x: rect.x, y: rect.y + paneModel.stripH(),
        w: rect.w, h: Math.max(0, rect.h - paneModel.stripH()),
      })
    }
    return map
  }, [workspaceChromeActive, projection, workspace])

  // Builder chat mounts keep their own projected geometry even while Standard
  // paints. They remain visibility:hidden in that world, but their ChatView
  // layout never borrows Standard's full-bleed box and therefore never resizes
  // at the mode boundary. A normal one-leaf Builder uses the flow strip and a
  // full-bleed wrapper, so only real tiled/focused projections need staged rects.
  const builderChatTabRects = useMemo(() => {
    const map = new Map()
    if (projection.visibleLeaves.length < 2 && !projection.focusedPaneView) return map
    for (const paneId of projection.visibleLeaves) {
      const pane = workspace.panes[paneId]
      const rect = projection.rects[paneId]
      if (!pane || !pane.activeTabKey || !rect) continue
      map.set(pane.activeTabKey, {
        paneId,
        x: rect.x,
        y: rect.y + paneModel.stripH(),
        w: rect.w,
        h: Math.max(0, rect.h - paneModel.stripH()),
      })
    }
    return map
  }, [projection, workspace])

  // ── The ONE Settings wrapper (design §4: overlay-or-pane geometry) ─────────
  // A single, stable SettingsView mount that is positioned like any chat/app
  // content when Settings is a visible builder tab, and full-bleed when the
  // takeover overlay is up. Keeping it ONE element (never two conditional mounts)
  // preserves component identity across the tab<->overlay mode conversion, so the
  // scroll position and transient Settings state survive the flip.
  const SETTINGS_KEY = tabModel.SETTINGS_TAB_KEY
  // Visible as a builder TAB: the takeover is not PAINTING AND some visible pane has
  // the Settings tab active. Gated on the effective `settingsOverlay` so a
  // single-mode drag preview cannot paint a stray Settings tab as a pane. (Blind to
  // a BACKGROUND Settings tab — not painted.)
  const settingsVisibleAsTab = !settingsOverlay
    && projection.visibleLeaves.some(id => workspace.panes[id]?.activeTabKey === SETTINGS_KEY)
  // MOUNT (finding F3): keyed off the RAW suspended overlay intent, NOT the
  // committed/effective PAINT flag, so SettingsView stays mounted-hidden across a
  // world flip (mount-identity rule, exactly like the slot chat) and its transient
  // state survives — the old `settingsActive` gate unmounted it on a builder flip
  // with no Settings tab.
  const settingsMounted = settingsOpenRaw || settingsVisibleAsTab
  // Positioned into its pane's content rect only in the tiled multi-pane render.
  const settingsPaned = (workspaceChromeActive && settingsVisibleAsTab)
    ? visibleTabRects.get(SETTINGS_KEY)
    : null
  // Full-bleed for the PAINTING takeover overlay (effective-gated, finding F3), and
  // for single-pane builder where the Settings tab is the sole full-bleed surface
  // (fullBleedKey === settings key).
  const settingsFullBleed = !settingsPaned
    && (settingsOverlay || (settingsVisibleAsTab && SETTINGS_KEY === fullBleedKey))
  // Apps is a normal canonical workspace item — no takeover state. It follows
  // the same full-bleed/paned projection as chats and installed apps.
  const APPS_KEY = tabModel.APPS_TAB_KEY
  const appsVisibleAsTab = fullBleedKey === APPS_KEY
    || projection.visibleLeaves.some(id => workspace.panes[id]?.activeTabKey === APPS_KEY)
  const appsPaned = workspaceChromeActive ? visibleTabRects.get(APPS_KEY) : null
  const appsFullBleed = !appsPaned && fullBleedKey === APPS_KEY
  // Projects launcher and each project are ordinary canonical workspace items.
  // Project chats are separate resource tabs opened explicitly from the
  // project browser, so Projects never mounts a second ChatView internally.
  const PROJECTS_KEY = tabModel.PROJECTS_TAB_KEY
  const projectsVisibleAsTab = fullBleedKey === PROJECTS_KEY
    || projection.visibleLeaves.some(id => workspace.panes[id]?.activeTabKey === PROJECTS_KEY)
  const projectsPaned = workspaceChromeActive ? visibleTabRects.get(PROJECTS_KEY) : null
  const projectsFullBleed = !projectsPaned && fullBleedKey === PROJECTS_KEY
  // The launcher is rendered (and so downloaded) only once it is first shown,
  // then stays mounted like before.
  const projectsDirectoryShown = useLatch(projectsVisibleAsTab || !!projectsPaned)
  // focusedActiveKey / fullBleedKey / visible ids are derived once by
  // deriveContentVisibility above: focusedActiveKey drives the AppCanvas
  // focused-pane-only `active` prop (insets + immersive holder); fullBleedKey is
  // the single wrapper painted over the whole box (single-pane, or the immersive
  // holder); visibleAppIds is the app set that paints + stays frame-visible
  // (Settings hides all; immersive solos the holder so every sibling frame goes
  // visibility:false).
  const visibleChatIdsRef = useRef(visibleChatIds)
  useEffect(() => { visibleChatIdsRef.current = visibleChatIds }, [visibleChatIds])
  const visibleAppIdsRef = useRef(visibleAppIds)
  useEffect(() => { visibleAppIdsRef.current = visibleAppIds }, [visibleAppIds])
  // Every pane's element hosts the overlays opened inside it (PaneHost.jsx).
  const paneHostRef = usePaneHostRefs()
  const appChatPreviews = useAppChatPreviews(visibleAppIds)
  const { show: showAppChatPreview } = appChatPreviews
  // Retained chat surfaces for BOTH layout worlds. A chat selected in Standard's
  // slot and a Builder pane has two physical layout owners: Standard remains
  // full-bleed and Builder remains pane-sized, so neither world's ResizeObserver /
  // scroll controller reacts to the other's mode transition. Within Builder the
  // surface key remains chat-based, preserving identity across cross-pane moves.
  const visibleChatPanes = useMemo(() => {
    return deriveChatSurfaceOwners({ workspace, baseProjection, projection })
  }, [baseProjection, projection, workspace])
  // An unfinished New Chat is remounted from its creation session instead.
  const unparkableChatId = newChatPresentation && !newChatPresentation.materialized
    ? newChatPresentation.chatId
    : null
  const parkedChats = useMemo(() => parkedChatOwners({
    workspace, baseProjection, projection, owners: visibleChatPanes,
    presentedChatBySurface, unparkableChatId,
  }), [baseProjection, presentedChatBySurface, projection, unparkableChatId, visibleChatPanes, workspace])
  const visibleChatPaneSignature = [...visibleChatPanes, ...parkedChats]
    .map(({ world, paneId, chatId }) => `${world}:${paneId}:${chatId}`)
    .join('|')

  // Drop state for surfaces that neither show nor park a chat.
  // Same-pane A -> B deliberately keeps A until B reports display-ready.
  useEffect(() => {
    const liveSurfaceIds = new Set([...visibleChatPanes, ...parkedChats]
      .map(({ paneId }) => String(paneId)))
    if (focusedPaneViewId != null && visibleChatPanes.some(owner => (
      owner.world === BUILDER_CHAT_WORLD
      && String(owner.paneId) === String(focusedPaneViewId)
    ))) {
      liveSurfaceIds.add(FOCUSED_BUILDER_CHAT_SURFACE)
    }
    setPresentedChatBySurface(prev => {
      let changed = false
      const next = new Map(prev)
      for (const surfaceId of next.keys()) {
        if (!liveSurfaceIds.has(String(surfaceId))) {
          next.delete(surfaceId)
          changed = true
        }
      }
      return changed ? next : prev
    })
    // The primitive signature is the intentional dependency: visibleChatPanes
    // is rebuilt from workspace objects and should not churn this cleanup.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [focusedPaneViewId, visibleChatPaneSignature])

  const handlePaneChatDisplayReady = useCallback((
    paneId,
    readyChatId,
    focusedPresentation = false,
  ) => {
    const id = String(readyChatId)
    const paneKey = String(paneId)
    // Ignore a late ready signal from staging B after rapid navigation reached C.
    // Surface owners include both real builder panes and the single world's
    // synthetic slot, so resolve the selected key through their shared boundary.
    if (paneModel.activeKeyForOwner(workspaceStateRef.current.ws, paneKey) !== `chat:${id}`) return
    // PaneChatView calls this after the destination's display-ready frame has
    // painted. On the first chat this is also the exact boundary where the
    // static launch cover may yield without exposing scroll restoration.
    markInitialVisualReady()
    setPresentedChatBySurface(prev => {
      const next = new Map(prev)
      let changed = false
      if (String(next.get(paneKey) ?? '') !== id) {
        next.set(paneKey, id)
        changed = true
      }
      if (focusedPresentation
          && String(focusedPaneViewIdRef.current) === paneKey
          && String(next.get(FOCUSED_BUILDER_CHAT_SURFACE) ?? '') !== id) {
        next.set(FOCUSED_BUILDER_CHAT_SURFACE, id)
        changed = true
      }
      return changed ? next : prev
    })
    const presentation = newChatPresentationRef.current
    if (
      presentation?.materialized
      && !presentation.submitted
      && String(presentation?.chatId ?? '') === id
    ) {
      // The same ChatView has owned this id since the New Chat tap. Its
      // authoritative activation is now ready, so only the allocation marker
      // retires; no composer, focus, or draft handoff exists.
      newChatPresentationRef.current = null
      setNewChatPresentation(current => (
        current?.token === presentation.token ? null : current
      ))
    }
    releaseFileCover(id)
    const appCover = appToChatCoverRef.current
    if (
      appCover
      && String(paneId) === String(paneModel.SINGLE_SLOT_PANE)
      && String(appCover.chatId) === id
    ) {
      appToChatCoverRef.current = null
      setAppToChatCover(null)
    }
  }, [
    focusedPaneViewIdRef,
    markInitialVisualReady,
    releaseFileCover,
    workspaceStateRef,
  ])

  // A launch that opens an app, Settings, or the empty-chat landing has no
  // ChatView display-ready callback. Once the shell knows it is not waiting on
  // a concrete chat, one browser frame is the honest visual boundary. A real
  // chat always takes the callback path above instead.
  useEffect(() => {
    if (initialVisualReadyRef.current) return undefined
    if (activeView === 'chat' && activeChatId) return undefined
    if (activeView === 'chat' && !chatsQuery.isFetched) return undefined
    const frame = requestAnimationFrame(() => markInitialVisualReady())
    return () => cancelAnimationFrame(frame)
  }, [activeChatId, activeView, chatsQuery.isFetched, markInitialVisualReady])

  // Leaving a creation releases only its keyboard lease. Keep its unfinished
  // session so Back/Forward remounts the same provisional composer, never a
  // normal chat whose not-yet-created row would be mistaken for deletion.
  // Once materialized, an off-screen chat needs no creation session.
  useLayoutEffect(() => {
    const presentation = newChatPresentationRef.current
    if (!presentation || newChatPresentationIsCurrent(presentation, {
      viewMode: workspace.viewMode,
      activeView,
      activeChatId,
      focusedPaneId: workspace.focusedPaneId,
      paneActiveKey: presentation.paneId == null
        ? null
        : paneModel.activeKeyForOwner(workspace, presentation.paneId),
    })) return
    if (presentation.materialized && !presentation.submitted) {
      newChatPresentationRef.current = null
      setNewChatPresentation(current => (
        current === presentation ? null : current
      ))
    }
    releaseTouchComposerFocusLease({
      owner: presentation.leaseOwner,
    })
  }, [
    activeChatId,
    activeView,
    newChatPresentation,
    workspace,
    releaseTouchComposerFocusLease,
  ])

  // At most two ChatViews per transitioning owner: the last painted chat and the
  // current active chat. Handoff dedupe is world-local: Standard's retained copy
  // must never suppress Builder's outgoing cover for the same underlying chat.
  const chatPaneLayers = useMemo(() => {
    return deriveChatSurfaceLayers(
      visibleChatPanes,
      presentedChatBySurface,
      { focusedBuilderPaneId: focusedPaneViewId, parkedOwners: parkedChats },
    )
  }, [focusedPaneViewId, parkedChats, presentedChatBySurface, visibleChatPanes])
  // A launch destination replaces the restored chat in the mount effect that
  // follows the first commit. Mounting the restored ChatView for that commit
  // would start its transcript, compaction and artifact reads, competing with
  // the chat the owner actually opened.
  const mountedChatPaneLayers = bootRouteApplied ? chatPaneLayers : NO_CHAT_PANE_LAYERS
  // Shell is the only layer that knows which retained workspace world is
  // actually painted. Publish one stable readiness contract for visual tools;
  // they must not learn private handoff classes or compositor attributes.
  const workspaceVisualState = deriveWorkspaceVisualState({
    modeTransition: modeView.active || modeState.transition,
    chatPanesVisible,
    chatPaneLayers,
    paintedChatWorld: effectiveViewMode === 'single'
      ? STANDARD_CHAT_WORLD
      : BUILDER_CHAT_WORLD,
  })

  // Id → row Maps, rebuilt only when the chat/app lists change. labelForTab and
  // the single-pane strip previously ran a linear chats.find/apps.find PER tab
  // PER render — thousands of scans on an instance with hundreds of chats and a
  // 3-4 pane strip (finding: labelForTab O(tabs × chats/apps)). One O(1) lookup.
  const chatById = useMemo(() => {
    const m = new Map()
    for (const c of chats) m.set(String(c.id), c)
    return m
  }, [chats])
  // The drawer list is loaded a page at a time. A chat open in a tab or on
  // screen (a project's front chat included) keeps its row (title, run and
  // attention state) even when no loaded page has it, so reconnect catch-up,
  // which walks cached rows, still reaches it.
  chatQueries.list.useRowsPresent(openTabs, chats)
  chatQueries.list.useRowsPresent(visibleChatIds, chats)
  const appById = useMemo(() => {
    const m = new Map()
    for (const a of apps) m.set(String(a.id), a)
    return m
  }, [apps])
  const projectById = useMemo(() => {
    return new Map(projects.map(project => [String(project.id), project]))
  }, [projects])
  const sourceAppByWorkspaceId = useMemo(() => new Map(
    apps.map(app => [appSourceProjectId(app.id), app]),
  ), [apps])
  const linkedProjectAppIds = useMemo(() => new Set(projects.map(linkedProjectAppId).filter(Boolean)), [projects])
  const projectArtifactByRef = useMemo(() => {
    const map = new Map()
    for (const project of projects) {
      for (const artifact of project.artifacts || []) {
        map.set(tabModel.artifactTabId(project.id, artifact.id), artifact)
      }
    }
    return map
  }, [projects])
  // Projects that live on another Möbius and open here (RemoteProject), read
  // only while one of their tabs is open; the Projects list reads the same
  // invitations itself (ProjectInvitations).
  const remoteTabProjectIds = useMemo(() => {
    const ids = new Set()
    for (const tab of [...openTabs, workspace.singleScreen].filter(Boolean)) {
      const projectId = tab.kind === 'project' ? tab.id
        : tab.kind === 'artifact' ? tabModel.parseArtifactTabId(tab.id)?.projectId
          : tab.kind === 'remote-chat' ? tabModel.parseRemoteChatTabId(tab.id)?.projectId
            : null
      if (projectId && remoteProjectInvite(projectId)) ids.add(String(projectId))
    }
    return [...ids].sort()
  }, [openTabs, workspace.singleScreen])
  const receivedInvites = useQuery({ ...receivedInvitesQuery, enabled: remoteTabProjectIds.length > 0 })
  const remoteProjectById = useMemo(() => remoteProjectsById(receivedInvites.data), [receivedInvites.data])
  // The chat lists of remote projects with a chat tab open, for those tabs' titles.
  const remoteChatProjectIds = useMemo(() => [...new Set(openTabs
    .filter(tab => tab.kind === 'remote-chat')
    .map(tab => tabModel.parseRemoteChatTabId(tab.id)?.projectId)
    .filter(Boolean))].sort(), [openTabs])
  const combineRemoteChatTitles = useCallback(results => {
    const titles = new Map()
    remoteChatProjectIds.forEach((projectId, index) => {
      for (const chat of results[index]?.data || []) {
        titles.set(tabModel.remoteChatTabId(projectId, chat.id), chat.title)
      }
    })
    return titles
  }, [remoteChatProjectIds])
  // Chats other people shared with the owner, for the sidebar's lists and their
  // own tabs' names. Someone in the owner's shared browser can't open them.
  const receivedChats = useQuery({ ...receivedChatsQuery, enabled: !isSharedBrowserAccess })
  const receivedRows = useMemo(() => receivedChatRows(receivedChats.data), [receivedChats.data])
  const receivedRowByRef = useMemo(() => new Map(receivedRows.map(row => [row.id, row])), [receivedRows])
  const remoteChatTitles = useQueries({
    queries: remoteChatProjectIds.map(guestChatsQuery),
    combine: combineRemoteChatTitles,
  })
  const [projectRenameId, setProjectRenameId] = useState(null)
  const [projectChatMeta, setProjectChatMeta] = useState({})
  // { projectId, tab, key }: the shell asking a project to show one of its
  // own tabs ('chat:<id>' or 'artifact:<id>').
  const [projectTabRequest, setProjectTabRequest] = useState(null)
  // A request is met once: its project shows it and lets it go, so closing
  // what it opened and reopening the project returns to the saved place.
  const handledProjectTabRequest = useCallback(request => {
    setProjectTabRequest(current => settleTabRequest(current, request))
  }, [])
  const projectChatLookup = useMemo(() => {
    const next = { ...projectChatMeta }
    for (const project of projects) {
      for (const chat of project.chats || []) {
        next[String(chat.id)] = {
          projectId: String(project.id),
          projectName: project.name,
          title: chat.title,
        }
      }
    }
    return next
  }, [projectChatMeta, projects])
  const activeProjectChatProjectId = activeView === 'chat'
    ? projectChatLookup[String(activeChatId)]?.projectId
    : null
  const labelForTab = useCallback((tab) => {
    if (tab.kind === 'apps') return 'Apps'
    if (tab.kind === 'projects') return 'Projects'
    if (tab.kind === 'settings') return 'Settings'
    if (tab.kind === 'chat') {
      const projectChat = projectChatLookup[tab.id]
      const liveTitle = chatById.get(tab.id)?.title
      return projectChat
        ? projectChatTabLabel({ title: liveTitle || projectChat.title, projectName: projectChat.projectName })
        : liveTitle || 'Chat'
    }
    if (tab.kind === 'file') return workspaceFileName(tab.id)
    if (tab.kind === 'project') {
      const project = projectById.get(tab.id)
      const sourceApp = sourceAppByWorkspaceId.get(tab.id)
      return sourceApp ? `${sourceApp.name} · Source` : project?.name || remoteProjectById.get(tab.id)?.project_name || 'Project'
    }
    if (tab.kind === 'remote-chat') {
      const parsed = tabModel.parseRemoteChatTabId(tab.id)
      if (parsed?.inviteId) return receivedRowByRef.get(tab.id)?.name || receivedChatTitle(null)
      return projectChatTabLabel({
        title: remoteChatTitles.get(tab.id),
        projectName: remoteProjectById.get(parsed?.projectId)?.project_name,
      })
    }
    if (tab.kind === 'artifact') {
      // A result tab stands alone, so it is named for its project and result.
      const parsed = tabModel.parseArtifactTabId(tab.id)
      const sourceApp = parsed ? sourceAppByWorkspaceId.get(parsed.projectId) : null
      if (sourceApp) return `${sourceApp.name} · Source`
      const artifact = projectArtifactByRef.get(tab.id)
      if (!artifact) return parsed?.artifactId || 'Artifact'
      return resultDisplayName(projectById.get(parsed.projectId), artifact)
    }
    return appById.get(tab.id)?.name || 'App'
  }, [chatById, appById, projectById, projectArtifactByRef, projectChatLookup, sourceAppByWorkspaceId, remoteProjectById, remoteChatTitles, receivedRowByRef])

  // What an artifact tab's icon is drawn from: its result and its project's type.
  const resultForTab = useCallback(tab => (tab.kind === 'artifact' ? {
    artifact: projectArtifactByRef.get(tab.id),
    template: projectById.get(tabModel.parseArtifactTabId(tab.id)?.projectId)?.template,
  } : null), [projectArtifactByRef, projectById])

  const renderedProjectIds = useMemo(() => {
    const ids = new Set(
      openTabs.filter(tab => tab.kind === 'project').map(tab => String(tab.id)),
    )
    const slot = workspace.singleScreen
    if (slot?.kind === 'project') ids.add(String(slot.id))
    return [...ids].sort()
  }, [openTabs, workspace.singleScreen])

  // Each open artifact tab renders its own ArtifactWorkspace, keyed by its
  // composite `<projectId>:<artifactId>` id (the same shape the tab carries).
  const renderedArtifactIds = useMemo(() => {
    const ids = new Set(
      openTabs.filter(tab => tab.kind === 'artifact').map(tab => String(tab.id)),
    )
    const slot = workspace.singleScreen
    if (slot?.kind === 'artifact') ids.add(String(slot.id))
    if (activeArtifactRef) ids.add(String(activeArtifactRef))
    return [...ids].sort()
  }, [openTabs, workspace.singleScreen, activeArtifactRef])

  const renderedRemoteChatIds = useMemo(() => {
    const ids = new Set(
      openTabs.filter(tab => tab.kind === 'remote-chat').map(tab => String(tab.id)),
    )
    const slot = workspace.singleScreen
    if (slot?.kind === 'remote-chat') ids.add(String(slot.id))
    if (activeRemoteChatRef) ids.add(String(activeRemoteChatRef))
    return [...ids].sort()
  }, [openTabs, workspace.singleScreen, activeRemoteChatRef])

  // A project opens in the world the owner is in: Standard shows it as its one
  // screen, Builder as a tab. Fresh, it opens on a chat (ProjectWorkspace),
  // whose landing names the project and offers its main result.
  function openProject(project) {
    if (!project?.id) return
    navTo('project', { projectId: project.id })
    dispatchWorkspace({
      type: 'APPLY_PLACEMENT',
      resolve: current => paneModel.revealInBuilder(current, tabModel.projectTab(project.id)),
    })
  }

  function closeRemoteChat(ref) {
    const tab = tabModel.makeTab('remote-chat', ref)
    tombstoneRoute(tab.kind, tab.id)
    dispatchWorkspace({ type: 'CLOSE_TAB', tabKey: tabModel.tabKey(tab), reason: 'deleted' })
  }

  // A chat shared with the owner that she left, here or on another device,
  // leaves her list, and its tab goes with it. Only a list read since this page
  // opened counts: a saved one may be older than the chat.
  const receivedLiveFetched = receivedChats.isSuccess && receivedChats.isFetchedAfterMount
  useEffect(() => {
    if (!receivedLiveFetched) return
    for (const ref of renderedRemoteChatIds) {
      if (tabModel.parseRemoteChatTabId(ref)?.inviteId && !receivedRowByRef.has(ref)) closeRemoteChat(ref)
    }
  // closeRemoteChat reads nothing that changes; listing it would re-run on every render.
  // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [receivedLiveFetched, receivedRowByRef, renderedRemoteChatIds])

  // Her own agent works on such a chat in a chat that only shows inside it
  // (ChatShare/OwnAgent.jsx). A notification or link to that one opens the
  // shared chat instead, with her agent picked.
  useEffect(() => {
    const slot = workspace.singleScreen
    for (const { invite } of receivedRows) {
      const tab = invite.agent_chat_id && tabModel.makeTab('chat', invite.agent_chat_id)
      if (!tab) continue
      const inFront = activeView === 'chat' && String(activeChatId) === tab.id
      const shown = inFront || (slot?.kind === 'chat' && String(slot.id) === tab.id)
        || openTabs.some(open => open.kind === 'chat' && String(open.id) === tab.id)
      if (!shown) continue
      ownAgentPicks.set(invite.id, true)
      if (inFront) navTo('remote-chat', { inviteId: invite.id })
      tombstoneRoute(tab.kind, tab.id)
      dispatchWorkspace({ type: 'CLOSE_TAB', tabKey: tabModel.tabKey(tab), reason: 'deleted' })
    }
  // As above: navTo and the rest read only refs.
  // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [receivedRows, openTabs, workspace.singleScreen, activeView, activeChatId])

  // Make a chat one of its project's own: label it for the project, and close
  // any shell tab still showing it so the chat has exactly one mounted view.
  // Returns the chat id, or null for no chat.
  function adoptProjectChat(project, rawChat) {
    const rawChatId = typeof rawChat === 'object' ? rawChat?.id : rawChat
    if (!project?.id || !rawChatId) return null
    const chatId = String(rawChatId)
    setProjectChatMeta(current => ({
      ...current,
      [chatId]: {
        projectId: String(project.id),
        projectName: project.name,
        title: typeof rawChat === 'object' ? rawChat.title : current[chatId]?.title,
      },
    }))
    knownExistingOffListChatIdsRef.current.add(chatId)
    const chatKey = tabModel.tabKey(tabModel.makeTab('chat', chatId))
    if (paneModel.paneOf(workspaceStateRef.current.ws, chatKey)) {
      dispatchWorkspace({ type: 'CLOSE_TAB', tabKey: chatKey })
    }
    return chatId
  }

  // A project chat lives inside its project: it opens as one of the project's
  // own tabs. Bring the project to the front, then ask it to show the chat.
  function openProjectChat(project, rawChat) {
    const chatId = adoptProjectChat(project, rawChat)
    if (!chatId) return
    openProject(project)
    setProjectTabRequest({ projectId: String(project.id), tab: `chat:${chatId}`, key: Date.now() })
  }

  // A project's Back returns to the Projects list. The Möbius sidebar comes
  // back as the owner last left it: its open state is a saved preference, so
  // leaving a project never rewrites it.
  function backToProjects() {
    navTo('projects')
  }

  // One created project chat joins the project's caches before it opens. The
  // project closes the tab of a chat its list no longer has, so a list read
  // that began before this chat existed must not land after it.
  async function publishProjectChat(project, chat) {
    knownExistingOffListChatIdsRef.current.add(String(chat.id))
    const chatsKey = projectQueries.keys.chats(project.id)
    await queryClient.cancelQueries({ queryKey: chatsKey, exact: true })
    queryClient.setQueryData(chatsKey, current => [
      chat,
      ...(Array.isArray(current)
        ? current.filter(row => String(row.id) !== String(chat.id))
        : []),
    ])
    queryClient.setQueryData(projectQueries.keys.all, current => (
      Array.isArray(current)
        ? current.map(row => String(row.id) === String(project.id)
          ? {
            ...row,
            chats: [
              chat,
              ...(row.chats || []).filter(item => String(item.id) !== String(chat.id)),
            ],
          }
          : row)
        : current
    ))
    void queryClient.invalidateQueries({ queryKey: chatsKey, exact: true })
  }

  // Create New chat's chat under the id its project tab already opened with
  // (useProjectNewChats), or find it there: a repeated request is the same chat.
  async function createNamedProjectChat(project, id, { title = 'New chat' } = {}) {
    const response = await api.projects.createChat(project.id, { id, title })
    const chat = await jsonOrThrow(response, 'Project chat creation failed:')
    await publishProjectChat(project, chat)
    adoptProjectChat(project, chat)
    return chat
  }

  // As New chat does everywhere: the cursor is in the composer at once, and on
  // a touch screen the keyboard comes up with the tap.
  function focusNewProjectChat(chatId, { draft } = {}) {
    if (draft == null && reserveTouchComposer(chatId)) return
    requestComposer(chatId, { draft, focus: true, restoreExistingDraft: draft == null })
  }

  function moveComposerDraft(from, to) {
    const saved = readComposerDraft(from)
    persistComposerDraft(to, saved.input, saved.attachments)
    focusNewProjectChat(to)
  }

  async function createProjectChat(project, {
    title = 'New chat', prompt = null, autoSend = false, settings = null,
  } = {}) {
    if (!project?.id) return null
    const { chat, settingsCopied } = await createPublishedProjectChat(project, { title, settings })
    const sendsPrompt = !!prompt && autoSend && settingsCopied
    // A staged auto-send is read by the chat as it opens, so stage it first.
    if (sendsPrompt) stageComposerHandoff(chat.id, prompt, { autoSend: true })
    openProjectChat(project, chat)
    if (prompt && !sendsPrompt) {
      stageComposerHandoff(chat.id, prompt, { autoSend: false })
      requestComposer(chat.id, { draft: prompt })
    }
    return chat
  }

  // Create a project chat and publish it to the project's caches, without
  // opening it. The settings copy lands first, so an auto-sent first message
  // already runs on the copied model, and every cache holds the chat as the
  // copy saved it rather than the pre-copy creation record.
  async function createPublishedProjectChat(project, { title = 'New chat', settings = null } = {}) {
    const response = await api.projects.createChat(project.id, {
      title,
      recovery_request_id: crypto.randomUUID(),
    })
    const created = await jsonOrThrow(response, 'Project chat creation failed:')
    const copy = await copyChatSettings(created.id, settings)
    const chat = withCopiedSettings(created, copy.saved)
    await publishProjectChat(project, chat)
    return { chat, settingsCopied: copy.ok }
  }

  // The project's untouched blank chat, with the fresh detail read's verdict
  // on whether it is still untouched and not kept, or null when the project
  // has no candidate. The project list, with the shell's live facts overlaid
  // as the page shows them, only nominates it, since another browser may have
  // started using it.
  async function projectBlankChatCandidate(project) {
    const projectRows = queryClient.getQueryData(projectQueries.keys.chats(project.id)) ?? project.chats
    const candidate = reusableProjectEmptyChat(
      (projectRows || []).map(row => liveProjectChat(row, chatById.get(String(row?.id)))),
      {
        recoveredChatIds: recoveredChatIdsRef.current,
        streamingChatIds: streamingChatIdsRef.current,
        pinnedChatIds,
      },
    )
    if (!candidate) return null
    if (!online) return { chat: candidate, verdict: 'uncertain' }
    let verdict = 'uncertain'
    try {
      const res = await apiFetch(
        `/chats/${encodeURIComponent(candidate.id)}?limit=1`,
        { timeoutMs: 5000 },
      )
      verdict = reusableProjectChatDetailVerdict({
        ok: res.ok,
        status: res.status,
        detail: res.ok ? await res.json() : null,
      })
    } catch {}
    return { chat: candidate, verdict }
  }

  // The chat a project opens on when it comes to the front with no tabs (after
  // a reload, or opened from the list). It is not New chat: it reuses the
  // project's blank unless the detail read proves it is no longer one, so an
  // unanswered read never mints another blank on each restore. The project
  // shows the chat as its own tab, so nothing here navigates or moves focus.
  async function projectStartingChat(project) {
    const blank = await projectBlankChatCandidate(project)
    const chat = blank && startingChatReusesBlank(blank.verdict)
      ? blank.chat
      : (await createPublishedProjectChat(project)).chat
    adoptProjectChat(project, chat)
    return chat
  }

  // `/new` and `/clear` (newChatCommand.js): the dependencies its two steps
  // use, read from this render.
  function newChatCommandDeps() {
    return {
      updateChat: (chatId, body) => api.chats.update(chatId, body),
      // A created chat's first paint reads the detail cache seeded from the
      // create response; show the copied model there, not the default.
      onSaved: (chatId, saved) => queryClient.setQueryData(
        chatMessagesQueryKey(chatId),
        current => (current?.chatInfo
          ? { ...current, chatInfo: withCopiedSettings(current.chatInfo, saved) }
          : current),
      ),
      notify: notifyShell,
      recordError: (where, error) => recordClientError({ where, error }),
      findProject: projectId => projectsRef.current.find(
        row => String(row.id) === String(projectId),
      ) || null,
      createProjectChat,
      newChat,
    }
  }

  function copyChatSettings(chatId, settings) {
    return copyNewChatSettings(newChatCommandDeps(), chatId, settings)
  }

  function startChatFromCommand(options) {
    return startNewChatFromCommand(newChatCommandDeps(), options)
  }

  // A reply's Branch action: the server copies the conversation through that
  // reply into a new chat (same project and model), which then opens with
  // history, so Back returns to the source. Resolves false when it failed.
  async function branchChat(sourceChatId, throughId) {
    try {
      const chat = await jsonOrThrow(
        await api.chats.branch(sourceChatId, throughId), 'Branching failed:',
      )
      const project = chat.project?.id != null
        ? projectsRef.current.find(row => String(row.id) === String(chat.project.id))
        : null
      if (project) {
        publishProjectChat(project, chat)
        openProjectChat(project, chat)
      } else {
        publishCreatedChat(chat)
        navTo('chat', { chatId: chat.id })
      }
      focusSelectedChatComposer(chat.id)
      return true
    } catch (error) {
      recordClientError({ where: 'branch-chat', error })
      // A refusal (409) says why, such as a reply still being written.
      notifyShell(error?.status === 409 && typeof error.detail === 'string'
        ? error.detail
        : "Couldn't branch this chat — please try again.", { variant: 'error' })
      return false
    }
  }

  // `beforeOpen` settles what New project chose for the project it made, so its
  // first chat already follows that.
  async function createProjectFromTemplate(template, { name = null, beforeOpen } = {}) {
    const templateId = template?.key || 'blank'
    const response = await api.projects.create({
      name: name || defaultProjectName(template),
      template_id: templateId,
      recovery_request_id: crypto.randomUUID(),
    })
    const project = await jsonOrThrow(response, 'Project creation failed:')
    projectsRef.current = [
      project,
      ...projectsRef.current.filter(row => String(row.id) !== String(project.id)),
    ]
    queryClient.setQueryData(projectQueries.keys.all, projectsRef.current)
    await beforeOpen?.(project)
    // A project named in the New project dialog opens ready; otherwise invite a rename.
    if (!name) setProjectRenameId(String(project.id))
    openProject(project)
    return project
  }

  async function importProjectFromGithub({ repository, name, beforeOpen }) {
    const response = await api.projects.importGithub({
      repository,
      name,
      recovery_request_id: crypto.randomUUID(),
    })
    const project = await jsonOrThrow(response, 'GitHub import failed:')
    await beforeOpen?.(project)
    projectsRef.current = [
      project,
      ...projectsRef.current.filter(row => String(row.id) !== String(project.id)),
    ]
    queryClient.setQueryData(projectQueries.keys.all, projectsRef.current)
    openProject(project)
    return project
  }

  // New project › From your computer: a private blank project, then every
  // chosen file written into it (four at a time), then open it.
  async function importProjectFromFiles({ name, files, beforeOpen, onProgress }) {
    const response = await api.projects.create({
      name: String(name || 'Imported project').slice(0, 256),
      template_id: 'blank',
      recovery_request_id: crypto.randomUUID(),
    })
    const project = await jsonOrThrow(response, 'Project creation failed:')
    await beforeOpen?.(project)
    const { writeImportedFiles } = await import('../../lib/projectImportFiles.js')
    const failures = await writeImportedFiles(files, async (path, bytes) => {
      await jsonOrThrow(await api.projects.writeBytes(project.id, path, bytes, null), `${path}:`)
    }, onProgress)
    projectsRef.current = [
      project,
      ...projectsRef.current.filter(row => String(row.id) !== String(project.id)),
    ]
    queryClient.setQueryData(projectQueries.keys.all, projectsRef.current)
    queryClient.invalidateQueries({ queryKey: ['projects', 'files', project.id] })
    openProject(project)
    if (failures.length) {
      notifyShell(`Imported ${files.length - failures.length} of ${files.length} files. Not imported: ${failures.slice(0, 3).join(', ')}${failures.length > 3 ? ` and ${failures.length - 3} more` : ''}.`, { variant: 'error' })
    }
    return project
  }

  async function importProjectSource(source, { beforeOpen } = {}) {
    const eligibility = await jsonOrThrow(await api.projects.importSources(), 'Existing work failed:')
    if (eligibility?.management !== 'linked') {
      throw new Error('Add to Projects will be available after the pending server update.')
    }
    const response = await api.projects.importSource({
      kind: source.kind,
      source_id: String(source.id),
      ...(source.kind === 'artifact' ? { catalog_app_id: Number(source.catalog_app_id) } : {}),
      recovery_request_id: crypto.randomUUID(),
    })
    const project = await jsonOrThrow(response, 'Project import failed:')
    await beforeOpen?.(project)
    projectsRef.current = [
      project,
      ...projectsRef.current.filter(row => String(row.id) !== String(project.id)),
    ]
    queryClient.setQueryData(projectQueries.keys.all, projectsRef.current)
    queryClient.setQueryData(projectQueries.keys.importSources, current => current && ({
      ...current,
      apps: current.apps?.filter(row => source.kind !== 'app' || String(row.id) !== String(source.id)),
      artifacts: current.artifacts?.filter(row => source.kind !== 'artifact'
        || String(row.id) !== String(source.id)
        || String(row.catalog_app_id) !== String(source.catalog_app_id)),
    }))
    void projectQueries.importSources.invalidate(queryClient)
    openProject(project)
    return project
  }

  async function addSourceToProjects(source) {
    try {
      await importProjectSource(source)
    } catch (error) {
      notifyShell(error?.message || 'Could not add this work to Projects.', { variant: 'error' })
    }
  }

  async function patchProject(project, patch) {
    const response = await api.projects.update(project.id, patch)
    const updated = await jsonOrThrow(response, 'Project update failed:')
    projectsRef.current = projectsRef.current.map(row => (
      String(row.id) === String(updated.id) ? updated : row
    ))
    queryClient.setQueryData(projectQueries.keys.all, projectsRef.current)
    queryClient.setQueryData(chatQueries.keys.all, current => {
      const next = (Array.isArray(current) ? current : []).map(chat => (
        String(chat.project?.id) === String(updated.id)
          ? {
            ...chat,
            project: {
              ...chat.project,
              name: updated.name,
              color: updated.color,
            },
          }
          : chat
      ))
      chatsRef.current = next
      return next
    })
    return updated
  }

  async function renameProject(project, name) {
    const updated = await patchProject(project, { name })
    setProjectRenameId(null)
    return updated
  }

  async function setProjectColor(project, color) {
    return patchProject(project, { color })
  }
  // The Projects list pins through the shell's one pin owner, so its queue,
  // stale-read cancellation and failure recovery cover projects too.
  function pinProject(project, pinned) {
    return pins.pin('project', project.id, pinned)
  }
  const openProjectRef = useRef(openProject)
  openProjectRef.current = openProject

  // Per-chat repair callback for a mounted chat pane (design §2 M13). A pane
  // whose chat reports a real 404 drops its tab; the derived triple follows the
  // workspace. Builder mode may seed a surviving chat into its sole empty root;
  // an emptied single slot is owned by the New Chat policy boundary.
  const handlePaneChatMissing = useCallback((missingId) => {
    // A late detail request must obey the same allocation boundary as the
    // restore probe: absence before creation is not deletion evidence.
    if (newChatIsAllocating(newChatPresentationRef.current, missingId)) return
    knownExistingOffListChatIdsRef.current.delete(missingId)
    dispatchWorkspace({
      type: 'CLOSE_TAB',
      tabKey: tabModel.tabKey(tabModel.makeTab('chat', missingId)),
      reason: 'deleted',
    })
    const ws = workspaceStateRef.current.ws
    // Only builder repair falls back to a historical chat. In single mode the
    // deleted-close edge already requested the explicit New Chat destination;
    // selecting chats[0] here would overwrite it with an unrelated transcript.
    const single = ws.viewMode === 'single'
    const builderEmpty = !single
      && Object.keys(ws.panes).length === 1
      && !ws.panes[ws.focusedPaneId]?.activeTabKey
    if (builderEmpty) {
      const fallback = chatsRef.current.find(c => String(c.id) !== String(missingId))
      if (fallback) {
        // R1: a background 404-repair preserves an open Settings takeover — it seeds
        // the visible slot beneath it rather than dismissing the owner's Settings view.
        applyModeDestination({ view: 'chat', chatId: fallback.id, appId: null, paneId: ws.focusedPaneId }, { preserveSettings: true })
      }
    }
  }, [applyModeDestination, dispatchWorkspace, workspaceStateRef])
  const handlePaneChatFirstMessage = useCallback((chatId) => {
    recoveredChatIdsRef.current.delete(chatId)
    retireOpenNewChatIntent(chatId)
  }, [retireOpenNewChatIntent])

  const {
    tabMenu, tabMenuRef, tabProjectAction, openTabMenu, openTabMenuAt, closeTabMenu, handleTabMenuKeyDown,
  } = useTabMenu({ workspace, workspaceStateRef, projects })

  // ── Workspace drag controller wiring (design §3, PR3) ─────────────────────
  // One shared controller owns the shipped workspace's document-level gesture.
  // Volatile inputs travel through refs so the hook installs its single
  // document-level pointerdown listener exactly once (never re-registers).
  // dragActiveRef is declared above useNavigation (the drawer OPEN path reads it).
  const sceneInputsRef = useRef(null)
  sceneInputsRef.current = { projection, mode: workspaceMode, contentRect }
  const labelForTabRef = useRef(labelForTab)
  labelForTabRef.current = labelForTab
  const tabMenuGestureRef = useRef(null)
  tabMenuGestureRef.current = { openAt: openTabMenuAt, close: closeTabMenu }
  const drawerRowGesturesRef = useRef(new Map())
  // A single-mode drag previews the builder world through the ONE descriptor
  // (INV 5): arm is phase 'drag-preview', and the id it mints is carried to the
  // matching end so a stale event from a superseded drag is ignored.
  // OPEN_TAB_AT owns any committed mode flip. Ending the drag can only clear
  // its transient preview; the shared workspace transition boundary above
  // synchronizes presentation from the reducer's actual result in that same
  // pointerup batch. A rejected/no-op drop cancels and mutates nothing.
  const dragPreviewIdRef = useRef(null)
  const onModeDragPreview = useCallback((active) => {
    if (active) {
      dragPreviewIdRef.current = mode.dragArm()
    } else {
      mode.dragCancel(dragPreviewIdRef.current)
      dragPreviewIdRef.current = null
    }
  }, [mode, workspaceStateRef])
  // Builder mode deliberately has no standalone header button. It is entered via
  // the logo hold/swipe, drawer drag, or keyboard path. Toggling is a pure state
  // flip: Settings needs NO
  // conversion (v2 deleted it) — its tab survives the flip and single mode paints
  // its own slot, never Settings. It never opens/closes the drawer, and the
  // reducer's SET_VIEW_MODE preserves the undo slot and never touches focus.
  // The reading position one chat carries across a mode flip. Shell is its
  // only owner: the incoming view reports it done (applied, unavailable, or
  // that visit ended first), and a later flip replaces it.
  const [chatModeHandoff, setChatModeHandoff] = useState(null)
  const finishChatModeHandoff = useCallback((handoff) => {
    setChatModeHandoff(current => (current === handoff ? null : current))
  }, [])
  // Leaving that one-chat screen before its view took the position drops it:
  // returning later is a new visit with its own saved place.
  const liveChatModeHandoff = chatModeHandoff?.to === oneChatSurfaceKey(workspace)
    ? chatModeHandoff : null
  useEffect(() => {
    if (chatModeHandoff && !liveChatModeHandoff) setChatModeHandoff(null)
  }, [chatModeHandoff, liveChatModeHandoff])
  const handleToggleViewMode = useCallback((cause) => {
    const ws = workspaceStateRef.current.ws
    const leavingBuilder = ws.viewMode !== 'single'
    const requestedTo = leavingBuilder ? 'single' : 'panes'
    const to = paneModel.setViewMode(ws, requestedTo).viewMode
    // Builder has no empty state. The model seeds an empty tree from Standard's
    // current screen; only the New Chat landing has no concrete tab to seed. Do
    // not arm a browser scene or twist the logo for that honest no-op.
    if (to === ws.viewMode) {
      return { animated: false, totalMs: 0, transitionId: null, to, changed: false }
    }
    const plan = deriveModeSnapshotPlan({ workspace: ws, projection, contentRect })

    // One browser-owned scene transaction commits BOTH durable authorities. The
    // old world is captured first; React then renders the final world once, and the
    // browser animates settled snapshots. No temporary underlay, live FLIP, divider
    // fade, or second projection commit exists for the panes to race against.
    return modeView.run({
      direction: leavingBuilder ? 'exit' : 'enter',
      to,
      cause,
      plan,
      update: () => {
        // React may restore the incoming world before the outgoing world's
        // layout effects save. Sample the painted chat before either changes.
        const pair = oneChatModeHandoff(
          workspaceStateRef.current.ws,
          // The reducer's own destination: leaving Builder also hands Standard
          // the focused Builder tab, which setViewMode alone would not.
          paneModel.workspaceReducer(workspaceStateRef.current, { type: 'SET_VIEW_MODE', mode: to }).ws,
        )
        // Only this one chat is open, so its world's painted surface is it.
        const mode = pair
          ? captureChatModePosition(
              contentElRef.current?.querySelector(`[data-chat-surface="painted"][data-chat-world="${
                leavingBuilder ? BUILDER_CHAT_WORLD : STANDARD_CHAT_WORLD}"] .chat__scroll`),
              (leavingBuilder ? -1 : 1) * paneModel.stripH(),
            )
          : null
        setChatModeHandoff(mode ? { to: pair.to, mode } : null)
        dispatchWorkspace({ type: 'SET_VIEW_MODE', mode: to })
      },
    })
  }, [dispatchWorkspace, modeView, projection, contentRect, contentElRef])
  // The single-tap navigation toggle passed to ShellBrand (which owns the logo
  // gesture and static Builder cue). The HOLD / swipe / Shift+Enter mode toggle is
  // handleToggleViewMode above, passed to ShellBrand as onToggleMode.
  const handleToggleNavigation = useCallback(() => {
    if (persistentDrawer) {
      const nextOpen = !desktopSidebarOpen
      // A project in front keeps the sidebar's space either way.
      primeDesktopSidebarContentRect(nextOpen && !projectFocus)
      // The logo on a peeking sidebar pins it open.
      setSidebarPeek(false)
      setDesktopSidebarOpen(nextOpen)
      return
    }
    drawerOpen ? closeDrawer() : openDrawer()
  }, [
    persistentDrawer,
    projectFocus,
    desktopSidebarOpen,
    primeDesktopSidebarContentRect,
    setDesktopSidebarOpen,
    drawerOpen,
    closeDrawer,
    openDrawer,
  ])
  // The list the sidebar is asked to show. A fresh object asks again.
  const [drawerListRequest, setDrawerListRequest] = useState(null)
  // Open the sidebar on its Shared list, for a notice about an invitation
  // waiting there. A project in front takes the sidebar's place on a wide
  // screen, so it steps back to Projects first.
  const openSharedChatsRef = useRef(null)
  openSharedChatsRef.current = () => {
    if (projectFocus) navTo('projects')
    setDrawerListRequest({ tab: 'shared' })
    if (!(persistentDrawer ? desktopSidebarOpen : drawerOpen)) handleToggleNavigation()
  }
  useEffect(() => {
    if (bootRouteApplied && deepLink?.drawer === 'shared') openSharedChatsRef.current()
  }, [bootRouteApplied])
  useWorkspaceDrag({
    contentElRef,
    sceneInputsRef,
    workspaceStateRef,
    dispatchWorkspace,
    labelForTabRef,
    dragActiveRef,
    drawerOpenRef,
    drawerRowGesturesRef,
    closeDrawer,
    openDrawer,
    tabMenuGestureRef,
    onPreviewBuilder: onModeDragPreview,
  })

  // ── Workspace undo chord (design §3.5) ────────────────────────────────────
  // Workspace changes are silent. Undo remains available through Cmd/Ctrl+Z
  // while focus is outside an editor.
  // Cmd/Ctrl+Z restores the single-slot pre-mutation snapshot while no input is
  // focused (design §3.5). Flag-gated; a text field's own undo always wins.
  // Documented limitation (PR3): key events do not cross the iframe boundary, so
  // the chord is inert while a cross-origin app iframe holds focus — in that
  // case click into the shell chrome (a strip tab or the divider) first, then
  // press the chord.
  const applyWorkspaceUndo = useCallback(({ reopenOnly = false } = {}) => {
    const wsState = workspaceStateRef.current
    const undoSlot = wsState.undo
    if (!undoSlot || (reopenOnly && !undoSlot.reopenable)) return false
    // A mode-restoring undo (single-leaf drop, empty-builder auto-return) routes
    // through the controller FIRST (INV 2/3) so its re-entry/exit deal fires as
    // one gesture, not a passive sync a render later.
    const restoredMode = undoSlot.restoreViewMode
      ? undoSlot.ws.viewMode : wsState.ws.viewMode
    if (restoredMode !== wsState.ws.viewMode) {
      const scene = sceneInputsRef.current
      const paneWorld = restoredMode === 'panes' ? undoSlot.ws : wsState.ws
      const paneProjection = restoredMode === 'panes'
        ? paneModel.projectLayout(paneWorld, scene.mode, scene.contentRect)
        : scene.projection
      const plan = deriveModeSnapshotPlan({
        workspace: paneWorld,
        projection: paneProjection,
        contentRect: scene.contentRect,
      })
      modeView.run({
        direction: restoredMode === 'panes' ? 'enter' : 'exit',
        to: restoredMode,
        cause: 'undo',
        plan,
        update: () => {
          dispatchWorkspace({ type: 'UNDO_LAST' })
        },
      })
      return true
    }
    dispatchWorkspace({ type: 'UNDO_LAST' })
    return true
  }, [dispatchWorkspace, modeView])

  useEffect(() => {
    const onKey = (e) => {
      if (!undoKeyPressed(e) || isEditableTarget(document.activeElement)) return
      e.preventDefault()
      applyWorkspaceUndo()
    }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [applyWorkspaceUndo])

  const shortcutFocusedPane = workspace.panes[workspace.focusedPaneId] || null
  const shortcutBuilderActive = workspace.viewMode === 'panes'
  const shortcutActions = {
    'search.open': {
      run: () => {
        notificationCenterActionsRef.current?.openSearch()
        return true
      },
    },
    'shortcuts.open': {
      run: () => {
        notificationCenterActionsRef.current?.toggleShortcuts()
        return true
      },
    },
    'chat.new': {
      run: () => {
        startUserChat()
        return true
      },
    },
    'tab.newChat': {
      run: () => {
        const ws = workspaceStateRef.current.ws
        if (ws.viewMode === 'single') {
          const transition = handleToggleViewMode('shortcut')
          if (!transition.changed) return false
        }
        startUserNewChatPresentation({ forceNew: true })
        return true
      },
    },
    'tab.close': {
      enabled: shortcutBuilderActive && !!shortcutFocusedPane?.activeTabKey,
      unavailableReason: 'Open Builder to close an active tab.',
      run: () => {
        const ws = workspaceStateRef.current.ws
        const pane = ws.panes[ws.focusedPaneId]
        if (ws.viewMode !== 'panes' || !pane?.activeTabKey) return false
        dispatchWorkspace({ type: 'CLOSE_TAB', tabKey: pane.activeTabKey })
        return true
      },
    },
    'workspace.reopenClosed': {
      enabled: workspaceStateRef.current.undo?.reopenable === true,
      unavailableReason: 'Close a tab or pane first.',
      run: () => applyWorkspaceUndo({ reopenOnly: true }),
    },
    'pane.newChat': {
      run: () => {
        void openNewChatPane()
        return true
      },
    },
    'pane.close': {
      enabled: shortcutBuilderActive && !!shortcutFocusedPane,
      unavailableReason: 'Open Builder to close a pane.',
      run: () => {
        const ws = workspaceStateRef.current.ws
        if (ws.viewMode !== 'panes' || !ws.panes[ws.focusedPaneId]) return false
        dispatchWorkspace({ type: 'CLOSE_PANE', paneId: ws.focusedPaneId })
        return true
      },
    },
    'history.back': { run: navigateBackward },
    'history.forward': { run: navigateForward },
  }
  const {
    commands: shellCommands,
    frameBindings: shellFrameShortcuts,
    runAction: runShellShortcut,
  } = useShellShortcuts(shortcutActions)

  // Ids of apps that appeared in the fetched list AFTER this session's
  // baseline — the drawer renders a subtle accent dot until each is opened.
  const [newAppIds, setNewAppIds] = useState(() => new Set())
  const appAttentionSet = useMemo(
    () => appAttentionIds(apps, newAppIds, visibleAppIds),
    [apps, newAppIds, visibleAppIds],
  )
  // Report the owner's timezone so fixed-time app schedules fire at that
  // wall time for them. Automated browsers (agent screenshots) run on the
  // server's clock and do not speak for the owner, so they never report.
  useEffect(() => {
    if (isSharedBrowserAccess) return
    if (typeof navigator !== 'undefined' && navigator.webdriver) return
    let zone = ''
    try { zone = Intl.DateTimeFormat().resolvedOptions().timeZone || '' } catch (_) {}
    if (zone) api.owner.timezone.save(zone).catch(() => {})
  }, [isSharedBrowserAccess])
  // First-sign-in walkthrough. The query result is the source of
  // truth — backend persists completion via
  // POST /api/owner/walkthrough/complete. We render the overlay iff
  // the query has resolved AND `completed` is false; both gates
  // matter (rendering before resolution shows a flash for users who
  // are already past it).
  const walkthroughQuery = ownerQueries.walkthrough.useQuery({ enabled: !isSharedBrowserAccess })
  let visualContentOnly = false
  if (!isSharedBrowserAccess) {
    try {
      visualContentOnly = sessionStorage.getItem('mobius:visual-content-only') === '1'
    } catch (_) {}
  }
  const showWalkthrough = !isSharedBrowserAccess && !visualContentOnly
    && walkthroughQuery.isFetched
    && walkthroughQuery.data
    && !walkthroughQuery.data.completed

  // Local streaming ids come from the mounted ChatView immediately at send
  // time. The run-lifecycle owner merges those with durable
  // `running` flags from /api/chats, so drawer dots survive navigation,
  // reloads, and PWA reopen even when the streaming ChatView is unmounted.
  // A fresh reconnect also retires local starts whose finish event was missed;
  // otherwise the optimistic half of this union can outlive server truth.
  // attentionChatIds is separate: it marks a background-finished chat until
  // the user opens it, without pretending the turn is still streaming.
  const [attentionChatIds, setAttentionChatIds] = useState(() => new Set())
  const {
    chatRunSignalFor,
    markChatRunActivity,
    markChatRunFinished,
    markChatRunReconcile,
    markStreamingAcknowledged: markStreamingAcknowledgedState,
    markStreamingEnd,
    markStreamingStart: markStreamingStartState,
    reconcileLocalChatRuns,
    streamingChatIds,
    streamingChatIdsRef,
  } = useShellChatRunLifecycle(chats)
  const clearChatAttention = useCallback((chatId) => {
    if (!chatId) return
    setAttentionChatIds(prev => {
      if (!prev.has(chatId)) return prev
      const next = new Set(prev)
      next.delete(chatId)
      return next
    })
  }, [])
  // Apps whose key request waits for the owner: the app list marks them as
  // needing the owner, and the request is asked when they open the app.
  const keysForApps = useKeys({ enabled: !isSharedBrowserAccess })
  const keyWaitingAppIds = useMemo(() => appsWaitingForKeys(keysForApps.data), [keysForApps.data])
  const ownerInputChatIds = useMemo(() => {
    const next = new Set()
    for (const chat of chats) {
      if (chatWaitsOnOwner(chat)) next.add(chat.id)
    }
    return next
  }, [chats])
  // Each project's live line, keyed by project id, read from the drawer's own
  // chat rows (which carry their project) rather than the projects list's
  // chats. Needs you wins over Working, matching a single chat's precedence.
  const projectLiveStates = useMemo(() => {
    const next = new Map()
    for (const chat of chats) {
      const projectId = chat.project?.id
      if (projectId == null) continue
      const key = String(projectId)
      if (ownerInputChatIds.has(chat.id)) next.set(key, 'needs')
      else if (streamingChatIds.has(chat.id) && next.get(key) !== 'needs') next.set(key, 'working')
    }
    return next
  }, [chats, ownerInputChatIds, streamingChatIds])
  const failureChatIds = useMemo(
    () => failedChatIds(chats, visibleChatIds),
    [chats, visibleChatIds],
  )
  const {
    updateAvailable: shellUpdateAvailable,
    markShellUpdateAvailable,
    applyShellUpdate,
    reloadShell,
  } = useShellUpdateController({
    win: window,
    doc: document,
    nav: navigator,
    storage: tabStorage,
    sharedBrowserAccess: Boolean(sharedBrowserAccess),
    queryClient,
    persistWorkspaceSnapshot,
    workspaceStateRef,
    activeViewRef,
    drawerOpenRef,
  })

  // Stable callbacks for ChatView — identity must not change across
  // renders or ChatView's onStreamEnd-handler memoization breaks. The
  // synchronous ref lets reconnect reconciliation observe a send in the same
  // frame, while React state remains the rendering owner.
  const markStreamingStart = useCallback((chatId) => {
    if (!chatId) return
    const key = String(chatId)
    markStreamingStartState(key)
    clearChatAttention(key)
  }, [clearChatAttention, markStreamingStartState])
  const markStreamingAcknowledged = useCallback((chatId) => {
    if (!chatId) return
    const key = String(chatId)
    markStreamingAcknowledgedState(key)
    clearChatAttention(key)
  }, [clearChatAttention, markStreamingAcknowledgedState])

  // Clear the attention dot for EVERY visible chat pane — membership in the
  // visible set, not equality with one global id (design §2 M13).
  useEffect(() => {
    for (const cid of visibleChatIds) clearChatAttention(cid)
  }, [visibleChatIds, clearChatAttention])

  // Opening a chat acknowledges only the exact failure version the current
  // list exposed. A newer failure that races this request remains unseen.
  const chatFailureAckRef = useRef(new Set())
  useEffect(() => {
    for (const rawId of visibleChatIds) {
      const chatId = String(rawId)
      const chat = chats.find(row => String(row.id) === chatId)
      if (!chat?.has_unseen_failure || !chat?.unseen_failure_version) continue
      const observedVersion = chat.unseen_failure_version
      acknowledgeChatFailure({
        chatId,
        activityVersion: observedVersion,
        inFlight: chatFailureAckRef.current,
        request: api.chats.markFailureSeen,
        clearCached: (seenChatId, seenThroughVersion) => {
          queryClient.setQueryData(
            chatQueries.keys.all,
            rows => withChatFailureSeen(
              rows, seenChatId, seenThroughVersion,
            ),
          )
        },
        restoreServerTruth: () => chatQueries.list.invalidate(queryClient),
      })
    }
  }, [visibleChatIds, chats, queryClient])

  // New-app arrival dot. `appBaselineRef` holds every id the session has
  // already accounted for (the apps present at the first live fetch, plus any
  // arrival we've since flagged), so a freshly built or App-Store-installed
  // app — which lands at the bottom of the oldest-first drawer list with no
  // affordance — gets a subtle accent dot until it's opened. Separate from
  // `seenAppIdsRef`, which starts empty and drives eviction: keying the dot
  // off that would mark every app "new" on first boot.
  const appBaselineRef = useRef(null)
  const clearAppAttention = useCallback((appId) => {
    setNewAppIds(prev => withoutAppFlagged(prev, appId))
  }, [])
  // The detection effect lives beside the apps-eviction effect below, where
  // `appsLiveFetched` is in scope. Opening an app clears its dot on any path
  // (drawer tap, back-nav, moebius:open-app) because it keys on the active
  // canvas rather than a single onSelect handler.
  useEffect(() => {
    for (const id of visibleAppIds) clearAppAttention(Number(id))
  }, [visibleAppIds, clearAppAttention])

  // Opening an app acknowledges its durable background activity. Optimistic
  // cache clearing removes the dot immediately; server truth is restored on a
  // failed request. In-flight keys include the observed activity version:
  // duplicate renders share one request, while genuinely newer activity can
  // be acknowledged independently without waiting for an older request.
  const appActivityAckRef = useRef(new Set())
  useEffect(() => {
    for (const rawId of visibleAppIds) {
      const appId = Number(rawId)
      if (Number.isNaN(appId)) continue
      const app = apps.find(row => Number(row.id) === appId)
      if (!app?.has_unseen_activity || !app?.unseen_activity_version) continue
      const observedActivityVersion = app.unseen_activity_version
      const appCreatedAt = app.created_at
      acknowledgeAppActivity({
        appId,
        activityVersion: observedActivityVersion,
        appCreatedAt,
        inFlight: appActivityAckRef.current,
        request: api.apps.markActivitySeen,
        confirmSeen: (seenAppId, seenThroughVersion) => {
          rememberSeenAppActivity(
            appActivitySeenThroughRef.current, seenAppId, appCreatedAt, seenThroughVersion,
          )
        },
        clearCached: (seenAppId, seenThroughVersion) => {
          queryClient.setQueryData(
            appQueries.keys.all,
            rows => withAppActivitySeen(rows, seenAppId, seenThroughVersion, appCreatedAt),
          )
        },
        restoreServerTruth: () => appQueries.list.invalidate(queryClient),
      })
    }
  }, [visibleAppIds, apps, queryClient])

  // Immersive games request OS fullscreen to also drop the Android status bar
  // and paint under its cutout (installed iOS keeps its opaque status bar) —
  // but ENTER must come from the app, because the
  // Fullscreen API needs the user gesture, and the gameplay tap lands in the
  // app's iframe, not here (see the building-apps "immersive" notes). EXIT
  // needs no gesture, so the shell owns it: when immersive is released (app
  // switch, exit button, or leaving the canvas) we drop fullscreen from the
  // top document. Guarded on fullscreenElement so we never call
  // exitFullscreen() with nothing fullscreen (it would reject). Fullscreen and
  // immersive are loosely coupled on purpose — a system swipe that exits
  // fullscreen leaves immersive applied (bar stays hidden); the app re-enters
  // on the next tap. iOS has no element fullscreen, so this is a no-op there.
  useEffect(() => {
    if (immersiveActive) return
    if (typeof document !== 'undefined' && document.fullscreenElement) {
      document.exitFullscreen?.().catch(() => {})
    }
  }, [immersiveActive])

  // Passive auth-status check. Reads /api/auth/providers/status with
  // a 5-minute TanStack cache + a visibilitychange-driven invalidation.
  // Drives the small warning dot on the drawer's Settings row when local
  // provider credentials are missing or their status cannot be checked.
  const providerAuth = useProviderAuthStatus()
  // Marks the same row when an automatic update left the owner a step to take.
  const updateNeedsOwner = useUpdateNeedsOwner()

  // The warm LRU is now maintained by the synchronous cache-derivation effect
  // above (keyed on visibleAppIds), which pins every visible app and retires an
  // evicted frame's history before unmount. No separate activeAppId-rotation
  // effect is needed.

  // New-app dot detection (state + open-clear live up beside the chat
  // attention machinery). First live list = the session baseline; anything
  // appearing after it is a genuine arrival and gets flagged.
  useEffect(() => {
    if (!appsLiveFetched) return
    const ids = apps.map(a => a.id)
    if (appBaselineRef.current === null) {
      appBaselineRef.current = new Set(ids.map(Number))
      return
    }
    const fresh = freshAppIds(appBaselineRef.current, ids)
    if (fresh.length === 0) return
    for (const id of fresh) appBaselineRef.current.add(id)
    setNewAppIds(prev => withAppsFlagged(prev, fresh))

    // Durable-list fallback for a live-preview event missed during reconnect.
    // Convert server relationships into the same pane-neutral
    // requests used by the live event path; the flat resolver is only today's
    // one-pane projection.
    const builtArrivals = freshChatBuiltApps(apps, fresh)
    if (builtArrivals.length > 0) {
      placeInWorkspace(workspaceRequestsForBuiltApps(builtArrivals))
    }
  }, [apps, appsLiveFetched, placeInWorkspace])

  usePushSubscription()
  useNativePush()

  // Share live-required reads without coupling callback identity to query updates.
  // Best-effort callers retain their current UI on failure; reconnecting chats
  // use the rejecting read below so stale data cannot complete their barrier.
  const refreshApps = useCallback(({ timeoutMs, signal } = {}) => {
    return fetchFreshShellList(queryClient, appQueries, {
      timeoutMs, signal, reconcile: reconcileApps,
    }).catch(() => queryClient.getQueryData(appQueries.keys.all) || [])
  }, [queryClient, reconcileApps])
  const fetchFreshChats = useCallback(({ timeoutMs = SYSTEM_RECONNECT_LIST_TIMEOUT_MS, signal } = {}) => {
    return fetchFreshShellList(queryClient, chatQueries, {
      timeoutMs, signal, reconcile: reconcileCreatedChats,
    })
  }, [queryClient, reconcileCreatedChats])
  // Archive controls can be pressed again before the previous request settles.
  // Keep the latest visual intent while serializing only this chat's writes.
  const refreshChats = useCallback(() => {
    return fetchFreshChats()
      .catch(() => queryClient.getQueryData(chatQueries.keys.all) || [])
  }, [fetchFreshChats, queryClient])
  const projectChatList = useCallback((project) => {
    queryClient.setQueryData(chatQueries.keys.all, current => {
      const next = project(Array.isArray(current) ? current : [])
      chatsRef.current = next
      return next
    })
  }, [queryClient])
  // Run and wait events each change a few rows. Re-reading the complete list
  // per event sent ~1 MB to every open window while agents worked, so events
  // refresh just their rows (see chatRowRefresh.js for the ordering rules).
  const chatRowRefreshRef = useRef(null)
  useEffect(() => {
    const refresh = createChatRowRefresh({
      readRows: async (ids, signal) => jsonOrThrow(
        await api.chats.rows(ids, { cache: 'no-store', signal }), 'chat rows fetch failed:',
      ),
      applyRows: (ids, fresh) => {
        const visible = withPendingChatArchives(fresh, archiveActionsRef.current)
        projectChatList(rows => reconcileCreatedChats(
          withRefreshedChatRows(rows, ids, visible),
        ))
        // Scoped reads never refill the offline list copy; drop the stale one so
        // a cold offline start keeps the fresher persisted list.
        void invalidateShellListCache('chats')
      },
      refreshAll: refreshChats,
      // Every list read: the query's own, fetchFreshShellList's and paging.
      ...chatQueries.list.reads,
      batchMs: CHAT_ROW_REFRESH_BATCH_MS,
    })
    chatRowRefreshRef.current = refresh
    return () => refresh.cancel()
  }, [projectChatList, queryClient, reconcileCreatedChats, refreshChats])
  const refreshChatRows = useCallback(
    chatId => chatRowRefreshRef.current?.request(chatId), [],
  )
  const markChatOwnerActivity = useCallback((chatId) => {
    const at = new Date().toISOString()
    projectChatList(rows => withChatOwnerActivity(rows, chatId, at))
  }, [projectChatList])
  const markChatRunState = useCallback((chatId, running) => {
    // A run is not necessarily a new owner message: a waiting chat can resume
    // itself, and background work can start without the owner touching the
    // conversation. Keep the immediate activity indicator, but let the
    // authoritative list read below own Recents ordering.
    projectChatList(rows => withChatRunState(rows, chatId, running))
  }, [projectChatList])
  const markChatOwnerInput = useCallback((chatId, change) => {
    projectChatList(rows => withChatOwnerInput(rows, chatId, change))
  }, [projectChatList])
  const applyChatRenameEvent = useCallback((event) => {
    chatRenameGuardsRef.current.set(String(event.chatId), {
      title: event.title,
      updatedAt: event.updatedAt,
      activityAt: event.activityAt,
    })
    projectChatList(rows => withChatRename(rows, event.chatId, {
      title: event.title,
      updatedAt: event.updatedAt,
      activityAt: event.activityAt,
    }))
    const projectChat = projectChatLookup[String(event.chatId)]
    if (projectChat) {
      queryClient.setQueryData(
        projectQueries.keys.chats(projectChat.projectId),
        rows => withChatRename(Array.isArray(rows) ? rows : [], event.chatId, {
          title: event.title,
          updatedAt: event.updatedAt,
          activityAt: event.activityAt,
        }),
      )
      queryClient.setQueryData(projectQueries.keys.all, rows => (
        Array.isArray(rows)
          ? rows.map(project => String(project.id) === projectChat.projectId
            ? {
              ...project,
              chats: withChatRename(
                Array.isArray(project.chats) ? project.chats : [],
                event.chatId,
                {
                  title: event.title,
                  updatedAt: event.updatedAt,
                  activityAt: event.activityAt,
                },
              ),
            }
            : project)
          : rows
      ))
    }
  }, [projectChatList, projectChatLookup, queryClient])

  const confirmChatDeleted = useCallback((id) => {
    const sid = String(id)
    chatRenameGuardsRef.current.delete(sid)
    const projectChat = projectChatLookup[sid]
    rememberConfirmedDeletion(deletedChatIdsRef.current, sid)
    recentlyCreatedChatsRef.current.delete(sid)
    // Standard may still hold it behind an app (parkedChatOwners).
    setPresentedChatBySurface(prev => {
      const next = new Map([...prev].filter(([, chatId]) => String(chatId) !== sid))
      return next.size === prev.size ? prev : next
    })
    queryClient.setQueryData(chatQueries.keys.all, current => {
      const next = withoutConfirmedDeletions(
        Array.isArray(current) ? current : [],
        deletedChatIdsRef.current,
      )
      chatsRef.current = next
      return next
    })
    if (projectChat) {
      queryClient.setQueryData(
        projectQueries.keys.chats(projectChat.projectId),
        rows => (Array.isArray(rows)
          ? rows.filter(chat => String(chat.id) !== sid)
          : rows),
      )
      queryClient.setQueryData(projectQueries.keys.all, rows => (
        Array.isArray(rows)
          ? rows.map(project => String(project.id) === projectChat.projectId
            ? {
              ...project,
              chats: (project.chats || []).filter(chat => String(chat.id) !== sid),
            }
            : project)
          : rows
      ))
    }
  }, [projectChatLookup, queryClient])

  // Archive state is owner filing. Keep rapid toggles in intent order; an
  // older failure must not roll back a newer action's optimistic projection.
  // The final scoped read settles the row from server truth in every case.
  const setChatArchived = useCallback(async (chatId, archived, { undoable = true } = {}) => {
    const sid = String(chatId)
    // A chat this list has not read yet (one just created on a project page)
    // is filed the same way; the scoped read after the write brings its row in.
    const previous = chatsRef.current.find(row => String(row?.id) === sid)
    const intent = {
      archivedAt: archived ? (previous?.archived_at || new Date().toISOString()) : null,
      pinnedAt: archived ? null : (previous?.pinned_at ?? null),
    }
    const token = Symbol(sid)
    archiveActionsRef.current.set(sid, { token, ...intent })
    projectChatList(rows => withChatArchive(rows, sid, intent))
    const prior = archiveRequestsRef.current.get(sid) || Promise.resolve()
    const request = prior.catch(() => {}).then(() => (
      archived ? api.chats.archive(sid) : api.chats.unarchive(sid)
    ))
    archiveRequestsRef.current.set(sid, request)
    let committed = false
    let unreachable = false
    try {
      const response = await request
      committed = response.ok
    } catch (error) {
      // The client already resent once after a dropped connection; a
      // TypeError here means the server could not be reached at all.
      unreachable = error instanceof TypeError
    }
    if (archiveActionsRef.current.get(sid)?.token !== token) return false
    archiveActionsRef.current.delete(sid)
    archiveRequestsRef.current.delete(sid)
    refreshChatRows(sid)
    if (!committed) {
      const reason = unreachable ? 'Möbius couldn’t be reached' : 'Möbius hit an error'
      notifyShell(`Couldn’t ${archived ? 'archive' : 'restore'} that chat: ${reason}.`, {
        variant: 'error',
        // Shares the success notice's key: a retry's own notice (success with
        // Undo, or a fresh failure) replaces this one. A retry is a new
        // action, so it is undoable even when the failed attempt was an Undo.
        noticeKey: `chat-archive:${sid}`,
        action: {
          label: 'Try again',
          onAction: () => setChatArchived(sid, archived),
        },
      })
      return false
    }
    if (!undoable) return true
    // Keep only the latest action for this chat available in Notifications.
    notifyShell(archived ? 'Chat archived' : 'Chat restored', {
      noticeKey: `chat-archive:${sid}`,
      action: {
        label: 'Undo',
        onAction: () => {
          const current = chatsRef.current.find(row => String(row?.id) === sid)
          if (!current || Boolean(current.archived_at) !== archived || archiveActionsRef.current.has(sid)) {
            throw new Error('This chat has changed since that action. Use its current archive or restore control.')
          }
          return setChatArchived(sid, !archived, { undoable: false })
        },
      },
    })
    return true
  }, [projectChatList, refreshChatRows, notifyShell])
  const archivedChatIds = useMemo(() => new Set(
    chats.filter(row => row?.archived_at).map(row => String(row.id)),
  ), [chats])
  const pinnedChatIds = useMemo(() => new Set(
    pins.projectedItems.chats.filter(row => row?.pinned_at).map(row => String(row.id)),
  ), [pins.projectedItems])

  const confirmAppDeleted = useCallback((id) => {
    const sid = String(id)
    rememberConfirmedDeletion(deletedAppIdsRef.current, sid)
    queryClient.setQueryData(appQueries.keys.all, current => {
      const next = withoutConfirmedDeletions(
        Array.isArray(current) ? current : [],
        deletedAppIdsRef.current,
      )
      appsRef.current = next
      return next
    })
  }, [queryClient])

  const confirmChatRecovered = useCallback((id) => {
    forgetConfirmedDeletion(deletedChatIdsRef.current, id)
    const projectChat = projectChatLookup[String(id)]
    if (projectChat) {
      void queryClient.invalidateQueries({
        queryKey: projectQueries.keys.chats(projectChat.projectId), exact: true,
      })
    }
  }, [projectChatLookup, queryClient])

  const confirmChatIdentityIsLive = useCallback((id) => (
    forgetConfirmedDeletionIfExists(
      deletedChatIdsRef.current,
      id,
      chatId => probeDeletion(`/chats/${encodeURIComponent(chatId)}`),
    )
  ), [])

  const confirmAppRecovered = useCallback((id) => {
    forgetConfirmedDeletion(deletedAppIdsRef.current, id)
  }, [])

  const confirmAppIdentityIsLive = useCallback((id) => (
    forgetConfirmedDeletionIfExists(
      deletedAppIdsRef.current,
      id,
      appId => probeDeletion(`/apps/${encodeURIComponent(appId)}`),
    )
  ), [])

  const reconcileDeletedAppIdentities = useCallback(() => Promise.all(
    [...deletedAppIdsRef.current].map(confirmAppIdentityIsLive),
  ), [confirmAppIdentityIsLive])

  const reconcileDeletedChatIdentities = useCallback(() => Promise.all(
    [...deletedChatIdsRef.current].map(confirmChatIdentityIsLive),
  ), [confirmChatIdentityIsLive])

  // The one way the shell opens Settings for someone else (a mini-app, the
  // agent's open_item, a notification tap, a chat link): navigate there and
  // focus a known section, or open a whole page such as one provider's.
  // Navigation only; every action inside Settings stays the owner's.
  const openSettingsSection = useCallback((section, { page = null } = {}) => {
    setSettingsFocusTarget(settingsFocusRequest(section, { page }))
    if (activeViewRef.current !== 'settings') navToRef.current('settings')
  }, [activeViewRef])
  // What's new after an update (lib/whatsNew.js): one bell notice per entry,
  // until the owner has seen it there or used its action.
  useEffect(() => {
    const timer = setTimeout(() => {
      for (const entry of unseenWhatsNew()) {
        const seen = () => markWhatsNewSeen(entry.id)
        notifyShell(entry.title, {
          noticeKey: `whats-new:${entry.id}`,
          body: entry.body,
          onSeen: seen,
          action: entry.settingsPage ? {
            label: entry.actionLabel,
            doneStatus: 'Opened',
            onAction: () => {
              seen()
              notificationCenterActionsRef.current?.close?.()
              openSettingsSection(null, { page: entry.settingsPage })
              return true
            },
          } : undefined,
        })
      }
    }, 1500)
    return () => clearTimeout(timer)
  }, [notifyShell, openSettingsSection])
  const openCreditsSettings = useCallback(() => {
    openSettingsSection(null, { page: 'credits' })
  }, [openSettingsSection])
  // The chat picker only offers built-in providers here (providerSetupTarget).
  const openProviderSettings = useCallback((providerId) => {
    openSettingsSection(null, { page: providerId })
  }, [openSettingsSection])

  const { openAppWithIntent, handleChatInternalNav: handleAppOrChatLink } = useAppIntentNavigation({
    appsRef,
    refreshApps,
    notifyShell,
    setAppIntents,
    navToRef,
    requestComposer,
    openSettingsSection,
  })

  // The line the latest file link asked for. A fresh object asks again.
  const [fileReveal, setFileReveal] = useState(() => {
    const url = new URL(window.location.href)
    return { path: workspaceFileLink(url), line: workspaceFileLine(url) }
  })
  const handleChatInternalNav = useCallback((url, composer) => {
    const filePath = workspaceFileLink(url)
    if (!filePath) return handleAppOrChatLink(url, composer)
    if (sharedBrowserAccess) return
    const contentRect = contentRectRef.current
    setFileReveal({ path: filePath, line: workspaceFileLine(url) })
    navToRef.current('file', { filePath, contentRect })
  }, [contentRectRef, handleAppOrChatLink, sharedBrowserAccess])

  const openProjectTarget = useProjectTarget({
    initialId: deepLink?.view === 'project' ? deepLink.projectId : null,
    findProject: id => projectsRef.current.find(row => String(row.id) === String(id))
      || (remoteProjectInvite(id) ? { id: String(id) } : null),
    projects,
    listSettled: projectsQuery.isSuccess && !projectsQuery.isFetching,
    bootRouteApplied,
    navigationEpochRef,
    open: project => openProjectRef.current(project),
    openList: () => navToRef.current('projects'),
  })

  const openShellTarget = useCallback((target) => {
    openProjectTarget(target?.view === 'project' ? target.projectId : null)
    if (target?.view === 'settings') {
      openSettingsSection(target.section)
    } else if (target?.view === 'canvas') {
      void openAppWithIntent(target.app, target.intent)
    } else if (target?.view === 'chat') {
      if (target.focusQuestion === true) requestChatQuestionReveal(target.chatId, target.questionId)
      navToRef.current('chat', { chatId: target.chatId })
      if (target.focusComposer === true && supportsDesktopPaneComposerFocus()) {
        requestComposer(target.chatId, { focus: true })
      }
    } else if (target?.view === 'projects') {
      navToRef.current('projects')
    } else if (target?.view === 'shared-chats') {
      openSharedChatsRef.current()
    }
  }, [openAppWithIntent, openProjectTarget, openSettingsSection, requestComposer])

  const coldDeepLinkHandledRef = useRef(false)
  useEffect(() => {
    if (coldDeepLinkHandledRef.current) return
    if (deepLink?.view !== 'canvas' || !deepLink.app) return
    coldDeepLinkHandledRef.current = true
    if (Number.isFinite(deepLink.appId)) {
      // useNavigation owns numeric cold-boot navigation and its single history
      // edge. Shell only queues the opaque intent for the already-opened app.
      const intent = typeof deepLink.intent === 'string' ? deepLink.intent.trim() : ''
      if (intent) {
        setAppIntents((prev) => ({
          ...prev,
          [String(deepLink.appId)]: { intent, nonce: Date.now() },
        }))
      }
      return
    }
    // Navigation cannot resolve a slug without the apps list. If that requires
    // a refresh, abandon the delayed open after any intervening shell route.
    const startedAtEpoch = navigationEpochRef.current
    void openAppWithIntent(
      deepLink.app,
      deepLink.intent,
      () => navigationEpochRef.current === startedAtEpoch,
    )
  }, [navigationEpochRef, openAppWithIntent])

  // Route a mini-app crash report to the chat that built the app (its
  // `chat_id`), falling back to a new chat when that chat was deleted or
  // cannot take a draft. The report is added after the owner's unsent DRAFT
  // there (never sent, never replacing it) so the owner reviews before
  // sending. AppCanvas forwards ONLY its LIVE frame's app-error here (it
  // swallows a hidden incoming preview frame's), so there is no window-level
  // e.source guard to make — source attribution now lives entirely in
  // AppCanvas. This stable callback reads the live apps/chats through
  // refs and calls the current newChat through `newChatRef`, so its identity
  // never changes and AppCanvas's message listener (which deps on it) never
  // re-registers. Its dependencies are stable owners rather than render data.
  const handleAppError = useCallback((appId, error, chatId) => {
    const appEntry = appsRef.current.find(a => String(a.id) === String(appId))
    const appName = appEntry?.name || `app ${appId}`
    const report = appCrashReportDraft(appName, error)
    const buildingChatId = appReportChatId(appEntry, chatId)
    const buildingChat = buildingChatId
      && chatsRef.current.find(c => c.id === buildingChatId)
    const reportInNewChat = () => newChatRef.current?.({ draft: report, forceNew: true })
    if (buildingChat) {
      // Open the building chat in the crashed app's OWN pane (fallback: focused
      // pane) so a background app's crash report lands beside it (contract §1.4.7).
      const ownerPane = paneModel.paneOf(
        workspaceStateRef.current.ws,
        tabModel.tabKey(tabModel.makeTab('app', appId)),
      )
      // Like an app's draft, the report follows the owner's unsent text there.
      void openChatWithAppDraft(buildingChatId, report, {
        open: draft => {
          navToRef.current('chat', { chatId: buildingChatId, paneId: ownerPane?.id })
          requestComposer(buildingChatId, { draft })
          refreshChats()
        },
        openNew: reportInNewChat,
      }).catch(error => console.error('Opening a chat for the crash report failed.', error))
    } else {
      reportInNewChat()
    }
  }, [refreshChats, requestComposer, workspaceStateRef])

  // AppCanvas owns exact-window attribution and wire-format narrowing for
  // every frame request. This callback owns the workspace outcome only, so the
  // standalone host and workspace cannot drift into separate message routers.
  const handleAppHostRequest = useCallback((appId, request) => {
    return (async () => {
      if (request.type === 'moebius:chat-control') {
        return appChatControllerRef.current(appId, request)
      }
      if (request.type === 'moebius:projects') {
        const { handleAppProjectsRequest } = await import('../../lib/appProjectControl.js')
        const app = appsRef.current.find(row => String(row.id) === String(appId))
        return handleAppProjectsRequest({
          app,
          client: api.projects,
          readJson: jsonOrThrow,
          browseProjects: () => navToRef.current('projects'),
          openProject: project => openProjectRef.current(project),
          publishProjects: rows => {
            projectsRef.current = rows
            queryClient.setQueryData(projectQueries.keys.all, rows)
          },
          onProjectCreated: project => {
            projectsRef.current = [
              project,
              ...projectsRef.current.filter(row => String(row.id) !== String(project.id)),
            ]
            queryClient.setQueryData(projectQueries.keys.all, projectsRef.current)
            void projectQueries.importSources.invalidate(queryClient)
            setProjectRenameId(String(project.id))
          },
        }, request)
      }
      if (request.type === 'moebius:new-chat') {
        await newChatRef.current?.({
          draft: request.draft || undefined,
          forceNew: true,
        })
        return
      }
      if (request.type === 'moebius:open-chat' && request.preview) {
        // Read-only, inside the requesting app's own pane; the panel's Open
        // chat link is the way into the full conversation.
        if (!request.requireExisting) return void showAppChatPreview(appId, request.chatId)
        // An app hidden while the chat's existence was checked shows nothing,
        // so it must not hear that the chat opened.
        let shown = false
        const result = await openExistingChat(request, () => { shown = showAppChatPreview(appId, request.chatId) })
        return result.outcome === 'opened' && !shown ? { outcome: 'unavailable' } : result
      }
      if (request.type === 'moebius:open-chat') {
        const open = draft => {
          if (request.view === 'changes') requestChatChanges(request.chatId)
          navToRef.current('chat', { chatId: request.chatId })
          // Storage covers an unmounted target. The explicit request also updates
          // an already-retained ChatView, whose controlled composer state would
          // otherwise keep showing its old value until a full remount.
          if (draft !== undefined) requestComposer(request.chatId, { draft })
          refreshChats()
        }
        if (request.requireExisting) return openExistingChat(request, open)
        // Do not stage a dead chat and wait for ChatView's later 404 repair:
        // that briefly paints a destination which immediately disappears. The
        // direct resource probe is the shell's authoritative deletion signal.
        // Unknown (offline/timeout/auth) is deliberately not deletion evidence.
        const targetState = await probeDeletion(
          `/chats/${encodeURIComponent(request.chatId)}?limit=1&compact=1`,
        )
        const openNewChat = async () => {
          await newChatRef.current?.({
            draft: request.draft || undefined,
            forceNew: true,
          })
          refreshChats()
        }
        if (targetState === 'deleted') return openNewChat()
        return openChatWithAppDraft(request.chatId, request.draft, { open, openNew: openNewChat })
      }
      if (request.type === 'moebius:open-app') {
        await openAppWithIntent(request.appId, request.intent)
        return
      }
      openSettingsSection(requestedSettingsSection(request.section))
    })()
  }, [openAppWithIntent, openSettingsSection, queryClient, refreshChats, requestComposer, showAppChatPreview])

  const openChatFromAppPreview = useCallback(chatId => {
    navToRef.current('chat', { chatId })
    refreshChats()
  }, [refreshChats])

  // Restore the active chat after Shell mount. Two cache layers can
  // satisfy this effect: (1) the persisted TanStack cache hydrated
  // from IndexedDB (flips `isFetched` to true with `dataUpdatedAt`
  // from the prior session), and (2) the live network fetch.
  //
  // If `prev` (the localStorage-restored activeChatId) is present in
  // the current `chats` list, we keep it immediately — both cache
  // layers agree and there's nothing to wait for. The user's chat
  // stays mounted and ChatView's spacer/scroll restore proceeds
  // without remounting.
  //
  // If `prev` is NOT in the list, we MUST distinguish "the chat
  // genuinely no longer exists" from "the persisted cache is stale
  // and hasn't seen the live list yet". Demoting to chats[0]
  // prematurely (on the stale-cache path) silently switches the
  // user to a different chat, remounts ChatView under a new key,
  // and destroys the spacer state from the previous session.
  // Gate the demotion on `isSuccess && isFetchedAfterMount` — both
  // conditions mean the live fetch has resolved at least once since
  // this Shell mounted. `isFetchedAfterMount` is TanStack's
  // observer-mount-vs-fetch-completion bool, semantically exact for
  // this need. The prior heuristic was `dataUpdatedAt > mountTime`,
  // which was clock-fragile: a same-tick fast response made the
  // strict `>` permanently false, trapping fresh containers in a
  // no-chat / no-ChatView state. The fragility went unnoticed until
  // the offline-feature merge added a SW SWR cache on `/api/chats`,
  // which made same-tick responses the common case and broke
  // auth.setup.mjs on every CI push afterward. Bootstrap (`prev ===
  // null`) is fine to run from either cache layer; ChatView only
  // mounts when a real chatId is set, so there's no premature-
  // remount cost.
  //
  // chatsLoadedRef gates the bootstrap-empty-chat effect below. We
  // flip it as soon as `isFetched` is true (regardless of cache
  // layer): the bootstrap effect's own check (chats.length === 0 &&
  // activeChatId === null) is conservative enough — if persisted
  // chats happen to be empty AND activeChatId is null AND the live
  // fetch confirms the same, creating a bootstrap chat is correct.
  // Holding chatsLoadedRef past first hydration would just delay an
  // already-correct call.
  //
  // Live confirmation: a persisted snapshot hydrates without a mount-time
  // refetch (letSystemStreamOwnListRefresh). The system stream's open barrier
  // reads the list live on every (re)connect and reconnects if that read
  // fails, so `isFetchedAfterMount` flips once it lands and demotion (or
  // confirmation) runs then. Starting a separate read here would begin before
  // the stream's subscription and always be discarded by the barrier.
  useEffect(() => {
    if (!chatsQuery.isFetched) return
    const liveFetched = chatsQuery.isSuccess
      && chatsQuery.isFetchedAfterMount
    const prev = activeChatIdRef.current
    const prevInChats = prev && chats.some(c => c.id === prev)
    if (prevInChats) {
      // Cached data shows `prev` is valid. Keep it mounted as-is so
      // ChatView's scroll/spacer restore proceeds without remounting.
      // The persisted snapshot can be a stale FALSE POSITIVE (a chat
      // deleted in another tab before reload); the stream's live read
      // corrects it within one round-trip of connecting.
      knownExistingOffListChatIdsRef.current.delete(prev)
      chatsLoadedRef.current = true
      return
    }
    if (!prev) {
      // No restored chat target. A null single slot is a deliberate New Chat
      // destination even when historical chats exist; never replace it with chats[0].
      // Builder mode retains its legacy seed into an actually empty focused pane.
      // A zero-chat install waits for the live-confirmed bootstrap effect below so a
      // stale empty list cannot manufacture a server row.
      const ws = workspaceStateRef.current.ws
      const single = ws.viewMode === 'single'
      const focusedPaneEmpty = !ws.panes[ws.focusedPaneId]?.activeTabKey
      if (single && ws.singleScreen == null && chats.length > 0
          && pendingNewChatRef.current == null) {
        requestEmptySingleNewChat()
      } else if (!single && focusedPaneEmpty && chats[0]) {
        applyModeDestination({ view: 'chat', chatId: chats[0].id, appId: null, paneId: ws.focusedPaneId }, { preserveSettings: true })
      }
      chatsLoadedRef.current = true
      return
    }
    if (!liveFetched) {
      // Persisted snapshot is missing `prev` but we haven't heard
      // from the server yet. Hold `prev` as a tentative restore —
      // ChatView mounts on it, and if it's gone server-side, the
      // 404 from ChatView's own fetch surfaces a retryable error
      // instead of a silent chat-switch. The stream's live read
      // re-runs this effect once it lands.
      chatsLoadedRef.current = true
      return
    }
    if (knownExistingOffListChatIdsRef.current.has(prev)) {
      chatsLoadedRef.current = true
      return
    }
    if (newChatIsAllocating(newChatPresentationRef.current, prev)) {
      // New Chat mounted this id before its row exists. Probing now would read
      // "not created yet" as deletion, close the owner's composer mid-typing,
      // and let the empty-slot repair create a second chat.
      chatsLoadedRef.current = true
      return
    }

    // Drawer-list absence is not deletion evidence: /api/chats is a filtered view
    // that hides app-attributed chats and can lag a new chat, and (like every list
    // route) is NetworkFirst, so a stale SW cache fallback reads like live data. Per
    // the platform DELETION-EVIDENCE CONTRACT (probeDeletion), only a direct
    // /api/chats/{id} 404 proves the restored target should be demoted — the same
    // contract the slot-app reconcile above uses, applied to chats.
    let cancelled = false
    const probedChatId = prev
    ;(async () => {
      const verdict = await probeDeletion(`/chats/${encodeURIComponent(probedChatId)}?limit=1`)
      // Stale-guard: the active chat can change while the probe is in flight, so a
      // verdict for an old restore target must never navigate.
      if (cancelled || activeChatIdRef.current !== probedChatId) return
      if (newChatIsAllocating(newChatPresentationRef.current, probedChatId)) return
      if (verdict === 'deleted') {
        knownExistingOffListChatIdsRef.current.delete(probedChatId)
        // The restored chat is genuinely gone: close its tab in its pane. Builder
        // mode may seed a surviving chat into an empty root; an emptied single slot
        // is the explicit New Chat destination owned by dispatchWorkspace.
        dispatchWorkspace({
          type: 'CLOSE_TAB',
          tabKey: tabModel.tabKey(tabModel.makeTab('chat', probedChatId)),
          reason: 'deleted',
        })
        const ws = workspaceStateRef.current.ws
        const single = ws.viewMode === 'single'
        const builderEmpty = !single && !ws.panes[ws.focusedPaneId]?.activeTabKey
        const fallback = chats.find(c => c.id !== probedChatId)
        if (builderEmpty && fallback) {
          // R1: a background 404-repair preserves an open Settings takeover — it seeds
          // the visible slot beneath it rather than dismissing the owner's Settings view.
          applyModeDestination({ view: 'chat', chatId: fallback.id, appId: null, paneId: ws.focusedPaneId }, { preserveSettings: true })
        }
      } else if (verdict === 'exists') {
        // Present but unlisted because it is app-attributed or the drawer list is
        // lagging a fresh chat. Memoize only the positive off-list result so future
        // list refetches do not repeatedly probe it.
        knownExistingOffListChatIdsRef.current.add(probedChatId)
      }
      // 'unknown' (offline / timeout / non-404) is not deletion evidence, so the
      // restored target stays mounted until a later list refetch retries the probe.
      chatsLoadedRef.current = true
    })()
    return () => { cancelled = true }
  }, [chats, chatsQuery.isFetched, chatsQuery.isSuccess,
      chatsQuery.isFetchedAfterMount, dispatchWorkspace, applyModeDestination,
      requestEmptySingleNewChat, workspaceStateRef, activeChatIdRef])

  const [
    subscribeManagedAppEvents, observeManagedAppEvent, observeSystemStreamReopened,
  ] = useManagedAppEvents()

  // Handle non-content SSE events: theme changes, app updates, shell rebuilds.
  const handleSystemEvent = useCallback((ev) => {
    observeManagedAppEvent(ev)
    if (ev.type === SHARED_FOLDER_COMMAND_EVENT) {
      // Addressed to this tab's stream only: the folder lives in this browser.
      void withSharedFolderHost(host => host.handleSharedFolderCommand(ev))
    } else if (ev.type === SHARED_FOLDER_ACTIVITY_EVENT) {
      void withSharedFolderHost(host => host.showSharedFolderActivity(ev))
    } else if (ev.type === SHARED_FOLDER_PAUSE_EVENT) {
      void withSharedFolderHost(host => host.applyRemotePause(ev))
    } else if (ev.type === 'agent_coordination_message') {
      // Mailbox hints refresh owner views without polling a model inbox.
      const affected = new Set([ev.senderChatId, ...(ev.recipientChatIds || [])])
      void invalidateChatActivityForSystemEvent(queryClient, ev)
      void queryClient.invalidateQueries({ predicate: query => (
        ['chat-network-history', 'chat-network-summary'].includes(query.queryKey[0])
        && (ev.broadcast || affected.has(query.queryKey[1]))
      ) })
    } else if (ev.type === 'chat_activity_changed') {
      // Helper completion changes a read-only exact-chat projection. It may
      // happen while the parent is stopped, busy, or parked on owner input, so
      // refresh independently of ChatRun lifecycle and never start a turn.
      void invalidateChatActivityForSystemEvent(queryClient, ev)
    } else if (ev.type === 'theme_updated') {
      // Theme is dynamic in iframes since the token-free frame
      // refactor: AppCanvas re-broadcasts the theme via
      // `moebius:frame-theme` postMessage on every theme change,
      // and the frame applies it without remounting. We do NOT need
      // to bump appVersions / cycle iframe keys — that would tear
      // down running apps for a CSS swap and lose their state.
      loadTheme()
    } else if (ev.type === 'model_providers_changed') {
      void modelQueries.providersChanged(queryClient, ev.provider)
    } else if (ev.type === 'provider_usage_changed') {
      // Allowance changes leave sign-in and available models unchanged.
      void settingsQueries.providerUsage.reset(queryClient, ev.provider)
    } else if (ev.type === 'app_activity') {
      // Versioned notification activity updates one cached app. Badge changes
      // and unknown markers still require the authoritative list.
      if (!applyAppActivityEvent(
        queryClient, appQueries.keys.all, ev, appActivitySeenThroughRef.current,
      )) void invalidateShellListCache('apps').then(refreshApps)
    } else if (ev.type === 'app_activity_seen') {
      applyAppActivitySeenEvent(
        queryClient, appQueries.keys.all, ev, appActivitySeenThroughRef.current,
      )
    } else if (ev.type === 'chat_deleted') {
      // Exact mutation evidence from this or another live tab. Update the
      // in-memory drawer synchronously; the normal missing-active-chat effect
      // owns any route/view repair in tabs that happened to have it open.
      if (ev.chatId) confirmChatDeleted(ev.chatId)
      void invalidateShellListCache('chats')
    } else if (ev.type === 'chat_recovered') {
      // Recovery is the sole operation allowed to clear the session tombstone.
      if (ev.chatId) confirmChatRecovered(ev.chatId)
      void invalidateShellListCache('chats').then(refreshChats)
    } else if (ev.type === 'project_deleted') {
      // It reads live refs, so it is no dependency of this handler.
      if (ev.projectId) closeRemovedProject(ev.projectId)
      void projectQueries.list.invalidate(queryClient)
    } else if (ev.type === 'project_recovered') {
      void projectQueries.list.invalidate(queryClient)
    } else if (ev.type === 'project_chat_created') {
      // A chat created in another tab or server-side changes the project's
      // chat count and can change its live line. The projects list is not
      // refetched on window focus, so invalidate it here to keep both fresh.
      void projectQueries.list.invalidate(queryClient)
    } else if (ev.type === 'project_chat_linked') {
      // An existing chat was filed under a project (possibly moved from another).
      for (const id of [ev.projectId, ev.previousProjectId]) {
        if (id != null) void queryClient.invalidateQueries({ queryKey: projectQueries.keys.chats(String(id)), exact: true })
      }
      void chatQueries.list.invalidate(queryClient)
      void projectQueries.list.invalidate(queryClient)
    } else if (ev.type === 'project_touched') {
      // A project's chats, versions, people or results changed (backend project_feed).
      if (ev.projectId != null) refreshProjectTopics(queryClient, ev.projectId, ev.topics)
    } else if (ev.type === 'project_invites_changed') {
      void queryClient.invalidateQueries({ queryKey: receivedInvitesQuery.queryKey })
    } else if (ev.type === 'chat_invites_changed') {
      void queryClient.invalidateQueries({ queryKey: RECEIVED_CHATS_KEY })
    } else if (ev.type === 'project_file_changed') {
      const projectId = ev.projectId == null ? null : String(ev.projectId)
      if (projectId) {
        void projectQueries.files.invalidate(queryClient, projectId)
        void queryClient.invalidateQueries({
          queryKey: ['projects', 'artwork', projectId],
        })
        void queryClient.invalidateQueries({
          queryKey: ['projects', 'git', projectId],
        })
        refreshProjectKnowledge(queryClient, projectId)
        window.dispatchEvent(new CustomEvent('mobius:project-change', {
          detail: ev,
        }))
      }
      void projectQueries.list.invalidate(queryClient)
    } else if (ev.type === 'project_work_claim_changed') {
      const projectId = ev.projectId == null ? null : String(ev.projectId)
      if (projectId) {
        void queryClient.invalidateQueries({
          queryKey: ['projects', 'work-claims', projectId],
        })
        void queryClient.invalidateQueries({
          queryKey: ['projects', 'collaboration', projectId],
        })
      }
    } else if (isArtifactBuildEvent(ev)) {
      // A build changed status (idle→building→ok/error). Refresh the project's
      // artifacts cache so the open ArtifactWorkspace live-updates its status
      // pill and hot-swaps the preview when a build finishes — no polling.
      const projectId = buildEventProjectId(ev)
      if (projectId != null) projectQueries.artifacts.invalidate(queryClient, projectId)
      void projectQueries.list.invalidate(queryClient)
    } else if (ev.type === 'chat_archive_changed') {
      // Re-read the one row rather than patch it: this window may hold no
      // copy, or a stale one, of a chat archived elsewhere.
      if (ev.chatId) refreshChatRows(ev.chatId)
      void projectQueries.list.invalidate(queryClient)
    } else if (ev.type === 'chat_visibility_changed') {
      // Membership comes from the scoped owner read, including an absent row
      // when a companion hides its chat. Absence is not deletion evidence.
      if (ev.chatId) refreshChatRows(ev.chatId)
    } else if (ev.type === 'chat_renamed') {
      // The committed event carries the exact changed row fields. Apply those
      // in place so renaming one chat cannot parse and reconcile all hundreds
      // of drawer rows underneath typing/scrolling. Drop the offline fallback
      // copy asynchronously; the next ordinary reconnect can repopulate it.
      applyChatRenameEvent(ev)
      void invalidateShellListCache('chats')
    } else if (ev.type === 'app_deleted') {
      if (ev.appId) {
        confirmAppDeleted(ev.appId)
        queryClient.removeQueries({ queryKey: appSourceQueries.keys.root(ev.appId) })
        dispatchWorkspace({
          type: 'CLOSE_TAB',
          tabKey: tabModel.tabKey(tabModel.projectTab(appSourceProjectId(ev.appId))),
          reason: 'deleted',
        })
      }
      void chatAppArtifactQueries.invalidateAll(queryClient)
      void invalidateShellListCache('apps')
      void refreshUninstalledForSystemEvent(queryClient, ev)
    } else if (ev.type === 'credits_charge_requested' || ev.type === 'credits_charge_answered') {
      // An app asked to charge the owner's credits, or a device answered it.
      if (ev.appId) void appQueries.creditsPayments.invalidate(queryClient, ev.appId)
      // The Pay sheet shows over the paying app only: tell the owner about a
      // payment from an app they are not looking at. A shared-browser guest
      // can never answer one, so it is not told.
      const notice = ev.type === 'credits_charge_requested' && !isSharedBrowserAccess && waitingPaymentNotice({
        appId: ev.appId, visibleAppIds: visibleAppIdsRef.current, apps: appsRef.current,
      })
      if (notice) notifyShell(notice.message, { noticeKey: notice.noticeKey })
    } else if (ev.type === 'app_recovered') {
      if (ev.appId) confirmAppRecovered(ev.appId)
      void chatAppArtifactQueries.invalidateAll(queryClient)
      void invalidateShellListCache('apps').then(refreshApps)
      void refreshUninstalledForSystemEvent(queryClient, ev)
    } else if (
      ev.type === 'app_updated'
      || ev.type === 'app_created'
      || ev.type === 'app_preview_ready'
    ) {
      if (ev.type === 'app_preview_ready' && ev.chatId) {
        void chatAppArtifactQueries.detail.invalidate(queryClient, ev.chatId)
      }
      if (ev.appId) void appSourceQueries.invalidate(queryClient, ev.appId)
      // An update (or a revoke) can change whether the app needs the owner's
      // answer; the persisted consent status and the project types offered
      // while it waits must not outlive that.
      if (ev.appId) void appQueries.consent.changed(queryClient, ev.appId)
      const placementRequest = workspaceRequestFromSystemEvent(ev)
      // app_updated is also the reinstall event for a tombstoned store app,
      // while app_created may carry an integer id freed by TTL purge and reused
      // for a different installation. A direct resource probe—not a staleable
      // list—is the proof that either id is live again.
      const reconcileIdentity = ev.appId
        ? confirmAppIdentityIsLive(ev.appId)
        : Promise.resolve(false)
      // Refresh server truth before warming or placing. app_updated/app_created
      // remain lifecycle refreshes; app_preview_ready is the explicit
      // build-session action that reveals either a new app or an updated one.
      // `frame_version` drives the iframe live-swap; the chat-artifact query above
      // owns the durable Icon Drop and unread-dot state.
      Promise.all([
        invalidateShellListCache('apps'),
        reconcileIdentity,
      ]).then(() => refreshApps()).then(updatedApps => {
        // Warm the SW cache for the updated app immediately — the edit
        // rotated the `?v=` cache key, so without this the next open pays
        // the network round trip. Every app's read path is cached now
        // (not just offline-capable ones), so no flag gate here.
        if (ev.appId) {
          const app = updatedApps.find(a => String(a.id) === String(ev.appId))
          if (app) warmAppCode(app)
        }
        // A live-preview event is emitted only after a coherent revision
        // committed. Confirm both named resources before honoring it. The
        // requesting chat is deliberately NOT compared with app.chat_id: an
        // existing app keeps its original ownership/error-routing relationship
        // while a later chat may be the one modifying it.
        if (placementRequest) {
          const app = updatedApps.find(a => (
            String(a.id) === placementRequest.item.id
          ))
          if (app) {
            refreshChats().then(updatedChats => {
              const chatExists = updatedChats.some(
                chat => String(chat.id) === placementRequest.source.id,
              )
              if (chatExists) placeInWorkspace(placementRequest)
            })
          }
        }
      })
    } else if (ev.type === 'open_item' && ev.itemKind === 'settings') {
      // Settings is the shell's single Settings screen, not a placeable
      // workspace item: the agent's open navigates there like a mini-app's
      // moebius:open-settings. An id this shell does not know (a newer
      // backend's section) still opens Settings, just without a focus.
      openSettingsSection(settingsSectionOrNull(ev.itemId))
    } else if (ev.type === 'open_item') {
      // An explicit agent-initiated open (design §6.3), system-bus-only so it
      // fires exactly once. Confirm the item actually exists in fresh server
      // truth before placing — mirror the live-preview confirm-guard so a
      // spoofed or absent id is a silent no-op. App items also warm their cache.
      const request = workspaceRequestFromSystemEvent(ev)
      if (request) {
        // A background open lands as an inactive tab, so it earns the drawer/tab
        // "new content" dot (design §6.2). Foreground opens are on screen → none.
        const attn = attentionForRequest(request)
        const confirmAndPlace = async () => {
          if (request.item.kind === 'app') {
            const updatedApps = await refreshApps()
            const app = updatedApps.find(a => String(a.id) === request.item.id)
            if (!app) return
            warmAppCode(app)
          } else {
            const updatedChats = await refreshChats()
            if (!updatedChats.some(c => String(c.id) === request.item.id)) return
          }
          // Reuse the app_created / chat-attention plumbing for the background dot.
          if (attn?.kind === 'app') {
            setNewAppIds(prev => withAppsFlagged(prev, [attn.id]))
          } else if (attn?.kind === 'chat') {
            setAttentionChatIds(prev => {
              if (prev.has(attn.id)) return prev
              const next = new Set(prev)
              next.add(attn.id)
              return next
            })
          }
          placeInWorkspace(request)
        }
        confirmAndPlace()
      }
    } else if (ev.type === 'app_build_failed') {
      // Explicit apply reports compile failures synchronously to its caller and
      // keeps the previous app version live. A legacy/external diagnostic must
      // not cover the composer.
      return
    } else if (ev.type === 'chat_owner_input_changed') {
      if (ev.chatId) {
        markChatOwnerInput(ev.chatId, ownerInputChangeFromEvent(ev))
        // Patch immediately, then reconcile durable/transient server truth and
        // refill the PWA's list cache. Input transitions are rare, and always
        // refreshing avoids stale offline markers and missing background rows.
        void invalidateShellListCache('chats').then(refreshChats)
      }
    } else if (ev.type === 'chat_compaction_changed') {
      if (ev.chatId) {
        // Every mounted view shows the server's rebuild window; when it ends,
        // reconcile so the stored compaction card and any send that waited
        // behind it appear without a reload.
        setChatCompacting(ev.chatId, ev.compacting || null)
        if (!ev.compacting) markChatRunReconcile(ev.chatId)
      }
    } else if (ev.type === 'chat_wait_changed') {
      const changedChatId = ev.chat_id ?? ev.chatId
      if (ev.source === 'owner_requests') void notificationQueries.approvals.invalidate(queryClient)
      if (changedChatId) {
        // Goal and Wait invalidations use the same always-live reconciliation owner.
        markChatRunReconcile(changedChatId)
        refreshChatRows(changedChatId)
      }
    } else if (ev.type === 'chat_run_started') {
      if (ev.chatId) {
        notifyChatRun(ev.chatId)
        markChatRunActivity(ev.chatId)
        markStreamingAcknowledged(ev.chatId)
        markChatRunState(ev.chatId, true)
        markChatOwnerInput(ev.chatId, { kind: null, questionId: null })
        // A run can be the drawer's FIRST evidence of a chat created entirely
        // server-side — the platform/app conflict resolver, a background or
        // morning agent, autopilot. It can also be a self-resuming Wait, which
        // must not masquerade as a fresh owner interaction. Reconcile every
        // start so durable owner activity, rather than the transient run
        // signal, owns the Recents position.
        refreshChatRows(ev.chatId)
      }
    } else if (ev.type === 'chat_run_finished') {
      const chatId = ev.chatId
      if (chatId) {
        notifyChatRun(chatId)
        // Finish is activity too: if start was missed during a reconnect, or
        // both events batch together, the active ChatView still fetches the
        // final durable transcript.
        markChatRunFinished(chatId)
        markStreamingEnd(chatId)
        markChatRunState(chatId, false)
        // A saved question or secure-input request can be why the run ended;
        // only its own clear event (or the next run starting) retires it.
        // A turn's edits settle with the turn. Completion is the freshness
        // boundary for Changes even when that chat was hidden or unmounted.
        void invalidateChatChangesQueries(queryClient, chatId)
        // Failure attention is durable and versioned on the run transition.
        // Refresh the compact list rather than guessing from transcript text;
        // planned restart parks therefore remain neutral automatically.
        refreshChatRows(chatId)
        // Project agents write directly into the project directory. Refresh
        // every mounted folder query for that project so generated artifacts
        // appear as soon as the run finishes, without polling the filesystem.
        const projectId = projectChatLookup[String(chatId)]?.projectId
        if (projectId) {
          // Project agents may be started by another project surface without a
          // fresh owner message. Completion is still meaningful chat activity.
          markChatOwnerActivity(chatId)
          void projectQueries.files.invalidate(queryClient, projectId)
          void queryClient.invalidateQueries({
            queryKey: ['projects', 'work-claims', String(projectId)],
          })
          void queryClient.invalidateQueries({
            queryKey: ['projects', 'git', String(projectId)],
          })
          refreshProjectKnowledge(queryClient, projectId)
          // The same fact as the cursor's agent_run_completed row: an open
          // project refreshes its selected file now instead of on its next poll.
          window.dispatchEvent(new CustomEvent('mobius:project-change', {
            detail: { projectId, change: { kind: 'agent_run_completed', path: null } },
          }))
        }
        // Attention iff the finished chat is NOT visible in ANY pane — membership
        // in the visible set, not equality with one global id, so a chat visible
        // in a background split gets no false dot (finding D-iii).
        if (!visibleChatIdsRef.current.has(String(chatId))) {
          // Do not fetch or parse the hidden transcript here. Several agents can
          // finish while the owner is reading another chat, and those unsolicited
          // detail responses contend with the first native scroll frame. The
          // retained ChatView consumes this run signal when it becomes visible;
          // an unmounted chat uses the existing versioned activation read.
          setAttentionChatIds(prev => {
            if (prev.has(chatId)) return prev
            const next = new Set(prev)
            next.add(chatId)
            return next
          })
        }
      }
    } else if (ev.type === 'shell_rebuilt' || ev.type === 'shell_apply_now') {
      // Rebuild and agent-finished signals are availability, never permission
      // to navigate. Repeated generations collapse into one ready state; the
      // owner can keep switching chats/apps and explicitly refresh once.
      if (ev.type === 'shell_apply_now') {
        setSettingsRefreshToken(token => token + 1)
      }
      markShellUpdateAvailable()
    } else if (ev.type === 'shell_rebuild_failed') {
      // Deliberately silent in the owner UI. The atomic publisher keeps the
      // previous shell running, and watcher failures commonly describe a
      // transient intermediate state during a multi-file agent edit. The
      // producer logs the diagnostic and retries; an explicit operation such
      // as a platform update reports its own failure where it was initiated.
    } else if (ev.type === 'server_restarting') {
      // Capture the old boot before drain. Only readiness from a different
      // boot releases queued sends; an answering old process cannot do so.
      setRestartPending(ev.boot_id)
    } else if (ev.type === 'server_ready') {
      void verifyConnectivity()
    } else if (ev.type === 'notification_created') {
      // The event is only a nudge; the durable list/count remain authoritative.
      // Keeping this behind the notification-center interface prevents the
      // shell event switch from learning preview implementation details.
      onNotificationCreated()
    } else if (ev.type === 'platform_auto_update_changed') {
      // Keeps the Settings dot and an open Automatic updates row current.
      void platformAutoUpdateQueries.current.refresh(queryClient)
    } else if (ev.type === 'key_requests_changed') {
      // A new key request never notifies; this content-free nudge makes the
      // dialog over a visible app, the chat cards and the app list's dots
      // re-read the vault's requests. Exact: an open key page's activity
      // (under the same prefix) has nothing new from it.
      void queryClient.invalidateQueries({ queryKey: KEYS_QUERY, exact: true })
    }
  }, [
    applyChatRenameEvent,
    confirmAppDeleted, confirmAppIdentityIsLive, confirmAppRecovered,
    confirmChatDeleted, confirmChatIdentityIsLive, confirmChatRecovered, isSharedBrowserAccess,
    loadTheme, markChatOwnerActivity, markChatRunActivity, markChatRunFinished, markChatRunReconcile,
    markChatOwnerInput, markChatRunState, markShellUpdateAvailable,
    markStreamingAcknowledged, markStreamingEnd, notifyShell, observeManagedAppEvent,
    onNotificationCreated, openSettingsSection, placeInWorkspace, projectChatLookup,
    queryClient, refreshApps, refreshChatRows, refreshChats, warmAppCode,
  ])

  // Shell-level SSE subscription for system events. Stays open for
  // the lifetime of the Shell so theme/app/shell-rebuild updates
  // reach handleSystemEvent regardless of which view the user is on.
  // The active chat's SSE stream still forwards the same events for
  // in-chat catch-up coherence — handlers are idempotent (theme
  // reload, refreshApps, version bump) so the duplicate is harmless.
  // A system-bus event can be lost while the stream is disconnected. Refetch
  // the durable app list after every initial connection/reconnect; after the
  // first list establishes the session baseline, fresh chat-owned rows flow
  // through the same idempotent placement resolver as live app_preview_ready events.
  const reconcileSystemStateOnOpen = useCallback(async ({ signal, failedAttempts = 0 } = {}) => {
    const listTimeoutMs = reconnectListTimeoutMs(failedAttempts)
    // A stream can reopen on the draining process; readiness owns delivery.
    reconcileNotifications()
    // App activity nudges do not replay, so each mounted app checks once now.
    observeSystemStreamReopened()
    // Neither do run events, so a chat followed from outside reads once now.
    notifyChatRunsReopened()
    // App/project refreshes own different state. They must not hold the chat
    // catch-up barrier open when an editor request or offline cache is stalled.
    void Promise.allSettled([
      ...invalidateEventFedCachesAfterReconnect(queryClient),
      reconcileDeletedAppIdentities().then(() => refreshApps({ timeoutMs: listTimeoutMs, signal })),
    ])
    await reconcileDeletedChatIdentities()
    signal?.throwIfAborted()
    const refreshedChats = await fetchFreshChats({ timeoutMs: listTimeoutMs, signal })
    signal?.throwIfAborted()
    const reconciledLocalIds = reconcileLocalChatRuns(
      refreshedChats,
      visibleChatIdsRef.current,
    )
    for (const chatId of chatIdsToReconcileAfterReconnect(refreshedChats, {
      onScreenChatIds: visibleChatIdsRef.current,
      locallyOwnedChatIds: reconciledLocalIds,
    })) markChatRunReconcile(chatId)
  }, [
    fetchFreshChats,
    markChatRunReconcile,
    observeSystemStreamReopened,
    reconcileLocalChatRuns,
    reconcileNotifications,
    reconcileDeletedAppIdentities,
    reconcileDeletedChatIdentities,
    queryClient,
    refreshApps,
  ])
  const [systemSubscriptionId, setSystemSubscriptionId] = useState(null)
  useSystemEventStream(handleSystemEvent, {
    onOpen: reconcileSystemStateOnOpen,
    onSubscription: setSystemSubscriptionId,
  })
  useVisibleAppPresence(systemSubscriptionId, visibleAppIds)
  useSharedFolderHost(systemSubscriptionId)

  // Installed-app launches and worker messages enter the same destination path
  // as the notification centre, including revealing a pending answer card.
  useEffect(() => subscribeShellLaunchTargets(openShellTarget), [openShellTarget])

  // Resolve a deferred candidate or allocate a fresh row. Ordinary Standard
  // New Chat never reaches this with the visible blank: that is a synchronous
  // no-op owned by its mounted ChatView. A deferred mode transition can pass
  // one captured identity, which is always validated while online.
  async function resolveNewChatId({ reuseChatId = null } = {}) {
    let reusableId = reuseChatId
    if (reusableId != null && online) {
      try {
        const staleEmptyId = reusableId
        const res = await apiFetch(
          `/chats/${encodeURIComponent(staleEmptyId)}?limit=1`,
          { timeoutMs: 5000 },
        )
        let detail = null
        if (res.ok) detail = await res.json()
        const verdict = reusableChatDetailVerdict({
          ok: res.ok,
          status: res.status,
          detail,
        })
        if (verdict !== 'empty') {
          reusableId = null
          reconcileCreatedChatGuard(
            recentlyCreatedChatsRef.current,
            staleEmptyId,
            verdict,
          )
          if (verdict === 'missing') {
            // A 404 is authoritative deletion, not evidence of content.
            knownExistingOffListChatIdsRef.current.delete(String(staleEmptyId))
            queryClient.setQueryData(chatQueries.keys.all, current => {
              if (!Array.isArray(current)) return current
              const next = current.filter(
                chat => String(chat.id) !== String(staleEmptyId),
              )
              chatsRef.current = next
              return next
            })
          } else if (verdict === 'occupied') {
            // The complete successful detail read has given us the only fact
            // New Chat needs: this row is no longer reusable. Publish that
            // narrow correction instead of launching a drawer list beside the
            // create request. Uncertain/malformed responses leave it unchanged.
            queryClient.setQueryData(chatQueries.keys.all, current => {
              if (!Array.isArray(current)) return current
              const next = current.map(chat => (
                String(chat.id) === String(staleEmptyId)
                  ? { ...chat, has_messages: true }
                  : chat
              ))
              chatsRef.current = next
              return next
            })
          }
        }
      } catch {
        reusableId = null
      }
    }
    if (reusableId != null) return { chatId: reusableId, reason: null }
    // Creating a fresh chat needs the server (POST allocates the row, and a chat is
    // only useful once the server-side agent can run). The reuse branch already handled
    // the offline-friendly case, so reaching here offline means we truly need network.
    if (!requireDeliveryReady()) return { chatId: null, reason: 'offline' }
    // Spam-click guard: when no empty exists, two rapid taps would race two POSTs and
    // leave an extra empty behind. The in-flight ref short-circuits until the first
    // resolves — the caller acknowledges the tap without a second create.
    if (creatingChatRef.current) return { chatId: null, reason: 'inflight' }
    creatingChatRef.current = true
    try {
      // Opening the drawer may already have started a list read whose snapshot
      // predates this POST. Cancel it before creation so it cannot land later
      // and overwrite the optimistic row with a stale list. fetchChats consumes
      // TanStack's AbortSignal, making this a real network cancellation rather
      // than merely ignoring the query result.
      await queryClient.cancelQueries({
        queryKey: chatQueries.keys.all,
        exact: true,
      })
      const res = await api.chats.create({ title: 'New chat' })
      const chat = await jsonOrThrow(res, 'Chat creation failed')
      publishCreatedChat(chat)
      // Navigation, drawer membership, and first paint all come from the
      // authoritative create response. Do not immediately replace it with a
      // second list read; ordinary drawer/run events revalidate later.
      return { chatId: chat.id, reason: null }
    } catch {
      return { chatId: null, reason: 'error' }
    } finally {
      creatingChatRef.current = false
    }
  }

  // Both server-assigned and client-assigned creation publish through this one
  // cache boundary. A future response-shape or freshness change must not leave
  // the two New Chat entry points with different first-paint data.
  function publishCreatedChat(chat) {
    rememberCreatedChat(recentlyCreatedChatsRef.current, chat)
    const detailCache = createdChatDetailCache(chat)
    if (detailCache) {
      queryClient.setQueryData(chatMessagesQueryKey(chat.id), detailCache)
    }
    queryClient.setQueryData(chatQueries.keys.all, current => {
      const next = addCreatedChatToList(current, chat)
      chatsRef.current = next
      return next
    })
  }

  /**
   * Materialize one client-owned New Chat id. The keyed promise turns retrying
   * the same presentation into one POST, while a lost response is resolved by
   * another POST with the SAME id. Only authoritative occupancy/tombstoning may
   * ask the caller to rotate.
   */
  async function createDraftFirstChat(chatId) {
    const id = String(chatId)
    if (!requireDeliveryReady()) return { verdict: 'offline', chat: null }
    const inFlight = newChatAllocationPromisesRef.current.get(id)
    if (inFlight) return inFlight

    const promise = (async () => {
      // Cancellation is best-effort cache ordering, not a gate in front of the
      // row. The draft composer and POST both start in the tap's first turn.
      void queryClient.cancelQueries({
        queryKey: chatQueries.keys.all,
        exact: true,
      })
      let response
      try {
        response = await api.chats.create({ id, title: 'New chat' })
      } catch {
        return {
          verdict: globalThis.navigator?.onLine === false ? 'offline' : 'error',
          chat: null,
        }
      }
      if (response.status === 409) return { verdict: 'tombstoned', chat: null }
      if (!response.ok) return { verdict: 'uncertain', chat: null }

      let chat
      try {
        chat = await jsonOrThrow(response, 'Chat creation failed')
      } catch {
        return { verdict: 'uncertain', chat: null }
      }
      if (String(chat?.id ?? '') !== id) {
        recordClientError({
          where: 'new-chat-client-id-mismatch',
          error: new Error(`Expected chat ${id}, received ${String(chat?.id ?? '')}`),
        })
        return { verdict: 'uncertain', chat: null }
      }
      const verdict = reusableChatDetailVerdict({
        ok: true,
        status: response.status,
        detail: chat.detail,
      })
      if (verdict !== 'empty') return { verdict, chat }
      const saved = await saveNewChatChoice(chat)
      if (saved.chat) publishCreatedChat(saved.chat)
      return saved
    })()
    newChatAllocationPromisesRef.current.set(id, promise)
    try {
      return await promise
    } finally {
      if (newChatAllocationPromisesRef.current.get(id) === promise) {
        newChatAllocationPromisesRef.current.delete(id)
      }
    }
  }

  // Puts the pick on the created chat. When that fails, the creation fails
  // visibly rather than opening on another model: a retry saves the pick again,
  // and a refused one is reported as such.
  async function saveNewChatChoice(chat) {
    const session = () => {
      const current = newChatPresentationRef.current
      return String(current?.chatId ?? '') === String(chat.id) ? current : null
    }
    try {
      const saved = await withNewChatChoice(chat, () => session()?.choice, choice => (
        apiFetch(chatPath(chat.id), { method: 'PATCH', body: JSON.stringify(choice) })
      ))
      // The pick is now the owner's default too, which the next New Chat shows.
      if (saved !== chat) void modelQueries.prefs.invalidate(queryClient)
      return { verdict: 'empty', chat: saved }
    } catch (error) {
      if (!error.refused) return { verdict: 'uncertain', chat: null }
      // Dropped from this session only, so Retry can go on with the default.
      // The stored pick stays: after a reload the server is asked again, rather
      // than the chat starting on another model unasked.
      const current = session()
      if (current) newChatPresentationRef.current = { ...current, choice: null }
      return { verdict: 'refused', chat: null }
    }
  }

  function draftFirstPresentationIsCurrent(presentation) {
    const ws = workspaceStateRef.current.ws
    return newChatPresentationRef.current?.token === presentation?.token
      && newChatPresentationIsCurrent(presentation, {
        viewMode: ws.viewMode,
        activeView: activeViewRef.current,
        activeChatId: activeChatIdRef.current,
        focusedPaneId: ws.focusedPaneId,
        paneActiveKey: presentation.paneId == null
          ? null
          : paneModel.activeKeyForOwner(ws, presentation.paneId),
      })
  }

  // Another owner has authoritatively claimed this id. Copy the latest owner
  // draft before creating the replacement. Keep the old key: another tab may
  // still own that chat, and preserving text outranks reclaiming a tiny orphan
  // here.
  // Multiple presentations can await the same id-keyed create promise:
  // navigate away, reopen New Chat, and the reopened presentation becomes the
  // sole owner while the superseded waiter is still suspended. Claim
  // presentation ownership BEFORE moving the intent pointer or copying its
  // draft; otherwise that stale waiter can split the pointer from the textarea
  // the user just reopened.
  async function rotateDraftFirstNewChat(presentation, rotatedId) {
    const intentId = String(presentation.chatId)
    // A background conflict cannot move the owner's route or draft. Remember
    // the decision on the retained session; returning to it applies the same
    // silent rotation without re-sending the id already known to conflict.
    const deferRotation = () => {
      const current = newChatPresentationRef.current
      if (current?.token !== presentation.token) return
      const deferred = { ...current, rotateTo: rotatedId }
      newChatPresentationRef.current = deferred
      setNewChatPresentation(deferred)
    }
    if (!draftFirstPresentationIsCurrent(presentation)) {
      deferRotation()
      return
    }
    if (String(newChatIntentRef.current?.chatId ?? '') !== intentId) return
    const saved = await readComposerDraftAsync(intentId)
    const autoSendDraft = readComposerHandoff(intentId).autoSendDraft
    // Durable hydration is asynchronous. Navigation, another New Chat tap,
    // or a newer conflict may have replaced this waiter while IndexedDB was
    // being read; claim both owners again before copying or moving the
    // pointer.
    if (!draftFirstPresentationIsCurrent(presentation)) {
      deferRotation()
      return
    }
    if (String(newChatIntentRef.current?.chatId ?? '') !== intentId) return
    const copied = persistComposerDraft(
      rotatedId,
      saved.input,
      saved.attachments,
    )
    if (!copied) {
      if (autoSendDraft) {
        consumeComposerHandoff(intentId, autoSendDraft, { autoSend: true })
      }
      const current = newChatPresentationRef.current
      const failed = {
        ...current,
        submitted: false,
        failure: autoSendDraft ? 'queue' : 'error',
        failedAtRecoveryGeneration: recoveryGenerationRef.current,
      }
      if (newChatPresentationRef.current?.token === presentation.token) {
        newChatPresentationRef.current = failed
        setNewChatPresentation(failed)
      }
      rememberOpenNewChatIntent({ chatId: intentId, status: 'failed' })
      return
    }
    if (autoSendDraft) {
      stageComposerHandoff(rotatedId, autoSendDraft, { autoSend: true })
      if (readComposerHandoff(rotatedId).autoSendDraft !== autoSendDraft) {
        consumeComposerHandoff(intentId, autoSendDraft, { autoSend: true })
        rememberOpenNewChatIntent({ chatId: rotatedId, status: 'failed', replaces: intentId })
        const current = newChatPresentationRef.current
        const failed = {
          ...current,
          chatId: rotatedId,
          submitted: false,
          failure: 'queue',
          failedAtRecoveryGeneration: recoveryGenerationRef.current,
          materialized: false,
          chatInfo: null,
          paneActiveKey: current.viewMode === 'panes'
            ? `chat:${rotatedId}`
            : null,
        }
        newChatPresentationRef.current = failed
        const ws = workspaceStateRef.current.ws
        flushSync(() => {
          setNewChatPresentation(failed)
          applyModeDestination({
            view: 'chat',
            chatId: rotatedId,
            appId: null,
            paneId: ws.focusedPaneId,
          })
        })
        requestComposer(rotatedId, {
          focus: true,
          restoreExistingDraft: true,
        })
        return
      }
    }
    rememberOpenNewChatIntent({ chatId: rotatedId, status: 'allocating', replaces: intentId })
    const current = newChatPresentationRef.current
    const replacement = {
      ...current,
      chatId: rotatedId,
      failure: null,
      failedAtRecoveryGeneration: null,
      materialized: false,
      chatInfo: null,
      paneActiveKey: current.viewMode === 'panes'
        ? `chat:${rotatedId}`
        : null,
    }
    newChatPresentationRef.current = replacement
    const ws = workspaceStateRef.current.ws
    flushSync(() => {
      setNewChatPresentation(replacement)
      applyModeDestination({
        view: 'chat',
        chatId: rotatedId,
        appId: null,
        paneId: ws.focusedPaneId,
      })
    })
    requestComposer(rotatedId, {
      focus: true,
      restoreExistingDraft: true,
    })
    void settleDraftFirstNewChat(replacement)
  }

  rotateDraftFirstNewChatRef.current = rotateDraftFirstNewChat

  async function settleDraftFirstNewChat(presentation) {
    const intentId = String(presentation.chatId)
    const result = await createDraftFirstChat(intentId)
    const decision = reconcileNewChatIntentCreate(intentId, result.verdict)
    // Allocation ownership survives navigation, but not a newer creation
    // session/retry. Publish only to the session that still owns this waiter.
    if (newChatPresentationRef.current?.token !== presentation.token) return

    if (decision.action === 'rotate') {
      await rotateDraftFirstNewChat(presentation, decision.chatId)
      return
    }

    if (decision.action !== 'accept') {
      if (String(newChatIntentRef.current?.chatId ?? '') === intentId) {
        rememberOpenNewChatIntent({ chatId: intentId, status: 'failed' })
      }
      const current = newChatPresentationRef.current
      const failed = failedNewChatPresentation(
        current,
        result.verdict,
        recoveryGenerationRef.current,
      )
      newChatPresentationRef.current = failed
      setNewChatPresentation(failed)
      return
    }

    if (String(newChatIntentRef.current?.chatId ?? '') === intentId) {
      rememberOpenNewChatIntent({ chatId: intentId, status: 'materialized' })
    }
    const current = newChatPresentationRef.current
    const resolved = {
      ...current,
      materialized: true,
      chatInfo: createdChatDetailCache(result.chat)?.chatInfo ?? null,
      failure: null,
      failedAtRecoveryGeneration: null,
    }
    newChatPresentationRef.current = resolved
    setNewChatPresentation(current => (
      current?.token === presentation.token ? resolved : current
    ))
  }

  settleDraftFirstNewChatRef.current = settleDraftFirstNewChat

  // A queued first Send belongs to the creation, not the route that happened
  // to be visible when its POST finished. Resume through the canonical
  // composer once this chat is visible and materialized, including a retained
  // ChatView returning via Back/Forward rather than mounting anew.
  useEffect(() => {
    const session = newChatPresentationRef.current
    if (!session?.materialized || !session.submitted
        || activeView !== 'chat'
        || String(activeChatId) !== String(session.chatId)) return
    const autoSendDraft = readComposerHandoff(session.chatId).autoSendDraft
    if (autoSendDraft) requestComposer(session.chatId, {
      draft: autoSendDraft,
      submit: true,
    })
    // The handoff is the creation's last act. Its visible ChatView may have
    // reported ready long ago, so retire the session here; a surviving
    // session would make the next New Chat refocus this chat instead.
    newChatPresentationRef.current = null
    setNewChatPresentation(current => (
      current?.token === session.token ? null : current
    ))
  }, [activeChatId, activeView, newChatPresentation, requestComposer])

  // A conflict that arrived while this creation was off-screen applies the
  // remembered rotation once its provisional chat is visible again, wherever
  // it is visible (a moved Builder tab included), exactly as if the conflict
  // had arrived while the owner was watching.
  useEffect(() => {
    const session = newChatPresentationRef.current
    const focusedPaneId = workspace.viewMode === 'panes'
      ? workspace.focusedPaneId
      : null
    const resuming = resumedNewChatPresentation(session, {
      viewMode: workspace.viewMode,
      activeView,
      activeChatId,
      focusedPaneId,
      paneActiveKey: focusedPaneId == null
        ? null
        : paneModel.activeKeyForOwner(workspace, focusedPaneId),
    })
    if (!resuming) return
    newChatPresentationRef.current = resuming
    setNewChatPresentation(resuming)
    void rotateDraftFirstNewChatRef.current?.(resuming, session.rotateTo)
  }, [activeChatId, activeView, newChatPresentation, workspace])

  const retryDraftFirstNewChat = useCallback(() => {
    const presentation = newChatPresentationRef.current
    if (!presentation || presentation.materialized) return
    const retrying = {
      ...presentation,
      failure: null,
      failedAtRecoveryGeneration: null,
    }
    newChatPresentationRef.current = retrying
    setNewChatPresentation(retrying)
    rememberOpenNewChatIntent({ chatId: retrying.chatId, status: 'allocating' })
    void settleDraftFirstNewChatRef.current?.(retrying)
  }, [rememberOpenNewChatIntent])

  // A model or effort picked in a New Chat before its row exists. It stays with
  // the creation, so it survives navigation, a reload and an id rotation.
  const chooseNewChatAgent = useCallback((choice) => {
    const presentation = newChatPresentationRef.current
    if (!presentation || presentation.materialized) return
    // A new pick answers a refusal, so the ordinary retry rules apply again.
    const failure = presentation.failure === 'refused' ? 'error' : presentation.failure
    const chosen = { ...presentation, choice, failure }
    newChatPresentationRef.current = chosen
    setNewChatPresentation(chosen)
    const intent = newChatIntentRef.current
    if (intent?.chatId === String(chosen.chatId)) rememberOpenNewChatIntent({ ...intent, choice })
  }, [rememberOpenNewChatIntent])

  const queueDraftFirstNewChat = useCallback((input) => {
    const presentation = newChatPresentationRef.current
    if (!presentation) return
    const text = typeof input === 'string' ? input : ''
    if (!text.trim()) return

    const staged = stageVerifiedNewChatHandoff(presentation.chatId, text, {
      stageHandoff: stageComposerHandoff,
      readHandoff: readComposerHandoff,
    })
    if (!staged) {
      const failed = {
        ...presentation,
        submitted: false,
        failure: 'queue',
        failedAtRecoveryGeneration: recoveryGenerationRef.current,
      }
      newChatPresentationRef.current = failed
      setNewChatPresentation(failed)
      return
    }

    const shouldRetryAllocation = !!presentation.failure
    const queued = {
      ...presentation,
      submitted: true,
    }
    newChatPresentationRef.current = queued
    setNewChatPresentation(queued)
    if (presentation.materialized) {
      // Allocation may finish before the owner presses Send. The already-
      // mounted ChatView remains the action owner; route the verified draft
      // back into that same composer rather than waiting for another render.
      requestComposer(presentation.chatId, {
        draft: text,
        submit: true,
      })
      return
    }
    if (shouldRetryAllocation) retryDraftFirstNewChat()
  }, [requestComposer, retryDraftFirstNewChat])

  // Retry only on the shared store's proven recovery edge. A render, a browser
  // `online` event, or a phase-label change is not enough evidence and cannot
  // create a retry loop while an ordinary server error remains unresolved.
  useEffect(() => {
    const presentation = newChatPresentationRef.current
    if (!deliveryReady || !shouldRetryNewChatAllocation(presentation, recoveryGeneration)) return
    retryDraftFirstNewChat()
  }, [deliveryReady, recoveryGeneration, retryDraftFirstNewChat])

  // A session restored after a reload lost its request with the old page. Ask
  // once, when delivery is ready and its chat is open; a chat closed or left
  // waits for the next New chat, which takes the session over. No focus: a
  // reload must not summon the keyboard.
  useEffect(() => {
    const restored = restoredNewChatRetryRef.current
    if (!deliveryReady || !restored) return
    // The live workspace, which a link that opened this page may just have moved.
    const { ws } = workspaceStateRef.current
    const open = ws.viewMode === 'panes'
      ? paneModel.paneOf(ws, `chat:${restored.chatId}`) != null
      : ws.singleScreen?.kind === 'chat' && String(ws.singleScreen.id) === restored.chatId
    const superseded = newChatPresentationRef.current?.token !== restored.token
    if (!open && !superseded) return
    restoredNewChatRetryRef.current = null
    if (!superseded) retryDraftFirstNewChat()
  }, [deliveryReady, workspace, workspaceStateRef, retryDraftFirstNewChat])

  // fromHistory: Back already moved to the entry this chat now fills, so it
  // records no navigation and, with no tap to answer, summons no keyboard.
  function startUserNewChatPresentation({ forceNew = false, fromHistory = false } = {}) {
    const ws = workspaceStateRef.current.ws
    // An explicit owner action supersedes the automatic null-slot repair. Its
    // late result must never replace the UUID-backed composer mounted below.
    if (pendingNewChatRef.current) {
      newChatRequestSeqRef.current += 1
      pendingNewChatRef.current = null
      setPendingNewChatToken(0)
      setNewChatLandingFailure(null)
    }
    const currentPresentation = newChatPresentationRef.current
    if (currentPresentation && draftFirstPresentationIsCurrent(currentPresentation)) {
      if (fromHistory) return
      closeDrawer(modalDrawerOpen ? { preserveModalUntilTraversal: true } : undefined)
      requestComposer(currentPresentation.chatId, {
        focus: true,
        restoreExistingDraft: true,
      })
      return
    }

    const holdsMessages = id => cachedDetailHoldsMessages(
      queryClient.getQueryData(chatMessagesQueryKey(id)),
    )
    const openIntent = resumableNewChatIntent(newChatIntentRef.current, chatsRef.current, {
      recoveredChatIds: recoveredChatIdsRef.current,
      streamingChatIds: streamingChatIdsRef.current,
      holdsMessages,
    })
    const openIntentDraft = openIntent ? readComposerDraft(openIntent.chatId) : null
    // A genuinely visible untouched row is already the right destination.
    // Refocus it instead of manufacturing a second empty chat, unless an
    // earlier New Chat still owns a different intent id. The pointer remains
    // authoritative even when Web Storage missed the text: IndexedDB can
    // hydrate that id asynchronously, so choosing another blank would strand
    // the durable draft.
    const visibleSingleChatId = ws.viewMode === 'single'
      && ws.singleScreen?.kind === 'chat'
      ? String(ws.singleScreen.id)
      : null
    const savedIntentIsElsewhere = openIntent != null
      && visibleSingleChatId !== String(openIntent.chatId)
    const visibleBlank = !forceNew
      && !savedIntentIsElsewhere
      && visibleSingleChatId === String(activeChatIdRef.current)
      && activeViewRef.current === 'chat'
      && !settingsOverlay
      ? currentReusableEmptyChat(chatsRef.current, {
          activeChatId: activeChatIdRef.current,
          recoveredChatIds: recoveredChatIdsRef.current,
          streamingChatIds: streamingChatIdsRef.current,
          holdsMessages,
          listLoaded: chatListLiveRef.current,
          intent: openIntent,
          showsBlank: id => cachedDetailShowsBlank(
            queryClient.getQueryData(chatMessagesQueryKey(id)),
          ),
        })
      : null
    if (visibleBlank) {
      closeDrawer(modalDrawerOpen ? { preserveModalUntilTraversal: true } : undefined)
      requestComposer(visibleBlank.id, {
        focus: true,
        // A materialized destination can already be mounted beneath a
        // superseded cover with an older in-memory value. When it is also the
        // open intent, make the explicit resume reread the durable owner.
        restoreExistingDraft: openIntent != null
          && String(openIntent.chatId) === String(visibleBlank.id),
      })
      return
    }

    // A materialized Builder draft already owns a real tab; an additive New
    // Chat action must start another tab rather than reopening that one. Failed
    // or still-allocating drafts remain resumable in either workspace mode.
    const materializedIntentAlreadyOpen = forceNew
      && openIntent?.status === 'materialized'
      && paneModel.flatten(ws).some(tab => (
        tab.kind === 'chat' && String(tab.id) === String(openIntent.chatId)
    ))
    const pending = materializedIntentAlreadyOpen ? null : openIntent
    const saved = pending ? openIntentDraft : null
    const chatId = resolveNewChatIntentId(pending)
    // Reopening the same unfinished chat keeps the model picked in it.
    const { choice = null } = rememberOpenNewChatIntent({ chatId, status: 'allocating' })

    newChatPresentationSeqRef.current += 1
    const token = newChatPresentationSeqRef.current
    const leaseOwner = {}
    const touchFocusLeased = !fromHistory && beginTouchComposerFocusLease(
      composerFocusLeaseRef.current,
      { owner: leaseOwner, initialValue: saved?.input || '' },
    )
    if (touchFocusLeased) {
      composerFocusLeaseDraftIdRef.current = chatId
      composerFocusLeaseDirtyRef.current = false
    }
    const presentation = {
      token,
      chatId,
      materialized: false,
      chatInfo: null,
      choice,
      failure: null,
      failedAtRecoveryGeneration: null,
      submitted: readComposerHandoff(chatId).autoSendDraft != null,
      leaseOwner,
      viewMode: ws.viewMode,
      paneId: forceNew ? ws.focusedPaneId : null,
      paneActiveKey: forceNew ? `chat:${chatId}` : null,
    }
    // New Chat is a navigation like picking a chat: it owes Back a target
    // whether it came from the mobile drawer (retag its sentinel), the
    // persistent desktop sidebar, or the shortcut (push a nav entry). Record it
    // before the destination is applied, while the route being left is still
    // current. A later id rotation needs no retag here: the current entry is
    // re-stamped from the active route when the replacement is applied.
    if (!fromHistory) recordChatNavigation(chatId, { paneId: ws.focusedPaneId })
    // The client-minted id is the workspace destination immediately. This
    // mounts ChatView's one canonical composer before the tap task ends; row
    // allocation only unlocks its server runtime and never swaps its owner.
    flushSync(() => {
      newChatPresentationRef.current = presentation
      setNewChatPresentation(presentation)
      applyModeDestination({
        view: 'chat',
        chatId,
        appId: null,
        paneId: ws.focusedPaneId,
      })
    })
    if (!fromHistory) {
      closeDrawer(modalDrawerOpen ? { preserveModalUntilTraversal: true } : undefined)
      requestComposer(chatId, { focus: true, restoreExistingDraft: true })
    }
    void settleDraftFirstNewChat(presentation)
  }

  // Materialize the deferred New Chat landing into a real chat slot (round 4 item 3).
  // Runs ONLY after the visual scene idles (the watcher below gates it). Stale-guarded
  // against a superseding request, a re-toggle back to builder, and a slot filled by
  // another path. On offline/failed creation it leaves the New Chat landing visible
  // with a retry affordance — never a blank <main>, never chats[0].
  async function materializeNewChatHome(pending) {
    if (materializingNewChatRef.current) return
    materializingNewChatRef.current = true
    try {
      // Re-check the captured identity against the current list before the
      // detail probe. A chat that became populated/running while the scene was
      // moving must not be revived by the offline reuse path.
      // A superseded request can hand this token the row it just created.
      // That response is already authoritative and the row has never been
      // exposed to a composer, so reuse it directly: probing it as a generic
      // candidate can race a stale list and manufacture a second empty row.
      let chatId = pending.resolvedChatId ?? null
      let reason = null
      if (chatId == null) {
        const candidateId = pending.candidateId
        const reusable = candidateId == null
          ? null
          : currentReusableEmptyChat(chatsRef.current, {
              activeChatId: candidateId,
              recoveredChatIds: recoveredChatIdsRef.current,
              streamingChatIds: streamingChatIdsRef.current,
            })
        ;({ chatId, reason } = await resolveNewChatId({
          reuseChatId: reusable?.id ?? null,
        }))
      }
      // Stale-guard: if a newer empty-single request arrived during the await, hand
      // it this already-validated/created untouched row. That preserves latest-token
      // ownership without abandoning a server row or issuing a duplicate POST.
      if (newChatRequestSeqRef.current !== pending.token) {
        const latest = pendingNewChatRef.current
        if (chatId != null && latest
            && latest.token === newChatRequestSeqRef.current
            && latest.resolvedChatId == null) {
          latest.resolvedChatId = chatId
        }
        return
      }
      // Preserve a successfully resolved row if a beat began during the await. The
      // watcher will retry after that beat without issuing another detail/POST call.
      if (chatId != null) pending.resolvedChatId = chatId
      const ws = workspaceStateRef.current.ws
      const single = ws.viewMode === 'single'
      if (!single || ws.singleScreen != null) {
        if (pendingNewChatRef.current && pendingNewChatRef.current.token === pending.token) {
          pendingNewChatRef.current = null
        }
        return
      }
      // Keep the request (and any resolved row) while a newer beat is live. Clearing
      // it here strands the landing because the descriptor-idle watcher has nothing
      // left to resume.
      if (modeTransitionRef.current) return
      if (chatId == null) {
        // offline / failed — keep the landing + the pending request for a retry.
        setNewChatLandingFailure(reason === 'offline' ? 'offline' : 'error')
        return
      }
      pendingNewChatRef.current = null
      setNewChatLandingFailure(null)
      // Guarded, history-free slot write: applyModeDestination never pushes history;
      // preserveSettings so a background repair doesn't yank an open Settings takeover;
      // no composer focus — a mode toggle must not summon the mobile keyboard.
      applyModeDestination(
        { view: 'chat', chatId, appId: null, paneId: ws.focusedPaneId },
        { preserveSettings: true },
      )
    } finally {
      materializingNewChatRef.current = false
      const latest = pendingNewChatRef.current
      if (latest && latest.token !== pending.token) {
        setMaterializeNewChatRevision(revision => revision + 1)
      }
    }
  }

  // Programmatic callers (app requests, crash reports, and empty-workspace
  // bootstrap) have no live typing surface to preserve. Owner-facing New Chat
  // actions must use startUserChat(), which mounts the final-UUID composer
  // synchronously before allocation begins.
  // Resolves the chat id it opened, or null when no chat could be started.
  async function newChat({ draft, forceNew, autoSend, recordHistory, settings, expectedNavigationEpoch, expectedEmptyPaneId, expectedViewMode } = {}) {
    // Automatic opens (not owner-facing New Chat) may await a list/detail/create
    // request. A later selection owns the workspace even if this row still gets
    // created; never route an old bootstrap completion over that selection.
    const superseded = () => {
      if (expectedNavigationEpoch != null
          && navigationEpochRef.current !== expectedNavigationEpoch) return true
      if (expectedEmptyPaneId == null) return false
      const ws = workspaceStateRef.current.ws
      return ws.viewMode !== expectedViewMode
        || ws.focusedPaneId !== expectedEmptyPaneId
        || !ws.panes[expectedEmptyPaneId]
        || !!ws.panes[expectedEmptyPaneId].activeTabKey
    }
    if (superseded()) return null
    let resolution
    try {
      resolution = await resolveNewChatId()
    } catch (error) {
      recordClientError({ where: 'new-chat-resolution', error })
      resolution = { chatId: null, reason: 'error' }
    }
    const { chatId, reason } = resolution
    if (superseded()) return null
    if (chatId == null) {
      // Don't leave a dead, drawer-still-open tap. Offline / failed create surface a
      // notice; an in-flight second tap just closes the drawer (the first create lands).
      if (reason === 'offline') notifyShell("You're offline.")
      else if (reason === 'error') notifyShell("Couldn't start a new chat — please try again.", { variant: 'error' })
      closeDrawer()
      return null
    }
    const { ok: settingsCopied } = await copyChatSettings(chatId, settings)
    if (superseded()) return null

    const changesRoute = activeViewRef.current !== 'chat'
      || String(activeChatIdRef.current) !== String(chatId)
    const recordsHistory = changesRoute
      && !!(draft || forceNew || drawerPushedRef.current || recordHistory)
    const suppliedDraft = draft ? String(draft) : ''
    if (suppliedDraft) {
      stageComposerHandoff(chatId, suppliedDraft, {
        autoSend: !!autoSend && settingsCopied,
      })
    }
    // Keep history writes inside useNavigation so the entry gets its route,
    // unique identity, and monotonic cursor synchronously. The former direct
    // push left an immediate Back/Forward race before React's route effect ran.
    if (recordsHistory) navTo('chat', { chatId })
    else {
      // Non-history path: no back-target push, but the workspace still owns what
      // renders. Route through the ONE decision point (finding 4; INV 2/4) so a
      // single-world new chat sets the SLOT — never OPEN_TAB into the hidden pane
      // tree, which would leave the created chat invisible.
      closeDrawer()
      const ws = workspaceStateRef.current.ws
      applyModeDestination({ view: 'chat', chatId, appId: null, paneId: ws.focusedPaneId })
    }
    return chatId
  }

  // Single screen owns one compose surface; Builder treats New chat as an
  // additive tab action in the focused pane. Both modes mount the same visible,
  // draft-owned composer before allocation can settle.
  function startUserChat() {
    const forceNew = workspaceStateRef.current.ws.viewMode === 'panes'
    return startUserNewChatPresentation({ forceNew })
  }

  async function openNewChatPane() {
    let resolution
    try {
      resolution = await resolveNewChatId()
    } catch (error) {
      recordClientError({ where: 'new-chat-pane-resolution', error })
      resolution = { chatId: null, reason: 'error' }
    }
    const { chatId, reason } = resolution
    if (chatId == null) {
      if (reason === 'offline') notifyShell("You're offline.")
      else if (reason === 'error') {
        notifyShell("Couldn't open a new chat pane — please try again.", { variant: 'error' })
      }
      return false
    }

    const wsState = workspaceStateRef.current
    const ws = wsState.ws
    const action = {
      type: 'OPEN_TAB_AT',
      tab: tabModel.makeTab('chat', chatId),
      target: { paneId: ws.focusedPaneId, edge: 'right' },
      flipViewMode: ws.viewMode === 'single' ? 'panes' : null,
      label: 'Opened chat pane',
    }
    // Probe the owning pure reducer before dispatch. A max-depth/max-pane
    // refusal falls back to an ordinary focused tab, so a successfully created
    // chat is never stranded off-screen.
    if (paneModel.workspaceReducer(wsState, action) === wsState) {
      applyModeDestination({
        view: 'chat', chatId, appId: null, paneId: ws.focusedPaneId,
      })
      notifyShell('No room for another pane — opened the chat in the focused pane.')
    } else {
      dispatchWorkspace(action)
    }
    requestComposer(chatId, { focus: true, restoreExistingDraft: true })
    return true
  }

  // Keep the latest-newChat ref current so handleAppError's crash-report
  // fallback starts a chat with this render's live closure.
  newChatRef.current = newChat
  startChatFromCommandRef.current = startChatFromCommand
  branchChatRef.current = branchChat
  // Keep the latest-materialize ref current so the watcher effect (stable deps) always
  // runs this render's live closure without depending on the function's identity.
  materializeNewChatHomeRef.current = materializeNewChatHome

  // Empty-workspace allocation resumes on the same recovery edge as New Chat.
  useDeferredNewChatMaterialization({
    pendingNewChatToken,
    materializeNewChatRevision,
    recoveryGeneration,
    modeActive: modeView.active,
    modeTransition: modeState.transition,
    viewMode: workspace.viewMode,
    singleScreen: workspace.singleScreen,
    workspaceStateRef,
    pendingNewChatRef,
    materializeRef: materializeNewChatHomeRef,
  })

  function selectChat(id, { focusComposer = true } = {}) {
    clearChatAttention(id)
    navTo('chat', { chatId: id })
    if (focusComposer) focusSelectedChatComposer(id)
  }

  async function recoverNotificationAction(notificationId, action) {
    const payload = { notification_id: notificationId }
    if (action.resourceType === 'chat') {
      const response = await api.chats.recover(action.resourceId, payload)
      const recovered = await jsonOrThrow(response, 'Chat recovery failed')
      confirmChatRecovered(action.resourceId)
      recoveredChatIdsRef.current.add(action.resourceId)
      await refreshChats()
      void notificationQueries.list.invalidate(queryClient)
      return { completedAt: recovered?.completed_at }
    }
    if (action.resourceType === 'app') {
      const response = await api.apps.recover(action.resourceId, payload)
      const recovered = await jsonOrThrow(response, 'App recovery failed')
      confirmAppRecovered(action.resourceId)
      await refreshApps()
      void notificationQueries.list.invalidate(queryClient)
      return { completedAt: recovered?.completed_at }
    }
    if (action.resourceType === 'project') {
      // Loaded when needed: its question's dialog is no part of the first download.
      const { recoverProjectAsking } = await import('../../lib/recoverProject.js')
      const recovered = await recoverProjectAsking(action.resourceId, payload)
      // The owner dismissed the question: nothing was recovered.
      if (!recovered) return { cancelled: true }
      for (const chat of recovered?.chats || []) confirmChatRecovered(String(chat.id))
      void queryClient.invalidateQueries({
        queryKey: projectQueries.keys.chats(action.resourceId), exact: true,
      })
      queryClient.setQueryData(projectQueries.keys.all, current => {
        const rows = Array.isArray(current) ? current : []
        return [recovered, ...rows.filter(row => String(row.id) !== action.resourceId)]
      })
      await refreshChats()
      void notificationQueries.list.invalidate(queryClient)
      return { completedAt: recovered?.completed_at }
    }
    throw new Error('Unsupported recovery action')
  }

  async function deleteChat(id) {
    // 409 means the agent is still running and stop_chat_for couldn't
    // interrupt it within the timeout. We MUST NOT clear local state
    // in that case — doing so would leave a phantom chat that's gone
    // from the UI but still has a runner writing to the DB. Surface
    // the error and bail; the user can retry once the runner settles.
    let res
    try {
      res = await api.chats.remove(id)
    } catch {
      // Network error — treat as inconclusive, don't touch local state.
      notifyShell("Couldn't delete — check your connection.", { variant: 'error' })
      return
    }
    if (!res.ok) {
      if (res.status === 409) {
        notifyShell('Agent is still working in this chat — stop it first.')
        return
      }
      if (res.status !== 404) {
        notifyShell("Couldn't delete this chat — please try again.", { variant: 'error' })
        return
      }
      // A 404 means the server row is already gone; remove the local phantom.
    }
    // DELETE/404 is authoritative. Publish that fact into the drawer before
    // any navigation work; every later list completion is filtered by the same
    // session tombstone until recovery succeeds.
    confirmChatDeleted(id)
    clearComposerDraft(id)
    retireOpenNewChatIntent(id)
    // Evict the cached messages so a future chat-ID collision (e.g.
    // recovery) can't surface stale content.
    chatQueries.messages.remove(queryClient, id)
    // Scrub any navStack entries pointing at the deleted chat —
    // otherwise pressing back would navigate into a chat that returns
    // 404, leaving the user staring at an empty view. Soft-deleted
    // chats are recoverable for 7 days via the notification history's recover action or the chat recovery API; once
    // recovered
    // they re-enter the chat list normally and rebuild navStack via
    // user navigation.
    navStackRef.current = navStackRef.current.filter(e => e.chatId !== id)
    // Tombstone the route so a Back/Forward landing on a surviving PHYSICAL
    // history entry for this chat cannot recreate the tab via the branch-(5)
    // route fallback (§5.1.1) — the in-memory scrub above only covers navStackRef.
    tombstoneRoute('chat', id)
    // Drop the tab pinned to this chat (local delete only — see deleteApp).
    // reason:'deleted' clears the undo slot so Cmd/Z can't resurrect a
    // tombstoned chat outside the backend recovery path. CLOSE_TAB already
    // activates the pane's most recently used surviving tab; only if that leaves
    // the focused pane EMPTY (we deleted its sole/active tab) do we open a fresh
    // chat — so a background sibling tab is preserved rather than overridden.
    dispatchWorkspace({
      type: 'CLOSE_TAB',
      tabKey: tabModel.tabKey(tabModel.makeTab('chat', id)),
      reason: 'deleted',
    })
    const wsAfterClose = workspaceStateRef.current.ws
    const single = wsAfterClose.viewMode === 'single'
    const focusedAfterClose = wsAfterClose.panes[wsAfterClose.focusedPaneId]
    if (!single && !focusedAfterClose?.activeTabKey) {
      await newChat({
        expectedEmptyPaneId: wsAfterClose.focusedPaneId,
        expectedViewMode: wsAfterClose.viewMode,
      })
    }
    await refreshChats()
  }

  async function renameChat(chatId, title) {
    const saved = await saveDrawerRename(
      () => api.chats.update(chatId, { title }),
      notifyShell,
    )
    if (saved) void chatQueries.list.invalidate(queryClient)
  }

  // The sidebar's chat actions, offered on a project page. Each goes through
  // the same Shell owner as the drawer, then rereads the project's own Chats
  // list, a separate projection with its own rows and filing state.
  function projectChatActions(project) {
    const thenRefreshProjectChats = action => async (chatId, ...args) => {
      try {
        return await action(chatId, ...args)
      } finally {
        void queryClient.invalidateQueries({
          queryKey: projectQueries.keys.chats(project.id), exact: true,
        })
      }
    }
    return {
      onPin: thenRefreshProjectChats((chatId, pinned) => pins.pin('chat', chatId, pinned)),
      onSetArchived: thenRefreshProjectChats(setChatArchived),
      onRename: thenRefreshProjectChats(renameChat),
      // Back to the owner's ordinary chats; the sidebar lists it again.
      onRemoveFromProject: thenRefreshProjectChats(async chatId => {
        const response = await api.projects.unlinkChat(project.id, chatId)
        if (!response.ok) await jsonOrThrow(response, 'Could not remove that chat from the project:')
        await chatQueries.list.invalidate(queryClient)
      }),
      onDelete: thenRefreshProjectChats(deleteChat),
    }
  }

  async function deleteProject(project) {
    const projectId = String(project.id)
    let projectChats = queryClient.getQueryData(projectQueries.keys.chats(projectId))
    if (!Array.isArray(projectChats)) {
      try {
        const chatsResponse = await api.projects.chats(projectId)
        projectChats = await jsonOrThrow(chatsResponse, 'Project chats failed:')
      } catch {
        projectChats = []
      }
    }
    const chatIds = projectChats.map(chat => String(chat.id))
    // A failure throws its reason, the server's own when it gave one; the
    // delete control that called this shows it beside itself.
    let res
    try {
      res = await api.projects.remove(projectId)
    } catch {
      throw new Error("Couldn't delete this project. Check your connection and try again.")
    }
    if (!res.ok && res.status !== 404) {
      const body = await res.json().catch(() => null)
      const detail = typeof body?.detail === 'string' ? body.detail : body?.detail?.message
      throw new Error(detail || (res.status === 409
        ? 'The project agent is still working. Stop it and try again.'
        : "Couldn't delete this project. Try again."))
    }

    for (const chatId of chatIds) {
      confirmChatDeleted(chatId)
      clearComposerDraft(chatId)
      chatQueries.messages.remove(queryClient, chatId)
      tombstoneRoute('chat', chatId)
    }
    navStackRef.current = navStackRef.current.filter(entry => !chatIds.includes(String(entry.chatId ?? '')))
    closeRemovedProject(projectId, { showProjects: true })
    for (const chatId of chatIds) {
      dispatchWorkspace({
        type: 'CLOSE_TAB',
        tabKey: tabModel.tabKey(tabModel.makeTab('chat', chatId)),
        reason: 'deleted',
      })
    }
    await Promise.all([
      projectsQuery.refetch(),
      refreshChats(),
    ])
    return true
  }

  // Forget a project that no longer exists: its cached rows, history entries,
  // route, and every place showing it (the project and its results, in builder
  // panes and the Standard single-screen slot alike). A project tab whose
  // project is gone renders nothing, so if it is on screen, show the Projects
  // list instead of a blank page.
  function closeRemovedProject(projectId, { showProjects = false } = {}) {
    const id = String(projectId)
    const ownsArtifact = ref => String(tabModel.parseArtifactTabId(ref)?.projectId ?? '') === id
    const ownsRemoteChat = ref => String(tabModel.parseRemoteChatTabId(ref)?.projectId ?? '') === id
    const showing = (activeViewRef.current === 'project' && String(activeProjectIdRef.current ?? '') === id)
      || (activeViewRef.current === 'artifact' && ownsArtifact(activeArtifactRefRef.current))
      || (activeViewRef.current === 'remote-chat' && ownsRemoteChat(activeRemoteChatRefRef.current))
    queryClient.removeQueries({ queryKey: projectQueries.keys.chats(id), exact: true })
    queryClient.setQueryData(projectQueries.keys.all, current => (
      Array.isArray(current) ? current.filter(candidate => String(candidate.id) !== id) : current
    ))
    navStackRef.current = navStackRef.current.filter(entry => String(entry.projectId ?? '') !== id)
    tombstoneRoute('project', id)
    // Text its Settings still held unsaved has no project left to be saved in.
    void loadProjectWorkspace().then(project => project.forgetDrafts(id))
    if (showProjects || showing) navToRef.current('projects')
    dispatchWorkspace({ type: 'CLOSE_PROJECT_TABS', projectId: id })
  }

  // A project can be deleted while its tab is open elsewhere (another device),
  // and saved tabs can restore it later. Same deletion-evidence contract as
  // chat and app restores: absence from the live list only prompts a direct
  // probe of that project, and only a 404 closes its tabs.
  const projectsLiveFetched = projectsQuery.isSuccess && projectsQuery.isFetchedAfterMount
  const probedMissingProjectsRef = useRef(new Set())
  useEffect(() => {
    if (!projectsLiveFetched) return
    const missing = new Set(renderedProjectIds.map(String))
    for (const ref of renderedArtifactIds) {
      const parsed = tabModel.parseArtifactTabId(ref)
      if (parsed) missing.add(String(parsed.projectId))
    }
    // A remote project is probed on its owner's Möbius: a 404 there (or an
    // invitation removed here) closes its tabs, like a deleted project's.
    for (const ref of renderedRemoteChatIds) {
      const parsed = tabModel.parseRemoteChatTabId(ref)
      if (parsed?.projectId) missing.add(String(parsed.projectId))
    }
    for (const id of [...missing]) {
      if (projectById.has(id) || parseAppSourceProjectId(id)) missing.delete(id)
    }
    const probed = probedMissingProjectsRef.current
    for (const id of [...probed]) if (!missing.has(id)) probed.delete(id)
    for (const projectId of missing) {
      if (probed.has(projectId)) continue
      probed.add(projectId)
      void probeDeletion(`/projects/${encodeURIComponent(projectId)}`).then(verdict => {
        const reappeared = projectsRef.current.some(row => String(row.id) === projectId)
        if (verdict === 'deleted' && !reappeared) closeRemovedProject(projectId)
      })
    }
  // closeRemovedProject reads live refs; listing it would re-run on every render.
  // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [projectsLiveFetched, renderedProjectIds, renderedArtifactIds, renderedRemoteChatIds, projectById])

  // App delete lives here (not in Drawer) so we have access to notifyShell.
  // The Drawer's local deleteApp swallowed all errors silently — 409 means
  // the agent is still working and the app cannot be safely removed yet;
  // network errors must not leave the UI in an ambiguous state.
  async function deleteApp(id) {
    let res
    try {
      res = await api.apps.remove(id)
    } catch {
      notifyShell("Couldn't delete — check your connection.", { variant: 'error' })
      return
    }
    if (!res.ok) {
      if (res.status === 409) {
        let detail = null
        try { detail = (await res.json())?.detail } catch { /* use fallback */ }
        notifyShell(
          detail?.code === 'app_has_imported_project'
            ? detail.message
            : 'Agent is still working in this app — stop it first.',
        )
        return
      }
      if (res.status !== 404) {
        notifyShell("Couldn't delete this app — please try again.", { variant: 'error' })
        return
      }
      // A 404 means the server row is already gone; remove the local phantom.
    }
    confirmAppDeleted(id)
    // Retire this app's physical history + evict any warm frame before unmount
    // (contract §4.1.5), tombstone its route so Back can't recreate the tab
    // (§5.1.1), then scrub the nav-stack, then close its tab. The
    // CLOSE_TAB(reason:'deleted') owns the view transition — the derived triple
    // follows the workspace to its recent tab or collapsed sibling; no global demote.
    retireAppHistory(id, 'deleted')
    clearAppNavLocation(id)
    tombstoneRoute('app', id)
    const sid = String(id)
    dropFromWarmLru(cid => String(cid) === sid)
    navStackRef.current = navStackRef.current.filter(
      e => !(e.view === 'canvas' && String(e.appId) === sid)
    )
    // Drop the tab pinned to this app. Only LOCAL deletes prune the strip; an
    // out-of-band delete leaves the tab, which degrades gracefully (clicking it
    // 404s the iframe). reason:'deleted' clears the undo slot so Cmd/Z can't
    // resurrect a tombstoned app outside the backend recovery path.
    dispatchWorkspace({
      type: 'CLOSE_TAB',
      tabKey: tabModel.tabKey(tabModel.makeTab('app', id)),
      reason: 'deleted',
    })
    await refreshApps()
  }

  // Wipes an app's stored data back to empty while KEEPING it installed —
  // a separate, additive action from deleteApp (which tombstones the whole
  // app). Lives here, like deleteApp, so it has access to notifyShell and
  // refreshApps. The app STAYS in the list; refreshApps picks up the new
  // storage generation in frame_version, which rotates versionForApp's
  // cache-buster so an open iframe remounts against its now-empty storage —
  // no manual cache eviction.
  async function deleteAppData(id) {
    let res
    try {
      res = await api.apps.deleteData(id)
    } catch {
      notifyShell("Couldn't delete app data — check your connection.", { variant: 'error' })
      return
    }
    if (!res.ok) {
      if (res.status === 409) {
        notifyShell('Agent is still working in this app — stop it first.')
        return
      }
      notifyShell("Couldn't delete app data.", { variant: 'error' })
      return
    }
    // The server rotated this app's immutable storage generation under the write
    // lock. The remount rides versionForApp's bump (refreshApps below); we just
    // retire the old frame's physical history — its replacement starts with an
    // empty internal nav stack (contract §4.1.5) — and drop any warm-only frame.
    retireAppHistory(id, 'data-reset')
    clearAppNavLocation(id)
    const sid = String(id)
    dropFromWarmLru(cid => String(cid) === sid)
    clearAppFrameStorage(id)
    clearCachedAppToken(id)
    await clearAppRuntimeData(id)
    await appQueries.token.invalidate(queryClient, id)
    await refreshApps()
    notifyShell('App data deleted')
  }

  // Bootstrap: create an initial chat once the server confirms zero
  // chats exist. Gate on live-fetch confirmation, not just any
  // chatsLoadedRef flip — a stale persisted snapshot with chats=[]
  // could be lying if a sibling session (other tab, other device)
  // created chats server-side after the snapshot was written. Without
  // the liveFetched guard, this effect would POST a spurious empty
  // chat before the live refetch arrives.
  //
  // `activeChatId` is in the deps array because the demote-cached-
  // chat effect above this one can transition it from a real id to
  // null on the same chats reference (live fetch confirms the
  // restored chat is gone server-side, so it sets chats[0]?.id || null
  // which can be null if the list emptied). Without activeChatId in
  // deps, that transition wouldn't re-run this bootstrap effect, and
  // a user whose last chat was deleted out-of-band (another tab,
  // backend cleanup) would land in a no-chat / no-ChatView state with
  // an empty `<main>` until the next refresh. newChat is intentionally
  // NOT in deps — it's a plain function declaration recreated every
  // render, so adding it would re-fire the effect every render. The
  // call site doesn't depend on its identity, only on invoking it
  // once when the guards line up.
  // Capture the route generation from this render, not when the effect later
  // runs: a selection between commit and effect must also beat bootstrap.
  const bootstrapNavigationEpoch = navigationEpochRef.current
  useEffect(() => {
    if (!chatsLoadedRef.current) return
    const liveFetched = chatsQuery.isSuccess
      && chatsQuery.isFetchedAfterMount
    if (!liveFetched) return
    // Only bootstrap a starter chat while the chat view is what's
    // showing. A current /shell/?app=<id-or-slug> deep-link (a
    // push-notification tap or PWA launch-at-app) sets
    // activeView='canvas' with activeChatId still
    // null; without the activeView guard this fires newChat(), which
    // flips activeView to 'chat' and buries the deep-linked app behind
    // the empty chat. It only bites a zero-chat instance — a populated
    // instance skips it on the length===0 guard, which is why apps
    // deep-link fine in practice but the empty-list app-canvas tests
    // failed. When the user later opens chat, activeView flips to
    // 'chat' and this effect re-runs (activeView is in deps) to create
    // the starter chat then.
    if (chats.length === 0 && activeChatId === null && activeView === 'chat') {
      const ws = workspaceStateRef.current.ws
      const single = ws.viewMode === 'single'
      if (single && ws.singleScreen == null) requestEmptySingleNewChat()
      else void newChat({ expectedNavigationEpoch: bootstrapNavigationEpoch })
    }
  }, [chats, activeChatId, activeView, chatsQuery.isSuccess,
      chatsQuery.isFetchedAfterMount, requestEmptySingleNewChat, workspaceStateRef])

  // Back reached Builder's home with no previous chat. Show the home now, as
  // Builder's New chat does: its client-minted chat becomes the focused pane's
  // tab in this same task, before and regardless of allocation, so offline, a
  // failed create, or a later Forward/Back cannot leave the file on screen.
  // Allocation then settles (or fails and retries) on that visible chat.
  openEmptyChatHomeRef.current = () => {
    startUserNewChatPresentation({ forceNew: true, fromHistory: true })
  }

  // A project's chat tab, and the owner's own agent in a chat shared with her,
  // host the same chat view a shell pane would, wired to the same shell
  // services (keep its props in step with the pane's PaneChatView below). They
  // keep it mounted while hidden, so `active` pauses its runtime instead of
  // unmounting it.
  function renderHostedChat(chatId, { projectId = null, active, newChat = null, paneId, composerTop = null }) {
    // As in a pane: a settings overlay or a modal drawer owns focus, so the
    // composer request waits until the chat is interactive again.
    const interactive = active && !settingsOverlay && !modalDrawerOpen
    return (
      <div className="shell__project-chat" data-chat-id={chatId} data-chat-surface={active ? 'painted' : undefined}>
        <PaneChatView
          chatId={chatId}
          paneId={paneId}
          newChatSession={newChat}
          onNewChatSubmit={newChat?.onSubmit}
          onNewChatRetry={newChat?.onRetry}
          projectId={projectId}
          onNewChatCommand={handleNewChatCommand}
          onBranchChat={handleBranchChat}
          creationApps={creationApps}
          runtimeActive={active}
          keepTranscriptPainted={false}
          focusedPresentation={false}
          paneContentHeight={null}
          // A Standard/Builder reading handoff targets the shell's own chat
          // surface; a project's chat tab is never that surface.
          readingHandoff={null}
          onReadingHandoffDone={finishChatModeHandoff}
          externalRunSignal={chatRunSignalFor(chatId)}
          composerRequest={interactive ? composerRequest : null}
          onComposerRequestHandled={interactive ? handleComposerRequestHandled : null}
          composerTop={composerTop}
          onSystemEvent={handleSystemEvent}
          markStreamingStart={markStreamingStart}
          markStreamingEnd={markStreamingEnd}
          refreshApps={refreshApps}
          refreshChats={refreshChats}
          markChatOwnerActivity={markChatOwnerActivity}
          loadTheme={loadTheme}
          openAppWithIntent={openAppWithIntent}
          onInternalNav={handleChatInternalNav}
          onOpenProviderSettings={openProviderSettings}
          onChatMissing={handlePaneChatMissing}
          onFirstMessage={handlePaneChatFirstMessage}
          archived={archivedChatIds.has(String(chatId))}
          setChatArchived={setChatArchived}
          onDisplayReady={null}
        />
      </div>
    )
  }

  const desktopSidebarContext = useMemo(() => (desktopSidebarMode
    ? { width: desktopSidebarWidth, onWidthChange: setDesktopSidebarWidth }
    : null), [desktopSidebarMode, desktopSidebarWidth, setDesktopSidebarWidth])
  return (
    <DesktopSidebarContext.Provider value={desktopSidebarContext}>
    <WaitingPaymentsPushedContext.Provider value>
    <HistoryDismissProvider
      openHistoryDismiss={openHistoryDismiss}
      closeHistoryDismiss={closeHistoryDismiss}
      unregisterHistoryDismiss={unregisterHistoryDismiss}
    >
    {projectCopyUrl && (
      <LazySurface key={projectCopyUrl} label="project-copy-import" onDismiss={closeProjectCopy}>
        <ProjectCopyImport url={projectCopyUrl} onImported={acceptProjectCopy} onClose={closeProjectCopy} />
      </LazySurface>
    )}
    <div
      ref={shellRootRef}
      // Stable shell geometry only. Beat-local custom properties live on the header
      // or moving pane itself, never this ancestor of every retained transcript.
      style={shellRootStyle}
      data-mode-phase={modeView.active?.phase || modeState.transition?.phase || 'idle'}
      data-mode-epoch={modeView.active?.id || modeState.transition?.id || undefined}
      data-workspace-visual-state={workspaceVisualState}
      className={`shell${immersiveActive ? ` shell--barhidden ${immersiveMode === 'full' ? 'shell--immersive' : 'shell--barcollapsed'}` : ''}${immersiveMenuActive ? ' shell--compact-menu' : ''}${immersiveMenuActive && navigationOpen ? ' shell--compact-menu-open' : ''}${projectFocus ? ' shell--project-focus' : desktopSidebarReserved ? ' shell--drawer-docked' : peekActive ? ' shell--drawer-docked shell--drawer-peek' : railHidden ? ' shell--rail-hidden' : ''}${projectOpen ? ' shell--project-open' : ''}${projectPhone ? ' shell--project-phone' : ''}`}>
      <a
        className="shell__skip-link"
        href="#main-content"
        onClick={(event) => {
          event.preventDefault()
          contentElRef.current?.focus({ preventScroll: true })
        }}
      >
        Skip to content
      </a>
      <textarea
        ref={composerFocusLeaseRef}
        className="shell__composer-focus-lease"
        tabIndex={-1}
        // This temporary keyboard handoff is not a second message composer.
        aria-label="Preparing message input"
        autoComplete="off"
        onInput={(event) => {
          const draftId = composerFocusLeaseDraftIdRef.current
          if (draftId == null) return
          composerFocusLeaseDirtyRef.current = true
          const saved = readComposerDraft(draftId)
          persistComposerDraft(
            draftId,
            event.currentTarget.value,
            saved.attachments,
          )
        }}
        onBlur={(event) => {
          const draftId = composerFocusLeaseDraftIdRef.current
          // Focus transfer itself is not an edit. In quota/privacy modes the
          // synchronous mirror can be empty while IndexedDB owns a valid
          // draft; writing this untouched empty lease would tombstone that
          // durable value before the canonical ChatView hydrates it. Every real edit
          // fires input synchronously, including deleting back to empty.
          if (draftId != null && composerFocusLeaseDirtyRef.current) {
            const saved = readComposerDraft(draftId)
            persistComposerDraft(
              draftId,
              event.currentTarget.value || saved.input,
              saved.attachments,
            )
          }
          releaseTouchComposerFocusLease({ activeElement: null })
        }}
      />
      {/* The brand/menu toggle remains the visible close affordance while the
          mobile drawer is modal. Keep the workspace inert below, but do not inert
          the header: doing so lets the scrim intercept the toggle and strands the
          drawer without the close path its label and aria-expanded state promise. */}
      {railHidden && !peekActive && !projectFocus && !immersiveActive && (
        // Customization "hidden" / "auto": the only trace of the closed
        // sidebar is this edge handle. Hidden opens it in place; auto slides
        // it over the content as soon as the pointer reaches the edge.
        <button
          type="button"
          className="shell__sidebar-handle"
          aria-label="Open sidebar"
          title="Open sidebar"
          onPointerEnter={sidebarPref === 'auto' ? (event) => { if (event.pointerType === 'mouse') setSidebarPeek(true) } : undefined}
          onClick={() => (sidebarPref === 'auto' ? setSidebarPeek(true) : handleToggleNavigation())}
        />
      )}
      <header
        className="shell__bar"
        style={brandBeatStyle || undefined}
        data-mode-phase={modeView.active?.phase || undefined}
      >
        <ShellBrand
          brandRef={brandButtonRef}
          compactMenu={immersiveMenuActive}
          navigationOpen={navigationOpen}
          builderModeActive={builderModeActive}
          // The live descriptor drives the logo's hold→completion spring (round 4
          // item 1): a hold-owned animated beat holds the mark compressed and releases
          // it as the beat completes, instead of an immediate ignite/snap.
          transition={modeView.active || modeState.transition}
          backFiredRef={backFiredRef}
          onToggleMode={handleToggleViewMode}
          onToggleNavigation={handleToggleNavigation}
        />
        <nav className="shell__rail-actions" aria-label="Quick actions">
          <button
            type="button"
            className="shell__rail-action"
            aria-label="New chat shortcut"
            title="New chat"
            onClick={startUserChat}
          >
            <NewChatNavIcon aria-hidden="true" />
          </button>
          <button
            type="button"
            className={`shell__rail-action${activeView === 'projects' || activeView === 'project' || activeProjectChatProjectId ? ' shell__rail-action--active' : ''}`}
            aria-label="Projects shortcut"
            title="Projects"
            aria-current={activeView === 'projects' ? 'page' : undefined}
            onClick={() => navTo('projects')}
          >
            <ProjectsNavIcon aria-hidden="true" />
          </button>
          <button
            type="button"
            className={`shell__rail-action${activeView === 'apps' ? ' shell__rail-action--active' : ''}`}
            aria-label="Apps shortcut"
            title="Apps"
            aria-current={activeView === 'apps' ? 'page' : undefined}
            onClick={() => navTo('apps')}
          >
            <AppsNavIcon aria-hidden="true" />
          </button>
          <button
            type="button"
            className={`shell__rail-action shell__rail-action--bottom${activeView === 'settings' ? ' shell__rail-action--active' : ''}`}
            aria-label="Settings shortcut"
            title="Settings"
            aria-describedby={updateNeedsOwner ? 'rail-update-waiting' : undefined}
            aria-current={activeView === 'settings' ? 'page' : undefined}
            onClick={() => {
              setSettingsFocusTarget(null)
              navTo('settings')
            }}
          >
            <SettingsNavIcon aria-hidden="true" />
            {updateNeedsOwner && <UpdateWaitingDot id="rail-update-waiting" />}
          </button>
        </nav>
        <div className="shell__bar-actions">
          <ScreenControlButton chatId={activeChatId} onNotice={notifyShell} />
          <SharedFolderActivity />
          {connectionStatusLabel && (
            <span
              className="shell__connection-status"
              role="status"
              aria-live="polite"
              data-state={connectionStatusState}
              tabIndex={0}
              title={connectionStatusLabel}
            >
              <span className="shell__connection-status-icon" aria-hidden="true" />
              <span className="shell__sr-only">{connectionStatusLabel}</span>
              <span className="shell__connection-status-label" aria-hidden="true">
                {connectionStatusLabel}
              </span>
            </span>
          )}
          <NotificationCenter
            ref={notificationCenterActionsRef}
            commands={shellCommands}
            onOpenTarget={openShellTarget}
            onRecoveryAction={recoverNotificationAction}
            updateAvailable={shellUpdateAvailable}
            onUpdateNow={applyShellUpdate}
          />
        </div>
      </header>
      {sharedBrowserAccess && <div className="shell__shared-access">
        <span title="Trusted access to this Möbius instance, including chats, apps, data and actions">
          Shared access · {sharedBrowserAccess.grant.label || 'Möbius'}
        </span>
        <button type="button" onClick={sharedBrowserAccess.onLeave}>Leave</button>
      </div>}

      <Drawer
        open={navigationOpen}
        listRequest={drawerListRequest}
        onInternalNav={handleChatInternalNav}
        persistent={persistentDrawer}
        width={desktopSidebarWidth}
        onWidthChange={setDesktopSidebarWidth}
        interactionLocked={drawerModeTransitioning}
        onClose={drawerModeTransitioning ? undefined : closeDrawer}
        apps={apps}
        appsStatus={appsStatus}
        onRetryApps={() => appsQuery.refetch()}
        activeView={activeView}
        activeAppId={activeAppId}
        projects={projects}
        activeProjectChatProjectId={activeProjectChatProjectId}
        onProject={openProject}
        onProjectsOpen={() => navTo('projects')}
        chats={chats}
        chatsStatus={chatsStatus}
        chatPaging={chatListPaging}
        onLoadMoreChats={loadMoreChats}
        onRetryChats={() => chatsQuery.refetch()}
        activeChatId={activeChatId}
        onChat={selectChat}
        receivedChats={receivedRows}
        activeRemoteChatRef={activeRemoteChatRef}
        onReceivedChat={inviteId => navTo('remote-chat', { inviteId })}
        onApp={(id, { intent } = {}) => {
          if (intent) void openAppWithIntent(id, intent)
          else navTo('canvas', { appId: id })
        }}
        onAddSourceToProjects={addSourceToProjects}
        onNewChat={startUserChat}
        onDeleteChat={deleteChat}
        onSetChatArchived={setChatArchived}
        onRenameChat={renameChat}
        pins={pins}
        onDeleteApp={deleteApp}
        onDeleteAppData={deleteAppData}
        onNotice={notifyShell}
        onSettings={() => {
          setSettingsFocusTarget(null)
          navTo('settings')
        }}
        appsActive={appsVisibleAsTab}
        onAppsOpen={() => navTo('apps')}
        appsHost={appsDirectoryHost}
        nowPlaying={nowPlaying}
        onNowPlayingOpen={handleNowPlayingOpen}
        onNowPlayingControl={handleNowPlayingControl}
        streamingChatIds={streamingChatIds}
        ownerInputChatIds={ownerInputChatIds}
        keyWaitingAppIds={keyWaitingAppIds}
        failedChatIds={failureChatIds}
        attentionChatIds={attentionChatIds}
        newAppIds={appAttentionSet}
        settingsWarning={providerAuth.needsAttention}
        updateNeedsOwner={updateNeedsOwner}
        dragActiveRef={dragActiveRef}
        drawerRowGesturesRef={drawerRowGesturesRef}
      />

      {showWalkthrough && (
        <Suspense fallback={null}>
          <WalkthroughOverlay apps={apps} />
        </Suspense>
      )}

      {/* While the modal drawer is open the page behind it is out of reach:
          the drawer's scrim takes every pointer, aria-hidden keeps screen
          readers out, and Drawer's useKeyboardBarrier keeps the keyboard out
          of everything marked data-behind-drawer. Not `inert` here: every
          element below inherits it, so opening the drawer restyled every open
          chat before its first frame. */}
      {/* Tab strip: pinned chats/apps to swap between with one tap.
          Switching a tab is ordinary navTo, so back works through the
          existing navStack. A one-pane Builder strip is positioned over the
          stable content box while the painted surface reserves its row. That
          keeps the transcript and composer bottom edge fixed through every
          mode flip. Deliberately NOT a ChatView remount — that would reset the
          send-reservation and freeze stream-follow. */}
      {shellTabStripVisible && (() => {
        const navPaneId = workspace.focusedPaneId
        const navViewStyle = navPaneId
          ? modeViewTransitionStyle('strip', navPaneId, 'single')
          : null
        return (
        <nav
          className="shell__tabstrip shell__tabstrip--single-builder"
          onWheel={scrollStripWheel}
          // INV 9 (inert beat): the single-pane strip clears WITH its pane during
          // a mode scene, so it is pointer/keyboard inert throughout — not just under
          // the drawer (M4). It matches the WorkspaceChrome strips, which already go
          // inert for the full mode beat.
          inert={modeBeatActive}
          data-behind-drawer=""
          aria-hidden={modalDrawerOpen || undefined}
          aria-label="Open tabs"
          // The single-pane strip is the PRIMARY drag source once the flag is on
          // Tag it with the sole pane's id so the drag controller resolves a
          // source pane exactly as it does for a WorkspaceChrome strip; dragging
          // a tab out with ≥2 tabs present splits the pane.
          data-pane-strip={workspace.focusedPaneId}
          data-mode-pane-vt={navViewStyle ? navPaneId : undefined}
          data-mode-strip-soft-entry=""
          style={navViewStyle || undefined}
          onKeyDown={(e) => stripKeyDown(e, openTabs, (tab) => closeTab(tab))}
        >
          {openTabs.map(tab => {
            // Active-ness comes from the workspace's OWN focused active tab, not
            // the legacy nav triple (retires tabModel.isTabActive); label, target,
            // drag key, and close route through the shared PaneTab, so the
            // .shell__tab chrome is defined once for both strips.
            const key = tabModel.tabKey(tab)
            const active = key === focusedActiveKey
            return (
              <PaneTab
                key={key}
                tab={tab}
                label={labelForTab(tab)}
                {...resultForTab(tab)}
                active={active}
                revealKey={tabRevealRevision}
                tabIndex={active ? 0 : -1}
                dragKey={key}
                onActivate={() => {
                  const { view, opts } = tabModel.tabNavTarget(tab)
                  navTo(view, opts)
                  if (tab.kind === 'chat') focusSelectedChatComposer(tab.id)
                }}
                onClose={() => closeTab(tab)}
                onContextMenu={(event) => openTabMenu(event, tab, null)}
              />
            )
          })}
        </nav>
        )
      })()}
      <main
        className={`shell__content${shellTabStripVisible
          ? ' shell__content--single-builder-strip'
          : ''}`}
        id="main-content"
        tabIndex={-1}
        data-behind-drawer=""
        aria-hidden={modalDrawerOpen || undefined}
        ref={contentElRef}
      >
        {/* Content layer (design §2): app-iframe wrappers (id-sorted) and chat
            wrappers (chatId-sorted) as ONE flat sibling set, never reparented.
            A wrapper is positioned (--paned) when its tab is a visible pane's
            active tab in the tiled path, full-bleed (--active) when it is the
            focused pane's active tab in single-pane, else hidden. DOM identity
            is preserved across 1↔2 panes — the first split changes rects, never
            remounts (finding A). */}

        {/* App iframes — the rendered set is derived synchronously (visibleAppIds
            ∪ warm LRU), id-sorted so React never reparents (a sandbox reparent =
            reload). */}
        {renderedAppIds.map(id => {
          const tabKey = `app:${id}`
          const paned = workspaceChromeActive ? visibleTabRects.get(tabKey) : null
          const heldForChat = !paned
            && String(appToChatCover?.appId ?? '') === String(id)
          const fullBleed = !paned && (tabKey === fullBleedKey || heldForChat)
          const surfaceVisible = !!(paned || fullBleed)
          const appSurfaceInert = !surfaceVisible || heldForChat
          const appRuntimeVisible = visibleAppIds.has(String(id)) && !heldForChat
          // Keep the held frame alive until the chat has painted: apps may
          // legitimately clear their own UI after `frame-visibility:false`, but
          // CSS hides those pixels behind the shared neutral handoff. Its logical
          // runtime remains inactive, so it cannot navigate or claim a capability.
          const appFrameVisible = appRuntimeVisible || heldForChat
          const posStyle = paned ? {
            top: paned.y,
            left: paned.x,
            width: paned.w,
            height: paned.h,
            ...modeViewTransitionStyle('pane', paned.paneId, tabKey),
          } : null
          const app = apps.find(a => String(a.id) === String(id))
          const previewChatId = appRuntimeVisible ? appChatPreviews.previews[String(id)] : null
          const appHostRef = paneHostRef('app', id)
          return (
          <div
            key={id}
            ref={appHostRef}
            data-app-frame-owner=""
            id={paned ? panePanelDomId(paned.paneId, tabKey) : undefined}
            role={paned ? 'tabpanel' : undefined}
            aria-labelledby={paned ? paneTabDomId(paned.paneId, tabKey) : undefined}
            data-tab-key={(multiPane || focusedPaneViewId != null) ? tabKey : undefined}
            data-mode-pane-vt={paned ? paned.paneId : undefined}
            className={paned
              ? 'shell__view shell__app-view shell__view--paned'
              : `shell__view shell__app-view ${fullBleed ? 'shell__view--active' : ''}${heldForChat ? ' shell__app-view--held' : ''}`}
            style={posStyle || undefined}
            inert={appSurfaceInert || undefined}
            aria-hidden={appSurfaceInert ? 'true' : undefined}
            // Clicking a visible pane focuses it (chat panes are not opaque; app
            // iframes swallow interior clicks, so this catches wrapper padding —
            // interior app focus rides the runtime bridge later). Only in the
            // tiled path (finding D-i), and never during a mode scene.
            onPointerDownCapture={paned && !modeBeatActive
              ? () => dispatchWorkspace({ type: 'FOCUS', paneId: paned.paneId }) : undefined}
          >
            <PaneHostProvider hostRef={appHostRef}>
            <LazySurface
              key={`ab-${id}`}
              label="app"
              recoveryKey={`app:${id}`}
              onPending={surfaceVisible ? holdLaunchCover : undefined}
            >
              <AppCanvas
                appId={id}
                // Focused-pane-only: gates safe-area insets + the immersive holder
                // (global last-writer-wins).
                active={tabKey === focusedActiveKey}
                // Visible in ANY pane: gates app navigation and capabilities. A
                // background split's app keeps running and can install sentinels;
                // Settings/immersive-solo/hidden panes exclude it (visibleAppIds).
                // Logical ownership controls app navigation and capabilities.
                visible={appRuntimeVisible}
                // The cover owns the frame's visual lifetime, independently of
                // logical app ownership, so its already-painted pixels remain
                // stable until the chat takes over.
                frameVisible={appFrameVisible}
                // Every visible pane remains painted beneath the modal scrim, but
                // suspend its iframe interaction while the drawer is open OR during any
                // mode scene (cross-origin app interaction is inert throughout).
                interactive={appRuntimeVisible
                  && !modalDrawerOpen && !modeBeatActive}
                // Reaching for the drawer holds whatever a leave would hold, so a
                // heavy game cannot starve the drawer and its sound stops first.
                covered={modalDrawerOpen || drawerOpening}
                edgeSwipeBack={hostEdgeSwipeBack()}
                // The owner's own shell: an app's key request waits over the app
                // while the owner looks at it, an app may show another chat's
                // request for the owner to answer there, and an app that
                // provides models may open the owner's controls for them.
                ownerShell={!isSharedBrowserAccess}
                onChatDraftSaved={adoptSavedChatDraft}
                version={versionForApp(id)}
                storageGeneration={app?.storage_generation}
                appName={app?.name}
                themeColor={app?.theme_color}
                appSlug={app?.slug}
                offlineCapable={!!app?.offline_capable}
                capabilityContract={app?.capability_contract || null}
                subscribeManagedAppEvents={subscribeManagedAppEvents}
                pendingIntent={appIntents[String(id)] || null}
                immersiveMode={immersiveModeForFrame(immersiveRequests, id, {
                  applied: immersiveActive && String(immersiveAppId) === String(id),
                  visible: appRuntimeVisible,
                  conditions: immersiveConditions('menu'),
                })}
                supportsImmersiveMenu
                onNavPush={appNavPush}
                onNavPop={appNavPop}
                onNavReset={appNavReset}
                onAppFocus={focusAppPane}
                onNavForwardResult={appNavForwardResult}
                onAddCredits={openCreditsSettings}
                onImmersive={handleImmersive}
                onIntentDelivered={handleAppIntentDelivered}
                onAppError={handleAppError}
                onHostRequest={handleAppHostRequest}
                onMediaSession={handleMediaSession}
                shellShortcuts={appFrameShortcutBindings(app, shellFrameShortcuts)}
                onShellShortcut={runShellShortcut}
              />
            </LazySurface>
            {previewChatId && <AppChatPreview key={previewChatId} appId={id} chatId={previewChatId}
              hostRef={appHostRef} onOpenChat={openChatFromAppPreview} onClose={appChatPreviews.close} />}
            </PaneHostProvider>
          </div>
          )
        })}
        {/* Chat surfaces — one retained owner per world. Standard's synthetic
            owner always keeps the full content-box geometry; Builder owners keep
            their projected pane geometry even while hidden. During a chat change
            the last painted chat remains as an inert opaque same-world cover until
            the incoming chat reports a stable frame. */}
        {mountedChatPaneLayers.map(({
          world, paneId, presentationPaneId, chatId, role, surfaceKey,
        }) => {
          const tabKey = `chat:${chatId}`
          const standardOwner = world === STANDARD_CHAT_WORLD
          const layoutPaneId = presentationPaneId ?? paneId
          const paneActiveKey = paneModel.activeKeyForOwner(workspace, layoutPaneId) || tabKey
          const builderRect = standardOwner ? null : builderChatTabRects.get(paneActiveKey)
          const builderPainted = !standardOwner
            && effectiveViewMode === 'panes'
            && chatPanesVisible
          // A parked chat keeps its pane's geometry; the pane shows something else.
          const parked = role === 'parked'
          const paned = builderPainted && !parked ? builderRect : null
          const fullBleed = !parked && paneActiveKey === fullBleedKey
            && (standardOwner
              ? effectiveViewMode === 'single'
              : (builderPainted && !paned))
          const surfaceVisible = !!(paned || fullBleed)
          const newChatSession = String(newChatPresentation?.chatId ?? '') === String(chatId)
            ? newChatPresentation
            : null
          const chatSurfaceInteractive = surfaceVisible
            && role === 'active'
            && !settingsOverlay
            && !modalDrawerOpen
          const tabPanel = role !== 'held' && paned
          // A retained owner may belong to the hidden workspace world. Its
          // layers stay mounted for continuity, but only a surface painted by
          // its own world may expose held/staging handoff classes.
          const handoffClass = !settingsOverlay && surfaceVisible && role !== 'active'
            ? ` shell__chat-view--${role}`
            : ''
          // Keep hidden Builder ChatViews laid out at their pane size before a
          // transition. Clearing right/bottom is the geometry half of
          // .shell__view--paned without making the hidden wrapper paint.
          const posStyle = builderRect
            ? {
              top: builderRect.y,
              left: builderRect.x,
              width: builderRect.w,
              height: builderRect.h,
              right: 'auto',
              bottom: 'auto',
            }
            : null
          const chatViewStyle = builderRect
            ? {
              ...posStyle,
              ...(paned ? modeViewTransitionStyle('pane', layoutPaneId, surfaceKey) : {}),
            }
            : undefined
          return (
            <div
              key={surfaceKey}
              ref={paneHostRef('chat', surfaceKey)}
              id={tabPanel ? panePanelDomId(paneId, tabKey) : undefined}
              role={tabPanel ? 'tabpanel' : undefined}
              aria-labelledby={tabPanel ? paneTabDomId(paneId, tabKey) : undefined}
              data-chat-world={world}
              data-chat-id={chatId}
              data-mode-pane-vt={paned ? layoutPaneId : undefined}
              data-tab-key={!standardOwner && (multiPane || focusedPaneViewId != null)
                && role !== 'held'
                ? tabKey : undefined}
              // A ChatView can stay mounted in the parked workspace world so its
              // stream, draft, and scroll controller survive a world flip. Expose
              // one explicit page-level selector for the settled surface that is
              // actually interactive; browser contracts must not accidentally
              // target a retained hidden world or an in-flight handoff layer.
              data-chat-surface={surfaceVisible && role === 'active' ? 'painted' : undefined}
              // Dims this chat's foot while another pane is selected (workspace.css).
              data-pane-unselected={paned && layoutPaneId !== workspace.focusedPaneId ? '' : undefined}
              className={paned
                ? `shell__view shell__view--paned shell__chat-view${handoffClass}`
                : `shell__view shell__chat-view ${fullBleed ? 'shell__view--active' : ''}${handoffClass}`}
              style={chatViewStyle}
              // A retained chat that is not on screen is out of reach through
              // its own hiding (Shell.css), and one behind the drawer through
              // the drawer's barrier. `inert` here would restyle the whole
              // transcript each time it is shown again, so only Settings over a
              // chat and a handoff between two chats set it.
              inert={(surfaceVisible && (!!settingsOverlay || role !== 'active')) || undefined}
              aria-hidden={!surfaceVisible || settingsOverlay || role !== 'active'
                ? 'true' : undefined}
              onPointerDownCapture={paned && role === 'active' && !modeBeatActive
                ? (event) => {
                  const wasFocused = workspaceStateRef.current.ws.focusedPaneId === layoutPaneId
                  dispatchWorkspace({ type: 'FOCUS', paneId: layoutPaneId })
                  if (supportsDesktopPaneComposerFocus()
                    && shouldFocusComposerAfterPanePointer({
                      wasFocused,
                      pointerType: event.pointerType,
                      button: event.button,
                      target: event.target,
                    })) {
                    requestComposer(chatId, { focus: true })
                  }
                }
                : undefined}
            >
              <PaneHostProvider hostRef={paneHostRef('chat', surfaceKey)}>
              <PaneChatView
                chatId={chatId}
                paneId={paneId}
                newChatSession={newChatSession}
                onNewChatSubmit={queueDraftFirstNewChat}
                onNewChatChoice={chooseNewChatAgent}
                onNewChatRetry={retryDraftFirstNewChat}
                onNewChatCommand={handleNewChatCommand}
                onBranchChat={handleBranchChat}
                creationApps={creationApps}
                // Runtime activity and painting are independent during a handoff:
                // staging owns the work while held remains the visual cover.
                runtimeActive={surfaceVisible && chatPanesVisible && role !== 'held'}
                keepTranscriptPainted={surfaceVisible && role === 'held'}
                focusedPresentation={!standardOwner
                  && focusedPaneViewId != null
                  && String(layoutPaneId) === String(focusedPaneViewId)}
                paneContentHeight={builderRect ? builderRect.h : null}
                // Offered while the incoming view is still hidden, so its first
                // load already targets the captured row; it applies only once
                // that view owns the reading position.
                readingHandoff={liveChatModeHandoff?.to === surfaceKey ? liveChatModeHandoff : null}
                onReadingHandoffDone={finishChatModeHandoff}
                // Select before the memo boundary. Passing the replacement Map
                // would rerender every visible chat pane for another chat's run.
                externalRunSignal={chatRunSignalFor(chatId)}
                // A modal drawer owns focus until its close commits. Keeping
                // the request pending avoids a focus-trap/restore race while
                // the already-visible blank closes navigation. The handler is
                // passed only with a request: opening the drawer must not
                // rebuild the chat behind it.
                composerRequest={chatSurfaceInteractive
                  ? composerRequest
                  : null}
                onComposerRequestHandled={chatSurfaceInteractive && composerRequest
                  ? handleComposerRequestHandled
                  : null}
                onSystemEvent={handleSystemEvent}
                markStreamingStart={markStreamingStart}
                markStreamingEnd={markStreamingEnd}
                refreshApps={refreshApps}
                refreshChats={refreshChats}
                markChatOwnerActivity={markChatOwnerActivity}
                loadTheme={loadTheme}
                openAppWithIntent={openAppWithIntent}
                onInternalNav={handleChatInternalNav}
                onOpenProviderSettings={openProviderSettings}
                onChatMissing={handlePaneChatMissing}
                onFirstMessage={handlePaneChatFirstMessage}
                archived={archivedChatIds.has(String(chatId))}
                setChatArchived={setChatArchived}
                onDisplayReady={role === 'held' || !surfaceVisible
                  ? null
                  : handlePaneChatDisplayReady}
              />
              </PaneHostProvider>
            </div>
          )
        })}
        {/* Apps launcher — one canonical workspace surface, positioned and
            moved by the same tab/pane projection as chats and installed apps.
            Drawer owns the launcher interactions and portals them into this
            stable host so app management remains one implementation. */}
        {(() => {
          const appsPos = appsPaned
            ? {
              top: appsPaned.y,
              left: appsPaned.x,
              width: appsPaned.w,
              height: appsPaned.h,
              ...modeViewTransitionStyle('pane', appsPaned.paneId, APPS_KEY),
            }
            : null
          const appsTabPanel = appsPaned
          const appsSurfaceVisible = !!(appsPaned || appsFullBleed)
          const appsSurfaceInert = !appsSurfaceVisible
          return (
            <div
              key="apps"
              id={appsTabPanel ? panePanelDomId(appsPaned.paneId, APPS_KEY) : undefined}
              role={appsTabPanel ? 'tabpanel' : undefined}
              aria-labelledby={appsTabPanel ? paneTabDomId(appsPaned.paneId, APPS_KEY) : undefined}
              data-tab-key={appsTabPanel ? APPS_KEY : undefined}
              data-mode-pane-vt={appsPaned ? appsPaned.paneId : undefined}
              className={appsPaned
                ? 'shell__view shell__view--paned shell__apps-view'
                : `shell__view shell__apps-view ${appsFullBleed ? 'shell__view--active' : ''}`}
              style={appsPos || undefined}
              inert={appsSurfaceInert || undefined}
              aria-hidden={appsSurfaceInert ? 'true' : undefined}
              onPointerDownCapture={appsPaned && !modeBeatActive
                ? () => dispatchWorkspace({ type: 'FOCUS', paneId: appsPaned.paneId })
                : undefined}
            >
              <div className="shell__apps-host" ref={setAppsDirectoryHost} />
            </div>
          )
        })()}
        {/* Projects launcher — a canonical workspace destination below Apps. */}
        {(() => {
          const projectListPos = projectsPaned
            ? {
              top: projectsPaned.y,
              left: projectsPaned.x,
              width: projectsPaned.w,
              height: projectsPaned.h,
              ...modeViewTransitionStyle('pane', projectsPaned.paneId, PROJECTS_KEY),
            }
            : null
          const surfaceVisible = projectsVisibleAsTab
            && !!(projectsPaned || projectsFullBleed)
          return (
            <div
              key="projects"
              ref={paneHostRef('projects', 'projects')}
              id={projectsPaned ? panePanelDomId(projectsPaned.paneId, PROJECTS_KEY) : undefined}
              role={projectsPaned ? 'tabpanel' : undefined}
              aria-labelledby={projectsPaned ? paneTabDomId(projectsPaned.paneId, PROJECTS_KEY) : undefined}
              data-tab-key={projectsPaned ? PROJECTS_KEY : undefined}
              data-mode-pane-vt={projectsPaned ? projectsPaned.paneId : undefined}
              className={projectsPaned
                ? 'shell__view shell__view--paned shell__projects-view'
                : `shell__view shell__projects-view ${projectsFullBleed ? 'shell__view--active' : ''}`}
              style={projectListPos || undefined}
              inert={!surfaceVisible || undefined}
              aria-hidden={!surfaceVisible ? 'true' : undefined}
              onPointerDownCapture={projectsPaned && !modeBeatActive
                ? () => dispatchWorkspace({ type: 'FOCUS', paneId: projectsPaned.paneId })
                : undefined}
            >
              <PaneHostProvider hostRef={paneHostRef('projects', 'projects')}>
              {projectsDirectoryShown && (
                <LazySurface
                  label="projects-directory"
                  onPending={surfaceVisible ? holdLaunchCover : undefined}
                >
                  <ProjectsDirectory
                    projects={pins.projectedItems.projects}
                    liveStates={projectLiveStates}
                    liveChatById={chatById}
                    pinnedChatIds={pinnedChatIds}
                    templates={projectTemplates}
                    status={projectsStatus}
                    onRetry={() => Promise.all([
                      projectsQuery.refetch(),
                      projectTemplatesQuery.refetch(),
                    ])}
                    onOpen={openProject}
                    onCreate={createProjectFromTemplate}
                    onImportGithub={importProjectFromGithub}
                    onImportSource={importProjectSource}
                    onImportFiles={importProjectFromFiles}
                    onNotice={notifyShell}
                    onRename={renameProject}
                    onColor={setProjectColor}
                    onPin={pinProject}
                    onDelete={deleteProject}
                    onOpenRemote={invite => openProject({ id: remoteProjectId(invite.id) })}
                    onOpenAccount={() => openSettingsSection('mobius-account')}
                  />
                </LazySurface>
              )}
              </PaneHostProvider>
            </div>
          )
        })()}
        {/* One stable file/editor surface per open project. The companion chat is
            always its ordinary chat tab and therefore reuses the shell's sole
            PaneChatView mount for that chat id. */}
        {renderedProjectIds.map((projectId) => {
          const project = projectById.get(projectId)
          const sourceApp = sourceAppByWorkspaceId.get(projectId)
          const remote = remoteProjectById.get(projectId)
          if (!project && !sourceApp && !remote) return null
          const key = tabModel.tabKey(tabModel.projectTab(projectId))
          const paned = workspaceChromeActive ? visibleTabRects.get(key) : null
          const fullBleed = !paned && fullBleedKey === key
          const pos = paned
            ? {
              top: paned.y,
              left: paned.x,
              width: paned.w,
              height: paned.h,
              ...modeViewTransitionStyle('pane', paned.paneId, key),
            }
            : null
          const visible = !!(paned || fullBleed)
          // The project in front covers the whole content area, including the
          // Möbius tab strips (shell--project-open).
          const covering = projectOpen && !sourceApp && visible && (key === focusedActiveKey || fullBleed)
          return (
            <div
              key={key}
              ref={paneHostRef('project', key)}
              id={paned ? panePanelDomId(paned.paneId, key) : undefined}
              role={paned ? 'tabpanel' : undefined}
              aria-labelledby={paned ? paneTabDomId(paned.paneId, key) : undefined}
              data-tab-key={paned ? key : undefined}
              data-mode-pane-vt={paned ? paned.paneId : undefined}
              className={`${paned
                ? 'shell__view shell__view--paned shell__project-view'
                : `shell__view shell__project-view ${fullBleed ? 'shell__view--active' : ''}`}${covering ? ' shell__project-view--covering' : ''}`}
              style={covering ? undefined : (pos || undefined)}
              inert={!visible || undefined}
              aria-hidden={!visible ? 'true' : undefined}
              onPointerDownCapture={paned && !modeBeatActive
                ? () => dispatchWorkspace({ type: 'FOCUS', paneId: paned.paneId })
                : undefined}
            >
              <PaneHostProvider hostRef={paneHostRef('project', key)}>
              <LazySurface
                label="project-workspace"
                recoveryKey={key}
                onPending={visible ? holdLaunchCover : undefined}
              >
                {sourceApp ? (
                  <AppSourceWorkspace
                    app={sourceApp}
                    requiresApply={linkedProjectAppIds.has(String(sourceApp.id))}
                    onOpenApp={() => navTo('canvas', { appId: sourceApp.id })}
                  />
                ) : remote ? (
                  <RemoteProject
                    projectId={projectId}
                    invite={remote}
                    requestedTab={String(projectTabRequest?.projectId) === String(projectId) ? projectTabRequest : null}
                    visible={visible}
                    inFront={covering}
                    onBack={backToProjects}
                    onTabRequestHandled={handledProjectTabRequest}
                  />
                ) : (
                  <ProjectWorkspace
                    project={project}
                    linkedApp={appById.get(linkedProjectAppId(project))}
                    onOpenApp={() => navTo('canvas', { appId: linkedProjectAppId(project) })}
                    onOpenChat={chat => openProjectChat(project, chat)}
                    liveChatById={chatById}
                    onCreateChat={(chatId, options) => createNamedProjectChat(project, chatId, options)}
                    onFocusComposer={focusNewProjectChat}
                    onReplaceChat={moveComposerDraft}
                    chatIsBusy={chatId => streamingChatIdsRef.current.has(chatId) || recoveredChatIdsRef.current.has(chatId)}
                    onStartChat={() => projectStartingChat(project)}
                    onChatOnScreenChange={chatId => reportProjectChatOnScreen(project.id, chatId)}
                    pinnedChatIds={pinnedChatIds}
                    ownerInputChatIds={ownerInputChatIds}
                    chatActions={projectChatActions(project)}
                    allowOpenInNewTab={!sharedBrowserAccess}
                    renderChat={(chatId, { active, newChat }) => renderHostedChat(chatId, {
                      projectId: project.id,
                      active: active && visible,
                      newChat,
                      paneId: paned?.paneId ?? null,
                    })}
                    requestedTab={String(projectTabRequest?.projectId) === String(project.id) ? projectTabRequest : null}
                    visible={visible}
                    inFront={covering}
                    onBack={backToProjects}
                    onTabRequestHandled={handledProjectTabRequest}
                    startRenaming={String(projectRenameId) === String(project.id)}
                    onRename={name => renameProject(project, name)}
                    onRenameEnd={() => setProjectRenameId(null)}
                    onDelete={() => deleteProject(project)}
                  />
                )}
              </LazySurface>
              </PaneHostProvider>
            </div>
          )
        })}
        {!sharedBrowserAccess && [...new Set([
          ...openTabs.filter(tab => tab.kind === 'file').map(tab => tab.id),
          activeFilePath,
          fileCover?.path,
        ])].filter(Boolean).map(filePath => {
          const key = tabModel.tabKey(tabModel.fileTab(filePath))
          const paned = workspaceChromeActive ? visibleTabRects.get(key) : null
          const fullBleed = !paned && fullBleedKey === key
          // File reads only happen for visible panes; closing or switching away
          // releases the read and image/PDF resources instead of caching bytes.
          const cover = !paned && !fullBleed && fileCover?.path === filePath ? fileCover.phase : null
          if (!paned && !fullBleed && !cover) return null
          return (
            <div
              key={key}
              id={paned ? panePanelDomId(paned.paneId, key) : undefined}
              role={paned ? 'tabpanel' : undefined}
              aria-labelledby={paned ? paneTabDomId(paned.paneId, key) : undefined}
              aria-hidden={cover ? true : undefined}
              inert={!!cover}
              data-tab-key={paned ? key : undefined}
              data-mode-pane-vt={paned ? paned.paneId : undefined}
              className={paned ? 'shell__view shell__view--paned'
                : `shell__view shell__view--active${cover ? ` shell__file-view--${cover}` : ''}`}
              onAnimationEnd={cover === 'leaving' ? event => {
                if (event.target === event.currentTarget) setFileExit(current => ({ ...current, cover: null }))
              } : undefined}
              style={paned ? {
                top: paned.y, left: paned.x, width: paned.w, height: paned.h,
                ...modeViewTransitionStyle('pane', paned.paneId, key),
              } : undefined}
              onPointerDownCapture={paned && !modeBeatActive
                ? () => dispatchWorkspace({ type: 'FOCUS', paneId: paned.paneId }) : undefined}
            >
              <LazySurface label="file-workspace" recoveryKey={key}>
                <FileWorkspace
                  path={filePath}
                  reveal={fileReveal.path === filePath ? fileReveal : null}
                  onBack={(fullBleed || cover) && !shellTabStripVisible ? navigateBackward : undefined}
                  onOpenLink={handleChatInternalNav}
                />
              </LazySurface>
            </div>
          )
        })}
        {/* One ArtifactWorkspace per open artifact tab (website iframe / latex
            pdf preview), positioned exactly like the project surfaces above.
            The viewer is independent of its project: no project chrome. */}
        {renderedArtifactIds.map((artifactRef) => {
          const parsed = tabModel.parseArtifactTabId(artifactRef)
          if (!parsed) return null
          const sourceApp = sourceAppByWorkspaceId.get(parsed.projectId)
          const key = tabModel.tabKey(tabModel.makeTab('artifact', artifactRef))
          const paned = workspaceChromeActive ? visibleTabRects.get(key) : null
          const fullBleed = !paned && fullBleedKey === key
          const pos = paned
            ? {
              top: paned.y,
              left: paned.x,
              width: paned.w,
              height: paned.h,
              ...modeViewTransitionStyle('pane', paned.paneId, key),
            }
            : null
          const visible = !!(paned || fullBleed)
          return (
            <div
              key={key}
              ref={paneHostRef('project', key)}
              id={paned ? panePanelDomId(paned.paneId, key) : undefined}
              role={paned ? 'tabpanel' : undefined}
              aria-labelledby={paned ? paneTabDomId(paned.paneId, key) : undefined}
              data-tab-key={paned ? key : undefined}
              data-mode-pane-vt={paned ? paned.paneId : undefined}
              className={paned
                ? 'shell__view shell__view--paned shell__project-view'
                : `shell__view shell__project-view ${fullBleed ? 'shell__view--active' : ''}`}
              style={pos || undefined}
              inert={!visible || undefined}
              aria-hidden={!visible ? 'true' : undefined}
              onPointerDownCapture={paned && !modeBeatActive
                ? () => dispatchWorkspace({ type: 'FOCUS', paneId: paned.paneId })
                : undefined}
            >
              <PaneHostProvider hostRef={paneHostRef('project', key)}>
              <LazySurface
                label="artifact-workspace"
                recoveryKey={key}
                onPending={visible ? holdLaunchCover : undefined}
              >
                {sourceApp ? (
                  <AppSourceWorkspace
                    app={sourceApp}
                    requiresApply={linkedProjectAppIds.has(String(sourceApp.id))}
                    onOpenApp={() => navTo('canvas', { appId: sourceApp.id })}
                  />
                ) : remoteProjectInvite(parsed.projectId) ? (
                  <RemoteArtifact
                    projectId={parsed.projectId}
                    artifactId={parsed.artifactId}
                    projectName={remoteProjectById.get(parsed.projectId)?.project_name}
                    onOpenProject={() => navTo('project', { projectId: parsed.projectId })}
                    allowOpenInNewTab={!sharedBrowserAccess}
                  />
                ) : (
                  <ArtifactWorkspace
                    projectId={parsed.projectId}
                    project={projectById.get(parsed.projectId)}
                    onOpenApp={appId => navTo('canvas', { appId })}
                    artifactId={parsed.artifactId}
                    onOpenProject={() => navTo('project', { projectId: parsed.projectId })}
                    allowOpenInNewTab={!sharedBrowserAccess}
                  />
                )}
              </LazySurface>
              </PaneHostProvider>
            </div>
          )
        })}
        {/* One embedded chat per open tab of a chat that lives on another
            Möbius (shared with the owner, or a remote project's), positioned
            like the surfaces above. */}
        {renderedRemoteChatIds.map((ref) => {
          const parsed = tabModel.parseRemoteChatTabId(ref)
          if (!parsed) return null
          const key = tabModel.tabKey(tabModel.makeTab('remote-chat', ref))
          const paned = workspaceChromeActive ? visibleTabRects.get(key) : null
          const fullBleed = !paned && fullBleedKey === key
          const pos = paned
            ? {
              top: paned.y,
              left: paned.x,
              width: paned.w,
              height: paned.h,
              ...modeViewTransitionStyle('pane', paned.paneId, key),
            }
            : null
          const visible = !!(paned || fullBleed)
          return (
            <div
              key={key}
              ref={paneHostRef('remote-chat', key)}
              id={paned ? panePanelDomId(paned.paneId, key) : undefined}
              role={paned ? 'tabpanel' : undefined}
              aria-labelledby={paned ? paneTabDomId(paned.paneId, key) : undefined}
              data-tab-key={paned ? key : undefined}
              data-mode-pane-vt={paned ? paned.paneId : undefined}
              className={paned
                ? 'shell__view shell__view--paned shell__project-view'
                : `shell__view shell__project-view ${fullBleed ? 'shell__view--active' : ''}`}
              style={pos || undefined}
              inert={!visible || undefined}
              aria-hidden={!visible ? 'true' : undefined}
              onPointerDownCapture={paned && !modeBeatActive
                ? () => dispatchWorkspace({ type: 'FOCUS', paneId: paned.paneId })
                : undefined}
            >
              <PaneHostProvider hostRef={paneHostRef('remote-chat', key)}>
              <LazySurface
                label="remote-chat"
                recoveryKey={key}
                onPending={visible ? holdLaunchCover : undefined}
              >
                {parsed.inviteId ? (
                  <ReceivedChatPane
                    invite={receivedRowByRef.get(ref)?.invite || null}
                    listFailed={receivedChats.isError}
                    active={visible}
                    renderChat={(chatId, { active, composerTop }) => renderHostedChat(chatId, {
                      active, composerTop, paneId: paned?.paneId ?? null,
                    })}
                  />
                ) : <RemoteProjectChat
                  projectId={parsed.projectId}
                  projectName={remoteProjectById.get(parsed.projectId)?.project_name}
                  chatId={parsed.chatId}
                  onOpenProject={() => navTo('project', { projectId: parsed.projectId })}
                  onClose={() => closeRemoteChat(ref)}
                />}
              </LazySurface>
              </PaneHostProvider>
            </div>
          )
        })}
        {/* Settings surface — ONE wrapper, positioned like a chat/app content
            wrapper (paned) when it is a visible builder tab, full-bleed when the
            takeover overlay is up. Keyed 'settings' so React reconciles it by key
            regardless of the sibling app/chat arrays' lengths, preserving
            SettingsView identity across the tab<->overlay conversion. */}
        {settingsMounted && (() => {
          const settingsPos = settingsPaned
            ? {
              top: settingsPaned.y,
              left: settingsPaned.x,
              width: settingsPaned.w,
              height: settingsPaned.h,
              ...modeViewTransitionStyle('pane', settingsPaned.paneId, SETTINGS_KEY),
            }
            : null
          const settingsTabPanel = settingsPaned
          const settingsSurfaceVisible = !!(settingsPaned || settingsFullBleed)
          const settingsSurfaceInert = !settingsSurfaceVisible
          return (
          <div
            key="settings"
            ref={paneHostRef('settings', 'settings')}
            id={settingsTabPanel
              ? panePanelDomId(settingsPaned.paneId, SETTINGS_KEY)
              : undefined}
            role={settingsTabPanel ? 'tabpanel' : undefined}
            aria-labelledby={settingsTabPanel
              ? paneTabDomId(settingsPaned.paneId, SETTINGS_KEY)
              : undefined}
            data-tab-key={settingsPaned ? SETTINGS_KEY : undefined}
            data-mode-pane-vt={settingsPaned ? settingsPaned.paneId : undefined}
            className={settingsPaned
              ? 'shell__view shell__view--paned shell__settings-view'
              : `shell__view shell__settings-view ${settingsFullBleed ? 'shell__view--active' : ''}`}
            style={settingsPos || undefined}
            inert={settingsSurfaceInert || undefined}
            aria-hidden={settingsSurfaceInert ? 'true' : undefined}
            onPointerDownCapture={settingsPaned && !modeBeatActive
              ? () => dispatchWorkspace({ type: 'FOCUS', paneId: settingsPaned.paneId })
              : undefined}
          >
            <PaneHostProvider hostRef={paneHostRef('settings', 'settings')}>
            <Suspense fallback={<SurfaceLoading label="Loading settings" />}>
              <SettingsView
                onThemeChange={loadTheme}
                onOpenChat={selectChat}
                onStartChat={draft => { void newChat({ draft, forceNew: true }) }}
                onOpenApp={appId => navTo('canvas', { appId })}
                focusTarget={settingsFocusTarget}
                active={settingsFullBleed || !!settingsPaned}
                refreshToken={settingsRefreshToken}
                onLeaveSharedAccess={sharedBrowserAccess?.onLeave || null}
                onStatusBarThemeReload={reloadShell}
              />
            </Suspense>
            </PaneHostProvider>
          </div>
          )
        })()}
        {/* The landing is only the passive null-slot home. An owner-initiated
            New Chat already renders above as its canonical ChatView. */}
        {fullBleedKey === EMPTY_SINGLE_SURFACE_KEY && (
          <div
            key="home-new-chat"
            ref={paneHostRef('chat', 'home-new-chat')}
            className="shell__view shell__chat-view shell__view--active"
          >
            <PaneHostProvider hostRef={paneHostRef('chat', 'home-new-chat')}>
            <NewChatLanding
              failure={newChatLandingFailure}
              onRetry={requestEmptySingleNewChat}
            />
            </PaneHostProvider>
          </div>
        )}
        {/* Chrome layer — sibling AFTER the content wrappers, over the whole
            content box, carrying its own inert. Only at ≥2 visible leaves and
            never while Settings overlays. Draws per-pane strips and dividers;
            no content lives here. */}
        {workspaceChromeActive && (
          <WorkspaceChrome
            // INV 9 / finding 10: during the exit deal the chrome is not just
            // pointer-transparent (CSS) but fully INERT — keyboard-unfocusable and
            // aria-hidden — so a tab/divider that already held focus can't process
            // Enter/arrow input while its captured scene is moving.
            inert={modeBeatActive}
            workspace={workspace}
            projection={projection}
            mode={workspaceMode}
            contentRect={contentRect}
            contentElRef={contentElRef}
            dispatchWorkspace={dispatchWorkspace}
            navTo={navTo}
            labelForTab={labelForTab}
            resultForTab={resultForTab}
            onTabContextMenu={openTabMenu}
            // The ONE shared user-close action — WorkspaceChrome owns no private
            // close dispatcher or transition timing.
            onCloseTab={closeTab}
            focusedPaneViewId={focusedPaneViewId}
            onTogglePaneFocus={toggleFocusedPaneView}
            onChatPaneSelected={focusSelectedChatComposer}
            revealKey={tabRevealRevision}
          />
        )}
      </main>
      {/* Someone else's browser shows nothing from apps in any case. */}
      {!sharedBrowserAccess && <SafeModeNote />}
      {/* Full-bleed apps need the shell exit. Bar-collapse apps retain their own
          header/logo, whose hold gesture is the way back. */}
      {immersiveActive && immersiveMode === 'full' && (
        <button
          ref={immersiveExitRef}
          type="button"
          className="shell__immersive-exit"
          aria-label="Exit full screen"
          data-behind-drawer=""
          aria-hidden={modalDrawerOpen || undefined}
          onClick={() => dispatchImmersive({ type: 'exit', appId: immersiveAppId })}
        >
          <CollapseSm width={18} height={18} aria-hidden="true" />
        </button>
      )}
      {tabMenu && (
        <WorkspaceTabMenu
          menu={tabMenu}
          menuRef={tabMenuRef}
          pane={workspace.panes[tabMenu.paneId]}
          projectAction={tabProjectAction}
          onKeyDown={handleTabMenuKeyDown}
          onClose={closeTabMenu}
          onCloseTab={closeTab}
          dispatchWorkspace={dispatchWorkspace}
          onOpenProject={openProject}
          onAddSource={addSourceToProjects}
        />
      )}
    </div>
    </HistoryDismissProvider>
    </WaitingPaymentsPushedContext.Provider>
    </DesktopSidebarContext.Provider>
  )
}
