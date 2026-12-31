import DrawerStatusMarker from './DrawerStatusMarker.jsx'
import { Fragment, lazy, memo, useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react'
import { createPortal } from 'react-dom'
import { PaneHostProvider } from '../ui/PaneHost.jsx'
import { useQueryClient } from '@tanstack/react-query'
import {
  Archive,
  Clock,
  Members,
  Pause,
  Pin,
  Play,
  Stop,
} from '@openai/apps-sdk-ui/components/Icon'
import { itemDisplayName } from '../../lib/itemDisplayName.js'
import { projectSourceAction } from '../../lib/projectSourceAction.js'
import { api, reservePinnedIntent } from '../../api/client.js'
import { appQueries, chatQueries, projectQueries } from '../../hooks/queries.js'
import { useHistoryDismiss } from '../../hooks/useHistoryDismiss.jsx'
import {
  NewChatNavIcon,
  ProjectsNavIcon,
  SettingsNavIcon,
} from '../navigationIcons.js'
import AppIcon from '../AppIcon.jsx'
import ListRow from '../ui/ListRow.jsx'
import LazySurface from '../ErrorBoundary/LazySurface.jsx'
import DrawerAppsStrip from './DrawerAppsStrip.jsx'
import UpdateWaitingDot from './UpdateWaitingDot.jsx'
import ProjectIdentityIcon from '../Projects/ProjectIdentityIcon.jsx'
import {
  computePinnedDrag,
  observePinnedOrderHandoff,
  pinnedEntriesMatchRanks,
  pinnedOrderHandoffStatus,
  projectPinnedEntries,
  reconcilePinnedOrder,
} from './pinnedReorder.js'
import {
  drawerCloseWatchdogMs,
  isHorizontalDrawerSwipe,
  restoreDrawerFocus,
  shouldSuppressDrawerSwipeClick,
  shouldAutoRevealActiveChat,
  clearDrawerGestureStyles,
  settleDrawerSwipe,
  watchDismissPointerEnd,
} from '../../lib/drawerLifecycle.js'
import DrawerItemActionMenu from './DrawerItemActionMenu.jsx'
import ExtraSheet from '../AppExtras/ExtraSheet.jsx'
import { useAppExtras } from '../AppExtras/appExtrasContext.js'
import { part } from '../AppExtras/part.jsx'
import InlineRenameInput from './InlineRenameInput.jsx'
import useItemMenuGestures, { itemMenuPlacement } from './useItemMenuGestures.js'
import useHeldTouchPan from '../Shell/heldTouchPan.js'
import {
  buildDrawerSections,
  shouldSuppressReleaseClick,
  filterInstalledApps,
  findDrawerMenuItem,
} from './drawerInformationArchitecture.js'
import RecentsDateHeading from './RecentsDateHeading.jsx'
import { useRecentsByDate } from './recentsByDate.js'
import { isDrawerAppShareEligible } from './appShareState.js'
import { recentsProjectChip } from '../../lib/recentsProjectChip.js'
import {
  clampDrawerRowWindow,
  drawerListMinHeight,
  drawerRowSpacerHeights,
  drawerRowWindow,
  onDrawerRowHeightChange,
  drawerRowWindowForIndex,
  drawerRowWindowNearsEnd,
  initialDrawerRowWindow,
  sameDrawerRowWindow,
} from './drawerRowWindow.js'
import {
  DESKTOP_SIDEBAR_DEFAULT_WIDTH,
} from '../Shell/useDesktopSidebar.js'
import { captureLayoutSpace, clientLengthToLayout } from '../../lib/layoutSpace.js'
import { lockTextSelection } from '../../lib/textSelectionLock.js'
import useKeyboardBarrier from '../../hooks/useKeyboardBarrier.js'
import SidebarResizeHandle from '../Shell/SidebarResizeHandle.jsx'
import { writeClipboardText } from '../../runtime/clipboard.js'
import { drawerNameMaxLength, saveDrawerRename } from './drawerRename.js'
import { appBadgeIntent, drawerRowUnread } from './appBadge.js'
import { leaveReceivedChat } from '../../lib/receivedChats.js'
import { parseRemoteChatTabId, receivedChatTabId } from '../Shell/tabModel.js'
import { PeoplePictures } from '../ui/PersonPicture.jsx'
import './Drawer.css'

// The Apps pane and the install and share sheets open on request, so their code
// downloads then rather than with the drawer every launch needs. Each sits in
// its own LazySurface: a failed download stays inside that pane or sheet.
const AppsDirectory = lazy(() => import('./AppsDirectory.jsx'))
const InstallSheet = lazy(() => import('./InstallSheet.jsx'))
const ShareAppSheet = lazy(() => import('./ShareAppSheet.jsx'))
const ChatShareSheet = lazy(() => import('../ChatShare/ChatShareSheet.jsx'))

// Chats / Shared / Archived. The Chats tab keeps its stored id `recents`, so a
// device that remembered it before the tab was renamed still opens on it.
const LIST_TABS = ['recents', 'shared', 'archived']
const LIST_TAB_KEY = 'mobius:drawer:list-tab'
const LIST_TAB_LABELS = { recents: 'Chats', shared: 'Shared', archived: 'Archived' }
const LIST_TAB_ICONS = { recents: Clock, shared: Members, archived: Archive }
// What each list says while it loads, fails or is empty.
const LIST_TAB_WORDS = {
  recents: { loading: 'chats', unavailable: 'Chats', empty: 'Nothing recent yet' },
  shared: { loading: 'shared chats', unavailable: 'Shared chats', empty: 'Chats you share show here. Share one from its menu.' },
  archived: { loading: 'archived chats', unavailable: 'Archived chats', empty: 'No archived chats. Archive one from its menu to file it here.' },
}
// The server list each tab pages through. Every first read of the chat list
// carries all live shared chats (routes/chats always-listed ids), so Shared
// has nothing more to page: it is complete once the list has loaded.
const SHARED_LIST_PAGING = Object.freeze({ exhausted: true })
function listTabSegment(tab) {
  if (tab === 'shared') return null
  return tab === 'archived' ? 'archived' : 'recents'
}
// The tab an arrow key moves to, wrapping at either end.
function neighbourListTab(tab, step) {
  const at = LIST_TABS.indexOf(tab)
  return LIST_TABS[(at + step + LIST_TABS.length) % LIST_TABS.length]
}

function readListTab() {
  try {
    const stored = globalThis.localStorage?.getItem(LIST_TAB_KEY)
    return LIST_TABS.includes(stored) ? stored : 'recents'
  } catch { return 'recents' }
}

function writeListTab(tab) {
  try { globalThis.localStorage?.setItem(LIST_TAB_KEY, tab) } catch {}
}

// Module-level constant so default Set props are stable across renders.
// A fresh `new Set()` per call would break identity-based memoization
// downstream.
const EMPTY_SET = new Set()
const EMPTY_LIST = []

// Content still below the viewport bottom, in the scroller's own units.
function scrollBelowViewport(root) {
  return root.scrollHeight - root.scrollTop - root.clientHeight
}

function Drawer({
  open,
  // `{ tab }`: show that list; each new object asks again.
  listRequest = null,
  onInternalNav,
  persistent = false,
  width = DESKTOP_SIDEBAR_DEFAULT_WIDTH,
  onWidthChange,
  interactionLocked = false,
  onClose,
  apps,
  appsStatus = 'success',
  onRetryApps,
  activeView,
  activeAppId,
  projects = EMPTY_LIST,
  activeProjectChatProjectId,
  onProject,
  onProjectsOpen,
  chats,
  chatsStatus = 'success',
  // The chat list is paged (hooks/chatListQuery.js): each list tab's
  // `{ depth, exhausted, loading, error }` (undefined before the first list
  // read: nothing is exhausted yet), and the loader for its next page.
  chatPaging,
  onLoadMoreChats,
  onRetryChats,
  activeChatId,
  onChat,
  // Chats other people shared with the owner (lib/receivedChats.js rows), the
  // one on screen by its tab id, and `(inviteId)` to open one.
  receivedChats = EMPTY_LIST,
  activeRemoteChatRef = null,
  onReceivedChat,
  onApp,
  onAddSourceToProjects,
  onNewChat,
  onDeleteChat,
  // Owner filing: (chatId, archived) moves a chat between Recents and Archived.
  onSetChatArchived,
  // Shell owns chat rename and every pin, so a project page's Chats list acts
  // through the same paths: (chatId, title), and usePinnedItemMutations().
  onRenameChat,
  pins,
  onDeleteApp,
  onDeleteAppData,
  onNotice,
  onSettings,
  appsActive = false,
  onAppsOpen,
  appsHost,
  nowPlaying,
  onNowPlayingOpen,
  onNowPlayingControl,
  // Set of chat ids whose agent is currently streaming. Used to
  // show a small accent dot next to the row label so the user can
  // see at a glance which background builds are still running.
  // Sourced from Shell (the only place that knows when a turn is
  // active across the whole app). Defaults to an empty Set so the
  // drawer renders cleanly if no parent supplies the prop.
  streamingChatIds,
  // Set of chat ids with an interaction waiting on the owner. This state takes
  // visual precedence over streaming because the agent cannot make progress
  // until the owner acts.
  ownerInputChatIds,
  keyWaitingAppIds,
  // Set of chats whose latest unacknowledged terminal run genuinely failed.
  // Planned restart parks never enter this set.
  failedChatIds,
  // Set of chat ids whose latest background run finished while the
  // user was elsewhere. Rendered as a green attention dot, distinct by
  // colour from the accent streaming dot above (neither animates).
  attentionChatIds,
  // Set of app ids that first appeared in the fetched list this session
  // (freshly built or App-Store-installed). Rendered as the same green
  // dot as chat attention, cleared by Shell when the app is opened —
  // an arrival cue before normal open recency takes over.
  newAppIds,
  // Truthy when local provider credentials are missing or their status could
  // not be checked. Drives a small warning dot on Settings.
  settingsWarning,
  // Truthy when the last automatic update left the owner a step to take.
  // Drives an amber dot on Settings, in the chats' status column. The row
  // shows one dot: this one outranks the provider dot.
  updateNeedsOwner,
  // Shared flag raised while a row is being dragged into the workspace. The
  // swipe-to-close handlers stand down for that same pointer stream.
  dragActiveRef,
  // The workspace controller owns the row pointer until its held intent is
  // clear, then calls the matching row for menu/reorder work.
  drawerRowGesturesRef,
}) {
  const appsHostRef = useMemo(() => ({ current: appsHost }), [appsHost])
  const streamingSet = streamingChatIds || EMPTY_SET
  const ownerInputSet = ownerInputChatIds || EMPTY_SET
  const keyWaitingSet = keyWaitingAppIds || EMPTY_SET
  const failedSet = failedChatIds || EMPTY_SET
  const attentionSet = attentionChatIds || EMPTY_SET
  const newAppSet = newAppIds || EMPTY_SET
  // Projects are reached only through the Projects entry, so it stays lit on
  // the Projects screen, inside a project, and in a project's chat — the same
  // rule as the collapsed rail.
  const projectsActive = activeView === 'projects'
    || activeView === 'project'
    || Boolean(activeProjectChatProjectId)
  const projectsById = useMemo(() => new Map(projects.map(project => [String(project.id), project])), [projects])
  // One source of truth for which row the focused pane is showing, so a chat
  // and an app are selected by the same rule wherever the row is rendered.
  const isRowActive = ({ kind, item }) => (
    kind === 'chat'
      ? activeView === 'chat' && activeChatId === item.id
      : kind === 'remote-chat'
      ? activeView === 'remote-chat' && activeRemoteChatRef === item.id
      : activeView === 'canvas' && Number(activeAppId) === Number(item.id)
  )
  // The chat row the focused pane shows, wherever the chat lives.
  const activeChatRow = activeView === 'remote-chat'
    ? { kind: 'remote-chat', id: activeRemoteChatRef }
    : { kind: 'chat', id: activeChatId }
  const pinnedReorderGenerationRef = useRef(0)
  const [pinnedOrderHandoff, setPinnedOrderHandoff] = useState(null)
  // Chats, Shared and Archived are three lists in one panel, windowed by the
  // same machinery below; each device remembers which one it shows.
  const [listTab, setListTab] = useState(readListTab)
  const listWords = LIST_TAB_WORDS[listTab]
  const [listMinHeight, setListMinHeight] = useState(0)
  const selectListTab = useCallback((tab) => {
    // A shorter list would shrink the scroll extent and the browser would clamp
    // scrollTop, so floor the lists section at the height that keeps the
    // current viewport bottom reachable.
    const root = navigationScrollRef.current
    const section = listSectionRef.current
    setListMinHeight(root && section
      ? drawerListMinHeight(section.offsetHeight, scrollBelowViewport(root))
      : 0)
    setListTab(tab)
    writeListTab(tab)
  }, [])
  useEffect(() => {
    if (listRequest) selectListTab(listRequest.tab)
  }, [listRequest, selectListTab])
  // Pins still in flight are already applied; Shell owns pin mutations.
  const projectedDrawerItems = pins.projectedItems
  const {
    pinned: basePinnedItems,
    recents: allRecents,
    shared: sharedItems,
    received: receivedItems,
    recentApps,
    archived: archivedItems,
    apps: sortedApps,
  } = useMemo(() => buildDrawerSections(
    projectedDrawerItems.chats,
    projectedDrawerItems.apps,
    receivedChats,
  ), [projectedDrawerItems, receivedChats])
  // Recents may be grouped by date (a Settings choice, on by default). The
  // headings are list entries of one row height, so windowing stays exact; a
  // collapsed group's rows are left out of the list, not hidden in place.
  const { items: groupedRecents, toggle: toggleRecentsGroup } = useRecentsByDate(allRecents, activeChatRow.id)
  const listItems = listTab === 'archived'
    ? archivedItems
    : listTab === 'shared' ? sharedItems : groupedRecents

  const pinnedItems = useMemo(() => (
    pinnedOrderHandoff
      ? projectPinnedEntries(basePinnedItems, pinnedOrderHandoff.visibleKeys)
      : basePinnedItems
  ), [basePinnedItems, pinnedOrderHandoff])

  // Keep the chosen order through every partial chat/app refresh. Release only
  // when both query observers carry the exact server ranks returned by the
  // atomic save; useLayoutEffect makes the authority handoff before paint.
  useLayoutEffect(() => {
    if (!pinnedOrderHandoff) return
    const currentKeys = basePinnedItems.map(({ kind, item }) => `${kind}:${item.id}`)
    const status = pinnedOrderHandoffStatus(
      currentKeys,
      pinnedOrderHandoff.visibleKeys,
    )
    if (status === 'superseded') {
      setPinnedOrderHandoff(null)
      return
    }
    if (
      pinnedOrderHandoff.releaseRanks
      && pinnedEntriesMatchRanks(basePinnedItems, pinnedOrderHandoff.releaseRanks)
    ) setPinnedOrderHandoff(null)
  }, [basePinnedItems, pinnedOrderHandoff])
  const [listWindow, setListWindow] = useState(
    () => initialDrawerRowWindow(listItems.length),
  )
  const navigationScrollRef = useRef(null)
  const listSectionRef = useRef(null)
  const listRowsStartRef = useRef(null)
  const listSectionTopRef = useRef(0)
  const listWindowRafRef = useRef(0)
  const revealedActiveChatRef = useRef(null)
  const visibleListItems = useMemo(
    () => listItems.slice(listWindow.start, listWindow.end),
    [listItems, listWindow],
  )
  const listSpacers = drawerRowSpacerHeights(listWindow, listItems.length)
  const listSegment = listTabSegment(listTab)
  const listPaging = listSegment ? chatPaging?.[listSegment] : SHARED_LIST_PAGING
  const listNearsEnd = drawerRowWindowNearsEnd(listWindow, listItems.length)
  // Ask for the shown list's next page as its end comes into view, and again
  // whenever its paging changes, so loading continues while a page adds
  // nothing visible (project and empty chats are not rows here). The loader
  // skips a segment that is loading, exhausted or recently failed; a failure
  // clears after a pause or a list revalidation, and the next ask retries.
  useEffect(() => {
    if (open && listNearsEnd && listSegment) onLoadMoreChats?.(listSegment)
  }, [listNearsEnd, listPaging, listSegment, onLoadMoreChats, open])

  // Keep one viewport-sized DOM window no matter how far the owner scrolls.
  // Top/bottom spacers preserve the exact numeric scroll position, so unlike
  // resetting progressive rows on close this does not reintroduce the phone
  // drawer jump. Clamp only when deletion makes the list shorter.
  useEffect(() => {
    setListWindow(current => {
      const next = clampDrawerRowWindow(current, listItems.length)
      return sameDrawerRowWindow(current, next) ? current : next
    })
  }, [listItems.length])

  const measureListWindow = useCallback(() => {
    const root = navigationScrollRef.current
    const section = listSectionRef.current
    const rowsStart = listRowsStartRef.current
    if (!root || !section || !rowsStart) return
    const rootRect = root.getBoundingClientRect()
    const rowsRect = rowsStart.getBoundingClientRect()
    const rectDelta = clientLengthToLayout(
      rowsRect.top - rootRect.top,
      captureLayoutSpace(root),
    )
    listSectionTopRef.current = rectDelta + root.scrollTop
    const next = drawerRowWindow({
      total: listItems.length,
      scrollTop: root.scrollTop,
      viewportHeight: root.clientHeight,
      sectionTop: listSectionTopRef.current,
    })
    setListWindow(current => (
      sameDrawerRowWindow(current, next) ? current : next
    ))
  }, [listItems.length])

  // A change of pointer type changes the row height: re-measure so the window
  // and spacers follow it at once.
  const [, setRowHeightTick] = useState(0)
  useEffect(() => onDrawerRowHeightChange(() => {
    setRowHeightTick(tick => tick + 1)
    measureListWindow()
  }), [measureListWindow])

  // Measure once before an opened drawer paints, then update the small row
  // window at most once per animation frame while it scrolls. The scroll path
  // reads only scrollTop/clientHeight; section geometry is refreshed on open or
  // when the pinned/Recent boundary changes.
  useLayoutEffect(() => {
    if (!open) return
    measureListWindow()
  }, [measureListWindow, open, pinnedItems.length, listTab])
  const measureListWindowIfOpen = useCallback(() => {
    if (open) measureListWindow()
  }, [measureListWindow, open])
  useEffect(() => {
    if (!open) return undefined
    const root = navigationScrollRef.current
    if (!root) return undefined
    const onScroll = () => {
      if (listWindowRafRef.current) return
      listWindowRafRef.current = requestAnimationFrame(() => {
        listWindowRafRef.current = 0
        const next = drawerRowWindow({
          total: listItems.length,
          scrollTop: root.scrollTop,
          viewportHeight: root.clientHeight,
          sectionTop: listSectionTopRef.current,
        })
        setListWindow(current => (
          sameDrawerRowWindow(current, next) ? current : next
        ))
        // The floor from a tab switch only ever shrinks as content moves below
        // the viewport. Ordinary scrolling has no floor and skips the reads.
        // Measure the section itself: this frame may predate the render that
        // applies the floor.
        const section = listSectionRef.current
        if (section?.style.minHeight) {
          const floor = drawerListMinHeight(
            section.offsetHeight,
            scrollBelowViewport(root),
          )
          setListMinHeight(current => Math.min(current, floor))
        }
      })
    }
    root.addEventListener('scroll', onScroll, { passive: true })
    return () => {
      root.removeEventListener('scroll', onScroll)
      cancelAnimationFrame(listWindowRafRef.current)
      listWindowRafRef.current = 0
    }
  }, [listItems.length, open])
  // A floor left from a tab switch must not outlive the drawer being open.
  useEffect(() => {
    if (!open) setListMinHeight(0)
  }, [open])

  // The always-visible desktop sidebar follows chat selections made elsewhere.
  // The phone drawer instead preserves its last manual scroll position: opening
  // navigation must not double as an automatic list scroll. Older desktop rows
  // may sit outside the mounted window, so first move that bounded window to
  // the target row, then reveal it before paint. Remember the completed
  // reveal so recency refreshes cannot fight a later manual scroll.
  useLayoutEffect(() => {
    if (!shouldAutoRevealActiveChat({ open, persistent, activeView, activeChatId: activeChatRow.id })) {
      revealedActiveChatRef.current = null
      return
    }

    const rowKey = `${activeChatRow.kind}:${activeChatRow.id}`
    if (revealedActiveChatRef.current === rowKey) return
    // A project chat is reached from its project folder, not Recents, so never
    // scroll the drawer down looking for it.
    if (activeProjectChatProjectId) {
      revealedActiveChatRef.current = rowKey
      return
    }

    const isActiveChat = ({ kind, item }) => `${kind}:${item.id}` === rowKey
    const isPinned = pinnedItems.some(isActiveChat)
    const listIndex = listItems.findIndex(isActiveChat)
    if (!isPinned && listIndex < 0) return

    const revealWindow = drawerRowWindowForIndex(
      listWindow,
      listItems.length,
      listIndex,
    )
    if (revealWindow !== listWindow) {
      setListWindow(revealWindow)
      return
    }

    const activeRow = [...(navigationScrollRef.current
      ?.querySelectorAll('[data-drawer-key]') || [])]
      .find(row => row.dataset.drawerKey === rowKey)
    if (!activeRow) return

    activeRow.scrollIntoView({ block: 'nearest', inline: 'nearest' })
    revealedActiveChatRef.current = rowKey
  }, [
    activeChatRow.kind,
    activeChatRow.id,
    activeProjectChatProjectId,
    activeView,
    listItems,
    open,
    persistent,
    pinnedItems,
    listWindow,
  ])

  // The drawer owns one action menu. Rows provide item identity, placement,
  // and a focus-return target without mounting their own controllers.
  const [openMenu, setOpenMenu] = useState(null)
  const menuRestoreFocusRef = useRef(null)
  const activeMenuItem = findDrawerMenuItem(
    openMenu,
    projectedDrawerItems.chats,
    projectedDrawerItems.apps,
    receivedChats,
  )
  const {
    open: openItemMenuHistory,
    close: closeItemMenu,
  } = useHistoryDismiss(() => setOpenMenu(null))

  function showItemMenu({ restoreFocusTarget, ...menu }) {
    openItemMenuHistory()
    menuRestoreFocusRef.current = restoreFocusTarget
    setOpenMenu(menu)
  }
  // A deleted row cannot keep owning the shared menu.
  useEffect(() => {
    if (openMenu && !activeMenuItem) closeItemMenu()
  }, [openMenu, activeMenuItem, closeItemMenu])
  const [renaming, setRenaming] = useState(null) // { kind, id, surface } | null
  // Closing on pointerdown makes the drawer feel immediate, but WebKit may
  // retarget the compatibility click from that same touch to content revealed
  // beneath the scrim. Keep ownership of exactly that click. A new pointer or
  // keyboard activation clears a stale claim first, so a touch sequence that
  // produces no click cannot poison the owner's next action.
  const outsideDismissClickRef = useRef(false)
  // The app whose "Add to home screen" sheet is open,
  // or null. Mirrors openMenu/renaming — one at a time, owned here
  // rather than in Shell so this stays drawer-local.
  const [installingApp, setInstallingApp] = useState(null)
  const [appQuery, setAppQuery] = useState('')
  const appsButtonRef = useRef(null)
  const filteredApps = useMemo(
    () => filterInstalledApps(sortedApps, appQuery),
    [sortedApps, appQuery],
  )

  const resetAppsSurfaceUi = useCallback(({ restoreFocus = true } = {}) => {
    setAppQuery('')
    closeItemMenu()
    setRenaming(null)
    if (restoreFocus) {
      requestAnimationFrame(() => appsButtonRef.current?.focus())
    }
  }, [closeItemMenu, setRenaming])

  function openApps() {
    setAppQuery('')
    closeItemMenu()
    setRenaming(null)
    onAppsOpen?.()
  }
  // Smart Share is also drawer-local. It consumes the same apps snapshot so
  // it can route unpublished apps through Contribute or the App Store.
  const [sharingApp, setSharingApp] = useState(null)
  const [sharingChat, setSharingChat] = useState(null)

  // The install sheet navigates the whole document away to the standalone
  // install surface (/apps/<slug>/?install=1). When the user comes back via the
  // OS back button the browser can restore THIS document from BFCache with the
  // sheet still mounted in its mid-submit ("Saving…") state — effects don't
  // re-run on a BFCache restore, so without this the full-screen modal masks the
  // drawer undismissably and reappears on every back press. Returning means the
  // install interaction is over, so close the sheet on any page re-show.
  useEffect(() => {
    function closeOnReshow() { setInstallingApp(null) }
    window.addEventListener('pageshow', closeOnReshow)
    return () => window.removeEventListener('pageshow', closeOnReshow)
  }, [])

  // Rows receive one stable action surface instead of a new closure for every
  // action on every item. The ref supplies the latest props and local helpers,
  // while memoized rows can bail out when an unrelated row or drawer state changes.
  const rowActionInputsRef = useRef(null)
  const rowActions = useMemo(() => ({
    select(kind, id, { intent } = {}) {
      const current = rowActionInputsRef.current
      current.resetAppsSurfaceUi({ restoreFocus: false })
      if (kind === 'chat') current.onChat(id)
      else if (kind === 'remote-chat') current.onReceivedChat?.(parseRemoteChatTabId(id).inviteId)
      else current.onApp(id, { intent })
    },
    // A project chat's chip, or an app's "Open project" action, opens the
    // owning project.
    openProject(project) {
      const current = rowActionInputsRef.current
      current.resetAppsSurfaceUi({ restoreFocus: false })
      current.onProject?.(project)
    },
    addToProjects(source) {
      const current = rowActionInputsRef.current
      current.resetAppsSurfaceUi({ restoreFocus: false })
      current.onAddSourceToProjects?.(source)
    },
    openMenu(menu) {
      rowActionInputsRef.current.showItemMenu(menu)
    },
    closeMenu({ restoreFocus = true } = {}) {
      if (!restoreFocus) menuRestoreFocusRef.current = null
      rowActionInputsRef.current.closeItemMenu()
    },
    startRename(kind, id, surface = 'drawer') {
      rowActionInputsRef.current.setRenaming({ kind, id, surface })
    },
    cancelRename() {
      rowActionInputsRef.current.setRenaming(null)
    },
    submitRename(kind, id, previous, next) {
      const current = rowActionInputsRef.current
      current.setRenaming(null)
      if (!next || next === previous) return
      if (kind === 'chat') current.onRenameChat(id, next)
      else current.renameApp(id, next)
    },
    copyName(name) {
      const current = rowActionInputsRef.current
      const value = typeof name === 'string' ? name : ''
      void writeClipboardText(value).then(copied => {
        if (!copied) {
          current.onNotice?.("Couldn't copy the name.", { variant: 'error' })
        }
      })
    },
    pin(kind, id, next) {
      rowActionInputsRef.current.pins.pin(kind, id, next)
    },
    reorderPinned(orderedKeys) {
      return rowActionInputsRef.current.reorderPinned(orderedKeys)
    },
    archive(id, archived) {
      rowActionInputsRef.current.onSetChatArchived?.(id, archived)
    },
    remove(kind, id) {
      const current = rowActionInputsRef.current
      if (kind === 'chat') current.onDeleteChat(id)
      else current.onDeleteApp?.(id)
    },
    // Shell closes the chat's tab once its row is gone.
    leave(invite) {
      void rowActionInputsRef.current.leaveReceived(invite)
    },
    removeData(id) {
      rowActionInputsRef.current.onDeleteAppData?.(id)
    },
    install(app) {
      rowActionInputsRef.current.setInstallingApp(app)
    },
    share(app) {
      rowActionInputsRef.current.setSharingApp(app)
    },
    shareChat(chat) {
      rowActionInputsRef.current.setSharingChat(chat)
    },
  }), [])

  const [dismissPointerId, setDismissPointerId] = useState(null)
  function handleOverlayPointerDown(e) {
    // Pointerdown is the canonical dismiss event. Waiting for `click` is
    // unreliable on touchscreens: even a tiny pan can suppress the synthetic
    // click, leaving the drawer visibly open while the gesture scrolls the
    // content underneath. Primary pointerdown both acknowledges the outside
    // tap immediately and pairs with the scrim's touch-action:none contract.
    if (e.button !== 0 || !e.isPrimary) return
    outsideDismissClickRef.current = true
    e.preventDefault()
    e.stopPropagation()
    // The scrim keeps owning this touch until it lifts. Releasing hit testing
    // mid-gesture lets the rest of a dismissing drag fall through and scroll
    // the content beneath, which can cost the next tap its click.
    setDismissPointerId(e.pointerId)
    onClose?.()
  }

  useEffect(() => {
    if (dismissPointerId == null) return undefined
    return watchDismissPointerEnd(dismissPointerId, () => setDismissPointerId(null))
  }, [dismissPointerId])

  useEffect(() => {
    function releaseStaleDismissClaim() {
      outsideDismissClickRef.current = false
    }
    function consumeOutsideDismissClick(e) {
      if (!outsideDismissClickRef.current) return
      outsideDismissClickRef.current = false
      e.preventDefault()
      e.stopPropagation()
    }
    // Capture sees a new activation before the overlay's bubble handler can
    // claim its own pointerdown. The click listener then catches both an
    // ordinary scrim click and WebKit's retargeted compatibility click.
    document.addEventListener('pointerdown', releaseStaleDismissClaim, true)
    document.addEventListener('keydown', releaseStaleDismissClaim, true)
    document.addEventListener('click', consumeOutsideDismissClick, true)
    return () => {
      document.removeEventListener('pointerdown', releaseStaleDismissClaim, true)
      document.removeEventListener('keydown', releaseStaleDismissClaim, true)
      document.removeEventListener('click', consumeOutsideDismissClick, true)
    }
  }, [])

  const queryClient = useQueryClient()

  async function leaveReceived(invite) {
    try {
      await leaveReceivedChat(queryClient, invite)
    } catch {
      onNotice?.('Couldn’t leave that chat. Try again.', { variant: 'error' })
    }
  }

  // The Shared tab's received part, fetched once the sidebar has been open a
  // moment (or at once when Shared is the tab shown). Pressing the
  // tab then draws everything in one frame; a lazy component would arrive a
  // frame later and push the rows down.
  const [ReceivedChats, setReceivedChats] = useState(null)
  const sharedShown = listTab === 'shared'
  useEffect(() => {
    if (!open || ReceivedChats) return undefined
    let gone = false
    const timer = setTimeout(async () => {
      try {
        const part = await import('../ChatShare/ReceivedChats.jsx')
        if (!gone) setReceivedChats(() => part.default)
      } catch { /* a failed download is tried again when the sidebar next opens */ }
    }, sharedShown ? 0 : 400)
    return () => {
      gone = true
      clearTimeout(timer)
    }
  }, [open, sharedShown, ReceivedChats])

  function refreshChats() {
    return chatQueries.list.invalidate(queryClient)
  }
  function refreshApps() {
    return appQueries.list.invalidate(queryClient)
  }

  async function renameApp(id, name) {
    if (await saveDrawerRename(() => api.apps.update(id, { name }), onNotice)) refreshApps()
  }

  async function publishHostedApp(id) {
    const res = await api.apps.publishHosted(id)
    if (!res.ok) {
      let message = 'Could not update public access.'
      try {
        const payload = await res.json()
        if (typeof payload?.detail === 'string') message = payload.detail
      } catch {}
      throw new Error(message)
    }
    const updated = await res.json()
    setSharingApp(updated)
    refreshApps()
    return updated
  }

  async function stopHostedApp(id) {
    const res = await api.apps.stopHosted(id)
    if (!res.ok) {
      let message = 'Could not stop public access.'
      try {
        const payload = await res.json()
        if (typeof payload?.detail === 'string') message = payload.detail
      } catch {}
      throw new Error(message)
    }
    const updated = await res.json()
    setSharingApp(updated)
    refreshApps()
    return updated
  }

  // Persist a new order for the one combined pinned list (chats, apps, and
  // projects share it). The visible handoff remains authoritative until the
  // ONE atomic server transaction returns exact ranks for all three query
  // caches. This prevents an unrelated refresh from exposing a mixed snapshot.
  function reorderPinned(orderedKeys) {
    if (!Array.isArray(orderedKeys) || orderedKeys.length === 0) return
    const generation = ++pinnedReorderGenerationRef.current
    const intentWitness = reservePinnedIntent()
    return pins.enqueue(async () => {
      if (generation !== pinnedReorderGenerationRef.current) return false
      const currentPinned = buildDrawerSections(
        queryClient.getQueryData(chatQueries.keys.all) || chats,
        queryClient.getQueryData(appQueries.keys.all) || apps,
      ).pinned
      const currentKeys = currentPinned.map(({ kind, item }) => `${kind}:${item.id}`)
      const visibleKeys = reconcilePinnedOrder(orderedKeys, currentKeys)
      if (
        visibleKeys.length < 2
        || visibleKeys.every((key, index) => key === currentKeys[index])
      ) return false
      // Pinned projects live only on the Projects screen, but the server's
      // atomic reorder covers every pin, so carry them after the drawer rows.
      const hiddenProjectKeys = (queryClient.getQueryData(projectQueries.keys.all) || projects)
        .filter(project => project.pinned_at)
        .map(project => `project:${project.id}`)
      const sentKeys = [...visibleKeys, ...hiddenProjectKeys]
      const items = sentKeys.map(key => {
        const sep = key.indexOf(':')
        return { kind: key.slice(0, sep), id: key.slice(sep + 1) }
      })
      if (items.some(item => !['chat', 'app', 'project'].includes(item.kind) || !item.id)) return false

      setPinnedOrderHandoff({ generation, visibleKeys, releaseRanks: null })
      const chatKey = chatQueries.keys.all
      const appKey = appQueries.keys.all
      const projectKey = projectQueries.keys.all
      try {
        const payload = await api.chats.reorderPinned(items, {
          intentWitness: await intentWitness,
        })
        const persisted = Array.isArray(payload?.items) ? payload.items : []
        const rank = new Map(persisted.map(item => [
          `${item.kind}:${item.id}`,
          item.pinned_at,
        ]))
        if (rank.size !== sentKeys.length || sentKeys.some(key => !rank.has(key))) {
          throw new Error('Pinned reorder returned an incomplete order')
        }
        if (generation !== pinnedReorderGenerationRef.current) return false
        // Cancel reads started before the transaction committed; a stale response
        // must not overwrite the coherent ranks below.
        const restartListReads = await pins.stopListReads(['chat', 'app', 'project'])
        if (generation !== pinnedReorderGenerationRef.current) {
          restartListReads()
          return false
        }
        const applyRank = kind => list => (list || []).map(item => {
          const pinnedAt = rank.get(`${kind}:${item.id}`)
          return pinnedAt ? { ...item, pinned_at: pinnedAt } : item
        })
        queryClient.setQueryData(chatKey, applyRank('chat'))
        queryClient.setQueryData(appKey, applyRank('app'))
        queryClient.setQueryData(projectKey, applyRank('project'))
        restartListReads()
        setPinnedOrderHandoff(current => (
          current?.generation === generation
            ? {
              ...current,
              releaseRanks: visibleKeys.map(key => ({ key, pinnedAt: rank.get(key) })),
            }
            : current
        ))
        return true
      } catch {
        if (generation === pinnedReorderGenerationRef.current) {
          setPinnedOrderHandoff(null)
          onNotice?.('Couldn’t reorder pinned items.', { variant: 'error' })
          void Promise.all([
            refreshChats(),
            refreshApps(),
            projectQueries.list.invalidate(queryClient),
          ]).catch(() => {})
        }
        return false
      }
    })
  }

  // Focus management: move focus into the drawer on open; restore to
  // the toggle on close. The drawer panel gets tabIndex=-1 so it can
  // receive programmatic focus without appearing in the tab order.
  // previousFocusRef records the element that was focused when the
  // drawer opened so we can restore it on close regardless of how the
  // drawer was dismissed (Escape, overlay tap, swipe).
  const previousFocusRef = useRef(null)
  const drawerRef = useRef(null)
  const closeShieldRef = useRef(null)
  useEffect(() => {
    if (persistent) {
      previousFocusRef.current = null
      return
    }
    if (open) {
      previousFocusRef.current = document.activeElement
      // Defer to next frame so the drawer's CSS transition has begun
      // and the panel is in the rendered DOM before we focus it.
      const focusFrame = requestAnimationFrame(() => {
        // Focus the panel itself (tabIndex=-1): the drawer keeps no dedicated
        // close control by owner decision — the scrim tap, the brand toggle,
        // and Back all close it, and focus restore on close (below) returns
        // keyboard users to wherever they came from.
        drawerRef.current?.focus()
      })
      return () => cancelAnimationFrame(focusFrame)
    } else {
      // Restore focus when the drawer closes so keyboard users land
      // back on the toggle that opened it (or whatever was focused). Do not
      // steal focus back from a destination that already accepted the handoff.
      restoreDrawerFocus({
        target: previousFocusRef.current,
        drawer: drawerRef.current,
        activeElement: document.activeElement,
        body: document.body,
      })
      // Nothing to return to: a key must not press a row that slid away.
      const left = document.activeElement
      if (drawerRef.current?.contains(left)) left.blur()
      previousFocusRef.current = null
    }
  }, [open, persistent])

  // While the modal drawer is open the keyboard stays out of the page behind
  // it; while it is closed, out of the drawer.
  const behindDrawer = useCallback(() => (open
    ? persistent ? [] : [...document.querySelectorAll('[data-behind-drawer]')]
    : [drawerRef.current]), [open, persistent])
  const focusDrawer = useCallback(() => drawerRef.current?.focus({ preventScroll: true }), [])
  useKeyboardBarrier(behindDrawer, open ? focusDrawer : undefined)

  // Escape key closes the drawer while it is open. Apps is ordinary workspace
  // content, so it never takes ownership away from navigation layered above it.
  useEffect(() => {
    if (!open || persistent || interactionLocked) return
    function onKeyDown(e) {
      if (e.key === 'Escape') {
        // A row-owned menu is the topmost surface. Its own Escape handler
        // closes it and restores focus to the row; only a second Escape should
        // dismiss the mobile drawer underneath.
        if (openMenu) return
        e.stopPropagation()
        onClose?.()
      }
    }
    document.addEventListener('keydown', onKeyDown, { capture: true })
    return () => document.removeEventListener('keydown', onKeyDown, { capture: true })
  }, [open, persistent, interactionLocked, onClose, openMenu])

  // Swipe-left-to-close. Pointer Events and the panel's
  // `touch-action: pan-y pinch-zoom` divide ownership up front: the browser
  // keeps vertical drawer scrolling on its native path, while this component
  // receives the horizontal pointer stream. pointerdown captures origin,
  // pointermove drags the panel 1:1 with the finger, and pointerup either
  // closes (≥70px past origin AND horizontal-
  // dominant) or snaps back. The CSS transition is disabled mid-
  // drag via `drawer--dragging` so the panel tracks the finger
  // without easing.
  // `touch-action` is the standards-level scroll arbitration primitive. Keeping
  // gesture ownership declarative means the browser never has to wait for a
  // cancelable JavaScript touchmove before beginning an ordinary drawer scroll.
  // The gesture record keeps its sticky horizontal/panning classifications
  // together across renders. Horizontal movement may need to suppress one
  // compatibility click; native vertical scrolling never does.
  const drawerGestureRef = useRef(null)
  const suppressGeneratedClickRef = useRef(null)

  function clearClickSuppression() {
    suppressGeneratedClickRef.current = null
  }
  // The Apps row shares this one-shot guard for both mouse and touch pans.
  const suppressReleaseClick = useCallback((pointerType = 'touch') => {
    suppressGeneratedClickRef.current = pointerType === 'mouse' ? 'mouse' : 'touch'
  }, [])

  function onDrawerClickCapture(e) {
    if (interactionLocked) {
      e.stopPropagation()
      e.preventDefault()
      return
    }
    if (!suppressGeneratedClickRef.current) return
    const shouldSuppress = shouldSuppressReleaseClick(suppressGeneratedClickRef.current, e)
    clearClickSuppression()
    if (!shouldSuppress) return
    e.stopPropagation()
    e.preventDefault()
  }

  // The panel's swipe position is an imperative, frame-by-frame DOM write.
  // React's `open` prop remains authoritative: if navigation closes the drawer
  // before the browser delivers touchend/touchcancel, clear that stale write in
  // a layout effect (before paint). Otherwise the inline translateX can keep a
  // now-inert drawer visibly stranded over the live app forever.
  useLayoutEffect(() => {
    if (open && !persistent) return
    clearClickSuppression()
    clearDrawerGestureStyles(drawerRef.current)
    drawerGestureRef.current = null
  }, [open, persistent])

  // Keep only the panel's still-visible footprint hit-testable while it slides
  // away. The full-screen visual scrim stops owning new input as soon as close
  // is acknowledged (only the touch that dismissed it stays owned until it
  // lifts; see handleOverlayPointerDown); a geometry-matched shield follows
  // the panel until its transition ends. This keeps uncovered controls live
  // without allowing taps through visible drawer pixels. transitionend and
  // animationend release on the real end of the slide; the watchdog bounds a
  // dropped end event.
  const [scrimBlocking, setScrimBlocking] = useState(open && !persistent)
  useLayoutEffect(() => {
    if (open && !persistent) {
      closeShieldRef.current?.style.setProperty('--drawer-close-start-x', '0px')
      setScrimBlocking(true)
    }
    if (persistent) setScrimBlocking(false)
  }, [open, persistent])
  useLayoutEffect(() => {
    if (open || !scrimBlocking) return undefined
    const panel = drawerRef.current
    const watchdogMs = panel
      ? drawerCloseWatchdogMs(getComputedStyle(panel))
      : 0
    if (watchdogMs === 0) {
      setScrimBlocking(false)
      return undefined
    }
    const timer = setTimeout(() => setScrimBlocking(false), watchdogMs)
    return () => clearTimeout(timer)
  }, [open, scrimBlocking])

  function handleDrawerTransitionEnd(e) {
    if (open || e.target !== e.currentTarget || e.propertyName !== 'transform') return
    const width = e.currentTarget.offsetWidth
    const x = new DOMMatrixReadOnly(getComputedStyle(e.currentTarget).transform).m41
    if (x > -width + 1) return
    setScrimBlocking(false)
  }

  function handleCloseShieldAnimationEnd(e) {
    if (open || e.target !== e.currentTarget || e.animationName !== 'drawer-close-shield') return
    setScrimBlocking(false)
  }

  function onDrawerPointerDown(e) {
    if (e.pointerType !== 'touch' || !e.isPrimary) return
    if (!open || persistent || interactionLocked) return
    // A row is being lifted out of the drawer — the drag controller owns this
    // gesture; swipe-to-close stands down (design §3.1).
    if (dragActiveRef?.current) { drawerGestureRef.current = null; return }
    // A sideways-scrolling strip (the Apps row) owns horizontal swipes that
    // start on it; swipe-to-close would otherwise steal them.
    if (e.target?.closest?.('[data-drawer-hscroll]')) { drawerGestureRef.current = null; return }
    drawerGestureRef.current = {
      x: e.clientX,
      y: e.clientY,
      pointerId: e.pointerId,
      horizontal: false,
      panning: false,
      layoutSpace: captureLayoutSpace(drawerRef.current),
      width: drawerRef.current.offsetWidth,
    }
  }
  function onDrawerPointerMove(e) {
    // Stand down mid-gesture too: a hold that armed the controller after
    // touchstart must not also pan the panel. The controller owns its own
    // pointer stream; releasing here without cancelling leaves the gesture to it.
    const gesture = drawerGestureRef.current
    if (dragActiveRef?.current) {
      if (gesture) gesture.panning = false
      return
    }
    if (!gesture || e.pointerId !== gesture.pointerId) return
    const dx = e.clientX - gesture.x
    const dy = e.clientY - gesture.y
    const isHorizontalSwipe = isHorizontalDrawerSwipe(dx, dy)
    // Only custom horizontal gestures need the one-shot click suppressor.
    // Native vertical scrolling already owns its tap/click cancellation; arming
    // our suppressor for it made a quick post-scroll destination tap look dead.
    if (isHorizontalSwipe) {
      gesture.horizontal = true
    }
    if (dx < 0 && isHorizontalSwipe) gesture.panning = true
    if (!gesture.panning) return
    const el = drawerRef.current
    if (!el) return
    try {
      if (!el.hasPointerCapture?.(e.pointerId)) el.setPointerCapture?.(e.pointerId)
    } catch { /* capture is optional; touch-action still owns arbitration */ }
    el.classList.add('drawer--dragging')
    // Keep the panel between fully closed and fully open. The close threshold
    // below intentionally remains a physical finger-travel distance.
    const layoutX = Math.min(0, Math.max(
      clientLengthToLayout(dx, gesture.layoutSpace),
      -gesture.width,
    ))
    el.style.transform = `translateX(${layoutX}px)`
    closeShieldRef.current?.style.setProperty('--drawer-close-start-x', `${layoutX}px`)
  }
  function onDrawerPointerUp(e) {
    // If the controller took over, it owns pointerup too — do nothing here.
    if (dragActiveRef?.current) { drawerGestureRef.current = null; return }
    const gesture = drawerGestureRef.current
    if (!gesture || e.pointerId !== gesture.pointerId) return
    const dx = e.clientX - gesture.x
    const dy = e.clientY - gesture.y
    const shouldClose = dx < -70 && Math.abs(dx) > Math.abs(dy) * 1.35
    const suppressGeneratedClick = shouldSuppressDrawerSwipeClick({
      sawHorizontalMove: gesture.horizontal,
      dx,
      dy,
    })
    drawerGestureRef.current = null
    // A real swipe (drag past the threshold) still emits a synthetic
    // click on the row the finger lifted over. Eat it so the swipe
    // doesn't double as a row selection. A genuine tap never set
    // wasSwiping, so its click passes through untouched.
    if (suppressGeneratedClick) suppressGeneratedClickRef.current = 'touch'
    const closeAccepted = shouldClose && onClose?.() === true
    settleDrawerSwipe(drawerRef.current, { closeAccepted })
    if (!closeAccepted) {
      closeShieldRef.current?.style.setProperty('--drawer-close-start-x', '0px')
    }
  }
  // pointercancel positions are unreliable across browsers (clientX
  // can be 0 or stale). Treat cancel as "snap back, don't close" —
  // never evaluate the close threshold on a cancel.
  function onDrawerPointerCancel(e) {
    const gesture = drawerGestureRef.current
    if (gesture && e.pointerId !== gesture.pointerId) return
    clearDrawerGestureStyles(drawerRef.current)
    closeShieldRef.current?.style.setProperty('--drawer-close-start-x', '0px')
    drawerGestureRef.current = null
    // pointercancel means the browser owns the gesture (normally native pan-y).
    // It must never leave a click guard behind for a later destination tap.
  }

  rowActionInputsRef.current = {
    onChat,
    onReceivedChat,
    leaveReceived,
    onAppsOpen,
    onApp,
    onAddSourceToProjects,
    onProject,
    onDeleteChat,
    onSetChatArchived,
    onRenameChat,
    onDeleteApp,
    onDeleteAppData,
    onNotice,
    showItemMenu,
    closeItemMenu,
    menuRestoreFocusRef,
    setRenaming,
    setInstallingApp,
    resetAppsSurfaceUi,
    setSharingApp,
    setSharingChat,
    renameApp,
    pins,
    reorderPinned,
  }

  return (
    <>
      {!persistent && (
        <>
          <div
            className={`drawer-overlay${open ? ' drawer-overlay--visible' : ''}${scrimBlocking ? ' drawer-overlay--blocking' : ''}${!open && dismissPointerId != null ? ' drawer-overlay--dismissing' : ''}`}
            onPointerDown={handleOverlayPointerDown}
          />
          <div
            ref={closeShieldRef}
            className={`drawer-close-shield${!open && scrimBlocking ? ' drawer-close-shield--active' : ''}`}
            aria-hidden="true"
            onAnimationEnd={handleCloseShieldAnimationEnd}
          />
        </>
      )}
      {/* A closed drawer is off screen, hidden from screen readers, kept out of
          the Tab order by useKeyboardBarrier, and out of the browser's find by
          Drawer.css. The desktop sidebar does not slide, so it can afford
          `inert`, which does all of that. */}
      <nav
        ref={drawerRef}
        id="navigation-drawer"
        className={`drawer${persistent ? ' drawer--persistent' : ''}${interactionLocked ? ' drawer--locked' : ''}${open ? ' drawer--open' : ''}`}
        aria-label="Primary navigation"
        aria-hidden={!open}
        inert={(persistent && !open) || undefined}
        tabIndex={-1}
        onPointerDownCapture={clearClickSuppression}
        onPointerDown={onDrawerPointerDown}
        onPointerMove={onDrawerPointerMove}
        onPointerUp={onDrawerPointerUp}
        onPointerCancel={onDrawerPointerCancel}
        onKeyDownCapture={clearClickSuppression}
        onClickCapture={onDrawerClickCapture}
        onTransitionEnd={handleDrawerTransitionEnd}
      >
        {persistent && open && (
          <SidebarResizeHandle width={width} onWidthChange={onWidthChange} panelRef={drawerRef} resizingClass="drawer--resizing" />
        )}
        <div className="drawer__body">
          <div className="drawer__scroll-wrap">
            <button
              className="drawer__item drawer__item--new"
              onClick={() => {
                resetAppsSurfaceUi({ restoreFocus: false })
                onNewChat()
              }}
            >
              <span className="drawer__item-icon" aria-hidden="true">
                <NewChatNavIcon />
              </span>
              <span className="drawer__item-text">New chat</span>
            </button>

            <div className="drawer__scroll drawer__scroll--navigation" ref={navigationScrollRef}>
              <button
                type="button"
                className={`drawer__item drawer__item--projects${projectsActive ? ' drawer__item--active' : ''}`}
                aria-current={activeView === 'projects' ? 'page' : undefined}
                onClick={() => {
                  resetAppsSurfaceUi({ restoreFocus: false })
                  onProjectsOpen?.()
                }}
              >
                <span className="drawer__item-icon" aria-hidden="true">
                  <ProjectsNavIcon />
                </span>
                <span className="drawer__item-text">Projects</span>
              </button>

              {nowPlaying && (
                <NowPlaying
                  session={nowPlaying}
                  app={apps.find(app => String(app.id) === String(nowPlaying.appId))}
                  onOpen={onNowPlayingOpen}
                  onControl={onNowPlayingControl}
                />
              )}

              {pinnedItems.length > 0 && (
                <section className="drawer__section" aria-labelledby="drawer-pinned-label">
                  <h2 id="drawer-pinned-label" className="drawer__label drawer__label--section">
                    <Pin className="drawer__section-icon" width={16} height={16} aria-hidden="true" />
                    <span>Pinned</span>
                    <span className="drawer__section-count">{pinnedItems.length}</span>
                  </h2>
                  {pinnedItems.map(({ kind, item }) => (
                    <DrawerRow
                      key={`${kind}:${item.id}`}
                      kind={kind}
                      item={item}
                      project={item.project && projectsById.get(String(item.project.id))}
                      surface="drawer"
                      needsOwnerInput={kind === 'chat'
                        ? ownerInputSet.has(item.id)
                        : kind === 'app'
                          ? !!(item.chat_id && ownerInputSet.has(item.chat_id)) || keyWaitingSet.has(String(item.id))
                          : false}
                      streaming={kind === 'chat' && streamingSet.has(item.id)}
                      failed={kind === 'chat' && failedSet.has(item.id)}
                      building={kind === 'app' && !!(item.chat_id && streamingSet.has(item.chat_id))}
                      attention={kind === 'chat'
                        ? attentionSet.has(item.id)
                        : kind === 'app' && newAppSet.has(Number(item.id))}
                      active={isRowActive({ kind, item })}
                      renaming={!!(renaming
                        && renaming.surface === 'drawer'
                        && renaming.kind === kind
                        && renaming.id === item.id)}
                      actions={rowActions}
                      dragActiveRef={dragActiveRef}
                      drawerRowGesturesRef={drawerRowGesturesRef}
                    />
                  ))}
                </section>
              )}

              <DrawerAppsStrip
                apps={recentApps}
                activeAppId={activeView === 'canvas' ? activeAppId : null}
                ownerInputSet={ownerInputSet}
                keyWaitingSet={keyWaitingSet}
                streamingSet={streamingSet}
                newAppSet={newAppSet}
                actions={rowActions}
                drawerRowGesturesRef={drawerRowGesturesRef}
                suppressReleaseClick={suppressReleaseClick}
                titleRef={appsButtonRef}
                appsViewActive={activeView === 'apps'}
                onOpenAll={openApps}
                renamingId={renaming?.surface === 'strip' && renaming.kind === 'app' ? renaming.id : null}
                onApp={(id) => {
                  resetAppsSurfaceUi({ restoreFocus: false })
                  onApp?.(id)
                }}
                onLayoutChange={measureListWindowIfOpen}
              />

              <section
                ref={listSectionRef}
                className="drawer__section drawer__section--lists"
                style={listMinHeight ? { minHeight: listMinHeight } : undefined}
                aria-label="Chats"
              >
                <div
                  className="drawer__label drawer__tabs"
                  role="tablist"
                  aria-label="Chat lists"
                  onKeyDown={(event) => {
                    if (event.key !== 'ArrowLeft' && event.key !== 'ArrowRight') return
                    event.preventDefault()
                    const next = neighbourListTab(listTab, event.key === 'ArrowRight' ? 1 : -1)
                    selectListTab(next)
                    event.currentTarget
                      .querySelector(`[data-list-tab="${next}"]`)
                      ?.focus()
                  }}
                >
                  {LIST_TABS.map((tab, index) => {
                    const TabIcon = LIST_TAB_ICONS[tab]
                    return (
                    <Fragment key={tab}>
                      {index > 0 && (
                        <span className="drawer__tab-separator" aria-hidden="true">/</span>
                      )}
                      <button
                        type="button"
                        role="tab"
                        id={`drawer-tab-${tab}`}
                        data-list-tab={tab}
                        className="drawer__tab"
                        aria-selected={listTab === tab}
                        aria-controls="drawer-list-panel"
                        tabIndex={listTab === tab ? 0 : -1}
                        // A pointer press switches lists without taking focus:
                        // a mouse-focused tab would show the keyboard ring after
                        // any later key press, even Shift or Alt-Tab.
                        onMouseDown={event => event.preventDefault()}
                        onClick={() => selectListTab(tab)}
                      >
                        <TabIcon className="drawer__section-icon" width={16} height={16} aria-hidden="true" />
                        <span className="drawer__tab-name">{LIST_TAB_LABELS[tab]}</span>
                        {tab === 'archived' && archivedItems.some(({ item }) => (
                          ownerInputSet.has(item.id) || failedSet.has(item.id)
                        )) && (
                          <span
                            className="drawer__attention-diamond drawer__owner-input-dot"
                            role="img"
                            aria-label="An archived chat needs you"
                            title="An archived chat needs you"
                          />
                        )}
                      </button>
                    </Fragment>
                    )
                  })}
                </div>
                <div
                  id="drawer-list-panel"
                  role="tabpanel"
                  aria-labelledby={`drawer-tab-${listTab}`}
                >
                  {sharedShown && ReceivedChats && (
                    <ReceivedChats
                      ownBelow={sharedItems.length > 0}
                      onJoined={invite => rowActions.select('remote-chat', receivedChatTabId(invite.id))}
                      rows={receivedItems.map(({ kind, item }) => (
                        <DrawerRow
                          key={item.id}
                          kind={kind}
                          item={item}
                          active={isRowActive({ kind, item })}
                          actions={rowActions}
                          dragActiveRef={dragActiveRef}
                          drawerRowGesturesRef={drawerRowGesturesRef}
                        />
                      ))}
                    />
                  )}
                  <div ref={listRowsStartRef} aria-hidden="true" />
                  {listSpacers.before > 0 && (
                    <div
                      className="drawer__virtual-spacer"
                      style={{ height: listSpacers.before }}
                      aria-hidden="true"
                    />
                  )}
                  {listItems.length > 0 ? visibleListItems.map(({ kind, item }) => kind === 'heading' ? (
                    <RecentsDateHeading
                      key={`heading:${item.id}`}
                      label={item.label}
                      collapsed={item.collapsed}
                      onToggle={() => toggleRecentsGroup(item)}
                    />
                  ) : (
                    <DrawerRow
                      key={`${kind}:${item.id}`}
                      kind={kind}
                      item={item}
                      project={item.project && projectsById.get(String(item.project.id))}
                      surface="drawer"
                      needsOwnerInput={kind === 'chat'
                        ? ownerInputSet.has(item.id)
                        : kind === 'app'
                          ? !!(item.chat_id && ownerInputSet.has(item.chat_id)) || keyWaitingSet.has(String(item.id))
                          : false}
                      streaming={kind === 'chat' && streamingSet.has(item.id)}
                      failed={kind === 'chat' && failedSet.has(item.id)}
                      building={kind === 'app' && !!(item.chat_id && streamingSet.has(item.chat_id))}
                      attention={kind === 'chat'
                        ? attentionSet.has(item.id)
                        : kind === 'app' && newAppSet.has(Number(item.id))}
                      active={isRowActive({ kind, item })}
                      renaming={!!(renaming
                        && renaming.surface === 'drawer'
                        && renaming.kind === kind
                        && renaming.id === item.id)}
                      actions={rowActions}
                      dragActiveRef={dragActiveRef}
                      drawerRowGesturesRef={drawerRowGesturesRef}
                    />
                  )) : chatsStatus === 'error' || appsStatus === 'error' ? (
                    // A failed read wins over paging: a cold start that never
                    // loads page one offers Retry, not "Loading…" forever.
                    <div className="drawer__list-status" role="alert">
                      <span>{listWords.unavailable} unavailable.</span>
                      <button
                        type="button"
                        onClick={() => {
                          onRetryChats?.()
                          onRetryApps?.()
                        }}
                      >
                        Retry
                      </button>
                    </div>
                  ) : chatsStatus === 'loading' || appsStatus === 'loading' || listPaging?.exhausted !== true ? (
                    <p className="drawer__list-status" role="status">Loading {listWords.loading}…</p>
                  ) : (
                    <p className="drawer__empty">{listWords.empty}</p>
                  )}
                  {listSpacers.after > 0 && (
                    <div
                      className="drawer__virtual-spacer"
                      style={{ height: listSpacers.after }}
                      aria-hidden="true"
                    />
                  )}
                </div>
              </section>
            </div>
          </div>{/* /.drawer__scroll-wrap */}

          <div className="drawer__group drawer__group--bottom">
            <button
              className={`drawer__item drawer__item--settings${activeView === 'settings' ? ' drawer__item--active' : ''}`}
              aria-label="Settings"
              aria-describedby={updateNeedsOwner ? 'drawer-update-waiting' : undefined}
              aria-current={activeView === 'settings' ? 'page' : undefined}
              onClick={() => {
                resetAppsSurfaceUi({ restoreFocus: false })
                onSettings()
              }}
            >
              <span className="drawer__item-icon" aria-hidden="true">
                <SettingsNavIcon />
              </span>
              <span className="drawer__item-text">Settings</span>
              {/* Passive nudge — any provider's refresh token is no
                  longer valid. No banner, no modal: just a quiet dot
                  that says "look here." Settings already owns the
                  reconnect UI. */}
              {settingsWarning && !updateNeedsOwner && (
                <span
                  className="drawer__settings-warning-dot"
                  aria-label="A provider needs attention"
                  title="A provider needs attention"
                />
              )}
              {updateNeedsOwner && (
                <span className="drawer__status-slot">
                  <UpdateWaitingDot id="drawer-update-waiting" />
                </span>
              )}
            </button>
          </div>

        </div>
      </nav>
      {appsActive && appsHost && createPortal((
        // Portaled from the drawer, so the Apps pane's own host is provided
        // here rather than inherited from the workspace tree.
        <PaneHostProvider hostRef={appsHostRef}>
        <LazySurface label="apps-directory">
        <AppsDirectory
          empty={sortedApps.length === 0}
          status={appsStatus}
          onRetry={onRetryApps}
          resultCount={filteredApps.length}
          query={appQuery}
          onQueryChange={setAppQuery}
        >
          {filteredApps.map(app => (
            <DrawerRow
              key={app.id}
              kind="app"
              item={app}
              variant="card"
              surface="directory"
              needsOwnerInput={!!(app.chat_id && ownerInputSet.has(app.chat_id)) || keyWaitingSet.has(String(app.id))}
              building={!!(app.chat_id && streamingSet.has(app.chat_id))}
              attention={newAppSet.has(Number(app.id))}
              active={activeView === 'canvas' && Number(activeAppId) === Number(app.id)}
              renaming={!!(renaming
                && renaming.surface === 'directory'
                && renaming.kind === 'app'
                && renaming.id === app.id)}
              actions={rowActions}
            />
          ))}
        </AppsDirectory>
        </LazySurface>
        </PaneHostProvider>
      ), appsHost)}
      <DrawerItemMenu
        menu={openMenu}
        item={activeMenuItem}
        projects={projects}
        actions={rowActions}
        restoreFocusRef={menuRestoreFocusRef}
        onInternalNav={onInternalNav}
      />
      {installingApp && (
        <LazySurface label="install-sheet" onDismiss={() => setInstallingApp(null)}>
          <InstallSheet
            app={installingApp}
            onClose={() => setInstallingApp(null)}
          />
        </LazySurface>
      )}
      {sharingChat && (
        <LazySurface label="chat-share-sheet" onDismiss={() => setSharingChat(null)}>
          {/* Opened from the sidebar, so it covers the window (PaneHost.jsx). */}
          <ChatShareSheet
            chatId={sharingChat.id}
            chatTitle={sharingChat.title || ''}
            scope="window"
            onClose={() => setSharingChat(null)}
          />
        </LazySurface>
      )}
      {sharingApp && (
        <LazySurface label="share-app-sheet" onDismiss={() => setSharingApp(null)}>
          <ShareAppSheet
            app={sharingApp}
            apps={apps}
            onOpenApp={onApp}
            onPublish={publishHostedApp}
            onStop={stopHostedApp}
            onClose={() => setSharingApp(null)}
          />
        </LazySurface>
      )}
    </>
  )
}

export default part('drawer', Drawer)

function NowPlaying({ session, app, onOpen, onControl }) {
  const appName = app?.name || 'App'
  const paused = session.playbackState === 'paused'
  const loading = session.playbackState === 'loading'
  const stateLabel = loading ? 'Preparing' : paused ? 'Paused' : 'Playing'
  return (
    <section className="drawer__now-playing" aria-label={`Now playing from ${appName}`}>
      <button
        type="button"
        className="drawer__now-playing-main"
        onClick={() => onOpen?.(session.appId)}
        aria-label={`Open ${appName}`}
      >
        <AppIcon item={app} label={appName} className="drawer__now-playing-icon" />
        <span className="drawer__now-playing-copy">
          <strong>{session.title}</strong>
          <small>{appName} · {stateLabel}</small>
        </span>
      </button>
      {Number.isFinite(session.playbackRate) && (
        <button
          type="button"
          className="drawer__now-playing-control drawer__now-playing-speed"
          aria-label={`Playback speed ${session.playbackRate} times. Tap for next speed`}
          title={`${session.playbackRate}× · next speed`}
          onClick={() => onControl?.('cycle-speed')}
        >
          {session.playbackRate}×
        </button>
      )}
      <button
        type="button"
        className="drawer__now-playing-control"
        aria-label={paused ? 'Resume playback' : 'Pause playback'}
        title={paused ? 'Resume' : 'Pause'}
        disabled={loading}
        onClick={() => onControl?.(paused ? 'play' : 'pause')}
      >
        {paused ? <Play aria-hidden="true" /> : <Pause aria-hidden="true" />}
      </button>
      <button
        type="button"
        className="drawer__now-playing-control"
        aria-label="Stop playback"
        title="Stop"
        onClick={() => onControl?.('stop')}
      >
        <Stop aria-hidden="true" />
      </button>
    </section>
  )
}


/** Who a shared chat is with, at the end of its row: the people's pictures, or
 * the shared symbol when a public link names nobody. */
function SharedMark({ people }) {
  if (!people?.length) {
    // No list at all: this viewer isn't told who is in it.
    return <span className="drawer__item-shared" role="img" aria-label={people ? 'Shared by public link' : 'Shared'}><Members aria-hidden="true" /></span>
  }
  return <PeoplePictures people={people} />
}

/** One row in the chat or app list — handles select, inline rename,
 * contextual actions, and confirm-delete in a single self-contained unit
 * so the parent only orchestrates which row is currently expanded. */
const DrawerRow = memo(function DrawerRow({
  kind,
  item,
  // Chat rows only: the full record of the chat's project, for its icon.
  project,
  variant = 'row',
  surface = 'drawer',
  active,
  needsOwnerInput,
  streaming,
  failed,
  // App rows only: the app's owning chat is streaming, i.e. the agent is
  // actively building/editing this app right now. Reuses the streaming
  // dot's animation with a "Building" label so an app under construction
  // pulses the same way an active chat does.
  building,
  attention,
  renaming,
  actions,
  dragActiveRef,
  drawerRowGesturesRef,
}) {
  const id = item.id
  const name = kind === 'chat' ? item.title : item.name
  const label = itemDisplayName(kind, name)
  const projectChip = recentsProjectChip(kind, item)
  const pinned = !!item.pinned_at
  const { badgeLabel, badgeAnnouncement, attentionDot } = drawerRowUnread(kind, item, attention)
  const received = kind === 'remote-chat'
  const isShared = received || (kind === 'chat' && item.shared)
  const waiting = kind === 'chat' && item.handoff?.kind === 'automatic'
  const recovery = kind === 'chat' && item.handoff?.kind === 'recovery'
  const onHold = kind === 'chat' && item.handoff?.kind === 'on_hold'
  const ownerRequired = needsOwnerInput || (kind === 'chat' && item.handoff?.kind === 'owner_input')
  const recoveryLabel = item.handoff?.reason === 'restart_manual'
    ? 'Restart recovery needs Resume'
    : item.handoff?.reason === 'model_retry_exhausted'
      ? 'Model retries exhausted; choose another model and Resume'
      : item.handoff?.reason === 'resume_failed'
        ? 'Automatic follow-up failed; Resume to inspect saved work'
        : item.handoff?.reason === 'app_attributed_work'
          ? 'App-attributed work blocks automatic continuation'
          : item.handoff?.reason === 'delegation_barrier'
            ? 'Delegation no longer owns automatic recovery'
            : 'Manual recovery needed'
  const wrapRef = useRef(null)
  const itemButtonRef = useRef(null)
  const suppressRowClickRef = useRef(false)
  const reorderCleanupRef = useRef(null)
  const drawerGestureHandlerRef = useRef(null)
  // Renaming swaps the button for a field, so the claim follows it back.
  useHeldTouchPan(itemButtonRef, pinned && variant !== 'card' && !renaming)
  const {
    triggerProps: cardMenuTriggerProps,
    consumeHeldClick,
    openItemMenu,
    openMenuFromKey,
    recordItemMenuPointer,
    beginSecondaryMenuPress,
  } = useItemMenuGestures(openItemMenuAt, () => actions.closeMenu({ restoreFocus: false }))

  useEffect(() => () => {
    reorderCleanupRef.current?.()
  }, [])

  drawerGestureHandlerRef.current = {
    openMenu: point => openItemMenuAt(point, itemButtonRef.current),
    closeMenu: () => actions.closeMenu({ restoreFocus: false }),
    beginReorder: session => beginPinnedReorder(session),
  }
  useLayoutEffect(() => {
    if (variant === 'card' || !drawerRowGesturesRef?.current) return undefined
    const key = `${kind}:${id}`
    const registry = drawerRowGesturesRef.current
    registry.set(key, drawerGestureHandlerRef)
    return () => {
      if (registry.get(key) === drawerGestureHandlerRef) {
        registry.delete(key)
      }
    }
  }, [drawerRowGesturesRef, id, kind, variant])

  // Every app card and drawer row enters the same placed action-menu path.
  function openItemMenuAt(
    point,
    trigger = itemButtonRef.current,
    { focusFirstAction = false } = {},
  ) {
    actions.openMenu({
      kind,
      id,
      surface,
      placement: itemMenuPlacement(point, itemButtonRef.current),
      focusFirstAction,
      restoreFocusTarget: trigger,
    })
  }

  if (renaming) {
    const editor = (
      <InlineRenameInput
        className={kind === 'chat' ? 'drawer__chat-rename' : 'drawer__rename-input'}
        initialValue={name}
        maxLength={drawerNameMaxLength(kind)}
        ariaLabel={variant === 'card' ? 'Rename app' : `Rename ${kind}`}
        onSubmit={next => actions.submitRename(kind, id, name, next)}
        onCancel={actions.cancelRename}
      />
    )
    return variant === 'card'
      ? <div className="apps-directory__card apps-directory__card--editing">{editor}</div>
      : <div className={`drawer__item drawer__item--editing ${active ? 'drawer__item--active' : ''}`}>{editor}</div>
  }

  if (variant === 'card') {
    return (
      <div className="apps-directory__card">
        <button
          ref={itemButtonRef}
          type="button"
          className="apps-directory__card-main"
          aria-label={`Open ${label}`}
          onClick={() => {
            if (consumeHeldClick()) return
            actions.select(kind, id)
          }}
          {...cardMenuTriggerProps}
        >
          <AppIcon
            item={item}
            label={label}
            className="apps-directory__card-icon"
          />
          <span className="apps-directory__card-meta">
            <span className="apps-directory__card-name">{label}</span>
          </span>
        </button>
      </div>
    )
  }

  function beginPinnedReorder({
    pointerId, start, moveEvent, releaseHeldTouchPan, leavesDrawer, placeOutside,
  }) {
    if (!pinned || !moveEvent) return false
    // Finish any still-settling previous drag before this gesture can measure;
    // lingering transforms from the old preview would poison the new geometry.
    reorderCleanupRef.current?.()

    const sourceBtn = itemButtonRef.current
    if (!sourceBtn) return false
    let unlockSelection = null
    let dragging = false
    let listenersOff = false
    let cancelOrderHandoff = null
    let stylesCleared = false
    let rows = []
    let fromIndex = -1
    let src = null
    let pinnedSection = null
    let ownsDragClaim = false
    let last = { slotDelta: 0, finalKeys: null, changed: false, shifts: new Map() }

    function releaseDragClaim() {
      if (!ownsDragClaim) return
      ownsDragClaim = false
      dragActiveRef.current = false
    }

    function clearStyles() {
      if (stylesCleared) return
      stylesCleared = true
      cancelOrderHandoff?.()
      for (const r of rows) {
        const s = r.wrap.style
        s.transition = ''; s.transform = ''; s.zIndex = ''
        s.position = ''; s.willChange = ''
      }
      src?.btn.removeAttribute('data-reordering')
      unlockSelection?.()
      releaseDragClaim()
      try {
        if (sourceBtn.hasPointerCapture?.(pointerId)) sourceBtn.releasePointerCapture(pointerId)
      } catch { /* capture may already be gone at pointerup */ }
      if (reorderCleanupRef.current === forceFinish) reorderCleanupRef.current = null
    }
    function removeListeners() {
      if (listenersOff) return
      listenersOff = true
      releaseHeldTouchPan?.()
      window.removeEventListener('pointermove', onMove, true)
      window.removeEventListener('pointerup', onUp, true)
      window.removeEventListener('pointercancel', onCancel, true)
      window.removeEventListener('blur', forceFinish)
      window.removeEventListener('pagehide', forceFinish, true)
      window.removeEventListener('contextmenu', suppressNativeContextMenu, true)
      document.removeEventListener('visibilitychange', onVisibility, true)
    }
    // One-shot teardown for the whole session, guarded so a settle that resolves
    // AFTER a superseding drag has taken over cannot double-commit or wipe the
    // newer drag's styles.
    let ended = false
    let transformSpace = null
    function finalize(commit) {
      if (ended) return
      ended = true
      removeListeners()
      if (commit && last.changed && last.finalKeys && pinnedSection) {
        // Keep preview pixels authoritative until React moves the keyed rows.
        // MutationObserver runs after that DOM move and before paint.
        cancelOrderHandoff = observePinnedOrderHandoff(
          pinnedSection,
          last.finalKeys,
          clearStyles,
        )
        Promise.resolve(actions.reorderPinned(last.finalKeys)).then(committed => {
          if (!committed) clearStyles()
        }, clearStyles)
        return
      }
      clearStyles()
    }
    // A later drag (or unmount) calls this to snap this one shut with no commit.
    const forceFinish = () => {
      if (!ended) {
        ended = true
        removeListeners()
      }
      clearStyles()
    }
    function onVisibility() {
      if (document.visibilityState === 'hidden') forceFinish()
    }
    function suppressNativeContextMenu(contextEvent) {
      contextEvent.preventDefault()
    }
    reorderCleanupRef.current = forceFinish

    function measureRows() {
      const drawerEl = sourceBtn.closest('#navigation-drawer')
      transformSpace = captureLayoutSpace(drawerEl || document.documentElement)
      pinnedSection = sourceBtn.closest('.drawer__section')
      const wrapOf = (btn) => btn.closest('.drawer__row') || btn
      // Measure once only after the held row resolves to vertical reordering.
      rows = [...(drawerEl || document).querySelectorAll('[data-pinned-key]')]
        .map((btn) => {
          const wrap = wrapOf(btn)
          const rect = wrap.getBoundingClientRect()
          const top = clientLengthToLayout(
            rect.top - transformSpace.clientTop,
            transformSpace,
          )
          const height = clientLengthToLayout(rect.height, transformSpace)
          return {
            btn, wrap,
            key: btn.dataset.pinnedKey,
            top, height, center: top + height / 2,
          }
        })
      fromIndex = rows.findIndex((r) => r.btn === sourceBtn)
      src = rows[fromIndex]
      return fromIndex >= 0
    }
    function armDrag() {
      if (!measureRows()) return false
      dragging = true
      src.btn.setAttribute('data-reordering', 'true')
      const s = src.wrap.style
      s.zIndex = '6'; s.position = 'relative'; s.transition = 'none'; s.willChange = 'transform'
      for (const r of rows) {
        if (r === src) continue
        r.wrap.style.transition = 'transform 170ms cubic-bezier(0.2, 0, 0, 1)'
        r.wrap.style.willChange = 'transform'
      }
      unlockSelection = lockTextSelection()
      return true
    }

    function onMove(moveEvent) {
      if (moveEvent.pointerId !== pointerId) return
      if (leavesDrawer?.(moveEvent)) {
        // Carried out of the list: put it back as it was; the workspace drag
        // takes the rest of this press.
        forceFinish()
        placeOutside(moveEvent)
        return
      }
      const dy = clientLengthToLayout(
        moveEvent.clientY - start.y,
        transformSpace,
      )
      moveEvent.preventDefault()
      last = computePinnedDrag(rows, fromIndex, dy)
      src.wrap.style.transform = `translateY(${dy}px)`
      for (const r of rows) {
        if (r === src) continue
        const shift = last.shifts.get(r.key) || 0
        r.wrap.style.transform = `translateY(${shift}px)`
      }
    }

    // Glide the lifted row into the gap the others already opened, then commit
    // and clear together. Because each previewed position equals its final
    // natural position, dropping the transforms as React reorders paints no jump.
    function settle(commit) {
      let animDone = false
      const done = () => {
        if (animDone) return
        animDone = true
        src.wrap.removeEventListener('transitionend', onEnd)
        finalize(commit)
      }
      const onEnd = (ev) => {
        if (ev.target === src.wrap && ev.propertyName === 'transform') done()
      }
      src.wrap.addEventListener('transitionend', onEnd)
      src.wrap.style.transition = 'transform 190ms cubic-bezier(0.2, 0, 0, 1)'
      const settleY = commit ? last.slotDelta : 0
      src.wrap.style.transform = `translateY(${settleY}px)`
      // Fallback if transitionend never fires (e.g. the offset was already 0).
      setTimeout(done, 240)
    }

    function onUp(upEvent) {
      if (upEvent.pointerId !== pointerId) return
      removeListeners()
      releaseDragClaim()
      if (!dragging) { finalize(false); return }
      suppressRowClickRef.current = true
      settle(true)
    }
    function onCancel(cancelEvent) {
      if (cancelEvent.pointerId !== pointerId) return
      removeListeners()
      releaseDragClaim()
      if (dragging) {
        settle(false)
        return
      }
      finalize(false)
    }

    window.addEventListener('pointermove', onMove, { capture: true, passive: false })
    window.addEventListener('pointerup', onUp, true)
    window.addEventListener('pointercancel', onCancel, true)
    // Not capture: that would also hear every element losing focus, which
    // closing the held row's menu causes just as the drag begins.
    window.addEventListener('blur', forceFinish)
    window.addEventListener('pagehide', forceFinish, true)
    window.addEventListener('contextmenu', suppressNativeContextMenu, true)
    document.addEventListener('visibilitychange', onVisibility, true)
    if (!armDrag()) {
      finalize(false)
      return false
    }
    ownsDragClaim = true
    dragActiveRef.current = true
    try { sourceBtn.setPointerCapture?.(pointerId) } catch { /* capture optional */ }
    onMove(moveEvent)
    return true
  }

  function onRowPointerDown(event) {
    // A compatibility click follows the completed gesture without a new
    // pointerdown. If no such click arrived, this is a genuinely new gesture
    // and must retire the old one-shot guard rather than inherit it.
    suppressRowClickRef.current = false
    recordItemMenuPointer(event)
    beginSecondaryMenuPress(event)
  }

  return (
    <div className={`drawer__row${projectChip ? ' drawer__row--project-owned' : ''}${active ? ' drawer__row--active' : ''}`} ref={wrapRef}>
      <ListRow
        ref={itemButtonRef}
        active={active}
        label={label}
        labelClassName={badgeLabel ? 'drawer__item-text--unread' : ''}
        leading={kind === 'app' && (
          <AppIcon item={item} label={label} className="drawer__app-icon" />
        )}
        // A shared chat says who it is shared with, or whose it is.
        trailing={isShared ? <SharedMark people={received ? [item.from] : item.shared_with} /> : badgeLabel && (
          // The app's own count (see appBadge.js).
          <span className="drawer__badge" role="img" aria-label={badgeAnnouncement}
            data-badge-intent={appBadgeIntent(item)}>
            {badgeLabel}
          </span>
        )}
        // The status column trails the title at a fixed width, so every title
        // starts at the same edge and markers line up in one column.
        // aria-label on the marker exposes the state.
        status={(
          <DrawerStatusMarker {...{ ownerRequired, streaming, waiting, onHold, recovery,
            recoveryLabel, failed, building, attentionDot }} holdReason={item.handoff?.hold_reason} />
        )}
        // One shared controller owns a held row: the hold opens its actions, and
        // moving on from there reorders a pin until it leaves the drawer, or
        // places the row in the workspace.
        data-drawer-key={`${kind}:${id}`}
        data-drag-key={`${kind}:${id}`}
        data-pinned-key={pinned ? `${kind}:${id}` : undefined}
        onPointerDown={onRowPointerDown}
        onClick={event => {
          if (suppressRowClickRef.current) {
            suppressRowClickRef.current = false
            return
          }
          // The pill sits inside the row's button (buttons cannot nest), so
          // the row reads whether the tap landed on it.
          const badge = event.target.closest('[data-badge-intent]')
          actions.select(kind, id, { intent: badge?.dataset.badgeIntent })
        }}
        onDoubleClick={event => {
          event.preventDefault()
          // Its name is its owner's to change.
          if (kind !== 'remote-chat') actions.startRename(kind, id, surface)
        }}
        onContextMenu={openItemMenu}
        onKeyDown={event => {
          suppressRowClickRef.current = false
          openMenuFromKey(event)
        }}
      />
      {projectChip && (
        // A sibling of the row button (never nested — a button inside a button is
        // invalid). Opens the chat's owning project.
        <button
          type="button"
          className="drawer__project-chip"
          title={`Open ${projectChip.name}`}
          aria-label={`Open project ${projectChip.name}`}
          onClick={(event) => {
            event.stopPropagation()
            actions.openProject({ id: projectChip.id, name: projectChip.name })
          }}
        >
          <ProjectIdentityIcon
            project={project || projectChip}
            size={16}
          />
          <span>{projectChip.name}</span>
        </button>
      )}
    </div>
  )
})

const DrawerItemMenu = memo(function DrawerItemMenu({
  menu,
  item,
  projects,
  actions,
  restoreFocusRef,
  onInternalNav,
}) {
  const importSources = projectQueries.importSources.useQuery(Boolean(menu && item && menu.kind === 'app'))
  const projectAction = projectSourceAction(projects, importSources.data, menu?.kind, menu?.id)
  const kind = menu?.kind || 'chat'
  // Someone else's chat: the owner may only leave it.
  const received = kind === 'remote-chat'
  const id = menu?.id
  const surface = menu?.surface || 'drawer'
  const pinned = !!item?.pinned_at
  const archived = kind === 'chat' && !!item?.archived_at
  const name = item ? (kind === 'chat' ? item.title : item.name) : ''
  const label = item ? itemDisplayName(kind, name) : ''
  const extras = useAppExtras().actions(kind)
  const [opened, setOpened] = useState(null)
  // Its window covers whatever it opens, so opening something closes it.
  const leaveExtra = useCallback((...target) => { setOpened(null); onInternalNav(...target) }, [onInternalNav])

  return (
    <><DrawerItemActionMenu
      extras={extras}
      onOpenExtra={extra => setOpened({ extra, item: { kind, id: String(id), name: label } })}
      open={Boolean(menu && item)}
      itemKind={kind}
      itemName={label}
      pinned={pinned}
      archived={archived}
      canInstall={kind === 'app' && Boolean(item?.slug)}
      // A project's chat is shared with its project, never on its own.
      canShare={kind === 'app' ? isDrawerAppShareEligible(item) : kind === 'chat' && !item?.project}
      projectActionLabel={projectAction?.label}
      onProjectAction={() => projectAction?.project
        ? actions.openProject(projectAction.project)
        : actions.addToProjects(projectAction.source)}
      placement={menu?.placement}
      focusFirstAction={menu?.focusFirstAction === true}
      restoreFocusRef={restoreFocusRef}
      onClose={actions.closeMenu}
      onPin={received ? undefined : () => actions.pin(kind, id, !pinned)}
      onArchive={kind === 'chat' ? () => actions.archive(id, !archived) : undefined}
      onCopy={() => actions.copyName(name)}
      onRename={received ? undefined : () => actions.startRename(kind, id, surface)}
      onInstall={() => actions.install(item)}
      onShare={() => (kind === 'chat' ? actions.shareChat(item) : actions.share(item))}
      onDelete={received ? undefined : () => actions.remove(kind, id)}
      onLeave={received ? () => actions.leave(item.invite) : undefined}
      onDeleteData={() => actions.removeData(id)}
    />
    {opened && <ExtraSheet scope="window" place={opened.item.kind} {...opened} onInternalNav={leaveExtra} onClose={() => setOpened(null)} />}</>
  )
})
