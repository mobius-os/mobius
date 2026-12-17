import { useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react'
import { useQuery, useQueryClient } from '@tanstack/react-query'
// Lucide's per-file icons load with the project screen; an SDK icon would join
// the shared Icon chunk every first paint downloads.
import ChevronLeft from 'lucide-react/dist/esm/icons/chevron-left.mjs'
import FileText from 'lucide-react/dist/esm/icons/file-text.mjs'
import History from 'lucide-react/dist/esm/icons/history.mjs'
import Menu from 'lucide-react/dist/esm/icons/menu.mjs'
import Plus from 'lucide-react/dist/esm/icons/plus.mjs'
import { api, jsonOrThrow } from '../../api/client.js'
import { useHistoryDismiss } from '../../hooks/useHistoryDismiss.jsx'
import { projectQueries } from '../../hooks/queries.js'
import { NewChatNavIcon, SettingsNavIcon } from '../navigationIcons.js'
import { buildProjectFileArtifact } from '../../lib/projectArtifacts.js'
import { hostRebuildsResults, queueArtifactBuildsAfterSourceChange } from '../../lib/projectArtifactViews.js'
import { liveProjectChat, projectChatActionsFor } from '../../lib/projectChats.js'
import { guestChatsQuery, memberChatsQuery } from '../../lib/projectGuestChats.js'
import { GuestChatList, GuestChatPane, ProjectChatTabs } from './GuestChats.jsx'
import { memberFileSource, roleAllows } from '../../lib/projectMembership.js'
import { linkedProjectAppId } from '../../lib/appSourceProject.js'
import { isAtOrUnder, movedPath } from '../../lib/projectFinderNav.js'
import { gitChangeCount } from '../../lib/projectGit.js'
import { historyViewer, whoName } from '../../lib/projectHistory.js'
import { ChangesCount } from './ProjectChangeDiff.jsx'
import ProjectArtifacts, { projectArtifactsQuery } from './ProjectArtifacts.jsx'
import ArtifactWorkspace from './ArtifactWorkspace.jsx'
import { PaneTab, scrollStripWheel, stripKeyDown } from '../Shell/PaneStrip.jsx'
import ProjectArtifactRows from './ProjectArtifactRows.jsx'
import ProjectChatList from './ProjectChatList.jsx'
import ProjectChatLinker from './ProjectChatLinker.jsx'
import ProjectFinder from './ProjectFinder.jsx'
import { ProjectQuickOpen } from './ProjectSearch.jsx'
import ProjectNav from './ProjectNav.jsx'
import ProjectSettings, { dismissSettingsFromHistory } from './ProjectSettings.jsx'
import ProjectClashes from './ProjectClashes.jsx'
import {
  HistoryChange, HistoryList, historyChangeQuery, useHistoryFollowsChanges,
} from './ProjectHistory.jsx'
import './Projects.css'
import { confirmDialog } from '../../lib/confirmDialog.js'

// Below this width the project's sidebar becomes a drawer behind a menu button.
const COMPACT_WIDTH = 520
// An App project's own app leads its results in the sidebar; it opens the app.
const LINKED_APP_ROW = 'linked-app'

// A project in front is its own workspace: its sidebar, drawn like the Möbius
// sidebar (New chat, Files, its results, its starter prompts, then its chats;
// Settings, with Share and Activity, sits beside its name), beside its own
// strip of tabs. Its chats, its results, its files and the Results page all
// open as those tabs, so the project covers the Möbius tab strips while it is
// in front (Shell.jsx).
// Files steps the sidebar into the project's file tree.
//
// History is a step below Files: the project's changes, or one file's (from
// its ••• menu); the change opened from it is the 'history' tab.
//
// Tab ids: 'results', 'history', 'chat:<id>', 'artifact:<id>', 'file:<path>'.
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
  onCreateChat,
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
  // (chatId, { active }) => the shell's chat view for one of this project's chats.
  renderChat,
  // { tab, key }: the shell asking this project to show one of its tabs.
  requestedTab = null,
  visible = true,
  // The project is the focused view, covering the content area (Shell.jsx).
  inFront = false,
  onBack,
  // What Back says (ProjectNav `allProjectsLabel`).
  backLabel,
  entryFile,
  onEntryFileHandled,
  startRenaming = false,
  onRename,
  onRenameEnd,
  membership = null,
  onDelete,
}) {
  const member = membership != null
  const canEdit = !member || roleAllows(membership.role, 'editor')
  const isAppProject = !!(linkedApp || linkedProjectAppId(project))
  const [error, setError] = useState('')
  const [renaming, setRenaming] = useState(false)
  const [renameValue, setRenameValue] = useState(project.name)
  const [renameBusy, setRenameBusy] = useState(false)
  const [creatingChat, setCreatingChat] = useState(false)
  // The settings window's open section (general, people, version-control,
  // activity), or null.
  const [settingsSection, setSettingsSection] = useState(null)
  // The project finder (Ctrl+P): file names and text inside files.
  const [quickOpen, setQuickOpen] = useState(false)
  // Filing one of the owner's existing chats under this project.
  const [linkingChat, setLinkingChat] = useState(false)
  // Back closes the settings window, but never past unsaved Knowledge text:
  // the window puts its history entry back and asks first (settingsLeaveRef).
  const settingsLeaveRef = useRef(null)
  const settingsHistory = useHistoryDismiss(() => void dismissSettingsFromHistory(settingsLeaveRef.current, {
    closeNow: () => setSettingsSection(null),
    keepOpen: () => settingsHistory.open(),
    closeAfterDiscard: () => settingsHistory.close(),
  }))
  const openSettings = section => { if (!settingsSection) settingsHistory.open(); setSettingsSection(section) }
  const [requestedFile, setRequestedFile] = useState(null)
  // The project's own tabs, in strip order, and the one in front.
  // A project the shell opens for a chat, result or file starts on that tab.
  const firstTab = requestedTab?.tab || (entryFile?.path ? `file:${entryFile.path}` : '')
  const [tabs, setTabs] = useState(() => (firstTab ? [firstTab] : []))
  const [activeTab, setActiveTab] = useState(firstTab)
  const tabsRef = useRef(tabs)
  tabsRef.current = tabs
  const [drawerOpen, setDrawerOpen] = useState(false)
  // Files, one level into the sidebar: its tree draws into `filesNode`.
  const [filesIn, setFilesIn] = useState(false)
  // Which level of Files: the tree, (from its count) the project's changes,
  // or its History.
  const [filesView, setFilesView] = useState('files')
  // History: the file it is narrowed to, and the change open in its tab.
  const [historyPath, setHistoryPath] = useState(null)
  const [historyEntry, setHistoryEntry] = useState(null)
  const [filesNode, setFilesNode] = useState(null)
  const [unsavedFiles, setUnsavedFiles] = useState(() => new Set())
  const unsavedRef = useRef(unsavedFiles)
  unsavedRef.current = unsavedFiles
  const [workspaceEl, setWorkspaceEl] = useState(null)
  const compact = useNarrowerThan(workspaceEl, COMPACT_WIDTH)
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
    () => (member ? memberFileSource(project.id, membership.role) : undefined),
    [member, project.id, membership?.role],
  )
  // What the finder reads: the member's source, or the project's own files.
  const searchSource = useMemo(() => fileSource || {
    filesKey: nextPath => ['projects', 'files', project.id, nextPath],
    files: (nextPath, options) => api.projects.files(project.id, nextPath, options),
    readFile: (nextPath, options) => api.projects.readFile(project.id, nextPath, options),
  }, [fileSource, project.id])
  // Ctrl+P (⌘P) opens the finder while this project is in front.
  useEffect(() => {
    if (!visible) return undefined
    const onKey = event => {
      if (!(event.metaKey || event.ctrlKey) || event.shiftKey || event.altKey || event.key.toLowerCase() !== 'p') return
      event.preventDefault()
      setQuickOpen(true)
    }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [visible])
  // The same status the Finder reads (one shared query): its changed files.
  const gitStatusQuery = useQuery({
    queryKey: ['projects', 'git', project.id, 'status'],
    queryFn: async ({ signal }) => jsonOrThrow(await api.projects.gitStatus(project.id, { signal }), 'Changes failed:'),
    staleTime: 5_000,
  })
  const changedFiles = gitChangeCount(gitStatusQuery.data)
  const historyShown = (filesIn && filesView === 'history') || tabs.includes('history')
  useHistoryFollowsChanges(project.id, historyShown)
  const collaborationQuery = useQuery({
    queryKey: ['projects', 'collaboration', project.id],
    queryFn: async () => jsonOrThrow(
      await api.projects.collaboration(project.id), 'Project access failed:',
    ),
    // History names the project's people, and says "You" for the owner.
    enabled: Boolean(chatActions?.onRemoveFromProject) || (!member && historyShown),
  })
  const projectChatActions = projectChatActionsFor(chatActions, collaborationQuery.data)
  // Who is looking, for History's "You" and "Your agent".
  const historyMembers = member ? membership.members : collaborationQuery.data?.members
  const viewer = useMemo(() => historyViewer(historyMembers, { member }), [historyMembers, member])
  const openedChange = useQuery(historyChangeQuery(project.id, activeTab === 'history' ? historyEntry : null))

  useEffect(() => {
    setError('')
    setRenaming(false)
    setLinkingChat(false)
    setRequestedFile(null)
    setDrawerOpen(false)
    setFilesIn(false)
    setHistoryPath(null)
    setHistoryEntry(null)
  }, [project.id])
  // A file the shell asks to open (a project opened on its main file) opens as
  // its tab, and so does a chat or result it asks for.
  useEffect(() => {
    if (!entryFile?.path) return
    openTab(`file:${entryFile.path}`)
    onEntryFileHandled?.()
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [entryFile?.key, entryFile?.path])
  // eslint-disable-next-line react-hooks/exhaustive-deps
  useEffect(() => { if (requestedTab?.tab) openTab(requestedTab.tab) }, [requestedTab?.key])
  // A result that was deleted closes its tab.
  const artifactIdsKey = artifactsQuery.isSuccess ? artifacts.map(row => String(row.id)).join('\n') : null
  useEffect(() => {
    if (artifactIdsKey == null) return
    const known = new Set(artifactIdsKey ? artifactIdsKey.split('\n') : [])
    tabs.filter(id => id.startsWith('artifact:') && !known.has(id.slice(9))).forEach(removeTab)
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [artifactIdsKey])
  // A chat that leaves the project (deleted, removed) closes its tab.
  const chatIdsKey = chatsQuery.isSuccess ? chats.map(row => String(row.id)).join('\n') : null
  useEffect(() => {
    if (chatIdsKey == null) return
    const known = new Set(chatIdsKey.split('\n'))
    const gone = tabs.filter(id => id.startsWith('chat:') && !known.has(id.slice(5)))
    gone.forEach(removeTab)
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
  // focuses it, and the chat opens here without moving focus.
  const openedOnChatRef = useRef(false)
  useEffect(() => { openedOnChatRef.current = false }, [project.id])
  useEffect(() => {
    if (!inFront || openedOnChatRef.current || tabs.length || entryFile || requestedTab) return
    openedOnChatRef.current = true
    void withChatCreation(async () => {
      const chat = await onStartChat?.()
      // Something the owner opened meanwhile stays in front.
      if (chat?.id != null && !tabsRef.current.length) openTab(`chat:${chat.id}`)
    })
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
  useEffect(() => { if (!compact) setDrawerOpen(false) }, [compact])

  useEffect(() => {
    if (!renaming) setRenameValue(project.name)
  }, [project.name, renaming])

  useEffect(() => {
    if (!startRenaming) return
    setRenameValue(project.name)
    setRenaming(true)
    const frame = requestAnimationFrame(() => renameInputRef.current?.select())
    return () => cancelAnimationFrame(frame)
  }, [project.id, project.name, startRenaming])

  function openTab(id) {
    setTabs(current => (current.includes(id) ? current : [...current, id]))
    setActiveTab(id)
  }
  // Typing saves itself a moment after each pause, so a file closed mid-edit
  // waits briefly for that save; only one that still can't save asks.
  async function closeTab(id) {
    const path = id.startsWith('file:') ? id.slice(5) : null
    if (path && unsavedRef.current.has(path)) {
      for (let waited = 0; waited < 3000 && unsavedRef.current.has(path); waited += 150) {
        await new Promise(resolve => setTimeout(resolve, 150))
      }
      if (unsavedRef.current.has(path) && !(await confirmDialog({
        title: `“${path.split('/').pop()}” hasn’t saved its last edit`,
        message: 'Close it anyway? That last edit will be lost.',
        confirmLabel: 'Close without saving', tone: 'danger',
      }))) return
    }
    removeTab(id)
  }

  function removeTab(id) {
    setTabs(current => {
      const index = current.indexOf(id)
      if (index < 0) return current
      const next = current.filter(tab => tab !== id)
      setActiveTab(active => (active === id ? (next[index] || next[index - 1] || '') : active))
      return next
    })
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

  function createChat(options) {
    return withChatCreation(() => onCreateChat?.(options))
  }

  async function withChatCreation(action) {
    if (creatingChat) return
    setCreatingChat(true)
    setError('')
    try {
      await action()
    } catch (cause) {
      setError(cause?.message || 'Could not create a project chat.')
    } finally {
      setCreatingChat(false)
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

  // A row that opens something leaves a phone's drawer.
  const fromDrawer = action => (...args) => { setDrawerOpen(false); return action(...args) }
  const openFromDrawer = fromDrawer(openTab)
  // History, one step below Files: the project's changes, or one file's.
  function openHistory(path = null) {
    setHistoryPath(path)
    setFilesView('history')
    setFilesIn(true)
  }
  function openChange(entryId) {
    setHistoryEntry(entryId)
    openFromDrawer('history')
  }
  const renameForm = (
    <form className="project-workspace__rename" onSubmit={event => { event.preventDefault(); renameInputRef.current?.blur() }}>
      <input
        ref={renameInputRef}
        value={renameValue}
        maxLength={256}
        aria-label="Project name"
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
  const renameButton = className => (
    <button
      type="button"
      className={className}
      title="Rename project"
      aria-label={`Rename ${project.name}`}
      onClick={() => { setDrawerOpen(false); setRenameValue(project.name); setRenaming(true) }}
    >
      {project.name}
    </button>
  )
  // A member's project is the owner's to rename: its name alone, as the
  // owner's reads.
  const memberTitle = className => <span className={className}>{project.name}</span>

  // A moved file or folder takes its open tabs along; a deleted one closes them.
  function moveFileTabs(from, to) {
    const moved = id => (id.startsWith('file:') ? `file:${movedPath(id.slice(5), from, to)}` : id)
    setTabs(current => current.map(moved))
    setActiveTab(moved)
  }
  function closeFileTabs(path) {
    tabs.filter(id => id.startsWith('file:') && isAtOrUnder(id.slice(5), path)).forEach(removeTab)
  }
  const filePaths = tabs.filter(id => id.startsWith('file:')).map(id => id.slice(5))
  const activeFile = activeTab.startsWith('file:') ? activeTab.slice(5) : null

  function tabTitle(id) {
    if (id === 'results') return 'Artifacts'
    if (id === 'history') return 'History'
    if (id.startsWith('file:')) {
      // Two open files with one name read with their folder.
      const path = id.slice(5)
      const name = path.split('/').pop()
      const twin = filePaths.some(other => other !== path && other.split('/').pop() === name)
      const folder = path.includes('/') ? path.slice(0, path.lastIndexOf('/')) : ''
      return twin && folder ? `${name} · ${folder}` : name
    }
    if (id.startsWith('shared:')) {
      return memberShared.find(chat => String(chat.id) === id.slice(7))?.title || 'Shared chat'
    }
    if (id.startsWith('chat:')) {
      const chatId = id.slice(5)
      const row = chats.find(chat => String(chat.id) === chatId)
      return liveChatById?.get(chatId)?.title || row?.title || 'New chat'
    }
    return artifacts.find(artifact => String(artifact.id) === id.slice(9))?.name || 'Artifact'
  }
  // Nothing open: the same empty state a new Möbius chat shows.
  const chatWaiting = (
    <div className="chat chat--empty project-tabs__waiting">
      <div className="chat__empty-wrap">
        <div className="chat__empty">
          <p className="chat__empty-title">What’s on your mind?</p>
          {canEdit && <button type="button" className="chat__empty-action" disabled={creatingChat} onClick={() => void createChat()}>{creatingChat ? 'Starting…' : 'Start a chat'}</button>}
        </div>
      </div>
    </div>
  )

  // Untouched blanks stay out of the list, as in the Möbius sidebar: New chat
  // reopens them.
  const listedChats = chats
    .map(row => liveProjectChat(row, liveChatById?.get(String(row.id))))
    .filter(chat => chat.has_messages || chat.running || pinnedChatIds?.has(String(chat.id)))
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
    <div className="project-nav__empty" role="alert"><p>{member && query.error?.message ? query.error.message : 'Chats are unavailable.'}</p><button type="button" onClick={() => query.refetch()}>Try again</button></div>
  ) : null)
  const sharedEmpty = <p className="project-nav__empty">{member ? 'Chats others share with the project appear here.' : 'Chats your members share with the project appear here.'}</p>
  const chatsSection = (
    <section className="project-nav__chats" aria-label="Chats">
      <ProjectChatTabs
        id={`project-chats-${project.id}`}
        tab={chatsTab}
        onTab={setChatsTab}
        extra={!member && chatsTab === 'mine' && !linkingChat && <button type="button" className="project-nav__chats-add" aria-label="Add an existing chat" title="Add an existing chat" onClick={() => setLinkingChat(true)}><Plus size={14} aria-hidden="true" /></button>}
      />
      <div id={`project-chats-${project.id}-panel`} role="tabpanel" aria-labelledby={`project-chats-${project.id}-tab-${chatsTab}`}>
        {chatsTab === 'mine' ? (
          <>
            {!member && linkingChat && <ProjectChatLinker projectId={project.id} onClose={() => setLinkingChat(false)} />}
            {listState(chatsQuery) || (member ? (
              // A member's chats live on the owner's Möbius and open in their own tab.
              <GuestChatList
                projectId={project.id}
                chats={chats.filter(chat => chat.mine)}
                activeChatId={activeChatId}
                onOpenChat={fromDrawer(chat => onOpenChat?.(chat))}
                onError={setError}
                empty={<p className="project-nav__empty">{canEdit ? 'Ask your assistant about this project. Your chats are yours unless you share them.' : 'You can read the chats others share with the project.'}</p>}
              />
            ) : listedChats.length === 0 ? (
              <p className="project-nav__empty">Describe what you want to make in a new chat. It can work with all the files in this project.</p>
            ) : (
              <ProjectChatList
                chats={listedChats}
                pinnedChatIds={pinnedChatIds}
                ownerInputChatIds={ownerInputChatIds}
                chatActions={projectChatActions}
                onShare={shareChat}
                activeChatId={activeChatId}
                onOpenChat={fromDrawer(chat => onOpenChat?.(chat))}
                onError={setError}
              />
            ))}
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

  const projectNav = (
    <ProjectNav
      project={project}
      title={member ? memberTitle('project-nav__title') : !compact && renaming ? renameForm : compact ? <span className="project-nav__title">{project.name}</span> : renameButton('project-nav__title')}
      onAllProjects={onBack ? fromDrawer(onBack) : null}
      allProjectsLabel={backLabel}
      // Settings sits where the Möbius sidebar keeps it: the bottom row.
      footer={(
        <button type="button" className="drawer__item drawer__item--settings project-nav__settings" aria-label="Project settings" aria-haspopup="dialog" onClick={fromDrawer(() => openSettings(member ? 'knowledge' : 'general'))}>
          <span className="drawer__item-icon" aria-hidden="true"><SettingsNavIcon /></span>
          <span className="drawer__item-text">Settings</span>
        </button>
      )}
      items={[
        // An action, never a place: like the Möbius sidebar's, never highlighted.
        canEdit && { id: 'new', className: 'drawer__item--new', label: creatingChat ? 'Creating chat…' : 'New chat', Icon: NewChatNavIcon, disabled: creatingChat, onClick: fromDrawer(() => void createChat()) },
        // Files steps the sidebar into the project's file tree.
        { id: 'files', className: 'drawer__item--projects', label: 'Files', Icon: FileText, end: changedFiles ? `${changedFiles} changed` : null, onClick: () => { setFilesView('files'); setFilesIn(true) } },
      ].filter(Boolean)}
      artifacts={(
        <ProjectArtifactRows
          artifacts={linkedApp ? [{ id: LINKED_APP_ROW, name: linkedApp.name, builder: 'app', app: linkedApp }, ...artifacts] : artifacts}
          activeId={activeTab.startsWith('artifact:') ? activeTab.slice(9) : ''}
          onOpen={fromDrawer(artifactId => (artifactId === LINKED_APP_ROW ? onOpenApp?.() : openTab(`artifact:${artifactId}`)))}
          pageOpen={activeTab === 'results'}
          onOpenAll={() => openFromDrawer('results')}
        />
      )}
      groups={[
        {
          id: 'starters',
          title: 'Start a chat',
          items: (member ? [] : project.template?.actions || []).map(action => ({
            id: `starter:${action.id}`,
            label: action.name,
            disabled: creatingChat,
            onClick: fromDrawer(() => void createChat({ title: action.name, prompt: action.prompt })),
          })),
        },
      ]}
      chats={chatsSection}
      sub={filesView === 'history' ? {
        title: 'History',
        backLabel: 'Files',
        onBack: () => setFilesView('files'),
        content: (
          <HistoryList
            projectId={project.id}
            path={historyPath}
            viewer={viewer}
            selectedId={activeTab === 'history' ? historyEntry : null}
            onOpen={openChange}
            onShowAll={() => setHistoryPath(null)}
          />
        ),
      } : filesView === 'changes' ? {
        title: 'Changes',
        backLabel: 'Files',
        onBack: () => setFilesView('files'),
        content: <div ref={setFilesNode} className="project-nav__files" />,
      } : {
        title: 'Files',
        // Files names its changes beside the title; they open Changes.
        aside: <ChangesCount count={changedFiles} onClick={() => setFilesView('changes')} />,
        onBack: () => setFilesIn(false),
        content: <div ref={setFilesNode} className="project-nav__files" />,
        // History sits at the bottom of Files.
        footer: (
          <button type="button" className="drawer__item project-nav__row" onClick={() => openHistory()}>
            <span className="drawer__item-icon" aria-hidden="true"><History width="1em" height="1em" className="navigation-action-icon" /></span>
            <span className="drawer__item-text">History</span>
          </button>
        ),
      }}
      inside={filesIn}
      overlay={compact ? { open: drawerOpen, onClose: () => setDrawerOpen(false) } : null}
    />
  )

  return (
    <section ref={setWorkspaceEl} className={`project-workspace${compact ? ' project-workspace--compact' : ''}`} aria-label={`${project.name} project`}>
      {compact && (
        <div className="project-workspace__bar">
          {activeTab === 'history' ? (
            // An opened change is a step in from History: back is History.
            <button type="button" className="project-workspace__menu" aria-label="Back to History" onClick={() => { setFilesView('history'); setFilesIn(true); setDrawerOpen(true) }}>
              <ChevronLeft width={22} height={22} aria-hidden="true" />
            </button>
          ) : (
            <button type="button" className="project-workspace__menu" aria-label="Project menu" aria-expanded={drawerOpen} onClick={() => setDrawerOpen(true)}>
              <Menu width={20} height={20} aria-hidden="true" />
            </button>
          )}
          <div className="project-workspace__identity">
            {renaming && !member ? renameForm
              : activeTab === 'history' ? <span className="project-workspace__title">{openedChange.data ? whoName(openedChange.data, viewer) : 'History'}</span>
              : activeTab.startsWith('chat:') || activeTab.startsWith('shared:') || activeTab.startsWith('artifact:') || activeTab.startsWith('file:') ? <span className="project-workspace__title">{tabTitle(activeTab)}</span>
                : member ? memberTitle('project-workspace__title') : renameButton('project-workspace__title')}
          </div>
        </div>
      )}

      <div className="project-workspace__frame">
        {!compact && projectNav}
        <div className="project-workspace__page">
          {!compact && tabs.length > 0 && (
            <div className="shell__tabstrip project-tabs__strip" role="tablist" aria-label="Project tabs" onKeyDown={event => stripKeyDown(event, tabs, closeTab)} onWheel={scrollStripWheel}>
              {tabs.map(id => (
                <PaneTab
                  key={id}
                  tab={{ kind: id.startsWith('chat:') || id.startsWith('shared:') ? 'chat' : id.startsWith('artifact:') ? 'artifact' : id.startsWith('file:') ? 'file' : 'page', id }}
                  label={id.startsWith('file:') && unsavedFiles.has(id.slice(5)) ? `${tabTitle(id)} •` : tabTitle(id)}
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

          <div className="project-tabs__body">
            {!activeTab && chatWaiting}
            {activeTab === 'results' && (
              <div className="project-workspace__results">
                <h2>Artifacts</h2>
                <ProjectArtifacts
                  projectId={project.id}
                  linkedApp={linkedApp}
                  onOpenApp={onOpenApp}
                  canBuild={canEdit}
                  onOpen={artifactId => openTab(`artifact:${artifactId}`)}
                  onEditSource={path => { openTab(`file:${path}`); setRequestedFile({ path, key: Date.now() }) }}
                />
              </div>
            )}
            {activeTab === 'history' && historyEntry != null && (
              <div className="project-workspace__view">
                <HistoryChange
                  projectId={project.id}
                  entryId={historyEntry}
                  viewer={viewer}
                  canEdit={canEdit}
                  compact={compact}
                  // The undo is a change of its own, opened in its place; the
                  // list stays on the file only if the undo touched it.
                  onUndone={({ entryId, paths }) => {
                    if (entryId != null) setHistoryEntry(entryId)
                    if (historyPath && !paths.includes(historyPath)) setHistoryPath(null)
                  }}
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
                    openFiles={filePaths}
                    onOpenFile={path => { setDrawerOpen(false); openTab(`file:${path}`) }}
                    explorerNode={filesNode}
                    onFilesMoved={moveFileTabs}
                    onFilesRemoved={closeFileTabs}
                    onUnsavedChange={setUnsavedFiles}
                    onSearch={() => setQuickOpen(true)}
                    onHistory={path => openHistory(path)}
                    explorerView={filesView}
                  />
                </div>
              </div>
            )}
            {/* Chats and results keep their state across tab switches; an
                off-screen project releases a running result. */}
            {/* A chat a member shared: the owner reads it, never writes in it. */}
            {tabs.filter(id => id.startsWith('shared:')).map(id => {
              const chat = memberShared.find(row => String(row.id) === id.slice(7))
              return (
                <div key={id} className="project-tabs__panel" hidden={id !== activeTab}>
                  {chat && <div className="remote-project-chat"><GuestChatPane projectId={project.id} chat={chat} canWrite={false} owner onError={setError} /></div>}
                </div>
              )
            })}
            {tabs.filter(id => id.startsWith('chat:')).map(id => (
              <div key={id} className="project-tabs__panel" hidden={id !== activeTab}>
                {renderChat?.(id.slice(5), { active: id === activeTab })}
              </div>
            ))}
            {tabs.filter(id => id.startsWith('artifact:')).map(id => (
              <div key={id} className="project-tabs__panel" hidden={id !== activeTab}>
                {visible && (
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
        </div>
      </div>
      {compact && projectNav}
      {quickOpen && <ProjectQuickOpen source={searchSource} onOpen={path => { setDrawerOpen(false); openTab(`file:${path}`) }} onClose={() => setQuickOpen(false)} />}
      {settingsSection && <ProjectSettings
        project={project}
        section={settingsSection}
        onSection={setSettingsSection}
        onClose={settingsHistory.close}
        leaveRef={settingsLeaveRef}
        canShare={!member}
        membership={membership}
        onRename={onRename}
        onDelete={onDelete}
        onOpenChat={onOpenChat}
      />}
    </section>
  )
}

// Whether `element` is narrower than `width`, kept current as it resizes. A
// project can sit in a narrow pane on a wide screen, so this follows the
// project's own width rather than the window's. Measured before paint, so a
// narrow pane never flashes the wide layout.
function useNarrowerThan(element, width) {
  const [narrow, setNarrow] = useState(false)
  useLayoutEffect(() => {
    if (!element || typeof ResizeObserver === 'undefined') return undefined
    const measure = () => setNarrow(element.getBoundingClientRect().width < width)
    measure()
    const observer = new ResizeObserver(measure)
    observer.observe(element)
    return () => observer.disconnect()
  }, [element, width])
  return narrow
}
