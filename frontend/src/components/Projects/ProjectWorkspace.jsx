import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { useInfiniteQuery, useQuery, useQueryClient } from '@tanstack/react-query'
// Lucide's per-file icons load with the project screen; an SDK icon would join
// the shared Icon chunk every first paint downloads. Pin is already in it: the
// Möbius sidebar draws the same heading.
import { Pin } from '@openai/apps-sdk-ui/components/Icon'
import ChevronRight from 'lucide-react/dist/esm/icons/chevron-right.mjs'
import FileText from 'lucide-react/dist/esm/icons/file-text.mjs'
import GitBranch from 'lucide-react/dist/esm/icons/git-branch.mjs'
import Plus from 'lucide-react/dist/esm/icons/plus.mjs'
import Search from 'lucide-react/dist/esm/icons/search.mjs'
import { api, jsonOrThrow } from '../../api/client.js'
import { useHistoryDismiss } from '../../hooks/useHistoryDismiss.jsx'
import { projectQueries } from '../../hooks/queries.js'
import useProjectPresence from '../../hooks/useProjectPresence.js'
import { NewChatNavIcon, SettingsNavIcon } from '../navigationIcons.js'
import { artifactTypeName, buildProjectFileArtifact, projectMainArtifact } from '../../lib/projectArtifacts.js'
import { mintNewChatIntentId, reusableProjectEmptyChat } from '../Shell/newChatPolicy.js'
import { hostRebuildsResults, queueArtifactBuildsAfterSourceChange } from '../../lib/projectArtifactViews.js'
import { listedProjectChats, liveProjectChat, projectChatActionsFor, withUnsentChats } from '../../lib/projectChats.js'
import { guestChatsQuery, memberChatsQuery } from '../../lib/projectGuestChats.js'
import Button from '../ui/Button.jsx'
import { GuestChatList, GuestChatPane, ProjectChatTabs, readPins } from './GuestChats.jsx'
import { memberFileSource, roleAllows } from '../../lib/projectMembership.js'
import { linkedProjectAppId } from '../../lib/appSourceProject.js'
import { isAtOrUnder, movedPath } from '../../lib/projectFinderNav.js'
import { hasProjectPlace, loadedTabs, projectOpenTabsKey, readProjectOpenTabs, rememberProjectOpenTabs } from '../../lib/projectOpenTabs.js'
import { gitChangeCount } from '../../lib/projectGit.js'
import { projectHistoryQuery } from '../../lib/projectHistory.js'
import ProjectArtifacts, { projectArtifactsQuery } from './ProjectArtifacts.jsx'
import ArtifactWorkspace from './ArtifactWorkspace.jsx'
import { PaneTab, scrollStripWheel, stripKeyDown } from '../Shell/PaneStrip.jsx'
import ProjectArtifactRows from './ProjectArtifactRows.jsx'
import ProjectIdentityIcon from './ProjectIdentityIcon.jsx'
import ChatGreeting from './ChatGreeting.jsx'
import ProjectChatList, { pinnedInOrder } from './ProjectChatList.jsx'
import ProjectChatLinker from './ProjectChatLinker.jsx'
import ProjectFinder from './ProjectFinder.jsx'
import { ProjectVersionList, ProjectVersionView, useVersionUndo } from './ProjectHistory.jsx'
import { ProjectQuickOpen } from './ProjectSearch.jsx'
import ProjectNav from './ProjectNav.jsx'
import { BackTitle } from './BackLink.jsx'
import { knowledgeQuery } from './ProjectInstructions.jsx'
import ProjectSettings, { settingsMayClose } from './ProjectSettings.jsx'
import ProjectClashes from './ProjectClashes.jsx'
import useNarrowerThan from './useNarrowerThan.js'
import { ChatLandingContext } from '../ChatView/chatLandingContext.js'
import useProjectBackSteps from './useProjectBackSteps.js'
import useProjectNewChats from './useProjectNewChats.js'
import './Projects.css'
import { confirmDialog } from '../../lib/confirmDialog.js'

// For the shell, once a project is gone (closeRemovedProject).
export { forgetDrafts } from '../../lib/projectDraftStore.js'

// Below this width the project's sidebar becomes a screen of its own, one step
// back from what is open.
const COMPACT_WIDTH = 520
// An App project's own app leads its results in the sidebar; it opens the app.
const LINKED_APP_ROW = 'linked-app'

// A project in front is its own workspace: its sidebar, drawn like the Möbius
// sidebar (New chat, Files, its results, its starter prompts, then its chats,
// with Settings as the bottom row), beside its own strip of tabs. Its chats,
// its results, its files, the Results page and its Settings all open as those
// tabs, so the project covers the Möbius tab strips while it is
// in front (Shell.jsx).
// Files steps the sidebar into the project's file tree.
//
// Tab ids: 'results', 'settings', 'chat:<id>', 'artifact:<id>', 'file:<path>',
// 'version:<id>' (one saved change).
//
// `membership` is set for a project someone else owns that this Möbius's
// owner joined (a remote project, RemoteProject): `{ role, ownerName,
// members }`. The workspace then offers what that role may do on the owner's
// Möbius and leaves out the owner's own controls (renaming, sharing, settings,
// the owner's chats and agents, the GitHub connection); its Chats are the
// member's own and those others shared (routes/project_guest_chats), and they
// open in the shell's own tabs.
export default function ProjectWorkspace({
  project,
  linkedApp,
  onOpenApp,
  onOpenChat,
  liveChatById,
  // (chatId, { title }) => creates the chat under that id, or answers with the
  // one there, and resolves once it is in the project's list. New chat's tab is
  // already open.
  onCreateChat,
  // (chatId, { draft }) => put the cursor in that chat's composer.
  onFocusComposer,
  // (from, to) => New chat's chat got another id: its draft moves along.
  onReplaceChat,
  // (chatId) => this browser is sending in that chat or recovering it, so New
  // chat leaves it alone.
  chatIsBusy,
  // () => the chat this project opens on when it comes to the front with no
  // tabs, made the project's own without navigating; it opens here as a tab.
  onStartChat,
  // (chatId | null) => tells the shell which chat this project shows on
  // screen, so the shell treats it as visible like a pane's chat.
  onChatOnScreenChange,
  pinnedChatIds,
  ownerInputChatIds,
  chatActions,
  allowOpenInNewTab = true,
  // (chatId, { active, newChat }) => the shell's chat view for one of this
  // project's chats; `newChat` is its session while it is being created.
  renderChat,
  // { tab, key }: the shell asking this project to show one of its tabs.
  requestedTab = null,
  // Called with `requestedTab` once it is shown, so the shell asks only once:
  // a later reopen of the project returns to its saved place, never to a
  // request already met (and perhaps closed since).
  onTabRequestHandled,
  visible = true,
  // The project is the focused view, covering the content area (Shell.jsx).
  inFront = false,
  onBack,
  startRenaming = false,
  onRename,
  onRenameEnd,
  membership = null,
  onDelete,
  // A member's way out, offered in Settings › People.
  onLeave = null,
}) {
  const member = membership != null
  const canEdit = !member || roleAllows(membership.role, 'editor')
  const isAppProject = !!(linkedApp || linkedProjectAppId(project))
  const [error, setError] = useState('')
  const [renaming, setRenaming] = useState(false)
  const [renameValue, setRenameValue] = useState(project.name)
  const [renameBusy, setRenameBusy] = useState(false)
  // The chat an empty project opens on is on its way.
  const [startingChat, setStartingChat] = useState(false)
  // The page Settings shows ('' is its list), kept while its tab is open.
  const [settingsSection, setSettingsSection] = useState('')
  const openSettings = (section = '') => { setSettingsSection(section); showTab('settings') }
  // The project finder (Ctrl+P): file names and text inside files. Back
  // closes it.
  const [quickOpen, setQuickOpen] = useState(false)
  const { open: openQuickOpenHistory, close: closeQuickOpen } = useHistoryDismiss(() => setQuickOpen(false))
  const openQuickOpen = useCallback(() => { openQuickOpenHistory(); setQuickOpen(true) }, [openQuickOpenHistory])
  // Filing one of the owner's existing chats under this project.
  const [linkingChat, setLinkingChat] = useState(false)
  const { open: openChatLinkerHistory, close: closeChatLinker } = useHistoryDismiss(() => setLinkingChat(false))
  const openChatLinker = () => { openChatLinkerHistory(); setLinkingChat(true) }
  const [requestedFile, setRequestedFile] = useState(null)
  // The project's own tabs, in strip order, and the one in front. A reload
  // brings back what was open (projectOpenTabs); a project the shell opens
  // for a chat, result or file starts on that tab.
  const openTabsKey = projectOpenTabsKey(project.id, { member })
  const [restored] = useState(() => readProjectOpenTabs(openTabsKey))
  const firstTab = requestedTab?.tab || ''
  const [tabs, setTabs] = useState(() => (firstTab && !restored.tabs.includes(firstTab) ? [...restored.tabs, firstTab] : restored.tabs))
  const [activeTab, setActiveTab] = useState(firstTab || restored.activeTab)
  const tabsRef = useRef(tabs)
  tabsRef.current = tabs
  // A phone's drawer: a reload with it in front comes back to it, unless the
  // shell asked for an item.
  const [drawerOpen, setDrawerOpen] = useState(() => !firstTab && restored.drawer)
  // Files, one level into the sidebar: its tree draws into `filesNode`.
  const [filesIn, setFilesIn] = useState(restored.files != null)
  // Which level of Files: the tree, or (from its count) the project's changes.
  const [filesView, setFilesView] = useState(restored.files || 'files')
  const [filesNode, setFilesNode] = useState(null)
  // The end of that level's title row: Add to Files, or what changed in all.
  const [filesAsideNode, setFilesAsideNode] = useState(null)
  const [unsavedFiles, setUnsavedFiles] = useState(() => new Set())
  const unsavedRef = useRef(unsavedFiles)
  unsavedRef.current = unsavedFiles
  // Lets go of a file's unsaved typing (ProjectFinder).
  const discardTypingRef = useRef(null)
  const [workspaceEl, setWorkspaceEl] = useState(null)
  const compact = useNarrowerThan(workspaceEl, COMPACT_WIDTH)
  // Tabs that have been in front. A reload restores the others as tabs only,
  // so a chat loads, and a result starts running (an iframe, a PDF), when
  // first shown.
  const [shownTabs, setShownTabs] = useState(() => new Set())
  useEffect(() => {
    setShownTabs(current => {
      const next = loadedTabs([...current], activeTab, compact)
      return next.length === current.size && next.every(id => current.has(id)) ? current : new Set(next)
    })
  }, [activeTab, compact])
  const wasShown = id => id === activeTab || shownTabs.has(id)
  const stepBack = useProjectBackSteps({
    phone: compact,
    inFront,
    overlayOpen: quickOpen || linkingChat,
    drawerOpen,
    setDrawerOpen,
    filesIn,
    setFilesIn,
    filesView,
    setFilesView,
    settingsIn: activeTab === 'settings' && settingsSection !== '',
    leaveSettingsPage: () => setSettingsSection(''),
  })
  const renameInputRef = useRef(null)
  const queryClient = useQueryClient()

  const ownerChatsQuery = useQuery({
    queryKey: projectQueries.keys.chats(project.id),
    queryFn: async () => {
      const rows = await jsonOrThrow(await api.projects.chats(project.id), 'Project chats failed:')
      return Array.isArray(rows) ? rows : []
    },
    initialData: Array.isArray(project.chats) ? project.chats : undefined,
    enabled: !member,
  })
  const guestListQuery = useQuery({ ...guestChatsQuery(project.id), enabled: member })
  // The chats the owner's members shared with her project, which she reads.
  const memberSharedQuery = useQuery({ ...memberChatsQuery(project.id), enabled: !member })
  const memberShared = memberSharedQuery.data || []
  const [chatsTab, setChatsTab] = useState('mine')
  const chatsQuery = member ? guestListQuery : ownerChatsQuery
  const chats = chatsQuery.data || []
  const artifactsQuery = useQuery(projectArtifactsQuery(project.id))
  const artifacts = artifactsQuery.data || []
  const fileSource = useMemo(
    () => (member ? memberFileSource(project.id, membership.role, membership.memberId) : undefined),
    [member, project.id, membership?.role, membership?.memberId],
  )
  // What the finder reads: the member's source, or the project's own files.
  const searchSource = useMemo(() => fileSource || {
    filesKey: nextPath => ['projects', 'files', project.id, nextPath],
    files: (nextPath, options) => api.projects.files(project.id, nextPath, options),
    readFile: (nextPath, options) => api.projects.readFile(project.id, nextPath, options),
    search: (query, cursor, options) => api.projects.search(project.id, query, cursor, options),
  }, [fileSource, project.id])
  // Ctrl+P (⌘P) opens the finder of the project in front: of two projects
  // side by side, only the focused one's (each keeps its Search button).
  useEffect(() => {
    if (!inFront) return undefined
    const onKey = event => {
      if (!(event.metaKey || event.ctrlKey) || event.shiftKey || event.altKey || event.key.toLowerCase() !== 'p') return
      event.preventDefault()
      openQuickOpen()
    }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [openQuickOpen, inFront])
  // The same status the Finder reads (one shared query): its changed files.
  const gitStatusQuery = useQuery({
    queryKey: ['projects', 'git', project.id, 'status'],
    queryFn: async ({ signal }) => jsonOrThrow(await api.projects.gitStatus(project.id, { signal }), 'Changes failed:'),
    staleTime: 5_000,
  })
  // The versions Möbius saves of the project by itself: its Changes. An app's
  // own project (and one on a Möbius that saves none yet) shows its Git's.
  const historyQuery = useInfiniteQuery(projectHistoryQuery(project.id))
  const recorded = !!historyQuery.data?.pages[0]?.recorded
  const versioned = recorded || historyQuery.isPending
  const changedFiles = recorded ? 0 : gitChangeCount(gitStatusQuery.data)
  const versionUndo = useVersionUndo(project.id)
  const [versionJump, setVersionJump] = useState(null)
  const collaborationQuery = useQuery({
    queryKey: ['projects', 'collaboration', project.id],
    queryFn: async () => jsonOrThrow(
      await api.projects.collaboration(project.id), 'Project access failed:',
    ),
    enabled: !member,
  })
  // Someone else is in it. The project itself says so until its people load.
  const people = member ? membership.members : collaborationQuery.data?.members
  const shared = member || (people ? people.length > 1 : !!project.shared)
  // A member's presence is their screen's own (MemberProject).
  useProjectPresence(project.id, !member && shared && visible)
  // Set only while this shared project has more files than Möbius follows.
  const fileCap = member ? membership.fileCap : collaborationQuery.data?.file_cap
  const projectChatActions = projectChatActionsFor(chatActions, collaborationQuery.data)

  // Another project in this screen starts fresh; the first one keeps the
  // Files level a reload restored.
  const shownProjectIdRef = useRef(project.id)
  useEffect(() => {
    if (shownProjectIdRef.current === project.id) return
    shownProjectIdRef.current = project.id
    setError('')
    setRenaming(false)
    setLinkingChat(false)
    setRequestedFile(null)
    setDrawerOpen(false)
    setFilesIn(false)
    openedOnChatRef.current = false
  }, [project.id])
  // A chat, result or file the shell asks for opens as its tab, in front of
  // a phone's drawer.
  useEffect(() => {
    if (!requestedTab?.tab) return
    showTab(requestedTab.tab)
    onTabRequestHandled?.(requestedTab)
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [requestedTab?.key])
  const newChats = useProjectNewChats({
    saved: restored.newChats,
    onCreate: onCreateChat,
    onReplace: (from, to) => { onReplaceChat?.(from, to); replaceTab(`chat:${from}`, `chat:${to}`) },
  })
  useEffect(() => {
    // Until the layout is measured, a restored drawer is still in front.
    rememberProjectOpenTabs(openTabsKey, { tabs, activeTab, files: filesIn ? filesView : null, drawer: compact !== false && drawerOpen, newChats: [...newChats.sessions.values()] })
  }, [openTabsKey, tabs, activeTab, filesIn, filesView, compact, drawerOpen, newChats.sessions])
  // A result that was deleted closes its tab.
  const artifactIdsKey = artifactsQuery.isSuccess ? artifacts.map(row => String(row.id)).join('\n') : null
  useEffect(() => {
    if (artifactIdsKey == null) return
    const known = new Set(artifactIdsKey ? artifactIdsKey.split('\n') : [])
    tabs.filter(id => id.startsWith('artifact:') && !known.has(id.slice(9))).forEach(removeTab)
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [artifactIdsKey])
  // A chat that leaves the project (deleted, removed) closes its tab. One whose
  // first message still waits (newChats) stays while the list has yet to show
  // it, but goes too once the list had it and no longer does.
  const chatIdsKey = chatsQuery.isSuccess ? chats.map(row => String(row.id)).join('\n') : null
  const listedIdsRef = useRef(new Set())
  useEffect(() => {
    if (chatIdsKey == null) return
    const known = new Set(chatIdsKey.split('\n'))
    const before = listedIdsRef.current
    listedIdsRef.current = known
    const left = id => !known.has(id) && (!newChats.sessions.has(id) || (newChats.sessions.get(id).materialized && before.has(id)))
    tabs.filter(id => id.startsWith('chat:') && left(id.slice(5))).forEach(removeTab)
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [chatIdsKey])
  // A member's chat the owner reads closes when they stop sharing it.
  const sharedIdsKey = memberSharedQuery.isSuccess ? memberShared.map(row => String(row.id)).join('\n') : null
  useEffect(() => {
    if (sharedIdsKey == null) return
    const known = new Set(sharedIdsKey.split('\n'))
    tabs.filter(id => id.startsWith('shared:') && !known.has(id.slice(7))).forEach(removeTab)
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [sharedIdsKey])
  // A project in front opens on a chat, as a new Möbius chat does: its
  // untouched blank, or a new one. Only the focused project does: one merely
  // visible beside a focused pane (a restored split) waits until the owner
  // focuses it, and the chat opens here without moving focus. That is decided
  // once, when it first comes to the front: a project that opened on an item
  // does not start a chat when the last one closes, and one whose place a
  // reload brought back (even an empty drawer) decided before the reload.
  const openedOnChatRef = useRef(hasProjectPlace(restored))
  useEffect(() => {
    if (!inFront || openedOnChatRef.current) return
    openedOnChatRef.current = true
    if (tabs.length || requestedTab) return
    void openOnChat()
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [inFront, project.id, tabs.length])
  // The chat in front while the project is visible is on screen.
  const chatOnScreen = visible && activeTab.startsWith('chat:') ? activeTab.slice(5) : null
  useEffect(() => {
    if (!chatOnScreen) return undefined
    onChatOnScreenChange?.(chatOnScreen)
    return () => onChatOnScreenChange?.(null)
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [chatOnScreen])
  // A wide layout shows its sidebar instead of the drawer.
  useEffect(() => { if (compact === false) setDrawerOpen(false) }, [compact])

  useEffect(() => {
    if (!renaming) setRenameValue(project.name)
  }, [project.name, renaming])

  useEffect(() => {
    if (!startRenaming) return
    setRenameValue(project.name)
    setRenaming(true)
  }, [project.id, project.name, startRenaming])

  function openTab(id) {
    setTabs(current => (current.includes(id) ? current : [...current, id]))
    setActiveTab(id)
  }
  function showTab(id) {
    setDrawerOpen(false)
    openTab(id)
  }
  // One change at a time: another takes its tab's place, as in reading down
  // the list.
  function openVersion(versionId, path = null) {
    const id = `version:${versionId}`
    setDrawerOpen(false)
    setVersionJump(path ? { path, key: Date.now() } : null)
    setTabs(current => (current.some(tab => tab.startsWith('version:'))
      ? current.map(tab => (tab.startsWith('version:') ? id : tab))
      : [...current, id]))
    setActiveTab(id)
  }
  // Typing saves itself a moment after each pause, so a file closed mid-edit
  // waits briefly for that save; only one that still can't save asks.
  // Settings asks the same about text not saved yet.
  async function closeTab(id) {
    if (id === 'settings' && !(await settingsMayClose(project.id, queryClient.getQueryData(knowledgeQuery(project.id).queryKey)))) return
    const path = id.startsWith('file:') ? id.slice(5) : null
    if (path && unsavedRef.current.has(path)) {
      for (let waited = 0; waited < 3000 && unsavedRef.current.has(path); waited += 150) {
        await new Promise(resolve => setTimeout(resolve, 150))
      }
      if (unsavedRef.current.has(path)) {
        if (!(await confirmDialog({
          title: `“${path.split('/').pop()}” hasn’t saved its last edit`,
          message: 'Close it anyway? That last edit will be lost.',
          confirmLabel: 'Close without saving', tone: 'danger',
        }))) return
        discardTypingRef.current?.(path)
      }
    }
    removeTab(id)
  }

  function removeTab(id) {
    if (id.startsWith('chat:')) newChats.forget(id.slice(5))
    setTabs(current => {
      const index = current.indexOf(id)
      if (index < 0) return current
      const next = current.filter(tab => tab !== id)
      setActiveTab(active => (active === id ? (next[index] || next[index - 1] || '') : active))
      return next
    })
  }

  function replaceTab(from, to) {
    setTabs(current => (current.includes(to) ? current.filter(id => id !== from) : current.map(id => (id === from ? to : id))))
    setActiveTab(active => (active === from ? to : active))
  }

  async function saveProjectName() {
    if (renameBusy) return
    const next = renameValue.trim()
    if (!next || next === project.name) {
      setRenameValue(project.name)
      setRenaming(false)
      onRenameEnd?.()
      return
    }
    setRenameBusy(true)
    setError('')
    try {
      await onRename?.(next)
      setRenaming(false)
      onRenameEnd?.()
    } catch (cause) {
      setError(cause?.message || 'Could not rename this project.')
      requestAnimationFrame(() => renameInputRef.current?.focus())
    } finally {
      setRenameBusy(false)
    }
  }

  // Share one of the owner's chats with the project's members (they read it;
  // only she writes in it), or stop.
  async function shareChat(chat, shared) {
    try {
      await jsonOrThrow(await api.projects.shareChat(project.id, chat.id, shared), 'Sharing failed:')
      await queryClient.invalidateQueries({ queryKey: projectQueries.keys.chats(project.id), exact: true })
    } catch (cause) {
      setError(cause?.message || 'Could not change sharing for that chat.')
    }
  }

  // New chat, as in the Möbius sidebar's tabs: every press opens another chat
  // at once, ready to type in. The untouched blank it left behind in a closed
  // tab comes back first, with whatever was typed there; a starter's chat is
  // always its own. A phone draws no tabs and lists no blanks, so there New
  // chat is the way back to one still open too.
  function newChat({ title, prompt } = {}) {
    setError('')
    const isOpen = id => tabsRef.current.includes(`chat:${id}`)
    const reusable = rows => reusableProjectEmptyChat(
      rows
        .filter(chat => (!member || chat.mine) && !chatIsBusy?.(String(chat.id)) && !newChats.sessions.get(String(chat.id))?.submitted)
        .map(chat => liveProjectChat(chat, liveChatById?.get(String(chat.id)))),
      { pinnedChatIds: member ? readPins(project.id) : pinnedChatIds },
    )
    if (compact && !prompt) {
      const making = [...newChats.sessions.values()].find(session => !session.submitted && !session.options.title)
      const inFront = chats.filter(chat => `chat:${chat.id}` === activeTab)
      const left = making?.chatId ?? reusable([...inFront, ...chats.filter(chat => isOpen(chat.id))])?.id
      if (left) {
        showTab(`chat:${left}`)
        making?.onRetry()
        onFocusComposer?.(String(left), {})
        return
      }
    }
    const blank = prompt ? null : reusable(chats.filter(chat => !isOpen(chat.id)))
    const chatId = blank ? String(blank.id) : mintNewChatIntentId()
    showTab(`chat:${chatId}`)
    newChats.start(chatId, { title })
    onFocusComposer?.(chatId, { draft: prompt })
  }

  async function openOnChat() {
    setStartingChat(true)
    setError('')
    try {
      const chat = await onStartChat?.()
      // Something the owner opened meanwhile stays in front.
      if (chat?.id != null && !tabsRef.current.length) openTab(`chat:${chat.id}`)
    } catch (cause) {
      setError(cause?.message || 'Could not create a project chat.')
    } finally {
      setStartingChat(false)
    }
  }

  // Turn a file the owner picked in the finder into a build artifact. The finder
  // already decided the builder from the extension; the id is derived from the
  // path so re-running "build as …" on the same file reuses one artifact rather
  // than piling up duplicates. Then build it and open it in its own viewer.
  async function buildFileAsArtifact(path, builder) {
    setError('')
    try {
      const id = await buildProjectFileArtifact(api.projects, jsonOrThrow, project.id, path, builder)
      queryClient.invalidateQueries({ queryKey: projectQueries.keys.artifacts(project.id) })
      openTab(`artifact:${id}`)
    } catch (cause) {
      setError(cause?.message || 'Could not build that file.')
    }
  }

  // A save on an older host, which does not rebuild results by itself
  // (hostRebuildsResults), queues them here instead.
  async function rebuildRegisteredArtifacts() {
    const artifacts = await jsonOrThrow(
      await api.projects.artifacts(project.id),
      'Artifact refresh failed:',
    )
    const outcomes = await queueArtifactBuildsAfterSourceChange(
      artifacts,
      async artifactId => jsonOrThrow(
        await api.projects.buildArtifact(project.id, artifactId), 'Build failed:',
      ),
    )
    await queryClient.invalidateQueries({ queryKey: projectQueries.keys.artifacts(project.id) })
    const failed = outcomes.find(outcome => outcome.status === 'rejected')
    if (failed) throw failed.reason
  }

  // Every title below (tabTitle) reads the open files, so they come first.
  const filePaths = tabs.filter(id => id.startsWith('file:')).map(id => id.slice(5))
  const activeFile = activeTab.startsWith('file:') ? activeTab.slice(5) : null
  const activeVersion = activeTab.startsWith('version:') ? activeTab.slice(8) : null

  // A row that opens something here leaves a phone's drawer. One that leaves
  // the project (All projects, the linked app) keeps it, so a phone's Back
  // returns to the drawer and nothing is pushed over the next screen.
  const fromDrawer = action => (...args) => { setDrawerOpen(false); return action(...args) }
  const openFromDrawer = fromDrawer(openTab)
  const renameForm = (
    <form className="project-workspace__rename" onSubmit={event => { event.preventDefault(); renameInputRef.current?.blur() }}>
      <input
        ref={renameInputRef}
        value={renameValue}
        maxLength={256}
        aria-label="Project name"
        autoFocus
        onFocus={event => event.target.select()}
        disabled={renameBusy}
        onChange={event => setRenameValue(event.target.value)}
        onBlur={() => void saveProjectName()}
        onKeyDown={event => {
          if (event.key !== 'Escape' || renameBusy) return
          event.preventDefault()
          setRenameValue(project.name)
          setRenaming(false)
          onRenameEnd?.()
        }}
      />
    </form>
  )
  // A moved file or folder takes its open tabs along; a deleted one closes them.
  function moveFileTabs(from, to) {
    const moved = id => (id.startsWith('file:') ? `file:${movedPath(id.slice(5), from, to)}` : id)
    setTabs(current => current.map(moved))
    setActiveTab(moved)
  }
  function closeFileTabs(path) {
    tabs.filter(id => id.startsWith('file:') && isAtOrUnder(id.slice(5), path)).forEach(removeTab)
  }

  const artifactOfTab = id => artifacts.find(artifact => String(artifact.id) === id.slice(9))

  function tabTitle(id) {
    if (id === 'results') return 'Artifacts'
    if (id === 'settings') return 'Settings'
    if (id.startsWith('file:')) {
      // Two open files with one name read with their folder.
      const path = id.slice(5)
      const name = path.split('/').pop()
      const twin = filePaths.some(other => other !== path && other.split('/').pop() === name)
      const folder = path.includes('/') ? path.slice(0, path.lastIndexOf('/')) : ''
      return twin && folder ? `${name} · ${folder}` : name
    }
    if (id.startsWith('version:')) {
      return historyQuery.data?.pages.flatMap(page => page.versions).find(version => version.id === id.slice(8))?.title || 'Change'
    }
    if (id.startsWith('shared:')) {
      return memberShared.find(chat => String(chat.id) === id.slice(7))?.title || 'Shared chat'
    }
    if (id.startsWith('chat:')) {
      const chatId = id.slice(5)
      if (id !== activeTab && newChats.sessions.get(chatId)?.submitted) return 'Not sent yet'
      const row = chats.find(chat => String(chat.id) === chatId)
      return liveChatById?.get(chatId)?.title || row?.title || 'New chat'
    }
    return artifactOfTab(id)?.name || 'Artifact'
  }
  // A new chat here greets as a new Möbius chat does, under the project's own
  // mark and name, with its main result one tap away and its template's
  // starter prompts as suggestions.
  const mainArtifact = projectMainArtifact(project.template, artifacts)
  const landing = {
    mark: <ProjectIdentityIcon project={project} size={64} />,
    name: project.name,
    suggestions: (member ? [] : project.template?.actions || [])
      .map(action => ({ id: action.id, label: action.name, prompt: action.prompt })),
    primary: linkedApp ? { label: `Open ${linkedApp.name}`, onOpen: () => onOpenApp?.() }
      : mainArtifact ? { label: `Open ${mainArtifact.name || artifactTypeName(mainArtifact)}`, onOpen: () => openTab(`artifact:${mainArtifact.id}`) }
        : null,
  }
  // Nothing open yet: that greeting, before the project's chat arrives.
  const chatWaiting = (
    <ChatGreeting className="project-tabs__waiting">
      {canEdit && !startingChat && <button type="button" className="chat__empty-action" onClick={() => newChat()}>Start a chat</button>}
    </ChatGreeting>
  )

  // Untouched blanks stay out of the list, as in the Möbius sidebar: New chat
  // reopens them. A phone draws no tabs, so its list also holds each new chat
  // with a message still to be sent: there is no other way back to it.
  const listedChats = listedProjectChats(compact ? withUnsentChats(chats, newChats.sessions) : chats, liveChatById, pinnedChatIds)
  // Pinned chats have their own section, in the Möbius sidebar's order; an
  // archived one stays in the list, as there.
  const pinnedChats = pinnedInOrder(
    listedChats.filter(chat => pinnedChatIds?.has(String(chat.id)) && !chat.archived_at),
    liveChatById,
  )
  const unpinnedChats = listedChats.filter(chat => !pinnedChats.includes(chat))
  // My chats / Shared chats, as the Möbius sidebar's Recents / Archived. For a
  // member, My chats are their own and Shared chats those others shared (the
  // owner's included). For the owner, My chats are hers and Shared chats those
  // her members shared, which she reads in a tab of their own ('shared:<id>').
  const activeChatId = activeTab.startsWith('chat:') ? activeTab.slice(5)
    : activeTab.startsWith('shared:') ? activeTab.slice(7) : ''
  const sharedRows = member ? chats.filter(chat => !chat.mine) : memberShared
  const listState = query => (query.isLoading ? (
    <p className="project-nav__empty" role="status">Loading chats…</p>
  ) : query.isError ? (
    <div className="project-nav__empty" role="alert"><p>{member && query.error?.message ? query.error.message : 'Chats are unavailable.'}</p><Button size="sm" variant="outline" onClick={() => query.refetch()}>Try again</Button></div>
  ) : null)
  const sharedEmpty = <p className="project-nav__empty">{member ? 'Chats others share with the project appear here.' : 'Chats your members share with the project appear here.'}</p>
  // One still being created is only here yet: the shell can't open it.
  const openListedChat = fromDrawer(chat => (chat.creating ? openTab(`chat:${chat.id}`) : onOpenChat?.(chat)))
  const chatList = (rows, options) => (
    <ProjectChatList
      {...options}
      chats={rows}
      pinnedChatIds={pinnedChatIds}
      ownerInputChatIds={ownerInputChatIds}
      chatActions={projectChatActions}
      onShare={shareChat}
      activeChatId={activeChatId}
      onOpenChat={openListedChat}
      onError={setError}
    />
  )
  // Kept while empty: unpinning the last chat happens in this list's own menu,
  // which then hands focus to the chat's row below.
  const pinnedSection = !member && pinnedChatIds && (
    <section className="project-nav__chats" aria-labelledby={`project-pinned-${project.id}`} hidden={pinnedChats.length === 0}>
      <h2 id={`project-pinned-${project.id}`} className="drawer__label drawer__label--section">
        <Pin className="drawer__section-icon" width={16} height={16} aria-hidden="true" />
        <span>Pinned</span>
        <span className="drawer__section-count">{pinnedChats.length}</span>
      </h2>
      {chatList(pinnedChats)}
    </section>
  )
  // Chats members shared stay readable after the last of them has gone.
  const chatTabs = shared || memberShared.length > 0
  const shownChats = chatTabs ? chatsTab : 'mine'
  const chatsSection = (
    <section className="project-nav__chats" aria-label="Chats">
      <ProjectChatTabs
        id={`project-chats-${project.id}`}
        single={!chatTabs}
        tab={chatsTab}
        onTab={setChatsTab}
        extra={!member && shownChats === 'mine' && <button type="button" className="project-nav__chats-add" aria-label="Add an existing chat" title="Add an existing chat" onClick={openChatLinker}><Plus size={14} aria-hidden="true" /></button>}
      />
      <div id={`project-chats-${project.id}-panel`} {...(chatTabs ? { role: 'tabpanel', 'aria-labelledby': `project-chats-${project.id}-tab-${chatsTab}` } : {})}>
        {shownChats === 'mine' ? (
          <>
            {listState(chatsQuery) || (member ? (
              // A member's chats live on the owner's Möbius and open in their own tab.
              <GuestChatList
                projectId={project.id}
                chats={chats.filter(chat => chat.mine)}
                activeChatId={activeChatId}
                onOpenChat={openListedChat}
                onError={setError}
                empty={<p className="project-nav__empty">{canEdit ? `Ask your assistant about this project. Only you see your chats unless you share them. They’re kept on ${membership?.ownerName ? `${membership.ownerName}’s` : 'the owner’s'} Möbius.` : 'You can read the chats others share with the project.'}</p>}
              />
            ) : listedChats.length === 0 ? (
              <p className="project-nav__empty">Describe what you want to make in a new chat. It can work with all the files in this project.</p>
            ) : chatList(unpinnedChats, { byDate: true }))}
          </>
        ) : (
          listState(member ? chatsQuery : memberSharedQuery) || (
            <GuestChatList
              projectId={project.id}
              chats={sharedRows}
              activeChatId={activeChatId}
              onOpenChat={fromDrawer(chat => (member ? onOpenChat?.(chat) : openTab(`shared:${chat.id}`)))}
              onError={setError}
              empty={sharedEmpty}
            />
          )
        )}
      </div>
    </section>
  )

  // Back is a link named after where it goes, above the name of what it leaves.
  // It takes one step at a time: on a phone, where it is the project's bar,
  // from what is open to the project's list; in both, from Changes to Files to
  // the list, and from there out of the project, where the chevron alone stands
  // beside the project's name. What titles itself (a phone's Files and Settings)
  // is not named again.
  const inList = compact ? drawerOpen : filesIn
  const inChanges = inList && filesIn && filesView === 'changes'
  const filesBack = !compact && filesIn ? () => (inChanges ? setFilesView('files') : setFilesIn(false)) : null
  const step = stepBack || filesBack
  const backTo = !step ? 'Projects'
    : inChanges ? 'Files'
      : compact && !drawerOpen && activeTab === 'settings' && settingsSection ? 'Settings'
        : project.name
  const filesTitle = filesView === 'changes' ? 'Changes' : 'Files'
  const filesAside = <div ref={setFilesAsideNode} className="project-nav__aside" />
  const named = ['chat:', 'shared:', 'artifact:', 'file:', 'version:'].some(kind => activeTab.startsWith(kind))
  const title = renaming && !member ? renameForm
    : compact && step ? named && !drawerOpen && <strong>{tabTitle(activeTab)}</strong>
      : !compact && filesIn ? <strong>{filesTitle}</strong>
        : compact || member ? <strong>{project.name}</strong> : (
          <button type="button" className="project-nav__title" title="Rename project" aria-label={`Rename ${project.name}`} onClick={() => { setRenameValue(project.name); setRenaming(true) }}>{project.name}</button>
        )
  const header = (
    <>
      {/* A name being typed keeps its place, beside the chevron alone. */}
      <BackTitle to={backTo} named={!!step && title !== renameForm} onBack={step || onBack}>{title}</BackTitle>
      {!compact && filesIn && filesAside}
      <button type="button" className="project-nav__icon" aria-label="Search file names and text (Ctrl+P)" title="Search file names and text (Ctrl+P)" onClick={openQuickOpen}><Search size={compact ? 20 : 18} aria-hidden="true" /></button>
    </>
  )

  const projectNav = (
    <ProjectNav
      project={project}
      header={compact ? null : header}
      // Settings sits where the Möbius sidebar keeps it: the bottom row. It is
      // never highlighted; only assistive tech hears that it is the open page.
      footer={(
        <button type="button" className="drawer__item drawer__item--settings project-nav__settings" aria-label="Project settings" aria-current={activeTab === 'settings' ? 'page' : undefined} onClick={() => openSettings()}>
          <span className="drawer__item-icon" aria-hidden="true"><SettingsNavIcon /></span>
          <span className="drawer__item-text">Settings</span>
        </button>
      )}
      items={[
        // An action, never a place: like the Möbius sidebar's, never highlighted.
        canEdit && { id: 'new', className: 'drawer__item--new', label: 'New chat', Icon: NewChatNavIcon, onClick: () => newChat() },
        // Files steps the sidebar into the project's file tree.
        { id: 'files', className: 'drawer__item--projects', label: 'Files', Icon: FileText, end: changedFiles ? `${changedFiles} changed` : null, onClick: () => { setFilesView('files'); setFilesIn(true) } },
      ].filter(Boolean)}
      artifacts={(
        <ProjectArtifactRows
          artifacts={linkedApp ? [{ id: LINKED_APP_ROW, name: linkedApp.name, builder: 'app', app: linkedApp }, ...artifacts] : artifacts}
          template={project.template}
          activeId={activeTab.startsWith('artifact:') ? activeTab.slice(9) : ''}
          onOpen={artifactId => (artifactId === LINKED_APP_ROW ? onOpenApp?.() : openFromDrawer(`artifact:${artifactId}`))}
          pageOpen={activeTab === 'results'}
          onOpenAll={() => openFromDrawer('results')}
        />
      )}
      pinned={pinnedSection}
      groups={[
        {
          id: 'starters',
          title: 'Start a chat',
          items: (member ? [] : project.template?.actions || []).map(action => ({
            id: `starter:${action.id}`,
            label: action.name,
            onClick: () => newChat({ title: action.name, prompt: action.prompt }),
          })),
        },
      ]}
      chats={chatsSection}
      sub={filesView === 'changes' ? {
        title: filesTitle,
        aside: filesAside,
        content: <div ref={setFilesNode} className="project-nav__files" />,
      } : {
        title: filesTitle,
        aside: filesAside,
        note: fileCap ? `This project has more than ${fileCap.toLocaleString()} files, more than Möbius follows while it’s shared. Files that agents add or change may not reach everyone. Move what the project doesn’t need out of it, or list it in .gitignore.` : null,
        items: recorded || changedFiles ? [{ id: 'changes', label: 'Changes', Icon: GitBranch, end: <>{changedFiles || null}<ChevronRight size={14} aria-hidden="true" /></>, onClick: () => setFilesView('changes') }] : [],
        content: <div ref={setFilesNode} className="project-nav__files" />,
      }}
      inside={filesIn}
      overlay={compact ? { open: drawerOpen } : null}
    />
  )

  return (
    <section ref={setWorkspaceEl} className={`project-workspace${compact ? ' project-workspace--compact' : ''}`} aria-label={`${project.name} project`}>
      {compact && (
        <div className="project-workspace__bar">
          {header}
        </div>
      )}

      <div className="project-workspace__frame">
        {!compact && projectNav}
        <div className="project-workspace__page" inert={(compact && drawerOpen) || undefined}>
          {!compact && tabs.length > 0 && (
            <div className="shell__tabstrip project-tabs__strip" role="tablist" aria-label="Project tabs" onKeyDown={event => stripKeyDown(event, tabs, closeTab)} onWheel={scrollStripWheel}>
              {tabs.map(id => (
                <PaneTab
                  key={id}
                  tab={{ kind: id.startsWith('chat:') || id.startsWith('shared:') ? 'chat' : id.startsWith('artifact:') ? 'artifact' : id.startsWith('file:') ? 'file' : 'page', id }}
                  label={id.startsWith('file:') && unsavedFiles.has(id.slice(5)) ? `${tabTitle(id)} •` : tabTitle(id)}
                  artifact={id.startsWith('artifact:') ? artifactOfTab(id) : null}
                  template={project.template}
                  active={id === activeTab}
                  role="tab"
                  tabIndex={id === activeTab ? 0 : -1}
                  onActivate={() => openTab(id)}
                  onClose={() => closeTab(id)}
                />
              ))}
            </div>
          )}
          {isAppProject && !linkedApp && !member && <p className="project-source-notice">The linked app is unavailable. Source files are preserved; updating is unavailable.</p>}
          {error && <p className="projects-error" role="alert">{error}</p>}
          {canEdit && <ProjectClashes projectId={project.id} />}

          <ChatLandingContext.Provider value={landing}>
          <div className="project-tabs__body">
            {!activeTab && chatWaiting}
            {activeTab === 'results' && (
              <div className="project-workspace__results">
                <h2 className="settings-subhead__title">Artifacts</h2>
                <ProjectArtifacts
                  projectId={project.id}
                  template={project.template}
                  linkedApp={linkedApp}
                  onOpenApp={onOpenApp}
                  canBuild={canEdit}
                  compact={compact}
                  onOpen={artifactId => openTab(`artifact:${artifactId}`)}
                  onEditSource={path => { openTab(`file:${path}`); setRequestedFile({ path, key: Date.now() }) }}
                />
              </div>
            )}
            {/* Settings keeps the page and the text in it across tab switches. */}
            {tabs.includes('settings') && wasShown('settings') && (
              <div className="project-tabs__panel" hidden={activeTab !== 'settings'}>
                <ProjectSettings
                  project={project}
                  shown={activeTab === 'settings'}
                  section={settingsSection}
                  onSection={setSettingsSection}
                  canShare={!member}
                  membership={membership}
                  onRename={onRename}
                  onDelete={onDelete}
                  onLeave={onLeave}
                  onOpenChat={onOpenChat}
                  onDiscussNote={canEdit ? note => newChat({ prompt: `About the project note “${note.title}” (${note.path}): ` }) : null}
                />
              </div>
            )}
            {/* The open file tabs share one Finder; its tree is in the
                sidebar while Files is stepped in. */}
            {(filesIn || activeFile || filePaths.length > 0) && (
              <div className="project-workspace__view" hidden={!activeFile}>
                <div className="project-workspace__files">
                  <ProjectFinder
                    projectId={project.id}
                    projectName={project.name}
                    artifactTypes={project.template?.artifact_types}
                    fileSource={fileSource}
                    onBuildFile={canEdit ? buildFileAsArtifact : undefined}
                    excludedBuilders={isAppProject ? ['app'] : []}
                    sourceDescription={!isAppProject ? undefined : member
                      ? 'These are the app’s linked files. Save your edits for the owner to build and update.'
                      : 'Open app to use the running version. Save edits here, then Build & update app when ready.'}
                    onSourceChanged={isAppProject || !canEdit || hostRebuildsResults(project, { member }) ? undefined : rebuildRegisteredArtifacts}
                    requestedFile={requestedFile}
                    onRequestedFileHandled={() => setRequestedFile(null)}
                    onOpenGit={member ? undefined : () => openSettings('version-control')}
                    file={activeFile}
                    discardTypingRef={discardTypingRef}
                    openFiles={filePaths}
                    onOpenFile={path => { setDrawerOpen(false); openTab(`file:${path}`) }}
                    explorerNode={filesNode}
                    explorerAsideNode={filesAsideNode}
                    onFilesMoved={moveFileTabs}
                    onFilesRemoved={closeFileTabs}
                    onUnsavedChange={setUnsavedFiles}
                    explorerView={filesView}
                    versions={versioned ? (
                      <ProjectVersionList
                        history={historyQuery}
                        working={listedChats.filter(chat => chat.running && (!member || chat.mine))}
                        activeId={activeVersion}
                        showFiles={!compact}
                        undo={versionUndo}
                        canUndo={canEdit}
                        onOpen={openVersion}
                      />
                    ) : null}
                  />
                </div>
              </div>
            )}
            {activeVersion && (
              <div className="project-tabs__panel">
                <ProjectVersionView
                  key={activeVersion}
                  projectId={project.id}
                  versionId={activeVersion}
                  history={historyQuery}
                  undo={versionUndo}
                  canUndo={canEdit}
                  jump={versionJump}
                  onOpenFile={path => openTab(`file:${path}`)}
                />
              </div>
            )}
            {/* Chats and results keep their state across tab switches; an
                off-screen project releases a running result, and so does a
                phone's list, which is in front of it. */}
            {/* A chat a member shared: the owner reads it, never writes in it. */}
            {tabs.filter(id => id.startsWith('shared:') && wasShown(id)).map(id => {
              const chat = memberShared.find(row => String(row.id) === id.slice(7))
              return (
                <div key={id} className="project-tabs__panel" hidden={id !== activeTab}>
                  {chat && <div className="remote-project-chat"><GuestChatPane projectId={project.id} chat={chat} canWrite={false} owner onError={setError} /></div>}
                </div>
              )
            })}
            {tabs.filter(id => id.startsWith('chat:') && wasShown(id)).map(id => (
              <div key={id} className="project-tabs__panel" hidden={id !== activeTab}>
                {renderChat?.(id.slice(5), { active: id === activeTab, newChat: newChats.sessions.get(id.slice(5)) || null })}
              </div>
            ))}
            {tabs.filter(id => id.startsWith('artifact:') && wasShown(id)).map(id => (
              <div key={id} className="project-tabs__panel" hidden={id !== activeTab}>
                {visible && !(compact && drawerOpen) && (
                  <ArtifactWorkspace
                    projectId={project.id}
                    project={project}
                    artifactId={id.slice(9)}
                    onOpenApp={() => onOpenApp?.()}
                    readOnly={!canEdit}
                    allowOpenInNewTab={allowOpenInNewTab}
                  />
                )}
              </div>
            ))}
          </div>
          </ChatLandingContext.Provider>
        </div>
      </div>
      {compact && projectNav}
      {/* The finder's history entry goes first, so the file's screen takes
          its place rather than sitting above it. */}
      {!member && linkingChat && <ProjectChatLinker projectId={project.id} projectName={project.name} onClose={closeChatLinker} />}
      {quickOpen && <ProjectQuickOpen source={searchSource} projectName={project.name} onOpen={path => { closeQuickOpen(); showTab(`file:${path}`) }} onClose={closeQuickOpen} />}
    </section>
  )
}
